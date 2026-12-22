"""Versioned exchange trading calendars with DST, holidays, verification, and provenance."""

import csv
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
import io
import json
import re
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import func, select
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
SUPPORTED_VERIFICATION_METHODS: frozenset[str] = frozenset({"OFFICIAL_DOCUMENT_CHECKSUM"})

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


@dataclass(frozen=True, slots=True)
class CalendarVerificationSummary:
    """Result of completing an explicitly supported calendar verification workflow."""

    calendar_code: str
    version: str
    previous_status: str
    verification_status: str
    coverage_start_date: date
    coverage_end_date: date
    source_name: str
    source_url: str | None
    document_reference: str | None
    source_document_checksum: str
    verification_method: str
    verified_at: datetime
    verification_expires_at: datetime | None
    verified_by: str
    reason: str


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
        for cal in DEFAULT_CALENDARS:
            existing = session.get(TradingCalendarModel, cal.code)
            if existing is None:
                reason = (
                    "Seeded bundled 2026 baseline sample calendar "
                    "(unverified; not suitable for VERIFIED market-hours enforcement)."
                )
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

    def verify_calendar(
        self,
        session: Session,
        *,
        calendar_code: str,
        expected_version: str,
        coverage_start_date: date,
        coverage_end_date: date,
        verification_method: str,
        source_name: str,
        source_document_checksum: str,
        verified_by: str,
        reason: str,
        source_url: str | None = None,
        document_reference: str | None = None,
        verification_expires_at: datetime | None = None,
    ) -> CalendarVerificationSummary:
        """Grant VERIFIED status only via supported workflow with recorded document evidence."""
        cal = self.get_calendar(session, calendar_code)
        if cal.verification_status not in {"USER_ATTESTED", "VERIFIED"}:
            raise DomainValidationError(
                f"Cannot verify '{cal.code}' while status is '{cal.verification_status}'. "
                "Import a complete holiday/session schedule first so it becomes 'USER_ATTESTED'."
            )

        clean_method = verification_method.strip().upper()
        if clean_method not in SUPPORTED_VERIFICATION_METHODS:
            raise DomainValidationError(
                f"Unsupported verification_method '{verification_method}'; "
                f"supported methods: {sorted(SUPPORTED_VERIFICATION_METHODS)}."
            )

        clean_version = expected_version.strip()
        if clean_version != cal.version:
            raise DomainValidationError(
                f"Verification version mismatch for '{cal.code}': expected '{cal.version}', "
                f"got '{clean_version}'."
            )
        if coverage_start_date > coverage_end_date:
            raise DomainValidationError("coverage_start_date cannot exceed coverage_end_date.")
        if (
            cal.coverage_start_date != coverage_start_date
            or cal.coverage_end_date != coverage_end_date
        ):
            raise DomainValidationError(
                f"Verification coverage [{coverage_start_date}, {coverage_end_date}] must match "
                f"calendar declared coverage [{cal.coverage_start_date}, {cal.coverage_end_date}]."
            )

        override_count = int(
            session.execute(
                select(func.count(CalendarOverrideModel.id)).where(
                    CalendarOverrideModel.calendar_code == cal.code
                )
            ).scalar_one()
        )
        if override_count < 1:
            raise DomainValidationError(
                f"Cannot verify calendar '{cal.code}' with zero persisted "
                "holiday/session overrides."
            )

        clean_source = source_name.strip()
        if len(clean_source) < 3 or clean_source.lower() in _UNVERIFIED_CALENDAR_SOURCES:
            raise DomainValidationError(
                "Verification requires an identifiable official source_name."
            )
        clean_checksum = validate_sha256_checksum(source_document_checksum)
        if clean_checksum is None:
            raise DomainValidationError(
                "Verification requires a 64-character SHA-256 source_document_checksum."
            )
        clean_url = validate_source_url(source_url)
        clean_doc_ref = (document_reference or "").strip() or None
        if clean_url is None and clean_doc_ref is None:
            raise DomainValidationError(
                "Verification requires at least one of document_reference or valid source_url."
            )
        clean_actor = verified_by.strip()
        if len(clean_actor) < 3 or clean_actor.lower() in _UNVERIFIED_CALENDAR_SOURCES:
            raise DomainValidationError(
                "verified_by must identify the verifying operator or verification runner."
            )
        clean_reason = reason.strip()
        if len(clean_reason) < 5:
            raise DomainValidationError("Verification reason must be at least 5 characters.")

        now_utc = datetime.now(UTC)
        exp_utc: datetime | None = None
        if verification_expires_at is not None:
            if verification_expires_at.tzinfo is None:
                raise DomainValidationError(
                    "verification_expires_at must be a timezone-aware timestamp."
                )
            exp_utc = verification_expires_at.astimezone(UTC)
            if exp_utc <= now_utc:
                raise DomainValidationError("verification_expires_at must be in the future.")

        prev_status = cal.verification_status
        cal.verification_status = "VERIFIED"
        cal.source_name = clean_source
        cal.source_url = clean_url
        cal.document_reference = clean_doc_ref
        cal.source_document_checksum = clean_checksum
        cal.verification_method = clean_method
        cal.verified_at = now_utc
        cal.verification_expires_at = exp_utc
        cal.verified_by = clean_actor
        cal.status_change_reason = clean_reason
        cal.updated_at = now_utc

        session.add(
            CalendarVerificationHistoryModel(
                calendar_code=cal.code,
                calendar_version=cal.version,
                previous_status=prev_status,
                new_status="VERIFIED",
                coverage_start_date=cal.coverage_start_date,
                coverage_end_date=cal.coverage_end_date,
                source_name=clean_source,
                source_url=clean_url,
                document_reference=clean_doc_ref,
                source_document_checksum=clean_checksum,
                verification_method=clean_method,
                actor=clean_actor,
                reason=clean_reason,
                imported_at=cal.imported_at,
                verified_at=now_utc,
                verification_expires_at=exp_utc,
                recorded_at=now_utc,
            )
        )
        session.flush()
        return CalendarVerificationSummary(
            calendar_code=cal.code,
            version=cal.version,
            previous_status=prev_status,
            verification_status="VERIFIED",
            coverage_start_date=coverage_start_date,
            coverage_end_date=coverage_end_date,
            source_name=clean_source,
            source_url=clean_url,
            document_reference=clean_doc_ref,
            source_document_checksum=clean_checksum,
            verification_method=clean_method,
            verified_at=now_utc,
            verification_expires_at=exp_utc,
            verified_by=clean_actor,
            reason=clean_reason,
        )

    def check_verified_evidence(
        self,
        session: Session,
        cal: TradingCalendarModel,
        *,
        as_of_utc: datetime,
    ) -> tuple[bool, str]:
        """Verify that a calendar is genuinely VERIFIED with valid, non-expired evidence."""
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
                "(manual import only, not independently verified) and cannot satisfy VERIFIED "
                "market-hours enforcement.",
            )
        if cal.verification_status != "VERIFIED":
            return (
                False,
                f"Calendar '{cal.code}' has unrecognized verification_status="
                f"'{cal.verification_status}'; failing closed.",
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
