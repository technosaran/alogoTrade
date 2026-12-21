"""Deterministic paper execution adapter using persisted market bars (never fake prices)."""

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_DOWN, ROUND_UP, Decimal
import hashlib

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
from backend.market_data.ingestion import validate_execution_bar
from backend.storage.models.instruments import InstrumentModel
from backend.storage.models.market_data import OhlcvBarModel


@dataclass(frozen=True, slots=True)
class PaperFillOutcome:
    """Deterministic simulation result for a risk-approved paper order."""

    filled: bool
    status: str  # FILLED | PARTIALLY_FILLED | RESTING | AMBIGUOUS_PATH | NO_DATA | STALE_DATA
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

    def submit_order(
        self, order: ValidatedOrder, *, submitted_at: datetime | None = None
    ) -> ExecutionReceipt:
        """Acknowledge a risk-approved paper order without assuming immediate fill."""
        if order.environment != ExecutionEnvironment.PAPER or self._settings.LIVE_TRADING_ENABLED:
            raise LiveTradingDisabledError("PaperExecutionAdapter only accepts PAPER orders.")

        now_utc = (submitted_at or order.approved_at or datetime.now(UTC)).astimezone(UTC)
        client_id = order.intent.idempotency_key or order.validation_id
        receipt_digest = hashlib.sha256(f"{order.validation_id}|{client_id}".encode()).hexdigest()
        return ExecutionReceipt(
            client_order_id=client_id,
            broker_order_id=f"PAPER-{receipt_digest[:16]}",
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
        expected_timeframe: str | None = None,
    ) -> PaperFillOutcome:
        """Deterministically compute fill quantity and price from a real stored bar.

        OHLC deterministic fill rules:
        - MARKET: reference_price = bar.close; fills with adverse slippage.
        - LIMIT:
          - BUY: triggers when bar.low <= limit_price. If bar.open <= limit_price (gap-down),
            reference_price = bar.open with favorable price improvement capped at limit_price.
            Otherwise reference_price = limit_price and fill_price = limit_price.
          - SELL: triggers when bar.high >= limit_price. If bar.open >= limit_price (gap-up),
            reference_price = bar.open with favorable price improvement floored at limit_price.
            Otherwise reference_price = limit_price and fill_price = limit_price.
        - STOP:
          - BUY: triggers when bar.high >= stop_price. Gap-through-stop uses bar.open if
            bar.open >= stop_price else stop_price, then adds adverse BUY slippage.
          - SELL: triggers when bar.low <= stop_price. Gap-through-stop uses bar.open if
            bar.open <= stop_price else stop_price, then subtracts adverse SELL slippage.
        - STOP_LIMIT:
          - Conservative OHLC ordering check: when post-trigger limit recovery is required
            (trigger_px > limit_price for BUY, trigger_px < limit_price for SELL) and the
            stop was NOT already triggered at bar.open, an OHLC bar only proves price
            revisited limit_price AFTER triggering if bar.close is within the limit. If
            bar.low/bar.high touched the limit while open and close stayed outside it,
            intrabar sequence is ambiguous and execution stays unfilled (AMBIGUOUS_PATH).
          - BUY: requires bar.high >= stop_price. If trigger_px > limit_price, requires
            (triggered_at_open and bar.low <= limit_price) or bar.close <= limit_price.
          - SELL: requires bar.low <= stop_price. If trigger_px < limit_price, requires
            (triggered_at_open and bar.high >= limit_price) or bar.close >= limit_price.
        """
        if order.environment != ExecutionEnvironment.PAPER or self._settings.LIVE_TRADING_ENABLED:
            raise LiveTradingDisabledError("Live execution is forbidden in Phase 1.")

        if remaining_quantity <= ZERO:
            return PaperFillOutcome(
                filled=False,
                status="INVALID_DATA",
                reason="Remaining order quantity must be positive.",
            )

        now_utc = (as_of_utc or datetime.now(UTC)).astimezone(UTC)
        bar_ok, bar_status, bar_reason = validate_execution_bar(
            reference_bar,
            instrument_timezone=instrument.timezone,
            as_of_utc=now_utc,
            settings=self._settings,
            expected_timeframe=expected_timeframe,
        )
        if not bar_ok or reference_bar is None:
            return PaperFillOutcome(filled=False, status=bar_status, reason=bar_reason)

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
        stop_price = order.intent.stop_price
        slip_bps = self._settings.PAPER_SLIPPAGE_BPS
        slip_factor = slip_bps / Decimal("10000")

        ref_price: Decimal
        fill_price: Decimal

        if order_type == OrderType.MARKET:
            ref_price = reference_bar.close
            fill_price = self._apply_adverse_slippage(
                ref_price=ref_price,
                side=side,
                slip_factor=slip_factor,
                tick_size=instrument.tick_size,
            )
        elif order_type == OrderType.LIMIT:
            if limit_price is None or limit_price <= ZERO:
                return PaperFillOutcome(
                    filled=False,
                    status="INVALID_DATA",
                    reason="LIMIT order missing positive limit_price.",
                )
            if side == OrderSide.BUY:
                if reference_bar.low > limit_price:
                    return PaperFillOutcome(
                        filled=False,
                        status="RESTING",
                        reason=(
                            f"Bar low {reference_bar.low} did not cross BUY limit {limit_price}."
                        ),
                    )
                ref_price = reference_bar.open if reference_bar.open <= limit_price else limit_price
                slipped = self._apply_adverse_slippage(
                    ref_price=ref_price,
                    side=side,
                    slip_factor=slip_factor,
                    tick_size=instrument.tick_size,
                )
                fill_price = min(limit_price, slipped)
            else:
                if reference_bar.high < limit_price:
                    return PaperFillOutcome(
                        filled=False,
                        status="RESTING",
                        reason=(
                            f"Bar high {reference_bar.high} did not cross SELL limit {limit_price}."
                        ),
                    )
                ref_price = reference_bar.open if reference_bar.open >= limit_price else limit_price
                slipped = self._apply_adverse_slippage(
                    ref_price=ref_price,
                    side=side,
                    slip_factor=slip_factor,
                    tick_size=instrument.tick_size,
                )
                fill_price = max(limit_price, slipped)
        elif order_type == OrderType.STOP:
            if stop_price is None or stop_price <= ZERO:
                return PaperFillOutcome(
                    filled=False,
                    status="INVALID_DATA",
                    reason="STOP order missing positive stop_price.",
                )
            if side == OrderSide.BUY:
                if reference_bar.high < stop_price:
                    return PaperFillOutcome(
                        filled=False,
                        status="RESTING",
                        reason=(
                            f"Bar high {reference_bar.high} did not trigger BUY STOP {stop_price}."
                        ),
                    )
                ref_price = reference_bar.open if reference_bar.open >= stop_price else stop_price
            else:
                if reference_bar.low > stop_price:
                    return PaperFillOutcome(
                        filled=False,
                        status="RESTING",
                        reason=(
                            f"Bar low {reference_bar.low} did not trigger SELL STOP {stop_price}."
                        ),
                    )
                ref_price = reference_bar.open if reference_bar.open <= stop_price else stop_price
            fill_price = self._apply_adverse_slippage(
                ref_price=ref_price,
                side=side,
                slip_factor=slip_factor,
                tick_size=instrument.tick_size,
            )
        elif order_type == OrderType.STOP_LIMIT:
            if stop_price is None or stop_price <= ZERO:
                return PaperFillOutcome(
                    filled=False,
                    status="INVALID_DATA",
                    reason="STOP_LIMIT order missing positive stop_price.",
                )
            if limit_price is None or limit_price <= ZERO:
                return PaperFillOutcome(
                    filled=False,
                    status="INVALID_DATA",
                    reason="STOP_LIMIT order missing positive limit_price.",
                )
            if side == OrderSide.BUY:
                if reference_bar.high < stop_price:
                    return PaperFillOutcome(
                        filled=False,
                        status="RESTING",
                        reason=(
                            f"Bar high {reference_bar.high} did not trigger BUY STOP_LIMIT "
                            f"stop={stop_price}."
                        ),
                    )
                triggered_at_open = reference_bar.open >= stop_price
                trigger_px = reference_bar.open if triggered_at_open else stop_price
                if trigger_px > limit_price:
                    if reference_bar.low > limit_price:
                        return PaperFillOutcome(
                            filled=False,
                            status="RESTING",
                            reason=(
                                f"BUY STOP_LIMIT triggered at {trigger_px} above limit "
                                f"{limit_price} and bar low {reference_bar.low} stayed above limit."
                            ),
                        )
                    can_verify_post_trigger_limit = (
                        triggered_at_open and reference_bar.low <= limit_price
                    ) or reference_bar.close <= limit_price
                    if not can_verify_post_trigger_limit:
                        return PaperFillOutcome(
                            filled=False,
                            status="AMBIGUOUS_PATH",
                            reason=(
                                f"Ambiguous OHLC intrabar ordering for BUY STOP_LIMIT: bar touched "
                                f"limit {limit_price} and stop {stop_price}, "
                                f"but close {reference_bar.close} > limit."
                            ),
                        )
                    ref_price = limit_price
                    fill_price = limit_price
                else:
                    ref_price = trigger_px
                    slipped = self._apply_adverse_slippage(
                        ref_price=ref_price,
                        side=side,
                        slip_factor=slip_factor,
                        tick_size=instrument.tick_size,
                    )
                    fill_price = min(limit_price, slipped)
            else:
                if reference_bar.low > stop_price:
                    return PaperFillOutcome(
                        filled=False,
                        status="RESTING",
                        reason=(
                            f"Bar low {reference_bar.low} did not trigger SELL STOP_LIMIT "
                            f"stop={stop_price}."
                        ),
                    )
                triggered_at_open = reference_bar.open <= stop_price
                trigger_px = reference_bar.open if triggered_at_open else stop_price
                if trigger_px < limit_price:
                    if reference_bar.high < limit_price:
                        return PaperFillOutcome(
                            filled=False,
                            status="RESTING",
                            reason=(
                                f"SELL STOP_LIMIT triggered at {trigger_px} below limit "
                                f"{limit_price}; bar high {reference_bar.high} stayed below limit."
                            ),
                        )
                    can_verify_post_trigger_limit = (
                        triggered_at_open and reference_bar.high >= limit_price
                    ) or reference_bar.close >= limit_price
                    if not can_verify_post_trigger_limit:
                        return PaperFillOutcome(
                            filled=False,
                            status="AMBIGUOUS_PATH",
                            reason=(
                                "Ambiguous OHLC path for SELL STOP_LIMIT: bar touched "
                                f"limit {limit_price} and stop {stop_price}, "
                                f"but close {reference_bar.close} < limit."
                            ),
                        )
                    ref_price = limit_price
                    fill_price = limit_price
                else:
                    ref_price = trigger_px
                    slipped = self._apply_adverse_slippage(
                        ref_price=ref_price,
                        side=side,
                        slip_factor=slip_factor,
                        tick_size=instrument.tick_size,
                    )
                    fill_price = max(limit_price, slipped)
        else:
            return PaperFillOutcome(
                filled=False,
                status="INVALID_DATA",
                reason=f"Unsupported order type '{order_type}'.",
            )

        if fill_price <= ZERO:
            return PaperFillOutcome(
                filled=False,
                status="INVALID_DATA",
                reason=f"Computed non-positive fill price ({fill_price}); fill rejected.",
            )

        if side == OrderSide.BUY:
            if order_type in {OrderType.LIMIT, OrderType.STOP_LIMIT} and limit_price is not None:
                if fill_price > limit_price:
                    return PaperFillOutcome(
                        filled=False,
                        status="INVALID_DATA",
                        reason="Simulated BUY fill price violated limit_price cap.",
                    )
            slippage_cost = round_money(max(ZERO, fill_price - ref_price) * exec_qty)
        else:
            if order_type in {OrderType.LIMIT, OrderType.STOP_LIMIT} and limit_price is not None:
                if fill_price < limit_price:
                    return PaperFillOutcome(
                        filled=False,
                        status="INVALID_DATA",
                        reason="Simulated SELL fill price violated limit_price floor.",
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
        fill_fingerprint = (
            f"{order.validation_id}|{reference_bar.id}|"
            f"{reference_bar.bar_timestamp.isoformat()}|{exec_qty}|{fill_price}"
        )
        fill_digest = hashlib.sha256(fill_fingerprint.encode("utf-8")).hexdigest()
        return PaperFillOutcome(
            filled=True,
            status=outcome_status,
            reason=(
                f"Paper fill simulated against {reference_bar.source} "
                f"({reference_bar.timeframe}) bar."
            ),
            fill_quantity=exec_qty,
            fill_price=fill_price,
            reference_price=ref_price,
            slippage_bps=slip_bps,
            fees=fees,
            external_fill_id=f"PFILL-{fill_digest[:16]}",
        )

    @staticmethod
    def _apply_adverse_slippage(
        *,
        ref_price: Decimal,
        side: OrderSide,
        slip_factor: Decimal,
        tick_size: Decimal,
    ) -> Decimal:
        if side == OrderSide.BUY:
            raw = ref_price * (Decimal("1") + slip_factor)
            return quantize_to_step(raw, tick_size, rounding=ROUND_UP)
        raw = ref_price * (Decimal("1") - slip_factor)
        return quantize_to_step(raw, tick_size, rounding=ROUND_DOWN)
