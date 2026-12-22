"""Versioned exchange trading calendars with DST, holidays, and special sessions."""

import csv
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
import io
import json
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.core.domain import MarketCalendarOverride, TradingCalendarSpec
from backend.core.exceptions import DomainValidationError, ResourceNotFoundError
from backend.storage.models.calendars import CalendarOverrideModel, TradingCalendarModel

DEFAULT_CALENDAR_VERSION = "2026.1"
VALID_COMPLETENESS_STATUSES: frozenset[str] = frozenset({"COMPLETE", "SAMPLE_DEFAULT"})
_UNVERIFIED_CALENDAR_SOURCES: frozenset[str] = frozenset(
    {
        "",
        "none",
        "null",
        "n/a",
        "na",
        "unverified",
        "sample",
        "default",
        "placeholder",
        "todo",
        "tbd",
        "unknown",
    }
)
VALID_OVERRIDE_TYPES: frozenset[str] = frozenset(
    {"HOLIDAY", "EMERGENCY_CLOSURE", "EARLY_CLOSE", "SPECIAL_SESSION"}
)

DEFAULT_CALENDARS: tuple[TradingCalendarSpec, ...] = (
    TradingCalendarSpec(
        code="NSE_CASH",
        exchange="NSE",
        timezone="Asia/Kolkata",
        session_open_local=time(9, 15),
        session_close_local=time(15, 30),
        trading_weekdays=(0, 1, 2, 3, 4),
        version=DEFAULT_CALENDAR_VERSION,
        coverage_start_date=date(2026, 1, 1),
        coverage_end_date=date(2026, 12, 31),
        completeness_status="SAMPLE_DEFAULT",
    ),
    TradingCalendarSpec(
        code="BSE_CASH",
        exchange="BSE",
        timezone="Asia/Kolkata",
        session_open_local=time(9, 15),
        session_close_local=time(15, 30),
        trading_weekdays=(0, 1, 2, 3, 4),
        version=DEFAULT_CALENDAR_VERSION,
        coverage_start_date=date(2026, 1, 1),
        coverage_end_date=date(2026, 12, 31),
        completeness_status="SAMPLE_DEFAULT",
    ),
    TradingCalendarSpec(
        code="NYSE_CASH",
        exchange="NYSE",
        timezone="America/New_York",
        session_open_local=time(9, 30),
        session_close_local=time(16, 0),
        trading_weekdays=(0, 1, 2, 3, 4),
        version=DEFAULT_CALENDAR_VERSION,
        coverage_start_date=date(2026, 1, 1),
        coverage_end_date=date(2026, 12, 31),
        completeness_status="SAMPLE_DEFAULT",
    ),
    TradingCalendarSpec(
        code="NASDAQ_CASH",
        exchange="NASDAQ",
        timezone="America/New_York",
        session_open_local=time(9, 30),
        session_close_local=time(16, 0),
        trading_weekdays=(0, 1, 2, 3, 4),
        version=DEFAULT_CALENDAR_VERSION,
        coverage_start_date=date(2026, 1, 1),
        coverage_end_date=date(2026, 12, 31),
        completeness_status="SAMPLE_DEFAULT",
    ),
)

# Maintainable baseline holiday seed (2026 sample fixed-date statutory holidays).
DEFAULT_CALENDAR_OVERRIDES: tuple[MarketCalendarOverride, ...] = (
    MarketCalendarOverride(
        calendar_code="NSE_CASH",
        session_date=date(2026, 1, 26),
        name="Republic Day",
        is_closed=True,
        version=DEFAULT_CALENDAR_VERSION,
    ),
    MarketCalendarOverride(
        calendar_code="NSE_CASH",
        session_date=date(2026, 8, 15),
        name="Independence Day",
        is_closed=True,
        version=DEFAULT_CALENDAR_VERSION,
    ),
    MarketCalendarOverride(
        calendar_code="NSE_CASH",
        session_date=date(2026, 10, 2),
        name="Mahatma Gandhi Jayanti",
        is_closed=True,
        version=DEFAULT_CALENDAR_VERSION,
    ),
    MarketCalendarOverride(
        calendar_code="NSE_CASH",
        session_date=date(2026, 12, 25),
        name="Christmas",
        is_closed=True,
        version=DEFAULT_CALENDAR_VERSION,
    ),
    MarketCalendarOverride(
        calendar_code="BSE_CASH",
        session_date=date(2026, 1, 26),
        name="Republic Day",
        is_closed=True,
        version=DEFAULT_CALENDAR_VERSION,
    ),
    MarketCalendarOverride(
        calendar_code="NYSE_CASH",
        session_date=date(2026, 1, 1),
        name="New Year's Day",
        is_closed=True,
        version=DEFAULT_CALENDAR_VERSION,
    ),
    MarketCalendarOverride(
        calendar_code="NYSE_CASH",
        session_date=date(2026, 7, 3),
        name="Independence Day (Observed)",
        is_closed=True,
        version=DEFAULT_CALENDAR_VERSION,
    ),
    MarketCalendarOverride(
        calendar_code="NYSE_CASH",
        session_date=date(2026, 12, 25),
        name="Christmas Day",
        is_closed=True,
        version=DEFAULT_CALENDAR_VERSION,
    ),
    MarketCalendarOverride(
        calendar_code="NASDAQ_CASH",
        session_date=date(2026, 1, 1),
        name="New Year's Day",
        is_closed=True,
        version=DEFAULT_CALENDAR_VERSION,
    ),
    MarketCalendarOverride(
        calendar_code="NASDAQ_CASH",
        session_date=date(2026, 7, 3),
        name="Independence Day (Observed)",
        is_closed=True,
        version=DEFAULT_CALENDAR_VERSION,
    ),
    MarketCalendarOverride(
        calendar_code="NASDAQ_CASH",
        session_date=date(2026, 12, 25),
        name="Christmas Day",
        is_closed=True,
        version=DEFAULT_CALENDAR_VERSION,
    ),
)


@dataclass(frozen=True, slots=True)
class CalendarSessionStatus:
    """Evaluated exchange session state at a specific UTC instant."""

    calendar_code: str
    exchange: str
    timezone: str
    calendar_version: str
    evaluated_at_utc: datetime
    local_timestamp: datetime
    is_open: bool
    reason: str
    session_open_local: time | None
    session_close_local: time | None
    override_name: str | None = None
    completeness_status: str = "SAMPLE_DEFAULT"
    coverage_known: bool = True
    override_type: str | None = None


@dataclass(frozen=True, slots=True)
class CalendarImportSummary:
    """Result of importing maintainable exchange calendar overrides and coverage."""

    calendar_code: str
    version: str
    completeness_status: str
    coverage_start_date: date | None
    coverage_end_date: date | None
    overrides_upserted: int
    verification_source: str | None = None


def validate_timezone_name(tz_name: str) -> ZoneInfo:
    """Validate an IANA timezone name."""
    try:
        return ZoneInfo(tz_name)
    except ZoneInfoNotFoundError as exc:
        raise DomainValidationError(f"Unknown IANA timezone '{tz_name}'.") from exc


def compute_calendar_session_minutes(cal: TradingCalendarModel) -> int:
    """Compute regular daily session duration in minutes from exchange open/close."""
    open_mins = cal.session_open_local.hour * 60 + cal.session_open_local.minute
    close_mins = cal.session_close_local.hour * 60 + cal.session_close_local.minute
    duration = close_mins - open_mins
    if duration <= 0:
        raise DomainValidationError(
            f"Calendar '{cal.code}' has invalid session hours "
            f"{cal.session_open_local}..{cal.session_close_local}."
        )
    return duration


