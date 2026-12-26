"""Versioned exchange trading calendars with DST, holidays, verification, and provenance."""

import csv
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
import io
import json
import re
from urllib.parse import urlparse
import uuid
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from backend.core.domain import MarketCalendarOverride, TradingCalendarSpec
from backend.core.exceptions import DomainValidationError, ResourceNotFoundError
from backend.storage.models.calendars import (
    CalendarOverrideModel,
    CalendarVerificationHistoryModel,
    TradingCalendarModel,
)

DEFAULT_CALENDAR_VERSION = "2026.1"
VALID_VERIFICATION_STATUSES: frozenset[str] = frozenset(
    {"SAMPLE_DEFAULT", "USER_ATTESTED", "VERIFIED"}
)
MANUAL_IMPORT_ALLOWED_STATUSES: frozenset[str] = frozenset({"USER_ATTESTED", "SAMPLE_DEFAULT"})
# Phase 2 does not integrate a paid or authenticated automated exchange calendar
# verification feed; caller-supplied checksums/URLs cannot grant VERIFIED status.
SUPPORTED_VERIFICATION_METHODS: frozenset[str] = frozenset()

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
        "self",
        "auto",
        "automatic",
    }
)
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")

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
        verification_status="SAMPLE_DEFAULT",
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
        verification_status="SAMPLE_DEFAULT",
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
        verification_status="SAMPLE_DEFAULT",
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
        verification_status="SAMPLE_DEFAULT",
    ),
    TradingCalendarSpec(
        code="LSE_CASH",
        exchange="LSE",
        timezone="Europe/London",
        session_open_local=time(8, 0),
        session_close_local=time(16, 30),
        trading_weekdays=(0, 1, 2, 3, 4),
        version=DEFAULT_CALENDAR_VERSION,
        coverage_start_date=date(2026, 1, 1),
        coverage_end_date=date(2026, 12, 31),
        verification_status="SAMPLE_DEFAULT",
    ),
    TradingCalendarSpec(
        code="FX_24X5",
        exchange="FX",
        timezone="UTC",
        session_open_local=time(0, 0),
        session_close_local=time(23, 59),
        trading_weekdays=(0, 1, 2, 3, 4),
        version=DEFAULT_CALENDAR_VERSION,
        coverage_start_date=date(2026, 1, 1),
        coverage_end_date=date(2026, 12, 31),
        verification_status="SAMPLE_DEFAULT",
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
        override_type="HOLIDAY",
    ),
    MarketCalendarOverride(
        calendar_code="NSE_CASH",
        session_date=date(2026, 8, 15),
        name="Independence Day",
        is_closed=True,
        version=DEFAULT_CALENDAR_VERSION,
        override_type="HOLIDAY",
    ),
    MarketCalendarOverride(
        calendar_code="NSE_CASH",
        session_date=date(2026, 10, 2),
        name="Mahatma Gandhi Jayanti",
        is_closed=True,
        version=DEFAULT_CALENDAR_VERSION,
        override_type="HOLIDAY",
    ),
    MarketCalendarOverride(
        calendar_code="NSE_CASH",
        session_date=date(2026, 11, 8),
        name="Diwali Muhurat Special Session (Sample)",
        is_closed=False,
        open_local=time(18, 0),
        close_local=time(19, 0),
        version=DEFAULT_CALENDAR_VERSION,
        override_type="SPECIAL_SESSION",
    ),
    MarketCalendarOverride(
        calendar_code="NSE_CASH",
        session_date=date(2026, 12, 25),
        name="Christmas",
        is_closed=True,
        version=DEFAULT_CALENDAR_VERSION,
        override_type="HOLIDAY",
    ),
    MarketCalendarOverride(
        calendar_code="BSE_CASH",
        session_date=date(2026, 1, 26),
        name="Republic Day",
        is_closed=True,
        version=DEFAULT_CALENDAR_VERSION,
        override_type="HOLIDAY",
    ),
    MarketCalendarOverride(
        calendar_code="BSE_CASH",
        session_date=date(2026, 8, 15),
        name="Independence Day",
        is_closed=True,
        version=DEFAULT_CALENDAR_VERSION,
        override_type="HOLIDAY",
    ),
    MarketCalendarOverride(
        calendar_code="BSE_CASH",
        session_date=date(2026, 10, 2),
        name="Mahatma Gandhi Jayanti",
        is_closed=True,
        version=DEFAULT_CALENDAR_VERSION,
        override_type="HOLIDAY",
    ),
    MarketCalendarOverride(
        calendar_code="BSE_CASH",
        session_date=date(2026, 11, 8),
        name="Diwali Muhurat Special Session (Sample)",
        is_closed=False,
        open_local=time(18, 0),
        close_local=time(19, 0),
        version=DEFAULT_CALENDAR_VERSION,
        override_type="SPECIAL_SESSION",
    ),
    MarketCalendarOverride(
        calendar_code="BSE_CASH",
        session_date=date(2026, 12, 25),
        name="Christmas",
        is_closed=True,
        version=DEFAULT_CALENDAR_VERSION,
        override_type="HOLIDAY",
    ),
    MarketCalendarOverride(
        calendar_code="LSE_CASH",
        session_date=date(2026, 1, 1),
        name="New Year's Day",
        is_closed=True,
        version=DEFAULT_CALENDAR_VERSION,
        override_type="HOLIDAY",
    ),
    MarketCalendarOverride(
        calendar_code="LSE_CASH",
        session_date=date(2026, 12, 25),
        name="Christmas Day",
        is_closed=True,
        version=DEFAULT_CALENDAR_VERSION,
        override_type="HOLIDAY",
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
    verification_status: str = "SAMPLE_DEFAULT"
    coverage_known: bool = True
    override_type: str | None = None
    source_name: str | None = None
    verification_method: str | None = None
    verified_at: datetime | None = None
    verification_expires_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class CalendarImportSummary:
    """Result of importing maintainable exchange calendar overrides and provenance."""

    calendar_code: str
    version: str
    previous_status: str
    verification_status: str
    coverage_start_date: date | None
    coverage_end_date: date | None
    overrides_upserted: int
    source_name: str | None
    source_url: str | None
    document_reference: str | None
    source_document_checksum: str | None
    verification_method: str | None
    imported_at: datetime
    imported_by: str
    reason: str


def is_order_expired_at(expires_at_utc: datetime | None, at_utc: datetime) -> bool:
    """Inclusive expiry boundary: expired whenever ``at_utc >= expires_at_utc``."""
    if expires_at_utc is None:
        return False
    exp_utc = (
        expires_at_utc.replace(tzinfo=UTC)
        if expires_at_utc.tzinfo is None
        else expires_at_utc.astimezone(UTC)
    )
    eval_utc = at_utc.replace(tzinfo=UTC) if at_utc.tzinfo is None else at_utc.astimezone(UTC)
    return eval_utc >= exp_utc


def validate_timezone_name(tz_name: str) -> ZoneInfo:
    """Validate an IANA timezone name."""
    try:
        return ZoneInfo(tz_name)
    except ZoneInfoNotFoundError as exc:
        raise DomainValidationError(f"Unknown IANA timezone '{tz_name}'.") from exc


def validate_source_url(raw_url: str | None) -> str | None:
    """Validate optional HTTP/HTTPS provenance URL (informational only, never proof)."""
    if raw_url is None:
        return None
    clean = raw_url.strip()
    if not clean:
        return None
    if len(clean) > 512 or any(ch.isspace() for ch in clean):
        raise DomainValidationError(
            "source_url must be <= 512 characters and contain no whitespace."
        )
    parsed = urlparse(clean)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        raise DomainValidationError("source_url must be a valid http:// or https:// URL.")
    if parsed.hostname is None or "." not in parsed.hostname:
        raise DomainValidationError("source_url must include a valid domain hostname.")
    return clean


def validate_sha256_checksum(raw_checksum: str | None) -> str | None:
    """Validate optional SHA-256 hex digest (accepts optional sha256: prefix)."""
    if raw_checksum is None:
        return None
    clean = raw_checksum.strip().lower()
    if not clean:
        return None
    if clean.startswith("sha256:"):
        clean = clean[len("sha256:") :].strip()
    if not _SHA256_HEX_RE.match(clean):
        raise DomainValidationError(
            "source_document_checksum must be a 64-character lowercase/hex SHA-256 digest."
        )
    return clean


def _ensure_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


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
    """Database-backed maintainable exchange calendar, verification provenance, and evaluator."""

    def seed_defaults(self, session: Session) -> None:
        """Idempotently seed default exchange calendars without altering attested/verified rows."""
        now_utc = datetime.now(UTC)
        dialect_name = session.get_bind().dialect.name
        reason = (
            "Seeded bundled 2026 baseline sample calendar "
            "(unverified; not suitable for VERIFIED market-hours enforcement)."
        )
        for cal in DEFAULT_CALENDARS:
            existing = session.get(TradingCalendarModel, cal.code)
            if existing is None:
                if dialect_name == "postgresql":
                    inserted_code = session.execute(
                        pg_insert(TradingCalendarModel)
                        .values(
                            code=cal.code,
                            exchange=cal.exchange,
                            timezone=cal.timezone,
                            session_open_local=cal.session_open_local,
                            session_close_local=cal.session_close_local,
                            trading_weekdays=list(cal.trading_weekdays),
                            version=cal.version,
                            coverage_start_date=cal.coverage_start_date,
                            coverage_end_date=cal.coverage_end_date,
                            verification_status="SAMPLE_DEFAULT",
                            source_name="Bundled Phase 1 Sample Calendar",
                            verification_method="BUNDLED_SAMPLE",
                            imported_at=now_utc,
                            imported_by="system",
                            status_change_reason=reason,
                            updated_at=now_utc,
                        )
                        .on_conflict_do_nothing(index_elements=["code"])
                        .returning(TradingCalendarModel.code)
                    ).scalar_one_or_none()
                    should_add_history = inserted_code is not None
                else:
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
                            verification_status="SAMPLE_DEFAULT",
                            source_name="Bundled Phase 1 Sample Calendar",
                            verification_method="BUNDLED_SAMPLE",
                            imported_at=now_utc,
                            imported_by="system",
                            status_change_reason=reason,
                            updated_at=now_utc,
                        )
                    )
                    session.flush()
                    should_add_history = True

                if should_add_history:
                    session.add(
                        CalendarVerificationHistoryModel(
                            calendar_code=cal.code,
                            calendar_version=cal.version,
                            previous_status=None,
                            new_status="SAMPLE_DEFAULT",
                            coverage_start_date=cal.coverage_start_date,
                            coverage_end_date=cal.coverage_end_date,
                            source_name="Bundled Phase 1 Sample Calendar",
                            verification_method="BUNDLED_SAMPLE",
                            actor="system",
                            reason=reason,
                            imported_at=now_utc,
                            recorded_at=now_utc,
                        )
                    )
            elif (
                existing.verification_status == "SAMPLE_DEFAULT"
                and existing.coverage_start_date is None
                and existing.coverage_end_date is None
            ):
                existing.coverage_start_date = cal.coverage_start_date
                existing.coverage_end_date = cal.coverage_end_date
        session.flush()

        for ov in DEFAULT_CALENDAR_OVERRIDES:
            ov_type = ov.override_type or ("HOLIDAY" if ov.is_closed else "SPECIAL_SESSION")
            if dialect_name == "postgresql":
                session.execute(
                    pg_insert(CalendarOverrideModel)
                    .values(
                        id=uuid.uuid4(),
                        calendar_code=ov.calendar_code,
                        session_date=ov.session_date,
                        name=ov.name,
                        override_type=ov_type,
                        is_closed=ov.is_closed,
                        open_local=ov.open_local,
                        close_local=ov.close_local,
                        version=ov.version,
                        created_at=now_utc,
                    )
                    .on_conflict_do_nothing(index_elements=["calendar_code", "session_date"])
                )
            else:
                stmt = select(CalendarOverrideModel).where(
                    CalendarOverrideModel.calendar_code == ov.calendar_code,
                    CalendarOverrideModel.session_date == ov.session_date,
                )
                if session.execute(stmt).scalar_one_or_none() is None:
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

    def list_calendars(self, session: Session) -> list[TradingCalendarModel]:
        """List all persisted trading calendars ordered by code."""
        return list(
            session.execute(select(TradingCalendarModel).order_by(TradingCalendarModel.code))
            .scalars()
            .all()
        )

    def list_verification_history(
        self,
        session: Session,
        calendar_code: str,
        *,
        limit: int = 50,
    ) -> list[CalendarVerificationHistoryModel]:
        """Return reverse-chronological verification history for a calendar."""
        cal = self.get_calendar(session, calendar_code)
        stmt = (
            select(CalendarVerificationHistoryModel)
            .where(CalendarVerificationHistoryModel.calendar_code == cal.code)
            .order_by(CalendarVerificationHistoryModel.recorded_at.desc())
            .limit(limit)
        )
        return list(session.execute(stmt).scalars().all())

    def list_overrides(
        self,
        session: Session,
        calendar_code: str,
        *,
        start_date: date | None = None,
        end_date: date | None = None,
        limit: int = 200,
    ) -> list[CalendarOverrideModel]:
        """Return calendar holiday/early-close/special-session overrides read-only."""
        clean_code = calendar_code.strip().upper()
        db_cal = session.get(TradingCalendarModel, clean_code)
        default_cal = next((c for c in DEFAULT_CALENDARS if c.code == clean_code), None)
        if db_cal is None and default_cal is None:
            raise ResourceNotFoundError(f"Trading calendar '{calendar_code}' not found.")

        persisted: list[CalendarOverrideModel] = []
        if db_cal is not None:
            stmt = select(CalendarOverrideModel).where(
                CalendarOverrideModel.calendar_code == db_cal.code
            )
            if start_date is not None:
                stmt = stmt.where(CalendarOverrideModel.session_date >= start_date)
            if end_date is not None:
                stmt = stmt.where(CalendarOverrideModel.session_date <= end_date)
            persisted = list(
                session.execute(stmt.order_by(CalendarOverrideModel.session_date.asc()))
                .scalars()
                .all()
            )

        by_date: dict[date, CalendarOverrideModel] = {row.session_date: row for row in persisted}
        if db_cal is None or db_cal.verification_status == "SAMPLE_DEFAULT":
            now_utc = datetime.now(UTC)
            for ov in DEFAULT_CALENDAR_OVERRIDES:
                if ov.calendar_code != clean_code or ov.session_date in by_date:
                    continue
                if start_date is not None and ov.session_date < start_date:
                    continue
                if end_date is not None and ov.session_date > end_date:
                    continue
                ov_type = ov.override_type or ("HOLIDAY" if ov.is_closed else "SPECIAL_SESSION")
                by_date[ov.session_date] = CalendarOverrideModel(
                    id=uuid.uuid5(
                        uuid.NAMESPACE_DNS, f"{clean_code}:{ov.session_date.isoformat()}"
                    ),
                    calendar_code=ov.calendar_code,
                    session_date=ov.session_date,
                    name=ov.name,
                    override_type=ov_type,
                    is_closed=ov.is_closed,
                    open_local=ov.open_local,
                    close_local=ov.close_local,
                    version=ov.version,
                    created_at=now_utc,
                )

        ordered = sorted(by_date.values(), key=lambda r: r.session_date)
        return ordered[:limit]

    def upsert_override(
        self,
        session: Session,
        override: MarketCalendarOverride,
        *,
        actor: str = "manual-operator",
        _from_schedule_import: bool = False,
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
            model = existing
        else:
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

        if not _from_schedule_import and cal.verification_status == "VERIFIED":
            now_utc = datetime.now(UTC)
            reason = (
                f"Manual override edit on {override.session_date.isoformat()} invalidated prior "
                "VERIFIED evidence; downgraded to USER_ATTESTED."
            )
            clean_actor = (actor or "manual-operator").strip() or "manual-operator"
            cal.verification_status = "USER_ATTESTED"
            cal.verification_method = "MANUAL_OVERRIDE_EDIT"
            cal.verified_at = None
            cal.verified_by = None
            cal.verification_expires_at = None
            cal.imported_at = now_utc
            cal.imported_by = clean_actor
            cal.status_change_reason = reason
            cal.updated_at = now_utc
            session.add(
                CalendarVerificationHistoryModel(
                    calendar_code=cal.code,
                    calendar_version=cal.version,
                    previous_status="VERIFIED",
                    new_status="USER_ATTESTED",
                    coverage_start_date=cal.coverage_start_date,
                    coverage_end_date=cal.coverage_end_date,
                    source_name=cal.source_name,
                    source_url=cal.source_url,
                    document_reference=cal.document_reference,
                    source_document_checksum=cal.source_document_checksum,
                    verification_method="MANUAL_OVERRIDE_EDIT",
                    actor=clean_actor,
                    reason=reason,
                    imported_at=now_utc,
                    recorded_at=now_utc,
                )
            )

        session.flush()
        return model

    def import_calendar_schedule(
        self,
        session: Session,
        *,
        calendar_code: str,
        version: str,
        coverage_start_date: date,
        coverage_end_date: date,
        overrides: list[MarketCalendarOverride],
        source_name: str | None = None,
        source_url: str | None = None,
        document_reference: str | None = None,
        source_document_checksum: str | None = None,
        actor: str = "manual-operator",
        reason: str | None = None,
        verification_status: str = "USER_ATTESTED",
        verification_source: str | None = None,
    ) -> CalendarImportSummary:
        """Atomically import a manual calendar schedule as USER_ATTESTED (never VERIFIED)."""
        cal = self.get_calendar(session, calendar_code)
        norm_status = verification_status.strip().upper()
        if norm_status in {"VERIFIED", "COMPLETE"}:
            raise DomainValidationError(
                f"Manual calendar import cannot declare verification_status='{norm_status}'. "
                "Manual imports produce 'USER_ATTESTED' calendars; only an explicitly supported "
                "verification workflow with recorded evidence can grant 'VERIFIED'."
            )
        if norm_status not in MANUAL_IMPORT_ALLOWED_STATUSES:
            raise DomainValidationError(
                f"Invalid manual import verification_status '{verification_status}'; "
                f"expected one of {sorted(MANUAL_IMPORT_ALLOWED_STATUSES)}."
            )
        if coverage_start_date > coverage_end_date:
            raise DomainValidationError("coverage_start_date cannot exceed coverage_end_date.")

        clean_version = version.strip()
        if not clean_version:
            raise DomainValidationError("Calendar version cannot be empty.")

        clean_source = (
            source_name if source_name is not None else verification_source or ""
        ).strip()
        clean_url = validate_source_url(source_url)
        clean_doc_ref = (document_reference or "").strip() or None
        clean_checksum = validate_sha256_checksum(source_document_checksum)
        clean_actor = actor.strip()
        if len(clean_actor) < 2:
            raise DomainValidationError("Importing actor cannot be empty.")
        clean_reason = (
            reason or "Manual calendar schedule import (user-attested provenance)."
        ).strip()
        if not clean_reason:
            raise DomainValidationError("Import reason cannot be empty.")

        if norm_status == "USER_ATTESTED":
            if not overrides:
                raise DomainValidationError(
                    "Cannot import a USER_ATTESTED calendar schedule with an empty override list; "
                    "supply exchange holiday/session overrides or use SAMPLE_DEFAULT."
                )
            if len(clean_source) < 3 or clean_source.lower() in _UNVERIFIED_CALENDAR_SOURCES:
                raise DomainValidationError(
                    "Manual calendar import requires an identifiable source_name "
                    "(e.g. 'Manual NSE Circular 2027-01'); note that supplying a source_name "
                    "or URL marks the calendar USER_ATTESTED, not VERIFIED."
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

        prev_status = cal.verification_status
        if (
            prev_status in {"USER_ATTESTED", "VERIFIED"}
            and norm_status == "USER_ATTESTED"
            and cal.coverage_start_date is not None
            and cal.coverage_end_date is not None
        ):
            if coverage_start_date > cal.coverage_end_date + timedelta(
                days=1
            ) or coverage_end_date < cal.coverage_start_date - timedelta(days=1):
                raise DomainValidationError(
                    f"Non-contiguous coverage [{coverage_start_date}, {coverage_end_date}] "
                    f"leaves an uncovered gap against existing "
                    f"[{cal.coverage_start_date}, {cal.coverage_end_date}]."
                )
            new_start = min(cal.coverage_start_date, coverage_start_date)
            new_end = max(cal.coverage_end_date, coverage_end_date)
        else:
            new_start = coverage_start_date
            new_end = coverage_end_date

        now_utc = datetime.now(UTC)
        method = "MANUAL_IMPORT" if norm_status == "USER_ATTESTED" else "BUNDLED_SAMPLE"

        cal.coverage_start_date = new_start
        cal.coverage_end_date = new_end
        cal.version = clean_version
        cal.verification_status = norm_status
        cal.source_name = clean_source or None
        cal.source_url = clean_url
        cal.document_reference = clean_doc_ref
        cal.source_document_checksum = clean_checksum
        cal.verification_method = method
        cal.verified_at = None
        cal.verified_by = None
        cal.verification_expires_at = None
        cal.imported_at = now_utc
        cal.imported_by = clean_actor
        cal.status_change_reason = clean_reason
        cal.updated_at = now_utc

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
                actor=clean_actor,
                _from_schedule_import=True,
            )
            count += 1

        session.add(
            CalendarVerificationHistoryModel(
                calendar_code=cal.code,
                calendar_version=cal.version,
                previous_status=prev_status,
                new_status=norm_status,
                coverage_start_date=cal.coverage_start_date,
                coverage_end_date=cal.coverage_end_date,
                source_name=cal.source_name,
                source_url=cal.source_url,
                document_reference=cal.document_reference,
                source_document_checksum=cal.source_document_checksum,
                verification_method=method,
                actor=clean_actor,
                reason=clean_reason,
                imported_at=now_utc,
                verified_at=None,
                verification_expires_at=None,
                recorded_at=now_utc,
            )
        )

        session.flush()
        return CalendarImportSummary(
            calendar_code=cal.code,
            version=cal.version,
            previous_status=prev_status,
            verification_status=cal.verification_status,
            coverage_start_date=cal.coverage_start_date,
            coverage_end_date=cal.coverage_end_date,
            overrides_upserted=count,
            source_name=cal.source_name,
            source_url=cal.source_url,
            document_reference=cal.document_reference,
            source_document_checksum=cal.source_document_checksum,
            verification_method=cal.verification_method,
            imported_at=now_utc,
            imported_by=clean_actor,
            reason=clean_reason,
        )

    def import_overrides_from_payload(
        self,
        session: Session,
        *,
        calendar_code: str,
        fmt: str,
        payload_text: str,
        version: str,
        coverage_start_date: date,
        coverage_end_date: date,
        source_name: str | None = None,
        source_url: str | None = None,
        document_reference: str | None = None,
        source_document_checksum: str | None = None,
        actor: str = "manual-operator",
        reason: str | None = None,
        verification_status: str = "USER_ATTESTED",
        verification_source: str | None = None,
    ) -> CalendarImportSummary:
        """Parse maintainable CSV or JSON holiday/override payload and import as USER_ATTESTED."""
        if len(payload_text.encode("utf-8")) > 5_000_000:
            raise DomainValidationError("Calendar override payload exceeds 5,000,000 byte limit.")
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
            coverage_start_date=coverage_start_date,
            coverage_end_date=coverage_end_date,
            overrides=overrides,
            source_name=source_name,
            source_url=source_url,
            document_reference=document_reference,
            source_document_checksum=source_document_checksum,
            actor=actor,
            reason=reason,
            verification_status=verification_status,
            verification_source=verification_source,
        )

    def check_verified_evidence(
        self,
        session: Session,
        cal: TradingCalendarModel,
        *,
        as_of_utc: datetime,
    ) -> tuple[bool, str]:
        """Refuse to treat sample or manual calendars as independently verified."""
        if cal.verification_status == "SAMPLE_DEFAULT":
            return (
                False,
                f"Calendar '{cal.code}' has verification_status='SAMPLE_DEFAULT' "
                "(bundled sample only) and cannot satisfy VERIFIED market-hours enforcement.",
            )
        if cal.verification_status == "USER_ATTESTED":
            return (
                False,
                f"Calendar '{cal.code}' has verification_status='USER_ATTESTED' "
                "(manual import only; caller-supplied metadata/checksums do not constitute "
                "independent verification) and cannot satisfy VERIFIED market-hours enforcement.",
            )
        if cal.verification_status != "VERIFIED":
            return (
                False,
                f"Calendar '{cal.code}' has unrecognized verification_status="
                f"'{cal.verification_status}'; failing closed.",
            )
        if not SUPPORTED_VERIFICATION_METHODS:
            return (
                False,
                f"Calendar '{cal.code}' cannot be trusted as VERIFIED: no independent "
                "automated exchange verification provider is enabled in Phase 2; failing closed.",
            )
        if (
            cal.coverage_start_date is None
            or cal.coverage_end_date is None
            or cal.coverage_start_date > cal.coverage_end_date
        ):
            return (
                False,
                f"Calendar '{cal.code}' lacks valid declared coverage bounds; failing closed.",
            )
        if cal.verification_method not in SUPPORTED_VERIFICATION_METHODS:
            return (
                False,
                f"Calendar '{cal.code}' verification evidence invalid "
                f"(unsupported method '{cal.verification_method}'); failing closed.",
            )
        if cal.verified_at is None or not (cal.source_name or "").strip():
            return (
                False,
                f"Calendar '{cal.code}' lacks recorded verified_at timestamp or source_name; "
                "failing closed.",
            )
        try:
            checksum = validate_sha256_checksum(cal.source_document_checksum)
        except DomainValidationError:
            checksum = None
        if checksum is None or (
            not (cal.document_reference or "").strip() and not (cal.source_url or "").strip()
        ):
            return (
                False,
                f"Calendar '{cal.code}' verification evidence incomplete (missing checksum or "
                "document reference/URL); failing closed.",
            )
        if cal.verification_expires_at is not None:
            exp_utc = _ensure_utc(cal.verification_expires_at)
            if exp_utc is not None and as_of_utc > exp_utc:
                return (
                    False,
                    f"Verification evidence for calendar '{cal.code}' expired at "
                    f"{exp_utc.isoformat()}; failing closed until re-verified.",
                )
        override_count = int(
            session.execute(
                select(func.count(CalendarOverrideModel.id)).where(
                    CalendarOverrideModel.calendar_code == cal.code
                )
            ).scalar_one()
        )
        if override_count < 1:
            return (
                False,
                f"Calendar '{cal.code}' has zero persisted overrides despite VERIFIED status; "
                "failing closed.",
            )
        return True, "Verified calendar evidence valid."

    def evaluate_session(
        self,
        session: Session,
        calendar_code: str,
        at_utc: datetime | None = None,
        *,
        require_verified_coverage: bool = False,
        require_complete_coverage: bool = False,
    ) -> CalendarSessionStatus:
        """Determine whether an exchange calendar is open, failing closed on unverified coverage."""
        now_utc = at_utc or datetime.now(UTC)
        if now_utc.tzinfo is None:
            raise DomainValidationError("Calendar evaluation timestamp must be timezone-aware.")
        utc_ts = now_utc.astimezone(UTC)
        enforce_verified = require_verified_coverage or require_complete_coverage

        cal = self.get_calendar(session, calendar_code)
        tz = validate_timezone_name(cal.timezone)
        local_dt = utc_ts.astimezone(tz)
        local_date = local_dt.date()
        local_time = local_dt.time().replace(tzinfo=None)
        verified_at_utc = _ensure_utc(cal.verified_at)
        expires_at_utc = _ensure_utc(cal.verification_expires_at)

        coverage_known = (
            cal.coverage_start_date is not None
            and cal.coverage_end_date is not None
            and cal.coverage_start_date <= cal.coverage_end_date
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
                    f"(declared range: {cal.coverage_start_date} to {cal.coverage_end_date}); "
                    "failing closed."
                ),
                session_open_local=None,
                session_close_local=None,
                verification_status=cal.verification_status,
                coverage_known=False,
                source_name=cal.source_name,
                verification_method=cal.verification_method,
                verified_at=verified_at_utc,
                verification_expires_at=expires_at_utc,
            )

        if enforce_verified:
            evidence_ok, evidence_reason = self.check_verified_evidence(
                session, cal, as_of_utc=utc_ts
            )
            if not evidence_ok:
                return CalendarSessionStatus(
                    calendar_code=cal.code,
                    exchange=cal.exchange,
                    timezone=cal.timezone,
                    calendar_version=cal.version,
                    evaluated_at_utc=utc_ts,
                    local_timestamp=local_dt,
                    is_open=False,
                    reason=evidence_reason,
                    session_open_local=None,
                    session_close_local=None,
                    verification_status=cal.verification_status,
                    coverage_known=True,
                    source_name=cal.source_name,
                    verification_method=cal.verification_method,
                    verified_at=verified_at_utc,
                    verification_expires_at=expires_at_utc,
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
                    verification_status=cal.verification_status,
                    coverage_known=True,
                    override_type=override.override_type,
                    source_name=cal.source_name,
                    verification_method=cal.verification_method,
                    verified_at=verified_at_utc,
                    verification_expires_at=expires_at_utc,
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
                verification_status=cal.verification_status,
                coverage_known=True,
                override_type=override.override_type,
                source_name=cal.source_name,
                verification_method=cal.verification_method,
                verified_at=verified_at_utc,
                verification_expires_at=expires_at_utc,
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
                verification_status=cal.verification_status,
                coverage_known=True,
                source_name=cal.source_name,
                verification_method=cal.verification_method,
                verified_at=verified_at_utc,
                verification_expires_at=expires_at_utc,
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
            verification_status=cal.verification_status,
            coverage_known=True,
            source_name=cal.source_name,
            verification_method=cal.verification_method,
            verified_at=verified_at_utc,
            verification_expires_at=expires_at_utc,
        )

    def compute_day_order_expiry_utc(
        self,
        session: Session,
        calendar_code: str,
        *,
        submitted_at_utc: datetime,
    ) -> datetime:
        """Compute exact UTC expiration timestamp for a DAY order on the instrument's calendar.

        Converts ``submitted_at_utc`` into the exchange's IANA timezone (DST-aware).
        If the submission falls on an active trading session before its local session close,
        the order expires at that session's close (respecting EARLY_CLOSE / SPECIAL_SESSION
        overrides). Otherwise, it scans forward up to 30 calendar days to the next active
        trading session's close, falling back to that date's regular session close if beyond.
        """
        if submitted_at_utc.tzinfo is None:
            raise DomainValidationError("submitted_at_utc must be timezone-aware.")
        utc_ts = submitted_at_utc.astimezone(UTC)
        cal = self.get_calendar(session, calendar_code)
        tz = validate_timezone_name(cal.timezone)
        local_dt = utc_ts.astimezone(tz)
        local_date = local_dt.date()
        local_time = local_dt.time().replace(tzinfo=None)

        overrides = {
            row.session_date: row
            for row in session.execute(
                select(CalendarOverrideModel).where(
                    CalendarOverrideModel.calendar_code == cal.code,
                    CalendarOverrideModel.session_date >= local_date,
                    CalendarOverrideModel.session_date <= local_date + timedelta(days=30),
                )
            )
            .scalars()
            .all()
        }

        for offset_days in range(31):
            candidate_date = local_date + timedelta(days=offset_days)
            ov = overrides.get(candidate_date)
            if ov is not None:
                if ov.is_closed:
                    continue
                close_local = ov.close_local or cal.session_close_local
            else:
                if candidate_date.weekday() not in cal.trading_weekdays:
                    continue
                close_local = cal.session_close_local

            if offset_days == 0 and local_time >= close_local:
                continue

            close_local_dt = datetime(
                candidate_date.year,
                candidate_date.month,
                candidate_date.day,
                close_local.hour,
                close_local.minute,
                close_local.second,
                tzinfo=tz,
            )
            return close_local_dt.astimezone(UTC)

        fallback_dt = datetime(
            local_date.year,
            local_date.month,
            local_date.day,
            cal.session_close_local.hour,
            cal.session_close_local.minute,
            cal.session_close_local.second,
            tzinfo=tz,
        )
        if fallback_dt.astimezone(UTC) <= utc_ts:
            fallback_dt = fallback_dt + timedelta(days=1)
        return fallback_dt.astimezone(UTC)


_BAR_TIMEFRAME_DELTAS: dict[str, timedelta] = {
    "1m": timedelta(minutes=1),
    "5m": timedelta(minutes=5),
    "15m": timedelta(minutes=15),
    "1h": timedelta(hours=1),
    "1d": timedelta(days=1),
}


def detect_bar_interval_gap(
    session: Session,
    *,
    cal: TradingCalendarModel,
    timeframe: str,
    last_bar_ts: datetime | None,
    current_bar_ts: datetime,
) -> tuple[bool, str | None, dict[str, object]]:
    """Detect missing trading bars vs normal weekends/holidays using declared calendars.

    Never invents or assumes calendar coverage: if coverage bounds are absent or do not
    cover [last_local_date, current_local_date], treats the interval as an unknown coverage gap.
    """
    if timeframe not in _BAR_TIMEFRAME_DELTAS:
        raise DomainValidationError(f"Unsupported market bar timeframe '{timeframe}'.")

    cur_utc = (
        current_bar_ts.replace(tzinfo=UTC)
        if current_bar_ts.tzinfo is None
        else current_bar_ts.astimezone(UTC)
    )
    tz = validate_timezone_name(cal.timezone)
    cur_local = cur_utc.astimezone(tz)
    cur_date = cur_local.date()

    if last_bar_ts is None:
        if (
            cal.coverage_start_date is None
            or cal.coverage_end_date is None
            or cur_date < cal.coverage_start_date
            or cur_date > cal.coverage_end_date
        ):
            reason = (
                f"Calendar '{cal.code}' coverage "
                f"({cal.coverage_start_date}..{cal.coverage_end_date}) does not cover "
                f"[{cur_date.isoformat()}]; failing closed on unknown holiday/session schedule."
            )
            return (
                True,
                reason,
                {
                    "type": "UNKNOWN_CALENDAR_COVERAGE",
                    "calendar_code": cal.code,
                    "interval_start": cur_utc.isoformat(),
                    "interval_end": cur_utc.isoformat(),
                },
            )
        return False, None, {"type": "FIRST_BAR"}

    last_utc = (
        last_bar_ts.replace(tzinfo=UTC)
        if last_bar_ts.tzinfo is None
        else last_bar_ts.astimezone(UTC)
    )
    last_local = last_utc.astimezone(tz)
    last_date = last_local.date()

    if (
        cal.coverage_start_date is None
        or cal.coverage_end_date is None
        or last_date < cal.coverage_start_date
        or cur_date > cal.coverage_end_date
    ):
        reason = (
            f"Calendar '{cal.code}' coverage "
            f"({cal.coverage_start_date}..{cal.coverage_end_date}) does not cover "
            f"[{last_date.isoformat()}..{cur_date.isoformat()}]; failing closed on unknown "
            "holiday/session schedule."
        )
        return (
            True,
            reason,
            {
                "type": "UNKNOWN_CALENDAR_COVERAGE",
                "calendar_code": cal.code,
                "interval_start": last_utc.isoformat(),
                "interval_end": cur_utc.isoformat(),
            },
        )

    overrides = {
        row.session_date: row
        for row in session.execute(
            select(CalendarOverrideModel).where(
                CalendarOverrideModel.calendar_code == cal.code,
                CalendarOverrideModel.session_date >= last_date,
                CalendarOverrideModel.session_date <= cur_date,
            )
        )
        .scalars()
        .all()
    }
    trading_weekdays = set(cal.trading_weekdays)

    def _session_bounds(day: date) -> tuple[bool, datetime | None, datetime | None]:
        ov = overrides.get(day)
        if ov is not None:
            if ov.is_closed:
                return False, None, None
            open_t = ov.open_local or cal.session_open_local
            close_t = ov.close_local or cal.session_close_local
        else:
            if day.weekday() not in trading_weekdays:
                return False, None, None
            open_t = cal.session_open_local
            close_t = cal.session_close_local
        open_dt = datetime(
            day.year, day.month, day.day, open_t.hour, open_t.minute, open_t.second, tzinfo=tz
        ).astimezone(UTC)
        close_dt = datetime(
            day.year,
            day.month,
            day.day,
            close_t.hour,
            close_t.minute,
            close_t.second,
            tzinfo=tz,
        ).astimezone(UTC)
        return True, open_dt, close_dt

    if timeframe == "1d":
        missing_dates: list[str] = []
        probe = last_date + timedelta(days=1)
        while probe < cur_date:
            is_open, _, _ = _session_bounds(probe)
            if is_open:
                missing_dates.append(probe.isoformat())
            probe += timedelta(days=1)
        if missing_dates:
            reason = (
                f"Missing daily session bar(s) between {last_date.isoformat()} and "
                f"{cur_date.isoformat()}: {missing_dates[:5]}."
            )
            return (
                True,
                reason,
                {
                    "type": "MISSING_DAILY_SESSION",
                    "missing_dates": missing_dates,
                    "missing_count": len(missing_dates),
                },
            )
        return False, None, {"type": "NONE"}

    step = _BAR_TIMEFRAME_DELTAS[timeframe]
    if last_date == cur_date:
        is_open, open_dt, close_dt = _session_bounds(last_date)
        diff = cur_utc - last_utc
        if is_open and diff > step:
            missing_slots: list[str] = []
            slot = last_utc + step
            while slot < cur_utc:
                if open_dt is not None and close_dt is not None and open_dt <= slot < close_dt:
                    missing_slots.append(slot.isoformat())
                slot += step
            if missing_slots:
                reason = (
                    f"Missing {len(missing_slots)} {timeframe} bar(s) between "
                    f"{last_utc.isoformat()} and {cur_utc.isoformat()}."
                )
                return (
                    True,
                    reason,
                    {
                        "type": "MISSING_INTRADAY_BARS",
                        "missing_count": len(missing_slots),
                        "missing_slots": missing_slots[:10],
                    },
                )
        return False, None, {"type": "NONE"}

    missing_dates_intra: list[str] = []
    last_open, _, last_close_dt = _session_bounds(last_date)
    if last_open and last_close_dt is not None and (last_close_dt - last_utc) > step:
        missing_dates_intra.append(f"{last_date.isoformat()} (trailing)")

    probe = last_date + timedelta(days=1)
    while probe < cur_date:
        mid_open, _, _ = _session_bounds(probe)
        if mid_open:
            missing_dates_intra.append(probe.isoformat())
        probe += timedelta(days=1)

    cur_open, cur_open_dt, _ = _session_bounds(cur_date)
    if cur_open and cur_open_dt is not None and (cur_utc - cur_open_dt) > step:
        missing_dates_intra.append(f"{cur_date.isoformat()} (opening)")

    if missing_dates_intra:
        reason = (
            f"Missing {timeframe} interval(s) across trading sessions: {missing_dates_intra[:5]}."
        )
        return (
            True,
            reason,
            {
                "type": "MISSING_INTRADAY_SESSIONS",
                "missing_windows": missing_dates_intra,
            },
        )
    return False, None, {"type": "NONE"}
