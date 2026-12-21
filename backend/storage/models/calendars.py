"""Trading calendar and maintainable holiday/session override ORM models."""

from datetime import UTC, date, datetime, time
import uuid

from sqlalchemy import Boolean, Date, DateTime, ForeignKey, String, Time, UniqueConstraint, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from backend.storage.base import Base
from backend.storage.models.types import JSON_VARIANT_TYPE


class TradingCalendarModel(Base):
    """Exchange trading schedule definition in an explicit IANA timezone."""

    __tablename__ = "trading_calendars"

    code: Mapped[str] = mapped_column(String(32), primary_key=True)
    exchange: Mapped[str] = mapped_column(String(32), nullable=False)
    timezone: Mapped[str] = mapped_column(String(64), nullable=False)
    session_open_local: Mapped[time] = mapped_column(Time(), nullable=False)
    session_close_local: Mapped[time] = mapped_column(Time(), nullable=False)
    trading_weekdays: Mapped[list[int]] = mapped_column(JSON_VARIANT_TYPE, nullable=False)
    version: Mapped[str] = mapped_column(String(32), nullable=False)
    coverage_start_date: Mapped[date | None] = mapped_column(Date(), nullable=True)
    coverage_end_date: Mapped[date | None] = mapped_column(Date(), nullable=True)
    completeness_status: Mapped[str] = mapped_column(
        String(24), nullable=False, default="SAMPLE_DEFAULT"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )


class CalendarOverrideModel(Base):
    """Maintainable holiday, exceptional closure, or special session override."""

    __tablename__ = "calendar_overrides"
    __table_args__ = (UniqueConstraint("calendar_code", "session_date"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    calendar_code: Mapped[str] = mapped_column(
        String(32),
        ForeignKey("trading_calendars.code", ondelete="CASCADE"),
        nullable=False,
    )
    session_date: Mapped[date] = mapped_column(Date(), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    override_type: Mapped[str] = mapped_column(String(24), nullable=False, default="HOLIDAY")
    is_closed: Mapped[bool] = mapped_column(Boolean(), nullable=False, default=True)
    open_local: Mapped[time | None] = mapped_column(Time(), nullable=True)
    close_local: Mapped[time | None] = mapped_column(Time(), nullable=True)
    version: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )
