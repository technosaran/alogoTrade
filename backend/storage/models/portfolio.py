"""Portfolio account, position, and balanced double-entry accounting ORM models."""

from datetime import UTC, date, datetime
from decimal import Decimal
import uuid

from sqlalchemy import (
    DDL,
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
from backend.storage.models.types import BIGINT_PK_TYPE, MONEY_NUMERIC


class PortfolioAccountModel(Base):
    """Paper trading account holding base currency cash and reserved buying power."""

    __tablename__ = "portfolio_accounts"
    __table_args__ = (
        CheckConstraint("cash_balance >= 0", name="cash_non_negative"),
        CheckConstraint("reserved_cash >= 0", name="reserved_cash_non_negative"),
        CheckConstraint("reserved_cash <= cash_balance", name="reserved_lte_cash"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    environment: Mapped[str] = mapped_column(String(16), nullable=False, default="PAPER")
    base_currency: Mapped[str] = mapped_column(String(3), nullable=False)
    reporting_timezone: Mapped[str] = mapped_column(String(64), nullable=False, default="UTC")
    cash_balance: Mapped[Decimal] = mapped_column(
        MONEY_NUMERIC, nullable=False, default=Decimal("0")
    )
    reserved_cash: Mapped[Decimal] = mapped_column(
        MONEY_NUMERIC, nullable=False, default=Decimal("0")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )


class PositionModel(Base):
    """Long-only position inventory and weighted average cost basis."""

    __tablename__ = "positions"
    __table_args__ = (
        UniqueConstraint("account_id", "instrument_id"),
        CheckConstraint("quantity >= 0", name="quantity_non_negative"),
        CheckConstraint("avg_entry_price >= 0", name="avg_entry_price_non_negative"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    account_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("portfolio_accounts.id", ondelete="CASCADE"),
        nullable=False,
    )
    instrument_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("instruments.id", ondelete="RESTRICT"),
        nullable=False,
    )
    quantity: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False, default=Decimal("0"))
    avg_entry_price: Mapped[Decimal] = mapped_column(
        MONEY_NUMERIC, nullable=False, default=Decimal("0")
    )
    realized_pnl: Mapped[Decimal] = mapped_column(
        MONEY_NUMERIC, nullable=False, default=Decimal("0")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )


class JournalEntryModel(Base):
    """Header for an immutable balanced double-entry accounting transaction."""

    __tablename__ = "journal_entries"
    __table_args__ = (Index("ix_journal_entries_account_time", "account_id", "occurred_at"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    account_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("portfolio_accounts.id", ondelete="RESTRICT"),
        nullable=False,
    )
    reference_type: Mapped[str] = mapped_column(String(32), nullable=False)
    reference_id: Mapped[str] = mapped_column(String(128), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    memo: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )


class LedgerPostingModel(Base):
    """Immutable debit or credit line belonging to a balanced JournalEntryModel."""

    __tablename__ = "ledger_postings"
    __table_args__ = (
        CheckConstraint("amount > 0", name="amount_positive"),
        CheckConstraint("side IN ('DEBIT', 'CREDIT')", name="valid_entry_side"),
        Index("ix_ledger_postings_account_code", "account_id", "account_code"),
    )

    id: Mapped[int] = mapped_column(BIGINT_PK_TYPE, primary_key=True, autoincrement=True)
    journal_entry_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("journal_entries.id", ondelete="RESTRICT"),
        nullable=False,
    )
    account_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("portfolio_accounts.id", ondelete="RESTRICT"),
        nullable=False,
    )
    account_code: Mapped[str] = mapped_column(String(64), nullable=False)
    account_category: Mapped[str] = mapped_column(String(16), nullable=False)
    side: Mapped[str] = mapped_column(String(6), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    amount: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    description: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )


class PortfolioCorporateActionModel(Base):
    """Persisted, immutable portfolio corporate action (split/dividend) with provenance."""

    __tablename__ = "corporate_actions"
    __table_args__ = (
        UniqueConstraint(
            "account_id",
            "instrument_id",
            "action_type",
            "ex_date",
            name="uq_corporate_actions_account_inst_type_date",
        ),
        CheckConstraint(
            "action_type IN ('SPLIT', 'DIVIDEND', 'RIGHTS')",
            name="ca_action_type_valid",
        ),
        CheckConstraint("ratio > 0", name="ca_ratio_positive"),
        CheckConstraint(
            "rounding_mode IN ('ROUND_DOWN', 'ROUND_HALF_UP', 'EXACT')",
            name="ca_rounding_mode_valid",
        ),
        CheckConstraint("pre_action_quantity >= 0", name="ca_pre_qty_non_negative"),
        CheckConstraint("post_action_quantity >= 0", name="ca_post_qty_non_negative"),
        CheckConstraint("applied_cash_amount >= 0", name="ca_applied_cash_non_negative"),
        CheckConstraint(
            "rights_policy IS NULL OR "
            "rights_policy IN ('SUBSCRIBE', 'SELL_ENTITLEMENT', 'EXPIRE', 'IGNORE')",
            name="ca_rights_policy_valid",
        ),
        CheckConstraint(
            "subscription_price IS NULL OR subscription_price > 0",
            name="ca_subscription_price_positive",
        ),
        CheckConstraint(
            "entitlement_sale_price IS NULL OR entitlement_sale_price > 0",
            name="ca_entitlement_sale_price_positive",
        ),
        CheckConstraint(
            "entitled_quantity IS NULL OR entitled_quantity >= 0",
            name="ca_entitled_qty_non_negative",
        ),
        CheckConstraint(
            "subscribed_quantity IS NULL OR subscribed_quantity >= 0",
            name="ca_subscribed_qty_non_negative",
        ),
        Index(
            "ix_corporate_actions_account_inst_ts", "account_id", "instrument_id", "effective_at"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    account_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("portfolio_accounts.id", ondelete="RESTRICT"),
        nullable=False,
    )
    instrument_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("instruments.id", ondelete="RESTRICT"),
        nullable=False,
    )
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    action_type: Mapped[str] = mapped_column(String(16), nullable=False)
    ex_date: Mapped[date] = mapped_column(Date(), nullable=False)
    effective_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ratio: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    rounding_mode: Mapped[str] = mapped_column(String(24), nullable=False, default="ROUND_DOWN")
    pre_action_quantity: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    post_action_quantity: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    applied_cash_amount: Mapped[Decimal] = mapped_column(
        MONEY_NUMERIC, nullable=False, default=Decimal("0")
    )
    rights_policy: Mapped[str | None] = mapped_column(String(32), nullable=True)
    subscription_price: Mapped[Decimal | None] = mapped_column(MONEY_NUMERIC, nullable=True)
    entitlement_sale_price: Mapped[Decimal | None] = mapped_column(MONEY_NUMERIC, nullable=True)
    entitled_quantity: Mapped[Decimal | None] = mapped_column(MONEY_NUMERIC, nullable=True)
    subscribed_quantity: Mapped[Decimal | None] = mapped_column(MONEY_NUMERIC, nullable=True)
    cash_delta_amount: Mapped[Decimal | None] = mapped_column(MONEY_NUMERIC, nullable=True)
    applied_to_position: Mapped[bool] = mapped_column(Boolean(), nullable=False, default=True)
    source: Mapped[str] = mapped_column(String(128), nullable=False)
    note: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    is_manual_override: Mapped[bool] = mapped_column(Boolean(), nullable=False, default=True)
    verification_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="UNVERIFIED_MANUAL"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )


