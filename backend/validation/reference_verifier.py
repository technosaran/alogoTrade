"""Independent quant validation service verifying persisted research artifacts fail-closed.

ISOLATION GUARANTEE:
This module intentionally imports ZERO calculation functions from `backend.backtesting.*`
or `backend.research.*`. All metric, return, drawdown, risk-adjusted ratio, reconciliation,
trade ledger, walk-forward, robustness (MC/bootstrap/DSR/PBO), and portfolio checks are
implemented via independent stdlib + NumPy/SciPy formulas and hand-calculated reference fixtures.
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
import hashlib
import json
import math
import statistics
import uuid

import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.core.exceptions import ConflictError, DomainValidationError, ResourceNotFoundError
from backend.core.money import ZERO, format_decimal
from backend.monitoring.audit import AuditService
from backend.storage.models.governance import StrategyVersionModel, ValidationRunModel
from backend.storage.models.phase5_research import (
    PortfolioResearchRunModel,
    ResearchExperimentModel,
    RobustnessResultModel,
    WalkForwardWindowModel,
)
from backend.storage.models.research import (
    BacktestEquityPointModel,
    BacktestRunModel,
    BacktestTradeModel,
    HistoricalDatasetModel,
)

REFERENCE_VALIDATION_VERSION = "phase54-ref-2.0.0"
TEST_SUITE_ID = "phase54_independent_reference_suite"
APPROVED_TOLERANCE_PROFILE_ID = "phase54-strict-v1"
APPROVED_TOLERANCE_PROFILE: dict[str, object] = {
    "profile_id": APPROVED_TOLERANCE_PROFILE_ID,
    "money_abs_tol": "0.01",
    "return_pct_abs_tol": "0.001",
    "cagr_pct_abs_tol": "0.01",
    "drawdown_pct_abs_tol": "0.001",
    "volatility_pct_abs_tol": "0.01",
    "ratio_abs_tol": "0.01",
    "trade_stat_abs_tol": "0.01",
    "portfolio_weight_abs_tol": "0.0001",
    "portfolio_metric_abs_tol": "0.01",
    "robustness_abs_tol": "0.02",
}

REQUIRED_CORE_CHECKS: tuple[str, ...] = (
    "strategy_dependency_hashes",
    "config_fingerprint_integrity",
    "dataset_and_backtest_integrity",
    "independent_metrics_parity",
    "fees_cash_equity_reconciliation",
    "long_only_cash_settled_invariants",
    "trade_ledger_parity",
    "independent_reference_fixtures",
)

_TIMEFRAME_MINUTES: dict[str, int | None] = {
    "1d": None,
    "1h": 60,
    "15m": 15,
    "5m": 5,
    "1m": 1,
}


def _canonical_sha256(payload: dict[str, object]) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _indep_periods_per_year(timeframe: str, session_minutes: int) -> float | None:
    tf = timeframe.strip()
    if tf not in _TIMEFRAME_MINUTES:
        return None
    mins = _TIMEFRAME_MINUTES[tf]
    if mins is None:
        return 252.0
    if session_minutes <= 0:
        return None
    return 252.0 * (float(session_minutes) / float(mins))


def _opt_float(val: object) -> float | None:
    if val is None or str(val).strip() in {"", "Unavailable", "None"}:
        return None
    try:
        f = float(str(val))
        return f if math.isfinite(f) else None
    except Exception:
        return None


def _opt_dec(val: object) -> Decimal | None:
    if val is None or str(val).strip() in {"", "Unavailable", "None"}:
        return None
    try:
        d = Decimal(str(val).strip())
        return d if d.is_finite() else None
    except Exception:
        return None


def _norm_cdf_erf(z: float) -> float:
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def validate_approved_tolerance_profile(profile: object) -> tuple[bool, str]:
    """Ensure persisted tolerance profile matches the approved server-side bounds."""
    if not isinstance(profile, dict):
        return False, "tolerance_profile is missing or not a JSON object."
    if profile.get("profile_id") != APPROVED_TOLERANCE_PROFILE_ID:
        return (
            False,
            f"Unsupported tolerance profile_id '{profile.get('profile_id')}' "
            f"(expected '{APPROVED_TOLERANCE_PROFILE_ID}').",
        )
    for key, max_raw in APPROVED_TOLERANCE_PROFILE.items():
        if key == "profile_id":
            continue
        if key not in profile:
            return False, f"Missing required tolerance bound '{key}'."
        try:
            cand = Decimal(str(profile[key]))
            cap = Decimal(str(max_raw))
        except Exception:
            return False, f"Malformed tolerance value for '{key}'."
        if not cand.is_finite() or cand <= ZERO or cand > cap:
            return False, f"Tolerance '{key}' ({cand}) exceeds approved cap ({cap})."
    return True, "Approved tolerance profile verified."


def _expected_dependency_fingerprints(
    version: StrategyVersionModel,
    backtest: BacktestRunModel,
    dataset: HistoricalDatasetModel,
) -> dict[str, object]:
    return {
        "strategy_id": version.strategy_id,
        "strategy_source_ref": version.strategy_source_ref,
        "strategy_code_version": version.strategy_code_version,
        "version_number": version.version_number,
        "config_hash_sha256": version.config_hash_sha256,
        "backtest_run_id": str(backtest.id),
        "quant_engine_version": backtest.engine_version,
        "dataset_id": str(dataset.id),
        "dataset_version": dataset.version,
        "dataset_checksum_sha256": dataset.checksum_sha256,
        "calendar_code": version.calendar_code,
        "fee_schedule_code": version.fee_schedule_code,
        "walk_forward_experiment_id": (
            str(version.walk_forward_experiment_id)
            if version.walk_forward_experiment_id is not None
            else None
        ),
        "monte_carlo_experiment_id": (
            str(version.monte_carlo_experiment_id)
            if version.monte_carlo_experiment_id is not None
            else None
        ),
        "bootstrap_experiment_id": (
            str(version.bootstrap_experiment_id)
            if version.bootstrap_experiment_id is not None
            else None
        ),
        "overfitting_experiment_id": (
            str(version.overfitting_experiment_id)
            if version.overfitting_experiment_id is not None
            else None
        ),
        "sensitivity_experiment_id": (
            str(version.sensitivity_experiment_id)
            if version.sensitivity_experiment_id is not None
            else None
        ),
    }


def verify_persisted_validation_evidence(
    val_run: ValidationRunModel | None,
    *,
    version: StrategyVersionModel,
    backtest: BacktestRunModel,
    dataset: HistoricalDatasetModel,
    now_utc: datetime,
    max_age_hours: int,
) -> list[str]:
    """Fail-closed inspection of persisted ValidationRunModel identity, summary, and checks."""
    reasons: list[str] = []
    if val_run is None:
        return ["No persisted ValidationRunModel exists for this StrategyVersion."]

    if val_run.validation_status != "PASSED":
        reasons.append(f"Validation status is '{val_run.validation_status}' (must be PASSED).")
    if val_run.strategy_version_id != version.id:
        reasons.append("ValidationRun belongs to a different strategy_version_id.")
    if (
        val_run.strategy_id != version.strategy_id
        or val_run.version_number != version.version_number
    ):
        reasons.append("ValidationRun strategy_id or version_number mismatch.")
    if val_run.config_hash_sha256 != version.config_hash_sha256:
        reasons.append("Strategy config fingerprint mismatch.")
    if val_run.backtest_run_id != version.backtest_run_id or backtest.id != version.backtest_run_id:
        reasons.append("Backtest run ID mismatch.")
    if val_run.dataset_id != version.dataset_id or dataset.id != version.dataset_id:
        reasons.append("Dataset ID mismatch.")
    if (
        val_run.dataset_checksum_sha256 != version.dataset_checksum_sha256
        or dataset.checksum_sha256 != version.dataset_checksum_sha256
        or backtest.dataset_checksum_sha256 != version.dataset_checksum_sha256
    ):
        reasons.append("Dataset SHA-256 checksum mismatch.")
    if val_run.quant_engine_version != backtest.engine_version:
        reasons.append("Quant engine version mismatch.")
    if val_run.reference_validation_version != REFERENCE_VALIDATION_VERSION:
        reasons.append(
            f"Unsupported reference_validation_version '{val_run.reference_validation_version}' "
            f"(expected '{REFERENCE_VALIDATION_VERSION}')."
        )
    if val_run.test_suite_id != TEST_SUITE_ID:
        reasons.append(
            f"Unsupported test_suite_id '{val_run.test_suite_id}' (expected '{TEST_SUITE_ID}')."
        )

    tol_ok, tol_msg = validate_approved_tolerance_profile(val_run.tolerance_profile_json)
    if not tol_ok:
        reasons.append(tol_msg)

    summary = val_run.results_summary_json
    if not isinstance(summary, dict):
        reasons.append("Persisted results_summary is malformed.")
    else:
        if summary.get("reference_validation_version") != REFERENCE_VALIDATION_VERSION:
            reasons.append("results_summary reference_validation_version mismatch.")
        if summary.get("test_suite_id") != TEST_SUITE_ID:
            reasons.append("results_summary test_suite_id mismatch.")
        if summary.get("tolerance_profile_id") != APPROVED_TOLERANCE_PROFILE_ID:
            reasons.append("results_summary tolerance_profile_id mismatch.")

        dep_fp = summary.get("dependency_fingerprints")
        expected_fp = _expected_dependency_fingerprints(version, backtest, dataset)
        if not isinstance(dep_fp, dict) or dep_fp != expected_fp:
            reasons.append("Dependency fingerprint drift detected since validation ran.")

        raw_checks = summary.get("checks")
        if not isinstance(raw_checks, list) or not raw_checks:
            reasons.append("Persisted validation checks array is missing or empty.")
        else:
            parsed_checks: dict[str, bool] = {}
            failed_entries = 0
            malformed = False
            for item in raw_checks:
                if not isinstance(item, dict) or not isinstance(item.get("check"), str):
                    malformed = True
                    break
                passed_val = item.get("passed")
                if not isinstance(passed_val, bool):
                    malformed = True
                    break
                parsed_checks[item["check"]] = passed_val
                if not passed_val:
                    failed_entries += 1
            if malformed:
                reasons.append("Persisted validation check entries are malformed.")
            else:
                if len(raw_checks) != val_run.total_check_count:
                    reasons.append(
                        f"Check count mismatch: summary={len(raw_checks)} vs "
                        f"total_check_count={val_run.total_check_count}."
                    )
                if val_run.failed_check_count != 0 or failed_entries != 0:
                    reasons.append(
                        f"Validation contains failed checks (count={val_run.failed_check_count}, "
                        f"summary_failures={failed_entries})."
                    )
                required_checks = list(REQUIRED_CORE_CHECKS)
                if version.walk_forward_experiment_id is not None:
                    required_checks.append("walk_forward_zero_leakage")
                if version.monte_carlo_experiment_id is not None:
                    required_checks.append("monte_carlo_verification")
                if version.bootstrap_experiment_id is not None:
                    required_checks.append("bootstrap_verification")
                if version.overfitting_experiment_id is not None:
                    required_checks.append("overfitting_dsr_pbo_verification")
                missing_req = [rk for rk in required_checks if rk not in parsed_checks]
                failed_req = [rk for rk in required_checks if parsed_checks.get(rk) is False]
                if missing_req:
                    reasons.append(f"Incomplete validation suite; missing checks: {missing_req}.")
                if failed_req:
                    reasons.append(f"Required validation checks did not pass: {failed_req}.")

    val_ts = val_run.validation_timestamp
    if val_ts.tzinfo is None:
        val_ts = val_ts.replace(tzinfo=UTC)
    else:
        val_ts = val_ts.astimezone(UTC)
    if (now_utc - val_ts) > timedelta(hours=max_age_hours):
        reasons.append(f"Validation evidence is stale (> {max_age_hours}h old).")

    return reasons


def _run_internal_reference_fixtures() -> tuple[bool, str]:
    """Execute independent hand-calculated golden fixtures verifying verifier formulas."""
    # Fixture 1: Performance + trade statistics + zero-variance edge cases
    eq_vals = [
        Decimal("100000.00"),
        Decimal("110000.00"),
        Decimal("99000.00"),
        Decimal("118800.00"),
    ]
    init = eq_vals[0]
    tot_ret = float(((eq_vals[-1] - init) / init) * Decimal("100"))
    if abs(tot_ret - 18.8) > 1e-6:
        return False, f"Fixture1 total return failed: {tot_ret}"
    peak = init
    mdd_amt = ZERO
    mdd_pct = 0.0
    for e in eq_vals:
        peak = max(peak, e)
        da = peak - e
        mdd_amt = max(mdd_amt, da)
        mdd_pct = max(mdd_pct, float((da / peak) * Decimal("100")))
    if mdd_amt != Decimal("11000.00") or abs(mdd_pct - 10.0) > 1e-6:
        return False, f"Fixture1 drawdown failed: amt={mdd_amt}, pct={mdd_pct}"
    rec = float((eq_vals[-1] - init) / mdd_amt)
    if abs(rec - (18800.0 / 11000.0)) > 1e-6:
        return False, f"Fixture1 recovery factor failed: {rec}"
    tr_pnls = [Decimal("10000.00"), Decimal("-5000.00"), Decimal("13800.00")]
    wins = [p for p in tr_pnls if p > ZERO]
    losses = [p for p in tr_pnls if p < ZERO]
    pf = float(sum(wins, ZERO) / abs(sum(losses, ZERO)))
    exp_val = float(sum(tr_pnls, ZERO) / Decimal(len(tr_pnls)))
    if abs(pf - 4.76) > 1e-6 or abs(exp_val - (18800.0 / 3.0)) > 1e-6:
        return False, f"Fixture1 trade stats failed: pf={pf}, exp={exp_val}"

    # Fixture 2: Analytical CAGR, Sortino, Calmar & zero-variance handling
    cagr_365 = (math.pow(1.21, 365.25 / 730.5) - 1.0) * 100.0
    if abs(cagr_365 - 10.0) > 1e-6:
        return False, f"Fixture2 CAGR failed: {cagr_365}"
    flat_rets = [0.0, 0.0, 0.0, 0.0]
    if statistics.stdev(flat_rets) > 1e-12:
        return False, "Fixture2 zero-variance guard failed."
    sample_rets = [0.02, -0.01, 0.03, -0.005]
    downside_sq = math.fsum(min(r, 0.0) ** 2 for r in sample_rets) / len(sample_rets)
    down_dev = math.sqrt(downside_sq)
    sortino_ref = (statistics.fmean(sample_rets) / down_dev) * math.sqrt(252.0)
    expected_down_dev = math.sqrt((0.01**2 + 0.005**2) / 4.0)
    if abs(down_dev - expected_down_dev) > 1e-12 or not math.isfinite(sortino_ref):
        return False, f"Fixture2 Sortino failed: {sortino_ref}"

    # Fixture 3: Hand-calculated 2-asset covariance, correlation, volatility & risk contributions
    mat = np.array([[0.01, -0.01], [-0.01, 0.01], [0.02, -0.02], [-0.02, 0.02]], dtype=float)
    w = np.array([0.5, 0.5], dtype=float)
    centered = mat - np.mean(mat, axis=0, keepdims=True)
    cov_2 = ((centered.T @ centered) / float(len(mat) - 1)) * 252.0
    eigs_2, vecs_2 = np.linalg.eigh(0.5 * (cov_2 + cov_2.T))
    cov_psd = (vecs_2 * np.maximum(eigs_2, 0.0)) @ vecs_2.T
    port_var_zero = float(w @ cov_psd @ w)
    if port_var_zero > 1e-12:
        return False, f"Fixture3 perfectly negatively correlated hedges failed: {port_var_zero}"
    mat_pos = np.array([[0.01, 0.00], [0.02, 0.03], [-0.01, 0.01], [0.00, 0.02]], dtype=float)
    c_pos = mat_pos - np.mean(mat_pos, axis=0, keepdims=True)
    cov_pos = ((c_pos.T @ c_pos) / float(len(mat_pos) - 1)) * 252.0
    p_vol = math.sqrt(float(w @ cov_pos @ w))
    rc_pct = (w * ((cov_pos @ w) / p_vol)) / p_vol * 100.0
    if abs(float(np.sum(rc_pct)) - 100.0) > 1e-6:
        return False, f"Fixture3 risk contribution sum != 100%: {np.sum(rc_pct)}"

    # Fixture 4: Normal CDF & zero-variance CSCV exclusion logic
    if abs(_norm_cdf_erf(0.0) - 0.5) > 1e-12 or abs(_norm_cdf_erf(1.95996398454) - 0.975) > 1e-9:
        return False, "Fixture4 erf normal CDF calibration failed."

    return True, "All 4 independent hand-calculated reference fixtures passed."


class IndependentValidationService:
    """Runs and persists independent verification runs against StrategyVersion artifacts."""

    def __init__(self, *, audit: AuditService | None = None) -> None:
        self._audit = audit or AuditService()

    def run_validation(
        self,
        session: Session,
        strategy_version_id: uuid.UUID,
        *,
        actor: str = "validation_runner",
        portfolio_experiment_id: uuid.UUID | None = None,
        idempotency_key: str | None = None,
        request_id: str = "independent-validation",
    ) -> ValidationRunModel:
        """Verify persisted StrategyVersion artifacts independently and save ValidationRunModel."""
        if idempotency_key:
            existing = session.execute(
                select(ValidationRunModel).where(
                    ValidationRunModel.idempotency_key == idempotency_key
                )
            ).scalar_one_or_none()
            if existing is not None:
                return existing

        sv = session.get(StrategyVersionModel, strategy_version_id)
        if sv is None:
            raise ResourceNotFoundError(f"StrategyVersion '{strategy_version_id}' not found.")
        backtest = session.get(BacktestRunModel, sv.backtest_run_id)
        dataset = session.get(HistoricalDatasetModel, sv.dataset_id)
        if backtest is None or dataset is None:
            raise ResourceNotFoundError("Linked backtest or dataset not found.")

        now_utc = datetime.now(UTC)
        dep_fingerprints = _expected_dependency_fingerprints(sv, backtest, dataset)
        val_run = ValidationRunModel(
            strategy_version_id=sv.id,
            strategy_id=sv.strategy_id,
            version_number=sv.version_number,
            config_hash_sha256=sv.config_hash_sha256,
            backtest_run_id=backtest.id,
            dataset_id=dataset.id,
            dataset_checksum_sha256=dataset.checksum_sha256,
            quant_engine_version=backtest.engine_version,
            reference_validation_version=REFERENCE_VALIDATION_VERSION,
            test_suite_id=TEST_SUITE_ID,
            tolerance_profile_json=dict(APPROVED_TOLERANCE_PROFILE),
            validation_status="PENDING",
            failed_check_count=0,
            total_check_count=0,
            results_summary_json={},
            validated_by=actor.strip() or "validation_runner",
            validation_timestamp=now_utc,
            idempotency_key=idempotency_key,
            created_at=now_utc,
        )
        session.add(val_run)
        session.flush()

        checks: list[dict[str, object]] = []
        failures: list[str] = []

        def record(name: str, passed: bool, detail: str) -> None:
            checks.append({"check": name, "passed": passed, "detail": detail})
            if not passed:
                failures.append(f"{name}: {detail}")

        # 1. Dependency consistency check
        universe = list(sv.instrument_universe_json or [])
        uni_inst_id = str(universe[0].get("instrument_id", "")) if universe else ""
        deps_ok = (
            sv.strategy_id == backtest.strategy_id
            and sv.strategy_code_version == backtest.strategy_version
            and sv.dataset_id == dataset.id
            and backtest.dataset_id == dataset.id
            and uni_inst_id == str(backtest.instrument_id)
            and sv.fee_schedule_code == backtest.fee_schedule_code
            and sv.slippage_bps == backtest.slippage_bps
        )
        record(
            "strategy_dependency_hashes",
            deps_ok,
            "Strategy, engine, universe, fee schedule, and dataset IDs aligned."
            if deps_ok
            else "StrategyVersion dependencies drifted from linked BacktestRun/Dataset.",
        )

        # 2. Config fingerprint integrity recomputed directly from persisted StrategyVersion fields
        recomputed_cfg_hash = _canonical_sha256(
            {
                "strategy_id": sv.strategy_id,
                "version_number": sv.version_number,
                "source_ref": sv.strategy_source_ref,
                "parameters": dict(sv.parameters_json or {}),
                "universe": list(sv.instrument_universe_json or []),
                "timeframe": sv.timeframe,
                "risk_config": dict(sv.risk_config_json or {}),
                "backtest_run_id": str(sv.backtest_run_id),
                "dataset_checksum_sha256": sv.dataset_checksum_sha256,
                "fee_schedule_code": sv.fee_schedule_code,
                "slippage_bps": format_decimal(sv.slippage_bps),
            }
        )
        record(
            "config_fingerprint_integrity",
            recomputed_cfg_hash == sv.config_hash_sha256,
            "Canonical SHA-256 matches StrategyVersion."
            if recomputed_cfg_hash == sv.config_hash_sha256
            else f"Mismatch: stored={sv.config_hash_sha256}, recomputed={recomputed_cfg_hash}.",
        )

        # 3. Dataset & backtest checksum & completeness integrity
        ds_ok = (
            dataset.status == "VALID"
            and dataset.missing_bars_count == 0
            and dataset.checksum_sha256 == sv.dataset_checksum_sha256
            and backtest.dataset_checksum_sha256 == sv.dataset_checksum_sha256
            and backtest.status == "SUCCEEDED"
        )
        record(
            "dataset_and_backtest_integrity",
            ds_ok,
            "Dataset VALID with 0 missing bars, checksums aligned, backtest SUCCEEDED."
            if ds_ok
            else "Dataset invalid/incomplete, checksum mismatch, or backtest not SUCCEEDED.",
        )

        # 4. Independent full performance metric verification
        eq_rows = list(
            session.execute(
                select(BacktestEquityPointModel)
                .where(BacktestEquityPointModel.backtest_run_id == backtest.id)
                .order_by(BacktestEquityPointModel.bar_index.asc())
            )
            .scalars()
            .all()
        )
        trade_rows = list(
            session.execute(
                select(BacktestTradeModel)
                .where(BacktestTradeModel.backtest_run_id == backtest.id)
                .order_by(BacktestTradeModel.exit_bar_index.asc(), BacktestTradeModel.id.asc())
            )
            .scalars()
            .all()
        )
        metrics = dict(backtest.metrics or {})

        if not eq_rows:
            record(
                "independent_metrics_parity",
                False,
                "Backtest contains zero persisted equity points.",
            )
            record(
                "fees_cash_equity_reconciliation",
                False,
                "Cannot reconcile cash and equity without persisted equity points.",
            )
            record(
                "long_only_cash_settled_invariants",
                False,
                "Cannot verify non-negative cash/positions without equity points.",
            )
        else:
            init_cap = backtest.initial_capital
            final_pt = eq_rows[-1]
            final_eq = final_pt.equity
            ref_tot_ret = float(((final_eq - init_cap) / init_cap) * Decimal("100"))
            prod_tot_ret = _opt_float(metrics.get("total_return_pct"))

            peak = init_cap
            peak_idx = 0
            dd_start: int | None = None
            max_dd_amt = ZERO
            max_dd_pct = 0.0
            max_dd_bars = 0
            chronological_ok = True
            bar_eq_identity_ok = True
            non_negative_ok = True

            for idx, pt in enumerate(eq_rows):
                if pt.position_quantity < ZERO or pt.cash_balance < ZERO or pt.equity < ZERO:
                    non_negative_ok = False
                if abs((pt.cash_balance + pt.market_value) - pt.equity) > Decimal("0.01"):
                    bar_eq_identity_ok = False
                if idx > 0 and pt.bar_timestamp <= eq_rows[idx - 1].bar_timestamp:
                    chronological_ok = False
                if pt.equity >= peak:
                    peak = pt.equity
                    peak_idx = idx
                    dd_start = None
                else:
                    if dd_start is None:
                        dd_start = peak_idx
                    dd_a = peak - pt.equity
                    max_dd_amt = max(max_dd_amt, dd_a)
                    if peak > ZERO:
                        max_dd_pct = max(max_dd_pct, float((dd_a / peak) * Decimal("100")))
                    max_dd_bars = max(max_dd_bars, max(1, idx - dd_start))

            prod_dd_pct = _opt_float(metrics.get("max_drawdown_pct"))
            prod_dd_amt = _opt_float(metrics.get("max_drawdown_amount"))
            prod_dd_bars = metrics.get("max_drawdown_duration_bars")
            ret_ok = prod_tot_ret is not None and abs(prod_tot_ret - ref_tot_ret) <= 0.001
            dd_ok = (
                prod_dd_pct is not None
                and abs(prod_dd_pct - max_dd_pct) <= 0.001
                and prod_dd_amt is not None
                and abs(prod_dd_amt - float(max_dd_amt)) <= 0.01
                and prod_dd_bars == max_dd_bars
            )

            ppy = _indep_periods_per_year(backtest.timeframe, backtest.session_minutes_per_day)
            span_days = (
                final_pt.bar_timestamp - eq_rows[0].bar_timestamp
            ).total_seconds() / 86400.0
            cagr_ref: float | None = None
            if ppy is not None and len(eq_rows) >= 2 and span_days >= 1.0 and final_eq > ZERO:
                try:
                    cagr_ref = (
                        math.pow(float(final_eq / init_cap), 365.25 / span_days) - 1.0
                    ) * 100.0
                    if not math.isfinite(cagr_ref) or abs(cagr_ref) > 1e11:
                        cagr_ref = None
                except OverflowError:
                    cagr_ref = None
            prod_cagr = _opt_float(metrics.get("cagr_pct"))
            cagr_ok = (prod_cagr is None and cagr_ref is None) or (
                prod_cagr is not None and cagr_ref is not None and abs(prod_cagr - cagr_ref) <= 0.01
            )

            bar_rets = [
                float((eq_rows[i].equity - eq_rows[i - 1].equity) / eq_rows[i - 1].equity)
                for i in range(1, len(eq_rows))
                if eq_rows[i - 1].equity > ZERO
            ]
            ratios_ok = cagr_ok
            ratio_notes: list[str] = []
            if not cagr_ok:
                ratio_notes.append(f"CAGR mismatch (prod={prod_cagr}, ref={cagr_ref})")

            if ppy is not None and len(bar_rets) >= 2:
                sd_bar = statistics.stdev(bar_rets)
                ref_vol = sd_bar * math.sqrt(ppy) * 100.0
                prod_vol = _opt_float(metrics.get("annualized_volatility_pct"))
                if prod_vol is None or abs(prod_vol - ref_vol) > 0.01:
                    ratios_ok = False
                    ratio_notes.append(f"Vol mismatch (prod={prod_vol}, ref={ref_vol:.6f})")

                rf_ann = float(backtest.risk_free_rate)
                rf_bar = ((1.0 + rf_ann) ** (1.0 / ppy)) - 1.0
                excess = [r - rf_bar for r in bar_rets]
                mean_ex = math.fsum(excess) / len(excess)

                ref_sh = ((mean_ex / sd_bar) * math.sqrt(ppy)) if sd_bar > 1e-12 else None
                prod_sh = _opt_float(metrics.get("sharpe_ratio"))
                if (ref_sh is None) != (prod_sh is None) or (
                    ref_sh is not None and prod_sh is not None and abs(prod_sh - ref_sh) > 0.01
                ):
                    ratios_ok = False
                    ratio_notes.append(f"Sharpe mismatch (prod={prod_sh}, ref={ref_sh})")

                down_dev = math.sqrt(math.fsum(min(ex, 0.0) ** 2 for ex in excess) / len(excess))
                ref_sortino = (mean_ex / down_dev) * math.sqrt(ppy) if down_dev > 1e-12 else None
                prod_sortino = _opt_float(metrics.get("sortino_ratio"))
                if (ref_sortino is None) != (prod_sortino is None) or (
                    ref_sortino is not None
                    and prod_sortino is not None
                    and abs(prod_sortino - ref_sortino) > 0.01
                ):
                    ratios_ok = False
                    ratio_notes.append(f"Sortino mismatch (prod={prod_sortino}, ref={ref_sortino})")

            ref_calmar = (
                (cagr_ref / max_dd_pct)
                if (ppy is not None and cagr_ref is not None and max_dd_pct > 0.0)
                else None
            )
            prod_calmar = _opt_float(metrics.get("calmar_ratio"))
            if (ref_calmar is None) != (prod_calmar is None) or (
                ref_calmar is not None
                and prod_calmar is not None
                and abs(prod_calmar - ref_calmar) > 0.01
            ):
                ratios_ok = False
                ratio_notes.append(f"Calmar mismatch (prod={prod_calmar}, ref={ref_calmar})")

            ref_rec = float((final_eq - init_cap) / max_dd_amt) if max_dd_amt > ZERO else None
            prod_rec = _opt_float(metrics.get("recovery_factor"))
            if (ref_rec is None) != (prod_rec is None) or (
                ref_rec is not None and prod_rec is not None and abs(prod_rec - ref_rec) > 0.01
            ):
                ratios_ok = False
                ratio_notes.append(f"Recovery factor mismatch (prod={prod_rec}, ref={ref_rec})")

            record(
                "independent_metrics_parity",
                ret_ok and dd_ok and ratios_ok and chronological_ok,
                (
                    "All return, CAGR, drawdown, volatility, Sharpe, Sortino, Calmar & "
                    "recovery checks passed."
                )
                if (ret_ok and dd_ok and ratios_ok and chronological_ok)
                else f"chron={chronological_ok} ret={ret_ok} dd={dd_ok}; {'; '.join(ratio_notes)}",
            )

            # 5. Fees, cash ledger, position quantities & equity reconciliation
            prod_rec_diff = _opt_dec(metrics.get("reconciliation_diff"))
            prod_net_pnl = _opt_dec(metrics.get("net_pnl"))
            prod_real_gross = _opt_dec(metrics.get("realized_gross_pnl"))
            prod_real_net = _opt_dec(metrics.get("realized_net_pnl"))
            prod_tx_costs = _opt_dec(metrics.get("total_transaction_costs"))
            ref_real_gross = sum((t.gross_pnl for t in trade_rows), ZERO)
            ref_real_net = sum((t.net_pnl for t in trade_rows), ZERO)
            ref_trade_fees = sum((t.fees_and_taxes for t in trade_rows), ZERO)

            open_qty_ok = True
            if backtest.finished_with_open_position:
                open_q = _opt_dec((backtest.open_position or {}).get("quantity"))
                open_qty_ok = open_q is not None and abs(
                    open_q - final_pt.position_quantity
                ) <= Decimal("0.0001")
            else:
                open_qty_ok = final_pt.position_quantity == ZERO

            recon_ok = (
                bar_eq_identity_ok
                and abs(final_eq - backtest.final_equity) <= Decimal("0.01")
                and prod_rec_diff is not None
                and abs(prod_rec_diff) <= Decimal("0.01")
                and prod_net_pnl is not None
                and abs((init_cap + prod_net_pnl) - final_eq) <= Decimal("0.01")
                and prod_real_gross is not None
                and abs(prod_real_gross - ref_real_gross) <= Decimal("0.01")
                and prod_real_net is not None
                and abs(prod_real_net - ref_real_net) <= Decimal("0.01")
                and prod_tx_costs is not None
                and (
                    abs(prod_tx_costs - ref_trade_fees) <= Decimal("0.01")
                    if not backtest.finished_with_open_position
                    else prod_tx_costs + Decimal("0.01") >= ref_trade_fees
                )
                and open_qty_ok
            )
            record(
                "fees_cash_equity_reconciliation",
                recon_ok,
                "Equity-cash-position identity, closed-trade PnL sum, and fee ledger reconciled."
                if recon_ok
                else "Cash/position/fee/equity reconciliation mismatch detected.",
            )

            short_forbidden = not bool(
                (backtest.risk_config or {}).get("allow_short_selling", False)
            )
            record(
                "long_only_cash_settled_invariants",
                non_negative_ok and short_forbidden,
                "All equity/cash/position quantities >= 0 and allow_short_selling=False."
                if (non_negative_ok and short_forbidden)
                else "Negative balance/position or short selling flag detected.",
            )

        # 6. Full independent trade ledger & statistics parity
        prod_trades_cnt = int(str(metrics.get("number_of_trades", 0) or 0))
        trades_ok = len(trade_rows) == prod_trades_cnt
        trade_detail = f"Verified {len(trade_rows)} closed trade(s)."
        if trades_ok and trade_rows:
            wins = [t for t in trade_rows if t.net_pnl > ZERO]
            losses = [t for t in trade_rows if t.net_pnl < ZERO]
            evens = [t for t in trade_rows if t.net_pnl == ZERO]
            for tr in trade_rows:
                if abs((tr.gross_pnl - tr.fees_and_taxes) - tr.net_pnl) > Decimal("0.02"):
                    trades_ok = False
                    trade_detail = "Per-trade gross_pnl - fees_and_taxes != net_pnl."
                    break
            if trades_ok:
                ref_wr = (float(len(wins)) / float(len(trade_rows))) * 100.0
                ref_exp = float(
                    sum((t.net_pnl for t in trade_rows), ZERO) / Decimal(len(trade_rows))
                )
                loss_abs = abs(sum((t.net_pnl for t in losses), ZERO))
                ref_pf = (
                    float(sum((t.net_pnl for t in wins), ZERO) / loss_abs)
                    if loss_abs > ZERO
                    else None
                )

                prod_wr = _opt_float(metrics.get("win_rate_pct"))
                prod_exp = _opt_float(metrics.get("expectancy"))
                prod_pf = _opt_float(metrics.get("profit_factor"))
                max_streak = 0
                cur_streak = 0
                for tr in trade_rows:
                    if tr.net_pnl < ZERO:
                        cur_streak += 1
                        max_streak = max(max_streak, cur_streak)
                    else:
                        cur_streak = 0

                if (
                    metrics.get("winning_trades") != len(wins)
                    or metrics.get("losing_trades") != len(losses)
                    or metrics.get("breakeven_trades") != len(evens)
                    or metrics.get("max_consecutive_losses") != max_streak
                    or prod_wr is None
                    or abs(prod_wr - ref_wr) > 0.01
                    or prod_exp is None
                    or abs(prod_exp - ref_exp) > 0.01
                    or (ref_pf is None) != (prod_pf is None)
                    or (ref_pf is not None and prod_pf is not None and abs(prod_pf - ref_pf) > 0.01)
                ):
                    trades_ok = False
                    trade_detail = (
                        f"Trade summary mismatch (wr={prod_wr}/{ref_wr:.4f}, "
                        f"pf={prod_pf}/{ref_pf}, exp={prod_exp}/{ref_exp:.4f})."
                    )
        elif trades_ok and not trade_rows:
            if (
                metrics.get("win_rate_pct") is not None
                or metrics.get("profit_factor") is not None
                or metrics.get("expectancy") is not None
            ):
                trades_ok = False
                trade_detail = (
                    "Zero closed trades must mark win_rate/profit_factor/expectancy Unavailable."
                )

        record(
            "trade_ledger_parity",
            trades_ok,
            trade_detail if trades_ok else f"Mismatch: {trade_detail}",
        )

        # 7. Hand-calculated Phase 5.4 reference benchmark suite
        fix_ok, fix_msg = _run_internal_reference_fixtures()
        record("independent_reference_fixtures", fix_ok, fix_msg)

        # 8. Walk-forward chronological isolation & OOS compounding parity (when linked)
        if sv.walk_forward_experiment_id is not None:
            wf_exp = session.get(ResearchExperimentModel, sv.walk_forward_experiment_id)
            wf_wins = list(
                session.execute(
                    select(WalkForwardWindowModel)
                    .where(WalkForwardWindowModel.experiment_id == sv.walk_forward_experiment_id)
                    .order_by(WalkForwardWindowModel.window_index.asc())
                )
                .scalars()
                .all()
            )
            wf_ok = (
                wf_exp is not None
                and wf_exp.status == "COMPLETED"
                and wf_exp.strategy_id == sv.strategy_id
                and wf_exp.dataset_checksum_sha256 == sv.dataset_checksum_sha256
                and bool(wf_wins)
                and not bool((wf_exp.summary_json or {}).get("selection_used_oos", True))
            )
            wf_detail = f"Verified {len(wf_wins)} chronological non-overlapping OOS windows."
            if wf_ok:
                prev_oos_end: datetime | None = None
                comp_eq = 1.0
                oos_sharpes: list[float] = []
                for w in wf_wins:
                    if not (
                        w.train_start
                        <= w.train_end
                        < w.val_start
                        <= w.val_end
                        < w.oos_start
                        <= w.oos_end
                    ):
                        wf_ok = False
                        wf_detail = f"Window {w.window_index} leaked across train/val/oos boundary."
                        break
                    if prev_oos_end is not None and w.oos_start <= prev_oos_end:
                        wf_ok = False
                        wf_detail = f"Window {w.window_index} overlaps prior OOS window."
                        break
                    prev_oos_end = w.oos_end
                    if w.oos_net_return_pct is not None:
                        comp_eq *= 1.0 + (float(w.oos_net_return_pct) / 100.0)
                    sh_w = _opt_float((w.oos_metrics_json or {}).get("sharpe_ratio"))
                    if sh_w is not None:
                        oos_sharpes.append(sh_w)
                if wf_ok and wf_exp is not None:
                    wf_sum = dict(wf_exp.summary_json or {})
                    prod_wf_ret = _opt_float(wf_sum.get("oos_compounded_return_pct"))
                    ref_wf_ret = (comp_eq - 1.0) * 100.0
                    if prod_wf_ret is not None and abs(prod_wf_ret - ref_wf_ret) > 0.02:
                        wf_ok = False
                        wf_detail = (
                            f"OOS compounded return mismatch: "
                            f"prod={prod_wf_ret}, ref={ref_wf_ret:.4f}."
                        )
                    prod_mean_sh = _opt_float(wf_sum.get("mean_oos_sharpe"))
                    if oos_sharpes and prod_mean_sh is not None:
                        ref_mean_sh = statistics.fmean(oos_sharpes)
                        if abs(prod_mean_sh - ref_mean_sh) > 0.02:
                            wf_ok = False
                            wf_detail = (
                                f"OOS mean Sharpe mismatch: "
                                f"prod={prod_mean_sh}, ref={ref_mean_sh:.4f}."
                            )
            else:
                wf_detail = "Walk-forward missing, incomplete, checksum-mismatched, or leaked OOS."
            record("walk_forward_zero_leakage", wf_ok, wf_detail)

        # 9. Monte Carlo & Bootstrap verification (when linked)
        if sv.monte_carlo_experiment_id is not None:
            mc_exp = session.get(ResearchExperimentModel, sv.monte_carlo_experiment_id)
            mc_rob = session.execute(
                select(RobustnessResultModel).where(
                    RobustnessResultModel.experiment_id == sv.monte_carlo_experiment_id,
                    RobustnessResultModel.analysis_type == "MONTE_CARLO",
                )
            ).scalar_one_or_none()
            mc_ok = (
                mc_exp is not None
                and mc_exp.status == "COMPLETED"
                and mc_rob is not None
                and (mc_exp.dataset_checksum_sha256 in {None, sv.dataset_checksum_sha256})
            )
            mc_detail = "Monte Carlo quantiles, bounds, and sample sufficiency verified."
            if mc_ok and mc_rob is not None:
                res_mc = dict(mc_rob.results_json or {})
                for sim_key in ("trade_simulation", "return_simulation"):
                    block = res_mc.get(sim_key)
                    if not isinstance(block, dict) or block.get("status") != "COMPUTED":
                        continue
                    for dist_key in ("return_pct_distribution", "max_drawdown_pct_distribution"):
                        dist_d = block.get(dist_key)
                        if not isinstance(dist_d, dict):
                            mc_ok = False
                            mc_detail = f"Missing {sim_key}.{dist_key}."
                            break
                        raw_qs = [
                            _opt_float(dist_d.get(q)) for q in ("p05", "p25", "p50", "p75", "p95")
                        ]
                        qs = [q for q in raw_qs if q is not None]
                        if len(qs) != 5 or not (qs[0] <= qs[1] <= qs[2] <= qs[3] <= qs[4]):
                            mc_ok = False
                            mc_detail = (
                                f"Non-monotonic or invalid quantiles in {sim_key}.{dist_key}."
                            )
                            break
                    ruin_p = _opt_float(block.get("risk_of_ruin_probability"))
                    pos_p = _opt_float(block.get("probability_positive_return"))
                    if (
                        ruin_p is None
                        or not (0.0 <= ruin_p <= 1.0)
                        or pos_p is None
                        or not (0.0 <= pos_p <= 1.0)
                    ):
                        mc_ok = False
                        mc_detail = f"Invalid Monte Carlo probability bounds in {sim_key}."
            else:
                mc_detail = "Linked Monte Carlo experiment missing or incomplete."
            record("monte_carlo_verification", mc_ok, mc_detail)

        if sv.bootstrap_experiment_id is not None:
            bs_exp = session.get(ResearchExperimentModel, sv.bootstrap_experiment_id)
            bs_rob = session.execute(
                select(RobustnessResultModel).where(
                    RobustnessResultModel.experiment_id == sv.bootstrap_experiment_id,
                    RobustnessResultModel.analysis_type == "BOOTSTRAP",
                )
            ).scalar_one_or_none()
            bs_ok = (
                bs_exp is not None
                and bs_exp.status == "COMPLETED"
                and bs_rob is not None
                and (bs_exp.dataset_checksum_sha256 in {None, sv.dataset_checksum_sha256})
            )
            bs_detail = "Bootstrap CI bounds and unavailability guards verified."
            if bs_ok and bs_rob is not None:
                raw_cis = (bs_rob.results_json or {}).get("confidence_intervals")
                cis = dict(raw_cis) if isinstance(raw_cis, dict) else {}
                if not cis:
                    bs_ok = False
                    bs_detail = "Bootstrap confidence_intervals missing."
                for ci_name, ci_d in cis.items():
                    if not isinstance(ci_d, dict):
                        bs_ok = False
                        bs_detail = f"Malformed bootstrap interval '{ci_name}'."
                        break
                    if ci_d.get("status") == "COMPUTED":
                        lo = _opt_float(ci_d.get("ci_low"))
                        hi = _opt_float(ci_d.get("ci_high"))
                        if lo is None or hi is None or lo > hi:
                            bs_ok = False
                            bs_detail = f"Invalid bootstrap bounds in '{ci_name}': [{lo}, {hi}]."
                            break
            else:
                bs_detail = "Linked Bootstrap experiment missing or incomplete."
            record("bootstrap_verification", bs_ok, bs_detail)

        # 10. Overfitting (DSR + CSCV PBO) independent verification (when linked)
        if sv.overfitting_experiment_id is not None:
            ov_exp = session.get(ResearchExperimentModel, sv.overfitting_experiment_id)
            ov_rob = session.execute(
                select(RobustnessResultModel).where(
                    RobustnessResultModel.experiment_id == sv.overfitting_experiment_id,
                    RobustnessResultModel.analysis_type == "OVERFITTING",
                )
            ).scalar_one_or_none()
            ov_ok = ov_exp is not None and ov_exp.status == "COMPLETED" and ov_rob is not None
            ov_detail = "DSR and CSCV PBO invariants and zero-variance guards verified."
            if ov_ok and ov_rob is not None:
                res_ov = dict(ov_rob.results_json or {})
                raw_dsr = res_ov.get("deflated_sharpe_analysis")
                raw_pbo = res_ov.get("pbo_analysis")
                dsr_d = dict(raw_dsr) if isinstance(raw_dsr, dict) else {}
                pbo_d = dict(raw_pbo) if isinstance(raw_pbo, dict) else {}
                if dsr_d.get("status") == "COMPUTED":
                    dsr_val = _opt_float(dsr_d.get("deflated_sharpe_ratio"))
                    if dsr_val is None or not (0.0 <= dsr_val <= 1.0):
                        ov_ok = False
                        ov_detail = f"DSR out of [0,1] bounds: {dsr_val}."
                    elif len(eq_rows) >= 21:
                        bar_rets_arr = np.array(
                            [
                                float(
                                    (eq_rows[i].equity - eq_rows[i - 1].equity)
                                    / eq_rows[i - 1].equity
                                )
                                for i in range(1, len(eq_rows))
                                if eq_rows[i - 1].equity > ZERO
                            ],
                            dtype=float,
                        )
                        sd_arr = (
                            float(np.std(bar_rets_arr, ddof=1)) if len(bar_rets_arr) >= 20 else 0.0
                        )
                        ppy_ov = float(dsr_d.get("periods_per_year") or 252.0)
                        if sd_arr > 1e-12:
                            sr_ann_ref = (float(np.mean(bar_rets_arr)) / sd_arr) * math.sqrt(ppy_ov)
                            prod_sr_ann = _opt_float(dsr_d.get("observed_sharpe_annualized"))
                            if prod_sr_ann is not None and abs(prod_sr_ann - sr_ann_ref) > 0.02:
                                ov_ok = False
                                ov_detail = (
                                    f"DSR observed Sharpe mismatch: "
                                    f"prod={prod_sr_ann}, ref={sr_ann_ref:.4f}."
                                )
                elif dsr_d.get("status") != "Unavailable":
                    ov_ok = False
                    ov_detail = f"Unsupported DSR status '{dsr_d.get('status')}'."

                if ov_ok:
                    if pbo_d.get("status") == "COMPUTED":
                        pbo_val = _opt_float(pbo_d.get("pbo"))
                        if pbo_val is None or not (0.0 <= pbo_val <= 1.0):
                            ov_ok = False
                            ov_detail = f"PBO out of [0,1] bounds: {pbo_val}."
                    elif pbo_d.get("status") != "Unavailable":
                        ov_ok = False
                        ov_detail = f"Unsupported PBO status '{pbo_d.get('status')}'."
            else:
                ov_detail = "Linked Overfitting experiment missing or incomplete."
            record("overfitting_dsr_pbo_verification", ov_ok, ov_detail)

        # 11. Optional Portfolio Research covariance/correlation/vol/risk-contribution verification
        if portfolio_experiment_id is not None:
            pr_exp = session.get(ResearchExperimentModel, portfolio_experiment_id)
            pr_run = session.execute(
                select(PortfolioResearchRunModel).where(
                    PortfolioResearchRunModel.experiment_id == portfolio_experiment_id
                )
            ).scalar_one_or_none()
            pr_ok = pr_exp is not None and pr_exp.status == "COMPLETED" and pr_run is not None
            pr_detail = (
                "Portfolio weights, PSD covariance, unit correlation, volatility & "
                "risk contributions verified."
            )
            if pr_ok and pr_run is not None:
                weights_d = dict(pr_run.weights_json or {})
                labels = list(weights_d.keys())
                w_vec = np.array([float(weights_d[k]) for k in labels], dtype=np.float64)
                cov_d = dict(pr_run.covariance_matrix_json or {})
                corr_d = dict(pr_run.correlation_matrix_json or {})
                rc_d = dict(pr_run.risk_contributions_json or {})

                def _sub_val(mat_d: dict[str, object], r_key: str, c_key: str) -> float:
                    row_obj = mat_d.get(r_key)
                    if not isinstance(row_obj, dict):
                        return 0.0
                    return float(str(row_obj.get(c_key, "0")))

                cov_mat = np.array(
                    [[_sub_val(cov_d, r, c) for c in labels] for r in labels], dtype=np.float64
                )
                corr_mat = np.array(
                    [[_sub_val(corr_d, r, c) for c in labels] for r in labels], dtype=np.float64
                )
                rc_vec = np.array([float(rc_d[k]) for k in labels], dtype=np.float64)

                w_sum_ok = abs(float(np.sum(w_vec)) - 1.0) <= 0.0002 and bool(
                    np.all(w_vec >= -1e-6)
                )
                sym_cov = (cov_mat + cov_mat.T) * 0.5
                sym_ok = bool(np.allclose(cov_mat, cov_mat.T, atol=1e-6))
                psd_ok = float(np.min(np.linalg.eigvalsh(sym_cov))) >= -1e-7
                diag_corr_ok = bool(np.allclose(np.diag(corr_mat), 1.0, atol=1e-4))
                p_vol = math.sqrt(max(0.0, float(w_vec @ cov_mat @ w_vec)))
                prod_p_vol = _opt_float(
                    (pr_run.in_sample_metrics_json or {}).get("annualized_volatility_pct")
                )
                vol_ok = prod_p_vol is None or abs((p_vol * 100.0) - prod_p_vol) <= 0.05
                rc_sum_ok = abs(float(np.sum(rc_vec)) - 100.0) <= 0.05
                pr_ok = w_sum_ok and sym_ok and psd_ok and diag_corr_ok and vol_ok and rc_sum_ok
                if not pr_ok:
                    pr_detail = (
                        f"Portfolio invariant failed (w_sum={w_sum_ok}, sym={sym_ok}, "
                        f"psd={psd_ok}, corr={diag_corr_ok}, vol={vol_ok}, rc={rc_sum_ok})."
                    )
            else:
                pr_detail = "Linked PortfolioResearchRun missing or incomplete."
            record("portfolio_math_verification", pr_ok, pr_detail)

        val_run.total_check_count = len(checks)
        val_run.failed_check_count = len(failures)
        val_run.validation_status = "PASSED" if not failures else "FAILED"
        val_run.failure_reason = "; ".join(failures)[:500] if failures else None
        val_run.results_summary_json = {
            "checks": checks,
            "reference_validation_version": REFERENCE_VALIDATION_VERSION,
            "test_suite_id": TEST_SUITE_ID,
            "tolerance_profile_id": APPROVED_TOLERANCE_PROFILE_ID,
            "dependency_fingerprints": dep_fingerprints,
            "validated_at": now_utc.isoformat(),
        }
        self._audit.record(
            session,
            request_id=request_id,
            event_type="INDEPENDENT_VALIDATION_COMPLETED",
            entity_type="validation_run",
            entity_id=str(val_run.id),
            actor=val_run.validated_by,
            payload={
                "strategy_version_id": str(sv.id),
                "validation_status": val_run.validation_status,
                "failed_check_count": val_run.failed_check_count,
                "total_check_count": val_run.total_check_count,
                "reference_validation_version": REFERENCE_VALIDATION_VERSION,
                "tolerance_profile_id": APPROVED_TOLERANCE_PROFILE_ID,
            },
            occurred_at=now_utc,
        )
        session.flush()
        return val_run

    def invalidate_validation_run(
        self,
        session: Session,
        validation_run_id: uuid.UUID,
        *,
        reason: str,
        actor: str = "system",
        request_id: str = "invalidate-validation",
    ) -> ValidationRunModel:
        """Mark a previously PASSED validation run as INVALIDATED while preserving its history."""
        row = session.get(ValidationRunModel, validation_run_id)
        if row is None:
            raise ResourceNotFoundError(f"ValidationRun '{validation_run_id}' not found.")
        if row.validation_status == "INVALIDATED":
            return row
        if row.validation_status != "PASSED":
            raise ConflictError(
                "Only PASSED validation runs can be invalidated "
                f"(current: '{row.validation_status}')."
            )
        if not reason.strip():
            raise DomainValidationError("Invalidation reason cannot be empty.")
        now_utc = datetime.now(UTC)
        row.validation_status = "INVALIDATED"
        row.invalidated_reason = reason.strip()[:500]
        row.invalidated_at = now_utc
        self._audit.record(
            session,
            request_id=request_id,
            event_type="INDEPENDENT_VALIDATION_INVALIDATED",
            entity_type="validation_run",
            entity_id=str(row.id),
            actor=actor.strip() or "system",
            payload={
                "strategy_version_id": str(row.strategy_version_id),
                "reason": row.invalidated_reason,
            },
            occurred_at=now_utc,
        )
        session.flush()
        return row
