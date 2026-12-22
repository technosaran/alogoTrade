"""Trading calendar, holiday override, and immutable verification provenance models."""

from datetime import UTC, date, datetime, time
import uuid

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    String,
    Time,
    UniqueConstraint,
    Uuid,
    event,
)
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
    verification_status: Mapped[str] = mapped_column(
        String(24), nullable=False, default="SAMPLE_DEFAULT"
    )
    source_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    source_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    document_reference: Mapped[str | None] = mapped_column(String(255), nullable=True)
    source_document_checksum: Mapped[str | None] = mapped_column(String(64), nullable=True)
    verification_method: Mapped[str | None] = mapped_column(String(64), nullable=True)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    verification_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    imported_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    imported_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    verified_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    status_change_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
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


class CalendarVerificationHistoryModel(Base):
    """Append-only audit trail of calendar imports and verification status transitions."""

    __tablename__ = "calendar_verification_history"
    __table_args__ = (
        Index("ix_calendar_verification_history_code_recorded", "calendar_code", "recorded_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    calendar_code: Mapped[str] = mapped_column(
        String(32),
        ForeignKey("trading_calendars.code", ondelete="CASCADE"),
        nullable=False,
    )
    calendar_version: Mapped[str] = mapped_column(String(32), nullable=False)
    previous_status: Mapped[str | None] = mapped_column(String(24), nullable=True)
    new_status: Mapped[str] = mapped_column(String(24), nullable=False)
    coverage_start_date: Mapped[date | None] = mapped_column(Date(), nullable=True)
    coverage_end_date: Mapped[date | None] = mapped_column(Date(), nullable=True)
    source_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    source_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    document_reference: Mapped[str | None] = mapped_column(String(255), nullable=True)
    source_document_checksum: Mapped[str | None] = mapped_column(String(64), nullable=True)
    verification_method: Mapped[str | None] = mapped_column(String(64), nullable=True)
    actor: Mapped[str] = mapped_column(String(128), nullable=False)
    reason: Mapped[str] = mapped_column(String(500), nullable=False)
    imported_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    verification_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )


def _reject_calendar_history_mutation(_mapper: object, _connection: object, target: object) -> None:
    """Prevent ORM updates or deletes on append-only calendar verification history."""
    raise ValueError(
        f"{type(target).__name__} is immutable after persistence; "
        "record a new calendar verification transition instead."
    )


event.listen(
    CalendarVerificationHistoryModel,
    "before_update",
    _reject_calendar_history_mutation,
)
event.listen(
    CalendarVerificationHistoryModel,
    "before_delete",
    _reject_calendar_history_mutation,
)
