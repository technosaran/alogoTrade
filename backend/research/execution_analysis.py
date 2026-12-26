"""Phase 5 execution cost sensitivity analysis with transparent assumption provenance."""

from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal
import itertools
import uuid

from sqlalchemy.orm import Session

from backend.backtesting.engine import BacktestingEngine, BacktestRiskConfig, CorporateActionSpec
from backend.core.config import Settings, get_settings
from backend.core.domain import FeeSchedule
from backend.core.exceptions import DomainValidationError
from backend.core.money import ZERO, format_decimal, round_money
from backend.monitoring.audit import AuditService
from backend.research.context_loader import (
    ResearchConcurrencyGuard,
    load_simulation_context,
    serialize_json_value,
    serialize_metrics,
)
from backend.storage.models.phase5_research import ResearchExperimentModel
from backend.strategies.registry import StrategyRegistry


def _scale_fee_schedule(base: FeeSchedule, multiplier: Decimal) -> FeeSchedule:
    """Scale proportional fee rates deterministically for transaction-cost sensitivity testing."""
    if multiplier == Decimal("1"):
        return base
    return FeeSchedule(
        schedule_id=f"{base.schedule_id}_x{multiplier}",
        name=f"{base.name} (x{multiplier})",
        region=base.region,
        exchange=base.exchange,
        segment=base.segment,
        currency=base.currency,
        effective_from=base.effective_from,
        effective_to=base.effective_to,
        is_estimate=True,
        commission_bps=base.commission_bps * multiplier,
        commission_flat=base.commission_flat * multiplier,
        min_commission=base.min_commission * multiplier,
        stt_buy_bps=base.stt_buy_bps * multiplier,
        stt_sell_bps=base.stt_sell_bps * multiplier,
        exchange_txn_bps=base.exchange_txn_bps * multiplier,
        sebi_turnover_bps=base.sebi_turnover_bps * multiplier,
        stamp_duty_buy_bps=base.stamp_duty_buy_bps * multiplier,
        gst_on_charges_bps=base.gst_on_charges_bps,
        sec_sell_bps=base.sec_sell_bps * multiplier,
        notes=f"Scaled sensitivity research schedule (x{multiplier}) from {base.schedule_id}.",
    )


