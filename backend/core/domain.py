"""Core trading domain types shared across architectural boundaries."""

from dataclasses import dataclass, field
from datetime import date, datetime, time
from decimal import Decimal
from enum import StrEnum
from typing import Any, Literal

from backend.core.exceptions import DomainValidationError
from backend.core.money import ZERO, assert_same_currency


class MarketRegion(StrEnum):
    """Supported market jurisdictions for market data and execution."""

    INDIA = "INDIA"
    GLOBAL = "GLOBAL"


class AssetClass(StrEnum):
    """Instrument asset classifications."""

    EQUITY = "EQUITY"
    ETF = "ETF"
    FUTURES = "FUTURES"
    OPTIONS = "OPTIONS"
    FX = "FX"


class OrderSide(StrEnum):
    """Order direction."""

    BUY = "BUY"
    SELL = "SELL"


class OrderType(StrEnum):
    """Supported order execution types."""

    MARKET = "MARKET"
    LIMIT = "LIMIT"
    STOP = "STOP"
    STOP_LIMIT = "STOP_LIMIT"


class TimeInForce(StrEnum):
    """Order lifetime policy."""

    DAY = "DAY"
    GTC = "GTC"
    IOC = "IOC"


class ExecutionEnvironment(StrEnum):
    """Execution mode isolating simulation, paper, and live adapters."""

    BACKTEST = "BACKTEST"
    PAPER = "PAPER"
    LIVE = "LIVE"


class OrderStatus(StrEnum):
    """Order Management System (OMS) lifecycle states."""

    CREATED = "CREATED"
    VALIDATED = "VALIDATED"
    PENDING_RISK = "PENDING_RISK"
    RISK_REJECTED = "RISK_REJECTED"
    APPROVED = "APPROVED"
    SUBMITTED = "SUBMITTED"
    ACKNOWLEDGED = "ACKNOWLEDGED"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    CANCEL_REQUESTED = "CANCEL_REQUESTED"
    CANCELLED = "CANCELLED"
    EXPIRED = "EXPIRED"
    FAILED = "FAILED"


class PaperSessionStatus(StrEnum):
    """Lifecycle states for persistent Phase 3 paper trading sessions."""

    CREATED = "CREATED"
    RUNNING = "RUNNING"
    PAUSED = "PAUSED"
    STOPPED = "STOPPED"


TERMINAL_ORDER_STATUSES: frozenset[OrderStatus] = frozenset(
    {
        OrderStatus.RISK_REJECTED,
        OrderStatus.FILLED,
        OrderStatus.CANCELLED,
        OrderStatus.EXPIRED,
        OrderStatus.FAILED,
    }
)


class AccountCategory(StrEnum):
    """Double-entry accounting account classification."""

    ASSET = "ASSET"
    LIABILITY = "LIABILITY"
    EQUITY = "EQUITY"
    INCOME = "INCOME"
    EXPENSE = "EXPENSE"


class EntrySide(StrEnum):
    """Double-entry posting side."""

    DEBIT = "DEBIT"
    CREDIT = "CREDIT"


@dataclass(frozen=True, slots=True)
class InstrumentId:
    """Canonical exchange-qualified financial instrument identifier."""

    symbol: str
    exchange: str
    region: MarketRegion
    asset_class: AssetClass
    currency: str


@dataclass(frozen=True, slots=True)
class InstrumentSpec:
    """Full instrument master specification including tick/lot precision and calendar."""

    instrument_id: InstrumentId
    tick_size: Decimal
    lot_size: Decimal
    calendar_code: str
    timezone: str
    isin: str | None = None
    segment: str = "CASH"
    is_active: bool = True
    base_currency: str | None = None
    quote_currency: str | None = None
    lifecycle_status: str = "ACTIVE"
    underlying_symbol: str | None = None
    expiry_date: date | None = None
    strike_price: Decimal | None = None
    option_type: str | None = None
    delisted_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class MarketBar:
    """Immutable OHLCV market bar normalized across data vendors."""

    instrument: InstrumentId
    timestamp: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal


VALID_RIGHTS_ENTITLEMENT_POLICIES: frozenset[str] = frozenset(
    {"SUBSCRIBE", "SELL_ENTITLEMENT", "EXPIRE", "IGNORE"}
)


def validate_rights_entitlement_policy(
    rights_policy: str | None,
    *,
    sale_price: Decimal | None = None,
    required: bool = False,
) -> tuple[str | None, Decimal | None]:
    """Validate explicit rights-issue entitlement handling without silent defaults."""
    if rights_policy is None:
        if sale_price is not None:
            raise DomainValidationError(
                "rights_entitlement_sale_price cannot be provided without "
                "rights_entitlement_policy='SELL_ENTITLEMENT'."
            )
        if required:
            raise DomainValidationError(
                "RIGHTS corporate action requires an explicit rights_entitlement_policy "
                "('SUBSCRIBE', 'SELL_ENTITLEMENT', 'EXPIRE', or 'IGNORE'); never assumes "
                "automatic entitlement cash realization."
            )
        return None, None

    clean_policy = rights_policy.strip().upper()
    if clean_policy not in VALID_RIGHTS_ENTITLEMENT_POLICIES:
        raise DomainValidationError(
            f"Invalid rights_entitlement_policy {rights_policy!r}; expected one of "
            f"{sorted(VALID_RIGHTS_ENTITLEMENT_POLICIES)}."
        )
    if clean_policy == "SELL_ENTITLEMENT":
        if sale_price is None or sale_price <= ZERO or not sale_price.is_finite():
            raise DomainValidationError(
                "rights_entitlement_policy='SELL_ENTITLEMENT' requires an explicit positive "
                "sale price; theoretical (previous_close - TERP) is never assumed realized."
            )
        return clean_policy, sale_price
    if sale_price is not None:
        raise DomainValidationError(
            f"rights_entitlement_sale_price is valid only for "
            f"rights_entitlement_policy='SELL_ENTITLEMENT', not '{clean_policy}'."
        )
    return clean_policy, None


@dataclass(frozen=True, slots=True)
class PointInTimeCaEvent:
    """Causal corporate-action event for per-bar raw execution and as-of indicator accounting."""

    action_id: str
    ex_date: date
    action_type: Literal["SPLIT", "BONUS", "RIGHTS", "DIVIDEND"]
    price_factor: Decimal
    share_multiplier: Decimal
    cash_per_share: Decimal
    verification_status: str
    methodology: str
    rights_ratio: Decimal | None = None
    subscription_price: Decimal | None = None


@dataclass(frozen=True, slots=True)
class MarketBarMetadata:
    """Provenance, delay, and licensing metadata attached to stored OHLCV bars."""

    timeframe: str
    source: str
    is_delayed: bool
    delay_minutes: int
    license_note: str
    is_adjusted: bool = False


@dataclass(frozen=True, slots=True)
class TradingCalendarSpec:
    """Exchange trading calendar specification in an IANA timezone."""

    code: str
    exchange: str
    timezone: str
    session_open_local: time
    session_close_local: time
    trading_weekdays: tuple[int, ...] = (0, 1, 2, 3, 4)
    version: str = "2026.1"
    coverage_start_date: date | None = None
    coverage_end_date: date | None = None
    verification_status: str = "SAMPLE_DEFAULT"


@dataclass(frozen=True, slots=True)
class MarketCalendarOverride:
    """Maintainable holiday, exceptional closure, or special session override."""

    calendar_code: str
    session_date: date
    name: str
    is_closed: bool
    open_local: time | None = None
    close_local: time | None = None
    version: str = "2026.1"
    override_type: str | None = None


@dataclass(frozen=True, slots=True)
class OrderIntent:
    """Strategy or user output representing desired exposure before risk validation."""

    strategy_id: str
    instrument: InstrumentId
    side: OrderSide
    quantity: Decimal
    order_type: OrderType
    limit_price: Decimal | None = None
    stop_price: Decimal | None = None
    time_in_force: TimeInForce = TimeInForce.DAY
    reason: str = ""
    idempotency_key: str | None = None


