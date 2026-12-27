"""Instrument master ORM model."""

from datetime import UTC, date, datetime
from decimal import Decimal
import uuid

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column

from backend.storage.base import Base
from backend.storage.models.types import MONEY_NUMERIC


class InstrumentModel(Base):
    """Canonical registry of tradable instruments, lifecycle state, and precision rules."""

    __tablename__ = "instruments"
    __table_args__ = (
        UniqueConstraint("exchange", "symbol"),
        CheckConstraint("tick_size > 0", name="tick_size_positive"),
        CheckConstraint("lot_size > 0", name="lot_size_positive"),
        CheckConstraint(
            "base_currency IS NULL OR quote_currency IS NULL OR base_currency <> quote_currency",
            name="fx_distinct_currencies",
        ),
        CheckConstraint(
            "lifecycle_status IN ('ACTIVE', 'SUSPENDED', 'DELISTED', 'MERGED', 'RENAMED')",
            name="instrument_lifecycle_status_valid",
        ),
        CheckConstraint(
            "option_type IS NULL OR option_type IN ('CE', 'PE', 'CALL', 'PUT')",
            name="instrument_option_type_valid",
        ),
        CheckConstraint(
            "strike_price IS NULL OR strike_price > 0",
            name="instrument_strike_positive",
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
    sector: Mapped[str | None] = mapped_column(String(64), nullable=True)
    industry: Mapped[str | None] = mapped_column(String(64), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean(), nullable=False, default=True)
    lifecycle_status: Mapped[str] = mapped_column(String(24), nullable=False, default="ACTIVE")
    underlying_symbol: Mapped[str | None] = mapped_column(String(64), nullable=True)
    expiry_date: Mapped[date | None] = mapped_column(Date(), nullable=True)
    strike_price: Mapped[Decimal | None] = mapped_column(MONEY_NUMERIC, nullable=True)
    option_type: Mapped[str | None] = mapped_column(String(8), nullable=True)
    delisted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )


class InstrumentProviderMappingModel(Base):
    """Maps canonical instruments to provider-specific symbols without cross-exchange collisions."""

    __tablename__ = "instrument_provider_mappings"
    __table_args__ = (
        UniqueConstraint(
            "provider",
            "provider_symbol",
            "effective_from",
            name="uq_inst_provider_mapping_symbol_eff",
        ),
        Index(
            "ix_inst_provider_mapping_lookup",
            "instrument_id",
            "provider",
            "is_active",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    instrument_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("instruments.id", ondelete="CASCADE"),
        nullable=False,
    )
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    provider_symbol: Mapped[str] = mapped_column(String(128), nullable=False)
    provider_exchange: Mapped[str | None] = mapped_column(String(64), nullable=True)
    effective_from: Mapped[date] = mapped_column(Date(), nullable=False)
    effective_to: Mapped[date | None] = mapped_column(Date(), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean(), nullable=False, default=True)
    is_primary: Mapped[bool] = mapped_column(Boolean(), nullable=False, default=True)
    notes: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )


class InstrumentSymbolHistoryModel(Base):
    """Append-only history of symbol changes, mergers, and delistings."""

    __tablename__ = "instrument_symbol_history"
    __table_args__ = (Index("ix_inst_symbol_history_lookup", "instrument_id", "effective_date"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    instrument_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("instruments.id", ondelete="CASCADE"),
        nullable=False,
    )
    exchange: Mapped[str] = mapped_column(String(32), nullable=False)
    old_symbol: Mapped[str] = mapped_column(String(64), nullable=False)
    new_symbol: Mapped[str] = mapped_column(String(64), nullable=False)
    effective_date: Mapped[date] = mapped_column(Date(), nullable=False)
    change_reason: Mapped[str] = mapped_column(String(128), nullable=False)
    source: Mapped[str] = mapped_column(String(128), nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )
