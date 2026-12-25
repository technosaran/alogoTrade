"""Risk policy, OMS order state machine, fills, fee schedules, and audit event ORM models."""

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
    Integer,
    String,
    UniqueConstraint,
    Uuid,
    event,
)
from sqlalchemy.orm import Mapped, mapped_column

from backend.core.exceptions import ConflictError
from backend.storage.base import Base
from backend.storage.models.types import BIGINT_PK_TYPE, JSON_VARIANT_TYPE, MONEY_NUMERIC


class FeeScheduleModel(Base):
    """Versioned fee and statutory tax estimate schedule with applicability dates."""

    __tablename__ = "fee_schedules"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    schedule_code: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    region: Mapped[str] = mapped_column(String(16), nullable=False)
    exchange: Mapped[str] = mapped_column(String(32), nullable=False)
    segment: Mapped[str] = mapped_column(String(32), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    effective_from: Mapped[date] = mapped_column(Date(), nullable=False)
    effective_to: Mapped[date | None] = mapped_column(Date(), nullable=True)
    is_estimate: Mapped[bool] = mapped_column(Boolean(), nullable=False, default=True)
    commission_bps: Mapped[Decimal] = mapped_column(
        MONEY_NUMERIC, nullable=False, default=Decimal("0")
    )
    commission_flat: Mapped[Decimal] = mapped_column(
        MONEY_NUMERIC, nullable=False, default=Decimal("0")
    )
    min_commission: Mapped[Decimal] = mapped_column(
        MONEY_NUMERIC, nullable=False, default=Decimal("0")
    )
    stt_buy_bps: Mapped[Decimal] = mapped_column(
        MONEY_NUMERIC, nullable=False, default=Decimal("0")
    )
    stt_sell_bps: Mapped[Decimal] = mapped_column(
        MONEY_NUMERIC, nullable=False, default=Decimal("0")
    )
    exchange_txn_bps: Mapped[Decimal] = mapped_column(
        MONEY_NUMERIC, nullable=False, default=Decimal("0")
    )
    sebi_turnover_bps: Mapped[Decimal] = mapped_column(
        MONEY_NUMERIC, nullable=False, default=Decimal("0")
    )
    stamp_duty_buy_bps: Mapped[Decimal] = mapped_column(
        MONEY_NUMERIC, nullable=False, default=Decimal("0")
    )
    gst_on_charges_bps: Mapped[Decimal] = mapped_column(
        MONEY_NUMERIC, nullable=False, default=Decimal("0")
    )
    sec_sell_bps: Mapped[Decimal] = mapped_column(
        MONEY_NUMERIC, nullable=False, default=Decimal("0")
    )
    notes: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )


class RiskPolicyModel(Base):
    """Configurable pre-trade risk limits enforced prior to paper execution."""

    __tablename__ = "risk_policies"
    __table_args__ = (
        CheckConstraint("max_order_notional > 0", name="max_order_notional_positive"),
        CheckConstraint(
            "max_position_pct > 0 AND max_position_pct <= 1",
            name="max_position_pct_range",
        ),
        CheckConstraint("max_daily_loss > 0", name="max_daily_loss_positive"),
        CheckConstraint("max_open_orders >= 1", name="max_open_orders_positive"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    max_order_notional: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    max_position_pct: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    max_daily_loss: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    max_open_orders: Mapped[int] = mapped_column(Integer(), nullable=False)
    enforce_market_hours: Mapped[bool] = mapped_column(Boolean(), nullable=False, default=True)
    allow_short_selling: Mapped[bool] = mapped_column(Boolean(), nullable=False, default=False)
    daily_loss_scope: Mapped[str] = mapped_column(String(24), nullable=False, default="ACCOUNT")
    kill_switch_enabled: Mapped[bool] = mapped_column(Boolean(), nullable=False, default=False)
    is_active: Mapped[bool] = mapped_column(Boolean(), nullable=False, default=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )


class OrderModel(Base):
    """Order Management System (OMS) order state and idempotency record."""

    __tablename__ = "orders"
    __table_args__ = (
        CheckConstraint("quantity > 0", name="quantity_positive"),
        CheckConstraint("filled_quantity >= 0", name="filled_qty_non_negative"),
        CheckConstraint("filled_quantity <= quantity", name="filled_lte_qty"),
        Index("ix_orders_account_status", "account_id", "status"),
        Index("ix_orders_session_status", "paper_session_id", "status"),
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
    paper_session_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(),
        ForeignKey("paper_trading_sessions.id", ondelete="RESTRICT"),
        nullable=True,
    )
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    client_order_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    environment: Mapped[str] = mapped_column(String(16), nullable=False, default="PAPER")
    strategy_id: Mapped[str] = mapped_column(String(64), nullable=False)
    side: Mapped[str] = mapped_column(String(8), nullable=False)
    order_type: Mapped[str] = mapped_column(String(16), nullable=False)
    time_in_force: Mapped[str] = mapped_column(String(8), nullable=False, default="DAY")
    quantity: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    filled_quantity: Mapped[Decimal] = mapped_column(
        MONEY_NUMERIC, nullable=False, default=Decimal("0")
    )
    limit_price: Mapped[Decimal | None] = mapped_column(MONEY_NUMERIC, nullable=True)
    stop_price: Mapped[Decimal | None] = mapped_column(MONEY_NUMERIC, nullable=True)
    stop_triggered: Mapped[bool] = mapped_column(Boolean(), nullable=False, default=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    rejection_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    fee_schedule_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reserved_cash_amount: Mapped[Decimal] = mapped_column(
        MONEY_NUMERIC, nullable=False, default=Decimal("0")
    )
    eligible_after_ts: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_evaluated_bar_ts: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    expires_at_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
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


class RiskEvaluationModel(Base):
    """Persisted pre-trade risk check outcome for full auditability."""

    __tablename__ = "risk_evaluations"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    order_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("orders.id", ondelete="CASCADE"),
        nullable=False,
    )
    policy_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("risk_policies.id", ondelete="RESTRICT"),
        nullable=False,
    )
    approved: Mapped[bool] = mapped_column(Boolean(), nullable=False)
    reason: Mapped[str] = mapped_column(String(500), nullable=False)
    rule_results: Mapped[dict[str, object]] = mapped_column(JSON_VARIANT_TYPE, nullable=False)
    evaluated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )


class OrderStateTransitionModel(Base):
    """Append-only history of every OMS order state change."""

    __tablename__ = "order_state_transitions"
    __table_args__ = (Index("ix_order_transitions_order_time", "order_id", "occurred_at"),)

    id: Mapped[int] = mapped_column(BIGINT_PK_TYPE, primary_key=True, autoincrement=True)
    order_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("orders.id", ondelete="CASCADE"),
        nullable=False,
    )
    from_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    to_status: Mapped[str] = mapped_column(String(32), nullable=False)
    reason: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    metadata_json: Mapped[dict[str, object]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=dict
    )
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )


class OrderFillModel(Base):
    """Individual execution fill with itemized fees, slippage, and tax estimates."""

    __tablename__ = "order_fills"
    __table_args__ = (
        UniqueConstraint("order_id", "external_fill_id"),
        CheckConstraint("fill_quantity > 0", name="fill_qty_positive"),
        CheckConstraint("fill_price > 0", name="fill_price_positive"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    order_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("orders.id", ondelete="CASCADE"),
        nullable=False,
    )
    external_fill_id: Mapped[str] = mapped_column(String(128), nullable=False)
    fill_quantity: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    fill_price: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    reference_price: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    slippage_bps: Mapped[Decimal] = mapped_column(
        MONEY_NUMERIC, nullable=False, default=Decimal("0")
    )
    slippage_cost: Mapped[Decimal] = mapped_column(
        MONEY_NUMERIC, nullable=False, default=Decimal("0")
    )
    commission: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False, default=Decimal("0"))
    tax_cost: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False, default=Decimal("0"))
    exchange_fee: Mapped[Decimal] = mapped_column(
        MONEY_NUMERIC, nullable=False, default=Decimal("0")
    )
    other_charges: Mapped[Decimal] = mapped_column(
        MONEY_NUMERIC, nullable=False, default=Decimal("0")
    )
    fee_schedule_code: Mapped[str] = mapped_column(String(64), nullable=False)
    fees_are_estimate: Mapped[bool] = mapped_column(Boolean(), nullable=False, default=True)
    net_cash_delta: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    filled_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )


class AuditEventModel(Base):
    """Append-only system audit event record."""

    __tablename__ = "audit_events"
    __table_args__ = (
        Index("ix_audit_events_occurred", "occurred_at"),
        Index("ix_audit_events_entity", "entity_type", "entity_id"),
    )

    id: Mapped[int] = mapped_column(BIGINT_PK_TYPE, primary_key=True, autoincrement=True)
    request_id: Mapped[str] = mapped_column(String(64), nullable=False)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    entity_type: Mapped[str] = mapped_column(String(64), nullable=False)
    entity_id: Mapped[str] = mapped_column(String(128), nullable=False)
    actor: Mapped[str] = mapped_column(String(64), nullable=False)
    payload: Mapped[dict[str, object]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=dict
    )
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )


def _reject_audit_mutation(_mapper: object, _connection: object, target: object) -> None:
    """Prevent ORM updates or deletes on append-only audit and transition logs."""
    raise ConflictError(
        f"{type(target).__name__} records are append-only and cannot be modified or deleted.",
        code="AUDIT_IMMUTABLE",
    )


for _audit_cls in (OrderStateTransitionModel, AuditEventModel):
    event.listen(_audit_cls, "before_update", _reject_audit_mutation)
    event.listen(_audit_cls, "before_delete", _reject_audit_mutation)
    _tbl = _audit_cls.__tablename__
    event.listen(
        _audit_cls.__table__,
        "after_create",
        DDL(  # type: ignore[no-untyped-call]
            f"CREATE TRIGGER IF NOT EXISTS trg_{_tbl}_no_update "
            f"BEFORE UPDATE ON {_tbl} "
            f"BEGIN SELECT RAISE(ABORT, '{_tbl} records are immutable'); END;"
        ).execute_if(dialect="sqlite"),
    )
    event.listen(
        _audit_cls.__table__,
        "after_create",
        DDL(  # type: ignore[no-untyped-call]
            f"CREATE TRIGGER IF NOT EXISTS trg_{_tbl}_no_delete "
            f"BEFORE DELETE ON {_tbl} "
            f"BEGIN SELECT RAISE(ABORT, '{_tbl} records are immutable'); END;"
        ).execute_if(dialect="sqlite"),
    )