@dataclass(frozen=True, slots=True)
class ValidatedOrder:
    """Risk-approved order permitted to reach an execution adapter."""

    intent: OrderIntent
    validation_id: str
    approved_at: datetime
    environment: ExecutionEnvironment


@dataclass(frozen=True, slots=True)
class RiskDecision:
    """Outcome of independent pre-trade risk evaluation."""

    approved: bool
    reason: str
    validated_order: ValidatedOrder | None = None
    rule_results: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class FeeSchedule:
    """Configurable transaction fee, brokerage, and statutory tax estimate schedule."""

    schedule_id: str
    name: str
    region: MarketRegion
    exchange: str
    segment: str
    currency: str
    effective_from: date
    effective_to: date | None
    is_estimate: bool
    commission_bps: Decimal = ZERO
    commission_flat: Decimal = ZERO
    min_commission: Decimal = ZERO
    stt_buy_bps: Decimal = ZERO
    stt_sell_bps: Decimal = ZERO
    exchange_txn_bps: Decimal = ZERO
    sebi_turnover_bps: Decimal = ZERO
    stamp_duty_buy_bps: Decimal = ZERO
    gst_on_charges_bps: Decimal = ZERO
    sec_sell_bps: Decimal = ZERO
    notes: str = ""


@dataclass(frozen=True, slots=True)
class FeeBreakdown:
    """Itemized execution cost components in account/instrument currency."""

    commission: Decimal
    slippage_cost: Decimal
    tax_cost: Decimal
    exchange_fee: Decimal
    other_charges: Decimal
    is_estimate: bool
    schedule_id: str

    @property
    def total_fees_and_taxes(self) -> Decimal:
        """Total non-slippage cash fees and taxes debited at settlement."""
        return self.commission + self.tax_cost + self.exchange_fee + self.other_charges


@dataclass(frozen=True, slots=True)
class ExecutionReceipt:
    """Execution adapter acknowledgment without exposing broker-specific internals."""

    client_order_id: str
    broker_order_id: str | None
    environment: ExecutionEnvironment
    status: str
    submitted_at: datetime


@dataclass(frozen=True, slots=True)
class LedgerPostingLine:
    """Single debit or credit line within a balanced double-entry journal entry."""

    account_code: str
    account_category: AccountCategory
    side: EntrySide
    currency: str
    amount: Decimal
    description: str = ""

    def __post_init__(self) -> None:
        if self.amount <= ZERO:
            raise ValueError("Double-entry posting line amount must be strictly positive.")


@dataclass(frozen=True, slots=True)
class JournalEntry:
    """Immutable balanced double-entry transaction (SUM(debits) == SUM(credits))."""

    reference_type: str
    reference_id: str
    currency: str
    lines: tuple[LedgerPostingLine, ...]
    occurred_at: datetime
    memo: str = ""

    def __post_init__(self) -> None:
        if len(self.lines) < 2:
            raise ValueError("JournalEntry must contain at least two posting lines.")
        debits = ZERO
        credits = ZERO
        for line in self.lines:
            assert_same_currency(self.currency, line.currency, context="JournalEntry")
            if line.side == EntrySide.DEBIT:
                debits += line.amount
            else:
                credits += line.amount
        if debits != credits:
            raise ValueError(
                f"Unbalanced JournalEntry ({self.reference_id}): "
                f"debits={debits} != credits={credits}"
            )


@dataclass(frozen=True, slots=True)
class PortfolioSnapshot:
    """Point-in-time portfolio state used for strategy and risk evaluation."""

    as_of: datetime
    base_currency: str
    cash_balance: Decimal
    equity_value: Decimal
    positions: dict[InstrumentId, Decimal]
    reserved_cash: Decimal = ZERO
    realized_pnl: Decimal = ZERO
    unrealized_pnl: Decimal | None = None
