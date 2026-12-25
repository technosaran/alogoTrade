"""Dependable offline CSV market data adapter."""

import csv
from datetime import UTC, date, datetime, time
import io
from zoneinfo import ZoneInfo

from backend.core.domain import InstrumentSpec, MarketBar, MarketBarMetadata
from backend.core.exceptions import DomainValidationError
from backend.core.money import MonetaryError, to_decimal
from backend.market_data.providers import ProviderIngestionBatch


def parse_csv_timestamp(raw: str, exchange_timezone: str, close_local: time) -> datetime:
    """Parse an ISO datetime or YYYY-MM-DD date string into timezone-aware UTC."""
    cleaned = raw.strip()
    if not cleaned:
        raise DomainValidationError("CSV bar timestamp cannot be empty.")

    if len(cleaned) == 10 and cleaned[4] == "-" and cleaned[7] == "-":
        parsed_date = date.fromisoformat(cleaned)
        local_dt = datetime.combine(parsed_date, close_local, tzinfo=ZoneInfo(exchange_timezone))
        return local_dt.astimezone(UTC)

    normalized = cleaned.replace("Z", "+00:00")
    parsed_dt = datetime.fromisoformat(normalized)
    if parsed_dt.tzinfo is None:
        parsed_dt = parsed_dt.replace(tzinfo=ZoneInfo(exchange_timezone))
    return parsed_dt.astimezone(UTC)


def validate_ohlcv_bar(bar: MarketBar) -> None:
    """Verify OHLCV financial invariants prior to storage."""
    if bar.timestamp.tzinfo is None:
        raise DomainValidationError("MarketBar timestamp must be timezone-aware.")
    if bar.open <= 0 or bar.high <= 0 or bar.low <= 0 or bar.close <= 0:
        raise DomainValidationError("OHLC prices must be strictly positive.")
    if bar.volume < 0:
        raise DomainValidationError("MarketBar volume cannot be negative.")
    if bar.high < max(bar.open, bar.close) or bar.low > min(bar.open, bar.close):
        raise DomainValidationError(
            f"OHLC invariant violated at {bar.timestamp.isoformat()}: "
            f"O={bar.open} H={bar.high} L={bar.low} C={bar.close}."
        )


class CsvMarketDataProvider:
    """Offline-first CSV parser producing normalized Decimal MarketBar batches."""

    SOURCE_NAME = "local_csv"
    LICENSE_NOTE = "User-supplied local CSV data; offline research/paper baseline only."

    def parse_csv_text(
        self,
        csv_text: str,
        instrument: InstrumentSpec,
        *,
        timeframe: str = "1d",
        session_close_local: time = time(15, 30),
        is_adjusted: bool = False,
        source_label: str | None = None,
    ) -> ProviderIngestionBatch:
        """Parse CSV text with columns timestamp,open,high,low,close,volume."""
        reader = csv.DictReader(io.StringIO(csv_text.strip()))
        if reader.fieldnames is None:
            raise DomainValidationError("CSV payload is empty or missing header row.")

        normalized_headers = {h.strip().lower() for h in reader.fieldnames}
        required = {"timestamp", "open", "high", "low", "close", "volume"}
        missing = required - normalized_headers
        if missing:
            raise DomainValidationError(f"CSV missing required columns: {sorted(missing)}")

        bars: list[MarketBar] = []
        for idx, row in enumerate(reader, start=2):
            if None in row and row[None]:
                raise DomainValidationError(
                    f"Invalid CSV row {idx}: unexpected extra columns {row[None]!r}."
                )
            lowered = {k.strip().lower(): (v or "").strip() for k, v in row.items() if k}
            try:
                ts_utc = parse_csv_timestamp(
                    lowered["timestamp"],
                    instrument.timezone,
                    session_close_local,
                )
                bar = MarketBar(
                    instrument=instrument.instrument_id,
                    timestamp=ts_utc,
                    open=to_decimal(lowered["open"]),
                    high=to_decimal(lowered["high"]),
                    low=to_decimal(lowered["low"]),
                    close=to_decimal(lowered["close"]),
                    volume=to_decimal(lowered["volume"]),
                )
                validate_ohlcv_bar(bar)
            except (ValueError, MonetaryError) as exc:
                raise DomainValidationError(f"Invalid CSV row {idx}: {exc}") from exc
            bars.append(bar)

        bars.sort(key=lambda b: b.timestamp)
        metadata = MarketBarMetadata(
            timeframe=timeframe,
            source=source_label or self.SOURCE_NAME,
            is_delayed=True,
            delay_minutes=0,
            license_note=self.LICENSE_NOTE,
            is_adjusted=is_adjusted,
        )
        return ProviderIngestionBatch(bars=tuple(bars), metadata=metadata)
