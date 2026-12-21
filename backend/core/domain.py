"""Core trading domain types shared across architectural boundaries."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum


class MarketRegion(StrEnum):
    """Supported market jurisdictions for future market data and execution."""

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


@dataclass(frozen=True, slots=True)
class InstrumentId:
    """Canonical exchange-qualified financial instrument identifier."""

    symbol: str
    exchange: str
    region: MarketRegion
    asset_class: AssetClass
    currency: str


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


@dataclass(frozen=True, slots=True)
class OrderIntent:
    """Strategy output representing desired exposure before risk validation."""

    strategy_id: str
    instrument: InstrumentId
    side: OrderSide
    quantity: Decimal
    order_type: OrderType
    limit_price: Decimal | None = None
    time_in_force: TimeInForce = TimeInForce.DAY
    reason: str = ""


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


@dataclass(frozen=True, slots=True)
class ExecutionReceipt:
    """Execution adapter acknowledgment without exposing broker-specific internals."""

    client_order_id: str
    broker_order_id: str | None
    environment: ExecutionEnvironment
    status: str
    submitted_at: datetime


@dataclass(frozen=True, slots=True)
class PortfolioSnapshot:
    """Point-in-time portfolio state used for strategy and risk evaluation."""

    as_of: datetime
    base_currency: str
    cash_balance: Decimal
    equity_value: Decimal
    positions: dict[InstrumentId, Decimal]
