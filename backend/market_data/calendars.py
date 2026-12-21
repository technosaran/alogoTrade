"""Versioned exchange trading calendars with DST, holidays, and special sessions."""

from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.core.domain import MarketCalendarOverride, TradingCalendarSpec
from backend.core.exceptions import DomainValidationError, ResourceNotFoundError
from backend.storage.models.calendars import CalendarOverrideModel, TradingCalendarModel

DEFAULT_CALENDAR_VERSION = "2026.1"

DEFAULT_CALENDARS: tuple[TradingCalendarSpec, ...] = (
    TradingCalendarSpec(
        code="NSE_CASH",
        exchange="NSE",
        timezone="Asia/Kolkata",
        session_open_local=time(9, 15),
        session_close_local=time(15, 30),
        trading_weekdays=(0, 1, 2, 3, 4),
        version=DEFAULT_CALENDAR_VERSION,
    ),
    TradingCalendarSpec(
        code="BSE_CASH",
        exchange="BSE",
        timezone="Asia/Kolkata",
        session_open_local=time(9, 15),
        session_close_local=time(15, 30),
        trading_weekdays=(0, 1, 2, 3, 4),
        version=DEFAULT_CALENDAR_VERSION,
    ),
    TradingCalendarSpec(
        code="NYSE_CASH",
        exchange="NYSE",
        timezone="America/New_York",
        session_open_local=time(9, 30),
        session_close_local=time(16, 0),
        trading_weekdays=(0, 1, 2, 3, 4),
        version=DEFAULT_CALENDAR_VERSION,
    ),
    TradingCalendarSpec(
        code="NASDAQ_CASH",
        exchange="NASDAQ",
        timezone="America/New_York",
        session_open_local=time(9, 30),
        session_close_local=time(16, 0),
        trading_weekdays=(0, 1, 2, 3, 4),
        version=DEFAULT_CALENDAR_VERSION,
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


def validate_timezone_name(tz_name: str) -> ZoneInfo:
    """Validate an IANA timezone name."""
    try:
        return ZoneInfo(tz_name)
    except ZoneInfoNotFoundError as exc:
        raise DomainValidationError(f"Unknown IANA timezone '{tz_name}'.") from exc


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
                    )
                )
        session.flush()

        for ov in DEFAULT_CALENDAR_OVERRIDES:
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
        """Create or update a holiday, exceptional closure, or special session override."""
        self.get_calendar(session, override.calendar_code)
        if not override.is_closed:
            if override.open_local is None or override.close_local is None:
                raise DomainValidationError(
                    "Special open sessions must specify both open_local and close_local."
                )
            if override.open_local >= override.close_local:
                raise DomainValidationError("Special session open_local must precede close_local.")

        stmt = select(CalendarOverrideModel).where(
            CalendarOverrideModel.calendar_code == override.calendar_code.upper(),
            CalendarOverrideModel.session_date == override.session_date,
        )
        existing = session.execute(stmt).scalar_one_or_none()
        if existing is not None:
            existing.name = override.name
            existing.is_closed = override.is_closed
            existing.open_local = override.open_local
            existing.close_local = override.close_local
            existing.version = override.version
            session.flush()
            return existing

        model = CalendarOverrideModel(
            calendar_code=override.calendar_code.upper(),
            session_date=override.session_date,
            name=override.name,
            is_closed=override.is_closed,
            open_local=override.open_local,
            close_local=override.close_local,
            version=override.version,
        )
        session.add(model)
        session.flush()
        return model

    def evaluate_session(
        self,
        session: Session,
        calendar_code: str,
        at_utc: datetime | None = None,
    ) -> CalendarSessionStatus:
        """Determine whether an exchange calendar is open at the specified UTC timestamp."""
        now_utc = at_utc or datetime.now(UTC)
        if now_utc.tzinfo is None:
            raise DomainValidationError("Calendar evaluation timestamp must be timezone-aware.")
        utc_ts = now_utc.astimezone(UTC)

        cal = self.get_calendar(session, calendar_code)
        tz = validate_timezone_name(cal.timezone)
        local_dt = utc_ts.astimezone(tz)
        local_date = local_dt.date()
        local_time = local_dt.time().replace(tzinfo=None)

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
                    reason=f"Closed for {override.name}.",
                    session_open_local=None,
                    session_close_local=None,
                    override_name=override.name,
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
                    f"Special session open ({override.name})."
                    if is_open
                    else f"Outside special session hours ({override.name})."
                ),
                session_open_local=open_t,
                session_close_local=close_t,
                override_name=override.name,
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
        )
