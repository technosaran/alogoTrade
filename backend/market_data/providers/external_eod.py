"""Optional free external EOD market data adapters (not suitable for live execution)."""

from collections.abc import Callable
from datetime import UTC, date, datetime, time
import re
import time as time_mod
import urllib.parse
import urllib.request

from backend.core.domain import InstrumentSpec, MarketBarMetadata
from backend.core.exceptions import DependencyUnavailableError, DomainValidationError
from backend.market_data.providers import (
    MAX_CSV_ROWS,
    MAX_EXTERNAL_BYTES,
    ProviderCapabilities,
    ProviderHealthReport,
    ProviderIngestionBatch,
)
from backend.market_data.providers.csv_provider import CsvMarketDataProvider

HttpFetcher = Callable[[str, float], str]
_STOOQ_SYMBOL_RE = re.compile(r"^[A-Za-z0-9._-]{1,32}$")


def _default_http_get(
    url: str,
    timeout_seconds: float,
    *,
    max_bytes: int = MAX_EXTERNAL_BYTES,
) -> str:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme.lower() != "https":
        raise DomainValidationError("External market data URL must use HTTPS.")
    req = urllib.request.Request(  # noqa: S310
        url,
        headers={"User-Agent": "personal-quant-trading-system/0.1 (research-eod)"},
    )
    with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:  # noqa: S310
        raw_bytes: bytes = resp.read(max_bytes + 1)
        if len(raw_bytes) > max_bytes:
            raise DomainValidationError(
                f"External market data payload exceeds {max_bytes} byte limit."
            )
        try:
            return raw_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise DomainValidationError("External market data payload is not valid UTF-8.") from exc


