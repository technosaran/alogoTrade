"""Trading strategy boundary; strategies emit signals/intents and never touch brokers."""

from backend.core.domain import OrderIntent
from backend.core.interfaces import Strategy
from backend.strategies.base import (
    BaseResearchStrategy,
    StrategyContext,
    StrategyMetadata,
    StrategyParameterSpec,
    StrategySignalDecision,
)
from backend.strategies.library import (
    BollingerMeanReversionStrategy,
    EmaCrossoverStrategy,
    MacdCrossoverStrategy,
    RsiThresholdStrategy,
    SmaCrossoverStrategy,
)
from backend.strategies.registry import StrategyRegistry

__all__ = [
    "BaseResearchStrategy",
    "BollingerMeanReversionStrategy",
    "EmaCrossoverStrategy",
    "MacdCrossoverStrategy",
    "OrderIntent",
    "RsiThresholdStrategy",
    "SmaCrossoverStrategy",
    "Strategy",
    "StrategyContext",
    "StrategyMetadata",
    "StrategyParameterSpec",
    "StrategyRegistry",
    "StrategySignalDecision",
]
