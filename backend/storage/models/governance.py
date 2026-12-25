"""Phase 5.5 strategy versioning, promotion state machine, human approval, and deployment models."""

from datetime import UTC, datetime
from decimal import Decimal
import uuid

from sqlalchemy import (
    DDL,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    event,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, object_session

from backend.core.exceptions import ConflictError
from backend.storage.base import Base
from backend.storage.models.types import BIGINT_PK_TYPE, JSON_VARIANT_TYPE, MONEY_NUMERIC

VALIDATION_STATUSES: tuple[str, ...] = ("PENDING", "PASSED", "FAILED", "INVALIDATED")

PROMOTION_STATES: tuple[str, ...] = (
    "DRAFT",
    "RESEARCH_VALIDATION_PENDING",
    "RESEARCH_REJECTED",
    "ELIGIBLE_FOR_REVIEW",
    "APPROVED_FOR_PAPER",
    "PAPER_ACTIVE",
    "PAPER_PAUSED",
    "PAPER_REJECTED",
    "PAPER_ARCHIVED",
)

PROMOTION_ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "DRAFT": frozenset({"RESEARCH_VALIDATION_PENDING", "PAPER_REJECTED", "PAPER_ARCHIVED"}),
    "RESEARCH_VALIDATION_PENDING": frozenset({"ELIGIBLE_FOR_REVIEW", "RESEARCH_REJECTED"}),
    "RESEARCH_REJECTED": frozenset({"RESEARCH_VALIDATION_PENDING", "PAPER_ARCHIVED"}),
    "ELIGIBLE_FOR_REVIEW": frozenset(
        {"APPROVED_FOR_PAPER", "PAPER_REJECTED", "RESEARCH_VALIDATION_PENDING"}
    ),
    "APPROVED_FOR_PAPER": frozenset(
        {"PAPER_ACTIVE", "PAPER_PAUSED", "PAPER_REJECTED", "PAPER_ARCHIVED"}
    ),
    "PAPER_ACTIVE": frozenset({"PAPER_PAUSED", "PAPER_ARCHIVED"}),
    "PAPER_PAUSED": frozenset(
        {"PAPER_ACTIVE", "APPROVED_FOR_PAPER", "PAPER_REJECTED", "PAPER_ARCHIVED"}
    ),
    "PAPER_REJECTED": frozenset({"PAPER_ARCHIVED"}),
    # Reactivating an archived strategy requires fresh validation & fresh human review.
    "PAPER_ARCHIVED": frozenset({"RESEARCH_VALIDATION_PENDING"}),
}


class StrategyVersionModel(Base):
    """Immutable versioned strategy snapshot capturing code, parameters, universe, and evidence."""

    __tablename__ = "strategy_versions"
    __table_args__ = (
        CheckConstraint("version_number >= 1", name="sv_version_number_positive"),
        CheckConstraint("slippage_bps >= 0", name="sv_slippage_non_negative"),
        CheckConstraint(
            "lifecycle_status IN ('DRAFT', 'RESEARCH_VALIDATION_PENDING', "
            "'RESEARCH_REJECTED', 'ELIGIBLE_FOR_REVIEW', 'APPROVED_FOR_PAPER', "
            "'PAPER_ACTIVE', 'PAPER_PAUSED', 'PAPER_REJECTED', 'PAPER_ARCHIVED')",
            name="sv_lifecycle_status_valid",
        ),
        UniqueConstraint("strategy_id", "version_number", name="uq_strategy_version_num"),
        Index("ix_strategy_versions_strategy_status", "strategy_id", "lifecycle_status"),
        Index("ix_strategy_versions_created", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    strategy_id: Mapped[str] = mapped_column(String(64), nullable=False)
    version_number: Mapped[int] = mapped_column(Integer(), nullable=False)
    version_tag: Mapped[str] = mapped_column(String(64), nullable=False)
    config_hash_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    strategy_source_ref: Mapped[str] = mapped_column(String(256), nullable=False)
    strategy_code_version: Mapped[str] = mapped_column(String(32), nullable=False)
    parameters_json: Mapped[dict[str, object]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=dict
    )
    instrument_universe_json: Mapped[list[dict[str, object]]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=list
    )
    market_region: Mapped[str] = mapped_column(String(32), nullable=False)
    timeframe: Mapped[str] = mapped_column(String(16), nullable=False)
    indicator_config_json: Mapped[dict[str, object]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=dict
    )
    entry_rules: Mapped[str] = mapped_column(Text(), nullable=False)
    exit_rules: Mapped[str] = mapped_column(Text(), nullable=False)
    position_sizing_rule: Mapped[str] = mapped_column(Text(), nullable=False)
    risk_constraints_rule: Mapped[str] = mapped_column(Text(), nullable=False)
    risk_config_json: Mapped[dict[str, object]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=dict
    )
    backtest_run_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("backtest_runs.id", ondelete="RESTRICT"),
        nullable=False,
    )
    walk_forward_experiment_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(),
        ForeignKey("research_experiments.id", ondelete="RESTRICT"),
        nullable=True,
    )
    monte_carlo_experiment_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(),
        ForeignKey("research_experiments.id", ondelete="RESTRICT"),
        nullable=True,
    )
    bootstrap_experiment_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(),
        ForeignKey("research_experiments.id", ondelete="RESTRICT"),
        nullable=True,
    )
    overfitting_experiment_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(),
        ForeignKey("research_experiments.id", ondelete="RESTRICT"),
        nullable=True,
    )
    sensitivity_experiment_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(),
        ForeignKey("research_experiments.id", ondelete="RESTRICT"),
        nullable=True,
    )
    dataset_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("historical_datasets.id", ondelete="RESTRICT"),
        nullable=False,
    )
    dataset_version: Mapped[int] = mapped_column(Integer(), nullable=False)
    dataset_checksum_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    data_provenance_json: Mapped[dict[str, object]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=dict
    )
    calendar_code: Mapped[str] = mapped_column(String(64), nullable=False)
    calendar_verification_status: Mapped[str] = mapped_column(String(32), nullable=False)
    calendar_provenance_json: Mapped[dict[str, object]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=dict
    )
    fee_schedule_code: Mapped[str] = mapped_column(String(64), nullable=False)
    fee_assumptions_json: Mapped[dict[str, object]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=dict
    )
    slippage_bps: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    execution_assumptions_json: Mapped[dict[str, object]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=dict
    )
    is_locked: Mapped[bool] = mapped_column(Boolean(), nullable=False, default=False)
    lifecycle_status: Mapped[str] = mapped_column(String(32), nullable=False, default="DRAFT")
    created_by: Mapped[str] = mapped_column(String(64), nullable=False, default="researcher")
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True, unique=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )


class StrategyPromotionModel(Base):
    """Promotion governance record linking StrategyVersion to eligibility, review, and approval."""

    __tablename__ = "strategy_promotions"
    __table_args__ = (
        CheckConstraint(
            "current_state IN ('DRAFT', 'RESEARCH_VALIDATION_PENDING', "
            "'RESEARCH_REJECTED', 'ELIGIBLE_FOR_REVIEW', 'APPROVED_FOR_PAPER', "
            "'PAPER_ACTIVE', 'PAPER_PAUSED', 'PAPER_REJECTED', 'PAPER_ARCHIVED')",
            name="sp_current_state_valid",
        ),
        CheckConstraint(
            "eligibility_status IN ('NOT_EVALUATED', 'ELIGIBLE', 'REVIEW_REQUIRED', 'BLOCKED')",
            name="sp_eligibility_status_valid",
        ),
        UniqueConstraint("strategy_version_id", name="uq_sp_strategy_version"),
        Index("ix_strategy_promotions_state", "current_state", "updated_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    strategy_version_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("strategy_versions.id", ondelete="RESTRICT"),
        nullable=False,
    )
    current_state: Mapped[str] = mapped_column(String(32), nullable=False, default="DRAFT")
    eligibility_status: Mapped[str] = mapped_column(
        String(24), nullable=False, default="NOT_EVALUATED"
    )
    eligibility_policy_json: Mapped[dict[str, object]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=dict
    )
    eligibility_report_json: Mapped[dict[str, object] | None] = mapped_column(
        JSON_VARIANT_TYPE, nullable=True
    )
    reviewer_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reviewer_role: Mapped[str | None] = mapped_column(String(32), nullable=True)
    approval_timestamp: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    approval_decision: Mapped[str | None] = mapped_column(String(24), nullable=True)
    approval_notes: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    rejection_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    validation_evidence_json: Mapped[dict[str, object] | None] = mapped_column(
        JSON_VARIANT_TYPE, nullable=True
    )
    approved_risk_config_json: Mapped[dict[str, object] | None] = mapped_column(
        JSON_VARIANT_TYPE, nullable=True
    )
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True, unique=True)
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


class PromotionAuditEventModel(Base):
    """Immutable append-only transition log for research-to-paper promotion governance."""

    __tablename__ = "promotion_audit_events"
    __table_args__ = (
        CheckConstraint(
            "to_state IN ('DRAFT', 'RESEARCH_VALIDATION_PENDING', "
            "'RESEARCH_REJECTED', 'ELIGIBLE_FOR_REVIEW', 'APPROVED_FOR_PAPER', "
            "'PAPER_ACTIVE', 'PAPER_PAUSED', 'PAPER_REJECTED', 'PAPER_ARCHIVED')",
            name="pae_to_state_valid",
        ),
        Index("ix_promotion_audit_events_promo_time", "promotion_id", "occurred_at"),
        Index("ix_promotion_audit_events_sv_time", "strategy_version_id", "occurred_at"),
    )

    id: Mapped[int] = mapped_column(BIGINT_PK_TYPE, primary_key=True, autoincrement=True)
    promotion_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("strategy_promotions.id", ondelete="RESTRICT"),
        nullable=False,
    )
    strategy_version_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("strategy_versions.id", ondelete="RESTRICT"),
        nullable=False,
    )
    from_state: Mapped[str | None] = mapped_column(String(32), nullable=True)
    to_state: Mapped[str] = mapped_column(String(32), nullable=False)
    action: Mapped[str] = mapped_column(String(48), nullable=False)
    actor: Mapped[str] = mapped_column(String(64), nullable=False)
    request_id: Mapped[str] = mapped_column(String(128), nullable=False)
    reason: Mapped[str] = mapped_column(String(500), nullable=False)
    evidence_json: Mapped[dict[str, object]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=dict
    )
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )


