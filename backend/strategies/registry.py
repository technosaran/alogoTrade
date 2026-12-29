"""Explicit allowlisted StrategyRegistry (never evaluates arbitrary code strings)."""

from typing import Any

from backend.core.exceptions import ResourceNotFoundError
from backend.strategies.base import BaseResearchStrategy, StrategyMetadata
from backend.strategies.library import (
    BollingerMeanReversionStrategy,
    CustomDslStrategy,
    EmaCrossoverStrategy,
    MacdCrossoverStrategy,
    RsiThresholdStrategy,
    SmaCrossoverStrategy,
    TrendMomentumPullbackStrategy,
)


class StrategyRegistry:
    """Thread-safe registry of approved deterministic Phase 2 research strategies."""

    _STRATEGIES: dict[str, type[BaseResearchStrategy]] = {
        SmaCrossoverStrategy.METADATA.strategy_id: SmaCrossoverStrategy,
        EmaCrossoverStrategy.METADATA.strategy_id: EmaCrossoverStrategy,
        RsiThresholdStrategy.METADATA.strategy_id: RsiThresholdStrategy,
        BollingerMeanReversionStrategy.METADATA.strategy_id: BollingerMeanReversionStrategy,
        MacdCrossoverStrategy.METADATA.strategy_id: MacdCrossoverStrategy,
        TrendMomentumPullbackStrategy.METADATA.strategy_id: TrendMomentumPullbackStrategy,
        CustomDslStrategy.METADATA.strategy_id: CustomDslStrategy,
    }

    @classmethod
    def list_metadata(cls) -> list[StrategyMetadata]:
        """Return metadata for every registered research strategy in sorted order."""
        return [cls._STRATEGIES[key].METADATA for key in sorted(cls._STRATEGIES)]

    @classmethod
    def get_metadata(cls, strategy_id: str) -> StrategyMetadata:
        """Return strategy metadata or raise ResourceNotFoundError."""
        strategy_cls = cls._STRATEGIES.get(strategy_id.strip().lower())
        if strategy_cls is None:
            raise ResourceNotFoundError(f"Strategy '{strategy_id}' is not registered.")
        return strategy_cls.METADATA

    @classmethod
    def create(
        cls,
        strategy_id: str,
        params: dict[str, Any] | None = None,
    ) -> BaseResearchStrategy:
        """Instantiate and validate an allowlisted strategy without eval/exec."""
        strategy_cls = cls._STRATEGIES.get(strategy_id.strip().lower())
        if strategy_cls is None:
            raise ResourceNotFoundError(f"Strategy '{strategy_id}' is not registered.")
        return strategy_cls(params=params)
