"""Instrument master ORM model."""

from datetime import UTC, datetime
from decimal import Decimal
import uuid

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    String,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column

from backend.storage.base import Base
from backend.storage.models.types import MONEY_NUMERIC


class InstrumentModel(Base):
    """Canonical registry of tradable instruments and precision rules."""

    __tablename__ = "instruments"
    __table_args__ = (
        UniqueConstraint("exchange", "symbol"),
        CheckConstraint("tick_size > 0", name="tick_size_positive"),
        CheckConstraint("lot_size > 0", name="lot_size_positive"),
        CheckConstraint(
            "base_currency IS NULL OR quote_currency IS NULL OR base_currency <> quote_currency",
            name="fx_distinct_currencies",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    symbol: Mapped[str] = mapped_column(String(64), nullable=False)
    exchange: Mapped[str] = mapped_column(String(32), nullable=False)
    region: Mapped[str] = mapped_column(String(16), nullable=False)
    asset_class: Mapped[str] = mapped_column(String(24), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    base_currency: Mapped[str | None] = mapped_column(String(3), nullable=True)
    quote_currency: Mapped[str | None] = mapped_column(String(3), nullable=True)
    tick_size: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    lot_size: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    calendar_code: Mapped[str] = mapped_column(
        String(32),
        ForeignKey("trading_calendars.code", ondelete="RESTRICT"),
        nullable=False,
    )
    timezone: Mapped[str] = mapped_column(String(64), nullable=False)
    isin: Mapped[str | None] = mapped_column(String(32), nullable=True)
    segment: Mapped[str] = mapped_column(String(32), nullable=False, default="CASH")
    is_active: Mapped[bool] = mapped_column(Boolean(), nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )
