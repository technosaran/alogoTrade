"""Deterministic zero-lookahead event-driven historical backtesting engine."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from typing import Any, Literal, overload
import uuid
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.backtesting.metrics import (
    ClosedTradeRecord,
    EquityBarRecord,
    compute_backtest_metrics,
)
from backend.core.config import Settings
from backend.core.domain import (
    FeeSchedule,
    InstrumentSpec,
    MarketBar,
    OrderSide,
    OrderType,
    PointInTimeCaEvent,
    validate_rights_entitlement_policy,
)
from backend.core.exceptions import (
    DomainValidationError,
    LiveTradingDisabledError,
    ResourceNotFoundError,
)
from backend.core.money import ZERO, format_decimal, quantize_to_step, round_money
from backend.execution.fees import FeeScheduleService
from backend.market_data.calendars import (
    MarketCalendarService,
    compute_calendar_session_minutes,
)
from backend.market_data.datasets import HistoricalDatasetService
from backend.market_data.instruments import InstrumentService
from backend.monitoring.audit import AuditService
from backend.storage.models.research import (
    BacktestEquityPointModel,
    BacktestOrderModel,
    BacktestRunModel,
    BacktestTradeModel,
)
from backend.strategies.base import StrategyContext
from backend.strategies.registry import StrategyRegistry

ENGINE_VERSION = "backtest-engine-2.2.0"
EXECUTION_MODEL_VERSION = "deterministic-ohlc-v2.0"
GAP_POLICIES: frozenset[str] = frozenset({"REJECT_INCOMPLETE", "ALLOW_GAPS_EXPLICIT"})
_TIMEFRAME_MINUTES: dict[str, int] = {
    "1m": 1,
    "5m": 5,
    "15m": 15,
    "1h": 60,
    "1d": 1440,
}


@dataclass(frozen=True, slots=True)
class CorporateActionSpec:
    """Manual/caller-supplied corporate action event on ex_date with explicit provenance."""

    ex_date: date
    action_type: Literal["SPLIT", "DIVIDEND"]
    ratio: Decimal
    source: str = "manual_user_entry"
    note: str = ""
    is_manual_override: bool = True

    def validate(self) -> None:
        if self.action_type not in {"SPLIT", "DIVIDEND"}:
            raise DomainValidationError(f"Unsupported corporate action type '{self.action_type}'.")
        if self.ratio <= ZERO:
            raise DomainValidationError(
                f"Corporate action ratio/amount must be positive; got {self.ratio}."
            )
        if not self.source.strip():
            raise DomainValidationError("Corporate action provenance 'source' cannot be empty.")
        if not self.is_manual_override:
            raise DomainValidationError(
                "Corporate actions in Phase 2 are manually supplied only and cannot claim "
                "is_manual_override=False without an automated verified feed."
            )

    def to_json_dict(self) -> dict[str, object]:
        return {
            "ex_date": self.ex_date.isoformat(),
            "action_type": self.action_type,
            "ratio": format_decimal(self.ratio),
            "source": self.source.strip(),
            "note": self.note.strip(),
            "is_manual_override": True,
            "verification_status": "UNVERIFIED_MANUAL",
            "is_verified": False,
        }


@dataclass(frozen=True, slots=True)
class BacktestRiskConfig:
    """Configurable pre-trade and runtime risk limits enforced during backtesting."""

    max_position_pct: Decimal = Decimal("1.00")
    max_capital_allocation_pct: Decimal = Decimal("1.00")
    max_order_notional: Decimal = Decimal("10000000")
    max_daily_loss: Decimal | None = None
    max_drawdown_pct: Decimal = Decimal("0.50")

    def validate(self, initial_capital: Decimal) -> Decimal:
        """Validate bounds and return effective positive max_daily_loss."""
        if self.max_position_pct <= ZERO or self.max_position_pct > Decimal("1"):
            raise DomainValidationError("max_position_pct must be in (0, 1].")
        if self.max_capital_allocation_pct <= ZERO or self.max_capital_allocation_pct > Decimal(
            "1"
        ):
            raise DomainValidationError("max_capital_allocation_pct must be in (0, 1].")
        if self.max_order_notional <= ZERO:
            raise DomainValidationError("max_order_notional must be strictly positive.")
        if self.max_drawdown_pct <= ZERO or self.max_drawdown_pct > Decimal("1"):
            raise DomainValidationError("max_drawdown_pct must be in (0, 1].")
        eff_daily = (
            self.max_daily_loss
            if self.max_daily_loss is not None
            else round_money(initial_capital * Decimal("0.20"))
        )
        if eff_daily <= ZERO:
            raise DomainValidationError("max_daily_loss must be strictly positive.")
        return eff_daily

    def to_json_dict(self, effective_daily_loss: Decimal) -> dict[str, object]:
        return {
            "max_position_pct": format_decimal(self.max_position_pct),
            "max_capital_allocation_pct": format_decimal(self.max_capital_allocation_pct),
            "max_order_notional": format_decimal(self.max_order_notional),
            "max_daily_loss": format_decimal(effective_daily_loss),
            "max_drawdown_pct": format_decimal(self.max_drawdown_pct),
        }


class _CausalBarPrefixView(Sequence[MarketBar]):
    """Zero-copy read-only prefix view preventing future-bar access in O(1)."""

    __slots__ = ("_bars", "_length")

    def __init__(self, bars: Sequence[MarketBar], length: int) -> None:
        self._bars = bars
        self._length = length

    def __len__(self) -> int:
        return self._length

    @overload
    def __getitem__(self, index: int) -> MarketBar: ...

    @overload
    def __getitem__(self, index: slice) -> tuple[MarketBar, ...]: ...

    def __getitem__(self, index: int | slice) -> MarketBar | tuple[MarketBar, ...]:
        if isinstance(index, slice):
            start, stop, step = index.indices(self._length)
            return tuple(self._bars[i] for i in range(start, stop, step))
        norm = index + self._length if index < 0 else index
        if norm < 0 or norm >= self._length:
            raise IndexError("Causal bar prefix index out of range.")
        return self._bars[norm]


@dataclass
class _PendingBacktestOrder:
    order_id: uuid.UUID
    logical_order_id: uuid.UUID
    signal_bar_index: int
    signal_timestamp: datetime
    min_exec_bar_index: int
    side: OrderSide
    order_type: OrderType
    quantity: Decimal
    filled_quantity: Decimal
    limit_price: Decimal | None
    stop_price: Decimal | None
    reason: str
    event_sequence: int = 0
    stop_triggered: bool = False
    max_pending_bars: int | None = None

    def next_event(
        self,
        *,
        run_id: uuid.UUID,
        execution_bar_index: int | None,
        execution_timestamp: datetime | None,
        event_fill_quantity: Decimal,
        fill_price: Decimal | None,
        status: str,
        reason: str,
    ) -> BacktestOrderModel:
        """Emit an immutable audit event linked by logical_order_id."""
        self.event_sequence += 1
        remaining = round_money(max(ZERO, self.quantity - self.filled_quantity))
        return BacktestOrderModel(
            id=uuid.uuid4(),
            logical_order_id=self.logical_order_id,
            event_sequence=self.event_sequence,
            backtest_run_id=run_id,
            signal_bar_index=self.signal_bar_index,
            signal_timestamp=self.signal_timestamp,
            execution_bar_index=execution_bar_index,
            execution_timestamp=execution_timestamp,
            side=self.side.value,
            order_type=self.order_type.value,
            quantity=self.quantity,
            event_fill_quantity=round_money(event_fill_quantity),
            filled_quantity=round_money(self.filled_quantity),
            remaining_quantity=remaining,
            limit_price=self.limit_price,
            stop_price=self.stop_price,
            fill_price=fill_price,
            status=status,
            reason=reason[:500],
        )


@dataclass(frozen=True, slots=True)
class BacktestComparisonReport:
    """Validated apples-to-apples multi-strategy backtest comparison."""

    dataset_id: uuid.UUID
    dataset_version: int
    dataset_checksum_sha256: str
    instrument_id: uuid.UUID
    timeframe: str
    start_timestamp: datetime
    end_timestamp: datetime
    initial_capital: Decimal
    fee_schedule_code: str
    slippage_bps: Decimal
    volume_impact_bps: Decimal
    max_participation_rate: Decimal
    execution_dataset_id: uuid.UUID | None
    session_minutes_per_day: int
    gap_policy: str
    execution_model: str
    risk_free_rate: Decimal
    runs: tuple[BacktestRunModel, ...]
    equity_series_by_run: dict[uuid.UUID, list[BacktestEquityPointModel]]


@dataclass(frozen=True, slots=True)
class InMemoryBacktestResult:
    """Deterministic in-memory simulation output shared by backtest and Phase 5 research."""

    run_id: uuid.UUID
    strategy_id: str
    strategy_version: str
    serialized_params: dict[str, object]
    final_equity: Decimal
    metrics: dict[str, object]
    trades: list[ClosedTradeRecord]
    equity_points: list[EquityBarRecord]
    order_records: list[BacktestOrderModel]
    open_position_summary: dict[str, object] | None
    daily_realized_pnls: list[Decimal]
    fee_snapshot: dict[str, object]
    risk_config_snapshot: dict[str, object]
    assumptions: dict[str, object]
    start_timestamp: datetime
    end_timestamp: datetime


class BacktestingEngine:
    """Deterministic historical simulator isolated from Phase 1 paper/live execution."""

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        dataset_service: HistoricalDatasetService | None = None,
        fee_service: FeeScheduleService | None = None,
        instrument_service: InstrumentService | None = None,
        calendar_service: MarketCalendarService | None = None,
        audit_service: AuditService | None = None,
    ) -> None:
        self._settings = settings or Settings(_env_file=None)
        if self._settings.LIVE_TRADING_ENABLED:
            raise LiveTradingDisabledError("Live trading must remain disabled in Phase 2.")
        self._datasets = dataset_service or HistoricalDatasetService()
        self._fees = fee_service or FeeScheduleService()
        self._instruments = instrument_service or InstrumentService()
        self._calendars = calendar_service or MarketCalendarService()
        self._audit = audit_service or AuditService()

    def run_backtest(
        self,
        session: Session,
        *,
        dataset_id: uuid.UUID,
        strategy_id: str,
        strategy_params: dict[str, Any] | None = None,
        initial_capital: Decimal,
        fee_schedule_code: str | None = None,
        slippage_bps: Decimal = Decimal("5"),
        volume_impact_bps: Decimal = ZERO,
        max_participation_rate: Decimal = Decimal("0.10"),
        risk_config: BacktestRiskConfig | None = None,
        gap_policy: str = "REJECT_INCOMPLETE",
        risk_free_rate: Decimal = ZERO,
        execution_dataset_id: uuid.UUID | None = None,
        corporate_actions: Sequence[CorporateActionSpec] = (),
        start_timestamp: datetime | None = None,
        end_timestamp: datetime | None = None,
        adjustment_mode: str = "DATASET_DEFAULT",
        ca_eligibility_policy: str = "VERIFIED_ONLY",
        include_unverified_ca: bool = False,
        include_dividend_adjustments: bool = False,
        ca_cutoff_mode: str = "POINT_IN_TIME",
        ca_cutoff_date: date | None = None,
        rights_entitlement_policy: str | None = None,
        rights_entitlement_sale_price: Decimal | None = None,
        reproduced_from_run_id: uuid.UUID | None = None,
        request_id: str = "system",
    ) -> BacktestRunModel:
        """Execute and persist an immutable deterministic historical backtest."""
        if self._settings.LIVE_TRADING_ENABLED:
            raise LiveTradingDisabledError("Live trading is strictly disabled.")
        if initial_capital <= ZERO:
            raise DomainValidationError("initial_capital must be strictly positive.")
        if slippage_bps < ZERO or slippage_bps > Decimal("500"):
            raise DomainValidationError("slippage_bps must be in [0, 500].")
        if volume_impact_bps < ZERO or volume_impact_bps > Decimal("500"):
            raise DomainValidationError("volume_impact_bps must be in [0, 500].")
        if max_participation_rate <= ZERO or max_participation_rate > Decimal("1"):
            raise DomainValidationError("max_participation_rate must be in (0, 1].")
        clean_gap_policy = gap_policy.strip().upper()
        if clean_gap_policy not in GAP_POLICIES:
            raise DomainValidationError(
                f"Invalid gap_policy '{gap_policy}'; expected one of {sorted(GAP_POLICIES)}."
            )
        if risk_free_rate < ZERO or risk_free_rate > Decimal("1"):
            raise DomainValidationError("risk_free_rate must be in [0, 1].")

        ca_list = list(corporate_actions)
        seen_ca_keys: set[tuple[date, str]] = set()
        for ca in ca_list:
            ca.validate()
            ca_key = (ca.ex_date, ca.action_type)
            if ca_key in seen_ca_keys:
                raise DomainValidationError(
                    f"Duplicate corporate_action '{ca.action_type}' on ex_date "
                    f"{ca.ex_date.isoformat()} rejected to prevent double adjustment."
                )
            seen_ca_keys.add(ca_key)

        effective_risk = risk_config or BacktestRiskConfig()
        effective_risk.validate(initial_capital)

        dataset, instrument, bars, ca_provenance, pit_ca_events = (
            self._datasets.load_simulation_market_bars(
                session,
                dataset_id,
                start=start_timestamp,
                end=end_timestamp,
                adjustment_mode=adjustment_mode,
                ca_eligibility_policy=ca_eligibility_policy,
                include_unverified_ca=include_unverified_ca,
                include_dividend_adjustments=include_dividend_adjustments,
                ca_cutoff_mode=ca_cutoff_mode,
                ca_cutoff_date=ca_cutoff_date,
                rights_entitlement_policy=rights_entitlement_policy,
                rights_entitlement_sale_price=rights_entitlement_sale_price,
            )
        )

        # Reject corrupted/invalid-timestamp/partial datasets unconditionally.
        if dataset.status in {"REJECTED", "PARTIAL_REJECTED", "INVALID_TIMESTAMPS"} or (
            dataset.rejected_count > 0
        ):
            raise DomainValidationError(
                f"Historical dataset '{dataset.dataset_tag}' has status={dataset.status} "
                f"(rejected_count={dataset.rejected_count}) and cannot be backtested. "
                "Clean the source CSV and import a valid dataset version."
            )

        extra_notes: list[str] = []
        has_gaps_or_coverage_issue = (
            dataset.status in {"INCOMPLETE_GAPS", "INSUFFICIENT_COVERAGE"}
            or dataset.missing_bars_count > 0
        )
        if has_gaps_or_coverage_issue:
            if clean_gap_policy == "REJECT_INCOMPLETE":
                raise DomainValidationError(
                    f"Historical dataset '{dataset.dataset_tag}' has status={dataset.status} "
                    f"(missing_bars={dataset.missing_bars_count}) and cannot be backtested "
                    "under gap_policy='REJECT_INCOMPLETE'. Fix gaps or explicitly configure "
                    "gap_policy='ALLOW_GAPS_EXPLICIT'."
                )
            extra_notes.append(
                f"Incomplete dataset explicitly permitted via gap_policy='ALLOW_GAPS_EXPLICIT' "
                f"(status={dataset.status}, missing_bars={dataset.missing_bars_count})."
            )

        if len(bars) < 2:
            raise DomainValidationError(
                "At least 2 chronological market bars are required to simulate next-bar execution."
            )
        if ca_list and (dataset.is_adjusted or ca_provenance is not None):
            raise DomainValidationError(
                "Cannot apply corporate_actions to a dataset with is_adjusted=True."
            )

        exec_bars: list[MarketBar] = []
        exec_timeframe: str | None = None
        if execution_dataset_id is not None:
            exec_ds, _, exec_bars = self._datasets.load_market_bars(
                session,
                execution_dataset_id,
                start=bars[0].timestamp,
                end=bars[-1].timestamp,
            )
            if exec_ds.instrument_id != dataset.instrument_id:
                raise DomainValidationError(
                    "execution_dataset_id must reference the same instrument as dataset_id."
                )
            if ca_list and exec_ds.is_adjusted:
                raise DomainValidationError(
                    "Cannot apply corporate_actions when execution_dataset_id has is_adjusted=True."
                )
            if _TIMEFRAME_MINUTES.get(exec_ds.timeframe, 999999) >= _TIMEFRAME_MINUTES.get(
                dataset.timeframe, 0
            ):
                raise DomainValidationError(
                    f"execution_dataset_id timeframe ({exec_ds.timeframe}) must be strictly "
                    f"finer than primary dataset timeframe ({dataset.timeframe})."
                )
            if exec_ds.status in {"REJECTED", "PARTIAL_REJECTED", "INVALID_TIMESTAMPS"} or (
                exec_ds.rejected_count > 0
            ):
                raise DomainValidationError(
                    f"Execution dataset '{exec_ds.dataset_tag}' has status={exec_ds.status} "
                    "and cannot be used for sub-bar replay."
                )
            if (
                exec_ds.status in {"INCOMPLETE_GAPS", "INSUFFICIENT_COVERAGE"}
                or exec_ds.missing_bars_count > 0
            ) and clean_gap_policy == "REJECT_INCOMPLETE":
                raise DomainValidationError(
                    f"Execution dataset '{exec_ds.dataset_tag}' has missing gaps/coverage "
                    "under gap_policy='REJECT_INCOMPLETE'."
                )
            exec_timeframe = exec_ds.timeframe
            if clean_gap_policy == "REJECT_INCOMPLETE":
                chk_ptr = 0
                for b_idx in range(1, len(bars)):
                    w_prev = bars[b_idx - 1].timestamp
                    w_cur = bars[b_idx].timestamp
                    while chk_ptr < len(exec_bars) and exec_bars[chk_ptr].timestamp <= w_prev:
                        chk_ptr += 1
                    if chk_ptr >= len(exec_bars) or exec_bars[chk_ptr].timestamp > w_cur:
                        raise DomainValidationError(
                            f"Execution dataset missing sub-bars for primary bar "
                            f"{w_cur.isoformat()} under gap_policy='REJECT_INCOMPLETE'."
                        )
            extra_notes.append(
                f"Sub-bar execution replay enabled via {exec_ds.dataset_tag} "
                f"({len(exec_bars)} sub-bars); primary-OHLC fallback is strictly disabled."
            )

        if ca_list:
            sources = sorted({ca.source.strip() for ca in ca_list})
            extra_notes.append(
                f"Applied {len(ca_list)} manually supplied corporate action(s) "
                f"(provenance: {', '.join(sources)}; unverified against external corporate-action "
                "feeds)."
            )

        cal = self._calendars.get_calendar(session, instrument.calendar_code)
        session_minutes = compute_calendar_session_minutes(cal)
        spec = self._instruments.to_spec(instrument)
        strategy = StrategyRegistry.create(strategy_id, params=strategy_params)
        strategy.validate_compatibility(spec, dataset.timeframe)

        self._fees.seed_defaults(session)
        fee_schedule = self._fees.resolve_for_instrument(
            session,
            schedule_code=fee_schedule_code,
            region=spec.instrument_id.region,
            exchange=spec.instrument_id.exchange,
            segment=spec.segment,
            currency=spec.instrument_id.currency,
            as_of_date=bars[-1].timestamp.date(),
        )

        sim = self.simulate_in_memory(
            spec=spec,
            timeframe=dataset.timeframe,
            bars=bars,
            fee_schedule=fee_schedule,
            session_minutes=session_minutes,
            strategy_id=strategy_id,
            strategy_params=strategy_params,
            initial_capital=initial_capital,
            slippage_bps=slippage_bps,
            volume_impact_bps=volume_impact_bps,
            max_participation_rate=max_participation_rate,
            risk_config=effective_risk,
            gap_policy=clean_gap_policy,
            risk_free_rate=risk_free_rate,
            corporate_actions=ca_list,
            point_in_time_ca_events=pit_ca_events,
            rights_entitlement_policy=rights_entitlement_policy,
            rights_entitlement_sale_price=rights_entitlement_sale_price,
            exec_bars=exec_bars,
            exec_timeframe=exec_timeframe,
            execution_dataset_id=execution_dataset_id,
            dataset_checksum_sha256=dataset.checksum_sha256,
            dataset_status=dataset.status,
            extra_notes=extra_notes,
        )

        run_assumptions = dict(sim.assumptions)
        if ca_provenance is not None:
            run_assumptions["ca_adjustment_provenance"] = ca_provenance

        now_utc = datetime.now(UTC)
        run_model = BacktestRunModel(
            id=sim.run_id,
            reproduced_from_run_id=reproduced_from_run_id,
            dataset_id=dataset.id,
            dataset_version=dataset.version,
            dataset_checksum_sha256=dataset.checksum_sha256,
            instrument_id=instrument.id,
            timeframe=dataset.timeframe,
            strategy_id=sim.strategy_id,
            strategy_version=sim.strategy_version,
            strategy_params=sim.serialized_params,
            initial_capital=round_money(initial_capital),
            final_equity=sim.final_equity,
            fee_schedule_code=fee_schedule.schedule_id,
            fee_schedule_snapshot=sim.fee_snapshot,
            slippage_bps=slippage_bps,
            volume_impact_bps=volume_impact_bps,
            max_participation_rate=max_participation_rate,
            execution_dataset_id=execution_dataset_id,
            session_minutes_per_day=session_minutes,
            corporate_actions=[ca.to_json_dict() for ca in ca_list] if ca_list else None,
            risk_config=sim.risk_config_snapshot,
            assumptions=run_assumptions,
            metrics=sim.metrics,
            gap_policy=clean_gap_policy,
            execution_model=EXECUTION_MODEL_VERSION,
            risk_free_rate=round_money(risk_free_rate),
            finished_with_open_position=sim.open_position_summary is not None,
            open_position=sim.open_position_summary,
            engine_version=ENGINE_VERSION,
            start_timestamp=sim.start_timestamp,
            end_timestamp=sim.end_timestamp,
            status="SUCCEEDED",
            created_at=now_utc,
            completed_at=now_utc,
        )
        session.add(run_model)
        session.flush()

        for ord_row in sim.order_records:
            session.add(ord_row)
        for tr_row in sim.trades:
            session.add(
                BacktestTradeModel(
                    backtest_run_id=sim.run_id,
                    entry_bar_index=tr_row.entry_bar_index,
                    exit_bar_index=tr_row.exit_bar_index,
                    entry_timestamp=tr_row.entry_timestamp,
                    exit_timestamp=tr_row.exit_timestamp,
                    side="LONG",
                    quantity=tr_row.quantity,
                    entry_price=tr_row.entry_price,
                    exit_price=tr_row.exit_price,
                    gross_pnl=tr_row.gross_pnl,
                    fees_and_taxes=tr_row.fees_and_taxes,
                    slippage_cost=tr_row.slippage_cost,
                    net_pnl=tr_row.net_pnl,
                    return_pct=tr_row.return_pct,
                    holding_bars=tr_row.holding_bars,
                    holding_seconds=tr_row.holding_seconds,
                    entry_reason=tr_row.entry_reason,
                    exit_reason=tr_row.exit_reason,
                )
            )
        for eq_row in sim.equity_points:
            session.add(
                BacktestEquityPointModel(
                    backtest_run_id=sim.run_id,
                    bar_index=eq_row.bar_index,
                    bar_timestamp=eq_row.bar_timestamp,
                    position_quantity=eq_row.position_quantity,
                    cash_balance=eq_row.cash_balance,
                    market_value=eq_row.market_value,
                    equity=eq_row.equity,
                    drawdown_amount=eq_row.drawdown_amount,
                    drawdown_pct=eq_row.drawdown_pct,
                    daily_realized_pnl=eq_row.daily_realized_pnl,
                )
            )
        session.flush()

        self._audit.record(
            session,
            request_id=request_id,
            event_type="BACKTEST_COMPLETED",
            entity_type="backtest_run",
            entity_id=str(run_model.id),
            actor="backtest_engine",
            payload={
                "strategy_id": run_model.strategy_id,
                "dataset_id": str(run_model.dataset_id),
                "dataset_version": run_model.dataset_version,
                "gap_policy": run_model.gap_policy,
                "final_equity": format_decimal(run_model.final_equity),
                "finished_with_open_position": run_model.finished_with_open_position,
                "trades": len(sim.trades),
            },
            occurred_at=now_utc,
        )
        return run_model

    def simulate_in_memory(
        self,
        *,
        spec: InstrumentSpec,
        timeframe: str,
        bars: Sequence[MarketBar],
        fee_schedule: FeeSchedule,
        session_minutes: int,
        strategy_id: str,
        strategy_params: dict[str, Any] | None = None,
        initial_capital: Decimal,
        slippage_bps: Decimal = Decimal("5"),
        volume_impact_bps: Decimal = ZERO,
        spread_bps: Decimal = ZERO,
        execution_delay_bars: int = 0,
        max_participation_rate: Decimal = Decimal("0.10"),
        risk_config: BacktestRiskConfig | None = None,
        gap_policy: str = "REJECT_INCOMPLETE",
        risk_free_rate: Decimal = ZERO,
        corporate_actions: Sequence[CorporateActionSpec] = (),
        point_in_time_ca_events: Sequence[PointInTimeCaEvent] = (),
        rights_entitlement_policy: str | None = None,
        rights_entitlement_sale_price: Decimal | None = None,
        exec_bars: Sequence[MarketBar] = (),
        exec_timeframe: str | None = None,
        execution_dataset_id: uuid.UUID | None = None,
        dataset_checksum_sha256: str = "",
        dataset_status: str = "VALID",
        eval_start_bar_index: int = 0,
        extra_notes: Sequence[str] = (),
    ) -> InMemoryBacktestResult:
        """Execute deterministic zero-lookahead simulation without DB writes."""
        if initial_capital <= ZERO:
            raise DomainValidationError("initial_capital must be strictly positive.")
        if slippage_bps < ZERO or slippage_bps > Decimal("500"):
            raise DomainValidationError("slippage_bps must be in [0, 500].")
        if volume_impact_bps < ZERO or volume_impact_bps > Decimal("500"):
            raise DomainValidationError("volume_impact_bps must be in [0, 500].")
        if spread_bps < ZERO or spread_bps > Decimal("500"):
            raise DomainValidationError("spread_bps must be in [0, 500].")
        if execution_delay_bars < 0 or execution_delay_bars > 10:
            raise DomainValidationError("execution_delay_bars must be in [0, 10].")
        if max_participation_rate <= ZERO or max_participation_rate > Decimal("1"):
            raise DomainValidationError("max_participation_rate must be in (0, 1].")
        if eval_start_bar_index < 0 or eval_start_bar_index >= len(bars) - 1:
            raise DomainValidationError(
                "eval_start_bar_index must leave at least 2 chronological bars for evaluation."
            )

        ca_list = list(corporate_actions)
        pit_list = list(point_in_time_ca_events)
        if ca_list and pit_list:
            raise DomainValidationError(
                "Cannot mix manual corporate_actions with dynamic DB point_in_time_ca_events."
            )
        clean_rights_policy, clean_rights_sale_px = validate_rights_entitlement_policy(
            rights_entitlement_policy,
            sale_price=rights_entitlement_sale_price,
            required=any(ev.action_type == "RIGHTS" for ev in pit_list),
        )
        seen_ca_keys: set[tuple[date, str]] = set()
        for ca in ca_list:
            ca.validate()
            ca_key = (ca.ex_date, ca.action_type)
            if ca_key in seen_ca_keys:
                raise DomainValidationError(
                    f"Duplicate corporate_action '{ca.action_type}' on ex_date "
                    f"{ca.ex_date.isoformat()} rejected to prevent double adjustment."
                )
            seen_ca_keys.add(ca_key)
        effective_risk = risk_config or BacktestRiskConfig()
        effective_daily_loss = effective_risk.validate(initial_capital)
        clean_gap_policy = gap_policy.strip().upper()
        strategy = StrategyRegistry.create(strategy_id, params=strategy_params)
        strategy.validate_compatibility(spec, timeframe)

        # Pure in-memory deterministic simulation loop
        cash_balance = round_money(initial_capital)
        position_qty = ZERO
        open_cost_basis = ZERO
        avg_entry_price = ZERO
        entry_bar_idx = eval_start_bar_index
        entry_ts = bars[eval_start_bar_index].timestamp
        entry_reason = ""
        accum_entry_fees = ZERO
        accum_entry_slip = ZERO
        realized_gross_pnl = ZERO
        realized_net_pnl = ZERO
        dividends_received = ZERO
        splits_applied_count = 0
        rights_sale_proceeds = ZERO
        rights_subscription_cost = ZERO
        rights_subscribed_shares = ZERO
        rights_audit_events: list[dict[str, object]] = []
        total_traded_notional = ZERO

        ca_by_date: dict[date, list[tuple[str, Decimal, Decimal, PointInTimeCaEvent | None]]] = {}
        _ca_sort_order = {"SPLIT": 0, "BONUS": 1, "RIGHTS": 2, "DIVIDEND": 3}
        for ca in ca_list:
            ca_by_date.setdefault(ca.ex_date, []).append(
                (
                    ca.action_type,
                    ca.ratio if ca.action_type == "SPLIT" else Decimal("1"),
                    ca.ratio if ca.action_type == "DIVIDEND" else ZERO,
                    None,
                )
            )
        for ev in pit_list:
            ca_by_date.setdefault(ev.ex_date, []).append(
                (ev.action_type, ev.share_multiplier, ev.cash_per_share, ev)
            )
        applied_ca_dates: set[date] = set()
        sub_ptr = 0

        peak_equity = cash_balance
        tz = ZoneInfo(spec.timezone)
        daily_pnl_map: dict[date, Decimal] = {}
        pit_prefix_bars: list[MarketBar] = []
        last_active_pit_count = -1

        pending_order: _PendingBacktestOrder | None = None
        order_records: list[BacktestOrderModel] = []
        trade_records: list[ClosedTradeRecord] = []
        equity_records: list[EquityBarRecord] = []

        total_tx_costs = ZERO
        total_slip_cost = ZERO
        risk_rejections = 0
        ambiguous_ohlc_count = 0
        partial_fills_count = 0
        missing_subbar_windows = 0
        seen_bar_ts: set[datetime] = set()
        run_id = uuid.uuid4()
        bars_tuple = tuple(bars)

        for idx, bar in enumerate(bars):
            if bar.timestamp in seen_bar_ts:
                raise DomainValidationError(
                    f"Duplicate bar timestamp {bar.timestamp.isoformat()} encountered in backtest."
                )
            seen_bar_ts.add(bar.timestamp)
            if idx < eval_start_bar_index:
                continue

            local_day = bar.timestamp.astimezone(tz).date()
            daily_pnl_map.setdefault(local_day, ZERO)

            if local_day not in applied_ca_dates and local_day in ca_by_date:
                applied_ca_dates.add(local_day)
                day_actions = sorted(
                    ca_by_date[local_day],
                    key=lambda item: _ca_sort_order.get(item[0], 99),
                )
                for ev_type, share_mult, cash_per_share, pit_ev in day_actions:
                    if ev_type in {"SPLIT", "BONUS"} and share_mult != Decimal("1"):
                        splits_applied_count += 1
                        if position_qty > ZERO:
                            raw_scaled = position_qty * share_mult
                            scaled_lots = quantize_to_step(
                                raw_scaled, spec.lot_size, rounding=ROUND_DOWN
                            )
                            frac_rem = raw_scaled - scaled_lots
                            if frac_rem > ZERO:
                                cash_in_lieu = round_money(frac_rem * bar.open)
                                cash_balance = round_money(cash_balance + cash_in_lieu)
                                if raw_scaled > ZERO:
                                    keep_frac = scaled_lots / raw_scaled
                                    basis_frac = round_money(open_cost_basis * keep_frac)
                                    fee_frac = round_money(accum_entry_fees * keep_frac)
                                    slip_frac = round_money(accum_entry_slip * keep_frac)
                                    frac_basis = round_money(open_cost_basis - basis_frac)
                                    frac_net_pnl = round_money(cash_in_lieu - frac_basis)
                                    realized_gross_pnl = round_money(
                                        realized_gross_pnl + frac_net_pnl
                                    )
                                    realized_net_pnl = round_money(realized_net_pnl + frac_net_pnl)
                                    daily_pnl_map[local_day] = round_money(
                                        daily_pnl_map[local_day] + frac_net_pnl
                                    )
                                    open_cost_basis = basis_frac
                                    accum_entry_fees = fee_frac
                                    accum_entry_slip = slip_frac
                            position_qty = scaled_lots
                            if position_qty > ZERO:
                                avg_entry_price = round_money(open_cost_basis / position_qty)
                            else:
                                avg_entry_price = ZERO
                                open_cost_basis = ZERO
                                accum_entry_fees = ZERO
                                accum_entry_slip = ZERO
                        if pending_order is not None:
                            pending_order.quantity = quantize_to_step(
                                pending_order.quantity * share_mult,
                                spec.lot_size,
                                rounding=ROUND_DOWN,
                            )
                            pending_order.filled_quantity = quantize_to_step(
                                pending_order.filled_quantity * share_mult,
                                spec.lot_size,
                                rounding=ROUND_DOWN,
                            )
                            if pending_order.limit_price is not None:
                                pending_order.limit_price = round_money(
                                    pending_order.limit_price / share_mult
                                )
                            if pending_order.stop_price is not None:
                                pending_order.stop_price = round_money(
                                    pending_order.stop_price / share_mult
                                )
                            if (
                                pending_order.quantity <= ZERO
                                or pending_order.filled_quantity >= pending_order.quantity
                            ):
                                order_records.append(
                                    pending_order.next_event(
                                        run_id=run_id,
                                        execution_bar_index=idx,
                                        execution_timestamp=bar.timestamp,
                                        event_fill_quantity=ZERO,
                                        fill_price=None,
                                        status="CANCELLED",
                                        reason="Pending order cancelled after split lot rounding.",
                                    )
                                )
                                pending_order = None
                    elif ev_type == "RIGHTS" and pit_ev is not None:
                        if pending_order is not None and pending_order.order_type in {
                            OrderType.LIMIT,
                            OrderType.STOP,
                            OrderType.STOP_LIMIT,
                        }:
                            order_records.append(
                                pending_order.next_event(
                                    run_id=run_id,
                                    execution_bar_index=idx,
                                    execution_timestamp=bar.timestamp,
                                    event_fill_quantity=ZERO,
                                    fill_price=None,
                                    status="CANCELLED",
                                    reason="Pending limit/stop order cancelled on RIGHTS ex-date.",
                                )
                            )
                            pending_order = None
                        if (
                            pit_ev.rights_ratio is None
                            or pit_ev.rights_ratio <= ZERO
                            or pit_ev.subscription_price is None
                            or pit_ev.subscription_price <= ZERO
                        ):
                            raise DomainValidationError(
                                f"RIGHTS event {pit_ev.action_id} missing ratio/subscription_price."
                            )
                        pre_qty = position_qty
                        pre_cash = cash_balance
                        raw_ent = pre_qty * pit_ev.rights_ratio
                        entitled_lots = (
                            quantize_to_step(raw_ent, spec.lot_size, rounding=ROUND_DOWN)
                            if raw_ent > ZERO
                            else ZERO
                        )
                        if clean_rights_policy == "SUBSCRIBE":
                            sub_px = pit_ev.subscription_price
                            max_afford = (
                                quantize_to_step(
                                    cash_balance / sub_px, spec.lot_size, rounding=ROUND_DOWN
                                )
                                if cash_balance > ZERO
                                else ZERO
                            )
                            subscribed = min(entitled_lots, max_afford)
                            lapsed = round_money(entitled_lots - subscribed)
                            sub_cost = (
                                round_money(subscribed * sub_px) if subscribed > ZERO else ZERO
                            )
                            if subscribed > ZERO:
                                cash_balance = round_money(cash_balance - sub_cost)
                                open_cost_basis = round_money(open_cost_basis + sub_cost)
                                position_qty = round_money(position_qty + subscribed)
                                avg_entry_price = round_money(open_cost_basis / position_qty)
                                total_traded_notional = round_money(
                                    total_traded_notional + sub_cost
                                )
                                rights_subscription_cost = round_money(
                                    rights_subscription_cost + sub_cost
                                )
                                rights_subscribed_shares = round_money(
                                    rights_subscribed_shares + subscribed
                                )
                            if entitled_lots == ZERO:
                                r_status = "NO_ELIGIBLE_HOLDINGS"
                            elif lapsed > ZERO and subscribed > ZERO:
                                r_status = "PARTIAL_INSUFFICIENT_CASH"
                            elif lapsed > ZERO:
                                r_status = "LAPSED_INSUFFICIENT_CASH"
                            else:
                                r_status = "SUBSCRIBED"
                            rights_audit_events.append(
                                {
                                    "action_id": pit_ev.action_id,
                                    "ex_date": pit_ev.ex_date.isoformat(),
                                    "policy": "SUBSCRIBE",
                                    "status": r_status,
                                    "pre_position_qty": format_decimal(pre_qty),
                                    "rights_ratio": format_decimal(pit_ev.rights_ratio),
                                    "entitled_lots": format_decimal(entitled_lots),
                                    "subscribed_shares": format_decimal(subscribed),
                                    "lapsed_shares": format_decimal(lapsed),
                                    "subscription_price": format_decimal(sub_px),
                                    "cash_delta": format_decimal(-sub_cost),
                                    "cash_before": format_decimal(pre_cash),
                                    "cash_after": format_decimal(cash_balance),
                                    "post_position_qty": format_decimal(position_qty),
                                }
                            )
                        elif clean_rights_policy == "SELL_ENTITLEMENT":
                            if clean_rights_sale_px is None or clean_rights_sale_px <= ZERO:
                                raise DomainValidationError(
                                    "SELL_ENTITLEMENT requires positive sale price."
                                )
                            proceeds = (
                                round_money(entitled_lots * clean_rights_sale_px)
                                if entitled_lots > ZERO
                                else ZERO
                            )
                            if proceeds > ZERO:
                                cash_balance = round_money(cash_balance + proceeds)
                                rights_sale_proceeds = round_money(rights_sale_proceeds + proceeds)
                                realized_gross_pnl = round_money(realized_gross_pnl + proceeds)
                                realized_net_pnl = round_money(realized_net_pnl + proceeds)
                                daily_pnl_map[local_day] = round_money(
                                    daily_pnl_map[local_day] + proceeds
                                )
                                total_traded_notional = round_money(
                                    total_traded_notional + proceeds
                                )
                            rights_audit_events.append(
                                {
                                    "action_id": pit_ev.action_id,
                                    "ex_date": pit_ev.ex_date.isoformat(),
                                    "policy": "SELL_ENTITLEMENT",
                                    "status": (
                                        "ENTITLEMENT_SOLD"
                                        if proceeds > ZERO
                                        else "NO_ELIGIBLE_HOLDINGS"
                                    ),
                                    "pre_position_qty": format_decimal(pre_qty),
                                    "rights_ratio": format_decimal(pit_ev.rights_ratio),
                                    "entitled_lots": format_decimal(entitled_lots),
                                    "subscribed_shares": "0",
                                    "sale_price": format_decimal(clean_rights_sale_px),
                                    "cash_delta": format_decimal(proceeds),
                                    "cash_before": format_decimal(pre_cash),
                                    "cash_after": format_decimal(cash_balance),
                                    "post_position_qty": format_decimal(position_qty),
                                }
                            )
                        else:
                            rights_audit_events.append(
                                {
                                    "action_id": pit_ev.action_id,
                                    "ex_date": pit_ev.ex_date.isoformat(),
                                    "policy": clean_rights_policy,
                                    "status": (
                                        "EXPIRED" if clean_rights_policy == "EXPIRE" else "IGNORED"
                                    ),
                                    "pre_position_qty": format_decimal(pre_qty),
                                    "rights_ratio": format_decimal(pit_ev.rights_ratio),
                                    "entitled_lots": format_decimal(entitled_lots),
                                    "subscribed_shares": "0",
                                    "cash_delta": "0",
                                    "cash_before": format_decimal(pre_cash),
                                    "cash_after": format_decimal(cash_balance),
                                    "post_position_qty": format_decimal(position_qty),
                                }
                            )
                    elif cash_per_share > ZERO and position_qty > ZERO:
                        cash_ca = round_money(position_qty * cash_per_share)
                        cash_balance = round_money(cash_balance + cash_ca)
                        dividends_received = round_money(dividends_received + cash_ca)
                        realized_gross_pnl = round_money(realized_gross_pnl + cash_ca)
                        realized_net_pnl = round_money(realized_net_pnl + cash_ca)
                        daily_pnl_map[local_day] = round_money(daily_pnl_map[local_day] + cash_ca)

            # ------------------------------------------------------------------
            # STEP A: Execute pending orders eligible from prior bar (t - 1)
            # ------------------------------------------------------------------
            if pending_order is not None and idx >= pending_order.min_exec_bar_index:
                exec_slice: list[MarketBar] = [bar]
                if execution_dataset_id is not None and idx > 0:
                    prev_ts = bars[idx - 1].timestamp
                    while sub_ptr < len(exec_bars) and exec_bars[sub_ptr].timestamp <= prev_ts:
                        sub_ptr += 1
                    window_sub: list[MarketBar] = []
                    while (
                        sub_ptr < len(exec_bars) and exec_bars[sub_ptr].timestamp <= bar.timestamp
                    ):
                        window_sub.append(exec_bars[sub_ptr])
                        sub_ptr += 1
                    if not window_sub:
                        if clean_gap_policy == "REJECT_INCOMPLETE":
                            raise DomainValidationError(
                                f"Execution dataset missing sub-bars for primary bar "
                                f"{bar.timestamp.isoformat()} under gap_policy='REJECT_INCOMPLETE'."
                            )
                        missing_subbar_windows += 1
                        exec_slice = []
                        order_records.append(
                            pending_order.next_event(
                                run_id=run_id,
                                execution_bar_index=idx,
                                execution_timestamp=bar.timestamp,
                                event_fill_quantity=ZERO,
                                fill_price=None,
                                status="MISSING_SUBBARS",
                                reason=(
                                    f"No sub-bars available in ({prev_ts.isoformat()}, "
                                    f"{bar.timestamp.isoformat()}]; held unfilled without "
                                    "primary-OHLC fallback."
                                ),
                            )
                        )
                    else:
                        exec_slice = window_sub

                for exec_bar in exec_slice:
                    if pending_order is None:
                        break
                    exec_outcome = self._simulate_bar_execution(
                        pending=pending_order,
                        bar=exec_bar,
                        tick_size=spec.tick_size,
                        lot_size=spec.lot_size,
                        slippage_bps=slippage_bps,
                        volume_impact_bps=volume_impact_bps,
                        spread_bps=spread_bps,
                        max_participation_rate=max_participation_rate,
                        fee_schedule=fee_schedule,
                        available_cash=cash_balance,
                        held_qty=position_qty,
                    )
                    if exec_outcome.get("stop_triggered"):
                        pending_order.stop_triggered = True

                    status = str(exec_outcome["status"])
                    if status == "AMBIGUOUS_PATH":
                        ambiguous_ohlc_count += 1
                        order_records.append(
                            pending_order.next_event(
                                run_id=run_id,
                                execution_bar_index=idx,
                                execution_timestamp=exec_bar.timestamp,
                                event_fill_quantity=ZERO,
                                fill_price=None,
                                status="AMBIGUOUS_PATH",
                                reason=str(exec_outcome["reason"]),
                            )
                        )

                    if exec_outcome["filled"]:
                        exec_qty = Decimal(str(exec_outcome["fill_qty"]))
                        fill_px = Decimal(str(exec_outcome["fill_price"]))
                        fees = exec_outcome["fees"]
                        slip_cost = Decimal(str(exec_outcome["slippage_cost"]))
                        tx_cost = fees.total_fees_and_taxes
                        total_tx_costs = round_money(total_tx_costs + tx_cost)
                        total_slip_cost = round_money(total_slip_cost + slip_cost)

                        if pending_order.side == OrderSide.BUY:
                            leg_cost = round_money(exec_qty * fill_px)
                            total_traded_notional = round_money(total_traded_notional + leg_cost)
                            total_outflow = round_money(leg_cost + tx_cost)
                            cash_balance = round_money(cash_balance - total_outflow)
                            if position_qty == ZERO:
                                entry_bar_idx = idx
                                entry_ts = exec_bar.timestamp
                                entry_reason = pending_order.reason
                            open_cost_basis = round_money(open_cost_basis + leg_cost)
                            position_qty = round_money(position_qty + exec_qty)
                            avg_entry_price = round_money(open_cost_basis / position_qty)
                            accum_entry_fees = round_money(accum_entry_fees + tx_cost)
                            accum_entry_slip = round_money(accum_entry_slip + slip_cost)
                            daily_pnl_map[local_day] = round_money(
                                daily_pnl_map[local_day] - tx_cost
                            )
                        else:
                            sell_qty = min(exec_qty, position_qty)
                            if sell_qty == position_qty:
                                basis_relieved = open_cost_basis
                                entry_fee_share = accum_entry_fees
                                entry_slip_share = accum_entry_slip
                            else:
                                frac = sell_qty / position_qty
                                basis_relieved = round_money(open_cost_basis * frac)
                                entry_fee_share = round_money(accum_entry_fees * frac)
                                entry_slip_share = round_money(accum_entry_slip * frac)

                            avg_exit_entry_px = (
                                round_money(basis_relieved / sell_qty) if sell_qty > ZERO else ZERO
                            )
                            open_cost_basis = round_money(open_cost_basis - basis_relieved)
                            accum_entry_fees = round_money(accum_entry_fees - entry_fee_share)
                            accum_entry_slip = round_money(accum_entry_slip - entry_slip_share)

                            gross_notional = round_money(sell_qty * fill_px)
                            total_traded_notional = round_money(
                                total_traded_notional + gross_notional
                            )
                            net_proceeds = round_money(gross_notional - tx_cost)
                            cash_balance = round_money(cash_balance + net_proceeds)
                            gross_pnl = round_money(gross_notional - basis_relieved)
                            trade_fees = round_money(entry_fee_share + tx_cost)
                            trade_slip = round_money(entry_slip_share + slip_cost)
                            net_pnl = round_money(gross_pnl - trade_fees)
                            realized_gross_pnl = round_money(realized_gross_pnl + gross_pnl)
                            realized_net_pnl = round_money(realized_net_pnl + net_pnl)

                            cost_invested = round_money(basis_relieved + entry_fee_share)
                            ret_pct = (
                                round_money((net_pnl / cost_invested) * Decimal("100"))
                                if cost_invested > ZERO
                                else ZERO
                            )
                            daily_pnl_map[local_day] = round_money(
                                daily_pnl_map[local_day] + (gross_pnl - tx_cost)
                            )

                            trade_records.append(
                                ClosedTradeRecord(
                                    entry_bar_index=entry_bar_idx,
                                    exit_bar_index=idx,
                                    entry_timestamp=entry_ts,
                                    exit_timestamp=exec_bar.timestamp,
                                    quantity=sell_qty,
                                    entry_price=avg_exit_entry_px,
                                    exit_price=fill_px,
                                    gross_pnl=gross_pnl,
                                    fees_and_taxes=trade_fees,
                                    slippage_cost=trade_slip,
                                    net_pnl=net_pnl,
                                    return_pct=ret_pct,
                                    holding_bars=max(1, idx - entry_bar_idx),
                                    holding_seconds=max(
                                        0, int((exec_bar.timestamp - entry_ts).total_seconds())
                                    ),
                                    entry_reason=entry_reason[:255],
                                    exit_reason=pending_order.reason[:255],
                                )
                            )
                            position_qty = round_money(position_qty - sell_qty)
                            if position_qty == ZERO:
                                avg_entry_price = ZERO
                                open_cost_basis = ZERO
                                accum_entry_fees = ZERO
                                accum_entry_slip = ZERO
                            else:
                                avg_entry_price = round_money(open_cost_basis / position_qty)

                        pending_order.filled_quantity = round_money(
                            pending_order.filled_quantity + exec_qty
                        )
                        is_partial = pending_order.filled_quantity < pending_order.quantity
                        if is_partial:
                            partial_fills_count += 1
                        order_status = "PARTIALLY_FILLED" if is_partial else "FILLED"
                        order_records.append(
                            pending_order.next_event(
                                run_id=run_id,
                                execution_bar_index=idx,
                                execution_timestamp=exec_bar.timestamp,
                                event_fill_quantity=exec_qty,
                                fill_price=fill_px,
                                status=order_status,
                                reason=str(exec_outcome["reason"]),
                            )
                        )
                        if not is_partial:
                            pending_order = None
                    elif status in {"REJECTED_FUNDS", "REJECTED_INVENTORY", "REJECTED"}:
                        risk_rejections += 1
                        order_records.append(
                            pending_order.next_event(
                                run_id=run_id,
                                execution_bar_index=idx,
                                execution_timestamp=exec_bar.timestamp,
                                event_fill_quantity=ZERO,
                                fill_price=None,
                                status="REJECTED",
                                reason=str(exec_outcome["reason"]),
                            )
                        )
                        pending_order = None

                if (
                    pending_order is not None
                    and pending_order.max_pending_bars is not None
                    and (idx - pending_order.signal_bar_index) >= pending_order.max_pending_bars
                ):
                    order_records.append(
                        pending_order.next_event(
                            run_id=run_id,
                            execution_bar_index=idx,
                            execution_timestamp=bar.timestamp,
                            event_fill_quantity=ZERO,
                            fill_price=None,
                            status="EXPIRED",
                            reason=(
                                f"Pending order expired after "
                                f"{pending_order.max_pending_bars} bars."
                            ),
                        )
                    )
                    pending_order = None

            # ------------------------------------------------------------------
            # STEP B: Mark-to-market equity & drawdown at end of bar[idx]
            # ------------------------------------------------------------------
            market_value = round_money(position_qty * bar.close)
            equity = round_money(cash_balance + market_value)
            if equity > peak_equity:
                peak_equity = equity
            dd_amt = round_money(max(ZERO, peak_equity - equity))
            dd_pct = (
                round_money((dd_amt / peak_equity) * Decimal("100")) if peak_equity > ZERO else ZERO
            )
            equity_records.append(
                EquityBarRecord(
                    bar_index=idx,
                    bar_timestamp=bar.timestamp,
                    position_quantity=position_qty,
                    cash_balance=cash_balance,
                    market_value=market_value,
                    equity=equity,
                    drawdown_amount=dd_amt,
                    drawdown_pct=dd_pct,
                    daily_realized_pnl=daily_pnl_map[local_day],
                )
            )

            # ------------------------------------------------------------------
            # STEP C: Strategy evaluation on strictly bars[:idx+1] for t+1+delay
            # ------------------------------------------------------------------
            if idx >= len(bars) - 1:
                continue

            if pit_list:
                active_pit = [ev for ev in pit_list if ev.ex_date <= local_day]
                if len(active_pit) != last_active_pit_count:
                    pit_prefix_bars = []
                    for j in range(idx + 1):
                        b_raw = bars_tuple[j]
                        b_date = b_raw.timestamp.astimezone(tz).date()
                        cum_factor = Decimal("1")
                        for ev in active_pit:
                            if b_date < ev.ex_date:
                                cum_factor = cum_factor * ev.price_factor
                        if cum_factor == Decimal("1"):
                            pit_prefix_bars.append(b_raw)
                        else:
                            pit_prefix_bars.append(
                                MarketBar(
                                    instrument=b_raw.instrument,
                                    timestamp=b_raw.timestamp,
                                    open=(b_raw.open * cum_factor).quantize(Decimal("0.00000001")),
                                    high=(b_raw.high * cum_factor).quantize(Decimal("0.00000001")),
                                    low=(b_raw.low * cum_factor).quantize(Decimal("0.00000001")),
                                    close=(b_raw.close * cum_factor).quantize(
                                        Decimal("0.00000001")
                                    ),
                                    volume=(
                                        (b_raw.volume / cum_factor).quantize(Decimal("0.00000001"))
                                        if cum_factor > ZERO
                                        else b_raw.volume
                                    ),
                                )
                            )
                    last_active_pit_count = len(active_pit)
                else:
                    pit_prefix_bars.append(bar)
                prefix_view = _CausalBarPrefixView(pit_prefix_bars, len(pit_prefix_bars))
            else:
                prefix_view = _CausalBarPrefixView(bars_tuple, idx + 1)

            ctx = StrategyContext(
                instrument=spec,
                timeframe=timeframe,
                bars_up_to_now=prefix_view,
                position_quantity=position_qty,
                available_cash=cash_balance,
                equity_value=equity,
            )
            signal = strategy.evaluate_bar(ctx)
            if signal.action == "HOLD":
                continue

            if pending_order is not None:
                if signal.action == pending_order.side.value:
                    continue
                if signal.action == "SELL" and pending_order.side == OrderSide.BUY:
                    order_records.append(
                        pending_order.next_event(
                            run_id=run_id,
                            execution_bar_index=idx,
                            execution_timestamp=bar.timestamp,
                            event_fill_quantity=ZERO,
                            fill_price=None,
                            status="CANCELLED",
                            reason="Cancelled pending BUY due to SELL exit signal.",
                        )
                    )
                    pending_order = None
                elif signal.action == "BUY" and pending_order.side == OrderSide.SELL:
                    order_records.append(
                        pending_order.next_event(
                            run_id=run_id,
                            execution_bar_index=idx,
                            execution_timestamp=bar.timestamp,
                            event_fill_quantity=ZERO,
                            fill_price=None,
                            status="CANCELLED",
                            reason="Cancelled pending SELL due to opposing BUY entry signal.",
                        )
                    )
                    pending_order = None

            if signal.action == "BUY":
                if dd_pct >= round_money(effective_risk.max_drawdown_pct * Decimal("100")):
                    risk_rejections += 1
                    rej_id = uuid.uuid4()
                    order_records.append(
                        BacktestOrderModel(
                            id=uuid.uuid4(),
                            logical_order_id=rej_id,
                            event_sequence=1,
                            backtest_run_id=run_id,
                            signal_bar_index=idx,
                            signal_timestamp=bar.timestamp,
                            execution_bar_index=None,
                            execution_timestamp=None,
                            side="BUY",
                            order_type=signal.order_type.value,
                            quantity=spec.lot_size,
                            event_fill_quantity=ZERO,
                            filled_quantity=ZERO,
                            remaining_quantity=spec.lot_size,
                            limit_price=signal.limit_price,
                            stop_price=signal.stop_price,
                            fill_price=None,
                            status="RISK_REJECTED",
                            reason=(
                                f"Max drawdown breaker breached: {dd_pct}% >= "
                                f"{effective_risk.max_drawdown_pct * 100}%."
                            ),
                        )
                    )
                    continue

                if daily_pnl_map[local_day] <= -effective_daily_loss:
                    risk_rejections += 1
                    rej_id = uuid.uuid4()
                    order_records.append(
                        BacktestOrderModel(
                            id=uuid.uuid4(),
                            logical_order_id=rej_id,
                            event_sequence=1,
                            backtest_run_id=run_id,
                            signal_bar_index=idx,
                            signal_timestamp=bar.timestamp,
                            execution_bar_index=None,
                            execution_timestamp=None,
                            side="BUY",
                            order_type=signal.order_type.value,
                            quantity=spec.lot_size,
                            event_fill_quantity=ZERO,
                            filled_quantity=ZERO,
                            remaining_quantity=spec.lot_size,
                            limit_price=signal.limit_price,
                            stop_price=signal.stop_price,
                            fill_price=None,
                            status="RISK_REJECTED",
                            reason=(
                                f"Daily loss limit breached on {local_day.isoformat()}: "
                                f"{daily_pnl_map[local_day]} <= -{effective_daily_loss}."
                            ),
                        )
                    )
                    continue

                ref_est = signal.limit_price or bar.close
                alloc_cap = min(
                    signal.target_allocation_pct, effective_risk.max_capital_allocation_pct
                )
                pos_value_cap = round_money(equity * effective_risk.max_position_pct)
                current_pos_val = round_money(position_qty * ref_est)
                remaining_pos_room = max(ZERO, round_money(pos_value_cap - current_pos_val))
                target_budget = min(
                    round_money(equity * alloc_cap),
                    cash_balance,
                    remaining_pos_room,
                    effective_risk.max_order_notional,
                )
                slip_factor = (slippage_bps + (spread_bps / Decimal("2"))) / Decimal("10000")
                unit_cost = ref_est * (Decimal("1") + slip_factor)
                fee_cushion = Decimal("1") + Decimal("0.01")
                est_qty = quantize_to_step(
                    target_budget / (unit_cost * fee_cushion),
                    spec.lot_size,
                    rounding=ROUND_DOWN,
                )
                while est_qty > ZERO:
                    est_notional = round_money(est_qty * unit_cost)
                    fee_est = FeeScheduleService.calculate_fees(
                        fee_schedule,
                        side=OrderSide.BUY,
                        notional=est_notional,
                        slippage_cost=ZERO,
                    )
                    if (
                        round_money(est_notional + fee_est.total_fees_and_taxes) <= cash_balance
                        and est_notional <= effective_risk.max_order_notional
                        and round_money(current_pos_val + est_notional) <= pos_value_cap
                    ):
                        break
                    est_qty = round_money(est_qty - spec.lot_size)

                if est_qty <= ZERO:
                    risk_rejections += 1
                    rej_id = uuid.uuid4()
                    order_records.append(
                        BacktestOrderModel(
                            id=uuid.uuid4(),
                            logical_order_id=rej_id,
                            event_sequence=1,
                            backtest_run_id=run_id,
                            signal_bar_index=idx,
                            signal_timestamp=bar.timestamp,
                            execution_bar_index=None,
                            execution_timestamp=None,
                            side="BUY",
                            order_type=signal.order_type.value,
                            quantity=spec.lot_size,
                            event_fill_quantity=ZERO,
                            filled_quantity=ZERO,
                            remaining_quantity=spec.lot_size,
                            limit_price=signal.limit_price,
                            stop_price=signal.stop_price,
                            fill_price=None,
                            status="RISK_REJECTED",
                            reason=(
                                "Target BUY size reduced to 0 under cash/concentration/notional "
                                "risk caps."
                            ),
                        )
                    )
                    continue

                logical_id = uuid.uuid4()
                pending_order = _PendingBacktestOrder(
                    order_id=logical_id,
                    logical_order_id=logical_id,
                    signal_bar_index=idx,
                    signal_timestamp=bar.timestamp,
                    min_exec_bar_index=idx + 1 + execution_delay_bars,
                    side=OrderSide.BUY,
                    order_type=signal.order_type,
                    quantity=est_qty,
                    filled_quantity=ZERO,
                    limit_price=signal.limit_price,
                    stop_price=signal.stop_price,
                    reason=signal.reason,
                )
            elif signal.action == "SELL" and position_qty > ZERO:
                logical_id = uuid.uuid4()
                pending_order = _PendingBacktestOrder(
                    order_id=logical_id,
                    logical_order_id=logical_id,
                    signal_bar_index=idx,
                    signal_timestamp=bar.timestamp,
                    min_exec_bar_index=idx + 1 + execution_delay_bars,
                    side=OrderSide.SELL,
                    order_type=signal.order_type,
                    quantity=position_qty,
                    filled_quantity=ZERO,
                    limit_price=signal.limit_price,
                    stop_price=signal.stop_price,
                    reason=signal.reason,
                )

        if pending_order is not None:
            order_records.append(
                pending_order.next_event(
                    run_id=run_id,
                    execution_bar_index=None,
                    execution_timestamp=None,
                    event_fill_quantity=ZERO,
                    fill_price=None,
                    status="UNFILLED_END_OF_DATA",
                    reason="Backtest horizon ended before order completely filled.",
                )
            )

        open_position_summary: dict[str, object] | None = None
        unrealized_gross = ZERO
        unrealized_net = ZERO
        final_bar = bars[-1]
        ending_equity = equity_records[-1].equity
        if position_qty > ZERO:
            final_mark = final_bar.close
            open_mkt_val = round_money(position_qty * final_mark)
            unrealized_gross = round_money(open_mkt_val - open_cost_basis)
            unrealized_net = round_money(unrealized_gross - accum_entry_fees)
            total_invested = round_money(open_cost_basis + accum_entry_fees)
            unr_ret_pct = (
                round_money((unrealized_net / total_invested) * Decimal("100"))
                if total_invested > ZERO
                else ZERO
            )
            exposure_of_eq = (
                round_money((open_mkt_val / ending_equity) * Decimal("100"))
                if ending_equity > ZERO
                else ZERO
            )
            open_position_summary = {
                "has_open_position": True,
                "side": "LONG",
                "quantity": format_decimal(position_qty),
                "average_entry_price": format_decimal(avg_entry_price),
                "cost_basis": format_decimal(open_cost_basis),
                "final_mark_price": format_decimal(final_mark),
                "market_value": format_decimal(open_mkt_val),
                "unrealized_gross_pnl": format_decimal(unrealized_gross),
                "unrealized_net_pnl": format_decimal(unrealized_net),
                "unrealized_return_pct": format_decimal(unr_ret_pct),
                "entry_fees_and_taxes": format_decimal(accum_entry_fees),
                "entry_slippage_cost": format_decimal(accum_entry_slip),
                "entry_bar_index": entry_bar_idx,
                "entry_timestamp": entry_ts.isoformat(),
                "holding_bars": max(1, (len(bars) - 1) - entry_bar_idx),
                "exposure_pct_of_equity": format_decimal(exposure_of_eq),
            }

        computed_extra_notes = list(extra_notes)
        if pit_list:
            computed_extra_notes.append(
                "Per-bar point-in-time corporate-action accounting active: fills, cash, and "
                "holdings execute on raw market bars with ex-date position/cash adjustments, "
                "while strategy indicators see strictly causal as-of bars (ex_date <= bar_date)."
            )
        elif splits_applied_count > 0:
            computed_extra_notes.append(
                "Corporate actions (splits) applied to unadjusted bars: strategy indicators may "
                "experience step discontinuities across ex-dates unless pre-adjusted data is used."
            )

        metrics_dict = compute_backtest_metrics(
            initial_capital=initial_capital,
            timeframe=timeframe,
            equity_points=equity_records,
            trades=trade_records,
            total_transaction_costs=total_tx_costs,
            total_slippage_cost=total_slip_cost,
            risk_rejections_count=risk_rejections,
            ambiguous_ohlc_count=ambiguous_ohlc_count,
            partial_fills_count=partial_fills_count,
            daily_realized_pnls=list(daily_pnl_map.values()),
            risk_free_rate=risk_free_rate,
            open_position=open_position_summary,
            realized_gross_pnl=realized_gross_pnl,
            realized_net_pnl=realized_net_pnl,
            unrealized_gross_pnl=unrealized_gross,
            unrealized_net_pnl=unrealized_net,
            session_minutes_per_day=session_minutes,
            dividends_received=dividends_received,
            splits_applied_count=splits_applied_count,
            rights_sale_proceeds=rights_sale_proceeds,
            rights_subscription_cost=rights_subscription_cost,
            rights_subscribed_shares=rights_subscribed_shares,
            rights_events_count=len(rights_audit_events),
            total_traded_notional=total_traded_notional,
            extra_notes=computed_extra_notes,
        )

        fee_snapshot: dict[str, object] = {
            "schedule_id": fee_schedule.schedule_id,
            "region": fee_schedule.region.value,
            "exchange": fee_schedule.exchange,
            "segment": fee_schedule.segment,
            "currency": fee_schedule.currency,
            "effective_from": fee_schedule.effective_from.isoformat(),
            "effective_to": fee_schedule.effective_to.isoformat()
            if fee_schedule.effective_to
            else None,
            "is_estimate": fee_schedule.is_estimate,
            "commission_bps": format_decimal(fee_schedule.commission_bps),
            "commission_flat": format_decimal(fee_schedule.commission_flat),
            "min_commission": format_decimal(fee_schedule.min_commission),
            "stt_buy_bps": format_decimal(fee_schedule.stt_buy_bps),
            "stt_sell_bps": format_decimal(fee_schedule.stt_sell_bps),
            "exchange_txn_bps": format_decimal(fee_schedule.exchange_txn_bps),
            "sebi_turnover_bps": format_decimal(fee_schedule.sebi_turnover_bps),
            "stamp_duty_buy_bps": format_decimal(fee_schedule.stamp_duty_buy_bps),
            "gst_on_charges_bps": format_decimal(fee_schedule.gst_on_charges_bps),
            "sec_sell_bps": format_decimal(fee_schedule.sec_sell_bps),
        }
        assumptions: dict[str, object] = {
            "signal_timing": "Evaluated at close of bar[t] using strictly bars[:t+1].",
            "execution_timing": (
                f"Approved orders execute earliest on bar[t+{1 + execution_delay_bars}]; "
                "same-bar execution is disabled."
            ),
            "execution_model": EXECUTION_MODEL_VERSION,
            "market_order_fill_price": "bar[t+1].open with adverse tick-quantized slippage.",
            "ohlc_ambiguity_policy": (
                "LIMIT never assumes best-of-bar extremes; STOP_LIMIT refuses ambiguous "
                "intrabar paths (AMBIGUOUS_PATH) without assuming favorable pullbacks."
            ),
            "exposure_model": "Long-only, cash-settled, 1x exposure (short selling disabled).",
            "partial_fills": (
                f"Enabled only up to participation={format_decimal(max_participation_rate)} "
                "of bar volume, rounded down to lot_size."
            ),
            "slippage_bps": format_decimal(slippage_bps),
            "spread_bps": format_decimal(spread_bps),
            "execution_delay_bars": execution_delay_bars,
            "volume_impact_bps": format_decimal(volume_impact_bps),
            "warmup_bars": eval_start_bar_index,
            "execution_dataset_id": str(execution_dataset_id)
            if execution_dataset_id is not None
            else None,
            "execution_timeframe": exec_timeframe,
            "subbar_primary_fallback_disabled": execution_dataset_id is not None,
            "missing_subbar_windows_skipped": missing_subbar_windows,
            "session_minutes_per_day": session_minutes,
            "corporate_actions_count": len(ca_list) + len(pit_list),
            "rights_entitlement_policy": clean_rights_policy,
            "rights_entitlement_sale_price": (
                format_decimal(clean_rights_sale_px) if clean_rights_sale_px is not None else None
            ),
            "rights_audit_events": rights_audit_events,
            "ca_accounting_model": (
                "RAW_EXECUTION_PER_BAR_AS_OF_CA_ACCOUNTING"
                if pit_list
                else ("MANUAL_RAW_POSITION_CASH_ACCOUNTING" if ca_list else "DATASET_NATIVE")
            ),
            "corporate_actions_provenance": (
                "Canonical DB corporate actions applied point-in-time per bar "
                "(raw execution + CA position/cash accounting + causal as-of indicator series)."
                if pit_list
                else (
                    "Manually supplied corporate-action overrides (explicit user/caller "
                    "provenance; unverified against external automated corporate-action feed)."
                    if ca_list
                    else "None supplied (relying on dataset is_adjusted provenance)."
                )
            ),
            "fee_schedule_code": fee_schedule.schedule_id,
            "fees_are_estimate": fee_schedule.is_estimate,
            "gap_policy": clean_gap_policy,
            "risk_free_rate": format_decimal(risk_free_rate),
            "dataset_checksum_sha256": dataset_checksum_sha256,
            "dataset_status": dataset_status,
            "bars_evaluated": len(bars) - eval_start_bar_index,
            "open_position_handling": (
                "Open positions at horizon end are marked to market at bars[-1].close "
                "in final_equity and unrealized_net_pnl without synthesizing closed trades."
            ),
        }

        serialized_params: dict[str, object] = {
            k: (format_decimal(v) if isinstance(v, Decimal) else v)
            for k, v in strategy.params.items()
        }
        return InMemoryBacktestResult(
            run_id=run_id,
            strategy_id=strategy.strategy_id,
            strategy_version=strategy.METADATA.version,
            serialized_params=serialized_params,
            final_equity=ending_equity,
            metrics=metrics_dict,
            trades=trade_records,
            equity_points=equity_records,
            order_records=order_records,
            open_position_summary=open_position_summary,
            daily_realized_pnls=list(daily_pnl_map.values()),
            fee_snapshot=fee_snapshot,
            risk_config_snapshot=effective_risk.to_json_dict(effective_daily_loss),
            assumptions=assumptions,
            start_timestamp=bars[eval_start_bar_index].timestamp,
            end_timestamp=bars[-1].timestamp,
        )

    def _simulate_bar_execution(
        self,
        *,
        pending: _PendingBacktestOrder,
        bar: MarketBar,
        tick_size: Decimal,
        lot_size: Decimal,
        slippage_bps: Decimal,
        max_participation_rate: Decimal,
        fee_schedule: FeeSchedule,
        available_cash: Decimal,
        held_qty: Decimal,
        volume_impact_bps: Decimal = ZERO,
        spread_bps: Decimal = ZERO,
    ) -> dict[str, Any]:
        """Conservatively simulate execution on bar[idx] without favorable OHLC assumptions."""
        if bar.volume <= ZERO:
            return {"filled": False, "status": "NO_LIQUIDITY", "reason": "Bar volume is zero."}

        max_liquid_qty = quantize_to_step(
            bar.volume * max_participation_rate,
            lot_size,
            rounding=ROUND_DOWN,
        )
        if max_liquid_qty <= ZERO:
            return {
                "filled": False,
                "status": "NO_LIQUIDITY",
                "reason": "Bar volume participation below lot_size.",
            }

        remaining_qty = round_money(pending.quantity - pending.filled_quantity)
        exec_qty = min(remaining_qty, max_liquid_qty)
        if pending.side == OrderSide.SELL:
            exec_qty = min(exec_qty, held_qty)
        exec_qty = quantize_to_step(exec_qty, lot_size, rounding=ROUND_DOWN)
        if exec_qty <= ZERO:
            return {
                "filled": False,
                "status": "REJECTED_INVENTORY"
                if pending.side == OrderSide.SELL
                else "NO_LIQUIDITY",
                "reason": "Zero executable lot quantity.",
            }

        impact_component = (
            volume_impact_bps * (exec_qty / max_liquid_qty)
            if volume_impact_bps > ZERO and max_liquid_qty > ZERO
            else ZERO
        )
        half_spread_bps = spread_bps / Decimal("2")
        slip_factor = (slippage_bps + half_spread_bps + impact_component) / Decimal("10000")
        side = pending.side
        order_type = pending.order_type
        limit_px = pending.limit_price
        stop_px = pending.stop_price

        def _slipped(px: Decimal) -> Decimal:
            if side == OrderSide.BUY:
                return quantize_to_step(
                    px * (Decimal("1") + slip_factor), tick_size, rounding=ROUND_UP
                )
            return quantize_to_step(
                px * (Decimal("1") - slip_factor), tick_size, rounding=ROUND_DOWN
            )

        ref_price: Decimal
        fill_price: Decimal

        stop_triggered_flag = pending.stop_triggered
        if order_type == OrderType.MARKET:
            # Next-bar market execution uses bar.open (never bar.close or favorable extreme).
            ref_price = bar.open
            fill_price = _slipped(ref_price)
        elif order_type == OrderType.LIMIT:
            if limit_px is None or limit_px <= ZERO:
                return {"filled": False, "status": "REJECTED", "reason": "Missing limit_price."}
            if side == OrderSide.BUY:
                if bar.low > limit_px:
                    return {
                        "filled": False,
                        "status": "RESTING",
                        "reason": f"Bar low {bar.low} > BUY limit {limit_px}.",
                    }
                ref_price = bar.open if bar.open <= limit_px else limit_px
                fill_price = min(limit_px, _slipped(ref_price))
            else:
                if bar.high < limit_px:
                    return {
                        "filled": False,
                        "status": "RESTING",
                        "reason": f"Bar high {bar.high} < SELL limit {limit_px}.",
                    }
                ref_price = bar.open if bar.open >= limit_px else limit_px
                fill_price = max(limit_px, _slipped(ref_price))
        elif order_type == OrderType.STOP:
            if stop_px is None or stop_px <= ZERO:
                return {"filled": False, "status": "REJECTED", "reason": "Missing stop_price."}
            if side == OrderSide.BUY:
                if bar.high < stop_px:
                    return {
                        "filled": False,
                        "status": "RESTING",
                        "reason": f"Bar high {bar.high} < BUY stop {stop_px}.",
                    }
                ref_price = bar.open if bar.open >= stop_px else stop_px
            else:
                if bar.low > stop_px:
                    return {
                        "filled": False,
                        "status": "RESTING",
                        "reason": f"Bar low {bar.low} > SELL stop {stop_px}.",
                    }
                ref_price = bar.open if bar.open <= stop_px else stop_px
            fill_price = _slipped(ref_price)
        elif order_type == OrderType.STOP_LIMIT:
            if stop_px is None or limit_px is None or stop_px <= ZERO or limit_px <= ZERO:
                return {"filled": False, "status": "REJECTED", "reason": "Missing stop/limit."}
            if side == OrderSide.BUY:
                if not pending.stop_triggered and bar.high < stop_px:
                    return {
                        "filled": False,
                        "status": "RESTING",
                        "reason": f"Bar high {bar.high} < BUY stop {stop_px}.",
                    }
                triggered_at_open = pending.stop_triggered or bar.open >= stop_px
                trigger_px = bar.open if triggered_at_open else stop_px
                if trigger_px > limit_px:
                    if bar.low > limit_px:
                        return {
                            "filled": False,
                            "status": "RESTING",
                            "stop_triggered": True,
                            "reason": (
                                f"Triggered at {trigger_px} > limit {limit_px}; resting at limit."
                            ),
                        }
                    if not ((triggered_at_open and bar.low <= limit_px) or bar.close <= limit_px):
                        return {
                            "filled": False,
                            "status": "AMBIGUOUS_PATH",
                            "stop_triggered": triggered_at_open,
                            "reason": "Ambiguous OHLC path for BUY STOP_LIMIT; held unfilled.",
                        }
                    stop_triggered_flag = True
                    ref_price = limit_px
                    fill_price = limit_px
                else:
                    stop_triggered_flag = True
                    ref_price = trigger_px
                    fill_price = min(limit_px, _slipped(ref_price))
            else:
                if not pending.stop_triggered and bar.low > stop_px:
                    return {
                        "filled": False,
                        "status": "RESTING",
                        "reason": f"Bar low {bar.low} > SELL stop {stop_px}.",
                    }
                triggered_at_open = pending.stop_triggered or bar.open <= stop_px
                trigger_px = bar.open if triggered_at_open else stop_px
                if trigger_px < limit_px:
                    if bar.high < limit_px:
                        return {
                            "filled": False,
                            "status": "RESTING",
                            "stop_triggered": True,
                            "reason": (
                                f"Triggered at {trigger_px} < limit {limit_px}; resting at limit."
                            ),
                        }
                    if not ((triggered_at_open and bar.high >= limit_px) or bar.close >= limit_px):
                        return {
                            "filled": False,
                            "status": "AMBIGUOUS_PATH",
                            "stop_triggered": triggered_at_open,
                            "reason": "Ambiguous OHLC path for SELL STOP_LIMIT; held unfilled.",
                        }
                    stop_triggered_flag = True
                    ref_price = limit_px
                    fill_price = limit_px
                else:
                    stop_triggered_flag = True
                    ref_price = trigger_px
                    fill_price = max(limit_px, _slipped(ref_price))
        else:
            return {"filled": False, "status": "REJECTED", "reason": "Unsupported order_type."}

        if fill_price <= ZERO:
            return {"filled": False, "status": "REJECTED", "reason": "Non-positive fill price."}

        # Guard BUY affordability at actual next-bar fill_price (clamp down by lot_size if needed)
        if side == OrderSide.BUY:
            while exec_qty > ZERO:
                slip_cost_cand = round_money(max(ZERO, fill_price - ref_price) * exec_qty)
                notional_cand = round_money(exec_qty * fill_price)
                fees_cand = FeeScheduleService.calculate_fees(
                    fee_schedule,
                    side=side,
                    notional=notional_cand,
                    slippage_cost=slip_cost_cand,
                )
                if round_money(notional_cand + fees_cand.total_fees_and_taxes) <= available_cash:
                    fees = fees_cand
                    slip_cost = slip_cost_cand
                    break
                exec_qty = round_money(exec_qty - lot_size)
            else:
                return {
                    "filled": False,
                    "status": "REJECTED_FUNDS",
                    "stop_triggered": stop_triggered_flag,
                    "reason": "Insufficient cash at execution bar open after gap/fees.",
                }
        else:
            slip_cost = round_money(max(ZERO, ref_price - fill_price) * exec_qty)
            notional_cand = round_money(exec_qty * fill_price)
            fees = FeeScheduleService.calculate_fees(
                fee_schedule,
                side=side,
                notional=notional_cand,
                slippage_cost=slip_cost,
            )

        return {
            "filled": True,
            "status": "FILLED",
            "stop_triggered": stop_triggered_flag,
            "fill_qty": exec_qty,
            "fill_price": fill_price,
            "ref_price": ref_price,
            "slippage_cost": slip_cost,
            "fees": fees,
            "reason": f"Executed on bar {bar.timestamp.isoformat()} at {fill_price}.",
        }

    def reproduce_backtest(
        self,
        session: Session,
        run_id: uuid.UUID,
        *,
        request_id: str = "system",
    ) -> BacktestRunModel:
        """Re-run a historical backtest from its exact recorded configuration."""
        prior = self.get_backtest(session, run_id)
        dataset = self._datasets.get_dataset(session, prior.dataset_id)
        if dataset.checksum_sha256 != prior.dataset_checksum_sha256:
            raise DomainValidationError(
                "Dataset checksum mismatch prevents bit-exact backtest reproduction."
            )

        raw_rc = prior.risk_config
        risk_cfg = BacktestRiskConfig(
            max_position_pct=Decimal(str(raw_rc["max_position_pct"])),
            max_capital_allocation_pct=Decimal(str(raw_rc["max_capital_allocation_pct"])),
            max_order_notional=Decimal(str(raw_rc["max_order_notional"])),
            max_daily_loss=Decimal(str(raw_rc["max_daily_loss"])),
            max_drawdown_pct=Decimal(str(raw_rc["max_drawdown_pct"])),
        )
        start_ts = (
            prior.start_timestamp.replace(tzinfo=UTC)
            if prior.start_timestamp.tzinfo is None
            else prior.start_timestamp.astimezone(UTC)
        )
        end_ts = (
            prior.end_timestamp.replace(tzinfo=UTC)
            if prior.end_timestamp.tzinfo is None
            else prior.end_timestamp.astimezone(UTC)
        )
        ca_specs = [
            CorporateActionSpec(
                ex_date=date.fromisoformat(str(item["ex_date"])),
                action_type=str(item["action_type"]),  # type: ignore[arg-type]
                ratio=Decimal(str(item["ratio"])),
                source=str(item.get("source") or "manual_user_entry"),
                note=str(item.get("note") or ""),
                is_manual_override=bool(item.get("is_manual_override", True)),
            )
            for item in (prior.corporate_actions or [])
        ]
        return self.run_backtest(
            session,
            dataset_id=prior.dataset_id,
            strategy_id=prior.strategy_id,
            strategy_params=dict(prior.strategy_params),
            initial_capital=prior.initial_capital,
            fee_schedule_code=prior.fee_schedule_code,
            slippage_bps=prior.slippage_bps,
            volume_impact_bps=prior.volume_impact_bps,
            max_participation_rate=prior.max_participation_rate,
            risk_config=risk_cfg,
            gap_policy=prior.gap_policy,
            risk_free_rate=prior.risk_free_rate,
            execution_dataset_id=prior.execution_dataset_id,
            corporate_actions=ca_specs,
            start_timestamp=start_ts,
            end_timestamp=end_ts,
            reproduced_from_run_id=prior.id,
            request_id=request_id,
        )

    def get_backtest(self, session: Session, run_id: uuid.UUID) -> BacktestRunModel:
        """Fetch a persisted BacktestRunModel or raise ResourceNotFoundError."""
        run = session.get(BacktestRunModel, run_id)
        if run is None:
            raise ResourceNotFoundError(f"Backtest run '{run_id}' not found.")
        return run

    def list_backtests(
        self,
        session: Session,
        *,
        instrument_id: uuid.UUID | None = None,
        strategy_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[BacktestRunModel]:
        """List immutable backtest runs ordered newest first."""
        stmt = select(BacktestRunModel)
        if instrument_id is not None:
            stmt = stmt.where(BacktestRunModel.instrument_id == instrument_id)
        if strategy_id is not None:
            stmt = stmt.where(BacktestRunModel.strategy_id == strategy_id.strip().lower())
        stmt = stmt.order_by(BacktestRunModel.created_at.desc()).limit(limit).offset(offset)
        return list(session.execute(stmt).scalars().all())

    def list_trades(
        self,
        session: Session,
        run_id: uuid.UUID,
        *,
        limit: int = 200,
        offset: int = 0,
    ) -> list[BacktestTradeModel]:
        """Fetch paginated round-trip trade records for a backtest run."""
        self.get_backtest(session, run_id)
        return list(
            session.execute(
                select(BacktestTradeModel)
                .where(BacktestTradeModel.backtest_run_id == run_id)
                .order_by(BacktestTradeModel.id.asc())
                .limit(limit)
                .offset(offset)
            )
            .scalars()
            .all()
        )

    def list_orders(
        self,
        session: Session,
        run_id: uuid.UUID,
        *,
        limit: int = 200,
        offset: int = 0,
    ) -> list[BacktestOrderModel]:
        """Fetch simulated backtest order/rejection events for auditability."""
        self.get_backtest(session, run_id)
        return list(
            session.execute(
                select(BacktestOrderModel)
                .where(BacktestOrderModel.backtest_run_id == run_id)
                .order_by(
                    BacktestOrderModel.signal_bar_index.asc(),
                    BacktestOrderModel.event_sequence.asc(),
                )
                .limit(limit)
                .offset(offset)
            )
            .scalars()
            .all()
        )

    def get_equity_curve(
        self,
        session: Session,
        run_id: uuid.UUID,
        *,
        limit: int = 5000,
        offset: int = 0,
    ) -> list[BacktestEquityPointModel]:
        """Fetch chronological equity and drawdown curve points for a backtest run."""
        self.get_backtest(session, run_id)
        return list(
            session.execute(
                select(BacktestEquityPointModel)
                .where(BacktestEquityPointModel.backtest_run_id == run_id)
                .order_by(BacktestEquityPointModel.bar_index.asc())
                .limit(limit)
                .offset(offset)
            )
            .scalars()
            .all()
        )

    def compare_backtests(
        self,
        session: Session,
        run_ids: Sequence[uuid.UUID],
    ) -> BacktestComparisonReport:
        """Compare strategies when all dataset, cost, risk, and model assumptions match."""
        unique_ids = list(dict.fromkeys(run_ids))
        if len(unique_ids) < 2 or len(unique_ids) > 10:
            raise DomainValidationError("Provide between 2 and 10 distinct run_ids to compare.")

        runs = [self.get_backtest(session, rid) for rid in unique_ids]
        ref = runs[0]
        for candidate in runs[1:]:
            if (
                candidate.dataset_id != ref.dataset_id
                or candidate.dataset_version != ref.dataset_version
                or candidate.dataset_checksum_sha256 != ref.dataset_checksum_sha256
            ):
                raise DomainValidationError(
                    "Strategy comparison rejected: runs use different dataset versions or "
                    "checksums."
                )
            if candidate.instrument_id != ref.instrument_id:
                raise DomainValidationError(
                    "Strategy comparison rejected: runs use different instruments."
                )
            if candidate.timeframe != ref.timeframe:
                raise DomainValidationError(
                    f"Strategy comparison rejected: timeframes differ "
                    f"({ref.timeframe} vs {candidate.timeframe})."
                )
            if (
                candidate.start_timestamp != ref.start_timestamp
                or candidate.end_timestamp != ref.end_timestamp
            ):
                raise DomainValidationError(
                    "Strategy comparison rejected: historical start/end periods must match."
                )
            if candidate.initial_capital != ref.initial_capital:
                raise DomainValidationError(
                    "Strategy comparison rejected: initial_capital values must match."
                )
            if (
                candidate.fee_schedule_code != ref.fee_schedule_code
                or candidate.fee_schedule_snapshot != ref.fee_schedule_snapshot
            ):
                raise DomainValidationError(
                    "Strategy comparison rejected: fee schedules and fee snapshots must match."
                )
            if (
                candidate.slippage_bps != ref.slippage_bps
                or candidate.volume_impact_bps != ref.volume_impact_bps
                or candidate.max_participation_rate != ref.max_participation_rate
            ):
                raise DomainValidationError(
                    "Strategy comparison rejected: slippage, volume impact, and participation "
                    "must match."
                )
            if candidate.execution_dataset_id != ref.execution_dataset_id:
                raise DomainValidationError(
                    "Strategy comparison rejected: execution_dataset_id values must match."
                )
            if candidate.session_minutes_per_day != ref.session_minutes_per_day:
                raise DomainValidationError(
                    "Strategy comparison rejected: session_minutes_per_day must match."
                )
            if (candidate.corporate_actions or []) != (ref.corporate_actions or []):
                raise DomainValidationError(
                    "Strategy comparison rejected: corporate_actions must match."
                )
            if candidate.risk_config != ref.risk_config:
                raise DomainValidationError(
                    "Strategy comparison rejected: risk_config limits must match."
                )
            if candidate.gap_policy != ref.gap_policy:
                raise DomainValidationError(
                    f"Strategy comparison rejected: gap_policy values differ "
                    f"({ref.gap_policy} vs {candidate.gap_policy})."
                )
            if (
                candidate.execution_model != ref.execution_model
                or candidate.engine_version != ref.engine_version
            ):
                raise DomainValidationError(
                    "Strategy comparison rejected: execution_model and engine_version must match."
                )
            if candidate.risk_free_rate != ref.risk_free_rate:
                raise DomainValidationError(
                    "Strategy comparison rejected: risk_free_rate values must match."
                )

        series_map = {r.id: self.get_equity_curve(session, r.id) for r in runs}
        return BacktestComparisonReport(
            dataset_id=ref.dataset_id,
            dataset_version=ref.dataset_version,
            dataset_checksum_sha256=ref.dataset_checksum_sha256,
            instrument_id=ref.instrument_id,
            timeframe=ref.timeframe,
            start_timestamp=ref.start_timestamp,
            end_timestamp=ref.end_timestamp,
            initial_capital=ref.initial_capital,
            fee_schedule_code=ref.fee_schedule_code,
            slippage_bps=ref.slippage_bps,
            volume_impact_bps=ref.volume_impact_bps,
            max_participation_rate=ref.max_participation_rate,
            execution_dataset_id=ref.execution_dataset_id,
            session_minutes_per_day=ref.session_minutes_per_day,
            gap_policy=ref.gap_policy,
            execution_model=ref.execution_model,
            risk_free_rate=ref.risk_free_rate,
            runs=tuple(runs),
            equity_series_by_run=series_map,
        )
