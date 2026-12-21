"""Market data ingestion batch and normalized OHLCV bar ORM models."""

from datetime import UTC, datetime
from decimal import Decimal
import uuid

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column

from backend.storage.base import Base
from backend.storage.models.types import BIGINT_PK_TYPE, MONEY_NUMERIC


class IngestionRunModel(Base):
    """Tracks every market data ingestion batch with provenance and delay metadata."""

    __tablename__ = "ingestion_runs"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    is_delayed: Mapped[bool] = mapped_column(Boolean(), nullable=False, default=True)
    delay_minutes: Mapped[int] = mapped_column(Integer(), nullable=False, default=0)
    license_note: Mapped[str] = mapped_column(String(255), nullable=False)
    bars_inserted: Mapped[int] = mapped_column(Integer(), nullable=False, default=0)
    bars_skipped: Mapped[int] = mapped_column(Integer(), nullable=False, default=0)
    error_detail: Mapped[str | None] = mapped_column(String(500), nullable=True)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class OhlcvBarModel(Base):
    """Normalized historical OHLCV bars with deduplication and price sanity checks."""

    __tablename__ = "ohlcv_bars"
    __table_args__ = (
        UniqueConstraint("instrument_id", "timeframe", "bar_timestamp"),
        Index("ix_ohlcv_bars_lookup", "instrument_id", "timeframe", "bar_timestamp"),
        CheckConstraint("open > 0", name="open_positive"),
        CheckConstraint("high >= low", name="high_gte_low"),
        CheckConstraint("low > 0", name="low_positive"),
        CheckConstraint("close > 0", name="close_positive"),
        CheckConstraint("volume >= 0", name="volume_non_negative"),
    )

    id: Mapped[int] = mapped_column(BIGINT_PK_TYPE, primary_key=True, autoincrement=True)
    instrument_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("instruments.id", ondelete="CASCADE"),
        nullable=False,
    )
    timeframe: Mapped[str] = mapped_column(String(16), nullable=False)
    bar_timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    open: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    high: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    low: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    close: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    volume: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    source: Mapped[str] = mapped_column(String(64), nullable=False)
    is_delayed: Mapped[bool] = mapped_column(Boolean(), nullable=False, default=True)
    delay_minutes: Mapped[int] = mapped_column(Integer(), nullable=False, default=0)
    license_note: Mapped[str] = mapped_column(String(255), nullable=False)
    is_adjusted: Mapped[bool] = mapped_column(Boolean(), nullable=False, default=False)
    ingestion_run_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("ingestion_runs.id", ondelete="RESTRICT"),
        nullable=False,
    )
    ingested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )
