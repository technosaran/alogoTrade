"""Historical backtesting engine and analytics boundary (Phase 2)."""

from backend.backtesting.engine import (
    ENGINE_VERSION,
    BacktestComparisonReport,
    BacktestingEngine,
    BacktestRiskConfig,
)
from backend.backtesting.metrics import ClosedTradeRecord, EquityBarRecord, compute_backtest_metrics
from backend.core.interfaces import BacktestEngine

__all__ = [
    "BacktestComparisonReport",
    "BacktestEngine",
    "BacktestRiskConfig",
    "BacktestingEngine",
    "ClosedTradeRecord",
    "ENGINE_VERSION",
    "EquityBarRecord",
    "compute_backtest_metrics",
]