class PaperDeploymentSnapshotModel(Base):
    """Immutable deployment snapshot linking an approved strategy version to paper execution."""

    __tablename__ = "paper_deployment_snapshots"
    __table_args__ = (
        CheckConstraint("snapshot_version >= 1", name="pds_snapshot_version_positive"),
        CheckConstraint("starting_paper_capital > 0", name="pds_starting_capital_positive"),
        CheckConstraint(
            "deployment_status IN ('APPROVED_READY', 'ACTIVE', 'PAUSED', 'ARCHIVED')",
            name="pds_deployment_status_valid",
        ),
        UniqueConstraint("paper_session_id", name="uq_pds_paper_session"),
        UniqueConstraint(
            "strategy_version_id", "snapshot_version", name="uq_pds_sv_snapshot_version"
        ),
        Index("ix_pds_strategy_version_status", "strategy_version_id", "deployment_status"),
        Index("ix_pds_account_status", "account_id", "deployment_status"),
        Index(
            "uq_pds_one_live_deployment_per_version",
            "strategy_version_id",
            unique=True,
            sqlite_where=text("deployment_status IN ('APPROVED_READY', 'ACTIVE', 'PAUSED')"),
            postgresql_where=text("deployment_status IN ('APPROVED_READY', 'ACTIVE', 'PAUSED')"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    snapshot_version: Mapped[int] = mapped_column(Integer(), nullable=False, default=1)
    strategy_version_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("strategy_versions.id", ondelete="RESTRICT"),
        nullable=False,
    )
    promotion_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("strategy_promotions.id", ondelete="RESTRICT"),
        nullable=False,
    )
    paper_session_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(),
        ForeignKey("paper_trading_sessions.id", ondelete="RESTRICT"),
        nullable=True,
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
    instrument_universe_json: Mapped[list[dict[str, object]]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=list
    )
    parameters_json: Mapped[dict[str, object]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=dict
    )
    risk_config_json: Mapped[dict[str, object]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=dict
    )
    starting_paper_capital: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    calendar_code: Mapped[str] = mapped_column(String(64), nullable=False)
    calendar_verification_status: Mapped[str] = mapped_column(String(32), nullable=False)
    fee_schedule_code: Mapped[str] = mapped_column(String(64), nullable=False)
    execution_assumptions_json: Mapped[dict[str, object]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=dict
    )
    dataset_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("historical_datasets.id", ondelete="RESTRICT"),
        nullable=False,
    )
    dataset_version: Mapped[int] = mapped_column(Integer(), nullable=False)
    dataset_checksum_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    session_config_json: Mapped[dict[str, object]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=dict
    )
    snapshot_checksum_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    deployment_status: Mapped[str] = mapped_column(
        String(24), nullable=False, default="APPROVED_READY"
    )
    approved_by: Mapped[str] = mapped_column(String(64), nullable=False)
    approved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True, unique=True)
    idempotency_request_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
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


class ValidationRunModel(Base):
    """Persistent independent reference validation evidence for a StrategyVersion."""

    __tablename__ = "validation_runs"
    __table_args__ = (
        CheckConstraint(
            "validation_status IN ('PENDING', 'PASSED', 'FAILED', 'INVALIDATED')",
            name="vr_validation_status_valid",
        ),
        CheckConstraint("failed_check_count >= 0", name="vr_failed_count_non_negative"),
        CheckConstraint("total_check_count >= 0", name="vr_total_count_non_negative"),
        Index("ix_validation_runs_sv_time", "strategy_version_id", "validation_timestamp"),
        Index("ix_validation_runs_status", "validation_status", "validation_timestamp"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    strategy_version_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("strategy_versions.id", ondelete="RESTRICT"),
        nullable=False,
    )
    strategy_id: Mapped[str] = mapped_column(String(64), nullable=False)
    version_number: Mapped[int] = mapped_column(Integer(), nullable=False)
    config_hash_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    backtest_run_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("backtest_runs.id", ondelete="RESTRICT"),
        nullable=False,
    )
    dataset_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("historical_datasets.id", ondelete="RESTRICT"),
        nullable=False,
    )
    dataset_checksum_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    quant_engine_version: Mapped[str] = mapped_column(String(64), nullable=False)
    reference_validation_version: Mapped[str] = mapped_column(String(32), nullable=False)
    test_suite_id: Mapped[str] = mapped_column(String(64), nullable=False)
    tolerance_profile_json: Mapped[dict[str, object]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=dict
    )
    validation_status: Mapped[str] = mapped_column(String(24), nullable=False, default="PENDING")
    failed_check_count: Mapped[int] = mapped_column(Integer(), nullable=False, default=0)
    total_check_count: Mapped[int] = mapped_column(Integer(), nullable=False, default=0)
    results_summary_json: Mapped[dict[str, object]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=dict
    )
    failure_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    validated_by: Mapped[str] = mapped_column(String(64), nullable=False)
    validation_timestamp: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )
    invalidated_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    invalidated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True, unique=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )


