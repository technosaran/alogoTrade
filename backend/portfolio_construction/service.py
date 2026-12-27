"""Phase 10 portfolio construction, optimization, risk budgeting & comparison service."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal
import hashlib
import json
import math
import uuid

import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.backtesting.metrics import compute_periods_per_year
from backend.core.config import Settings
from backend.core.exceptions import DomainValidationError, ResourceNotFoundError
from backend.core.money import ZERO, format_decimal, round_money
from backend.execution.fees import FeeScheduleService
from backend.market_data.corporate_actions import CorporateActionRegistryService
from backend.monitoring.audit import AuditService
from backend.portfolio_construction.models_and_math import (
    COVARIANCE_METHODS,
    EXPECTED_RETURN_METHODS,
    OPTIMIZATION_METHODS,
    ConstituentSpec,
    SolverResult,
    compute_performance_summary,
    compute_risk_budget_decomposition,
    estimate_covariance_matrix,
    estimate_expected_returns,
    solve_portfolio_weights,
)
from backend.risk.advanced_metrics import AdvancedRiskMetricsService
from backend.risk.limits import PortfolioRiskLimitService
from backend.risk.portfolio_intelligence import PortfolioIntelligenceService
from backend.storage.models.instruments import InstrumentModel
from backend.storage.models.market_data import OhlcvBarModel
from backend.storage.models.portfolio import PortfolioAccountModel
from backend.storage.models.portfolio_construction import (
    PortfolioConstructionConfigModel,
    PortfolioConstructionRunModel,
)
from backend.storage.models.research import BacktestEquityPointModel, BacktestRunModel

_PCT_HUNDRED = Decimal("100")
_REBAL_FREQS: frozenset[str] = frozenset({"WEEKLY", "MONTHLY", "QUARTERLY", "THRESHOLD", "HYBRID"})


def _ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _safe_dec(val: float | None) -> str | None:
    if val is None or not math.isfinite(val) or abs(val) > 1e11:
        return None
    return format_decimal(round_money(Decimal(f"{val:.12g}")))


class PortfolioConstructionService:
    """Orchestrates reproducible portfolio construction, risk budgeting & comparison."""

    def __init__(self, *, settings: Settings) -> None:
        self._settings = settings
        self._ca = CorporateActionRegistryService()
        self._intel = PortfolioIntelligenceService(settings=settings)
        self._metrics = AdvancedRiskMetricsService(settings=settings)
        self._limits = PortfolioRiskLimitService(settings=settings)
        self._fees = FeeScheduleService()
        self._audit = AuditService()

    def upsert_config(
        self,
        session: Session,
        account_id: uuid.UUID,
        *,
        name: str,
        cash_reserve_pct: Decimal = Decimal("0.05"),
        max_position_pct: Decimal = Decimal("0.35"),
        max_sector_pct: Decimal = Decimal("0.50"),
        rebalance_frequency: str = "MONTHLY",
        rebalance_threshold_pct: Decimal = Decimal("0.05"),
        min_trade_value: Decimal = Decimal("1000"),
        slippage_bps: Decimal = Decimal("5"),
        lookback_days: int = 60,
        min_observations: int = 20,
        estimation_ratio: Decimal = Decimal("0.70"),
        covariance_method: str = "LEDOIT_WOLF_SHRINKAGE",
        expected_return_method: str = "NONE",
        config_json: dict[str, object] | None = None,
        updated_by: str = "system_operator",
        request_id: str = "p10-config",
    ) -> dict[str, object]:
        """Persist or version a portfolio construction configuration."""
        account = session.get(PortfolioAccountModel, account_id)
        if account is None:
            raise ResourceNotFoundError(f"Portfolio account '{account_id}' not found.")
        clean_name = name.strip()
        if not clean_name:
            raise DomainValidationError("Configuration name must be non-empty.")
        clean_freq = rebalance_frequency.strip().upper()
        if clean_freq not in _REBAL_FREQS:
            raise DomainValidationError(f"Invalid rebalance_frequency '{rebalance_frequency}'.")
        clean_cov = covariance_method.strip().upper()
        if clean_cov not in COVARIANCE_METHODS:
            raise DomainValidationError(f"Invalid covariance_method '{covariance_method}'.")
        clean_ret = expected_return_method.strip().upper()
        if clean_ret not in EXPECTED_RETURN_METHODS:
            raise DomainValidationError(
                f"Invalid expected_return_method '{expected_return_method}'."
            )
        if not (ZERO <= cash_reserve_pct < Decimal("1")):
            raise DomainValidationError("cash_reserve_pct must be in [0, 1).")
        if not (ZERO < max_position_pct <= Decimal("1")):
            raise DomainValidationError("max_position_pct must be in (0, 1].")
        if not (ZERO < max_sector_pct <= Decimal("1")):
            raise DomainValidationError("max_sector_pct must be in (0, 1].")
        if not (ZERO <= rebalance_threshold_pct <= Decimal("1")):
            raise DomainValidationError("rebalance_threshold_pct must be in [0, 1].")
        if min_trade_value < ZERO:
            raise DomainValidationError("min_trade_value cannot be negative.")
        if not (ZERO <= slippage_bps <= Decimal("500")):
            raise DomainValidationError("slippage_bps must be in [0, 500].")
        if lookback_days < 20 or min_observations < 10:
            raise DomainValidationError("lookback_days >= 20 and min_observations >= 10 required.")
        if not (Decimal("0.20") < estimation_ratio < Decimal("0.95")):
            raise DomainValidationError("estimation_ratio must be in (0.20, 0.95).")

        row = session.execute(
            select(PortfolioConstructionConfigModel).where(
                PortfolioConstructionConfigModel.account_id == account_id,
                PortfolioConstructionConfigModel.name == clean_name,
            )
        ).scalar_one_or_none()
        now_utc = datetime.now(UTC)
        if row is None:
            row = PortfolioConstructionConfigModel(
                account_id=account_id,
                name=clean_name,
                version=1,
                cash_reserve_pct=cash_reserve_pct,
                max_position_pct=max_position_pct,
                max_sector_pct=max_sector_pct,
                rebalance_frequency=clean_freq,
                rebalance_threshold_pct=rebalance_threshold_pct,
                min_trade_value=min_trade_value,
                slippage_bps=slippage_bps,
                lookback_days=lookback_days,
                min_observations=min_observations,
                estimation_ratio=estimation_ratio,
                covariance_method=clean_cov,
                expected_return_method=clean_ret,
                config_json=dict(config_json or {}),
                updated_by=updated_by.strip() or "system_operator",
                updated_at=now_utc,
            )
            session.add(row)
        else:
            row.version += 1
            row.cash_reserve_pct = cash_reserve_pct
            row.max_position_pct = max_position_pct
            row.max_sector_pct = max_sector_pct
            row.rebalance_frequency = clean_freq
            row.rebalance_threshold_pct = rebalance_threshold_pct
            row.min_trade_value = min_trade_value
            row.slippage_bps = slippage_bps
            row.lookback_days = lookback_days
            row.min_observations = min_observations
            row.estimation_ratio = estimation_ratio
            row.covariance_method = clean_cov
            row.expected_return_method = clean_ret
            row.config_json = dict(config_json or {})
            row.updated_by = updated_by.strip() or "system_operator"
            row.updated_at = now_utc
        session.flush()

        payload = self._config_dict(row)
        self._audit.record(
            session,
            request_id=request_id,
            event_type="PORTFOLIO_CONSTRUCTION_CONFIG_SAVED",
            entity_type="portfolio_construction_config",
            entity_id=str(row.id),
            actor=row.updated_by,
            payload=payload,
        )
        return payload

    def list_configs(self, session: Session, account_id: uuid.UUID) -> list[dict[str, object]]:
        """List saved portfolio construction configurations for an account."""
        account = session.get(PortfolioAccountModel, account_id)
        if account is None:
            raise ResourceNotFoundError(f"Portfolio account '{account_id}' not found.")
        rows = list(
            session.execute(
                select(PortfolioConstructionConfigModel)
                .where(PortfolioConstructionConfigModel.account_id == account_id)
                .order_by(PortfolioConstructionConfigModel.updated_at.desc())
            )
            .scalars()
            .all()
        )
        return [self._config_dict(r) for r in rows]

    @staticmethod
    def _config_dict(row: PortfolioConstructionConfigModel) -> dict[str, object]:
        return {
            "id": str(row.id),
            "account_id": str(row.account_id),
            "name": row.name,
            "version": row.version,
            "cash_reserve_pct": format_decimal(row.cash_reserve_pct),
            "max_position_pct": format_decimal(row.max_position_pct),
            "max_sector_pct": format_decimal(row.max_sector_pct),
            "rebalance_frequency": row.rebalance_frequency,
            "rebalance_threshold_pct": format_decimal(row.rebalance_threshold_pct),
            "min_trade_value": format_decimal(row.min_trade_value),
            "slippage_bps": format_decimal(row.slippage_bps),
            "lookback_days": row.lookback_days,
            "min_observations": row.min_observations,
            "estimation_ratio": format_decimal(row.estimation_ratio),
            "covariance_method": row.covariance_method,
            "expected_return_method": row.expected_return_method,
            "config_json": row.config_json,
            "updated_by": row.updated_by,
            "updated_at": _ensure_utc(row.updated_at).isoformat(),
        }

    def _resolve_constituents(
        self,
        session: Session,
        account: PortfolioAccountModel,
        raw_constituents: Sequence[dict[str, object]],
    ) -> list[ConstituentSpec]:
        """Resolve and validate instrument + strategy sleeve specifications."""
        if not raw_constituents:
            raise DomainValidationError("Provide at least 1 portfolio constituent.")
        specs: list[ConstituentSpec] = []
        seen_keys: set[str] = set()
        for idx, item in enumerate(raw_constituents):
            inst_id = uuid.UUID(str(item["instrument_id"]))
            inst = session.get(InstrumentModel, inst_id)
            if inst is None:
                raise ResourceNotFoundError(f"Instrument '{inst_id}' not found.")
            if inst.currency.upper() != account.base_currency.upper():
                raise DomainValidationError(
                    f"Instrument '{inst.exchange}:{inst.symbol}' currency '{inst.currency}' "
                    f"mismatches account base_currency '{account.base_currency}'."
                )
            strat_raw = item.get("strategy_id")
            strat_id = (
                str(strat_raw).strip() if isinstance(strat_raw, str) and strat_raw.strip() else None
            )
            bt_raw = item.get("backtest_run_id")
            bt_id = uuid.UUID(str(bt_raw)) if bt_raw is not None else None
            key = f"{strat_id}:{inst.id}" if strat_id is not None else f"inst:{inst.id}"
            if key in seen_keys:
                key = f"{key}#{idx + 1}"
            seen_keys.add(key)

            label = (
                f"{strat_id} @ {inst.exchange}:{inst.symbol}"
                if strat_id is not None
                else f"{inst.exchange}:{inst.symbol}"
            )
            min_w = Decimal(str(item["min_weight"])) if item.get("min_weight") is not None else ZERO
            max_w = (
                Decimal(str(item["max_weight"]))
                if item.get("max_weight") is not None
                else Decimal("1")
            )
            if min_w < ZERO or max_w > Decimal("1") or min_w > max_w:
                raise DomainValidationError(
                    f"Invalid weight bounds [{min_w}, {max_w}] for '{label}'."
                )
            exp_ret_raw = item.get("expected_return_override")
            exp_ret = Decimal(str(exp_ret_raw)) if exp_ret_raw is not None else None
            rb_raw = item.get("target_risk_budget")
            rb_val = Decimal(str(rb_raw)) if rb_raw is not None else None
            if rb_val is not None and rb_val < ZERO:
                raise DomainValidationError(f"target_risk_budget cannot be negative for '{label}'.")

            specs.append(
                ConstituentSpec(
                    key=key,
                    label=label,
                    instrument_id=inst.id,
                    symbol=inst.symbol,
                    exchange=inst.exchange,
                    sector=(inst.sector or "UNCLASSIFIED").upper(),
                    strategy_id=strat_id,
                    backtest_run_id=bt_id,
                    min_weight=min_w,
                    max_weight=max_w,
                    expected_return_override=exp_ret,
                    target_risk_budget=rb_val,
                )
            )
        return specs

    def _load_validated_return_matrix(
        self,
        session: Session,
        constituents: Sequence[ConstituentSpec],
        *,
        eval_now: datetime,
        lookback_days: int,
        min_observations: int,
    ) -> tuple[np.ndarray, list[datetime], float, str, list[str]]:
        """Load synchronized, corporate-action-adjusted daily returns strictly <= eval_now."""
        warnings: list[str] = []
        series_by_key: dict[str, dict[datetime, float]] = {}
        calendars: set[str] = set()
        timezones: set[str] = set()

        for c in constituents:
            inst = session.get(InstrumentModel, c.instrument_id)
            if inst is None:
                raise ResourceNotFoundError(f"Instrument '{c.instrument_id}' not found.")
            calendars.add(inst.calendar_code)
            timezones.add(inst.timezone)

            if c.backtest_run_id is not None:
                bt_run = session.get(BacktestRunModel, c.backtest_run_id)
                if bt_run is None:
                    raise ResourceNotFoundError(f"Backtest run '{c.backtest_run_id}' not found.")
                if bt_run.instrument_id != c.instrument_id:
                    raise DomainValidationError(
                        f"Backtest run '{bt_run.id}' instrument does not match '{c.label}'."
                    )
                if bt_run.timeframe.strip() != "1d":
                    raise DomainValidationError(
                        f"Backtest run '{bt_run.id}' uses '{bt_run.timeframe}'; Phase 10 requires "
                        "daily ('1d') synchronized returns."
                    )
                pts = list(
                    session.execute(
                        select(BacktestEquityPointModel)
                        .where(
                            BacktestEquityPointModel.backtest_run_id == bt_run.id,
                            BacktestEquityPointModel.bar_timestamp <= eval_now,
                        )
                        .order_by(BacktestEquityPointModel.bar_index.asc())
                    )
                    .scalars()
                    .all()
                )
                r_map: dict[datetime, float] = {}
                for i in range(1, len(pts)):
                    p0 = float(pts[i - 1].equity)
                    p1 = float(pts[i].equity)
                    if p0 > 0 and p1 > 0:
                        ret = (p1 - p0) / p0
                        if math.isfinite(ret):
                            r_map[_ensure_utc(pts[i].bar_timestamp)] = ret
                series_by_key[c.key] = r_map
                continue

            # Instrument daily bars strictly <= eval_now with verified PIT corporate actions
            raw_bars = list(
                session.execute(
                    select(OhlcvBarModel)
                    .where(
                        OhlcvBarModel.instrument_id == c.instrument_id,
                        OhlcvBarModel.timeframe == "1d",
                        OhlcvBarModel.bar_timestamp <= eval_now,
                    )
                    .order_by(OhlcvBarModel.bar_timestamp.desc())
                    .limit(max(lookback_days + 2, 120))
                )
                .scalars()
                .all()
            )
            raw_bars.reverse()
            if len(raw_bars) < 2:
                raise DomainValidationError(
                    f"Insufficient daily ('1d') market bars for '{c.label}' <= "
                    f"{eval_now.isoformat()}."
                )
            if any(b.is_adjusted for b in raw_bars):
                raise DomainValidationError(
                    f"Pre-adjusted bars on '{c.label}' lack verifiable PIT total-return provenance."
                )

            adj = self._ca.compute_adjusted_series(
                session,
                c.instrument_id,
                timeframe="1d",
                start=_ensure_utc(raw_bars[0].bar_timestamp),
                end=eval_now,
                include_dividends=True,
                eligibility_policy="VERIFIED_ONLY",
                cutoff_mode="POINT_IN_TIME",
            )
            if not adj.bars:
                raise DomainValidationError(f"No adjusted bars produced for '{c.label}'.")
            eff_cutoff = adj.ca_cutoff_date or adj.bars[-1].local_date
            in_win_unver = [e for e in adj.excluded_actions if e.ex_date <= eff_cutoff]
            if not adj.adjustment_available or adj.unavailable_actions or in_win_unver:
                raise DomainValidationError(
                    f"Verified corporate-action adjustment unavailable for '{c.label}' "
                    f"(excluded={len(in_win_unver)}, unavailable={len(adj.unavailable_actions)})."
                )
            r_map = {}
            for i in range(1, len(adj.bars)):
                p0 = float(adj.bars[i - 1].adjusted_close)
                p1 = float(adj.bars[i].adjusted_close)
                if p0 > 0 and p1 > 0:
                    ret = (p1 - p0) / p0
                    if math.isfinite(ret):
                        r_map[_ensure_utc(adj.bars[i].bar_timestamp)] = ret
            series_by_key[c.key] = r_map

        if len(calendars) > 1 or len(timezones) > 1:
            warnings.append(
                f"Universe spans multiple calendars/timezones ({sorted(calendars)}); "
                "using strict inner-join timestamp synchronization without forward-filling."
            )

        common_ts = sorted(set.intersection(*(set(m.keys()) for m in series_by_key.values())))
        if len(common_ts) > lookback_days:
            common_ts = common_ts[-lookback_days:]

        if len(common_ts) < min_observations:
            raise DomainValidationError(
                f"Insufficient synchronized return observations ({len(common_ts)} < "
                f"{min_observations} required) <= {eval_now.isoformat()}."
            )

        mat = np.asarray(
            [[series_by_key[c.key][ts] for c in constituents] for ts in common_ts],
            dtype=float,
        )
        if not np.all(np.isfinite(mat)):
            raise DomainValidationError("Synchronized return matrix contains non-finite values.")

        ppy_pair = compute_periods_per_year("1d")
        ppy = float(ppy_pair[0]) if ppy_pair is not None else 252.0
        ann_note = ppy_pair[1] if ppy_pair is not None else "252 trading sessions"
        return mat, common_ts, ppy, ann_note, warnings

    def run_construction(
        self,
        session: Session,
        account_id: uuid.UUID,
        *,
        run_name: str,
        constituents_raw: Sequence[dict[str, object]],
        optimization_method: str = "RISK_PARITY",
        covariance_method: str = "LEDOIT_WOLF_SHRINKAGE",
        expected_return_method: str = "NONE",
        cash_reserve_pct: Decimal = Decimal("0.05"),
        max_position_pct: Decimal = Decimal("0.40"),
        max_sector_pct: Decimal = Decimal("0.60"),
        sector_limits: dict[str, Decimal] | None = None,
        risk_free_rate: Decimal = ZERO,
        risk_aversion: Decimal | None = None,
        lookback_days: int = 60,
        min_observations: int = 20,
        estimation_ratio: Decimal = Decimal("0.70"),
        user_weights: dict[str, Decimal] | None = None,
        config_id: uuid.UUID | None = None,
        as_of_utc: datetime | None = None,
        persist: bool = True,
        idempotency_key: str | None = None,
        request_id: str = "p10-construct",
    ) -> dict[str, object]:
        """Execute reproducible portfolio construction, risk budgeting & OOS validation."""
        eval_now = _ensure_utc(as_of_utc) if as_of_utc is not None else datetime.now(UTC)
        account = session.get(PortfolioAccountModel, account_id)
        if account is None:
            raise ResourceNotFoundError(f"Portfolio account '{account_id}' not found.")

        clean_name = run_name.strip()
        if not clean_name:
            raise DomainValidationError("run_name must be non-empty.")

        clean_method = optimization_method.strip().upper()
        if clean_method not in (*OPTIMIZATION_METHODS, "USER_DEFINED"):
            raise DomainValidationError(f"Unsupported optimization_method '{optimization_method}'.")

        eff_key = (
            idempotency_key.strip()
            if idempotency_key and idempotency_key.strip()
            else f"p10-run-{uuid.uuid4()}"
        )
        if persist:
            existing = session.execute(
                select(PortfolioConstructionRunModel).where(
                    PortfolioConstructionRunModel.idempotency_key == eff_key
                )
            ).scalar_one_or_none()
            if existing is not None:
                return dict(existing.result_json)

        constituents = self._resolve_constituents(session, account, constituents_raw)
        mat, common_ts, ppy, ann_note, load_warnings = self._load_validated_return_matrix(
            session,
            constituents,
            eval_now=eval_now,
            lookback_days=lookback_days,
            min_observations=min_observations,
        )

        n_total = len(common_ts)
        split_idx = max(10, int(n_total * float(estimation_ratio)))
        if n_total - split_idx < 5:
            split_idx = max(10, n_total - 5)
        est_mat = mat[:split_idx, :]
        oos_mat = mat[split_idx:, :]

        cov_est = estimate_covariance_matrix(
            est_mat, method=covariance_method, periods_per_year=ppy
        )
        exp_est = estimate_expected_returns(
            est_mat,
            cov_est.cov_ann,
            method=expected_return_method,
            periods_per_year=ppy,
            user_overrides=[c.expected_return_override for c in constituents],
        )

        target_budgets = (
            [
                c.target_risk_budget if c.target_risk_budget is not None else Decimal("1")
                for c in constituents
            ]
            if any(c.target_risk_budget is not None for c in constituents)
            else None
        )

        if clean_method == "USER_DEFINED":
            if not user_weights:
                raise DomainValidationError("USER_DEFINED requires user_weights mapping.")
            w_list = [Decimal(str(user_weights.get(c.key, ZERO))) for c in constituents]
            if any(w < ZERO for w in w_list):
                raise DomainValidationError("USER_DEFINED weights must be long-only (>= 0).")
            target_risky = Decimal("1") - cash_reserve_pct
            if abs(sum(w_list, ZERO) - target_risky) > Decimal("0.0001"):
                raise DomainValidationError(
                    f"USER_DEFINED weights sum ({sum(w_list, ZERO)}) must equal "
                    f"1 - cash_reserve_pct ({target_risky})."
                )
            w_arr = np.asarray([float(w) for w in w_list], dtype=float)
            port_vol = math.sqrt(max(0.0, float(w_arr @ cov_est.cov_ann @ w_arr)))
            stds_ann = np.sqrt(np.maximum(1e-12, np.diag(cov_est.cov_ann)))
            dr = float(np.sum(w_arr * stds_ann)) / port_vol if port_vol > 1e-12 else None
            solver_res = SolverResult(
                method="USER_DEFINED",
                solver_status="ANALYTICAL",
                weights=w_arr,
                decimal_weights={
                    c.key: format_decimal(w) for c, w in zip(constituents, w_list, strict=True)
                },
                cash_weight=format_decimal(cash_reserve_pct),
                gross_exposure=format_decimal(sum(w_list, ZERO)),
                objective_value=port_vol,
                iterations=0,
                max_constraint_violation=0.0,
                diversification_ratio=dr,
                expected_return_sensitivity=None,
                solver_message="User-defined target allocation validated.",
                warnings=(),
            )
        else:
            solver_res = solve_portfolio_weights(
                method=clean_method,
                cov_ann=cov_est.cov_ann,
                mu_ann=exp_est.mu_ann,
                se_ann=exp_est.se_ann,
                constituents=constituents,
                cash_reserve_pct=cash_reserve_pct,
                max_position_pct=max_position_pct,
                max_sector_pct=max_sector_pct,
                sector_limits=sector_limits,
                risk_free_rate=risk_free_rate,
                risk_aversion=risk_aversion,
                target_risk_budgets=target_budgets,
            )

        warnings = [
            *load_warnings,
            *cov_est.warnings,
            *exp_est.warnings,
            *solver_res.warnings,
        ]

        risk_budget: dict[str, object] | None = None
        in_sample_perf: dict[str, object] | None = None
        out_of_sample_perf: dict[str, object] | None = None
        allocations: list[dict[str, object]] = []
        strategy_allocations: list[dict[str, object]] = []

        if solver_res.weights is not None and solver_res.decimal_weights is not None:
            w_vec = solver_res.weights
            risk_budget = compute_risk_budget_decomposition(
                weights=w_vec,
                cov_ann=cov_est.cov_ann,
                constituents=constituents,
                target_risk_budgets=target_budgets,
            )
            rf_f = float(risk_free_rate)
            # Portfolio returns include 0 return on cash_reserve_pct (cash-settled, 0% uninvested)
            in_sample_perf = compute_performance_summary(
                est_mat @ w_vec, periods_per_year=ppy, risk_free_rate=rf_f
            )
            out_of_sample_perf = compute_performance_summary(
                oos_mat @ w_vec, periods_per_year=ppy, risk_free_rate=rf_f
            )

            strat_totals: dict[str, Decimal] = {}
            for c in constituents:
                w_str = solver_res.decimal_weights[c.key]
                w_dec = Decimal(w_str)
                allocations.append(
                    {
                        "key": c.key,
                        "label": c.label,
                        "instrument_id": str(c.instrument_id),
                        "symbol": f"{c.exchange}:{c.symbol}",
                        "strategy_id": c.strategy_id,
                        "sector": c.sector,
                        "target_weight": w_str,
                        "target_weight_pct": format_decimal(round_money(w_dec * _PCT_HUNDRED)),
                    }
                )
                s_k = c.strategy_id or "UNASSIGNED_INSTRUMENT"
                strat_totals[s_k] = round_money(strat_totals.get(s_k, ZERO) + w_dec)
            strategy_allocations = [
                {
                    "strategy_id": s_k,
                    "target_weight": format_decimal(w_d),
                    "target_weight_pct": format_decimal(round_money(w_d * _PCT_HUNDRED)),
                }
                for s_k, w_d in sorted(strat_totals.items())
            ]

        config_canonical = {
            "account_id": str(account_id),
            "optimization_method": clean_method,
            "covariance_method": cov_est.method,
            "expected_return_method": exp_est.method,
            "cash_reserve_pct": format_decimal(cash_reserve_pct),
            "max_position_pct": format_decimal(max_position_pct),
            "max_sector_pct": format_decimal(max_sector_pct),
            "sector_limits": {
                k: format_decimal(v) for k, v in sorted((sector_limits or {}).items())
            },
            "risk_free_rate": format_decimal(risk_free_rate),
            "lookback_days": lookback_days,
            "estimation_ratio": format_decimal(estimation_ratio),
            "constituents": [c.key for c in constituents],
            "as_of_utc": eval_now.isoformat(),
        }
        config_hash = hashlib.sha256(
            json.dumps(config_canonical, sort_keys=True).encode("utf-8")
        ).hexdigest()

        result: dict[str, object] = {
            "account_id": str(account_id),
            "run_name": clean_name,
            "as_of_utc": eval_now.isoformat(),
            "base_currency": account.base_currency,
            "optimization_method": clean_method,
            "solver_status": solver_res.solver_status,
            "solver_message": solver_res.solver_message,
            "solver_iterations": solver_res.iterations,
            "max_constraint_violation": _safe_dec(solver_res.max_constraint_violation),
            "diversification_ratio": _safe_dec(solver_res.diversification_ratio),
            "cash_weight": solver_res.cash_weight,
            "cash_weight_pct": format_decimal(round_money(cash_reserve_pct * _PCT_HUNDRED)),
            "gross_exposure": solver_res.gross_exposure,
            "allocations": allocations,
            "strategy_allocations": strategy_allocations,
            "risk_budget": risk_budget,
            "in_sample_performance": in_sample_perf,
            "out_of_sample_performance": out_of_sample_perf,
            "expected_return_assumptions": {
                "method": exp_est.method,
                "classification": exp_est.classification,
                "sample_size": exp_est.sample_size,
                "shrinkage_factor": _safe_dec(exp_est.shrinkage_factor),
                "details": exp_est.assumptions,
                "sensitivity": solver_res.expected_return_sensitivity,
            },
            "covariance_diagnostics": {
                "method": cov_est.method,
                "sample_size": cov_est.sample_size,
                "shrinkage_intensity": _safe_dec(cov_est.shrinkage_intensity),
                "min_eigenvalue_raw": _safe_dec(cov_est.min_eigenvalue_raw),
                "condition_number": _safe_dec(cov_est.condition_number),
                "regularized": cov_est.regularized,
            },
            "window": {
                "start_utc": common_ts[0].isoformat(),
                "split_utc": common_ts[split_idx - 1].isoformat(),
                "end_utc": common_ts[-1].isoformat(),
                "total_observations": n_total,
                "in_sample_observations": split_idx,
                "out_of_sample_observations": n_total - split_idx,
                "annualization_basis": ann_note,
            },
            "constraints": {
                "long_only": True,
                "cash_settled": True,
                "max_gross_exposure": "1.00000000",
                "cash_reserve_pct": format_decimal(cash_reserve_pct),
                "max_position_pct": format_decimal(max_position_pct),
                "max_sector_pct": format_decimal(max_sector_pct),
            },
            "config_hash_sha256": config_hash,
            "warnings": warnings,
        }

        if persist:
            row = PortfolioConstructionRunModel(
                account_id=account_id,
                config_id=config_id,
                run_name=clean_name,
                optimization_method=clean_method,
                expected_return_method=exp_est.method,
                covariance_method=cov_est.method,
                solver_status=solver_res.solver_status,
                as_of_utc=eval_now,
                base_currency=account.base_currency,
                observations_count=n_total,
                in_sample_observations=split_idx,
                out_of_sample_observations=n_total - split_idx,
                cash_reserve_pct=cash_reserve_pct,
                config_hash_sha256=config_hash,
                idempotency_key=eff_key[:128],
                result_json=result,
                created_at=datetime.now(UTC),
            )
            session.add(row)
            session.flush()
            result["run_id"] = str(row.id)
            self._audit.record(
                session,
                request_id=request_id,
                event_type="PORTFOLIO_CONSTRUCTION_RUN",
                entity_type="portfolio_construction_run",
                entity_id=str(row.id),
                payload={
                    "run_name": clean_name,
                    "method": clean_method,
                    "solver_status": solver_res.solver_status,
                    "config_hash_sha256": config_hash,
                },
            )
        return result

    def evaluate_account_risk_budget(
        self,
        session: Session,
        account_id: uuid.UUID,
        *,
        as_of_utc: datetime | None = None,
        lookback_days: int = 60,
        min_observations: int = 20,
        target_budgets_by_symbol: dict[str, Decimal] | None = None,
    ) -> dict[str, object]:
        """Compute Phase 10 risk budget for current holdings gated by verified Phase 9 data."""
        eval_now = _ensure_utc(as_of_utc) if as_of_utc is not None else datetime.now(UTC)
        intel = self._intel.analyze_portfolio(session, account_id, as_of_utc=eval_now)
        metrics = self._metrics.evaluate_account_risk_metrics(
            session,
            account_id,
            as_of_utc=eval_now,
            lookback_bars=lookback_days,
            min_observations=min_observations,
        )
        raw_curve = intel.get("daily_equity_curve")
        daily_curve = raw_curve if isinstance(raw_curve, list) else []
        latest_eod_status = (
            str(daily_curve[-1].get("status"))
            if daily_curve and isinstance(daily_curve[-1], dict)
            else "UNAVAILABLE"
        )
        raw_eod_cnt = metrics.get("verified_eod_observations_count")
        verified_eod_cnt = raw_eod_cnt if isinstance(raw_eod_cnt, int) else 0

        raw_pos = intel.get("positions")
        positions = [
            p for p in (raw_pos if isinstance(raw_pos, list) else []) if isinstance(p, dict)
        ]
        if not positions and intel["valuation_complete"]:
            return {
                "account_id": str(account_id),
                "as_of_utc": eval_now.isoformat(),
                "risk_data_status": "VERIFIED",
                "reason": "Empty cash portfolio has zero asset risk budget.",
                "risk_budget": compute_risk_budget_decomposition(
                    weights=np.zeros(0),
                    cov_ann=np.zeros((0, 0)),
                    constituents=[],
                ),
            }

        if (
            not intel["valuation_complete"]
            or latest_eod_status != "VERIFIED_EOD"
            or verified_eod_cnt < 2
        ):
            return {
                "account_id": str(account_id),
                "as_of_utc": eval_now.isoformat(),
                "risk_data_status": "UNAVAILABLE",
                "reason": (
                    "Phase 9 portfolio data quality is not VERIFIED_EOD "
                    f"(valuation_complete={intel['valuation_complete']}, "
                    f"latest_eod_status={latest_eod_status}, verified_eod={verified_eod_cnt})."
                ),
                "risk_budget": None,
            }

        account = session.get(PortfolioAccountModel, account_id)
        if account is None:
            raise ResourceNotFoundError(f"Portfolio account '{account_id}' not found.")
        constituents_raw = [
            {
                "instrument_id": p["instrument_id"],
                "target_risk_budget": (target_budgets_by_symbol or {}).get(
                    f"{p['exchange']}:{p['symbol']}"
                ),
            }
            for p in positions
        ]
        constituents = self._resolve_constituents(session, account, constituents_raw)
        mat, _, ppy, _, _ = self._load_validated_return_matrix(
            session,
            constituents,
            eval_now=eval_now,
            lookback_days=lookback_days,
            min_observations=min_observations,
        )
        cov_est = estimate_covariance_matrix(
            mat, method="LEDOIT_WOLF_SHRINKAGE", periods_per_year=ppy
        )
        w_eq = np.asarray(
            [float(str(p.get("weight_pct_equity") or "0")) / 100.0 for p in positions],
            dtype=float,
        )
        target_b = (
            [
                c.target_risk_budget if c.target_risk_budget is not None else Decimal("1")
                for c in constituents
            ]
            if target_budgets_by_symbol
            else None
        )
        rb = compute_risk_budget_decomposition(
            weights=w_eq,
            cov_ann=cov_est.cov_ann,
            constituents=constituents,
            target_risk_budgets=target_b,
        )
        return {
            "account_id": str(account_id),
            "as_of_utc": eval_now.isoformat(),
            "risk_data_status": "VERIFIED",
            "verified_eod_observations_count": verified_eod_cnt,
            "risk_budget": rb,
        }

    def compare_portfolios(
        self,
        session: Session,
        account_id: uuid.UUID,
        *,
        constituents_raw: Sequence[dict[str, object]],
        cash_reserve_pct: Decimal = Decimal("0.05"),
        max_position_pct: Decimal = Decimal("0.40"),
        max_sector_pct: Decimal = Decimal("0.60"),
        sector_limits: dict[str, Decimal] | None = None,
        covariance_method: str = "LEDOIT_WOLF_SHRINKAGE",
        expected_return_method: str = "JAMES_STEIN_SHRINKAGE",
        risk_free_rate: Decimal = ZERO,
        lookback_days: int = 60,
        min_observations: int = 20,
        estimation_ratio: Decimal = Decimal("0.70"),
        slippage_bps: Decimal = Decimal("5"),
        fee_bps: Decimal = Decimal("10"),
        user_weights: dict[str, Decimal] | None = None,
        as_of_utc: datetime | None = None,
    ) -> dict[str, object]:
        """Compare all 5 optimizers, user-defined, & existing portfolio over identical window."""
        eval_now = _ensure_utc(as_of_utc) if as_of_utc is not None else datetime.now(UTC)
        account = session.get(PortfolioAccountModel, account_id)
        if account is None:
            raise ResourceNotFoundError(f"Portfolio account '{account_id}' not found.")

        constituents = self._resolve_constituents(session, account, constituents_raw)
        mat, common_ts, ppy, ann_note, load_warnings = self._load_validated_return_matrix(
            session,
            constituents,
            eval_now=eval_now,
            lookback_days=lookback_days,
            min_observations=min_observations,
        )
        n_total = len(common_ts)
        split_idx = max(10, int(n_total * float(estimation_ratio)))
        if n_total - split_idx < 5:
            split_idx = max(10, n_total - 5)
        est_mat = mat[:split_idx, :]
        oos_mat = mat[split_idx:, :]

        cov_est = estimate_covariance_matrix(
            est_mat, method=covariance_method, periods_per_year=ppy
        )
        exp_ret_eff = (
            expected_return_method
            if expected_return_method.strip().upper() != "NONE"
            else "HISTORICAL_MEAN"
        )
        exp_est = estimate_expected_returns(
            est_mat,
            cov_est.cov_ann,
            method=exp_ret_eff,
            periods_per_year=ppy,
            user_overrides=[c.expected_return_override for c in constituents],
        )

        intel = self._intel.analyze_portfolio(session, account_id, as_of_utc=eval_now)
        cur_eq_val = (
            Decimal(str(intel["total_equity"]))
            if intel["valuation_complete"] and intel["total_equity"] is not None
            else None
        )
        cur_weights_by_inst: dict[str, float] = {}
        cur_cash_pct = Decimal("100")
        if intel["valuation_complete"]:
            raw_pos = intel.get("positions")
            for p in raw_pos if isinstance(raw_pos, list) else []:
                if isinstance(p, dict):
                    cur_weights_by_inst[str(p["instrument_id"])] = (
                        float(str(p.get("weight_pct_equity") or "0")) / 100.0
                    )
            if isinstance(intel.get("cash_exposure_pct"), str):
                cur_cash_pct = Decimal(str(intel["cash_exposure_pct"]))

        rf_f = float(risk_free_rate)
        cost_rate = float(fee_bps + slippage_bps) / 10000.0
        rows: list[dict[str, object]] = []

        def _append_row(
            label: str,
            w_vec: np.ndarray | None,
            cash_pct_dec: Decimal,
            solver_status: str,
            div_ratio: float | None,
            solver_msg: str,
        ) -> None:
            if w_vec is None:
                rows.append(
                    {
                        "portfolio_name": label,
                        "solver_status": solver_status,
                        "solver_message": solver_msg,
                        "cagr_pct": None,
                        "annualized_volatility_pct": None,
                        "sharpe_ratio": None,
                        "sortino_ratio": None,
                        "max_drawdown_pct": None,
                        "historical_var_pct": None,
                        "cvar_pct": None,
                        "turnover_pct": None,
                        "estimated_transaction_cost": None,
                        "cash_allocation_pct": format_decimal(round_money(cash_pct_dec)),
                        "concentration_hhi": None,
                        "diversification_ratio": None,
                        "risk_contributions": [],
                    }
                )
                return

            perf = compute_performance_summary(
                oos_mat @ w_vec, periods_per_year=ppy, risk_free_rate=rf_f
            )
            rb = compute_risk_budget_decomposition(
                weights=w_vec, cov_ann=cov_est.cov_ann, constituents=constituents
            )
            # Compute one-way turnover vs current account weights
            cur_vec = np.asarray(
                [cur_weights_by_inst.get(str(c.instrument_id), 0.0) for c in constituents],
                dtype=float,
            )
            turnover = 0.5 * float(np.sum(np.abs(w_vec - cur_vec)))
            est_cost = (
                float(cur_eq_val) * (2.0 * turnover) * cost_rate if cur_eq_val is not None else None
            )
            conc = rb.get("concentration")
            hhi_val = conc.get("weight_hhi") if isinstance(conc, dict) else None
            rows.append(
                {
                    "portfolio_name": label,
                    "solver_status": solver_status,
                    "solver_message": solver_msg,
                    "cagr_pct": perf["cagr_pct"],
                    "annualized_volatility_pct": perf["annualized_volatility_pct"],
                    "sharpe_ratio": perf["sharpe_ratio"],
                    "sortino_ratio": perf["sortino_ratio"],
                    "max_drawdown_pct": perf["max_drawdown_pct"],
                    "historical_var_pct": perf["historical_var_pct"],
                    "cvar_pct": perf["cvar_pct"],
                    "turnover_pct": _safe_dec(turnover * 100.0),
                    "estimated_transaction_cost": _safe_dec(est_cost),
                    "cash_allocation_pct": format_decimal(round_money(cash_pct_dec)),
                    "concentration_hhi": hhi_val,
                    "diversification_ratio": _safe_dec(div_ratio),
                    "weights": {
                        c.key: _safe_dec(float(w_vec[i])) for i, c in enumerate(constituents)
                    },
                    "risk_contributions": rb.get("constituent_risk_contributions", []),
                }
            )

        for method in OPTIMIZATION_METHODS:
            res = solve_portfolio_weights(
                method=method,
                cov_ann=cov_est.cov_ann,
                mu_ann=exp_est.mu_ann if method == "MEAN_VARIANCE" else None,
                se_ann=exp_est.se_ann if method == "MEAN_VARIANCE" else None,
                constituents=constituents,
                cash_reserve_pct=cash_reserve_pct,
                max_position_pct=max_position_pct,
                max_sector_pct=max_sector_pct,
                sector_limits=sector_limits,
                risk_free_rate=risk_free_rate,
            )
            _append_row(
                method,
                res.weights,
                round_money(cash_reserve_pct * _PCT_HUNDRED),
                res.solver_status,
                res.diversification_ratio,
                res.solver_message,
            )

        if user_weights is not None:
            u_list = [Decimal(str(user_weights.get(c.key, ZERO))) for c in constituents]
            u_sum = sum(u_list, ZERO)
            if all(w >= ZERO for w in u_list) and u_sum <= Decimal("1"):
                u_vec = np.asarray([float(w) for w in u_list], dtype=float)
                p_vol = math.sqrt(max(0.0, float(u_vec @ cov_est.cov_ann @ u_vec)))
                stds = np.sqrt(np.maximum(1e-12, np.diag(cov_est.cov_ann)))
                u_dr = float(np.sum(u_vec * stds)) / p_vol if p_vol > 1e-12 else None
                _append_row(
                    "USER_DEFINED",
                    u_vec,
                    round_money((Decimal("1") - u_sum) * _PCT_HUNDRED),
                    "ANALYTICAL",
                    u_dr,
                    "User-defined weights evaluated on identical OOS window.",
                )

        if intel["valuation_complete"]:
            ex_vec = np.asarray(
                [cur_weights_by_inst.get(str(c.instrument_id), 0.0) for c in constituents],
                dtype=float,
            )
            p_vol = math.sqrt(max(0.0, float(ex_vec @ cov_est.cov_ann @ ex_vec)))
            stds = np.sqrt(np.maximum(1e-12, np.diag(cov_est.cov_ann)))
            ex_dr = float(np.sum(ex_vec * stds)) / p_vol if p_vol > 1e-12 else None
            _append_row(
                "EXISTING_PORTFOLIO",
                ex_vec,
                cur_cash_pct,
                "EXISTING_HOLDINGS",
                ex_dr,
                "Existing account holdings projected onto identical OOS window.",
            )

        return {
            "account_id": str(account_id),
            "as_of_utc": eval_now.isoformat(),
            "base_currency": account.base_currency,
            "window": {
                "start_utc": common_ts[0].isoformat(),
                "split_utc": common_ts[split_idx - 1].isoformat(),
                "end_utc": common_ts[-1].isoformat(),
                "in_sample_observations": split_idx,
                "out_of_sample_observations": n_total - split_idx,
                "annualization_basis": ann_note,
            },
            "portfolios": rows,
            "warnings": [*load_warnings, *cov_est.warnings, *exp_est.warnings],
        }

    def list_runs(
        self, session: Session, account_id: uuid.UUID, *, limit: int = 50
    ) -> list[dict[str, object]]:
        """List historical portfolio construction optimization runs."""
        rows = list(
            session.execute(
                select(PortfolioConstructionRunModel)
                .where(PortfolioConstructionRunModel.account_id == account_id)
                .order_by(PortfolioConstructionRunModel.created_at.desc())
                .limit(limit)
            )
            .scalars()
            .all()
        )
        return [
            {
                "id": str(r.id),
                "account_id": str(r.account_id),
                "run_name": r.run_name,
                "optimization_method": r.optimization_method,
                "expected_return_method": r.expected_return_method,
                "covariance_method": r.covariance_method,
                "solver_status": r.solver_status,
                "as_of_utc": _ensure_utc(r.as_of_utc).isoformat(),
                "base_currency": r.base_currency,
                "observations_count": r.observations_count,
                "cash_reserve_pct": format_decimal(r.cash_reserve_pct),
                "config_hash_sha256": r.config_hash_sha256,
                "created_at": _ensure_utc(r.created_at).isoformat(),
                "result": r.result_json,
            }
            for r in rows
        ]
