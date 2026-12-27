"""Phase 12 global exchange registry, FX conversion provenance, and CA rule models."""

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
    event,
)
from sqlalchemy.orm import Mapped, mapped_column

from backend.core.exceptions import ConflictError
from backend.storage.base import Base
from backend.storage.models.types import BIGINT_PK_TYPE, JSON_VARIANT_TYPE, MONEY_NUMERIC

EXCHANGE_SUPPORT_TIERS: tuple[str, ...] = (
    "PRIMARY_SUPPORTED",
    "RESEARCH_IMPORT_ONLY",
    "EXTENSIBLE_TEMPLATE",
)

FX_VERIFICATION_STATUSES: tuple[str, ...] = (
    "USER_ATTESTED",
    "UNVERIFIED",
    "VERIFIED",
)


class ExchangeRegistryModel(Base):
    """Canonical multi-exchange configuration, support tier, & compatibility rules."""

    __tablename__ = "exchange_registries"
    __table_args__ = (
        CheckConstraint(
            "market_region IN ('INDIA', 'GLOBAL')",
            name="exreg12_region_valid",
        ),
        CheckConstraint(
            "support_tier IN ('PRIMARY_SUPPORTED', 'RESEARCH_IMPORT_ONLY', 'EXTENSIBLE_TEMPLATE')",
            name="exreg12_tier_valid",
        ),
        CheckConstraint("default_tick_size > 0", name="exreg12_tick_pos"),
        CheckConstraint("default_lot_size > 0", name="exreg12_lot_pos"),
    )

    code: Mapped[str] = mapped_column(String(32), primary_key=True)
    canonical_name: Mapped[str] = mapped_column(String(128), nullable=False)
    mic_code: Mapped[str] = mapped_column(String(16), nullable=False)
    country_code: Mapped[str] = mapped_column(String(2), nullable=False)
    market_region: Mapped[str] = mapped_column(String(16), nullable=False)
    trading_currency: Mapped[str] = mapped_column(String(3), nullable=False)
    timezone: Mapped[str] = mapped_column(String(64), nullable=False)
    calendar_code: Mapped[str] = mapped_column(
        String(32),
        ForeignKey("trading_calendars.code", ondelete="RESTRICT"),
        nullable=False,
    )
    trading_days_json: Mapped[list[int]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=list
    )
    session_windows_json: Mapped[dict[str, object]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=dict
    )
    supported_asset_classes_json: Mapped[list[str]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=list
    )
    supported_timeframes_json: Mapped[list[str]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=list
    )
    settlement_cycle: Mapped[str] = mapped_column(String(16), nullable=False)
    settlement_conventions_json: Mapped[dict[str, object]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=dict
    )
    default_tick_size: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    default_lot_size: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    compatible_providers_json: Mapped[list[str]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=list
    )
    support_tier: Mapped[str] = mapped_column(
        String(32), nullable=False, default="RESEARCH_IMPORT_ONLY"
    )
    is_operationally_supported: Mapped[bool] = mapped_column(
        Boolean(), nullable=False, default=False
    )
    limitations_json: Mapped[list[str]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=list
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )


class FxRateModel(Base):
    """Append-only point-in-time FX exchange rate record with provenance & verification."""

    __tablename__ = "fx_rates"
    __table_args__ = (
        CheckConstraint("rate > 0", name="fx12_rate_positive"),
        CheckConstraint("base_currency <> quote_currency", name="fx12_distinct_ccy"),
        CheckConstraint(
            "verification_status IN ('USER_ATTESTED', 'UNVERIFIED', 'VERIFIED')",
            name="fx12_ver_valid",
        ),
        Index("ix_fx12_pair_effective", "base_currency", "quote_currency", "effective_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    base_currency: Mapped[str] = mapped_column(String(3), nullable=False)
    quote_currency: Mapped[str] = mapped_column(String(3), nullable=False)
    rate: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    rate_date: Mapped[date] = mapped_column(Date(), nullable=False)
    effective_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    source: Mapped[str] = mapped_column(String(64), nullable=False)
    provenance_note: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    is_estimated: Mapped[bool] = mapped_column(Boolean(), nullable=False, default=True)
    verification_status: Mapped[str] = mapped_column(
        String(24), nullable=False, default="UNVERIFIED"
    )
    recorded_by: Mapped[str] = mapped_column(String(128), nullable=False, default="operator")
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )


class FxConversionAuditEventModel(Base):
    """Append-only audit trail for multi-currency FX conversion & staleness evaluations."""

    __tablename__ = "fx_conversion_audit_events"
    __table_args__ = (
        CheckConstraint(
            "fx_status IN ('SAME_CURRENCY', 'OK', 'STALE', 'MISSING')",
            name="fcae12_status_valid",
        ),
        Index("ix_fcae12_account_occurred", "account_id", "occurred_at"),
    )

    id: Mapped[int] = mapped_column(BIGINT_PK_TYPE, primary_key=True, autoincrement=True)
    account_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(),
        ForeignKey("portfolio_accounts.id", ondelete="RESTRICT"),
        nullable=True,
    )
    from_currency: Mapped[str] = mapped_column(String(3), nullable=False)
    to_currency: Mapped[str] = mapped_column(String(3), nullable=False)
    fx_rate_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(),
        ForeignKey("fx_rates.id", ondelete="RESTRICT"),
        nullable=True,
    )
    rate_used: Mapped[Decimal | None] = mapped_column(MONEY_NUMERIC, nullable=True)
    fx_effective_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    as_of_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    fx_status: Mapped[str] = mapped_column(String(24), nullable=False)
    context: Mapped[str] = mapped_column(String(128), nullable=False, default="valuation")
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )


class ExchangeCorporateActionRuleModel(Base):
    """Exchange-specific corporate action adjustment & settlement conventions."""

    __tablename__ = "exchange_corporate_action_rules"
    __table_args__ = (
        UniqueConstraint("exchange_code", "action_type", name="uq_ecar12_ex_action"),
        CheckConstraint(
            "action_type IN ('SPLIT', 'BONUS', 'DIVIDEND', 'RIGHTS', "
            "'SYMBOL_CHANGE', 'MERGER', 'DELISTING')",
            name="ecar12_action_valid",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    exchange_code: Mapped[str] = mapped_column(
        String(32),
        ForeignKey("exchange_registries.code", ondelete="CASCADE"),
        nullable=False,
    )
    action_type: Mapped[str] = mapped_column(String(24), nullable=False)
    settlement_basis: Mapped[str] = mapped_column(String(32), nullable=False)
    ex_date_convention: Mapped[str] = mapped_column(String(64), nullable=False)
    price_adjustment_formula: Mapped[str] = mapped_column(String(255), nullable=False)
    tax_withholding_note: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    requires_manual_attestation: Mapped[bool] = mapped_column(
        Boolean(), nullable=False, default=True
    )
    validated: Mapped[bool] = mapped_column(Boolean(), nullable=False, default=False)
    notes: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )


for _fx_imm in (FxRateModel, FxConversionAuditEventModel):

    @event.listens_for(_fx_imm, "before_update")
    def _prevent_fx_imm_update(_mapper: object, _conn: object, target: object) -> None:
        raise ConflictError(f"{type(target).__name__} is append-only and immutable.")

    @event.listens_for(_fx_imm, "before_delete")
    def _prevent_fx_imm_delete(_mapper: object, _conn: object, target: object) -> None:
        raise ConflictError(f"{type(target).__name__} is append-only and cannot be deleted.")
