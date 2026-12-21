"""Market data ingestion and normalization boundary (Phase 1+ implementation)."""

from backend.core.domain import MarketBar
from backend.core.interfaces import MarketDataProvider

__all__ = ["MarketBar", "MarketDataProvider"]
