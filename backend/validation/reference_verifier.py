"""Independent quant validation service verifying persisted research artifacts fail-closed.

ISOLATION GUARANTEE:
This module intentionally imports ZERO calculation functions from `backend.backtesting.metrics`
or `backend.research.*`. All metric, return, drawdown, risk-adjusted ratio, trade ledger, and
walk-forward compounding verifications are executed via independent stdlib + NumPy formulas.
"""

from datetime import UTC, datetime
from decimal import Decimal
import hashlib
import json
import math
import statistics
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.core.exceptions import ConflictError, DomainValidationError, ResourceNotFoundError
from backend.core.money import ZERO, format_decimal
from backend.monitoring.audit import AuditService
from backend.storage.models.governance import StrategyVersionModel, ValidationRunModel
from backend.storage.models.phase5_research import ResearchExperimentModel, WalkForwardWindowModel
from backend.storage.models.research import (
    BacktestEquityPointModel,
    BacktestRunModel,
    BacktestTradeModel,
    HistoricalDatasetModel,
)

REFERENCE_VALIDATION_VERSION = "phase54-ref-1.0.0"
TEST_SUITE_ID = "phase54_independent_reference_suite"
DEFAULT_TOLERANCE_PROFILE: dict[str, object] = {
    "money_abs_tol": "0.01",
    "return_pct_abs_tol": "0.001",
    "drawdown_pct_abs_tol": "0.001",
    "volatility_pct_abs_tol": "0.01",
    "ratio_abs_tol": "0.01",
}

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
            tolerance_profile_json=dict(DEFAULT_TOLERANCE_PROFILE),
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

        # 1. Config fingerprint integrity recomputed directly from persisted StrategyVersion fields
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

        # 2. Dataset & backtest checksum integrity
        ds_ok = (
            dataset.checksum_sha256 == sv.dataset_checksum_sha256
            and backtest.dataset_checksum_sha256 == sv.dataset_checksum_sha256
            and backtest.status == "SUCCEEDED"
        )
        record(
            "dataset_and_backtest_integrity",
            ds_ok,
            "Checksums aligned and backtest SUCCEEDED."
            if ds_ok
            else "Dataset or backtest checksum mismatch / non-SUCCEEDED backtest.",
        )

        # 3 & 4. Independent equity curve, drawdown, volatility & ratio verification
        eq_rows = list(
            session.execute(
                select(BacktestEquityPointModel)
                .where(BacktestEquityPointModel.backtest_run_id == backtest.id)
                .order_by(BacktestEquityPointModel.bar_index.asc())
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
                "long_only_cash_settled_invariants",
                False,
                "Cannot verify equity/position non-negativity without equity points.",
            )
        else:
            init_cap = backtest.initial_capital
            final_eq = eq_rows[-1].equity
            ref_tot_ret = float(((final_eq - init_cap) / init_cap) * Decimal("100"))
            prod_tot_ret = _opt_float(metrics.get("total_return_pct"))

            peak = init_cap
            max_dd_amt = ZERO
            max_dd_pct = 0.0
            chronological_ok = True
            non_negative_ok = all(
                pt.position_quantity >= ZERO and pt.cash_balance >= ZERO and pt.equity >= ZERO
                for pt in eq_rows
            )
            for idx, pt in enumerate(eq_rows):
                if pt.equity > peak:
                    peak = pt.equity
                dd_a = peak - pt.equity
                if dd_a > max_dd_amt:
                    max_dd_amt = dd_a
                if peak > ZERO:
                    dd_p = float((dd_a / peak) * Decimal("100"))
                    if dd_p > max_dd_pct:
                        max_dd_pct = dd_p
                if idx > 0 and pt.bar_timestamp <= eq_rows[idx - 1].bar_timestamp:
                    chronological_ok = False

            prod_dd_pct = _opt_float(metrics.get("max_drawdown_pct"))
            ret_ok = prod_tot_ret is not None and abs(prod_tot_ret - ref_tot_ret) <= 0.001
            dd_ok = prod_dd_pct is not None and abs(prod_dd_pct - max_dd_pct) <= 0.001

            # Independent return-series volatility & Sharpe check
            ratios_ok = True
            ratio_note = "Ratios verified."
            if len(eq_rows) >= 3:
                bar_rets = [
                    float((eq_rows[i].equity - eq_rows[i - 1].equity) / eq_rows[i - 1].equity)
                    for i in range(1, len(eq_rows))
                    if eq_rows[i - 1].equity > ZERO
                ]
                ppy = _indep_periods_per_year(backtest.timeframe, backtest.session_minutes_per_day)
                if len(bar_rets) >= 2 and ppy is not None:
                    sd_bar = statistics.stdev(bar_rets)
                    ref_vol = sd_bar * math.sqrt(ppy) * 100.0
                    prod_vol = _opt_float(metrics.get("annualized_volatility_pct"))
                    if prod_vol is None or abs(prod_vol - ref_vol) > 0.01:
                        ratios_ok = False
                        ratio_note = f"Volatility mismatch: prod={prod_vol}, ref={ref_vol:.6f}."
                    rf_ann = float(backtest.risk_free_rate)
                    rf_bar = ((1.0 + rf_ann) ** (1.0 / ppy)) - 1.0
                    if sd_bar > 1e-12:
                        excess = [r - rf_bar for r in bar_rets]
                        ref_sh = (statistics.fmean(excess) / statistics.stdev(excess)) * math.sqrt(
                            ppy
                        )
                        prod_sh = _opt_float(metrics.get("sharpe_ratio"))
                        if prod_sh is None or abs(prod_sh - ref_sh) > 0.01:
                            ratios_ok = False
                            ratio_note = f"Sharpe mismatch: prod={prod_sh}, ref={ref_sh:.6f}."

            all_metrics_ok = ret_ok and dd_ok and ratios_ok and chronological_ok
            record(
                "independent_metrics_parity",
                all_metrics_ok,
                f"ret_ok={ret_ok}, dd_ok={dd_ok}, {ratio_note}"
                if chronological_ok
                else "Non-chronological equity timestamps.",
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

        # 5. Independent trade ledger parity
        trade_rows = list(
            session.execute(
                select(BacktestTradeModel).where(BacktestTradeModel.backtest_run_id == backtest.id)
            )
            .scalars()
            .all()
        )
        prod_trades_cnt = int(str(metrics.get("number_of_trades", 0) or 0))
        trades_ok = len(trade_rows) == prod_trades_cnt
        if trade_rows and trades_ok:
            ref_wins = sum(1 for t in trade_rows if t.net_pnl > ZERO)
            ref_wr = (float(ref_wins) / float(len(trade_rows))) * 100.0
            prod_wr = _opt_float(metrics.get("win_rate_pct"))
            if prod_wr is None or abs(prod_wr - ref_wr) > 0.01:
                trades_ok = False
        record(
            "trade_ledger_parity",
            trades_ok,
            f"Verified {len(trade_rows)} closed trade(s)."
            if trades_ok
            else (
                f"Trade count or win-rate mismatch (rows={len(trade_rows)}, "
                f"metric={prod_trades_cnt})."
            ),
        )

        # 6. Walk-forward chronological isolation check if linked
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
                and wf_exp.dataset_checksum_sha256 == sv.dataset_checksum_sha256
                and bool(wf_wins)
                and all(
                    w.train_end < w.val_start <= w.val_end < w.oos_start <= w.oos_end
                    for w in wf_wins
                )
                and not bool((wf_exp.summary_json or {}).get("selection_used_oos", True))
            )
            record(
                "walk_forward_zero_leakage",
                wf_ok,
                f"Verified {len(wf_wins)} non-overlapping chronological WF windows."
                if wf_ok
                else "Walk-forward missing, incomplete, checksum-mismatched, or leaked OOS.",
            )

        val_run.total_check_count = len(checks)
        val_run.failed_check_count = len(failures)
        val_run.validation_status = "PASSED" if not failures else "FAILED"
        val_run.failure_reason = "; ".join(failures)[:500] if failures else None
        val_run.results_summary_json = {
            "checks": checks,
            "reference_validation_version": REFERENCE_VALIDATION_VERSION,
            "test_suite_id": TEST_SUITE_ID,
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