_IMMUTABLE_SV_COLUMNS: tuple[str, ...] = (
    "strategy_id",
    "version_number",
    "version_tag",
    "config_hash_sha256",
    "strategy_source_ref",
    "strategy_code_version",
    "parameters_json",
    "instrument_universe_json",
    "market_region",
    "timeframe",
    "indicator_config_json",
    "entry_rules",
    "exit_rules",
    "position_sizing_rule",
    "risk_constraints_rule",
    "risk_config_json",
    "backtest_run_id",
    "walk_forward_experiment_id",
    "monte_carlo_experiment_id",
    "bootstrap_experiment_id",
    "overfitting_experiment_id",
    "sensitivity_experiment_id",
    "dataset_id",
    "dataset_version",
    "dataset_checksum_sha256",
    "data_provenance_json",
    "calendar_code",
    "calendar_verification_status",
    "calendar_provenance_json",
    "fee_schedule_code",
    "fee_assumptions_json",
    "slippage_bps",
    "execution_assumptions_json",
    "created_by",
    "created_at",
)


def _guard_strategy_version_immutability(
    mapper: object, connection: object, target: object
) -> None:
    """Block edits to StrategyVersion configuration once locked or created beyond DRAFT."""
    if not isinstance(target, StrategyVersionModel):
        return
    sess = object_session(target)
    if sess is None:
        return
    from sqlalchemy import inspect as sa_inspect

    state = sa_inspect(target)
    # Core config columns are immutable; only lifecycle_status and is_locked may advance.
    for col in _IMMUTABLE_SV_COLUMNS:
        hist = state.attrs[col].history
        if hist.has_changes():
            raise ConflictError(
                f"StrategyVersionModel.{col} is immutable; create a new strategy version."
            )
    if state.attrs["is_locked"].history.has_changes():
        old_locked = (
            bool(state.attrs["is_locked"].history.deleted[0])
            if state.attrs["is_locked"].history.deleted
            else False
        )
        if old_locked and not target.is_locked:
            raise ConflictError("Locked StrategyVersion cannot be unlocked.")


def _guard_strategy_version_delete(mapper: object, connection: object, target: object) -> None:
    raise ConflictError("StrategyVersionModel records cannot be deleted once recorded.")


_IMMUTABLE_PDS_COLUMNS: tuple[str, ...] = (
    "snapshot_version",
    "strategy_version_id",
    "promotion_id",
    "account_id",
    "instrument_id",
    "instrument_universe_json",
    "parameters_json",
    "risk_config_json",
    "starting_paper_capital",
    "calendar_code",
    "calendar_verification_status",
    "fee_schedule_code",
    "execution_assumptions_json",
    "dataset_id",
    "dataset_version",
    "dataset_checksum_sha256",
    "session_config_json",
    "snapshot_checksum_sha256",
    "approved_by",
    "approved_at",
    "idempotency_request_hash",
    "created_at",
)


def _guard_snapshot_immutability(mapper: object, connection: object, target: object) -> None:
    if not isinstance(target, PaperDeploymentSnapshotModel):
        return
    from sqlalchemy import inspect as sa_inspect

    state = sa_inspect(target)
    for col in _IMMUTABLE_PDS_COLUMNS:
        if state.attrs[col].history.has_changes():
            raise ConflictError(
                f"PaperDeploymentSnapshotModel.{col} is immutable; create a new snapshot version."
            )
    ps_hist = state.attrs["paper_session_id"].history
    if ps_hist.has_changes() and ps_hist.deleted and ps_hist.deleted[0] is not None:
        raise ConflictError(
            "PaperDeploymentSnapshotModel.paper_session_id cannot be reassigned once bound."
        )


def _guard_snapshot_delete(mapper: object, connection: object, target: object) -> None:
    raise ConflictError("PaperDeploymentSnapshotModel records cannot be deleted.")


def _reject_immutable_promotion_audit(mapper: object, connection: object, target: object) -> None:
    raise ConflictError(
        f"{type(target).__name__} records are immutable and cannot be modified or deleted."
    )


_IMMUTABLE_VR_COLUMNS: tuple[str, ...] = (
    "strategy_version_id",
    "strategy_id",
    "version_number",
    "config_hash_sha256",
    "backtest_run_id",
    "dataset_id",
    "dataset_checksum_sha256",
    "quant_engine_version",
    "reference_validation_version",
    "test_suite_id",
    "tolerance_profile_json",
    "failed_check_count",
    "total_check_count",
    "results_summary_json",
    "validated_by",
    "validation_timestamp",
    "created_at",
)


def _guard_validation_run_immutability(mapper: object, connection: object, target: object) -> None:
    if not isinstance(target, ValidationRunModel):
        return
    from sqlalchemy import inspect as sa_inspect

    state = sa_inspect(target)
    hist_status = state.attrs["validation_status"].history
    prev_status = str(hist_status.deleted[0]) if hist_status.deleted else target.validation_status
    # Once PASSED or FAILED, evidence cannot be rewritten; only PASSED -> INVALIDATED is allowed.
    if prev_status in {"PASSED", "FAILED", "INVALIDATED"}:
        for col in _IMMUTABLE_VR_COLUMNS:
            if state.attrs[col].history.has_changes():
                raise ConflictError(
                    f"ValidationRunModel.{col} is immutable after finalization; "
                    "run a new validation instead."
                )
        if hist_status.has_changes():
            if not (prev_status == "PASSED" and target.validation_status == "INVALIDATED"):
                raise ConflictError(
                    f"Forbidden ValidationRunModel status transition: "
                    f"{prev_status} -> {target.validation_status}."
                )


def _guard_validation_run_delete(mapper: object, connection: object, target: object) -> None:
    raise ConflictError("ValidationRunModel historical records cannot be deleted.")


