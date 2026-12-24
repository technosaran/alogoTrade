"""Phase 3 persistent paper trading sessions, event log, and reconciliation audit ORM models."""

from datetime import UTC, datetime
from decimal import Decimal
import uuid

from sqlalchemy import (
    DDL,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    Uuid,
    event,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from backend.core.exceptions import ConflictError
from backend.storage.base import Base
from backend.storage.models.types import BIGINT_PK_TYPE, JSON_VARIANT_TYPE, MONEY_NUMERIC


class PaperTradingSessionModel(Base):
    """Persistent configuration and runtime state for a paper trading session."""

    __tablename__ = "paper_trading_sessions"
    __table_args__ = (
        CheckConstraint(
            "status IN ('CREATED', 'RUNNING', 'PAUSED', 'STOPPED')",
            name="paper_session_status_valid",
        ),
        CheckConstraint("slippage_bps >= 0", name="paper_session_slippage_non_negative"),
        CheckConstraint(
            "max_participation_rate > 0 AND max_participation_rate <= 1",
            name="paper_session_participation_valid",
        ),
        CheckConstraint("processed_bars_count >= 0", name="paper_session_bars_non_negative"),
        CheckConstraint(
            "gap_policy IN ('REJECT_INCOMPLETE', 'ALLOW_GAPS_EXPLICIT')",
            name="paper_session_gap_policy_valid",
        ),
        Index("ix_paper_sessions_account_status", "account_id", "status"),
        Index(
            "uq_paper_session_active_strategy_version",
            "strategy_version_id",
            unique=True,
            sqlite_where=text(
                "strategy_version_id IS NOT NULL AND status IN ('CREATED', 'RUNNING', 'PAUSED')"
            ),
            postgresql_where=text(
                "strategy_version_id IS NOT NULL AND status IN ('CREATED', 'RUNNING', 'PAUSED')"
            ),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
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
    strategy_id: Mapped[str] = mapped_column(String(64), nullable=False, default="manual-paper")
    strategy_version_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(),
        ForeignKey("strategy_versions.id", ondelete="RESTRICT"),
        nullable=True,
    )
    strategy_params: Mapped[dict[str, object]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=dict
    )
    timeframe: Mapped[str] = mapped_column(String(16), nullable=False, default="1d")
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="CREATED")
    slippage_bps: Mapped[Decimal] = mapped_column(
        MONEY_NUMERIC, nullable=False, default=Decimal("5")
    )
    max_participation_rate: Mapped[Decimal] = mapped_column(
        MONEY_NUMERIC, nullable=False, default=Decimal("0.10")
    )
    fee_schedule_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    gap_policy: Mapped[str] = mapped_column(String(32), nullable=False, default="REJECT_INCOMPLETE")
    last_processed_bar_ts: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    processed_bars_count: Mapped[int] = mapped_column(Integer(), nullable=False, default=0)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    paused_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    stopped_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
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


class PaperSessionEventModel(Base):
    """Append-only idempotent event ledger for session lifecycle and bar execution."""

    __tablename__ = "paper_session_events"
    __table_args__ = (
        UniqueConstraint(
            "paper_session_id",
            "idempotency_key",
            name="uq_paper_session_event_key",
        ),
        Index("ix_paper_session_events_session_time", "paper_session_id", "occurred_at"),
    )

    id: Mapped[int] = mapped_column(BIGINT_PK_TYPE, primary_key=True, autoincrement=True)
    paper_session_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("paper_trading_sessions.id", ondelete="CASCADE"),
        nullable=False,
    )
    event_type: Mapped[str] = mapped_column(String(40), nullable=False)
    bar_id: Mapped[int | None] = mapped_column(
        Integer(),
        ForeignKey("ohlcv_bars.id", ondelete="RESTRICT"),
        nullable=True,
    )
    bar_timestamp: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    orders_evaluated: Mapped[int] = mapped_column(Integer(), nullable=False, default=0)
    orders_filled: Mapped[int] = mapped_column(Integer(), nullable=False, default=0)
    orders_expired: Mapped[int] = mapped_column(Integer(), nullable=False, default=0)
    summary: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    details_json: Mapped[dict[str, object]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=dict
    )
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )


class ExecutionReconciliationRunModel(Base):
    """Immutable audit record of portfolio, order, fill, and reservation reconciliation."""

    __tablename__ = "execution_reconciliation_runs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('BALANCED', 'DISCREPANCIES_FOUND', 'RECOVERED')",
            name="reconciliation_status_valid",
        ),
        CheckConstraint("orders_inspected >= 0", name="reconciliation_orders_non_neg"),
        CheckConstraint("fills_inspected >= 0", name="reconciliation_fills_non_neg"),
        CheckConstraint("positions_inspected >= 0", name="reconciliation_positions_non_neg"),
        CheckConstraint("sessions_inspected >= 0", name="reconciliation_sessions_non_neg"),
        CheckConstraint("discrepancy_count >= 0", name="reconciliation_discrepancies_non_neg"),
        Index("ix_reconciliation_runs_account_time", "account_id", "occurred_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    account_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("portfolio_accounts.id", ondelete="RESTRICT"),
        nullable=False,
    )
    request_id: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    orders_inspected: Mapped[int] = mapped_column(Integer(), nullable=False)
    fills_inspected: Mapped[int] = mapped_column(Integer(), nullable=False)
    positions_inspected: Mapped[int] = mapped_column(Integer(), nullable=False)
    sessions_inspected: Mapped[int] = mapped_column(Integer(), nullable=False, default=0)
    ledger_balance: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    cash_balance: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    reserved_cash: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    discrepancy_count: Mapped[int] = mapped_column(Integer(), nullable=False)
    discrepancies_json: Mapped[list[dict[str, object]]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=list
    )
    actions_taken_json: Mapped[list[dict[str, object]]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=list
    )
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )


def _reject_immutable_mutation(mapper: object, connection: object, target: object) -> None:
    """Prevent ORM updates or deletes on immutable paper event and reconciliation records."""
    raise ConflictError(
        f"{type(target).__name__} records are immutable and cannot be modified or deleted."
    )


for _immutable_cls in (PaperSessionEventModel, ExecutionReconciliationRunModel):
    event.listen(_immutable_cls, "before_update", _reject_immutable_mutation)
    event.listen(_immutable_cls, "before_delete", _reject_immutable_mutation)
    _tbl = _immutable_cls.__tablename__
    event.listen(
        _immutable_cls.__table__,
        "after_create",
        DDL(  # type: ignore[no-untyped-call]
            f"CREATE TRIGGER IF NOT EXISTS trg_{_tbl}_no_update "
            f"BEFORE UPDATE ON {_tbl} "
            f"BEGIN SELECT RAISE(ABORT, '{_tbl} records are immutable'); END;"
        ).execute_if(dialect="sqlite"),
    )
    event.listen(
        _immutable_cls.__table__,
        "after_create",
        DDL(  # type: ignore[no-untyped-call]
            f"CREATE TRIGGER IF NOT EXISTS trg_{_tbl}_no_delete "
            f"BEFORE DELETE ON {_tbl} "
            f"BEGIN SELECT RAISE(ABORT, '{_tbl} records are immutable'); END;"
        ).execute_if(dialect="sqlite"),
    )
