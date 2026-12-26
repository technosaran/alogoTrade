"""Configurable multi-gate research eligibility evaluator for paper promotion."""

from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from decimal import Decimal
import math

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.core.money import ZERO, format_decimal
from backend.market_data.calendars import MarketCalendarService
from backend.storage.models.calendars import TradingCalendarModel
from backend.storage.models.governance import StrategyVersionModel, ValidationRunModel
from backend.storage.models.phase5_research import (
    ResearchExperimentModel,
    RobustnessResultModel,
    WalkForwardWindowModel,
)
from backend.storage.models.research import BacktestRunModel, HistoricalDatasetModel
from backend.validation.reference_verifier import verify_persisted_validation_evidence


@dataclass(frozen=True, slots=True)
class EligibilityPolicyConfig:
    """Configurable gate thresholds (no universal profitability assumptions imposed)."""

    max_validation_age_hours: int = 168
    require_walk_forward: bool = True
    min_oos_windows: int = 2
    require_valid_dataset: bool = True
    require_verified_calendar: bool = True
    require_slippage_above_zero: bool = False
    max_drawdown_pct: Decimal | None = Decimal("35")
    max_annualized_volatility_pct: Decimal | None = Decimal("60")
    min_sharpe_ratio: Decimal | None = None
    min_calmar_ratio: Decimal | None = None
    min_oos_return_pct: Decimal | None = None
    require_monte_carlo: bool = False
    require_bootstrap: bool = False
    max_mc_ruin_probability: Decimal | None = Decimal("0.25")
    require_overfitting_check: bool = False
    max_pbo: Decimal | None = Decimal("0.50")
    min_dsr: Decimal | None = None
    require_sensitivity_check: bool = False
    require_portfolio_research: bool = False
    min_sample_bars: int = 60
    min_trades_count: int = 5
    max_position_pct_limit: Decimal = Decimal("1.00")
    max_capital_allocation_pct_limit: Decimal = Decimal("1.00")

    def to_json_dict(self) -> dict[str, object]:
        """Serialize configurable policy values safely for database persistence."""
        out: dict[str, object] = {}
        for k, v in asdict(self).items():
            out[k] = format_decimal(v) if isinstance(v, Decimal) else v
        return out


def _as_decimal(val: object) -> Decimal | None:
    if val is None:
        return None
    s = str(val).strip()
    if not s or s == "Unavailable":
        return None
    try:
        d = Decimal(s)
        return d if d.is_finite() else None
    except Exception:
        return None


_NUMERIC_METRIC_KEYS: tuple[str, ...] = (
    "initial_capital",
    "final_equity",
    "net_pnl",
    "total_return_pct",
    "annualized_volatility_pct",
    "sharpe_ratio",
    "sortino_ratio",
    "calmar_ratio",
    "recovery_factor",
    "max_drawdown_pct",
    "expectancy",
    "reconciliation_diff",
)


def _is_finite_metric(val: object) -> bool:
    if val is None or str(val).strip() == "Unavailable":
        return True
    if isinstance(val, (bool, list, dict)):
        return False
    try:
        return math.isfinite(float(str(val)))
    except Exception:
        return False


