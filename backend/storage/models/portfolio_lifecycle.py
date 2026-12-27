"""Phase 11 paper portfolio lifecycle, rebalance proposals, OMS links, and health models."""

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
    event,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from backend.core.exceptions import ConflictError
from backend.storage.base import Base
from backend.storage.models.types import BIGINT_PK_TYPE, JSON_VARIANT_TYPE, MONEY_NUMERIC

ALLOCATION_LIFECYCLE_STATES: tuple[str, ...] = (
    "DRAFT",
    "UNDER_REVIEW",
    "APPROVED",
    "ACTIVE_PAPER",
    "PAUSED",
    "RETIRED",
    "REJECTED",
)

ALLOCATION_ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "DRAFT": frozenset({"UNDER_REVIEW", "REJECTED"}),
    "UNDER_REVIEW": frozenset({"APPROVED", "REJECTED", "DRAFT"}),
    "APPROVED": frozenset({"ACTIVE_PAPER", "PAUSED", "RETIRED", "REJECTED"}),
    "ACTIVE_PAPER": frozenset({"PAUSED", "RETIRED"}),
    "PAUSED": frozenset({"ACTIVE_PAPER", "RETIRED"}),
    "RETIRED": frozenset(),
    "REJECTED": frozenset(),
}

REBALANCE_PROPOSAL_STATES: tuple[str, ...] = (
    "PROPOSED",
    "APPROVED",
    "EXECUTING",
    "EXECUTED",
    "PARTIALLY_EXECUTED",
    "FAILED",
    "REJECTED",
    "CANCELLED",
)

PORTFOLIO_HEALTH_STATUSES: tuple[str, ...] = (
    "HEALTHY",
    "WARNING",
    "CRITICAL_BREACH",
    "UNAVAILABLE",
)


class PortfolioAllocationVersionModel(Base):
    """Versioned paper portfolio strategy allocation record, immutable after approval."""

    __tablename__ = "portfolio_allocation_versions"
    __table_args__ = (
        UniqueConstraint("account_id", "version_number", name="uq_pav11_account_version"),
        CheckConstraint("version_number >= 1", name="pav11_version_positive"),
        CheckConstraint(
            "cash_reserve_pct >= 0 AND cash_reserve_pct < 1",
            name="pav11_cash_reserve_range",
        ),
        CheckConstraint(
            "max_gross_exposure_pct > 0 AND max_gross_exposure_pct <= 1",
            name="pav11_max_gross_range",
        ),
        CheckConstraint(
            "target_gross_exposure_pct >= 0 "
            "AND target_gross_exposure_pct <= max_gross_exposure_pct",
            name="pav11_target_gross_range",
        ),
        CheckConstraint("is_live_deployment IS FALSE", name="pav11_paper_only"),
        CheckConstraint(
            "lifecycle_status IN ('DRAFT', 'UNDER_REVIEW', 'APPROVED', 'ACTIVE_PAPER', "
            "'PAUSED', 'RETIRED', 'REJECTED')",
            name="pav11_status_valid",
        ),
        Index(
            "uq_pav11_single_active_per_account",
            "account_id",
            unique=True,
            sqlite_where=text("lifecycle_status = 'ACTIVE_PAPER'"),
            postgresql_where=text("lifecycle_status = 'ACTIVE_PAPER'"),
        ),
        Index("ix_pav11_account_created", "account_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    account_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("portfolio_accounts.id", ondelete="RESTRICT"),
        nullable=False,
    )
    version_number: Mapped[int] = mapped_column(Integer(), nullable=False)
    version_label: Mapped[str] = mapped_column(String(64), nullable=False)
    strategy_evaluation_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(),
        ForeignKey("strategy_evaluation_reports.id", ondelete="RESTRICT"),
        nullable=True,
    )
    construction_run_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(),
        ForeignKey("portfolio_construction_runs.id", ondelete="RESTRICT"),
        nullable=True,
    )
    strategy_version_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(),
        ForeignKey("strategy_versions.id", ondelete="RESTRICT"),
        nullable=True,
    )
    lifecycle_status: Mapped[str] = mapped_column(String(24), nullable=False, default="DRAFT")
    is_locked: Mapped[bool] = mapped_column(Boolean(), nullable=False, default=False)
    is_live_deployment: Mapped[bool] = mapped_column(Boolean(), nullable=False, default=False)
    cash_reserve_pct: Mapped[Decimal] = mapped_column(
        MONEY_NUMERIC, nullable=False, default=Decimal("0.05")
    )
    max_gross_exposure_pct: Mapped[Decimal] = mapped_column(
        MONEY_NUMERIC, nullable=False, default=Decimal("1.00")
    )
    target_gross_exposure_pct: Mapped[Decimal] = mapped_column(
        MONEY_NUMERIC, nullable=False, default=Decimal("0")
    )
    spec_hash_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    target_allocations_json: Mapped[list[dict[str, object]]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=list
    )
    source_summary_json: Mapped[dict[str, object]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=dict
    )
    created_by: Mapped[str] = mapped_column(String(128), nullable=False)
    reviewed_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    reviewer_role: Mapped[str | None] = mapped_column(String(64), nullable=True)
    review_notes: Mapped[str | None] = mapped_column(String(500), nullable=True)
    rejection_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    paused_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    retired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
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