class MarketCalendarService:
    """Database-backed maintainable exchange calendar and session evaluator."""

    def seed_defaults(self, session: Session) -> None:
        """Idempotently seed default exchange calendars and baseline holidays."""
        for cal in DEFAULT_CALENDARS:
            existing = session.get(TradingCalendarModel, cal.code)
            if existing is None:
                session.add(
                    TradingCalendarModel(
                        code=cal.code,
                        exchange=cal.exchange,
                        timezone=cal.timezone,
                        session_open_local=cal.session_open_local,
                        session_close_local=cal.session_close_local,
                        trading_weekdays=list(cal.trading_weekdays),
                        version=cal.version,
                        coverage_start_date=cal.coverage_start_date,
                        coverage_end_date=cal.coverage_end_date,
                        completeness_status=cal.completeness_status,
                    )
                )
            elif existing.coverage_start_date is None and existing.coverage_end_date is None:
                existing.coverage_start_date = cal.coverage_start_date
                existing.coverage_end_date = cal.coverage_end_date
                existing.completeness_status = cal.completeness_status
        session.flush()

        for ov in DEFAULT_CALENDAR_OVERRIDES:
            stmt = select(CalendarOverrideModel).where(
                CalendarOverrideModel.calendar_code == ov.calendar_code,
                CalendarOverrideModel.session_date == ov.session_date,
            )
            if session.execute(stmt).scalar_one_or_none() is None:
                ov_type = ov.override_type or ("HOLIDAY" if ov.is_closed else "SPECIAL_SESSION")
                session.add(
                    CalendarOverrideModel(
                        calendar_code=ov.calendar_code,
                        session_date=ov.session_date,
                        name=ov.name,
                        override_type=ov_type,
                        is_closed=ov.is_closed,
                        open_local=ov.open_local,
                        close_local=ov.close_local,
                        version=ov.version,
                    )
                )
        session.flush()

    def get_calendar(self, session: Session, calendar_code: str) -> TradingCalendarModel:
        """Return calendar definition or raise ResourceNotFoundError."""
        cal = session.get(TradingCalendarModel, calendar_code.strip().upper())
        if cal is None:
            raise ResourceNotFoundError(f"Trading calendar '{calendar_code}' not found.")
        return cal

    def upsert_override(
        self,
        session: Session,
        override: MarketCalendarOverride,
    ) -> CalendarOverrideModel:
        """Create or update a holiday, emergency closure, early close, or special session."""
        cal = self.get_calendar(session, override.calendar_code)
        clean_name = override.name.strip()
        clean_version = override.version.strip()
        if not clean_name:
            raise DomainValidationError("Calendar override name cannot be empty.")
        if not clean_version:
            raise DomainValidationError("Calendar override version cannot be empty.")

        raw_type = override.override_type or (
            "HOLIDAY" if override.is_closed else "SPECIAL_SESSION"
        )
        ov_type = raw_type.strip().upper()
        if ov_type not in VALID_OVERRIDE_TYPES:
            valid = sorted(VALID_OVERRIDE_TYPES)
            raise DomainValidationError(
                f"Invalid override_type '{override.override_type}'; expected one of {valid}."
            )

        is_closed = override.is_closed
        open_local = override.open_local
        close_local = override.close_local

        if ov_type in {"HOLIDAY", "EMERGENCY_CLOSURE"}:
            if not is_closed:
                raise DomainValidationError(f"{ov_type} override must have is_closed=True.")
            if open_local is not None or close_local is not None:
                raise DomainValidationError(
                    f"{ov_type} closed override cannot specify open_local or close_local."
                )
        else:
            if is_closed:
                raise DomainValidationError(f"{ov_type} override must have is_closed=False.")
            if ov_type == "EARLY_CLOSE":
                if close_local is None:
                    raise DomainValidationError("EARLY_CLOSE override must specify close_local.")
                open_local = open_local or cal.session_open_local
                if open_local >= close_local:
                    raise DomainValidationError(
                        "Session override open_local must precede close_local."
                    )
                if close_local >= cal.session_close_local:
                    raise DomainValidationError(
                        f"EARLY_CLOSE close_local ({close_local}) must precede "
                        f"regular close ({cal.session_close_local})."
                    )
            else:
                if open_local is None or close_local is None:
                    raise DomainValidationError(
                        "SPECIAL_SESSION override must specify both open_local and close_local."
                    )
                if open_local >= close_local:
                    raise DomainValidationError(
                        "Session override open_local must precede close_local."
                    )

        stmt = select(CalendarOverrideModel).where(
            CalendarOverrideModel.calendar_code == cal.code,
            CalendarOverrideModel.session_date == override.session_date,
        )
        existing = session.execute(stmt).scalar_one_or_none()
        if existing is not None:
            existing.name = clean_name
            existing.override_type = ov_type
            existing.is_closed = is_closed
            existing.open_local = open_local
            existing.close_local = close_local
            existing.version = clean_version
            session.flush()
            return existing

        model = CalendarOverrideModel(
            calendar_code=cal.code,
            session_date=override.session_date,
            name=clean_name,
            override_type=ov_type,
            is_closed=is_closed,
            open_local=open_local,
            close_local=close_local,
            version=clean_version,
        )
        session.add(model)
        session.flush()
        return model

    def import_calendar_schedule(
        self,
        session: Session,
        *,
        calendar_code: str,
        version: str,
        completeness_status: str,
        coverage_start_date: date,
        coverage_end_date: date,
        overrides: list[MarketCalendarOverride],
        verification_source: str | None = None,
    ) -> CalendarImportSummary:
        """Atomically import verified calendar coverage and holiday/session overrides."""
        cal = self.get_calendar(session, calendar_code)
        norm_status = completeness_status.strip().upper()
        if norm_status not in VALID_COMPLETENESS_STATUSES:
            raise DomainValidationError(
                f"Invalid completeness_status '{completeness_status}'; "
                "expected COMPLETE or SAMPLE_DEFAULT."
            )
        if coverage_start_date > coverage_end_date:
            raise DomainValidationError("coverage_start_date cannot exceed coverage_end_date.")

        clean_version = version.strip()
        if not clean_version:
            raise DomainValidationError("Calendar version cannot be empty.")

        clean_source = (verification_source or "").strip()
        if norm_status == "COMPLETE":
            if not overrides:
                raise DomainValidationError(
                    "Cannot mark calendar completeness_status='COMPLETE' with an empty override "
                    "schedule; supply verified exchange holiday/session overrides or keep "
                    "'SAMPLE_DEFAULT'."
                )
            if len(clean_source) < 3 or clean_source.lower() in _UNVERIFIED_CALENDAR_SOURCES:
                raise DomainValidationError(
                    "Cannot mark calendar completeness_status='COMPLETE' without a verified "
                    "verification_source (e.g. official exchange holiday circular reference)."
                )

        seen_dates: set[date] = set()
        for ov in overrides:
            if ov.calendar_code.strip().upper() != cal.code:
                raise DomainValidationError(
                    f"Override calendar_code '{ov.calendar_code}' "
                    f"does not match target '{cal.code}'."
                )
            if ov.session_date in seen_dates:
                raise DomainValidationError(
                    f"Duplicate override date {ov.session_date.isoformat()} in calendar import."
                )
            seen_dates.add(ov.session_date)
            if ov.session_date < coverage_start_date or ov.session_date > coverage_end_date:
                raise DomainValidationError(
                    f"Override date {ov.session_date} lies outside declared coverage "
                    f"[{coverage_start_date}, {coverage_end_date}]."
                )

        if (
            cal.completeness_status == "COMPLETE"
            and norm_status == "COMPLETE"
            and cal.coverage_start_date is not None
            and cal.coverage_end_date is not None
        ):
            if coverage_start_date > cal.coverage_end_date + timedelta(
                days=1
            ) or coverage_end_date < cal.coverage_start_date - timedelta(days=1):
                raise DomainValidationError(
                    f"Non-contiguous COMPLETE coverage "
                    f"[{coverage_start_date}, {coverage_end_date}] leaves an unverified gap "
                    f"against existing [{cal.coverage_start_date}, {cal.coverage_end_date}]."
                )
            cal.coverage_start_date = min(cal.coverage_start_date, coverage_start_date)
            cal.coverage_end_date = max(cal.coverage_end_date, coverage_end_date)
        else:
            cal.coverage_start_date = coverage_start_date
            cal.coverage_end_date = coverage_end_date

        cal.version = clean_version
        cal.completeness_status = norm_status
        cal.updated_at = datetime.now(UTC)

        count = 0
        for ov in overrides:
            self.upsert_override(
                session,
                MarketCalendarOverride(
                    calendar_code=cal.code,
                    session_date=ov.session_date,
                    name=ov.name,
                    override_type=ov.override_type,
                    is_closed=ov.is_closed,
                    open_local=ov.open_local,
                    close_local=ov.close_local,
                    version=ov.version or clean_version,
                ),
            )
            count += 1

        session.flush()
        return CalendarImportSummary(
            calendar_code=cal.code,
            version=cal.version,
            completeness_status=cal.completeness_status,
            coverage_start_date=cal.coverage_start_date,
            coverage_end_date=cal.coverage_end_date,
            overrides_upserted=count,
            verification_source=clean_source or None,
        )

    def import_overrides_from_payload(
        self,
        session: Session,
        *,
        calendar_code: str,
        fmt: str,
        payload_text: str,
        version: str,
        completeness_status: str,
        coverage_start_date: date,
        coverage_end_date: date,
        verification_source: str | None = None,
    ) -> CalendarImportSummary:
        """Parse maintainable CSV or JSON holiday/override payload and import it."""
        norm_fmt = fmt.strip().lower()
        overrides: list[MarketCalendarOverride] = []

        if norm_fmt == "json":
            try:
                raw_items = json.loads(payload_text)
            except json.JSONDecodeError as exc:
                raise DomainValidationError(f"Malformed calendar JSON payload: {exc.msg}.") from exc
            if not isinstance(raw_items, list):
                raise DomainValidationError("Calendar JSON import must be an array of overrides.")
            for idx, item in enumerate(raw_items, start=1):
                if not isinstance(item, dict):
                    raise DomainValidationError("Each JSON override item must be an object.")
                if "session_date" not in item or "name" not in item:
                    raise DomainValidationError(
                        f"JSON item {idx} must contain 'session_date' and 'name'."
                    )
                ov_type = str(item.get("override_type", "HOLIDAY")).strip().upper()
                if "is_closed" in item:
                    if not isinstance(item["is_closed"], bool):
                        raise DomainValidationError(
                            f"JSON item {idx} 'is_closed' must be a JSON boolean."
                        )
                    is_closed = item["is_closed"]
                else:
                    is_closed = ov_type in {"HOLIDAY", "EMERGENCY_CLOSURE"}
                try:
                    parsed_date = date.fromisoformat(str(item["session_date"]))
                    open_local = (
                        time.fromisoformat(str(item["open_local"]))
                        if item.get("open_local") is not None
                        else None
                    )
                    close_local = (
                        time.fromisoformat(str(item["close_local"]))
                        if item.get("close_local") is not None
                        else None
                    )
                except ValueError as exc:
                    raise DomainValidationError(
                        f"Invalid date or time format in JSON item {idx}: {exc}"
                    ) from exc

                overrides.append(
                    MarketCalendarOverride(
                        calendar_code=calendar_code.upper(),
                        session_date=parsed_date,
                        name=str(item["name"]),
                        override_type=ov_type,
                        is_closed=is_closed,
                        open_local=open_local,
                        close_local=close_local,
                        version=str(item.get("version") or version),
                    )
                )
        elif norm_fmt == "csv":
            reader = csv.DictReader(io.StringIO(payload_text.strip()))
            required = {"session_date", "name"}
            if reader.fieldnames is None or not required.issubset(set(reader.fieldnames)):
                raise DomainValidationError(
                    "Calendar CSV import requires 'session_date' and 'name' columns."
                )
            for row_idx, row in enumerate(reader, start=1):
                if None in row:
                    raise DomainValidationError(f"Malformed CSV columns on calendar row {row_idx}.")
                raw_date = (row.get("session_date") or "").strip()
                raw_name = (row.get("name") or "").strip()
                if not raw_date or not raw_name:
                    raise DomainValidationError(
                        f"Calendar CSV row {row_idx} missing session_date or name."
                    )
                ov_type = (row.get("override_type") or "HOLIDAY").strip().upper()
                raw_closed = (row.get("is_closed") or "").strip().lower()
                if raw_closed:
                    if raw_closed in {"true", "1", "yes"}:
                        is_closed = True
                    elif raw_closed in {"false", "0", "no"}:
                        is_closed = False
                    else:
                        raise DomainValidationError(
                            f"Calendar CSV row {row_idx} invalid is_closed value '{raw_closed}'."
                        )
                else:
                    is_closed = ov_type in {"HOLIDAY", "EMERGENCY_CLOSURE"}
                try:
                    parsed_date = date.fromisoformat(raw_date)
                    open_local = (
                        time.fromisoformat(row["open_local"].strip())
                        if (row.get("open_local") or "").strip()
                        else None
                    )
                    close_local = (
                        time.fromisoformat(row["close_local"].strip())
                        if (row.get("close_local") or "").strip()
                        else None
                    )
                except ValueError as exc:
                    raise DomainValidationError(
                        f"Invalid date or time format on CSV row {row_idx}: {exc}"
                    ) from exc

                overrides.append(
                    MarketCalendarOverride(
                        calendar_code=calendar_code.upper(),
                        session_date=parsed_date,
                        name=raw_name,
                        override_type=ov_type,
                        is_closed=is_closed,
                        open_local=open_local,
                        close_local=close_local,
                        version=(row.get("version") or version).strip(),
                    )
                )
        else:
            raise DomainValidationError("Unsupported calendar import format; use 'json' or 'csv'.")

        return self.import_calendar_schedule(
            session,
            calendar_code=calendar_code,
            version=version,
            completeness_status=completeness_status,
            coverage_start_date=coverage_start_date,
            coverage_end_date=coverage_end_date,
            overrides=overrides,
            verification_source=verification_source,
        )

    def evaluate_session(
        self,
        session: Session,
        calendar_code: str,
        at_utc: datetime | None = None,
        *,
        require_complete_coverage: bool = False,
    ) -> CalendarSessionStatus:
        """Determine whether an exchange calendar is open, failing closed on unknown coverage."""
        now_utc = at_utc or datetime.now(UTC)
        if now_utc.tzinfo is None:
            raise DomainValidationError("Calendar evaluation timestamp must be timezone-aware.")
        utc_ts = now_utc.astimezone(UTC)

        cal = self.get_calendar(session, calendar_code)
        tz = validate_timezone_name(cal.timezone)
        local_dt = utc_ts.astimezone(tz)
        local_date = local_dt.date()
        local_time = local_dt.time().replace(tzinfo=None)

        coverage_known = (
            cal.coverage_start_date is not None
            and cal.coverage_end_date is not None
            and cal.coverage_start_date <= local_date <= cal.coverage_end_date
        )
        if not coverage_known:
            return CalendarSessionStatus(
                calendar_code=cal.code,
                exchange=cal.exchange,
                timezone=cal.timezone,
                calendar_version=cal.version,
                evaluated_at_utc=utc_ts,
                local_timestamp=local_dt,
                is_open=False,
                reason=(
                    f"Calendar coverage unknown for {local_date.isoformat()} "
                    f"(verified range: {cal.coverage_start_date} to {cal.coverage_end_date}); "
                    "failing closed."
                ),
                session_open_local=None,
                session_close_local=None,
                completeness_status=cal.completeness_status,
                coverage_known=False,
            )

        if require_complete_coverage and cal.completeness_status != "COMPLETE":
            return CalendarSessionStatus(
                calendar_code=cal.code,
                exchange=cal.exchange,
                timezone=cal.timezone,
                calendar_version=cal.version,
                evaluated_at_utc=utc_ts,
                local_timestamp=local_dt,
                is_open=False,
                reason=(
                    f"Calendar '{cal.code}' has completeness_status='{cal.completeness_status}' "
                    "(not 'COMPLETE'); failing closed."
                ),
                session_open_local=None,
                session_close_local=None,
                completeness_status=cal.completeness_status,
                coverage_known=True,
            )

        stmt = select(CalendarOverrideModel).where(
            CalendarOverrideModel.calendar_code == cal.code,
            CalendarOverrideModel.session_date == local_date,
        )
        override = session.execute(stmt).scalar_one_or_none()
        if override is not None:
            if override.is_closed:
                return CalendarSessionStatus(
                    calendar_code=cal.code,
                    exchange=cal.exchange,
                    timezone=cal.timezone,
                    calendar_version=override.version,
                    evaluated_at_utc=utc_ts,
                    local_timestamp=local_dt,
                    is_open=False,
                    reason=f"Closed ({override.override_type}): {override.name}.",
                    session_open_local=None,
                    session_close_local=None,
                    override_name=override.name,
                    completeness_status=cal.completeness_status,
                    coverage_known=True,
                    override_type=override.override_type,
                )
            open_t = override.open_local or cal.session_open_local
            close_t = override.close_local or cal.session_close_local
            is_open = open_t <= local_time < close_t
            return CalendarSessionStatus(
                calendar_code=cal.code,
                exchange=cal.exchange,
                timezone=cal.timezone,
                calendar_version=override.version,
                evaluated_at_utc=utc_ts,
                local_timestamp=local_dt,
                is_open=is_open,
                reason=(
                    f"{override.override_type} open ({override.name})."
                    if is_open
                    else f"Outside {override.override_type} hours ({override.name})."
                ),
                session_open_local=open_t,
                session_close_local=close_t,
                override_name=override.name,
                completeness_status=cal.completeness_status,
                coverage_known=True,
                override_type=override.override_type,
            )

        if local_dt.weekday() not in cal.trading_weekdays:
            return CalendarSessionStatus(
                calendar_code=cal.code,
                exchange=cal.exchange,
                timezone=cal.timezone,
                calendar_version=cal.version,
                evaluated_at_utc=utc_ts,
                local_timestamp=local_dt,
                is_open=False,
                reason="Closed on non-trading weekday/weekend.",
                session_open_local=None,
                session_close_local=None,
                completeness_status=cal.completeness_status,
                coverage_known=True,
            )

        is_open = cal.session_open_local <= local_time < cal.session_close_local
        return CalendarSessionStatus(
            calendar_code=cal.code,
            exchange=cal.exchange,
            timezone=cal.timezone,
            calendar_version=cal.version,
            evaluated_at_utc=utc_ts,
            local_timestamp=local_dt,
            is_open=is_open,
            reason="Regular trading session open." if is_open else "Outside regular trading hours.",
            session_open_local=cal.session_open_local,
            session_close_local=cal.session_close_local,
            completeness_status=cal.completeness_status,
            coverage_known=True,
        )
