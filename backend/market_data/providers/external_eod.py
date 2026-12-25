"""Optional free external EOD market data adapters (not suitable for live execution)."""

from collections.abc import Callable
from datetime import date, time
import re
import urllib.request

from backend.core.domain import InstrumentSpec, MarketBarMetadata
from backend.core.exceptions import DependencyUnavailableError, DomainValidationError
from backend.market_data.providers import ProviderIngestionBatch
from backend.market_data.providers.csv_provider import CsvMarketDataProvider

HttpFetcher = Callable[[str, float], str]
_STOOQ_SYMBOL_RE = re.compile(r"^[A-Za-z0-9._-]{1,32}$")


def _default_http_get(url: str, timeout_seconds: float) -> str:
    req = urllib.request.Request(  # noqa: S310
        url,
        headers={"User-Agent": "personal-quant-trading-system/0.1 (research-eod)"},
    )
    with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:  # noqa: S310
        raw_bytes: bytes = resp.read()
        return raw_bytes.decode("utf-8")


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
    ) -> None:
        self._fetcher = fetcher or _default_http_get
        self._timeout = timeout_seconds
        self._csv_parser = CsvMarketDataProvider()

    def fetch_daily_bars(
        self,
        instrument: InstrumentSpec,
        stooq_symbol: str,
        *,
        start_date: date | None = None,
        end_date: date | None = None,
        session_close_local: time = time(16, 0),
    ) -> ProviderIngestionBatch:
        """Fetch free EOD bars from Stooq CSV endpoint and attach explicit delay metadata."""
        clean_sym = stooq_symbol.strip().lower()
        if not _STOOQ_SYMBOL_RE.fullmatch(clean_sym):
            raise DomainValidationError(
                "stooq_symbol may contain only letters, digits, dots, underscores, and hyphens."
            )
        url = f"https://stooq.com/q/d/l/?s={clean_sym}&i=d"
        if start_date and end_date:
            url += f"&d1={start_date:%Y%m%d}&d2={end_date:%Y%m%d}"

        try:
            raw_csv = self._fetcher(url, self._timeout)
        except Exception as exc:
            raise DependencyUnavailableError(
                f"Failed to fetch Stooq EOD feed for '{clean_sym}'."
            ) from exc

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
        )