class StooqEodProvider:
    """Optional free Stooq daily CSV adapter (requires internet; EOD delayed only)."""

    SOURCE_NAME = "stooq_eod"
    LICENSE_NOTE = (
        "Stooq free historical EOD CSV feed. Delayed/EOD only; no SLA; "
        "not suitable for live execution."
    )

    def __init__(
        self,
        *,
        fetcher: HttpFetcher | None = None,
        timeout_seconds: float = 10.0,
        max_retries: int = 2,
        retry_backoff_seconds: float = 0.05,
        max_bytes: int = MAX_EXTERNAL_BYTES,
        max_rows: int = MAX_CSV_ROWS,
    ) -> None:
        self._fetcher = fetcher or _default_http_get
        self._timeout = timeout_seconds
        self._max_retries = max(0, max_retries)
        self._retry_backoff_seconds = max(0.0, retry_backoff_seconds)
        self._max_bytes = max_bytes
        self._max_rows = max_rows
        self._csv_parser = CsvMarketDataProvider()

    def get_capabilities(self) -> ProviderCapabilities:
        """Declare Stooq capabilities, unsupported regions/timeframes, and retry limits."""
        return ProviderCapabilities(
            provider_name=self.SOURCE_NAME,
            display_name="Stooq Free Historical EOD",
            provider_type="EXTERNAL_FREE_EOD",
            supported_regions=("GLOBAL", "INDIA"),
            supported_exchanges=("NASDAQ", "NYSE", "LSE", "FX", "NSE"),
            supported_asset_classes=("EQUITY", "ETF", "FX"),
            supported_timeframes=("1d",),
            supported_formats=("stooq_csv",),
            is_delayed=True,
            default_delay_minutes=1440,
            requires_network=True,
            requires_api_key=False,
            license_summary=self.LICENSE_NOTE,
            limitations=(
                "Daily (1d) end-of-day bars only (>= 1440 minute delay); no SLA.",
                "NSE coverage on Stooq is partial/inconsistent; explicit mapping recommended.",
                "Ineligible for fresh intraday execution unless explicitly permitted.",
            ),
        )

    def check_health(self, *, probe_network: bool = False) -> ProviderHealthReport:
        """Check Stooq provider status; never issues external requests unless probe_network=True."""
        now_utc = datetime.now(UTC)
        if not probe_network:
            return ProviderHealthReport(
                provider_name=self.SOURCE_NAME,
                status="HEALTHY",
                is_available=True,
                checked_at=now_utc,
                latency_ms=None,
                message="Stooq adapter configured (passive check; network probe not requested).",
                details={
                    "max_retries": self._max_retries,
                    "timeout_seconds": self._timeout,
                    "max_bytes": self._max_bytes,
                },
            )

        started = time_mod.monotonic()
        probe_url = "https://stooq.com/q/d/l/?s=spy.us&i=d"
        try:
            payload = self._fetcher(probe_url, self._timeout)
            elapsed_ms = int((time_mod.monotonic() - started) * 1000)
            has_header = "Date,Open,High,Low,Close" in payload
            return ProviderHealthReport(
                provider_name=self.SOURCE_NAME,
                status="HEALTHY" if has_header else "DEGRADED",
                is_available=has_header,
                checked_at=datetime.now(UTC),
                latency_ms=elapsed_ms,
                message=(
                    "Stooq HTTPS probe succeeded."
                    if has_header
                    else "Stooq endpoint returned unexpected payload format."
                ),
                details={"probe_symbol": "spy.us"},
            )
        except Exception as exc:
            elapsed_ms = int((time_mod.monotonic() - started) * 1000)
            return ProviderHealthReport(
                provider_name=self.SOURCE_NAME,
                status="UNAVAILABLE",
                is_available=False,
                checked_at=datetime.now(UTC),
                latency_ms=elapsed_ms,
                message=f"Stooq probe failed: {type(exc).__name__}.",
                details={"probe_symbol": "spy.us"},
            )

    def fetch_daily_bars(
        self,
        instrument: InstrumentSpec,
        stooq_symbol: str,
        *,
        start_date: date | None = None,
        end_date: date | None = None,
        session_close_local: time = time(16, 0),
    ) -> ProviderIngestionBatch:
        """Fetch free EOD bars from Stooq CSV endpoint with bounded retries and size limits."""
        clean_sym = stooq_symbol.strip().lower()
        if not _STOOQ_SYMBOL_RE.fullmatch(clean_sym):
            raise DomainValidationError(
                "stooq_symbol may contain only letters, digits, dots, underscores, and hyphens."
            )
        url = f"https://stooq.com/q/d/l/?s={clean_sym}&i=d"
        if start_date and end_date:
            url += f"&d1={start_date:%Y%m%d}&d2={end_date:%Y%m%d}"

        raw_csv = self._fetch_with_retries(url=url, clean_sym=clean_sym)

        normalized_csv = raw_csv.replace(
            "Date,Open,High,Low,Close,Volume", "timestamp,open,high,low,close,volume"
        )
        parsed = self._csv_parser.parse_csv_text(
            normalized_csv,
            instrument,
            timeframe="1d",
            session_close_local=session_close_local,
            is_adjusted=False,
            source_label=self.SOURCE_NAME,
            is_delayed=True,
            delay_minutes=1440,
            license_note=self.LICENSE_NOTE,
            source_symbol=clean_sym,
            max_bytes=self._max_bytes,
            max_rows=self._max_rows,
        )
        return ProviderIngestionBatch(
            bars=parsed.bars,
            metadata=MarketBarMetadata(
                timeframe="1d",
                source=self.SOURCE_NAME,
                is_delayed=True,
                delay_minutes=1440,
                license_note=self.LICENSE_NOTE,
                is_adjusted=False,
            ),
            raw_timestamps=parsed.raw_timestamps,
            raw_payload_checksum_sha256=parsed.raw_payload_checksum_sha256,
            source_symbol=clean_sym,
            source_url=url,
            data_format="stooq_csv",
            verification_status="UNVERIFIED",
        )

    def _fetch_with_retries(self, *, url: str, clean_sym: str) -> str:
        """Execute bounded retry/backoff only on transient external fetch failures."""
        last_exc: Exception | None = None
        for attempt in range(self._max_retries + 1):
            try:
                return self._fetcher(url, self._timeout)
            except DomainValidationError:
                raise
            except Exception as exc:
                last_exc = exc
                if attempt < self._max_retries and self._retry_backoff_seconds > 0:
                    time_mod.sleep(self._retry_backoff_seconds * (2**attempt))
        raise DependencyUnavailableError(
            f"Failed to fetch Stooq EOD feed for '{clean_sym}' after "
            f"{self._max_retries + 1} attempt(s)."
        ) from last_exc