class ResearchEligibilityEvaluator:
    """Evaluates all research, data, risk, calendar, and statistical gates fail-closed."""

    def __init__(self, calendars: MarketCalendarService | None = None) -> None:
        self._calendars = calendars or MarketCalendarService()

    def evaluate(
        self,
        session: Session,
        *,
        version: StrategyVersionModel,
        backtest: BacktestRunModel,
        dataset: HistoricalDatasetModel,
        calendar: TradingCalendarModel | None,
        policy: EligibilityPolicyConfig,
    ) -> dict[str, object]:
        """Run every eligibility check and return structured PASS/REVIEW_REQUIRED/BLOCKED report."""
        checks: list[dict[str, object]] = []
        blockers: list[str] = []
        warnings: list[str] = []
        now_utc = datetime.now(UTC)

        def add_check(
            code: str,
            category: str,
            status: str,  # PASS | REVIEW_REQUIRED | BLOCKED
            summary: str,
            evidence: dict[str, object] | None = None,
        ) -> None:
            checks.append(
                {
                    "code": code,
                    "category": category,
                    "status": status,
                    "summary": summary,
                    "evidence": evidence or {},
                }
            )
            if status == "BLOCKED":
                blockers.append(f"[{code}] {summary}")
            elif status == "REVIEW_REQUIRED":
                warnings.append(f"[{code}] {summary}")

        # 1. Persistent independent quant validation gate (never skippable)
        metrics = dict(backtest.metrics or {})
        all_finite = (
            all(_is_finite_metric(metrics.get(k)) for k in _NUMERIC_METRIC_KEYS)
            and _as_decimal(metrics.get("final_equity")) is not None
        )
        latest_val = session.execute(
            select(ValidationRunModel)
            .where(ValidationRunModel.strategy_version_id == version.id)
            .order_by(ValidationRunModel.validation_timestamp.desc())
            .limit(1)
        ).scalar_one_or_none()
        val_failure_reasons = verify_persisted_validation_evidence(
            latest_val,
            version=version,
            backtest=backtest,
            dataset=dataset,
            now_utc=now_utc,
            max_age_hours=min(max(1, policy.max_validation_age_hours), 720),
            require_portfolio_research=policy.require_portfolio_research,
        )
        if backtest.status != "SUCCEEDED" or not all_finite:
            val_failure_reasons.append("Backtest metrics incomplete or non-SUCCEEDED.")

        indep_ok = not val_failure_reasons
        add_check(
            "independent_validation_status",
            "VALIDATION",
            "PASS" if indep_ok else "BLOCKED",
            (
                f"Independent validation {latest_val.id} PASSED "
                f"({latest_val.total_check_count} checks, "
                f"{latest_val.reference_validation_version}) "
                f"for version {version.version_tag}."
                if indep_ok and latest_val is not None
                else "; ".join(val_failure_reasons)
            ),
            {
                "validation_run_id": str(latest_val.id) if latest_val else None,
                "validation_status": latest_val.validation_status if latest_val else "MISSING",
                "reference_validation_version": (
                    latest_val.reference_validation_version if latest_val else None
                ),
                "test_suite_id": latest_val.test_suite_id if latest_val else None,
                "tolerance_profile_id": (
                    (latest_val.tolerance_profile_json or {}).get("profile_id")
                    if latest_val
                    else None
                ),
                "validation_timestamp": latest_val.validation_timestamp.isoformat()
                if latest_val
                else None,
                "backtest_status": backtest.status,
                "engine_version": backtest.engine_version,
                "checksum_match": dataset.checksum_sha256 == version.dataset_checksum_sha256,
            },
        )

        # 2 & 3. Walk-forward validation & OOS performance
        wf_exp = (
            session.get(ResearchExperimentModel, version.walk_forward_experiment_id)
            if version.walk_forward_experiment_id is not None
            else None
        )
        wf_wins: list[WalkForwardWindowModel] = []
        if wf_exp is not None:
            wf_wins = list(
                session.execute(
                    select(WalkForwardWindowModel)
                    .where(WalkForwardWindowModel.experiment_id == wf_exp.id)
                    .order_by(WalkForwardWindowModel.window_index.asc())
                )
                .scalars()
                .all()
            )
        if wf_exp is None or wf_exp.status != "COMPLETED":
            add_check(
                "walk_forward_validation",
                "VALIDATION",
                "BLOCKED" if policy.require_walk_forward else "REVIEW_REQUIRED",
                "Completed walk-forward validation experiment is missing.",
                {"experiment_status": wf_exp.status if wf_exp else "MISSING"},
            )
            add_check(
                "oos_performance",
                "PERFORMANCE",
                "BLOCKED" if policy.require_walk_forward else "REVIEW_REQUIRED",
                "Out-of-sample walk-forward metrics unavailable.",
                {},
            )
        elif (
            wf_exp.dataset_checksum_sha256 != version.dataset_checksum_sha256
            or wf_exp.strategy_id != version.strategy_id
        ):
            add_check(
                "walk_forward_validation",
                "VALIDATION",
                "BLOCKED",
                "Walk-forward experiment does not match StrategyVersion strategy/dataset checksum.",
                {
                    "wf_strategy": wf_exp.strategy_id,
                    "sv_strategy": version.strategy_id,
                    "wf_checksum": wf_exp.dataset_checksum_sha256,
                    "sv_checksum": version.dataset_checksum_sha256,
                },
            )
        elif len(wf_wins) < policy.min_oos_windows:
            add_check(
                "walk_forward_validation",
                "VALIDATION",
                "BLOCKED" if policy.require_walk_forward else "REVIEW_REQUIRED",
                (
                    f"Walk-forward has {len(wf_wins)} window(s), "
                    f"below required {policy.min_oos_windows}."
                ),
                {"windows_count": len(wf_wins), "min_required": policy.min_oos_windows},
            )
        else:
            wf_sum = dict(wf_exp.summary_json or {})
            sel_used_oos = bool(wf_sum.get("selection_used_oos", True))
            if sel_used_oos:
                add_check(
                    "walk_forward_validation",
                    "VALIDATION",
                    "BLOCKED",
                    "Walk-forward summary cannot confirm selection_used_oos=false.",
                    wf_sum,
                )
            else:
                add_check(
                    "walk_forward_validation",
                    "VALIDATION",
                    "PASS",
                    (
                        f"Walk-forward verified {len(wf_wins)} chronological "
                        "zero-leakage OOS window(s)."
                    ),
                    {
                        "windows_count": len(wf_wins),
                        "parameter_stability_ratio": wf_sum.get("parameter_stability_ratio"),
                    },
                )
            oos_ret = _as_decimal(wf_sum.get("oos_compounded_return_pct"))
            if oos_ret is None:
                add_check(
                    "oos_performance",
                    "PERFORMANCE",
                    "REVIEW_REQUIRED",
                    "Walk-forward OOS compounded return is Unavailable.",
                    wf_sum,
                )
            elif policy.min_oos_return_pct is not None and oos_ret < policy.min_oos_return_pct:
                add_check(
                    "oos_performance",
                    "PERFORMANCE",
                    "BLOCKED",
                    (
                        f"OOS compounded return {oos_ret}% is below configured minimum "
                        f"{policy.min_oos_return_pct}%."
                    ),
                    {"oos_compounded_return_pct": str(oos_ret)},
                )
            else:
                add_check(
                    "oos_performance",
                    "PERFORMANCE",
                    "PASS",
                    (
                        f"OOS compounded return recorded as {oos_ret}% "
                        "(no universal guarantee implied)."
                    ),
                    {
                        "oos_compounded_return_pct": str(oos_ret),
                        "mean_oos_sharpe": wf_sum.get("mean_oos_sharpe"),
                    },
                )

        # 4 & 5. Dataset completeness & provenance
        ds_valid = (
            dataset.status == "VALID"
            and dataset.missing_bars_count == 0
            and dataset.checksum_sha256 == version.dataset_checksum_sha256
        )
        add_check(
            "data_completeness",
            "DATA",
            "PASS"
            if ds_valid
            else ("BLOCKED" if policy.require_valid_dataset else "REVIEW_REQUIRED"),
            (
                f"Dataset v{dataset.version} is VALID with zero missing intervals."
                if ds_valid
                else (
                    f"Dataset v{dataset.version} status is '{dataset.status}' with "
                    f"{dataset.missing_bars_count} missing interval(s)."
                )
            ),
            {
                "dataset_status": dataset.status,
                "missing_bars_count": dataset.missing_bars_count,
                "record_count": dataset.record_count,
            },
        )
        prov_ok = (
            bool(dataset.source and dataset.source.strip())
            and bool(dataset.license_note and dataset.license_note.strip())
            and len(dataset.checksum_sha256 or "") == 64
            and dataset.normalized_timezone == "UTC"
        )
        add_check(
            "dataset_provenance",
            "DATA",
            "PASS" if prov_ok else "BLOCKED",
            (
                f"Dataset provenance verified (source={dataset.source}, tz=UTC, SHA-256 recorded)."
                if prov_ok
                else "Dataset provenance metadata, SHA-256 checksum, or UTC normalization invalid."
            ),
            {
                "source": dataset.source,
                "license_note": dataset.license_note,
                "checksum_sha256": dataset.checksum_sha256,
            },
        )

        # 6. Calendar trust & coverage verification
        cal_verified = False
        cal_reason = f"Calendar '{version.calendar_code}' not found."
        if calendar is not None:
            cal_ok, cal_msg = self._calendars.check_verified_evidence(
                session, calendar, as_of_utc=now_utc
            )
            cal_verified = cal_ok and calendar.verification_status == "VERIFIED"
            cal_reason = (
                cal_msg
                if not cal_verified
                else (
                    f"Calendar '{calendar.code}' VERIFIED ({calendar.coverage_start_date}.."
                    f"{calendar.coverage_end_date})."
                )
            )
        add_check(
            "calendar_verification",
            "RISK",
            "PASS"
            if cal_verified
            else ("BLOCKED" if policy.require_verified_calendar else "REVIEW_REQUIRED"),
            cal_reason,
            {
                "calendar_code": version.calendar_code,
                "verification_status": calendar.verification_status if calendar else "MISSING",
            },
        )

        # 7. Corporate action handling
        exec_assump = version.execution_assumptions_json or {}
        raw_ca = exec_assump.get("corporate_actions")
        ca_count = len(raw_ca) if isinstance(raw_ca, list) else 0
        ds_adj_meta = getattr(dataset, "adjustment_metadata_json", None)
        bt_adj_meta = exec_assump.get("ca_adjustment_provenance")
        adj_meta = (
            bt_adj_meta
            if isinstance(bt_adj_meta, dict)
            else (ds_adj_meta if isinstance(ds_adj_meta, dict) else None)
        )
        if adj_meta is not None:
            is_verified_adj = bool(adj_meta.get("is_verified_adjustment", False))
            adj_available = bool(adj_meta.get("adjustment_available", True))
            is_pit_safe = bool(adj_meta.get("is_point_in_time_safe", True))
            ca_cutoff_mode = str(adj_meta.get("ca_cutoff_mode", "POINT_IN_TIME"))
            ca_accounting_model = str(adj_meta.get("ca_accounting_model", ""))
            has_intra_retro = bool(
                adj_meta.get("has_intra_window_retrospective_adjustments", False)
            )
            el_pol = str(adj_meta.get("eligibility_policy", "VERIFIED_ONLY"))
            applied_ca_ids = adj_meta.get("applied_ca_ids", [])
            applied_cnt = len(applied_ca_ids) if isinstance(applied_ca_ids, list) else 0
            applied_types = {
                str(item.get("action_type", "")).upper()
                for item in adj_meta.get("applied_actions", [])
                if isinstance(item, dict)
            }
            rights_policy = adj_meta.get("rights_entitlement_policy")
            if not adj_available:
                ca_status = "BLOCKED"
                ca_reason = (
                    "Adjusted dataset/backtest had unavailable corporate-action factors "
                    "(missing prior close, subscription price, rights ratio, or invalid dividend)."
                )
            elif "RIGHTS" in applied_types and not rights_policy:
                ca_status = "BLOCKED"
                ca_reason = (
                    "Research run applied a RIGHTS issue without an explicit "
                    "rights_entitlement_policy ('SUBSCRIBE', 'SELL_ENTITLEMENT', 'EXPIRE', "
                    "or 'IGNORE')."
                )
            elif (
                not is_pit_safe
                or ca_cutoff_mode == "CURRENT_RETROSPECTIVE"
                or (
                    ca_accounting_model in {"STATIC_END_SNAPSHOT", "RETROSPECTIVE_SERIES"}
                    and has_intra_retro
                )
            ):
                ca_status = "BLOCKED"
                ca_reason = (
                    "Adjusted dataset/backtest used retrospective/post-cutoff or static "
                    "intra-window corporate actions "
                    f"(accounting={ca_accounting_model or 'LEGACY'}, "
                    f"cutoff_mode={ca_cutoff_mode}, is_point_in_time_safe={is_pit_safe}); "
                    "potential look-ahead bias blocks promotion eligibility."
                )
            elif not is_verified_adj or el_pol == "INCLUDE_UNVERIFIED":
                ca_status = "REVIEW_REQUIRED"
                ca_reason = (
                    f"Adjusted dataset/backtest applied {applied_cnt} exploratory/unverified "
                    f"corporate action(s) under policy={el_pol}; not independently verified."
                )
            else:
                ca_status = "PASS"
                ca_reason = (
                    f"Adjusted dataset provenance verified cleanly under policy={el_pol} "
                    f"(applied_ca_count={applied_cnt})."
                )
            add_check(
                "corporate_action_handling",
                "DATA",
                ca_status,
                ca_reason,
                {
                    "dataset_is_adjusted": dataset.is_adjusted,
                    "declared_actions_count": ca_count,
                    "ca_adjustment_provenance": adj_meta,
                },
            )
        else:
            add_check(
                "corporate_action_handling",
                "DATA",
                "PASS" if (dataset.is_adjusted or ca_count > 0) else "REVIEW_REQUIRED",
                (
                    "Dataset/backtest includes explicit corporate-action provenance."
                    if (dataset.is_adjusted or ca_count > 0)
                    else (
                        "Unadjusted dataset with 0 declared split/dividend actions; "
                        "reviewer should confirm."
                    )
                ),
                {"dataset_is_adjusted": dataset.is_adjusted, "declared_actions_count": ca_count},
            )

        # 8. Fee & slippage assumptions
        slip_ok = version.slippage_bps > ZERO
        if not version.fee_schedule_code:
            add_check(
                "fee_slippage_assumptions", "EXECUTION", "BLOCKED", "Missing fee_schedule_code.", {}
            )
        elif not slip_ok:
            add_check(
                "fee_slippage_assumptions",
                "EXECUTION",
                "BLOCKED" if policy.require_slippage_above_zero else "REVIEW_REQUIRED",
                "Zero slippage configured (slippage_bps == 0); optimistic execution assumptions.",
                {
                    "fee_schedule_code": version.fee_schedule_code,
                    "slippage_bps": str(version.slippage_bps),
                },
            )
        else:
            add_check(
                "fee_slippage_assumptions",
                "EXECUTION",
                "PASS",
                (
                    f"Fee schedule '{version.fee_schedule_code}' + "
                    f"slippage {version.slippage_bps} bps recorded."
                ),
                {
                    "fee_schedule_code": version.fee_schedule_code,
                    "slippage_bps": str(version.slippage_bps),
                },
            )

        # 9, 10, 11. Drawdown, Volatility & Risk-Adjusted Performance
        max_dd = _as_decimal(metrics.get("max_drawdown_pct"))
        if max_dd is None:
            add_check(
                "drawdown", "RISK", "REVIEW_REQUIRED", "Backtest max_drawdown_pct Unavailable.", {}
            )
        elif policy.max_drawdown_pct is not None and max_dd > policy.max_drawdown_pct:
            add_check(
                "drawdown",
                "RISK",
                "BLOCKED",
                f"Max drawdown {max_dd}% exceeds configured limit {policy.max_drawdown_pct}%.",
                {"max_drawdown_pct": str(max_dd), "limit": str(policy.max_drawdown_pct)},
            )
        else:
            add_check(
                "drawdown",
                "RISK",
                "PASS",
                f"Max drawdown {max_dd}% within policy.",
                {"max_drawdown_pct": str(max_dd)},
            )

        ann_vol = _as_decimal(metrics.get("annualized_volatility_pct"))
        if ann_vol is None:
            add_check(
                "volatility", "RISK", "REVIEW_REQUIRED", "Annualized volatility Unavailable.", {}
            )
        elif (
            policy.max_annualized_volatility_pct is not None
            and ann_vol > policy.max_annualized_volatility_pct
        ):
            add_check(
                "volatility",
                "RISK",
                "BLOCKED",
                (
                    f"Annualized volatility {ann_vol}% exceeds "
                    f"{policy.max_annualized_volatility_pct}%."
                ),
                {"annualized_volatility_pct": str(ann_vol)},
            )
        else:
            add_check(
                "volatility",
                "RISK",
                "PASS",
                f"Annualized volatility {ann_vol}%.",
                {"annualized_volatility_pct": str(ann_vol)},
            )

        sharpe = _as_decimal(metrics.get("sharpe_ratio"))
        calmar = _as_decimal(metrics.get("calmar_ratio"))
        ra_status = "PASS"
        ra_notes: list[str] = []
        if policy.min_sharpe_ratio is not None and (
            sharpe is None or sharpe < policy.min_sharpe_ratio
        ):
            ra_status = "BLOCKED"
            ra_notes.append(f"Sharpe {sharpe} < {policy.min_sharpe_ratio}")
        if policy.min_calmar_ratio is not None and (
            calmar is None or calmar < policy.min_calmar_ratio
        ):
            ra_status = "BLOCKED"
            ra_notes.append(f"Calmar {calmar} < {policy.min_calmar_ratio}")
        if ra_status == "PASS" and sharpe is None:
            ra_status = "REVIEW_REQUIRED"
            ra_notes.append("Sharpe ratio Unavailable")
        add_check(
            "risk_adjusted_performance",
            "PERFORMANCE",
            ra_status,
            "; ".join(ra_notes)
            if ra_notes
            else f"Sharpe={sharpe}, Sortino={metrics.get('sortino_ratio')}, Calmar={calmar}.",
            {
                "sharpe_ratio": str(sharpe) if sharpe is not None else "Unavailable",
                "calmar_ratio": str(calmar) if calmar is not None else "Unavailable",
            },
        )

        # 12. Monte Carlo & Bootstrap checks
        mc_rob = self._load_robustness(session, version.monte_carlo_experiment_id, "MONTE_CARLO")
        bs_rob = self._load_robustness(session, version.bootstrap_experiment_id, "BOOTSTRAP")
        mc_status = "PASS"
        mc_msg = "Monte Carlo and Bootstrap diagnostics verified."
        if mc_rob is None:
            mc_status = "BLOCKED" if policy.require_monte_carlo else "REVIEW_REQUIRED"
            mc_msg = "Monte Carlo experiment missing."
        elif not mc_rob.sufficient_sample:
            mc_status = "BLOCKED" if policy.require_monte_carlo else "REVIEW_REQUIRED"
            mc_msg = "Monte Carlo sample size insufficient."
        elif policy.max_mc_ruin_probability is not None:
            raw_ret_sim = (mc_rob.results_json or {}).get("return_simulation")
            ret_sim = dict(raw_ret_sim) if isinstance(raw_ret_sim, dict) else {}
            ruin_p = _as_decimal(ret_sim.get("risk_of_ruin_probability"))
            if ruin_p is not None and ruin_p > policy.max_mc_ruin_probability:
                mc_status = "BLOCKED"
                mc_msg = (
                    f"Monte Carlo ruin probability {ruin_p} exceeds "
                    f"{policy.max_mc_ruin_probability}."
                )
        if mc_status == "PASS" and bs_rob is None:
            mc_status = "BLOCKED" if policy.require_bootstrap else "REVIEW_REQUIRED"
            mc_msg = "Bootstrap CI experiment missing."
        elif mc_status == "PASS" and bs_rob is not None and not bs_rob.sufficient_sample:
            mc_status = "BLOCKED" if policy.require_bootstrap else "REVIEW_REQUIRED"
            mc_msg = "Bootstrap sample size insufficient."
        add_check(
            "monte_carlo_bootstrap",
            "ROBUSTNESS",
            mc_status,
            mc_msg,
            {"has_mc": mc_rob is not None, "has_bootstrap": bs_rob is not None},
        )

        # 13. PBO & DSR availability
        ov_rob = self._load_robustness(session, version.overfitting_experiment_id, "OVERFITTING")
        if ov_rob is None:
            add_check(
                "pbo_dsr_availability",
                "ROBUSTNESS",
                "BLOCKED" if policy.require_overfitting_check else "REVIEW_REQUIRED",
                "Overfitting (PBO/DSR) experiment missing.",
                {},
            )
        else:
            res_ov = dict(ov_rob.results_json or {})
            raw_pbo = res_ov.get("pbo_analysis")
            raw_dsr = res_ov.get("deflated_sharpe_analysis")
            pbo_d = dict(raw_pbo) if isinstance(raw_pbo, dict) else {}
            dsr_d = dict(raw_dsr) if isinstance(raw_dsr, dict) else {}
            pbo_val = _as_decimal(pbo_d.get("pbo"))
            dsr_val = _as_decimal(dsr_d.get("deflated_sharpe_ratio"))
            ov_status = "PASS"
            pbo_txt = str(pbo_val) if pbo_val is not None else "Unavailable"
            dsr_txt = str(dsr_val) if dsr_val is not None else "Unavailable"
            ov_msg = f"CSCV PBO={pbo_txt}, DSR={dsr_txt}."
            if pbo_val is not None and policy.max_pbo is not None and pbo_val > policy.max_pbo:
                ov_status = "BLOCKED"
                ov_msg = f"CSCV PBO {pbo_val} exceeds configured limit {policy.max_pbo}."
            elif dsr_val is not None and policy.min_dsr is not None and dsr_val < policy.min_dsr:
                ov_status = "BLOCKED"
                ov_msg = f"DSR {dsr_val} below configured minimum {policy.min_dsr}."
            elif pbo_val is None or dsr_val is None:
                ov_status = "BLOCKED" if policy.require_overfitting_check else "REVIEW_REQUIRED"
                ov_msg = f"Partial/Unavailable overfitting diagnostics ({ov_msg})"
            add_check(
                "pbo_dsr_availability",
                "ROBUSTNESS",
                ov_status,
                ov_msg,
                {
                    "pbo": str(pbo_val) if pbo_val is not None else "Unavailable",
                    "dsr": str(dsr_val) if dsr_val is not None else "Unavailable",
                },
            )

        # 14. Parameter sensitivity
        sens_rob = self._load_robustness(session, version.sensitivity_experiment_id, "SENSITIVITY")
        if sens_rob is None:
            add_check(
                "parameter_sensitivity",
                "ROBUSTNESS",
                "BLOCKED" if policy.require_sensitivity_check else "REVIEW_REQUIRED",
                "Parameter sensitivity sweep missing.",
                {},
            )
        else:
            fragile = bool((sens_rob.results_json or {}).get("fragile", False))
            add_check(
                "parameter_sensitivity",
                "ROBUSTNESS",
                ("BLOCKED" if policy.require_sensitivity_check else "REVIEW_REQUIRED")
                if fragile
                else "PASS",
                "Parameter sensitivity detected sharp-peak fragility."
                if fragile
                else "Parameter neighborhood stable (not flagged fragile).",
                {"fragile": fragile},
            )

        # 15 & 16. Sample size & number of trades
        sample_ok = dataset.record_count >= policy.min_sample_bars
        add_check(
            "sample_size",
            "DATA",
            "PASS" if sample_ok else "BLOCKED",
            f"Dataset contains {dataset.record_count} bars (minimum {policy.min_sample_bars}).",
            {"record_count": dataset.record_count, "min_sample_bars": policy.min_sample_bars},
        )
        trades_cnt = int(str(metrics.get("number_of_trades", metrics.get("total_trades", 0)) or 0))
        trades_ok = trades_cnt >= policy.min_trades_count
        add_check(
            "trades_count",
            "DATA",
            "PASS" if trades_ok else "REVIEW_REQUIRED",
            (
                f"Backtest generated {trades_cnt} closed trade(s) "
                f"(minimum recommended {policy.min_trades_count})."
            ),
            {"number_of_trades": trades_cnt, "min_trades_count": policy.min_trades_count},
        )

        # 17. Strategy concentration & 1x long-only risk constraints
        rc = dict(version.risk_config_json or {})
        max_pos = _as_decimal(rc.get("max_position_pct")) or Decimal("0.25")
        max_alloc = _as_decimal(rc.get("max_capital_allocation_pct")) or Decimal("1.00")
        long_only_ok = not bool(rc.get("allow_short_selling", False))
        conc_ok = (
            long_only_ok
            and max_pos > ZERO
            and max_pos <= policy.max_position_pct_limit
            and max_pos <= Decimal("1.00")
            and max_alloc > ZERO
            and max_alloc <= policy.max_capital_allocation_pct_limit
            and max_alloc <= Decimal("1.00")
        )
        add_check(
            "strategy_concentration",
            "RISK",
            "PASS" if conc_ok else "BLOCKED",
            (
                (
                    f"Long-only 1x constraints verified (max_position_pct={max_pos}, "
                    f"max_allocation={max_alloc})."
                )
                if conc_ok
                else "Strategy concentration limits exceed policy or violate 1x long-only rules."
            ),
            {"max_position_pct": str(max_pos), "max_capital_allocation_pct": str(max_alloc)},
        )

        # 18. Portfolio Research mandatory gate when required or linked on StrategyVersion
        linked_port_id = rc.get("portfolio_experiment_id")
        if policy.require_portfolio_research or linked_port_id is not None:
            port_ok = False
            port_msg = "Portfolio validation required but missing or failed."
            if linked_port_id is None:
                port_msg = (
                    "require_portfolio_research=true but StrategyVersion has no linked "
                    "portfolio_experiment_id."
                )
            elif latest_val is not None:
                raw_sum = latest_val.results_summary_json or {}
                raw_chk = raw_sum.get("checks") if isinstance(raw_sum, dict) else None
                port_chk = (
                    next(
                        (
                            c
                            for c in raw_chk
                            if isinstance(c, dict)
                            and c.get("check") == "portfolio_math_verification"
                        ),
                        None,
                    )
                    if isinstance(raw_chk, list)
                    else None
                )
                if port_chk is not None and port_chk.get("passed") is True and indep_ok:
                    port_ok = True
                    port_msg = str(port_chk.get("detail") or "Portfolio verification check passed.")
                elif port_chk is not None:
                    port_msg = str(port_chk.get("detail") or "Portfolio verification check failed.")
                else:
                    port_msg = (
                        "ValidationRun is missing mandatory 'portfolio_math_verification' check."
                    )
            add_check(
                "portfolio_validation",
                "PORTFOLIO",
                "PASS" if port_ok else "BLOCKED",
                port_msg,
                {
                    "portfolio_experiment_id": linked_port_id,
                    "required": policy.require_portfolio_research,
                },
            )

        overall = "BLOCKED" if blockers else ("REVIEW_REQUIRED" if warnings else "ELIGIBLE")
        return {
            "overall_status": overall,
            "evaluated_at": now_utc.isoformat(),
            "checks": checks,
            "blockers": blockers,
            "warnings": warnings,
            "summary": {
                "passed_count": sum(1 for c in checks if c["status"] == "PASS"),
                "review_required_count": sum(1 for c in checks if c["status"] == "REVIEW_REQUIRED"),
                "blocked_count": len(blockers),
            },
            "disclaimer": (
                "Historical backtests and OOS checks inform risk review only and never certify "
                "future live or paper profitability."
            ),
        }

    @staticmethod
    def _load_robustness(
        session: Session, experiment_id: object, analysis_type: str
    ) -> RobustnessResultModel | None:
        if experiment_id is None:
            return None
        return session.execute(
            select(RobustnessResultModel).where(
                RobustnessResultModel.experiment_id == experiment_id,
                RobustnessResultModel.analysis_type == analysis_type,
            )
        ).scalar_one_or_none()
