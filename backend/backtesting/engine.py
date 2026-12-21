"""Deterministic zero-lookahead event-driven historical backtesting engine."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from typing import Any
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
    MarketBar,
    OrderSide,
    OrderType,
)
from backend.core.exceptions import (
    DomainValidationError,
    LiveTradingDisabledError,
    ResourceNotFoundError,
)
from backend.core.money import ZERO, format_decimal, quantize_to_step, round_money
from backend.execution.fees import FeeScheduleService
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

ENGINE_VERSION = "backtest-engine-2.0.0"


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


@dataclass
class _PendingBacktestOrder:
    order_id: uuid.UUID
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


@dataclass(frozen=True, slots=True)
class BacktestComparisonReport:
    """Validated apples-to-apples multi-strategy backtest comparison."""

    instrument_id: uuid.UUID
    timeframe: str
    start_timestamp: datetime
    end_timestamp: datetime
    initial_capital: Decimal
    fee_schedule_code: str
    slippage_bps: Decimal
    max_participation_rate: Decimal
    runs: tuple[BacktestRunModel, ...]
    equity_series_by_run: dict[uuid.UUID, list[BacktestEquityPointModel]]


class BacktestingEngine:
    """Deterministic historical simulator isolated from Phase 1 paper/live execution."""

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        dataset_service: HistoricalDatasetService | None = None,
        fee_service: FeeScheduleService | None = None,
        instrument_service: InstrumentService | None = None,
        audit_service: AuditService | None = None,
    ) -> None:
        self._settings = settings or Settings(_env_file=None)
        if self._settings.LIVE_TRADING_ENABLED:
            raise LiveTradingDisabledError("Live trading must remain disabled in Phase 2.")
        self._datasets = dataset_service or HistoricalDatasetService()
        self._fees = fee_service or FeeScheduleService()
        self._instruments = instrument_service or InstrumentService()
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
        max_participation_rate: Decimal = Decimal("0.10"),
        risk_config: BacktestRiskConfig | None = None,
        start_timestamp: datetime | None = None,
        end_timestamp: datetime | None = None,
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
        if max_participation_rate <= ZERO or max_participation_rate > Decimal("1"):
            raise DomainValidationError("max_participation_rate must be in (0, 1].")

        effective_risk = risk_config or BacktestRiskConfig()
        effective_daily_loss = effective_risk.validate(initial_capital)

        dataset, instrument, bars = self._datasets.load_market_bars(
            session,
            dataset_id,
            start=start_timestamp,
            end=end_timestamp,
        )
        if dataset.status == "REJECTED":
            raise DomainValidationError(
                f"Historical dataset '{dataset.id}' has status=REJECTED and cannot be backtested."
            )
        if len(bars) < 2:
            raise DomainValidationError(
                "At least 2 chronological market bars are required to simulate next-bar execution."
            )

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

        # Pure in-memory deterministic simulation loop
        cash_balance = round_money(initial_capital)
        position_qty = ZERO
        avg_entry_price = ZERO
        entry_bar_idx = 0
        entry_ts = bars[0].timestamp
        entry_reason = ""
        accum_entry_fees = ZERO
        accum_entry_slip = ZERO

        peak_equity = cash_balance
        tz = ZoneInfo(spec.timezone)
        daily_pnl_map: dict[date, Decimal] = {}

        pending_order: _PendingBacktestOrder | None = None
        order_records: list[BacktestOrderModel] = []
        trade_records: list[ClosedTradeRecord] = []
        equity_records: list[EquityBarRecord] = []

        total_tx_costs = ZERO
        total_slip_cost = ZERO
        risk_rejections = 0
        ambiguous_ohlc_count = 0
        partial_fills_count = 0
        seen_bar_ts: set[datetime] = set()
        run_id = uuid.uuid4()

        for idx, bar in enumerate(bars):
            if bar.timestamp in seen_bar_ts:
                raise DomainValidationError(
                    f"Duplicate bar timestamp {bar.timestamp.isoformat()} encountered in backtest."
                )
            seen_bar_ts.add(bar.timestamp)
            local_day = bar.timestamp.astimezone(tz).date()
            daily_pnl_map.setdefault(local_day, ZERO)

            # ------------------------------------------------------------------
            # STEP A: Execute pending orders eligible from prior bar (t - 1)
            # ------------------------------------------------------------------
            if pending_order is not None and idx >= pending_order.min_exec_bar_index:
                exec_outcome = self._simulate_bar_execution(
                    pending=pending_order,
                    bar=bar,
                    tick_size=instrument.tick_size,
                    lot_size=instrument.lot_size,
                    slippage_bps=slippage_bps,
                    max_participation_rate=max_participation_rate,
                    fee_schedule=fee_schedule,
                    available_cash=cash_balance,
                    held_qty=position_qty,
                )
                status = exec_outcome["status"]
                if status == "AMBIGUOUS_PATH":
                    ambiguous_ohlc_count += 1

                if exec_outcome["filled"]:
                    exec_qty: Decimal = exec_outcome["fill_qty"]
                    fill_px: Decimal = exec_outcome["fill_price"]
                    fees = exec_outcome["fees"]
                    slip_cost: Decimal = exec_outcome["slippage_cost"]
                    tx_cost = fees.total_fees_and_taxes
                    total_tx_costs = round_money(total_tx_costs + tx_cost)
                    total_slip_cost = round_money(total_slip_cost + slip_cost)

                    if pending_order.side == OrderSide.BUY:
                        total_outflow = round_money(exec_qty * fill_px + tx_cost)
                        cash_balance = round_money(cash_balance - total_outflow)
                        new_qty = position_qty + exec_qty
                        old_cost = round_money(position_qty * avg_entry_price)
                        new_cost = round_money(exec_qty * fill_px)
                        if position_qty == ZERO:
                            entry_bar_idx = idx
                            entry_ts = bar.timestamp
                            entry_reason = pending_order.reason
                        avg_entry_price = round_money((old_cost + new_cost) / new_qty)
                        position_qty = new_qty
                        accum_entry_fees = round_money(accum_entry_fees + tx_cost)
                        accum_entry_slip = round_money(accum_entry_slip + slip_cost)
                        daily_pnl_map[local_day] = round_money(daily_pnl_map[local_day] - tx_cost)
                    else:
                        sell_qty = min(exec_qty, position_qty)
                        frac = sell_qty / position_qty
                        entry_fee_share = round_money(accum_entry_fees * frac)
                        entry_slip_share = round_money(accum_entry_slip * frac)
                        accum_entry_fees = round_money(accum_entry_fees - entry_fee_share)
                        accum_entry_slip = round_money(accum_entry_slip - entry_slip_share)

                        gross_notional = round_money(sell_qty * fill_px)
                        net_proceeds = round_money(gross_notional - tx_cost)
                        cash_balance = round_money(cash_balance + net_proceeds)
                        basis_relieved = round_money(sell_qty * avg_entry_price)
                        gross_pnl = round_money(gross_notional - basis_relieved)
                        trade_fees = round_money(entry_fee_share + tx_cost)
                        trade_slip = round_money(entry_slip_share + slip_cost)
                        net_pnl = round_money(gross_pnl - trade_fees)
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
                                exit_timestamp=bar.timestamp,
                                quantity=sell_qty,
                                entry_price=avg_entry_price,
                                exit_price=fill_px,
                                gross_pnl=gross_pnl,
                                fees_and_taxes=trade_fees,
                                slippage_cost=trade_slip,
                                net_pnl=net_pnl,
                                return_pct=ret_pct,
                                holding_bars=max(1, idx - entry_bar_idx),
                                holding_seconds=max(
                                    0, int((bar.timestamp - entry_ts).total_seconds())
                                ),
                                entry_reason=entry_reason[:255],
                                exit_reason=pending_order.reason[:255],
                            )
                        )
                        position_qty = position_qty - sell_qty
                        if position_qty == ZERO:
                            avg_entry_price = ZERO
                            accum_entry_fees = ZERO
                            accum_entry_slip = ZERO

                    pending_order.filled_quantity = round_money(
                        pending_order.filled_quantity + exec_qty
                    )
                    is_partial = pending_order.filled_quantity < pending_order.quantity
                    if is_partial:
                        partial_fills_count += 1
                    order_status = "PARTIALLY_FILLED" if is_partial else "FILLED"
                    order_records.append(
                        BacktestOrderModel(
                            id=pending_order.order_id,
                            backtest_run_id=run_id,
                            signal_bar_index=pending_order.signal_bar_index,
                            signal_timestamp=pending_order.signal_timestamp,
                            execution_bar_index=idx,
                            execution_timestamp=bar.timestamp,
                            side=pending_order.side.value,
                            order_type=pending_order.order_type.value,
                            quantity=pending_order.quantity,
                            filled_quantity=pending_order.filled_quantity,
                            limit_price=pending_order.limit_price,
                            stop_price=pending_order.stop_price,
                            fill_price=fill_px,
                            status=order_status,
                            reason=str(exec_outcome["reason"])[:500],
                        )
                    )
                    if is_partial:
                        pending_order.order_id = uuid.uuid4()
                    else:
                        pending_order = None
                elif status in {"REJECTED_FUNDS", "REJECTED_INVENTORY"}:
                    risk_rejections += 1
                    order_records.append(
                        BacktestOrderModel(
                            id=pending_order.order_id,
                            backtest_run_id=run_id,
                            signal_bar_index=pending_order.signal_bar_index,
                            signal_timestamp=pending_order.signal_timestamp,
                            execution_bar_index=idx,
                            execution_timestamp=bar.timestamp,
                            side=pending_order.side.value,
                            order_type=pending_order.order_type.value,
                            quantity=pending_order.quantity,
                            filled_quantity=pending_order.filled_quantity,
                            limit_price=pending_order.limit_price,
                            stop_price=pending_order.stop_price,
                            fill_price=None,
                            status="REJECTED",
                            reason=str(exec_outcome["reason"])[:500],
                        )
                    )
                    pending_order = None
                # RESTING / AMBIGUOUS_PATH / NO_LIQUIDITY leaves pending_order active for later bars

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
            # STEP C: Strategy evaluation on strictly bars[:idx+1] for idx+1 exec
            # ------------------------------------------------------------------
            if idx >= len(bars) - 1:
                continue

            ctx = StrategyContext(
                instrument=spec,
                timeframe=dataset.timeframe,
                bars_up_to_now=tuple(bars[: idx + 1]),
                position_quantity=position_qty,
                available_cash=cash_balance,
                equity_value=equity,
            )
            signal = strategy.evaluate_bar(ctx)
            if signal.action == "HOLD":
                continue

            # Cancel opposite resting BUY if SELL exit triggers (avoid duplicate BUY)
            if pending_order is not None:
                if signal.action == pending_order.side.value:
                    continue
                if signal.action == "SELL" and pending_order.side == OrderSide.BUY:
                    order_records.append(
                        BacktestOrderModel(
                            id=pending_order.order_id,
                            backtest_run_id=run_id,
                            signal_bar_index=pending_order.signal_bar_index,
                            signal_timestamp=pending_order.signal_timestamp,
                            execution_bar_index=idx,
                            execution_timestamp=bar.timestamp,
                            side=pending_order.side.value,
                            order_type=pending_order.order_type.value,
                            quantity=pending_order.quantity,
                            filled_quantity=pending_order.filled_quantity,
                            limit_price=pending_order.limit_price,
                            stop_price=pending_order.stop_price,
                            fill_price=None,
                            status="CANCELLED",
                            reason="Cancelled pending BUY due to SELL exit signal.",
                        )
                    )
                    pending_order = None

            if signal.action == "BUY":
                # Risk-limit & sizing gate
                if dd_pct >= round_money(effective_risk.max_drawdown_pct * Decimal("100")):
                    risk_rejections += 1
                    order_records.append(
                        BacktestOrderModel(
                            id=uuid.uuid4(),
                            backtest_run_id=run_id,
                            signal_bar_index=idx,
                            signal_timestamp=bar.timestamp,
                            execution_bar_index=None,
                            execution_timestamp=None,
                            side="BUY",
                            order_type=signal.order_type.value,
                            quantity=instrument.lot_size,
                            filled_quantity=ZERO,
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
                    order_records.append(
                        BacktestOrderModel(
                            id=uuid.uuid4(),
                            backtest_run_id=run_id,
                            signal_bar_index=idx,
                            signal_timestamp=bar.timestamp,
                            execution_bar_index=None,
                            execution_timestamp=None,
                            side="BUY",
                            order_type=signal.order_type.value,
                            quantity=instrument.lot_size,
                            filled_quantity=ZERO,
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
                slip_factor = Decimal("1") + (slippage_bps / Decimal("10000"))
                unit_cost = ref_est * slip_factor
                fee_cushion = Decimal("1") + Decimal(
                    "0.01"
                )  # 1% safety reserve cushion for fees/slippage
                est_qty = quantize_to_step(
                    target_budget / (unit_cost * fee_cushion),
                    instrument.lot_size,
                    rounding=ROUND_DOWN,
                )
                # Ensure exact fee estimate fits inside available cash & notional cap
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
                    est_qty = round_money(est_qty - instrument.lot_size)

                if est_qty <= ZERO:
                    risk_rejections += 1
                    order_records.append(
                        BacktestOrderModel(
                            id=uuid.uuid4(),
                            backtest_run_id=run_id,
                            signal_bar_index=idx,
                            signal_timestamp=bar.timestamp,
                            execution_bar_index=None,
                            execution_timestamp=None,
                            side="BUY",
                            order_type=signal.order_type.value,
                            quantity=instrument.lot_size,
                            filled_quantity=ZERO,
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

                pending_order = _PendingBacktestOrder(
                    order_id=uuid.uuid4(),
                    signal_bar_index=idx,
                    signal_timestamp=bar.timestamp,
                    min_exec_bar_index=idx + 1,
                    side=OrderSide.BUY,
                    order_type=signal.order_type,
                    quantity=est_qty,
                    filled_quantity=ZERO,
                    limit_price=signal.limit_price,
                    stop_price=signal.stop_price,
                    reason=signal.reason,
                )
            elif signal.action == "SELL" and position_qty > ZERO:
                pending_order = _PendingBacktestOrder(
                    order_id=uuid.uuid4(),
                    signal_bar_index=idx,
                    signal_timestamp=bar.timestamp,
                    min_exec_bar_index=idx + 1,
                    side=OrderSide.SELL,
                    order_type=signal.order_type,
                    quantity=position_qty,
                    filled_quantity=ZERO,
                    limit_price=signal.limit_price,
                    stop_price=signal.stop_price,
                    reason=signal.reason,
                )

        # Record any unfilled active pending order at horizon end
        if pending_order is not None:
            order_records.append(
                BacktestOrderModel(
                    id=pending_order.order_id,
                    backtest_run_id=run_id,
                    signal_bar_index=pending_order.signal_bar_index,
                    signal_timestamp=pending_order.signal_timestamp,
                    execution_bar_index=None,
                    execution_timestamp=None,
                    side=pending_order.side.value,
                    order_type=pending_order.order_type.value,
                    quantity=pending_order.quantity,
                    filled_quantity=pending_order.filled_quantity,
                    limit_price=pending_order.limit_price,
                    stop_price=pending_order.stop_price,
                    fill_price=None,
                    status="UNFILLED_END_OF_DATA",
                    reason="Backtest horizon ended before order completely filled.",
                )
            )

        metrics_dict = compute_backtest_metrics(
            initial_capital=initial_capital,
            timeframe=dataset.timeframe,
            equity_points=equity_records,
            trades=trade_records,
            total_transaction_costs=total_tx_costs,
            total_slippage_cost=total_slip_cost,
            risk_rejections_count=risk_rejections,
            ambiguous_ohlc_count=ambiguous_ohlc_count,
            partial_fills_count=partial_fills_count,
            daily_realized_pnls=list(daily_pnl_map.values()),
        )

        fee_snapshot = {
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
        assumptions = {
            "signal_timing": "Evaluated at close of bar[t] using strictly bars[:t+1].",
            "execution_timing": (
                "Approved orders execute earliest on bar[t+1]; same-bar execution is disabled."
            ),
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
            "fee_schedule_code": fee_schedule.schedule_id,
            "fees_are_estimate": fee_schedule.is_estimate,
            "dataset_checksum_sha256": dataset.checksum_sha256,
            "dataset_status": dataset.status,
            "bars_evaluated": len(bars),
        }

        serialized_params = {
            k: (format_decimal(v) if isinstance(v, Decimal) else v)
            for k, v in strategy.params.items()
        }
        now_utc = datetime.now(UTC)
        run_model = BacktestRunModel(
            id=run_id,
            reproduced_from_run_id=reproduced_from_run_id,
            dataset_id=dataset.id,
            dataset_version=dataset.version,
            dataset_checksum_sha256=dataset.checksum_sha256,
            instrument_id=instrument.id,
            timeframe=dataset.timeframe,
            strategy_id=strategy.strategy_id,
            strategy_version=strategy.METADATA.version,
            strategy_params=serialized_params,
            initial_capital=round_money(initial_capital),
            final_equity=equity_records[-1].equity,
            fee_schedule_code=fee_schedule.schedule_id,
            fee_schedule_snapshot=fee_snapshot,
            slippage_bps=slippage_bps,
            max_participation_rate=max_participation_rate,
            risk_config=effective_risk.to_json_dict(effective_daily_loss),
            assumptions=assumptions,
            metrics=metrics_dict,
            engine_version=ENGINE_VERSION,
            start_timestamp=bars[0].timestamp,
            end_timestamp=bars[-1].timestamp,
            status="SUCCEEDED",
            created_at=now_utc,
            completed_at=now_utc,
        )
        session.add(run_model)
        session.flush()

        for ord_row in order_records:
            session.add(ord_row)
        for tr_row in trade_records:
            session.add(
                BacktestTradeModel(
                    backtest_run_id=run_id,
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
        for eq_row in equity_records:
            session.add(
                BacktestEquityPointModel(
                    backtest_run_id=run_id,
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
                "final_equity": format_decimal(run_model.final_equity),
                "trades": len(trade_records),
            },
            occurred_at=now_utc,
        )
        return run_model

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

        slip_factor = slippage_bps / Decimal("10000")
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
                if bar.high < stop_px:
                    return {
                        "filled": False,
                        "status": "RESTING",
                        "reason": f"Bar high {bar.high} < BUY stop {stop_px}.",
                    }
                triggered_at_open = bar.open >= stop_px
                trigger_px = bar.open if triggered_at_open else stop_px
                if trigger_px > limit_px:
                    if bar.low > limit_px:
                        return {
                            "filled": False,
                            "status": "RESTING",
                            "reason": f"Triggered at {trigger_px} > limit {limit_px}.",
                        }
                    if not ((triggered_at_open and bar.low <= limit_px) or bar.close <= limit_px):
                        return {
                            "filled": False,
                            "status": "AMBIGUOUS_PATH",
                            "reason": "Ambiguous OHLC path for BUY STOP_LIMIT; held unfilled.",
                        }
                    ref_price = limit_px
                    fill_price = limit_px
                else:
                    ref_price = trigger_px
                    fill_price = min(limit_px, _slipped(ref_price))
            else:
                if bar.low > stop_px:
                    return {
                        "filled": False,
                        "status": "RESTING",
                        "reason": f"Bar low {bar.low} > SELL stop {stop_px}.",
                    }
                triggered_at_open = bar.open <= stop_px
                trigger_px = bar.open if triggered_at_open else stop_px
                if trigger_px < limit_px:
                    if bar.high < limit_px:
                        return {
                            "filled": False,
                            "status": "RESTING",
                            "reason": f"Triggered at {trigger_px} < limit {limit_px}.",
                        }
                    if not ((triggered_at_open and bar.high >= limit_px) or bar.close >= limit_px):
                        return {
                            "filled": False,
                            "status": "AMBIGUOUS_PATH",
                            "reason": "Ambiguous OHLC path for SELL STOP_LIMIT; held unfilled.",
                        }
                    ref_price = limit_px
                    fill_price = limit_px
                else:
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
        return self.run_backtest(
            session,
            dataset_id=prior.dataset_id,
            strategy_id=prior.strategy_id,
            strategy_params=dict(prior.strategy_params),
            initial_capital=prior.initial_capital,
            fee_schedule_code=prior.fee_schedule_code,
            slippage_bps=prior.slippage_bps,
            max_participation_rate=prior.max_participation_rate,
            risk_config=risk_cfg,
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
        """Fetch simulated backtest order/rejection records for auditability."""
        self.get_backtest(session, run_id)
        return list(
            session.execute(
                select(BacktestOrderModel)
                .where(BacktestOrderModel.backtest_run_id == run_id)
                .order_by(BacktestOrderModel.signal_bar_index.asc())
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
        """Compare multiple strategies strictly when instrument/period/capital/fees match."""
        unique_ids = list(dict.fromkeys(run_ids))
        if len(unique_ids) < 2 or len(unique_ids) > 10:
            raise DomainValidationError("Provide between 2 and 10 distinct run_ids to compare.")

        runs = [self.get_backtest(session, rid) for rid in unique_ids]
        ref = runs[0]
        for candidate in runs[1:]:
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
            if candidate.fee_schedule_code != ref.fee_schedule_code:
                raise DomainValidationError(
                    "Strategy comparison rejected: fee_schedule_code values must match."
                )
            if (
                candidate.slippage_bps != ref.slippage_bps
                or candidate.max_participation_rate != ref.max_participation_rate
            ):
                raise DomainValidationError(
                    "Strategy comparison rejected: slippage and participation must match."
                )

        series_map = {r.id: self.get_equity_curve(session, r.id) for r in runs}
        return BacktestComparisonReport(
            instrument_id=ref.instrument_id,
            timeframe=ref.timeframe,
            start_timestamp=ref.start_timestamp,
            end_timestamp=ref.end_timestamp,
            initial_capital=ref.initial_capital,
            fee_schedule_code=ref.fee_schedule_code,
            slippage_bps=ref.slippage_bps,
            max_participation_rate=ref.max_participation_rate,
            runs=tuple(runs),
            equity_series_by_run=series_map,
        )
