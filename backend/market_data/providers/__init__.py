"""Market data provider contracts, registry, capabilities, and input security helpers."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import hashlib
from typing import Any, Protocol, runtime_checkable

from backend.core.domain import InstrumentSpec, MarketBar, MarketBarMetadata
from backend.core.exceptions import DomainValidationError

MAX_CSV_BYTES: int = 5_000_000
MAX_CSV_ROWS: int = 100_000
MAX_EXTERNAL_BYTES: int = 5_000_000

_FORMULA_PREFIXES: tuple[str, ...] = ("=", "+", "-", "@", "\t", "\r")


def enforce_csv_limits(
    csv_text: str,
    *,
    max_bytes: int = MAX_CSV_BYTES,
    max_rows: int = MAX_CSV_ROWS,
) -> str:
    """Validate bounded byte size and line count for uploaded or fetched CSV payloads."""
    if not isinstance(csv_text, str):
        raise DomainValidationError("CSV payload must be UTF-8 text.")
    cleaned = csv_text.lstrip("\ufeff")
    raw_bytes = len(cleaned.encode("utf-8"))
    if raw_bytes == 0:
        raise DomainValidationError("CSV payload cannot be empty.")
    if raw_bytes > max_bytes:
        raise DomainValidationError(
            f"CSV payload exceeds maximum allowed size ({raw_bytes} > {max_bytes} bytes)."
        )
    non_empty_lines = [line for line in cleaned.splitlines() if line.strip()]
    if not non_empty_lines:
        raise DomainValidationError("CSV payload cannot be empty.")
    # Exclude single header row when counting data rows against max_rows
    data_rows = max(0, len(non_empty_lines) - 1)
    if data_rows > max_rows:
        raise DomainValidationError(
            f"CSV payload exceeds maximum allowed row count ({data_rows} > {max_rows})."
        )
    return cleaned


def compute_payload_checksum(payload_text: str) -> str:
    """Return deterministic SHA-256 hex digest of normalized UTF-8 payload text."""
    return hashlib.sha256(payload_text.encode("utf-8")).hexdigest()


def sanitize_csv_cell(value: str, *, allow_signed_number: bool = False) -> str:
    """Neutralize CSV formula-injection payloads before persisting or exporting metadata."""
    text_val = value.replace("\x00", "").strip()
    if not text_val:
        return text_val
    if allow_signed_number and text_val[0] in ("+", "-"):
        try:
            float(text_val)
            return text_val
        except ValueError:
            pass
    if text_val[0] in _FORMULA_PREFIXES:
        return "'" + text_val
    return text_val


@dataclass(frozen=True, slots=True)
class ProviderIngestionBatch:
    """Normalized market bars paired with source, delay, and licensing metadata."""

    bars: tuple[MarketBar, ...]
    metadata: MarketBarMetadata
    raw_timestamps: tuple[str, ...] = ()
    raw_payload_checksum_sha256: str | None = None
    source_symbol: str | None = None
    source_url: str | None = None
    data_format: str = "csv"
    verification_status: str = "UNVERIFIED"


@dataclass(frozen=True, slots=True)
class ProviderCapabilities:
    """Declarative capability, provenance, delay, and limitation specification."""

    provider_name: str
    display_name: str
    provider_type: str
    supported_regions: tuple[str, ...]
    supported_exchanges: tuple[str, ...]
    supported_asset_classes: tuple[str, ...]
    supported_timeframes: tuple[str, ...]
    supported_formats: tuple[str, ...]
    is_delayed: bool
    default_delay_minutes: int
    requires_network: bool
    requires_api_key: bool
    license_summary: str
    limitations: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ProviderHealthReport:
    """Point-in-time provider health and compatibility diagnostic."""

    provider_name: str
    status: str
    is_available: bool
    checked_at: datetime
    latency_ms: int | None
    message: str
    details: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class MarketDataProviderContract(Protocol):
    """Unified provider interface supporting pluggable zero-cost market data feeds."""

    SOURCE_NAME: str

    def get_capabilities(self) -> ProviderCapabilities:
        """Return explicit provider capabilities, delay policy, and limitations."""
        ...

    def check_health(self, *, probe_network: bool = False) -> ProviderHealthReport:
        """Return provider availability without issuing unprompted external calls."""
        ...


def is_provider_compatible(
    capabilities: ProviderCapabilities,
    instrument: InstrumentSpec,
    timeframe: str,
) -> tuple[bool, str | None]:
    """Check whether a provider supports the given instrument region/exchange/timeframe."""
    if str(instrument.instrument_id.region) not in capabilities.supported_regions:
        return (
            False,
            f"Provider {capabilities.provider_name!r} does not support region "
            f"{instrument.instrument_id.region!r}.",
        )
    if (
        "*" not in capabilities.supported_exchanges
        and instrument.instrument_id.exchange not in capabilities.supported_exchanges
    ):
        return (
            False,
            f"Provider {capabilities.provider_name!r} does not support exchange "
            f"{instrument.instrument_id.exchange!r}.",
        )
    if str(instrument.instrument_id.asset_class) not in capabilities.supported_asset_classes:
        return (
            False,
            f"Provider {capabilities.provider_name!r} does not support asset class "
            f"{instrument.instrument_id.asset_class!r}.",
        )
    if timeframe not in capabilities.supported_timeframes:
        return (
            False,
            f"Provider {capabilities.provider_name!r} does not support timeframe {timeframe!r}.",
        )
    return True, None


class ProviderRegistry:
    """In-memory registry of built-in zero-cost market data providers."""

    def __init__(self, providers: dict[str, MarketDataProviderContract] | None = None) -> None:
        self._providers: dict[str, MarketDataProviderContract] = dict(providers or {})

    def register(self, provider: MarketDataProviderContract) -> None:
        """Register or replace a provider adapter by its SOURCE_NAME."""
        self._providers[provider.SOURCE_NAME] = provider

    def get(self, provider_name: str) -> MarketDataProviderContract:
        """Look up a registered provider by exact name."""
        key = provider_name.strip()
        if key not in self._providers:
            raise DomainValidationError(f"Unknown market data provider: {provider_name!r}.")
        return self._providers[key]

    def list_capabilities(self) -> list[ProviderCapabilities]:
        """Return deterministic capability declarations for all registered providers."""
        return [self._providers[k].get_capabilities() for k in sorted(self._providers)]

    def check_all_health(self, *, probe_network: bool = False) -> list[ProviderHealthReport]:
        """Evaluate health reports across all registered providers."""
        return [
            self._providers[k].check_health(probe_network=probe_network)
            for k in sorted(self._providers)
        ]


def build_default_provider_registry() -> ProviderRegistry:
    """Build registry containing all built-in Phase 8 zero-cost providers."""
    from backend.market_data.providers.csv_provider import (
        CsvMarketDataProvider,
        NseBhavcopyCsvAdapter,
    )
    from backend.market_data.providers.external_eod import StooqEodProvider

    reg = ProviderRegistry()
    reg.register(CsvMarketDataProvider())
    reg.register(NseBhavcopyCsvAdapter())
    reg.register(StooqEodProvider())
    return reg
