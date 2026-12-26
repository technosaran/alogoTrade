"""Offline CSV and NSE Bhavcopy CSV market data normalization adapters."""

import csv
from datetime import UTC, date, datetime, time
import io
from zoneinfo import ZoneInfo

from backend.core.domain import InstrumentSpec, MarketBar, MarketBarMetadata
from backend.core.exceptions import DomainValidationError
from backend.core.money import MonetaryError, to_decimal
from backend.market_data.providers import (
    MAX_CSV_BYTES,
    MAX_CSV_ROWS,
    ProviderCapabilities,
    ProviderHealthReport,
    ProviderIngestionBatch,
    compute_payload_checksum,
    enforce_csv_limits,
)

_DEFAULT_BHAVCOPY_SERIES: frozenset[str] = frozenset({"EQ", "BE", "SM", "ST", "BZ"})


def parse_csv_timestamp(raw: str, exchange_timezone: str, close_local: time) -> datetime:
    """Parse an ISO datetime, YYYY-MM-DD, or NSE DD-MMM-YYYY string into timezone-aware UTC."""
    cleaned = raw.strip()
    if not cleaned:
        raise DomainValidationError("CSV bar timestamp cannot be empty.")

    if len(cleaned) == 10 and cleaned[4] == "-" and cleaned[7] == "-":
        parsed_date = date.fromisoformat(cleaned)
        local_dt = datetime.combine(parsed_date, close_local, tzinfo=ZoneInfo(exchange_timezone))
        return local_dt.astimezone(UTC)

    for fmt in ("%d-%b-%Y", "%d-%B-%Y", "%Y%m%d", "%d/%m/%Y"):
        try:
            parsed_date = datetime.strptime(cleaned, fmt).date()
            local_dt = datetime.combine(
                parsed_date, close_local, tzinfo=ZoneInfo(exchange_timezone)
            )
            return local_dt.astimezone(UTC)
        except ValueError:
            continue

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

    def get_capabilities(self) -> ProviderCapabilities:
        """Declare local CSV ingestion capabilities and explicit provenance limits."""
        return ProviderCapabilities(
            provider_name=self.SOURCE_NAME,
            display_name="Local CSV Import",
            provider_type="LOCAL_FILE",
            supported_regions=("INDIA", "GLOBAL"),
            supported_exchanges=("*",),
            supported_asset_classes=("EQUITY", "ETF", "FUTURES", "OPTIONS", "FX"),
            supported_timeframes=("1m", "5m", "15m", "1h", "1d"),
            supported_formats=("csv",),
            is_delayed=True,
            default_delay_minutes=0,
            requires_network=False,
            requires_api_key=False,
            license_summary=self.LICENSE_NOTE,
            limitations=(
                "Manual/offline CSV supply only; operator is responsible for upstream accuracy.",
                "Payloads capped at 5 MB and 100,000 rows per batch.",
                "Bars remain UNVERIFIED unless independently reconciled.",
            ),
        )

    def check_health(self, *, probe_network: bool = False) -> ProviderHealthReport:
        """Local CSV parser requires no network and is always ready."""
        _ = probe_network
        return ProviderHealthReport(
            provider_name=self.SOURCE_NAME,
            status="HEALTHY",
            is_available=True,
            checked_at=datetime.now(UTC),
            latency_ms=0,
            message="Offline CSV parser ready.",
            details={"max_csv_bytes": MAX_CSV_BYTES, "max_csv_rows": MAX_CSV_ROWS},
        )

    def parse_csv_text(
        self,
        csv_text: str,
        instrument: InstrumentSpec,
        *,
        timeframe: str = "1d",
        session_close_local: time = time(15, 30),
        is_adjusted: bool = False,
        source_label: str | None = None,
        is_delayed: bool = True,
        delay_minutes: int = 0,
        license_note: str | None = None,
        source_symbol: str | None = None,
        max_bytes: int = MAX_CSV_BYTES,
        max_rows: int = MAX_CSV_ROWS,
    ) -> ProviderIngestionBatch:
        """Parse CSV text with columns timestamp,open,high,low,close,volume."""
        cleaned_csv = enforce_csv_limits(csv_text, max_bytes=max_bytes, max_rows=max_rows)
        payload_checksum = compute_payload_checksum(cleaned_csv)

        reader = csv.DictReader(io.StringIO(cleaned_csv.strip()))
        if reader.fieldnames is None:
            raise DomainValidationError("CSV payload is empty or missing header row.")

        normalized_headers = {h.strip().lower() for h in reader.fieldnames if h is not None}
        required = {"timestamp", "open", "high", "low", "close", "volume"}
        missing = required - normalized_headers
        if missing:
            raise DomainValidationError(f"CSV missing required columns: {sorted(missing)}")

        parsed_rows: list[tuple[MarketBar, str]] = []
        for idx, row in enumerate(reader, start=2):
            if None in row and row[None]:
                raise DomainValidationError(
                    f"Invalid CSV row {idx}: unexpected extra columns {row[None]!r}."
                )
            lowered = {k.strip().lower(): (v or "").strip() for k, v in row.items() if k}
            raw_ts = lowered["timestamp"]
            try:
                ts_utc = parse_csv_timestamp(
                    raw_ts,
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
            parsed_rows.append((bar, raw_ts))

        if not parsed_rows:
            raise DomainValidationError("CSV payload contains no data rows.")

        parsed_rows.sort(key=lambda pair: pair[0].timestamp)
        metadata = MarketBarMetadata(
            timeframe=timeframe,
            source=source_label or self.SOURCE_NAME,
            is_delayed=is_delayed,
            delay_minutes=delay_minutes,
            license_note=license_note or self.LICENSE_NOTE,
            is_adjusted=is_adjusted,
        )
        return ProviderIngestionBatch(
            bars=tuple(pair[0] for pair in parsed_rows),
            metadata=metadata,
            raw_timestamps=tuple(pair[1] for pair in parsed_rows),
            raw_payload_checksum_sha256=payload_checksum,
            source_symbol=source_symbol or instrument.instrument_id.symbol,
            data_format="csv",
            verification_status="UNVERIFIED",
        )


class NseBhavcopyCsvAdapter:
    """Normalizes official user-downloaded NSE Equity Bhavcopy CSVs (classic & UDiFF formats)."""

    SOURCE_NAME = "nse_bhavcopy_csv"
    LICENSE_NOTE = (
        "User-imported NSE Equity Bhavcopy EOD CSV. Delayed EOD data only; "
        "subject to NSE website terms; offline research/paper use only."
    )

    def get_capabilities(self) -> ProviderCapabilities:
        """Declare NSE Bhavcopy adapter capabilities and EOD delay constraints."""
        return ProviderCapabilities(
            provider_name=self.SOURCE_NAME,
            display_name="NSE Bhavcopy CSV Adapter",
            provider_type="LOCAL_FILE",
            supported_regions=("INDIA",),
            supported_exchanges=("NSE",),
            supported_asset_classes=("EQUITY", "ETF"),
            supported_timeframes=("1d",),
            supported_formats=("nse_bhavcopy", "csv"),
            is_delayed=True,
            default_delay_minutes=1440,
            requires_network=False,
            requires_api_key=False,
            license_summary=self.LICENSE_NOTE,
            limitations=(
                "Daily (1d) EOD Bhavcopy bars only; ineligible for fresh intraday execution.",
                "Supports classic (SYMBOL/TIMESTAMP/TOTTRDQTY) and UDiFF (TckrSymb/TradDt) CSVs.",
                "Requires exact canonical NSE symbol match; never fabricates missing sessions.",
            ),
        )

    def check_health(self, *, probe_network: bool = False) -> ProviderHealthReport:
        """Offline NSE Bhavcopy normalizer is always ready without scraping."""
        _ = probe_network
        return ProviderHealthReport(
            provider_name=self.SOURCE_NAME,
            status="HEALTHY",
            is_available=True,
            checked_at=datetime.now(UTC),
            latency_ms=0,
            message="NSE Bhavcopy CSV adapter ready.",
            details={"supported_formats": ["classic_bhavcopy", "udiff_bhavcopy"]},
        )

    def parse_bhavcopy_csv(
        self,
        csv_text: str,
        instrument: InstrumentSpec,
        *,
        allowed_series: frozenset[str] = _DEFAULT_BHAVCOPY_SERIES,
        session_close_local: time = time(15, 30),
        is_adjusted: bool = False,
        max_bytes: int = MAX_CSV_BYTES,
        max_rows: int = MAX_CSV_ROWS,
    ) -> ProviderIngestionBatch:
        """Extract and normalize bars for a specific NSE instrument from a Bhavcopy CSV."""
        if instrument.instrument_id.exchange != "NSE":
            raise DomainValidationError(
                "NSE Bhavcopy CSV adapter only supports NSE instruments "
                f"(got {instrument.instrument_id.exchange!r})."
            )

        cleaned_csv = enforce_csv_limits(csv_text, max_bytes=max_bytes, max_rows=max_rows)
        payload_checksum = compute_payload_checksum(cleaned_csv)

        reader = csv.DictReader(io.StringIO(cleaned_csv.strip()))
        if reader.fieldnames is None:
            raise DomainValidationError("Bhavcopy CSV payload is empty or missing header row.")

        headers = {h.strip().upper() for h in reader.fieldnames if h is not None}
        classic_cols = {"SYMBOL", "OPEN", "HIGH", "LOW", "CLOSE", "TOTTRDQTY", "TIMESTAMP"}
        udiff_cols = {
            "TCKRSYMB",
            "OPNPRIC",
            "HGHPRIC",
            "LWPRIC",
            "CLSPRIC",
            "TTLTRADGVOL",
            "TRADDT",
        }
        if classic_cols.issubset(headers):
            col_map = {
                "symbol": "SYMBOL",
                "series": "SERIES",
                "open": "OPEN",
                "high": "HIGH",
                "low": "LOW",
                "close": "CLOSE",
                "volume": "TOTTRDQTY",
                "ts": "TIMESTAMP",
            }
        elif udiff_cols.issubset(headers):
            col_map = {
                "symbol": "TCKRSYMB",
                "series": "SCTYSRS",
                "open": "OPNPRIC",
                "high": "HGHPRIC",
                "low": "LWPRIC",
                "close": "CLSPRIC",
                "volume": "TTLTRADGVOL",
                "ts": "TRADDT",
            }
        else:
            raise DomainValidationError(
                "Unrecognized NSE Bhavcopy CSV header schema. Expected classic Bhavcopy "
                "or UDiFF columns."
            )

        target_symbol = instrument.instrument_id.symbol.strip().upper()
        parsed_rows: list[tuple[MarketBar, str]] = []
        for idx, row in enumerate(reader, start=2):
            if None in row and row[None]:
                raise DomainValidationError(
                    f"Invalid Bhavcopy row {idx}: unexpected extra columns {row[None]!r}."
                )
            upper_row = {k.strip().upper(): (v or "").strip() for k, v in row.items() if k}
            row_sym = upper_row.get(col_map["symbol"], "").upper()
            if row_sym != target_symbol:
                continue
            series_val = upper_row.get(col_map["series"], "").upper()
            if series_val and series_val not in allowed_series:
                continue
            raw_ts = upper_row[col_map["ts"]]
            try:
                ts_utc = parse_csv_timestamp(
                    raw_ts,
                    instrument.timezone,
                    session_close_local,
                )
                bar = MarketBar(
                    instrument=instrument.instrument_id,
                    timestamp=ts_utc,
                    open=to_decimal(upper_row[col_map["open"]]),
                    high=to_decimal(upper_row[col_map["high"]]),
                    low=to_decimal(upper_row[col_map["low"]]),
                    close=to_decimal(upper_row[col_map["close"]]),
                    volume=to_decimal(upper_row[col_map["volume"]]),
                )
                validate_ohlcv_bar(bar)
            except (ValueError, MonetaryError) as exc:
                raise DomainValidationError(f"Invalid Bhavcopy row {idx}: {exc}") from exc
            parsed_rows.append((bar, raw_ts))

        if not parsed_rows:
            raise DomainValidationError(
                f"Bhavcopy CSV contained no matching rows for NSE symbol {target_symbol!r}."
            )

        parsed_rows.sort(key=lambda pair: pair[0].timestamp)
        metadata = MarketBarMetadata(
            timeframe="1d",
            source=self.SOURCE_NAME,
            is_delayed=True,
            delay_minutes=1440,
            license_note=self.LICENSE_NOTE,
            is_adjusted=is_adjusted,
        )
        return ProviderIngestionBatch(
            bars=tuple(pair[0] for pair in parsed_rows),
            metadata=metadata,
            raw_timestamps=tuple(pair[1] for pair in parsed_rows),
            raw_payload_checksum_sha256=payload_checksum,
            source_symbol=target_symbol,
            data_format="nse_bhavcopy",
            verification_status="UNVERIFIED",
        )
