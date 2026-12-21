"""Dependency-inversion interfaces defining strict boundaries between subsystems."""

from collections.abc import Sequence
from datetime import datetime
from typing import Protocol, runtime_checkable

from backend.core.domain import (
    ExecutionReceipt,
    InstrumentId,
    MarketBar,
    OrderIntent,
    PortfolioSnapshot,
    RiskDecision,
    ValidatedOrder,
)


@runtime_checkable
class MarketDataProvider(Protocol):
    """Contract for normalized historical and live market data retrieval."""

    def fetch_bars(
        self,
        instrument: InstrumentId,
        start: datetime,
        end: datetime,
        timeframe: str,
    ) -> Sequence[MarketBar]:
        """Fetch normalized OHLCV bars for an instrument and time window."""
        ...


@runtime_checkable
class Strategy(Protocol):
    """Contract for trading strategies; strategies emit OrderIntent and never touch brokers."""

    @property
    def strategy_id(self) -> str:
        """Unique identifier for this strategy instance."""
        ...

    def generate_intents(
        self,
        bars: Sequence[MarketBar],
        portfolio: PortfolioSnapshot,
    ) -> Sequence[OrderIntent]:
        """Produce order intents from market data and current portfolio state."""
        ...


@runtime_checkable
class RiskValidator(Protocol):
    """Independent pre-trade risk gate that every order must pass prior to execution."""

    def validate(
        self,
        intent: OrderIntent,
        portfolio: PortfolioSnapshot,
    ) -> RiskDecision:
        """Evaluate an order intent against risk limits and return a RiskDecision."""
        ...


@runtime_checkable
class ExecutionAdapter(Protocol):
    """Broker-agnostic execution port supporting paper and live implementations."""

    def submit_order(self, order: ValidatedOrder) -> ExecutionReceipt:
        """Submit a risk-validated order to the target execution venue."""
        ...


@runtime_checkable
class PortfolioLedger(Protocol):
    """Contract for portfolio accounting and position state tracking."""

    def current_snapshot(self) -> PortfolioSnapshot:
        """Return the latest reconciled portfolio snapshot."""
        ...


@runtime_checkable
class BacktestEngine(Protocol):
    """Contract for historical strategy simulation over normalized market bars."""

    def run(
        self,
        strategy: Strategy,
        bars: Sequence[MarketBar],
    ) -> PortfolioSnapshot:
        """Simulate strategy execution and return terminal portfolio state."""
        ...


@runtime_checkable
class NotificationChannel(Protocol):
    """Contract for operational alerts and execution notifications."""

    def send(self, subject: str, body: str, severity: str = "INFO") -> None:
        """Dispatch an operational notification."""
        ...
