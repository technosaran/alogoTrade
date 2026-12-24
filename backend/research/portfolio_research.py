"""Phase 5 long-only, cash-settled multi-sleeve portfolio research and optimization."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
import math
import uuid

import numpy as np
from scipy import optimize
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.backtesting.engine import BacktestingEngine
from backend.backtesting.metrics import compute_periods_per_year
from backend.core.config import Settings, get_settings
from backend.core.exceptions import DomainValidationError, ResourceNotFoundError
from backend.core.money import ZERO, format_decimal, round_money
from backend.monitoring.audit import AuditService
from backend.research.context_loader import (
    ResearchConcurrencyGuard,
    load_simulation_context,
    serialize_json_value,
)
from backend.storage.models.phase5_research import (
    PortfolioResearchRunModel,
    ResearchExperimentModel,
)
from backend.storage.models.research import BacktestEquityPointModel, BacktestRunModel

PORTFOLIO_METHODS: tuple[str, ...] = (
    "EQUAL_WEIGHT",
    "INVERSE_VOLATILITY",
    "MIN_VARIANCE",
    "RISK_PARITY",
    "MAX_SHARPE",
)


@dataclass(frozen=True)
class PortfolioSleeveSpec:
    """In-memory strategy+dataset sleeve when researching portfolios directly from datasets."""

    label: str
    dataset_id: uuid.UUID
    strategy_id: str
    strategy_params: dict[str, object] | None = None
    initial_capital: Decimal = Decimal("100000.00")
    slippage_bps: Decimal = Decimal("5")
    gap_policy: str = "REJECT_INCOMPLETE"


def _portfolio_window_metrics(
    port_returns: np.ndarray,
    periods_per_year: float,
) -> dict[str, object]:
    """Compute realized return, volatility, Sharpe, and max drawdown on an equity return slice."""
    if len(port_returns) < 2:
        return {
            "bars_count": len(port_returns),
            "total_return_pct": "Unavailable",
            "annualized_return_pct": "Unavailable",
            "annualized_volatility_pct": "Unavailable",
            "sharpe_ratio": "Unavailable",
            "max_drawdown_pct": "Unavailable",
        }
    equity = np.cumprod(1.0 + port_returns)
    total_ret = (equity[-1] - 1.0) * 100.0
    mean_r = float(np.mean(port_returns))
    ann_ret = (
        ((equity[-1] ** (periods_per_year / len(port_returns))) - 1.0) * 100.0
        if equity[-1] > 0
        else -100.0
    )
    std_r = float(np.std(port_returns, ddof=1))
    ann_vol = std_r * math.sqrt(periods_per_year) * 100.0
    sharpe = (mean_r / std_r) * math.sqrt(periods_per_year) if std_r > 1e-12 else None
    peaks = np.maximum.accumulate(np.concatenate([[1.0], equity]))
    dd = np.max((peaks - np.concatenate([[1.0], equity])) / np.where(peaks > 0, peaks, 1.0)) * 100.0
    return {
        "bars_count": len(port_returns),
        "total_return_pct": format_decimal(round_money(Decimal(str(total_ret)))),
        "annualized_return_pct": format_decimal(round_money(Decimal(str(ann_ret)))),
        "annualized_volatility_pct": format_decimal(round_money(Decimal(str(ann_vol)))),
        "sharpe_ratio": format_decimal(round_money(Decimal(str(sharpe))))
        if sharpe is not None
        else "Unavailable",
        "max_drawdown_pct": format_decimal(round_money(Decimal(str(dd)))),
    }


def _normalize_weights_decimal(
    raw_weights: np.ndarray,
    labels: list[str],
    min_w: float,
    max_w: float,
) -> dict[str, str]:
    """Clamp numerical tolerance and return Decimal weights summing strictly to 1.00000000."""
    w = np.clip(raw_weights, min_w, max_w)
    total = float(np.sum(w))
    if total <= 0.0:
        w = np.full(len(labels), 1.0 / len(labels), dtype=float)
    else:
        w = w / total
    dec_weights = [Decimal(str(float(val))).quantize(Decimal("0.00000001")) for val in w]
    diff = Decimal("1.00000000") - sum(dec_weights, ZERO)
    if diff != ZERO:
        largest_idx = max(range(len(dec_weights)), key=lambda i: dec_weights[i])
        dec_weights[largest_idx] = dec_weights[largest_idx] + diff
    return {label: format_decimal(val) for label, val in zip(labels, dec_weights, strict=True)}


class PortfolioResearchService:
    """Evaluates long-only, zero-leverage multi-strategy and multi-instrument portfolios."""

    def __init__(
        self,
        *,
        backtesting_engine: BacktestingEngine | None = None,
        audit_service: AuditService | None = None,
        settings: Settings | None = None,
    ) -> None:
        self._engine = backtesting_engine or BacktestingEngine()
        self._audit = audit_service or AuditService()
        self._settings = settings or get_settings()

    def run_portfolio_research(
        self,
        session: Session,
        *,
        name: str,
        backtest_run_ids: Sequence[uuid.UUID] = (),
        sleeves: Sequence[PortfolioSleeveSpec] = (),
        optimization_method: str = "EQUAL_WEIGHT",
        estimation_ratio: Decimal = Decimal("0.60"),
        min_weight: Decimal = ZERO,
        max_weight: Decimal = Decimal("0.60"),
        risk_free_rate: Decimal = ZERO,
        idempotency_key: str | None = None,
        request_id: str = "portfolio-research",
    ) -> tuple[ResearchExperimentModel, PortfolioResearchRunModel]:
        """Compute correlation/covariance on strict estimation slice and evaluate on OOS slice."""
        clean_method = optimization_method.strip().upper()
        if clean_method not in PORTFOLIO_METHODS:
            raise DomainValidationError(
                f"optimization_method must be one of {list(PORTFOLIO_METHODS)}."
            )
        if backtest_run_ids and sleeves:
            raise DomainValidationError("Supply either backtest_run_ids or sleeves, not both.")
        if estimation_ratio <= Decimal("0.20") or estimation_ratio >= Decimal("0.90"):
            raise DomainValidationError("estimation_ratio must be in (0.20, 0.90).")
        if (
            min_weight < ZERO
            or max_weight <= ZERO
            or max_weight > Decimal("1")
            or min_weight > max_weight
        ):
            raise DomainValidationError(
                "Weights must be long-only (0 <= min_weight <= max_weight <= 1, no shorting)."
            )

        if idempotency_key:
            existing = session.execute(
                select(ResearchExperimentModel).where(
                    ResearchExperimentModel.idempotency_key == idempotency_key
                )
            ).scalar_one_or_none()
            if existing is not None:
                pr = session.execute(
                    select(PortfolioResearchRunModel).where(
                        PortfolioResearchRunModel.experiment_id == existing.id
                    )
                ).scalar_one()
                return existing, pr

        sleeve_series: dict[str, dict[datetime, float]] = {}
        labels: list[str] = []
        periods_per_year = 252.0
        warnings: list[str] = []

        if backtest_run_ids:
            if len(backtest_run_ids) < 2 or len(backtest_run_ids) > 10:
                raise DomainValidationError("Provide between 2 and 10 backtest_run_ids.")
            for idx, run_id in enumerate(backtest_run_ids):
                run = session.get(BacktestRunModel, run_id)
                if run is None:
                    raise ResourceNotFoundError(f"Backtest run '{run_id}' not found.")
                label = f"{run.strategy_id}#{idx + 1}({str(run.id)[:8]})"
                eq_rows = list(
                    session.execute(
                        select(BacktestEquityPointModel)
                        .where(BacktestEquityPointModel.backtest_run_id == run.id)
                        .order_by(BacktestEquityPointModel.bar_index.asc())
                    )
                    .scalars()
                    .all()
                )
                ret_map: dict[datetime, float] = {}
                for j in range(1, len(eq_rows)):
                    prev_eq = float(eq_rows[j - 1].equity)
                    cur_eq = float(eq_rows[j].equity)
                    if prev_eq > 0.0:
                        ts_utc = eq_rows[j].bar_timestamp
                        ts_key = ts_utc if ts_utc.tzinfo else ts_utc.replace(tzinfo=UTC)
                        ret_map[ts_key.astimezone(UTC)] = (cur_eq - prev_eq) / prev_eq
                sleeve_series[label] = ret_map
                labels.append(label)
                if idx == 0:
                    ppy_pair = compute_periods_per_year(
                        run.timeframe, session_minutes_per_day=run.session_minutes_per_day
                    )
                    periods_per_year = float(ppy_pair[0]) if ppy_pair is not None else 252.0
        else:
            if len(sleeves) < 2 or len(sleeves) > 10:
                raise DomainValidationError("Provide between 2 and 10 portfolio sleeves.")
            seen_labels: set[str] = set()
            with ResearchConcurrencyGuard(self._settings.MAX_CONCURRENT_RESEARCH_JOBS):
                for idx, sl in enumerate(sleeves):
                    label = sl.label.strip()
                    if not label or label in seen_labels:
                        raise DomainValidationError(
                            f"Duplicate or blank sleeve label '{sl.label}'."
                        )
                    seen_labels.add(label)
                    ctx = load_simulation_context(
                        session,
                        dataset_id=sl.dataset_id,
                        gap_policy=sl.gap_policy,
                    )
                    sim = self._engine.simulate_in_memory(
                        spec=ctx.spec,
                        timeframe=ctx.dataset.timeframe,
                        bars=ctx.bars,
                        fee_schedule=ctx.fee_schedule,
                        session_minutes=ctx.session_minutes,
                        strategy_id=sl.strategy_id,
                        strategy_params=sl.strategy_params,
                        initial_capital=sl.initial_capital,
                        slippage_bps=sl.slippage_bps,
                        gap_policy=ctx.gap_policy,
                        corporate_actions=ctx.corporate_actions,
                        dataset_checksum_sha256=ctx.dataset.checksum_sha256,
                        dataset_status=ctx.dataset.status,
                    )
                    ret_map = {}
                    for j in range(1, len(sim.equity_points)):
                        prev_eq = float(sim.equity_points[j - 1].equity)
                        cur_eq = float(sim.equity_points[j].equity)
                        if prev_eq > 0.0:
                            ts_key = sim.equity_points[j].bar_timestamp.astimezone(UTC)
                            ret_map[ts_key] = (cur_eq - prev_eq) / prev_eq
                    sleeve_series[label] = ret_map
                    labels.append(label)
                    if idx == 0:
                        ppy_pair = compute_periods_per_year(
                            ctx.dataset.timeframe, session_minutes_per_day=ctx.session_minutes
                        )
                        periods_per_year = float(ppy_pair[0]) if ppy_pair is not None else 252.0

        n_assets = len(labels)
        min_w_f = float(min_weight)
        max_w_f = float(max_weight)
        if min_w_f * n_assets > 1.0 + 1e-9:
            raise DomainValidationError(
                f"Infeasible constraints: min_weight ({min_weight}) * {n_assets} sleeves > 1.0."
            )
        if max_w_f * n_assets < 1.0 - 1e-9:
            raise DomainValidationError(
                f"Infeasible constraints: max_weight ({max_weight}) * {n_assets} sleeves < 1.0."
            )

        # Inner-join aligned timestamps chronologically
        common_ts: set[datetime] | None = None
        for label in labels:
            keys = set(sleeve_series[label].keys())
            common_ts = keys if common_ts is None else (common_ts & keys)
        aligned_ts = sorted(common_ts or ())
        if len(aligned_ts) < 20:
            raise DomainValidationError(
                f"Insufficient overlapping return observations ({len(aligned_ts)} < 20 required) "
                "across selected portfolio sleeves."
            )

        matrix = np.asarray(
            [[sleeve_series[label][ts] for label in labels] for ts in aligned_ts],
            dtype=float,
        )
        split_idx = max(10, int(len(aligned_ts) * float(estimation_ratio)))
        if len(aligned_ts) - split_idx < 5:
            raise DomainValidationError(
                "Out-of-sample evaluation slice must contain at least 5 aligned observations."
            )

        # Strictly zero future leakage: covariance and weights estimated ONLY on [:split_idx]
        est_mat = matrix[:split_idx, :]
        oos_mat = matrix[split_idx:, :]

        cov_bar = np.cov(est_mat, rowvar=False, ddof=1)
        if cov_bar.ndim == 0:
            cov_bar = np.asarray([[float(cov_bar)]])
        # Regularize slightly for numerical stability if singular
        cov_ann = (cov_bar * periods_per_year) + (np.eye(n_assets) * 1e-10)
        stds_ann = np.sqrt(np.clip(np.diag(cov_ann), 1e-12, None))
        corr = np.corrcoef(est_mat, rowvar=False)
        corr = np.nan_to_num(corr, nan=0.0)
        np.fill_diagonal(corr, 1.0)
        mean_ann = np.mean(est_mat, axis=0) * periods_per_year
        rf_f = float(risk_free_rate)

        bounds = [(min_w_f, max_w_f) for _ in range(n_assets)]
        sum_constraint = {"type": "eq", "fun": lambda w: float(np.sum(w) - 1.0)}
        init_w = np.full(n_assets, 1.0 / n_assets, dtype=float)

        if clean_method == "EQUAL_WEIGHT":
            opt_w = init_w
        elif clean_method == "INVERSE_VOLATILITY":
            inv_v = 1.0 / stds_ann
            opt_w = inv_v / np.sum(inv_v)
            opt_w = np.clip(opt_w, min_w_f, max_w_f)
            opt_w = opt_w / np.sum(opt_w)
        elif clean_method == "MIN_VARIANCE":
            res = optimize.minimize(
                lambda w: float(w @ cov_ann @ w),
                init_w,
                method="SLSQP",
                bounds=bounds,
                constraints=[sum_constraint],
            )
            if not res.success:
                warnings.append(
                    "SLSQP MIN_VARIANCE did not fully converge; fell back to equal weight."
                )
                opt_w = init_w
            else:
                opt_w = np.asarray(res.x, dtype=float)
        elif clean_method == "RISK_PARITY":

            def _rp_obj(w: np.ndarray) -> float:
                port_var = max(1e-12, float(w @ cov_ann @ w))
                mrc = (cov_ann @ w) / math.sqrt(port_var)
                rc = w * mrc
                target = math.sqrt(port_var) / n_assets
                return float(np.sum((rc - target) ** 2))

            res = optimize.minimize(
                _rp_obj,
                init_w,
                method="SLSQP",
                bounds=bounds,
                constraints=[sum_constraint],
            )
            if not res.success:
                warnings.append(
                    "SLSQP RISK_PARITY did not fully converge; fell back to inverse volatility."
                )
                inv_v = 1.0 / stds_ann
                opt_w = inv_v / np.sum(inv_v)
            else:
                opt_w = np.asarray(res.x, dtype=float)
        else:  # MAX_SHARPE

            def _neg_sharpe(w: np.ndarray) -> float:
                p_ret = float(w @ mean_ann)
                p_vol = math.sqrt(max(1e-12, float(w @ cov_ann @ w)))
                return -((p_ret - rf_f) / p_vol)

            res = optimize.minimize(
                _neg_sharpe,
                init_w,
                method="SLSQP",
                bounds=bounds,
                constraints=[sum_constraint],
            )
            if not res.success:
                warnings.append(
                    "SLSQP MAX_SHARPE did not fully converge; fell back to equal weight."
                )
                opt_w = init_w
            else:
                opt_w = np.asarray(res.x, dtype=float)

        opt_w = np.clip(opt_w, min_w_f, max_w_f)
        opt_w = opt_w / np.sum(opt_w)
        weights_dict = _normalize_weights_decimal(opt_w, labels, min_w_f, max_w_f)

        # Risk contributions & diversification metrics
        port_var = max(1e-12, float(opt_w @ cov_ann @ opt_w))
        port_vol = math.sqrt(port_var)
        weighted_vols = float(opt_w @ stds_ann)
        div_ratio = weighted_vols / port_vol if port_vol > 1e-12 else 1.0
        hhi = float(np.sum(opt_w**2))
        eff_n = (1.0 / hhi) if hhi > 0 else float(n_assets)
        rc_abs = opt_w * ((cov_ann @ opt_w) / port_vol)
        rc_pct = (rc_abs / np.sum(rc_abs)) * 100.0 if np.sum(rc_abs) > 0 else (opt_w * 100.0)
        risk_contrib_dict = {
            label: format_decimal(round_money(Decimal(str(float(val)))))
            for label, val in zip(labels, rc_pct, strict=True)
        }

        corr_dict = {
            labels[i]: {
                labels[j]: format_decimal(round_money(Decimal(str(float(corr[i, j])))))
                for j in range(n_assets)
            }
            for i in range(n_assets)
        }
        cov_dict = {
            labels[i]: {
                labels[j]: format_decimal(round_money(Decimal(str(float(cov_ann[i, j])))))
                for j in range(n_assets)
            }
            for i in range(n_assets)
        }

        est_port_rets = est_mat @ opt_w
        oos_port_rets = oos_mat @ opt_w
        eq_w = np.full(n_assets, 1.0 / n_assets, dtype=float)
        oos_eq_rets = oos_mat @ eq_w

        in_sample_metrics = {
            **_portfolio_window_metrics(est_port_rets, periods_per_year),
            "diversification_ratio": format_decimal(round_money(Decimal(str(div_ratio)))),
            "concentration_hhi": format_decimal(round_money(Decimal(str(hhi)))),
            "effective_num_sleeves": format_decimal(round_money(Decimal(str(eff_n)))),
        }
        oos_metrics = {
            "optimized_portfolio": _portfolio_window_metrics(oos_port_rets, periods_per_year),
            "equal_weight_baseline": _portfolio_window_metrics(oos_eq_rets, periods_per_year),
            "note": (
                "Out-of-sample evaluation uses fixed weights frozen at estimation_end; "
                "historical optimization does not guarantee future OOS outperformance."
            ),
        }
        constraints = {
            "long_only": True,
            "leverage": "1.0x (cash-settled, no margin/shorting)",
            "min_weight": format_decimal(min_weight),
            "max_weight": format_decimal(max_weight),
            "estimation_ratio": format_decimal(estimation_ratio),
            "aligned_observations": len(aligned_ts),
        }

        now_utc = datetime.now(UTC)
        exp = ResearchExperimentModel(
            experiment_type="PORTFOLIO_RESEARCH",
            name=name.strip(),
            status="COMPLETED",
            config_json={
                "optimization_method": clean_method,
                "sleeves": labels,
                "backtest_run_ids": [str(rid) for rid in backtest_run_ids],
            },
            assumptions_json={
                **constraints,
                "covariance_isolation_policy": (
                    "Correlation and covariance estimated strictly on chronological prefix "
                    f"[{aligned_ts[0].isoformat()} .. {aligned_ts[split_idx - 1].isoformat()}]; "
                    "OOS evaluation never enters covariance estimation."
                ),
            },
            summary_json={
                "weights": weights_dict,
                "in_sample_metrics": in_sample_metrics,
                "oos_metrics": oos_metrics,
                "risk_contributions_pct": risk_contrib_dict,
            },
            warnings_json=warnings,
            progress_completed=1,
            progress_total=1,
            idempotency_key=idempotency_key,
            started_at=now_utc,
            completed_at=now_utc,
            created_at=now_utc,
        )
        session.add(exp)
        session.flush()

        pr_run = PortfolioResearchRunModel(
            experiment_id=exp.id,
            optimization_method=clean_method,
            estimation_start=aligned_ts[0],
            estimation_end=aligned_ts[split_idx - 1],
            oos_start=aligned_ts[split_idx],
            oos_end=aligned_ts[-1],
            weights_json=weights_dict,
            correlation_matrix_json=serialize_json_value(corr_dict),
            covariance_matrix_json=serialize_json_value(cov_dict),
            risk_contributions_json=risk_contrib_dict,
            in_sample_metrics_json=in_sample_metrics,
            oos_metrics_json=oos_metrics,
            constraints_json=constraints,
            warnings_json=warnings,
            created_at=now_utc,
        )
        session.add(pr_run)
        session.flush()
        self._audit.record(
            session,
            request_id=request_id,
            event_type="RESEARCH_PORTFOLIO_COMPLETED",
            entity_type="research_experiment",
            entity_id=str(exp.id),
            actor="portfolio_research_service",
            payload={"method": clean_method, "sleeves": n_assets},
            occurred_at=now_utc,
        )
        return exp, pr_run
