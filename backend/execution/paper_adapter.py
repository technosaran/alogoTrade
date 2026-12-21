"""Deterministic paper execution adapter using persisted market bars (never fake prices)."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_DOWN, ROUND_UP, Decimal
import uuid

from backend.core.config import Settings
from backend.core.domain import (
    ExecutionEnvironment,
    ExecutionReceipt,
    FeeBreakdown,
    FeeSchedule,
    OrderSide,
    OrderType,
    ValidatedOrder,
)
from backend.core.exceptions import LiveTradingDisabledError
from backend.core.money import ZERO, quantize_to_step, round_money
from backend.execution.fees import FeeScheduleService
from backend.storage.models.instruments import InstrumentModel
from backend.storage.models.market_data import OhlcvBarModel


@dataclass(frozen=True, slots=True)
class PaperFillOutcome:
    """Deterministic simulation result for a risk-approved paper order."""

    filled: bool
    status: str  # FILLED | PARTIALLY_FILLED | RESTING | NO_DATA | NO_LIQUIDITY
    reason: str
    fill_quantity: Decimal = ZERO
    fill_price: Decimal = ZERO
    reference_price: Decimal = ZERO
    slippage_bps: Decimal = ZERO
    fees: FeeBreakdown | None = None
    external_fill_id: str | None = None


class PaperExecutionAdapter:
    """Simulated execution adapter strictly isolated from live broker APIs."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def submit_order(self, order: ValidatedOrder) -> ExecutionReceipt:
        """Acknowledge a risk-approved paper order without assuming immediate fill."""
        if order.environment != ExecutionEnvironment.PAPER or self._settings.LIVE_TRADING_ENABLED:
            raise LiveTradingDisabledError("PaperExecutionAdapter only accepts PAPER orders.")

        now_utc = datetime.now(UTC)
        return ExecutionReceipt(
            client_order_id=order.intent.idempotency_key or order.validation_id,
            broker_order_id=f"PAPER-{uuid.uuid4().hex[:16]}",
            environment=ExecutionEnvironment.PAPER,
            status="ACKNOWLEDGED",
            submitted_at=now_utc,
        )

    def simulate_fill(
        self,
        *,
        order: ValidatedOrder,
        instrument: InstrumentModel,
        remaining_quantity: Decimal,
        reference_bar: OhlcvBarModel | None,
        fee_schedule: FeeSchedule,
        as_of_utc: datetime | None = None,
    ) -> PaperFillOutcome:
        """Deterministically compute fill quantity and price from a real stored bar."""
        if order.environment != ExecutionEnvironment.PAPER or self._settings.LIVE_TRADING_ENABLED:
            raise LiveTradingDisabledError("Live execution is forbidden in Phase 1.")

        now_utc = (as_of_utc or datetime.now(UTC)).astimezone(UTC)
        if reference_bar is None:
            return PaperFillOutcome(
                filled=False,
                status="NO_DATA",
                reason="No persisted market bar available; order remains ACKNOWLEDGED.",
            )

        bar_ts = (
            reference_bar.bar_timestamp.replace(tzinfo=UTC)
            if reference_bar.bar_timestamp.tzinfo is None
            else reference_bar.bar_timestamp.astimezone(UTC)
        )
        max_age = timedelta(hours=self._settings.PAPER_MAX_BAR_AGE_HOURS)
        if now_utc - bar_ts > max_age:
            return PaperFillOutcome(
                filled=False,
                status="NO_DATA",
                reason=(
                    f"Latest market bar ({bar_ts.isoformat()}) exceeds max staleness "
                    f"({self._settings.PAPER_MAX_BAR_AGE_HOURS}h); cannot fabricate fill."
                ),
            )

        if reference_bar.volume <= ZERO:
            return PaperFillOutcome(
                filled=False,
                status="NO_LIQUIDITY",
                reason="Reference bar volume is zero; insufficient liquidity for fill.",
            )

        max_liquid_qty = quantize_to_step(
            reference_bar.volume * self._settings.PAPER_MAX_PARTICIPATION_RATE,
            instrument.lot_size,
            rounding=ROUND_DOWN,
        )
        if max_liquid_qty <= ZERO:
            return PaperFillOutcome(
                filled=False,
                status="NO_LIQUIDITY",
                reason="Bar liquidity below minimum lot_size participation threshold.",
            )

        exec_qty = min(remaining_quantity, max_liquid_qty)
        exec_qty = quantize_to_step(exec_qty, instrument.lot_size, rounding=ROUND_DOWN)
        if exec_qty <= ZERO:
            return PaperFillOutcome(
                filled=False,
                status="NO_LIQUIDITY",
                reason="Fill quantity quantized to zero under lot_size.",
            )

        side = order.intent.side
        order_type = order.intent.order_type
        limit_price = order.intent.limit_price
        ref_price = reference_bar.close
        slip_bps = self._settings.PAPER_SLIPPAGE_BPS
        slip_factor = slip_bps / Decimal("10000")

        if order_type == OrderType.LIMIT:
            if limit_price is None:
                return PaperFillOutcome(
                    filled=False, status="RESTING", reason="Limit order missing limit_price."
                )
            if side == OrderSide.BUY and reference_bar.low > limit_price:
                return PaperFillOutcome(
                    filled=False,
                    status="RESTING",
                    reason=f"Bar low {reference_bar.low} did not cross BUY limit {limit_price}.",
                )
            if side == OrderSide.SELL and reference_bar.high < limit_price:
                return PaperFillOutcome(
                    filled=False,
                    status="RESTING",
                    reason=f"Bar high {reference_bar.high} did not cross SELL limit {limit_price}.",
                )

        if side == OrderSide.BUY:
            raw_slipped = ref_price * (Decimal("1") + slip_factor)
            slipped_tick = quantize_to_step(raw_slipped, instrument.tick_size, rounding=ROUND_UP)
            fill_price = (
                min(limit_price, slipped_tick)
                if order_type == OrderType.LIMIT and limit_price is not None
                else slipped_tick
            )
            slippage_cost = round_money(max(ZERO, fill_price - ref_price) * exec_qty)
        else:
            raw_slipped = ref_price * (Decimal("1") - slip_factor)
            slipped_tick = quantize_to_step(raw_slipped, instrument.tick_size, rounding=ROUND_DOWN)
            fill_price = (
                max(limit_price, slipped_tick)
                if order_type == OrderType.LIMIT and limit_price is not None
                else slipped_tick
            )
            slippage_cost = round_money(max(ZERO, ref_price - fill_price) * exec_qty)

        notional = round_money(exec_qty * fill_price)
        fees = FeeScheduleService.calculate_fees(
            fee_schedule,
            side=side,
            notional=notional,
            slippage_cost=slippage_cost,
        )
        outcome_status = "FILLED" if exec_qty == remaining_quantity else "PARTIALLY_FILLED"
        return PaperFillOutcome(
            filled=True,
            status=outcome_status,
            reason=f"Paper fill simulated against {reference_bar.source} bar.",
            fill_quantity=exec_qty,
            fill_price=fill_price,
            reference_price=ref_price,
            slippage_bps=slip_bps,
            fees=fees,
            external_fill_id=f"PFILL-{uuid.uuid4().hex[:16]}",
        )
