"""Portfolio account, position, and balanced double-entry accounting ORM models."""

from datetime import UTC, datetime
from decimal import Decimal
import uuid

from sqlalchemy import (
    CheckConstraint,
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


for _immutable_model in (JournalEntryModel, LedgerPostingModel):
    event.listen(_immutable_model, "before_update", _reject_ledger_mutation)
    event.listen(_immutable_model, "before_delete", _reject_ledger_mutation)