def _reject_ledger_mutation(
    _mapper: object,
    _connection: object,
    target: object,
) -> None:
    raise ConflictError(
        f"Posted ledger record {type(target).__name__} is immutable "
        "and cannot be modified or deleted.",
        code="LEDGER_IMMUTABLE",
    )


for _immutable_model in (JournalEntryModel, LedgerPostingModel, PortfolioCorporateActionModel):
    event.listen(_immutable_model, "before_update", _reject_ledger_mutation)
    event.listen(_immutable_model, "before_delete", _reject_ledger_mutation)
    _tbl = _immutable_model.__tablename__
    event.listen(
        _immutable_model.__table__,
        "after_create",
        DDL(  # type: ignore[no-untyped-call]
            f"CREATE TRIGGER IF NOT EXISTS trg_{_tbl}_no_update "
            f"BEFORE UPDATE ON {_tbl} "
            f"BEGIN SELECT RAISE(ABORT, '{_tbl} records are immutable'); END;"
        ).execute_if(dialect="sqlite"),
    )
    event.listen(
        _immutable_model.__table__,
        "after_create",
        DDL(  # type: ignore[no-untyped-call]
            f"CREATE TRIGGER IF NOT EXISTS trg_{_tbl}_no_delete "
            f"BEFORE DELETE ON {_tbl} "
            f"BEGIN SELECT RAISE(ABORT, '{_tbl} records are immutable'); END;"
        ).execute_if(dialect="sqlite"),
    )
