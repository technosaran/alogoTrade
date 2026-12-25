"""Versioned historical OHLCV dataset ingestion, validation reports, and gap detection."""

import csv
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
import hashlib
import io
import uuid
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend.core.domain import MarketBar
from backend.core.exceptions import ConflictError, DomainValidationError, ResourceNotFoundError
from backend.core.money import ZERO, MonetaryError, format_decimal, to_decimal
from backend.market_data.calendars import MarketCalendarService
from backend.market_data.ingestion import SUPPORTED_BAR_TIMEFRAMES
from backend.market_data.instruments import InstrumentService
from backend.market_data.providers.csv_provider import parse_csv_timestamp, validate_ohlcv_bar
from backend.storage.models.calendars import CalendarOverrideModel, TradingCalendarModel
from backend.storage.models.instruments import InstrumentModel
from backend.storage.models.research import HistoricalDatasetBarModel, HistoricalDatasetModel

_INTRADAY_MINUTES: dict[str, int] = {
    "1m": 1,
    "5m": 5,
    "15m": 15,
    "1h": 60,
}

DATASET_QUALITY_STATUSES: frozenset[str] = frozenset(
    {
        "VALID",
        "PARTIAL_REJECTED",
        "INCOMPLETE_GAPS",
        "INSUFFICIENT_COVERAGE",
        "INVALID_TIMESTAMPS",
        "REJECTED",
    }
)


@dataclass(frozen=True, slots=True)
class DatasetImportResult:
    """Persisted historical dataset version plus structured validation summary."""

    dataset: HistoricalDatasetModel
    accepted_count: int
    rejected_count: int
    duplicate_count: int
    missing_bars_count: int


class HistoricalDatasetService:
    """Manages immutable versioned historical datasets for research and backtesting."""

    def __init__(
        self,
        instrument_service: InstrumentService | None = None,
        calendar_service: MarketCalendarService | None = None,
    ) -> None:
        self._instruments = instrument_service or InstrumentService()
        self._calendars = calendar_service or MarketCalendarService()

    def import_csv_dataset(
        self,
        session: Session,
        *,
        instrument_id: uuid.UUID,
        timeframe: str,
        csv_text: str,
        source: str = "local_csv",
        license_note: str = "User-supplied historical CSV dataset; offline research only.",
        is_adjusted: bool = False,
        fail_on_invalid_rows: bool = True,
        as_of_utc: datetime | None = None,
        expected_start_date: date | None = None,
        expected_end_date: date | None = None,
        require_complete_calendar: bool = False,
        reject_closed_session_bars: bool = True,
    ) -> DatasetImportResult:
        """Parse, validate, version, and persist an immutable historical OHLCV dataset."""
        clean_tf = timeframe.strip()
        if clean_tf not in SUPPORTED_BAR_TIMEFRAMES:
            raise DomainValidationError(
                f"Unsupported timeframe '{timeframe}'; expected one of "
                f"{sorted(SUPPORTED_BAR_TIMEFRAMES)}."
            )
        clean_source = source.strip() or "local_csv"
        clean_license = license_note.strip() or "Offline CSV research dataset."

        # Serialize concurrent dataset version allocation per instrument on PostgreSQL.
        locked_inst = session.execute(
            select(InstrumentModel).where(InstrumentModel.id == instrument_id).with_for_update()
        ).scalar_one_or_none()
        if locked_inst is None:
            raise ResourceNotFoundError(f"Instrument '{instrument_id}' not found.")
        instrument = locked_inst
        spec = self._instruments.to_spec(instrument)
        cal = self._calendars.get_calendar(session, instrument.calendar_code)
        tz = ZoneInfo(spec.timezone)

        stripped_csv = csv_text.strip()
        if not stripped_csv:
            raise DomainValidationError("CSV payload is empty or missing header row.")

        reader = csv.DictReader(io.StringIO(stripped_csv))
        if reader.fieldnames is None:
            raise DomainValidationError("CSV payload is empty or missing header row.")

        normalized_headers = {h.strip().lower() for h in reader.fieldnames if h}
        required = {"timestamp", "open", "high", "low", "close", "volume"}
        missing_cols = required - normalized_headers
        if missing_cols:
            raise DomainValidationError(f"CSV missing required columns: {sorted(missing_cols)}")

        accepted_bars: list[MarketBar] = []
        seen_timestamps: set[datetime] = set()
        rejected_rows: list[dict[str, object]] = []
        duplicate_count = 0
        timestamp_error_count = 0
        ohlcv_error_count = 0
        out_of_order_count = 0
        prev_parsed_ts: datetime | None = None
        saw_naive_dt = False
        saw_aware_dt = False

        cutoff_utc: datetime | None = None
        if as_of_utc is not None:
            cutoff_utc = (
                as_of_utc.replace(tzinfo=UTC)
                if as_of_utc.tzinfo is None
                else as_of_utc.astimezone(UTC)
            )

        overrides = list(
            session.execute(
                select(CalendarOverrideModel).where(CalendarOverrideModel.calendar_code == cal.code)
            )
            .scalars()
            .all()
        )
        closed_dates = {ov.session_date for ov in overrides if ov.is_closed}
        special_open_dates = {ov.session_date for ov in overrides if not ov.is_closed}
        trading_weekdays = set(cal.trading_weekdays)

        for row_num, row in enumerate(reader, start=2):
            if None in row:
                ohlcv_error_count += 1
                rejected_rows.append(
                    {"row": row_num, "reason": "Malformed column count in CSV row."}
                )
                continue
            lowered = {k.strip().lower(): (v or "").strip() for k, v in row.items() if k}
            raw_ts = lowered.get("timestamp", "")
            is_date_only = len(raw_ts) == 10 and raw_ts[4] == "-" and raw_ts[7] == "-"
            try:
                ts_utc = parse_csv_timestamp(raw_ts, spec.timezone, cal.session_close_local)
            except Exception as exc:
                timestamp_error_count += 1
                rejected_rows.append(
                    {"row": row_num, "reason": f"Invalid timestamp/timezone: {exc}"}
                )
                continue

            if not is_date_only:
                parsed_probe = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
                if parsed_probe.tzinfo is None:
                    saw_naive_dt = True
                else:
                    saw_aware_dt = True
                if saw_naive_dt and saw_aware_dt:
                    timestamp_error_count += 1
                    rejected_rows.append(
                        {
                            "row": row_num,
                            "timestamp": ts_utc.isoformat(),
                            "reason": (
                                "Inconsistent mixed naive and timezone-aware timestamps in CSV."
                            ),
                        }
                    )
                    continue

            if cutoff_utc is not None and ts_utc > cutoff_utc:
                timestamp_error_count += 1
                rejected_rows.append(
                    {
                        "row": row_num,
                        "timestamp": ts_utc.isoformat(),
                        "reason": f"Future-dated bar > {cutoff_utc.isoformat()}.",
                    }
                )
                continue

            local_date = ts_utc.astimezone(tz).date()
            is_trading_day = (
                local_date in special_open_dates or local_date.weekday() in trading_weekdays
            ) and local_date not in closed_dates
            if reject_closed_session_bars and not is_trading_day:
                timestamp_error_count += 1
                rejected_rows.append(
                    {
                        "row": row_num,
                        "timestamp": ts_utc.isoformat(),
                        "reason": (
                            f"Timestamp local date {local_date.isoformat()} falls on a closed "
                            f"exchange day for calendar {cal.code}."
                        ),
                    }
                )
                continue

            if ts_utc in seen_timestamps:
                duplicate_count += 1
                timestamp_error_count += 1
                rejected_rows.append(
                    {
                        "row": row_num,
                        "timestamp": ts_utc.isoformat(),
                        "reason": "Duplicate bar timestamp in dataset CSV.",
                    }
                )
                continue

            try:
                open_px = to_decimal(lowered.get("open", ""))
                high_px = to_decimal(lowered.get("high", ""))
                low_px = to_decimal(lowered.get("low", ""))
                close_px = to_decimal(lowered.get("close", ""))
                vol = to_decimal(lowered.get("volume", ""))
                if open_px <= ZERO or high_px <= ZERO or low_px <= ZERO or close_px <= ZERO:
                    raise DomainValidationError("OHLC prices must be strictly positive.")
                if vol < ZERO:
                    raise DomainValidationError("Volume cannot be negative.")
                bar = MarketBar(
                    instrument=spec.instrument_id,
                    timestamp=ts_utc,
                    open=open_px,
                    high=high_px,
                    low=low_px,
                    close=close_px,
                    volume=vol,
                )
                validate_ohlcv_bar(bar)
            except (ValueError, MonetaryError, DomainValidationError) as exc:
                ohlcv_error_count += 1
                rejected_rows.append(
                    {"row": row_num, "timestamp": ts_utc.isoformat(), "reason": str(exc)}
                )
                continue

            if prev_parsed_ts is not None and ts_utc < prev_parsed_ts:
                out_of_order_count += 1
            prev_parsed_ts = ts_utc
            seen_timestamps.add(ts_utc)
            accepted_bars.append(bar)

        rejected_count = len(rejected_rows)
        if fail_on_invalid_rows and rejected_count > 0:
            preview = "; ".join(
                f"row {item['row']}: {item['reason']}" for item in rejected_rows[:5]
            )
            raise DomainValidationError(
                f"Historical CSV dataset rejected ({rejected_count} invalid rows): {preview}"
            )

        if not accepted_bars:
            raise DomainValidationError(
                "Historical CSV dataset contained zero valid bars after validation."
            )

        accepted_bars.sort(key=lambda b: b.timestamp)
        digest_builder = hashlib.sha256()
        for bar in accepted_bars:
            row_sig = (
                f"{bar.timestamp.isoformat()}|{format_decimal(bar.open)}|"
                f"{format_decimal(bar.high)}|{format_decimal(bar.low)}|"
                f"{format_decimal(bar.close)}|{format_decimal(bar.volume)}\n"
            )
            digest_builder.update(row_sig.encode("utf-8"))
        checksum = digest_builder.hexdigest()

        existing_dup = session.execute(
            select(HistoricalDatasetModel).where(
                HistoricalDatasetModel.instrument_id == instrument.id,
                HistoricalDatasetModel.timeframe == clean_tf,
                HistoricalDatasetModel.checksum_sha256 == checksum,
            )
        ).scalar_one_or_none()
        if existing_dup is not None:
            raise ConflictError(
                f"Duplicate dataset import rejected: identical normalized bars already exist as "
                f"'{existing_dup.dataset_tag}' (version {existing_dup.version}).",
                code="DUPLICATE_DATASET_IMPORT",
            )

        missing_gaps = self._detect_missing_gaps(
            session=session,
            cal=cal,
            timeframe=clean_tf,
            bars=accepted_bars,
        )

        start_local = accepted_bars[0].timestamp.astimezone(tz).date()
        end_local = accepted_bars[-1].timestamp.astimezone(tz).date()
        coverage_issues: list[str] = []
        warnings: list[str] = []

        if len(accepted_bars) < 2:
            coverage_issues.append(
                "Dataset contains fewer than 2 bars; insufficient coverage for backtesting."
            )
        if cal.coverage_start_date is not None and start_local < cal.coverage_start_date:
            coverage_issues.append(
                f"Dataset starts {start_local.isoformat()} before calendar '{cal.code}' "
                f"coverage start {cal.coverage_start_date.isoformat()}."
            )
        if cal.coverage_end_date is not None and end_local > cal.coverage_end_date:
            coverage_issues.append(
                f"Dataset ends {end_local.isoformat()} after calendar '{cal.code}' "
                f"coverage end {cal.coverage_end_date.isoformat()}."
            )
        if expected_start_date is not None and start_local > expected_start_date:
            coverage_issues.append(
                f"Dataset starts at {start_local.isoformat()} after expected start "
                f"{expected_start_date.isoformat()}."
            )
        if expected_end_date is not None and end_local < expected_end_date:
            coverage_issues.append(
                f"Dataset ends at {end_local.isoformat()} before expected end "
                f"{expected_end_date.isoformat()}."
            )

        evidence_ok, evidence_reason = self._calendars.check_verified_evidence(
            session, cal, as_of_utc=datetime.now(UTC)
        )
        cal_verified = evidence_ok and not coverage_issues
        if not evidence_ok:
            if require_complete_calendar:
                coverage_issues.append(evidence_reason)
            else:
                warnings.append(evidence_reason)

        if timestamp_error_count > 0:
            status = "INVALID_TIMESTAMPS"
        elif rejected_count > 0:
            status = "PARTIAL_REJECTED"
        elif missing_gaps:
            status = "INCOMPLETE_GAPS"
        elif coverage_issues:
            status = "INSUFFICIENT_COVERAGE"
        else:
            status = "VALID"

        max_version = session.execute(
            select(func.coalesce(func.max(HistoricalDatasetModel.version), 0)).where(
                HistoricalDatasetModel.instrument_id == instrument.id,
                HistoricalDatasetModel.timeframe == clean_tf,
            )
        ).scalar_one()
        next_version = int(max_version) + 1

        dataset_tag = f"{instrument.exchange}:{instrument.symbol}:{clean_tf}:v{next_version}"
        report: dict[str, object] = {
            "quality_status": status,
            "accepted_count": len(accepted_bars),
            "rejected_count": rejected_count,
            "duplicate_count": duplicate_count,
            "timestamp_error_count": timestamp_error_count,
            "ohlcv_error_count": ohlcv_error_count,
            "out_of_order_count": out_of_order_count,
            "missing_bars_count": len(missing_gaps),
            "missing_gaps": missing_gaps[:200],
            "rejected_rows": rejected_rows[:200],
            "coverage_issues": coverage_issues,
            "warnings": warnings,
            "calendar_code": cal.code,
            "calendar_verification_status": cal.verification_status,
            "calendar_completeness_status": cal.verification_status,
            "calendar_coverage_verified": cal_verified,
            "source_timezone": spec.timezone,
            "normalized_to": "UTC",
        }

        dataset = HistoricalDatasetModel(
            instrument_id=instrument.id,
            exchange=instrument.exchange,
            symbol=instrument.symbol,
            timeframe=clean_tf,
            version=next_version,
            dataset_tag=dataset_tag,
            source=clean_source,
            license_note=clean_license,
            is_adjusted=is_adjusted,
            status=status,
            record_count=len(accepted_bars),
            accepted_count=len(accepted_bars),
            rejected_count=rejected_count,
            missing_bars_count=len(missing_gaps),
            start_timestamp=accepted_bars[0].timestamp,
            end_timestamp=accepted_bars[-1].timestamp,
            source_timezone=spec.timezone,
            normalized_timezone="UTC",
            checksum_sha256=checksum,
            validation_report=report,
            imported_at=datetime.now(UTC),
        )
        session.add(dataset)
        session.flush()

        for idx, bar in enumerate(accepted_bars):
            session.add(
                HistoricalDatasetBarModel(
                    dataset_id=dataset.id,
                    bar_index=idx,
                    bar_timestamp=bar.timestamp,
                    open=bar.open,
                    high=bar.high,
                    low=bar.low,
                    close=bar.close,
                    volume=bar.volume,
                )
            )
        session.flush()

        return DatasetImportResult(
            dataset=dataset,
            accepted_count=len(accepted_bars),
            rejected_count=rejected_count,
            duplicate_count=duplicate_count,
            missing_bars_count=len(missing_gaps),
        )

    def _detect_missing_gaps(
        self,
        *,
        session: Session,
        cal: TradingCalendarModel,
        timeframe: str,
        bars: list[MarketBar],
    ) -> list[dict[str, str]]:
        """Detect missing daily sessions or intra-session candle intervals."""
        if len(bars) < 2:
            return []
        tz = ZoneInfo(cal.timezone)
        gaps: list[dict[str, str]] = []

        start_date = bars[0].timestamp.astimezone(tz).date()
        end_date = bars[-1].timestamp.astimezone(tz).date()
        overrides = list(
            session.execute(
                select(CalendarOverrideModel).where(
                    CalendarOverrideModel.calendar_code == cal.code,
                    CalendarOverrideModel.session_date >= start_date,
                    CalendarOverrideModel.session_date <= end_date,
                )
            )
            .scalars()
            .all()
        )
        closed_overrides = {ov.session_date for ov in overrides if ov.is_closed}
        special_open = {ov.session_date for ov in overrides if not ov.is_closed}
        weekdays = set(cal.trading_weekdays)

        if timeframe == "1d":
            present_dates = {b.timestamp.astimezone(tz).date() for b in bars}
            cur = start_date
            while cur <= end_date:
                is_expected = (
                    cur in special_open or cur.weekday() in weekdays
                ) and cur not in closed_overrides
                if is_expected and cur not in present_dates:
                    gaps.append({"type": "missing_session", "date": cur.isoformat()})
                cur += timedelta(days=1)
            return gaps

        step_minutes = _INTRADAY_MINUTES[timeframe]
        expected_delta = timedelta(minutes=step_minutes)
        for prev_bar, cur_bar in zip(bars, bars[1:], strict=False):
            prev_local = prev_bar.timestamp.astimezone(tz)
            cur_local = cur_bar.timestamp.astimezone(tz)
            if prev_local.date() == cur_local.date():
                diff = cur_bar.timestamp - prev_bar.timestamp
                if diff > expected_delta:
                    missing_steps = int(diff.total_seconds() // (step_minutes * 60)) - 1
                    gaps.append(
                        {
                            "type": "intraday_gap",
                            "after": prev_bar.timestamp.isoformat(),
                            "before": cur_bar.timestamp.isoformat(),
                            "missing_count": str(missing_steps),
                        }
                    )
            elif cur_local.date() > prev_local.date():
                cur = prev_local.date() + timedelta(days=1)
                while cur < cur_local.date():
                    is_expected = (
                        cur in special_open or cur.weekday() in weekdays
                    ) and cur not in closed_overrides
                    if is_expected:
                        gaps.append({"type": "missing_session", "date": cur.isoformat()})
                    cur += timedelta(days=1)
        return gaps

    def list_datasets(
        self,
        session: Session,
        *,
        instrument_id: uuid.UUID | None = None,
        timeframe: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[HistoricalDatasetModel]:
        """List versioned datasets ordered newest first."""
        stmt = select(HistoricalDatasetModel)
        if instrument_id is not None:
            stmt = stmt.where(HistoricalDatasetModel.instrument_id == instrument_id)
        if timeframe is not None:
            stmt = stmt.where(HistoricalDatasetModel.timeframe == timeframe.strip())
        stmt = (
            stmt.order_by(
                HistoricalDatasetModel.imported_at.desc(), HistoricalDatasetModel.version.desc()
            )
            .limit(limit)
            .offset(offset)
        )
        return list(session.execute(stmt).scalars().all())

    def get_dataset(self, session: Session, dataset_id: uuid.UUID) -> HistoricalDatasetModel:
        """Return a dataset or raise ResourceNotFoundError."""
        dataset = session.get(HistoricalDatasetModel, dataset_id)
        if dataset is None:
            raise ResourceNotFoundError(f"Historical dataset '{dataset_id}' not found.")
        return dataset

    def load_market_bars(
        self,
        session: Session,
        dataset_id: uuid.UUID,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int | None = None,
    ) -> tuple[HistoricalDatasetModel, InstrumentModel, list[MarketBar]]:
        """Load strictly chronological MarketBar sequence for a dataset version."""
        dataset = self.get_dataset(session, dataset_id)
        instrument = self._instruments.get_instrument(session, dataset.instrument_id)
        spec = self._instruments.to_spec(instrument)

        stmt = select(HistoricalDatasetBarModel).where(
            HistoricalDatasetBarModel.dataset_id == dataset.id
        )
        if start is not None:
            start_utc = start.replace(tzinfo=UTC) if start.tzinfo is None else start.astimezone(UTC)
            stmt = stmt.where(HistoricalDatasetBarModel.bar_timestamp >= start_utc)
        if end is not None:
            end_utc = end.replace(tzinfo=UTC) if end.tzinfo is None else end.astimezone(UTC)
            stmt = stmt.where(HistoricalDatasetBarModel.bar_timestamp <= end_utc)
        stmt = stmt.order_by(HistoricalDatasetBarModel.bar_index.asc())
        if limit is not None:
            stmt = stmt.limit(limit)

        rows = list(session.execute(stmt).scalars().all())
        bars: list[MarketBar] = []
        for row in rows:
            ts_utc = (
                row.bar_timestamp.replace(tzinfo=UTC)
                if row.bar_timestamp.tzinfo is None
                else row.bar_timestamp.astimezone(UTC)
            )
            bars.append(
                MarketBar(
                    instrument=spec.instrument_id,
                    timestamp=ts_utc,
                    open=row.open,
                    high=row.high,
                    low=row.low,
                    close=row.close,
                    volume=row.volume,
                )
            )
        return dataset, instrument, bars