event.listen(ValidationRunModel, "before_update", _guard_validation_run_immutability)
event.listen(ValidationRunModel, "before_delete", _guard_validation_run_delete)


event.listen(StrategyVersionModel, "before_update", _guard_strategy_version_immutability)
event.listen(StrategyVersionModel, "before_delete", _guard_strategy_version_delete)
event.listen(PaperDeploymentSnapshotModel, "before_update", _guard_snapshot_immutability)
event.listen(PaperDeploymentSnapshotModel, "before_delete", _guard_snapshot_delete)
event.listen(PromotionAuditEventModel, "before_update", _reject_immutable_promotion_audit)
event.listen(PromotionAuditEventModel, "before_delete", _reject_immutable_promotion_audit)

event.listen(
    PromotionAuditEventModel.__table__,
    "after_create",
    DDL(  # type: ignore[no-untyped-call]
        "CREATE TRIGGER IF NOT EXISTS trg_promotion_audit_events_no_update "
        "BEFORE UPDATE ON promotion_audit_events "
        "BEGIN SELECT RAISE(ABORT, 'promotion_audit_events records are immutable'); END;"
    ).execute_if(dialect="sqlite"),
)
event.listen(
    PromotionAuditEventModel.__table__,
    "after_create",
    DDL(  # type: ignore[no-untyped-call]
        "CREATE TRIGGER IF NOT EXISTS trg_promotion_audit_events_no_delete "
        "BEFORE DELETE ON promotion_audit_events "
        "BEGIN SELECT RAISE(ABORT, 'promotion_audit_events records are immutable'); END;"
    ).execute_if(dialect="sqlite"),
)
event.listen(
    StrategyVersionModel.__table__,
    "after_create",
    DDL(  # type: ignore[no-untyped-call]
        "CREATE TRIGGER IF NOT EXISTS trg_strategy_versions_no_delete "
        "BEFORE DELETE ON strategy_versions "
        "BEGIN SELECT RAISE(ABORT, 'strategy_versions records cannot be deleted'); END;"
    ).execute_if(dialect="sqlite"),
)
event.listen(
    StrategyVersionModel.__table__,
    "after_create",
    DDL(  # type: ignore[no-untyped-call]
        "CREATE TRIGGER IF NOT EXISTS trg_strategy_versions_immutable "
        "BEFORE UPDATE ON strategy_versions "
        "WHEN OLD.strategy_id IS NOT NEW.strategy_id "
        "OR OLD.version_number IS NOT NEW.version_number "
        "OR OLD.version_tag IS NOT NEW.version_tag "
        "OR OLD.config_hash_sha256 IS NOT NEW.config_hash_sha256 "
        "OR OLD.strategy_source_ref IS NOT NEW.strategy_source_ref "
        "OR OLD.strategy_code_version IS NOT NEW.strategy_code_version "
        "OR OLD.parameters_json IS NOT NEW.parameters_json "
        "OR OLD.instrument_universe_json IS NOT NEW.instrument_universe_json "
        "OR OLD.market_region IS NOT NEW.market_region "
        "OR OLD.timeframe IS NOT NEW.timeframe "
        "OR OLD.indicator_config_json IS NOT NEW.indicator_config_json "
        "OR OLD.entry_rules IS NOT NEW.entry_rules "
        "OR OLD.exit_rules IS NOT NEW.exit_rules "
        "OR OLD.position_sizing_rule IS NOT NEW.position_sizing_rule "
        "OR OLD.risk_constraints_rule IS NOT NEW.risk_constraints_rule "
        "OR OLD.risk_config_json IS NOT NEW.risk_config_json "
        "OR OLD.backtest_run_id IS NOT NEW.backtest_run_id "
        "OR OLD.walk_forward_experiment_id IS NOT NEW.walk_forward_experiment_id "
        "OR OLD.monte_carlo_experiment_id IS NOT NEW.monte_carlo_experiment_id "
        "OR OLD.bootstrap_experiment_id IS NOT NEW.bootstrap_experiment_id "
        "OR OLD.overfitting_experiment_id IS NOT NEW.overfitting_experiment_id "
        "OR OLD.sensitivity_experiment_id IS NOT NEW.sensitivity_experiment_id "
        "OR OLD.dataset_id IS NOT NEW.dataset_id "
        "OR OLD.dataset_version IS NOT NEW.dataset_version "
        "OR OLD.dataset_checksum_sha256 IS NOT NEW.dataset_checksum_sha256 "
        "OR OLD.data_provenance_json IS NOT NEW.data_provenance_json "
        "OR OLD.calendar_code IS NOT NEW.calendar_code "
        "OR OLD.calendar_verification_status IS NOT NEW.calendar_verification_status "
        "OR OLD.calendar_provenance_json IS NOT NEW.calendar_provenance_json "
        "OR OLD.fee_schedule_code IS NOT NEW.fee_schedule_code "
        "OR OLD.fee_assumptions_json IS NOT NEW.fee_assumptions_json "
        "OR OLD.slippage_bps IS NOT NEW.slippage_bps "
        "OR OLD.execution_assumptions_json IS NOT NEW.execution_assumptions_json "
        "OR OLD.created_by IS NOT NEW.created_by "
        "OR OLD.created_at IS NOT NEW.created_at "
        "OR (OLD.is_locked = 1 AND NEW.is_locked = 0) "
        "BEGIN SELECT RAISE(ABORT, 'strategy_versions configuration is immutable'); END;"
    ).execute_if(dialect="sqlite"),
)
event.listen(
    ValidationRunModel.__table__,
    "after_create",
    DDL(  # type: ignore[no-untyped-call]
        "CREATE TRIGGER IF NOT EXISTS trg_validation_runs_no_delete "
        "BEFORE DELETE ON validation_runs "
        "BEGIN SELECT RAISE(ABORT, 'validation_runs records cannot be deleted'); END;"
    ).execute_if(dialect="sqlite"),
)
event.listen(
    ValidationRunModel.__table__,
    "after_create",
    DDL(  # type: ignore[no-untyped-call]
        "CREATE TRIGGER IF NOT EXISTS trg_validation_runs_immutable "
        "BEFORE UPDATE ON validation_runs "
        "WHEN OLD.validation_status IN ('PASSED', 'FAILED', 'INVALIDATED') AND ("
        "OLD.strategy_version_id IS NOT NEW.strategy_version_id "
        "OR OLD.strategy_id IS NOT NEW.strategy_id "
        "OR OLD.version_number IS NOT NEW.version_number "
        "OR OLD.config_hash_sha256 IS NOT NEW.config_hash_sha256 "
        "OR OLD.backtest_run_id IS NOT NEW.backtest_run_id "
        "OR OLD.dataset_id IS NOT NEW.dataset_id "
        "OR OLD.dataset_checksum_sha256 IS NOT NEW.dataset_checksum_sha256 "
        "OR OLD.quant_engine_version IS NOT NEW.quant_engine_version "
        "OR OLD.reference_validation_version IS NOT NEW.reference_validation_version "
        "OR OLD.test_suite_id IS NOT NEW.test_suite_id "
        "OR OLD.tolerance_profile_json IS NOT NEW.tolerance_profile_json "
        "OR OLD.failed_check_count IS NOT NEW.failed_check_count "
        "OR OLD.total_check_count IS NOT NEW.total_check_count "
        "OR OLD.results_summary_json IS NOT NEW.results_summary_json "
        "OR OLD.validated_by IS NOT NEW.validated_by "
        "OR OLD.validation_timestamp IS NOT NEW.validation_timestamp "
        "OR OLD.created_at IS NOT NEW.created_at "
        "OR (OLD.validation_status IS NOT NEW.validation_status "
        "AND NOT (OLD.validation_status = 'PASSED' AND NEW.validation_status = 'INVALIDATED'))"
        ") BEGIN SELECT RAISE(ABORT, 'finalized validation_runs records are immutable'); END;"
    ).execute_if(dialect="sqlite"),
)
event.listen(
    PaperDeploymentSnapshotModel.__table__,
    "after_create",
    DDL(  # type: ignore[no-untyped-call]
        "CREATE TRIGGER IF NOT EXISTS trg_paper_snapshots_no_delete "
        "BEFORE DELETE ON paper_deployment_snapshots "
        "BEGIN SELECT RAISE(ABORT, 'paper_deployment_snapshots cannot be deleted'); END;"
    ).execute_if(dialect="sqlite"),
)
event.listen(
    PaperDeploymentSnapshotModel.__table__,
    "after_create",
    DDL(  # type: ignore[no-untyped-call]
        "CREATE TRIGGER IF NOT EXISTS trg_paper_snapshots_immutable "
        "BEFORE UPDATE ON paper_deployment_snapshots "
        "WHEN OLD.snapshot_version IS NOT NEW.snapshot_version "
        "OR OLD.strategy_version_id IS NOT NEW.strategy_version_id "
        "OR OLD.promotion_id IS NOT NEW.promotion_id "
        "OR OLD.account_id IS NOT NEW.account_id "
        "OR OLD.instrument_id IS NOT NEW.instrument_id "
        "OR OLD.instrument_universe_json IS NOT NEW.instrument_universe_json "
        "OR OLD.parameters_json IS NOT NEW.parameters_json "
        "OR OLD.risk_config_json IS NOT NEW.risk_config_json "
        "OR OLD.starting_paper_capital IS NOT NEW.starting_paper_capital "
        "OR OLD.calendar_code IS NOT NEW.calendar_code "
        "OR OLD.calendar_verification_status IS NOT NEW.calendar_verification_status "
        "OR OLD.fee_schedule_code IS NOT NEW.fee_schedule_code "
        "OR OLD.execution_assumptions_json IS NOT NEW.execution_assumptions_json "
        "OR OLD.dataset_id IS NOT NEW.dataset_id "
        "OR OLD.dataset_version IS NOT NEW.dataset_version "
        "OR OLD.dataset_checksum_sha256 IS NOT NEW.dataset_checksum_sha256 "
        "OR OLD.session_config_json IS NOT NEW.session_config_json "
        "OR OLD.snapshot_checksum_sha256 IS NOT NEW.snapshot_checksum_sha256 "
        "OR OLD.approved_by IS NOT NEW.approved_by "
        "OR OLD.approved_at IS NOT NEW.approved_at "
        "OR OLD.idempotency_request_hash IS NOT NEW.idempotency_request_hash "
        "OR OLD.created_at IS NOT NEW.created_at "
        "OR (OLD.paper_session_id IS NOT NULL "
        "AND NEW.paper_session_id IS NOT OLD.paper_session_id) "
        "OR (NEW.deployment_status IS NOT OLD.deployment_status AND NOT ("
        "(OLD.deployment_status = 'APPROVED_READY' "
        "AND NEW.deployment_status IN ('ACTIVE', 'ARCHIVED')) "
        "OR (OLD.deployment_status = 'ACTIVE' "
        "AND NEW.deployment_status IN ('PAUSED', 'ARCHIVED')) "
        "OR (OLD.deployment_status = 'PAUSED' "
        "AND NEW.deployment_status IN ('ACTIVE', 'ARCHIVED')))) "
        "BEGIN SELECT RAISE(ABORT, 'paper_deployment_snapshots configuration is immutable'); END;"
    ).execute_if(dialect="sqlite"),
)
event.listen(
    StrategyPromotionModel.__table__,
    "after_create",
    DDL(  # type: ignore[no-untyped-call]
        "CREATE TRIGGER IF NOT EXISTS trg_strategy_promotions_no_delete "
        "BEFORE DELETE ON strategy_promotions "
        "BEGIN SELECT RAISE(ABORT, 'strategy_promotions cannot be deleted'); END;"
    ).execute_if(dialect="sqlite"),
)
event.listen(
    StrategyPromotionModel.__table__,
    "after_create",
    DDL(  # type: ignore[no-untyped-call]
        "CREATE TRIGGER IF NOT EXISTS trg_strategy_promotions_state_machine "
        "BEFORE UPDATE ON strategy_promotions "
        "WHEN OLD.current_state IS NOT NEW.current_state AND NOT ("
        "(OLD.current_state = 'DRAFT' AND NEW.current_state IN ("
        "'RESEARCH_VALIDATION_PENDING', 'PAPER_REJECTED', 'PAPER_ARCHIVED')) "
        "OR (OLD.current_state = 'RESEARCH_VALIDATION_PENDING' AND NEW.current_state IN ("
        "'ELIGIBLE_FOR_REVIEW', 'RESEARCH_REJECTED')) "
        "OR (OLD.current_state = 'RESEARCH_REJECTED' AND NEW.current_state IN ("
        "'RESEARCH_VALIDATION_PENDING', 'PAPER_ARCHIVED')) "
        "OR (OLD.current_state = 'ELIGIBLE_FOR_REVIEW' AND NEW.current_state IN ("
        "'APPROVED_FOR_PAPER', 'PAPER_REJECTED', 'RESEARCH_VALIDATION_PENDING')) "
        "OR (OLD.current_state = 'APPROVED_FOR_PAPER' AND NEW.current_state IN ("
        "'PAPER_ACTIVE', 'PAPER_PAUSED', 'PAPER_REJECTED', 'PAPER_ARCHIVED')) "
        "OR (OLD.current_state = 'PAPER_ACTIVE' AND NEW.current_state IN ("
        "'PAPER_PAUSED', 'PAPER_ARCHIVED')) "
        "OR (OLD.current_state = 'PAPER_PAUSED' AND NEW.current_state IN ("
        "'PAPER_ACTIVE', 'APPROVED_FOR_PAPER', 'PAPER_REJECTED', 'PAPER_ARCHIVED')) "
        "OR (OLD.current_state = 'PAPER_REJECTED' AND NEW.current_state IN ('PAPER_ARCHIVED')) "
        "OR (OLD.current_state = 'PAPER_ARCHIVED' AND NEW.current_state IN ("
        "'RESEARCH_VALIDATION_PENDING'))"
        ") BEGIN SELECT RAISE(ABORT, 'forbidden strategy_promotions state transition'); END;"
    ).execute_if(dialect="sqlite"),
)
event.listen(
    StrategyPromotionModel.__table__,
    "after_create",
    DDL(  # type: ignore[no-untyped-call]
        "CREATE TRIGGER IF NOT EXISTS trg_strategy_promotions_guard_insert "
        "BEFORE INSERT ON strategy_promotions "
        "WHEN NEW.current_state <> 'DRAFT' "
        "OR NEW.eligibility_status <> 'NOT_EVALUATED' "
        "OR NEW.reviewer_id IS NOT NULL "
        "OR NEW.reviewer_role IS NOT NULL "
        "OR NEW.approval_timestamp IS NOT NULL "
        "OR NEW.approval_decision IS NOT NULL "
        "OR NEW.approval_notes IS NOT NULL "
        "OR NEW.rejection_reason IS NOT NULL "
        "OR NEW.validation_evidence_json IS NOT NULL "
        "OR NEW.approved_risk_config_json IS NOT NULL "
        "BEGIN SELECT RAISE(ABORT, 'strategy_promotions must initialize in DRAFT'); END;"
    ).execute_if(dialect="sqlite"),
)
event.listen(
    StrategyPromotionModel.__table__,
    "after_create",
    DDL(  # type: ignore[no-untyped-call]
        "CREATE TRIGGER IF NOT EXISTS trg_strategy_promotions_metadata_integrity "
        "BEFORE UPDATE ON strategy_promotions "
        "WHEN OLD.id IS NOT NEW.id "
        "OR OLD.strategy_version_id IS NOT NEW.strategy_version_id "
        "OR OLD.created_at IS NOT NEW.created_at "
        "OR (OLD.idempotency_key IS NOT NULL AND OLD.idempotency_key IS NOT NEW.idempotency_key) "
        "OR (OLD.approval_decision = 'REVOKED' AND ("
        "    (NEW.current_state IS NOT OLD.current_state "
        "     AND NOT (OLD.current_state = 'PAPER_REJECTED' "
        "     AND NEW.current_state = 'PAPER_ARCHIVED')) "
        "    OR OLD.eligibility_status IS NOT NEW.eligibility_status "
        "    OR OLD.eligibility_policy_json IS NOT NEW.eligibility_policy_json "
        "    OR OLD.eligibility_report_json IS NOT NEW.eligibility_report_json "
        "    OR OLD.reviewer_id IS NOT NEW.reviewer_id "
        "    OR OLD.reviewer_role IS NOT NEW.reviewer_role "
        "    OR OLD.approval_timestamp IS NOT NEW.approval_timestamp "
        "    OR OLD.approval_decision IS NOT NEW.approval_decision "
        "    OR OLD.approval_notes IS NOT NEW.approval_notes "
        "    OR OLD.rejection_reason IS NOT NEW.rejection_reason "
        "    OR OLD.validation_evidence_json IS NOT NEW.validation_evidence_json "
        "    OR OLD.approved_risk_config_json IS NOT NEW.approved_risk_config_json)) "
        "OR (OLD.current_state IS NEW.current_state AND ("
        "    OLD.eligibility_status IS NOT NEW.eligibility_status "
        "    OR OLD.eligibility_policy_json IS NOT NEW.eligibility_policy_json "
        "    OR OLD.eligibility_report_json IS NOT NEW.eligibility_report_json "
        "    OR OLD.reviewer_id IS NOT NEW.reviewer_id "
        "    OR OLD.reviewer_role IS NOT NEW.reviewer_role "
        "    OR OLD.approval_timestamp IS NOT NEW.approval_timestamp "
        "    OR OLD.approval_decision IS NOT NEW.approval_decision "
        "    OR OLD.approval_notes IS NOT NEW.approval_notes "
        "    OR OLD.rejection_reason IS NOT NEW.rejection_reason "
        "    OR OLD.validation_evidence_json IS NOT NEW.validation_evidence_json "
        "    OR OLD.approved_risk_config_json IS NOT NEW.approved_risk_config_json)) "
        "OR (NEW.current_state = 'APPROVED_FOR_PAPER' "
        "    AND OLD.current_state = 'ELIGIBLE_FOR_REVIEW' "
        "    AND ("
        "        OLD.eligibility_status NOT IN ('ELIGIBLE', 'REVIEW_REQUIRED') "
        "        OR NEW.approval_decision IS NOT 'APPROVED' "
        "        OR NEW.reviewer_id IS NULL OR length(trim(NEW.reviewer_id)) < 2 "
        "        OR NEW.reviewer_role IS NULL "
        "        OR NEW.reviewer_role NOT IN ('PORTFOLIO_MANAGER', 'RISK_REVIEWER') "
        "        OR NEW.approval_timestamp IS NULL "
        "        OR NEW.approval_notes IS NULL OR length(trim(NEW.approval_notes)) = 0 "
        "        OR NEW.rejection_reason IS NOT NULL "
        "        OR NEW.validation_evidence_json IS NULL "
        "        OR NEW.approved_risk_config_json IS NULL)) "
        "OR (NEW.current_state = 'PAPER_REJECTED' "
        "    AND OLD.current_state IN ('APPROVED_FOR_PAPER', 'PAPER_PAUSED') "
        "    AND ("
        "        OLD.approval_decision IS NOT 'APPROVED' "
        "        OR NEW.approval_decision IS NOT 'REVOKED' "
        "        OR NEW.reviewer_id IS NULL OR length(trim(NEW.reviewer_id)) < 2 "
        "        OR NEW.reviewer_role IS NULL "
        "        OR NEW.reviewer_role NOT IN ('PORTFOLIO_MANAGER', 'RISK_REVIEWER') "
        "        OR NEW.rejection_reason IS NULL OR length(trim(NEW.rejection_reason)) < 3 "
        "        OR OLD.approval_timestamp IS NOT NEW.approval_timestamp "
        "        OR OLD.approval_notes IS NOT NEW.approval_notes "
        "        OR OLD.validation_evidence_json IS NOT NEW.validation_evidence_json "
        "        OR OLD.approved_risk_config_json IS NOT NEW.approved_risk_config_json)) "
        "OR (NEW.current_state IN ('PAPER_ACTIVE', 'PAPER_PAUSED') AND ("
        "    OLD.approval_decision IS NOT 'APPROVED' "
        "    OR OLD.reviewer_id IS NOT NEW.reviewer_id "
        "    OR OLD.reviewer_role IS NOT NEW.reviewer_role "
        "    OR OLD.approval_timestamp IS NOT NEW.approval_timestamp "
        "    OR OLD.approval_decision IS NOT NEW.approval_decision "
        "    OR OLD.approval_notes IS NOT NEW.approval_notes "
        "    OR OLD.rejection_reason IS NOT NEW.rejection_reason "
        "    OR OLD.validation_evidence_json IS NOT NEW.validation_evidence_json "
        "    OR OLD.approved_risk_config_json IS NOT NEW.approved_risk_config_json)) "
        "BEGIN SELECT RAISE(ABORT, 'strategy_promotions approval metadata integrity'); END;"
    ).execute_if(dialect="sqlite"),
)
