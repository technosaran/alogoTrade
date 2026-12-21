"""Market data provider adapters with explicit provenance and licensing metadata."""

from dataclasses import dataclass

from backend.core.domain import MarketBar, MarketBarMetadata


@dataclass(frozen=True, slots=True)
class ProviderIngestionBatch:
    """Normalized market bars paired with source, delay, and licensing metadata."""

    bars: tuple[MarketBar, ...]
    metadata: MarketBarMetadata
