"""Market data ingestion batch, normalized OHLCV bar, quality, and corporate action models."""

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
    Integer,
    String,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column

from backend.storage.base import Base
from backend.storage.models.types import BIGINT_PK_TYPE, JSON_VARIANT_TYPE, MONEY_NUMERIC


class IngestionRunModel(Base):
    """Tracks every market data ingestion batch with provenance and delay metadata."""

    __tablename__ = "ingestion_runs"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    instrument_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(),
        ForeignKey("instruments.id", ondelete="RESTRICT"),
        nullable=True,
    )
    timeframe: Mapped[str | None] = mapped_column(String(16), nullable=True)
    source_symbol: Mapped[str | None] = mapped_column(String(128), nullable=True)
    source_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    raw_payload_checksum_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    data_format: Mapped[str] = mapped_column(String(32), nullable=False, default="csv")
    verification_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="UNVERIFIED"
    )
    ingest_actor: Mapped[str | None] = mapped_column(String(128), nullable=True)
    is_delayed: Mapped[bool] = mapped_column(Boolean(), nullable=False, default=True)
    delay_minutes: Mapped[int] = mapped_column(Integer(), nullable=False, default=0)
    license_note: Mapped[str] = mapped_column(String(255), nullable=False)
    bars_inserted: Mapped[int] = mapped_column(Integer(), nullable=False, default=0)
    bars_skipped: Mapped[int] = mapped_column(Integer(), nullable=False, default=0)
    bars_conflicted: Mapped[int] = mapped_column(Integer(), nullable=False, default=0)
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
    source_symbol: Mapped[str | None] = mapped_column(String(128), nullable=True)
    raw_timestamp_str: Mapped[str | None] = mapped_column(String(64), nullable=True)
    is_delayed: Mapped[bool] = mapped_column(Boolean(), nullable=False, default=True)
    delay_minutes: Mapped[int] = mapped_column(Integer(), nullable=False, default=0)
    license_note: Mapped[str] = mapped_column(String(255), nullable=False)
    is_adjusted: Mapped[bool] = mapped_column(Boolean(), nullable=False, default=False)
    adjustment_factor: Mapped[Decimal] = mapped_column(
        MONEY_NUMERIC, nullable=False, default=Decimal("1")
    )
    verification_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="UNVERIFIED"
    )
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


class DataQualityEventModel(Base):
    """Append-only data quality anomaly, conflict, and snapshot trend log."""

    __tablename__ = "data_quality_events"
    __table_args__ = (
        CheckConstraint(
            "event_type IN ('CONFLICT_BAR', 'MISSING_INTERVAL', 'OUTLIER_GAP', "
            "'STALE_FEED', 'CA_PRICE_DISCONTINUITY', 'QUALITY_SNAPSHOT')",
            name="dq_event_type_valid",
        ),
        CheckConstraint("severity IN ('INFO', 'WARNING', 'CRITICAL')", name="dq_severity_valid"),
        Index("ix_dq_events_inst_recorded", "instrument_id", "recorded_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    instrument_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("instruments.id", ondelete="CASCADE"),
        nullable=False,
    )
    timeframe: Mapped[str] = mapped_column(String(16), nullable=False)
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    ingestion_run_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(),
        ForeignKey("ingestion_runs.id", ondelete="SET NULL"),
        nullable=True,
    )
    event_type: Mapped[str] = mapped_column(String(32), nullable=False)
    severity: Mapped[str] = mapped_column(String(16), nullable=False)
    bar_timestamp: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    summary: Mapped[str] = mapped_column(String(500), nullable=False)
    details_json: Mapped[dict[str, object]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=dict
    )
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )


class InstrumentCorporateActionModel(Base):
    """Canonical instrument-level corporate actions supporting full lifecycle and adjustments."""

    __tablename__ = "instrument_corporate_actions"
    __table_args__ = (
        UniqueConstraint(
            "instrument_id",
            "action_type",
            "ex_date",
            name="uq_inst_ca_inst_type_date",
        ),
        CheckConstraint(
            "action_type IN ('SPLIT', 'BONUS', 'DIVIDEND', 'RIGHTS', "
            "'SYMBOL_CHANGE', 'MERGER', 'DELISTING')",
            name="inst_ca_action_type_valid",
        ),
        CheckConstraint("ratio > 0", name="inst_ca_ratio_positive"),
        CheckConstraint("cash_amount >= 0", name="inst_ca_cash_non_negative"),
        CheckConstraint(
            "subscription_price IS NULL OR subscription_price > 0",
            name="inst_ca_subscription_price_positive",
        ),
        CheckConstraint(
            "rights_existing_shares IS NULL OR rights_existing_shares > 0",
            name="inst_ca_rights_existing_positive",
        ),
        CheckConstraint(
            "rights_new_shares IS NULL OR rights_new_shares > 0",
            name="inst_ca_rights_new_positive",
        ),
        CheckConstraint(
            "verification_status IN ('UNVERIFIED_MANUAL', 'USER_ATTESTED', 'VERIFIED')",
            name="inst_ca_verification_valid",
        ),
        Index("ix_inst_ca_lookup", "instrument_id", "ex_date"),
        Index(
            "ix_inst_ca_chronological",
            "instrument_id",
            "ex_date",
            "created_at",
            "id",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    instrument_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("instruments.id", ondelete="RESTRICT"),
        nullable=False,
    )
    action_type: Mapped[str] = mapped_column(String(24), nullable=False)
    ex_date: Mapped[date] = mapped_column(Date(), nullable=False)
    record_date: Mapped[date | None] = mapped_column(Date(), nullable=True)
    effective_date: Mapped[date | None] = mapped_column(Date(), nullable=True)
    ratio: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False, default=Decimal("1"))
    cash_amount: Mapped[Decimal] = mapped_column(
        MONEY_NUMERIC, nullable=False, default=Decimal("0")
    )
    subscription_price: Mapped[Decimal | None] = mapped_column(MONEY_NUMERIC, nullable=True)
    rights_existing_shares: Mapped[Decimal | None] = mapped_column(MONEY_NUMERIC, nullable=True)
    rights_new_shares: Mapped[Decimal | None] = mapped_column(MONEY_NUMERIC, nullable=True)
    new_symbol: Mapped[str | None] = mapped_column(String(64), nullable=True)
    target_instrument_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(),
        ForeignKey("instruments.id", ondelete="RESTRICT"),
        nullable=True,
    )
    raw_payload_json: Mapped[dict[str, object]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=dict
    )
    source: Mapped[str] = mapped_column(String(128), nullable=False)
    source_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    source_document_checksum: Mapped[str | None] = mapped_column(String(64), nullable=True)
    verification_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="UNVERIFIED_MANUAL"
    )
    is_manual_override: Mapped[bool] = mapped_column(Boolean(), nullable=False, default=True)
    note: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )
