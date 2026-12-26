"""Versioned historical OHLCV dataset ingestion, validation reports, and gap detection."""

import csv
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
import hashlib
import io
import json
from typing import Literal, cast
import uuid
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend.core.domain import (
    MarketBar,
    PointInTimeCaEvent,
    validate_rights_entitlement_policy,
)
from backend.core.exceptions import ConflictError, DomainValidationError, ResourceNotFoundError
from backend.core.money import ZERO, MonetaryError, format_decimal, to_decimal
from backend.market_data.calendars import MarketCalendarService
from backend.market_data.corporate_actions import (
    AdjustedSeriesResult,
    CorporateActionRegistryService,
    resolve_ca_cutoff_mode,
    resolve_eligibility_policy,
)
from backend.market_data.ingestion import SUPPORTED_BAR_TIMEFRAMES
from backend.market_data.instruments import InstrumentService
from backend.market_data.providers import enforce_csv_limits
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

VALID_DATASET_ADJUSTMENT_MODES: frozenset[str] = frozenset({"DATASET_DEFAULT", "CA_ADJUSTED"})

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

        stripped_csv = enforce_csv_limits(csv_text).strip()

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

    def resolve_dataset_prior_close(
        self,
        session: Session,
        *,
        dataset_id: uuid.UUID,
        instrument_id: uuid.UUID,
        timeframe: str,
        ex_date: date,
        timezone_name: str,
    ) -> tuple[Decimal, datetime] | None:
        """Resolve latest valid close strictly before ex_date from full dataset then raw OHLCV."""
        tz = ZoneInfo(timezone_name)
        ex_midnight_utc = datetime.combine(ex_date, datetime.min.time(), tzinfo=tz).astimezone(UTC)
        ds_candidates = list(
            session.execute(
                select(HistoricalDatasetBarModel)
                .where(
                    HistoricalDatasetBarModel.dataset_id == dataset_id,
                    HistoricalDatasetBarModel.bar_timestamp < ex_midnight_utc,
                    HistoricalDatasetBarModel.close > ZERO,
                )
                .order_by(HistoricalDatasetBarModel.bar_timestamp.desc())
                .limit(5)
            )
            .scalars()
            .all()
        )
        for row in ds_candidates:
            ts_utc = (
                row.bar_timestamp.replace(tzinfo=UTC)
                if row.bar_timestamp.tzinfo is None
                else row.bar_timestamp.astimezone(UTC)
            )
            if ts_utc.astimezone(tz).date() < ex_date and row.close > ZERO:
                return row.close, ts_utc

        return CorporateActionRegistryService(self._instruments).resolve_ohlcv_prior_close(
            session,
            instrument_id=instrument_id,
            timeframe=timeframe,
            ex_date=ex_date,
            timezone_name=timezone_name,
        )

    @staticmethod
    def _build_adjustment_provenance(
        *,
        raw_dataset: HistoricalDatasetModel,
        adj_result: AdjustedSeriesResult,
        ca_accounting_model: str = "STATIC_END_SNAPSHOT",
    ) -> dict[str, object]:
        """Serialize complete corporate-action adjustment provenance for datasets and research."""
        first_bar_date = adj_result.bars[0].local_date if adj_result.bars else None
        has_intra_window_retro = first_bar_date is not None and any(
            a.ex_date > first_bar_date for a in adj_result.applied_actions
        )
        return {
            "raw_dataset_id": str(raw_dataset.id),
            "raw_dataset_version": raw_dataset.version,
            "raw_dataset_checksum_sha256": raw_dataset.checksum_sha256,
            "eligibility_policy": adj_result.eligibility_policy,
            "include_dividends": adj_result.include_dividends,
            "methodology_version": adj_result.methodology_version,
            "ca_accounting_model": ca_accounting_model,
            "ca_cutoff_mode": adj_result.cutoff_mode,
            "ca_cutoff_date": (
                adj_result.ca_cutoff_date.isoformat() if adj_result.ca_cutoff_date else None
            ),
            "has_intra_window_retrospective_adjustments": has_intra_window_retro,
            "is_point_in_time_safe": adj_result.is_point_in_time_safe,
            "is_verified_adjustment": adj_result.is_verified_adjustment,
            "adjustment_available": adj_result.adjustment_available,
            "applied_ca_ids": [str(a.id) for a in adj_result.applied_actions],
            "applied_actions": [
                {
                    "id": str(a.id),
                    "action_type": a.action_type,
                    "ex_date": a.ex_date.isoformat(),
                    "verification_status": a.verification_status,
                    "is_verified": a.is_verified,
                    "source": a.source,
                    "methodology": a.methodology,
                    "single_event_factor": format_decimal(a.single_event_factor),
                    "calculation_details": dict(a.calculation_details),
                }
                for a in adj_result.applied_actions
            ],
            "excluded_actions": [
                {
                    "id": str(e.id),
                    "action_type": e.action_type,
                    "ex_date": e.ex_date.isoformat(),
                    "verification_status": e.verification_status,
                    "source": e.source,
                    "reason": e.reason,
                }
                for e in adj_result.excluded_actions
            ],
            "unavailable_actions": [
                {
                    "id": str(u.id),
                    "action_type": u.action_type,
                    "ex_date": u.ex_date.isoformat(),
                    "verification_status": u.verification_status,
                    "reason_code": u.reason_code,
                    "summary": u.summary,
                    "details": dict(u.details),
                }
                for u in adj_result.unavailable_actions
            ],
            "warnings": list(adj_result.warnings),
        }

    def derive_adjusted_dataset(
        self,
        session: Session,
        *,
        raw_dataset_id: uuid.UUID,
        include_dividends: bool = False,
        eligibility_policy: str = "VERIFIED_ONLY",
        include_unverified: bool = False,
        ca_cutoff_mode: str = "POINT_IN_TIME",
        ca_cutoff_date: date | None = None,
        fail_on_unavailable_adjustment: bool = True,
        dataset_tag: str | None = None,
    ) -> HistoricalDatasetModel:
        """Create an immutable corporate-action-adjusted dataset preserving full lineage."""
        policy = resolve_eligibility_policy(
            eligibility_policy=eligibility_policy,
            include_unverified=include_unverified,
        )
        clean_cutoff_mode = resolve_ca_cutoff_mode(ca_cutoff_mode)
        raw_dataset = self.get_dataset(session, raw_dataset_id)
        if raw_dataset.is_adjusted:
            raise DomainValidationError(
                f"Dataset '{raw_dataset.id}' is already is_adjusted=True; cannot double-adjust."
            )
        if raw_dataset.status in {"REJECTED", "PARTIAL_REJECTED", "INVALID_TIMESTAMPS"}:
            raise DomainValidationError(
                f"Dataset '{raw_dataset.id}' has status={raw_dataset.status} "
                "and cannot be adjusted."
            )

        locked_inst = session.execute(
            select(InstrumentModel)
            .where(InstrumentModel.id == raw_dataset.instrument_id)
            .with_for_update()
        ).scalar_one_or_none()
        if locked_inst is None:
            raise ResourceNotFoundError(f"Instrument '{raw_dataset.instrument_id}' not found.")

        _, instrument, raw_bars, _ = self.load_market_bars_with_ca_provenance(
            session,
            raw_dataset.id,
        )
        if len(raw_bars) < 2:
            raise DomainValidationError(
                "Source dataset requires at least 2 bars to derive an adjusted version."
            )

        spec = self._instruments.to_spec(instrument)
        ca_svc = CorporateActionRegistryService(self._instruments)
        adj_result = ca_svc.adjust_market_bars(
            session,
            spec=spec,
            instrument_id=instrument.id,
            timeframe=raw_dataset.timeframe,
            bars=raw_bars,
            include_dividends=include_dividends,
            eligibility_policy=policy,
            cutoff_mode=clean_cutoff_mode,
            ca_cutoff_date=ca_cutoff_date,
            prior_close_resolver=lambda d: self.resolve_dataset_prior_close(
                session,
                dataset_id=raw_dataset.id,
                instrument_id=instrument.id,
                timeframe=raw_dataset.timeframe,
                ex_date=d,
                timezone_name=spec.timezone,
            ),
        )
        if fail_on_unavailable_adjustment and not adj_result.adjustment_available:
            reasons = "; ".join(u.summary for u in adj_result.unavailable_actions)
            raise DomainValidationError(
                f"Cannot derive adjusted dataset cleanly; missing/invalid inputs: {reasons}"
            )

        provenance = self._build_adjustment_provenance(
            raw_dataset=raw_dataset,
            adj_result=adj_result,
        )
        checksum_payload = {
            "parent_dataset_id": str(raw_dataset.id),
            "parent_checksum": raw_dataset.checksum_sha256,
            "eligibility_policy": policy,
            "include_dividends": include_dividends,
            "ca_cutoff_mode": provenance["ca_cutoff_mode"],
            "ca_cutoff_date": provenance["ca_cutoff_date"],
            "applied_ca_ids": provenance["applied_ca_ids"],
            "bars": [
                {
                    "ts": pt.bar_timestamp.isoformat(),
                    "o": format_decimal(pt.adjusted_open),
                    "h": format_decimal(pt.adjusted_high),
                    "l": format_decimal(pt.adjusted_low),
                    "c": format_decimal(pt.adjusted_close),
                    "v": format_decimal(pt.adjusted_volume),
                    "f": format_decimal(pt.adjustment_factor),
                }
                for pt in adj_result.bars
            ],
        }
        checksum = hashlib.sha256(
            json.dumps(checksum_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

        dup_ds = session.execute(
            select(HistoricalDatasetModel).where(
                HistoricalDatasetModel.instrument_id == instrument.id,
                HistoricalDatasetModel.timeframe == raw_dataset.timeframe,
                HistoricalDatasetModel.checksum_sha256 == checksum,
            )
        ).scalar_one_or_none()
        if dup_ds is not None:
            raise ConflictError(
                f"Identical adjusted dataset already exists as v{dup_ds.version} "
                f"('{dup_ds.dataset_tag}').",
                code="DUPLICATE_DATASET_IMPORT",
            )

        max_version = session.execute(
            select(func.coalesce(func.max(HistoricalDatasetModel.version), 0)).where(
                HistoricalDatasetModel.instrument_id == instrument.id,
                HistoricalDatasetModel.timeframe == raw_dataset.timeframe,
            )
        ).scalar_one()
        next_version = int(max_version) + 1
        default_adj_tag = (
            f"{instrument.exchange}:{instrument.symbol}:{raw_dataset.timeframe}:adj:v{next_version}"
        )
        tag = dataset_tag.strip() if dataset_tag and dataset_tag.strip() else default_adj_tag

        report = dict(raw_dataset.validation_report or {})
        report["adjustment_provenance"] = provenance
        derived = HistoricalDatasetModel(
            instrument_id=instrument.id,
            exchange=instrument.exchange,
            symbol=instrument.symbol,
            timeframe=raw_dataset.timeframe,
            version=next_version,
            dataset_tag=tag[:128],
            source=f"{raw_dataset.source}|ca_adjusted"[:64],
            license_note=raw_dataset.license_note,
            is_adjusted=True,
            parent_dataset_id=raw_dataset.id,
            adjustment_metadata_json=provenance,
            status=raw_dataset.status,
            record_count=len(adj_result.bars),
            accepted_count=len(adj_result.bars),
            rejected_count=0,
            missing_bars_count=raw_dataset.missing_bars_count,
            start_timestamp=adj_result.bars[0].bar_timestamp,
            end_timestamp=adj_result.bars[-1].bar_timestamp,
            source_timezone=raw_dataset.source_timezone,
            normalized_timezone=raw_dataset.normalized_timezone,
            checksum_sha256=checksum,
            validation_report=report,
            imported_at=datetime.now(UTC),
        )
        session.add(derived)
        session.flush()

        for idx, pt in enumerate(adj_result.bars):
            session.add(
                HistoricalDatasetBarModel(
                    dataset_id=derived.id,
                    bar_index=idx,
                    bar_timestamp=pt.bar_timestamp,
                    open=pt.adjusted_open,
                    high=pt.adjusted_high,
                    low=pt.adjusted_low,
                    close=pt.adjusted_close,
                    volume=pt.adjusted_volume,
                )
            )
        session.flush()
        return derived

    def load_market_bars(
        self,
        session: Session,
        dataset_id: uuid.UUID,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int | None = None,
        adjustment_mode: str = "DATASET_DEFAULT",
        ca_eligibility_policy: str = "VERIFIED_ONLY",
        include_unverified_ca: bool = False,
        include_dividend_adjustments: bool = False,
        ca_cutoff_mode: str = "POINT_IN_TIME",
        ca_cutoff_date: date | None = None,
    ) -> tuple[HistoricalDatasetModel, InstrumentModel, list[MarketBar]]:
        """Load strictly chronological MarketBar sequence for a dataset version."""
        dataset, instrument, bars, _ = self.load_market_bars_with_ca_provenance(
            session,
            dataset_id,
            start=start,
            end=end,
            limit=limit,
            adjustment_mode=adjustment_mode,
            ca_eligibility_policy=ca_eligibility_policy,
            include_unverified_ca=include_unverified_ca,
            include_dividend_adjustments=include_dividend_adjustments,
            ca_cutoff_mode=ca_cutoff_mode,
            ca_cutoff_date=ca_cutoff_date,
        )
        return dataset, instrument, bars

    @staticmethod
    def _build_pit_ca_events(adj_result: AdjustedSeriesResult) -> tuple[PointInTimeCaEvent, ...]:
        """Convert validated applied CA records into causal per-bar accounting events."""
        events: list[PointInTimeCaEvent] = []
        for a in adj_result.applied_actions:
            rights_ratio: Decimal | None = None
            sub_price: Decimal | None = None
            if a.action_type in {"SPLIT", "BONUS"}:
                share_mult = Decimal(str(a.calculation_details["ratio"]))
                cash_per_share = ZERO
            elif a.action_type == "DIVIDEND":
                share_mult = Decimal("1")
                cash_per_share = Decimal(str(a.calculation_details["cash_dividend_D"]))
            elif a.action_type == "RIGHTS":
                share_mult = Decimal("1")
                cash_per_share = ZERO
                n_val = Decimal(str(a.calculation_details["existing_shares_N"]))
                r_val = Decimal(str(a.calculation_details["new_shares_R"]))
                rights_ratio = r_val / n_val
                sub_price = Decimal(str(a.calculation_details["subscription_price_S"]))
            else:
                continue
            events.append(
                PointInTimeCaEvent(
                    action_id=str(a.id),
                    ex_date=a.ex_date,
                    action_type=cast(
                        Literal["SPLIT", "BONUS", "RIGHTS", "DIVIDEND"], a.action_type
                    ),
                    price_factor=a.single_event_factor,
                    share_multiplier=share_mult,
                    cash_per_share=cash_per_share,
                    verification_status=a.verification_status,
                    methodology=a.methodology,
                    rights_ratio=rights_ratio,
                    subscription_price=sub_price,
                )
            )
        return tuple(events)

    def load_simulation_market_bars(
        self,
        session: Session,
        dataset_id: uuid.UUID,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int | None = None,
        adjustment_mode: str = "DATASET_DEFAULT",
        ca_eligibility_policy: str = "VERIFIED_ONLY",
        include_unverified_ca: bool = False,
        include_dividend_adjustments: bool = False,
        ca_cutoff_mode: str = "POINT_IN_TIME",
        ca_cutoff_date: date | None = None,
        rights_entitlement_policy: str | None = None,
        rights_entitlement_sale_price: Decimal | None = None,
    ) -> tuple[
        HistoricalDatasetModel,
        InstrumentModel,
        list[MarketBar],
        dict[str, object] | None,
        tuple[PointInTimeCaEvent, ...],
    ]:
        """Load simulation bars enforcing per-bar point-in-time raw execution + CA events."""
        return self._load_market_bars_internal(
            session,
            dataset_id,
            start=start,
            end=end,
            limit=limit,
            adjustment_mode=adjustment_mode,
            ca_eligibility_policy=ca_eligibility_policy,
            include_unverified_ca=include_unverified_ca,
            include_dividend_adjustments=include_dividend_adjustments,
            ca_cutoff_mode=ca_cutoff_mode,
            ca_cutoff_date=ca_cutoff_date,
            rights_entitlement_policy=rights_entitlement_policy,
            rights_entitlement_sale_price=rights_entitlement_sale_price,
            for_simulation=True,
        )

    def load_market_bars_with_ca_provenance(
        self,
        session: Session,
        dataset_id: uuid.UUID,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int | None = None,
        adjustment_mode: str = "DATASET_DEFAULT",
        ca_eligibility_policy: str = "VERIFIED_ONLY",
        include_unverified_ca: bool = False,
        include_dividend_adjustments: bool = False,
        ca_cutoff_mode: str = "POINT_IN_TIME",
        ca_cutoff_date: date | None = None,
    ) -> tuple[
        HistoricalDatasetModel,
        InstrumentModel,
        list[MarketBar],
        dict[str, object] | None,
    ]:
        """Load bars chronologically while enforcing CA policy and returning provenance."""
        dataset, instrument, bars, provenance, _ = self._load_market_bars_internal(
            session,
            dataset_id,
            start=start,
            end=end,
            limit=limit,
            adjustment_mode=adjustment_mode,
            ca_eligibility_policy=ca_eligibility_policy,
            include_unverified_ca=include_unverified_ca,
            include_dividend_adjustments=include_dividend_adjustments,
            ca_cutoff_mode=ca_cutoff_mode,
            ca_cutoff_date=ca_cutoff_date,
            for_simulation=False,
        )
        return dataset, instrument, bars, provenance

    def _load_market_bars_internal(
        self,
        session: Session,
        dataset_id: uuid.UUID,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int | None = None,
        adjustment_mode: str = "DATASET_DEFAULT",
        ca_eligibility_policy: str = "VERIFIED_ONLY",
        include_unverified_ca: bool = False,
        include_dividend_adjustments: bool = False,
        ca_cutoff_mode: str = "POINT_IN_TIME",
        ca_cutoff_date: date | None = None,
        rights_entitlement_policy: str | None = None,
        rights_entitlement_sale_price: Decimal | None = None,
        for_simulation: bool = False,
    ) -> tuple[
        HistoricalDatasetModel,
        InstrumentModel,
        list[MarketBar],
        dict[str, object] | None,
        tuple[PointInTimeCaEvent, ...],
    ]:
        """Shared bar loader distinguishing per-bar simulation accounting from static series."""
        clean_mode = adjustment_mode.strip().upper()
        if clean_mode not in VALID_DATASET_ADJUSTMENT_MODES:
            raise DomainValidationError(
                f"Invalid adjustment_mode {adjustment_mode!r}; expected one of "
                f"{sorted(VALID_DATASET_ADJUSTMENT_MODES)}."
            )
        policy = resolve_eligibility_policy(
            eligibility_policy=ca_eligibility_policy,
            include_unverified=include_unverified_ca,
        )
        clean_cutoff_mode = resolve_ca_cutoff_mode(ca_cutoff_mode)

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

        if clean_mode == "CA_ADJUSTED":
            if dataset.is_adjusted:
                raise DomainValidationError(
                    f"Dataset '{dataset.id}' is already is_adjusted=True; cannot apply dynamic "
                    "CA_ADJUSTED mode."
                )
            ca_svc = CorporateActionRegistryService(self._instruments)
            adj_result = ca_svc.adjust_market_bars(
                session,
                spec=spec,
                instrument_id=instrument.id,
                timeframe=dataset.timeframe,
                bars=bars,
                include_dividends=include_dividend_adjustments,
                eligibility_policy=policy,
                cutoff_mode=clean_cutoff_mode,
                ca_cutoff_date=ca_cutoff_date,
                prior_close_resolver=lambda d: self.resolve_dataset_prior_close(
                    session,
                    dataset_id=dataset.id,
                    instrument_id=instrument.id,
                    timeframe=dataset.timeframe,
                    ex_date=d,
                    timezone_name=spec.timezone,
                ),
            )
            if not adj_result.adjustment_available:
                reasons = "; ".join(u.summary for u in adj_result.unavailable_actions)
                raise DomainValidationError(
                    f"Adjusted market bars unavailable for dataset '{dataset.id}': {reasons}"
                )
            if for_simulation and clean_cutoff_mode == "POINT_IN_TIME":
                pit_events = self._build_pit_ca_events(adj_result)
                has_rights_event = any(ev.action_type == "RIGHTS" for ev in pit_events)
                clean_r_pol, clean_sale_px = validate_rights_entitlement_policy(
                    rights_entitlement_policy,
                    sale_price=rights_entitlement_sale_price,
                    required=has_rights_event,
                )
                provenance = self._build_adjustment_provenance(
                    raw_dataset=dataset,
                    adj_result=adj_result,
                    ca_accounting_model="RAW_EXECUTION_PER_BAR_AS_OF_CA_ACCOUNTING",
                )
                provenance["adjustment_mode"] = clean_mode
                provenance["is_point_in_time_safe"] = True
                provenance["rights_entitlement_policy"] = clean_r_pol
                provenance["rights_entitlement_sale_price"] = (
                    format_decimal(clean_sale_px) if clean_sale_px is not None else None
                )
                provenance["terp_cash_fabrication_disabled"] = True
                return dataset, instrument, bars, provenance, pit_events

            adjusted_bars = [
                MarketBar(
                    instrument=spec.instrument_id,
                    timestamp=pt.bar_timestamp,
                    open=pt.adjusted_open,
                    high=pt.adjusted_high,
                    low=pt.adjusted_low,
                    close=pt.adjusted_close,
                    volume=pt.adjusted_volume,
                )
                for pt in adj_result.bars
            ]
            provenance = self._build_adjustment_provenance(
                raw_dataset=dataset,
                adj_result=adj_result,
                ca_accounting_model=(
                    "RETROSPECTIVE_SERIES"
                    if clean_cutoff_mode == "CURRENT_RETROSPECTIVE"
                    else "STATIC_END_SNAPSHOT"
                ),
            )
            provenance["adjustment_mode"] = clean_mode
            if clean_cutoff_mode == "CURRENT_RETROSPECTIVE":
                provenance["is_point_in_time_safe"] = False
            return dataset, instrument, adjusted_bars, provenance, ()

        if dataset.is_adjusted and dataset.adjustment_metadata_json is not None:
            meta = dict(dataset.adjustment_metadata_json)
            if policy == "VERIFIED_ONLY" and meta.get("is_verified_adjustment") is False:
                raise DomainValidationError(
                    f"Adjusted dataset '{dataset.id}' includes unverified corporate actions and "
                    "cannot be loaded under eligibility_policy='VERIFIED_ONLY'. Pass "
                    "ca_eligibility_policy='INCLUDE_UNVERIFIED' explicitly for exploratory use."
                )
            if clean_cutoff_mode == "POINT_IN_TIME":
                if meta.get("is_point_in_time_safe") is False or (
                    meta.get("ca_cutoff_mode") == "CURRENT_RETROSPECTIVE"
                ):
                    raise DomainValidationError(
                        f"Adjusted dataset '{dataset.id}' was built with retrospective corporate "
                        "actions (not point-in-time safe); derive a POINT_IN_TIME dataset or load "
                        "the raw dataset with adjustment_mode='CA_ADJUSTED'."
                    )
                tz = ZoneInfo(spec.timezone)
                first_bar_date: date | None = (
                    bars[0].timestamp.astimezone(tz).date() if bars else None
                )
                slice_cutoff: date | None = ca_cutoff_date or (
                    bars[-1].timestamp.astimezone(tz).date() if bars else None
                )
                raw_applied = meta.get("applied_actions")
                if slice_cutoff is not None and isinstance(raw_applied, list):
                    for item in raw_applied:
                        if isinstance(item, dict) and item.get("ex_date"):
                            item_ex = date.fromisoformat(str(item["ex_date"]))
                            if item_ex > slice_cutoff:
                                raise DomainValidationError(
                                    f"Adjusted dataset '{dataset.id}' applies future corporate "
                                    f"action (ex_date={item_ex.isoformat()}) beyond point-in-time "
                                    f"cutoff {slice_cutoff.isoformat()}; load raw parent dataset "
                                    "with adjustment_mode='CA_ADJUSTED' instead."
                                )
                            if (
                                for_simulation
                                and first_bar_date is not None
                                and item_ex > first_bar_date
                            ):
                                raise DomainValidationError(
                                    f"Pre-derived static adjusted dataset '{dataset.id}' applies "
                                    f"corporate action on {item_ex.isoformat()} retrospectively to "
                                    f"earlier bars inside simulation window "
                                    f"[{first_bar_date.isoformat()}..{slice_cutoff.isoformat()}], "
                                    "causing intra-period look-ahead. Run simulation on the raw "
                                    "parent dataset with adjustment_mode='CA_ADJUSTED' for "
                                    "per-bar point-in-time accounting."
                                )
                if for_simulation and meta.get("has_intra_window_retrospective_adjustments"):
                    raise DomainValidationError(
                        f"Pre-derived static adjusted dataset '{dataset.id}' contains "
                        "intra-window retrospective price scaling; run simulation on raw parent "
                        "dataset with adjustment_mode='CA_ADJUSTED'."
                    )
            elif for_simulation:
                meta["is_point_in_time_safe"] = False
                meta["ca_cutoff_mode"] = "CURRENT_RETROSPECTIVE"
                meta["ca_accounting_model"] = "RETROSPECTIVE_SERIES"
            return dataset, instrument, bars, meta, ()

        return dataset, instrument, bars, None, ()