class ExecutionAnalysisService:
    """Analyzes slippage, fee, spread, volume participation, and execution-delay sensitivity."""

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

    def run_execution_analysis(
        self,
        session: Session,
        *,
        name: str,
        dataset_id: uuid.UUID,
        strategy_id: str,
        strategy_params: dict[str, object] | None = None,
        slippage_bps_grid: Sequence[Decimal] = (Decimal("0"), Decimal("5"), Decimal("15")),
        fee_multipliers: Sequence[Decimal] = (Decimal("1.0"), Decimal("1.5")),
        spread_bps_grid: Sequence[Decimal] = (ZERO, Decimal("5")),
        volume_impact_bps_grid: Sequence[Decimal] = (ZERO,),
        execution_delay_bars_grid: Sequence[int] = (0, 1),
        max_participation_rate: Decimal = Decimal("0.10"),
        initial_capital: Decimal = Decimal("100000.00"),
        gap_policy: str = "REJECT_INCOMPLETE",
        fee_schedule_code: str | None = None,
        corporate_actions: Sequence[CorporateActionSpec] = (),
        risk_config: BacktestRiskConfig | None = None,
        request_id: str = "execution-analysis",
        _internal_substep: bool = False,
    ) -> ResearchExperimentModel:
        """Sweep execution friction assumptions and separate observed data from estimated costs."""
        total_scenarios = (
            len(slippage_bps_grid)
            * len(fee_multipliers)
            * len(spread_bps_grid)
            * len(volume_impact_bps_grid)
            * len(execution_delay_bars_grid)
        )
        if total_scenarios < 1:
            raise DomainValidationError("Execution sensitivity grid must yield >= 1 scenario.")
        if total_scenarios > self._settings.MAX_OPTIMIZATION_TRIALS_CAP:
            raise DomainValidationError(
                f"Execution grid size ({total_scenarios}) exceeds cap "
                f"({self._settings.MAX_OPTIMIZATION_TRIALS_CAP})."
            )
        for mult in fee_multipliers:
            if mult < ZERO or mult > Decimal("10"):
                raise DomainValidationError("fee_multipliers must be in [0, 10].")

        ctx = load_simulation_context(
            session,
            dataset_id=dataset_id,
            gap_policy=gap_policy,
            fee_schedule_code=fee_schedule_code,
            corporate_actions=corporate_actions,
        )
        strat = StrategyRegistry.create(strategy_id, params=strategy_params)
        strat.validate_compatibility(ctx.spec, ctx.dataset.timeframe)

        scenarios: list[dict[str, object]] = []
        gross_baseline_ret: Decimal | None = None
        baseline_by_delay: dict[int, Decimal | None] = {}

        with ResearchConcurrencyGuard(
            self._settings.MAX_CONCURRENT_RESEARCH_JOBS,
            bypass=_internal_substep,
        ):
            # Compute explicit zero-friction reference per execution_delay_bars so friction cost
            # drag never silently conflates signal-timing delay return shifts with cost drag.
            zero_cost_fee = _scale_fee_schedule(ctx.fee_schedule, ZERO)
            for delay_bars in sorted(set(execution_delay_bars_grid)):
                b_sim = self._engine.simulate_in_memory(
                    spec=ctx.spec,
                    timeframe=ctx.dataset.timeframe,
                    bars=ctx.bars,
                    fee_schedule=zero_cost_fee,
                    session_minutes=ctx.session_minutes,
                    strategy_id=strategy_id,
                    strategy_params=strat.params,
                    initial_capital=initial_capital,
                    slippage_bps=ZERO,
                    volume_impact_bps=ZERO,
                    spread_bps=ZERO,
                    execution_delay_bars=delay_bars,
                    max_participation_rate=max_participation_rate,
                    risk_config=risk_config,
                    gap_policy=ctx.gap_policy,
                    corporate_actions=ctx.corporate_actions,
                    point_in_time_ca_events=ctx.point_in_time_ca_events,
                    dataset_checksum_sha256=ctx.dataset.checksum_sha256,
                    dataset_status=ctx.dataset.status,
                )
                b_ret_raw = b_sim.metrics.get("total_return_pct")
                baseline_by_delay[delay_bars] = (
                    Decimal(str(b_ret_raw)) if b_ret_raw is not None else None
                )
            if 0 in baseline_by_delay:
                gross_baseline_ret = baseline_by_delay[0]
            else:
                first_delay = min(baseline_by_delay)
                gross_baseline_ret = baseline_by_delay[first_delay]

            combos = itertools.product(
                slippage_bps_grid,
                fee_multipliers,
                spread_bps_grid,
                volume_impact_bps_grid,
                execution_delay_bars_grid,
            )
            for slip_bps, fee_mult, spr_bps, imp_bps, delay_bars in combos:
                scaled_fee = _scale_fee_schedule(ctx.fee_schedule, fee_mult)
                sim = self._engine.simulate_in_memory(
                    spec=ctx.spec,
                    timeframe=ctx.dataset.timeframe,
                    bars=ctx.bars,
                    fee_schedule=scaled_fee,
                    session_minutes=ctx.session_minutes,
                    strategy_id=strategy_id,
                    strategy_params=strat.params,
                    initial_capital=initial_capital,
                    slippage_bps=slip_bps,
                    volume_impact_bps=imp_bps,
                    spread_bps=spr_bps,
                    execution_delay_bars=delay_bars,
                    max_participation_rate=max_participation_rate,
                    risk_config=risk_config,
                    gap_policy=ctx.gap_policy,
                    corporate_actions=ctx.corporate_actions,
                    point_in_time_ca_events=ctx.point_in_time_ca_events,
                    dataset_checksum_sha256=ctx.dataset.checksum_sha256,
                    dataset_status=ctx.dataset.status,
                )
                net_ret_raw = sim.metrics.get("total_return_pct")
                delay_ref_ret = baseline_by_delay.get(delay_bars)
                cost_drag = (
                    round_money(delay_ref_ret - Decimal(str(net_ret_raw)))
                    if delay_ref_ret is not None and net_ret_raw is not None
                    else None
                )
                delay_impact = (
                    round_money(gross_baseline_ret - delay_ref_ret)
                    if gross_baseline_ret is not None
                    and delay_ref_ret is not None
                    and delay_bars != 0
                    else ZERO
                )
                scenarios.append(
                    {
                        "configured_assumptions": {
                            "slippage_bps": format_decimal(slip_bps),
                            "fee_multiplier": format_decimal(fee_mult),
                            "spread_bps": format_decimal(spr_bps),
                            "volume_impact_bps": format_decimal(imp_bps),
                            "execution_delay_bars": delay_bars,
                            "max_participation_rate": format_decimal(max_participation_rate),
                        },
                        "estimated_execution_costs": {
                            "total_transaction_costs": serialize_metrics(sim.metrics).get(
                                "total_transaction_costs"
                            ),
                            "total_slippage_cost": serialize_metrics(sim.metrics).get(
                                "total_slippage_cost",
                                "0.00",
                            ),
                            "estimated_return_drag_pct": format_decimal(cost_drag)
                            if cost_drag is not None
                            else "Unavailable",
                            "execution_delay_return_shift_pct": format_decimal(delay_impact),
                        },
                        "simulated_performance": {
                            "final_equity": format_decimal(sim.final_equity),
                            "total_return_pct": serialize_metrics(sim.metrics).get(
                                "total_return_pct"
                            ),
                            "sharpe_ratio": serialize_metrics(sim.metrics).get("sharpe_ratio"),
                            "max_drawdown_pct": serialize_metrics(sim.metrics).get(
                                "max_drawdown_pct"
                            ),
                            "trades_count": len(sim.trades),
                            "turnover_pct": serialize_metrics(sim.metrics).get("turnover_pct"),
                        },
                    }
                )

        summary = {
            "provenance_classification": {
                "observed_market_data": {
                    "dataset_id": str(ctx.dataset.id),
                    "dataset_version": ctx.dataset.version,
                    "checksum_sha256": ctx.dataset.checksum_sha256,
                    "timeframe": ctx.dataset.timeframe,
                    "bars_count": len(ctx.bars),
                    "source": ctx.dataset.source,
                },
                "user_configured_assumptions": {
                    "fee_schedule_base": ctx.fee_schedule.schedule_id,
                    "max_participation_rate": format_decimal(max_participation_rate),
                    "gap_policy": ctx.gap_policy,
                },
                "actual_historical_broker_costs": (
                    "Unavailable (offline research simulation; no real broker executions)"
                ),
                "ca_adjustment_provenance": ctx.ca_adjustment_provenance,
            },
            "zero_friction_reference_return_pct": format_decimal(gross_baseline_ret)
            if gross_baseline_ret is not None
            else "Unavailable",
            "scenarios_count": len(scenarios),
            "scenarios": scenarios,
        }
        now_utc = datetime.now(UTC)
        exp = ResearchExperimentModel(
            experiment_type="EXECUTION_SENSITIVITY",
            name=name.strip(),
            status="COMPLETED",
            strategy_id=strategy_id,
            strategy_version=strat.METADATA.version,
            dataset_id=ctx.dataset.id,
            dataset_version=ctx.dataset.version,
            dataset_checksum_sha256=ctx.dataset.checksum_sha256,
            timeframe=ctx.dataset.timeframe,
            config_json={
                "strategy_params": serialize_json_value(strat.params),
                "scenarios_count": len(scenarios),
            },
            assumptions_json=summary["provenance_classification"],
            summary_json=summary,
            warnings_json=[
                "Execution cost sensitivity figures are simulated estimates under simplified "
                "bar-level slippage, spread, and volume-participation models.",
                "OHLCV bar-level simulation does not capture Level-2 queue priority, sub-bar "
                "market microstructure, or real broker fill latency.",
            ],
            progress_completed=len(scenarios),
            progress_total=len(scenarios),
            started_at=now_utc,
            completed_at=now_utc,
            created_at=now_utc,
        )
        session.add(exp)
        session.flush()
        self._audit.record(
            session,
            request_id=request_id,
            event_type="RESEARCH_EXECUTION_SENSITIVITY_COMPLETED",
            entity_type="research_experiment",
            entity_id=str(exp.id),
            actor="execution_analysis_service",
            payload={"scenarios_count": len(scenarios)},
            occurred_at=now_utc,
        )
        return exp