class PortfolioRebalanceProposalModel(Base):
    """Operator-reviewed rebalance proposal tying target allocation to paper OMS orders."""

    __tablename__ = "portfolio_rebalance_proposals"
    __table_args__ = (
        CheckConstraint(
            "status IN ('PROPOSED', 'APPROVED', 'EXECUTING', 'EXECUTED', "
            "'PARTIALLY_EXECUTED', 'FAILED', 'REJECTED', 'CANCELLED')",
            name="prp11_status_valid",
        ),
        CheckConstraint(
            "rebalance_threshold_pct >= 0 AND rebalance_threshold_pct <= 1",
            name="prp11_threshold_range",
        ),
        CheckConstraint("min_trade_value >= 0", name="prp11_min_trade_non_neg"),
        CheckConstraint("slippage_bps >= 0 AND slippage_bps <= 500", name="prp11_slippage_range"),
        Index("ix_prp11_account_created", "account_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    account_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("portfolio_accounts.id", ondelete="RESTRICT"),
        nullable=False,
    )
    allocation_version_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("portfolio_allocation_versions.id", ondelete="RESTRICT"),
        nullable=False,
    )
    proposal_name: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="PROPOSED")
    as_of_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    rebalance_threshold_pct: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    min_trade_value: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    slippage_bps: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    fee_schedule_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    total_equity: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    available_cash: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    reserved_cash: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    max_abs_drift_pct: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    estimated_turnover_pct: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    estimated_total_fees: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    estimated_slippage_cost: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    proposed_orders_json: Mapped[list[dict[str, object]]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=list
    )
    rejected_orders_json: Mapped[list[dict[str, object]]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=list
    )
    exposure_before_json: Mapped[dict[str, object]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=dict
    )
    exposure_after_json: Mapped[dict[str, object]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=dict
    )
    risk_check_summary_json: Mapped[dict[str, object]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=dict
    )
    created_by: Mapped[str] = mapped_column(String(128), nullable=False)
    approved_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    reviewer_role: Mapped[str | None] = mapped_column(String(64), nullable=True)
    approval_notes: Mapped[str | None] = mapped_column(String(500), nullable=True)
    rejection_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    executed_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    executed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    execution_summary_json: Mapped[dict[str, object] | None] = mapped_column(
        JSON_VARIANT_TYPE, nullable=True
    )
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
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


class PortfolioRebalanceOrderLinkModel(Base):
    """Append-only idempotent link between rebalance proposal intents and OMS OrderModel."""

    __tablename__ = "portfolio_rebalance_order_links"
    __table_args__ = (
        CheckConstraint("requested_quantity > 0", name="prol11_qty_positive"),
        CheckConstraint("side IN ('BUY', 'SELL')", name="prol11_side_valid"),
        Index("ix_prol11_proposal", "proposal_id"),
    )

    id: Mapped[int] = mapped_column(BIGINT_PK_TYPE, primary_key=True, autoincrement=True)
    proposal_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("portfolio_rebalance_proposals.id", ondelete="RESTRICT"),
        nullable=False,
    )
    order_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("orders.id", ondelete="RESTRICT"),
        nullable=False,
    )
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
    strategy_id: Mapped[str] = mapped_column(String(64), nullable=False)
    side: Mapped[str] = mapped_column(String(8), nullable=False)
    requested_quantity: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    reference_price: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    child_idempotency_key: Mapped[str] = mapped_column(String(160), nullable=False, unique=True)
    oms_status_at_submit: Mapped[str] = mapped_column(String(24), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )


class PortfolioAllocationAuditEventModel(Base):
    """Append-only immutable audit log for Phase 11 lifecycle, approvals, and acknowledgements."""

    __tablename__ = "portfolio_allocation_audit_events"
    __table_args__ = (
        Index("ix_paae11_account_occurred", "account_id", "occurred_at"),
        Index("ix_paae11_version_occurred", "allocation_version_id", "occurred_at"),
    )

    id: Mapped[int] = mapped_column(BIGINT_PK_TYPE, primary_key=True, autoincrement=True)
    account_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("portfolio_accounts.id", ondelete="RESTRICT"),
        nullable=False,
    )
    allocation_version_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(),
        ForeignKey("portfolio_allocation_versions.id", ondelete="RESTRICT"),
        nullable=True,
    )
    proposal_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(),
        ForeignKey("portfolio_rebalance_proposals.id", ondelete="RESTRICT"),
        nullable=True,
    )
    event_type: Mapped[str] = mapped_column(String(48), nullable=False)
    from_state: Mapped[str | None] = mapped_column(String(24), nullable=True)
    to_state: Mapped[str | None] = mapped_column(String(24), nullable=True)
    actor: Mapped[str] = mapped_column(String(128), nullable=False)
    actor_role: Mapped[str] = mapped_column(String(64), nullable=False, default="OPERATOR")
    request_id: Mapped[str] = mapped_column(String(64), nullable=False)
    reason: Mapped[str] = mapped_column(String(500), nullable=False)
    details_json: Mapped[dict[str, object]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=dict
    )
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )


class PortfolioHealthCheckModel(Base):
    """Append-only immutable portfolio & strategy health monitoring evaluation record."""

    __tablename__ = "portfolio_health_checks"
    __table_args__ = (
        CheckConstraint(
            "overall_status IN ('HEALTHY', 'WARNING', 'CRITICAL_BREACH', 'UNAVAILABLE')",
            name="phc11_status_valid",
        ),
        Index("ix_phc11_account_evaluated", "account_id", "evaluated_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    account_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("portfolio_accounts.id", ondelete="RESTRICT"),
        nullable=False,
    )
    allocation_version_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(),
        ForeignKey("portfolio_allocation_versions.id", ondelete="RESTRICT"),
        nullable=True,
    )
    overall_status: Mapped[str] = mapped_column(String(24), nullable=False)
    blocks_new_orders: Mapped[bool] = mapped_column(Boolean(), nullable=False, default=False)
    strategy_health_json: Mapped[list[dict[str, object]]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=list
    )
    portfolio_metrics_json: Mapped[dict[str, object]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=dict
    )
    breaches_json: Mapped[list[dict[str, object]]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=list
    )
    reconciliation_summary_json: Mapped[dict[str, object]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=dict
    )
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True, unique=True)
    evaluated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )


_LOCKED_ALLOCATION_IMMUTABLE_COLS: tuple[str, ...] = (
    "account_id",
    "version_number",
    "version_label",
    "strategy_evaluation_id",
    "construction_run_id",
    "strategy_version_id",
    "is_live_deployment",
    "cash_reserve_pct",
    "max_gross_exposure_pct",
    "target_gross_exposure_pct",
    "spec_hash_sha256",
    "target_allocations_json",
    "source_summary_json",
    "created_by",
)


@event.listens_for(PortfolioAllocationVersionModel, "before_update")
def _guard_locked_allocation_version(_mapper: object, _conn: object, target: object) -> None:
    if not isinstance(target, PortfolioAllocationVersionModel):
        return
    from sqlalchemy import inspect as sa_inspect

    state = sa_inspect(target)
    locked_hist = state.attrs.is_locked.history
    was_locked = bool(locked_hist.deleted[0]) if locked_hist.deleted else bool(target.is_locked)
    if was_locked:
        for col in _LOCKED_ALLOCATION_IMMUTABLE_COLS:
            ch = getattr(state.attrs, col).history
            if ch.has_changes():
                raise ConflictError(
                    f"Locked allocation version '{target.id}' cannot modify '{col}'."
                )


@event.listens_for(PortfolioAllocationVersionModel, "before_delete")
def _prevent_delete_allocation_version(_mapper: object, _conn: object, target: object) -> None:
    raise ConflictError(f"PortfolioAllocationVersion '{target}' cannot be deleted.")


@event.listens_for(PortfolioRebalanceProposalModel, "before_update")
def _guard_proposal_immutable_specs(_mapper: object, _conn: object, target: object) -> None:
    if not isinstance(target, PortfolioRebalanceProposalModel):
        return
    from sqlalchemy import inspect as sa_inspect

    state = sa_inspect(target)
    st_hist = state.attrs.status.history
    prev_status = str(st_hist.deleted[0]) if st_hist.deleted else target.status
    if prev_status != "PROPOSED":
        for col in (
            "account_id",
            "allocation_version_id",
            "proposal_name",
            "proposed_orders_json",
            "rejected_orders_json",
            "total_equity",
            "estimated_total_fees",
            "estimated_slippage_cost",
        ):
            if getattr(state.attrs, col).history.has_changes():
                raise ConflictError(
                    f"Rebalance proposal '{target.id}' ({prev_status}) cannot mutate '{col}'."
                )


@event.listens_for(PortfolioRebalanceProposalModel, "before_delete")
def _prevent_delete_rebalance_proposal(_mapper: object, _conn: object, _target: object) -> None:
    raise ConflictError("PortfolioRebalanceProposal records cannot be deleted.")


for _imm_cls in (
    PortfolioRebalanceOrderLinkModel,
    PortfolioAllocationAuditEventModel,
    PortfolioHealthCheckModel,
):

    @event.listens_for(_imm_cls, "before_update")
    def _prevent_imm_update(_mapper: object, _conn: object, target: object) -> None:
        raise ConflictError(f"{type(target).__name__} is append-only and immutable.")

    @event.listens_for(_imm_cls, "before_delete")
    def _prevent_imm_delete(_mapper: object, _conn: object, target: object) -> None:
        raise ConflictError(f"{type(target).__name__} is append-only and cannot be deleted.")
