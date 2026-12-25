"""Phase 5 quantitative research, walk-forward, optimization, and portfolio ORM models."""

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
from backend.storage.models.types import BIGINT_PK_TYPE, JSON_VARIANT_TYPE, MONEY_NUMERIC


class ResearchExperimentModel(Base):
    """Persisted configuration, status, and summary for Phase 5 research runs."""

    __tablename__ = "research_experiments"
    __table_args__ = (
        CheckConstraint(
            "experiment_type IN ('WALK_FORWARD', 'OPTIMIZATION', 'ROBUSTNESS', "
            "'EXECUTION_SENSITIVITY', 'PORTFOLIO_RESEARCH', 'MULTI_COMPARISON', "
            "'MARKET_REGIME', 'STRATEGY_EVALUATION')",
            name="research_experiment_type_valid",
        ),
        CheckConstraint(
            "status IN ('PENDING', 'RUNNING', 'COMPLETED', 'FAILED', "
            "'CANCEL_REQUESTED', 'CANCELLED')",
            name="research_experiment_status_valid",
        ),
        CheckConstraint(
            "progress_completed >= 0 AND progress_total >= 0",
            name="research_experiment_progress_non_negative",
        ),
        Index("ix_research_experiments_type_status", "experiment_type", "status", "created_at"),
        Index("ix_research_experiments_strategy_dataset", "strategy_id", "dataset_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    experiment_type: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="PENDING")
    strategy_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    strategy_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    dataset_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(),
        ForeignKey("historical_datasets.id", ondelete="RESTRICT"),
        nullable=True,
    )
    dataset_version: Mapped[int | None] = mapped_column(Integer(), nullable=True)
    dataset_checksum_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    timeframe: Mapped[str | None] = mapped_column(String(16), nullable=True)
    random_seed: Mapped[int | None] = mapped_column(Integer(), nullable=True)
    config_json: Mapped[dict[str, object]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=dict
    )
    assumptions_json: Mapped[dict[str, object]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=dict
    )
    summary_json: Mapped[dict[str, object] | None] = mapped_column(JSON_VARIANT_TYPE, nullable=True)
    warnings_json: Mapped[list[str]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=list
    )
    error_message: Mapped[str | None] = mapped_column(String(512), nullable=True)
    cancel_requested: Mapped[bool] = mapped_column(Boolean(), nullable=False, default=False)
    progress_completed: Mapped[int] = mapped_column(Integer(), nullable=False, default=0)
    progress_total: Mapped[int] = mapped_column(Integer(), nullable=False, default=0)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True, unique=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )


class WalkForwardWindowModel(Base):
    """Per-window chronological walk-forward split results."""

    __tablename__ = "walk_forward_windows"
    __table_args__ = (
        CheckConstraint("window_index >= 0", name="walk_forward_window_index_non_negative"),
        CheckConstraint(
            "window_mode IN ('ROLLING', 'EXPANDING')",
            name="walk_forward_window_mode_valid",
        ),
        CheckConstraint(
            "status IN ('COMPLETED', 'INSUFFICIENT_DATA', 'REJECTED')",
            name="walk_forward_window_status_valid",
        ),
        UniqueConstraint("experiment_id", "window_index", name="uq_wf_window_experiment_idx"),
    )

    id: Mapped[int] = mapped_column(BIGINT_PK_TYPE, primary_key=True, autoincrement=True)
    experiment_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("research_experiments.id", ondelete="CASCADE"),
        nullable=False,
    )
    window_index: Mapped[int] = mapped_column(Integer(), nullable=False)
    window_mode: Mapped[str] = mapped_column(String(16), nullable=False)
    train_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    train_end: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    val_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    val_end: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    oos_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    oos_end: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    purge_bars: Mapped[int] = mapped_column(Integer(), nullable=False, default=0)
    embargo_bars: Mapped[int] = mapped_column(Integer(), nullable=False, default=0)
    warmup_bars: Mapped[int] = mapped_column(Integer(), nullable=False, default=0)
    selected_params_json: Mapped[dict[str, object]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=dict
    )
    selection_objective: Mapped[str] = mapped_column(String(32), nullable=False)
    train_metrics_json: Mapped[dict[str, object]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=dict
    )
    val_metrics_json: Mapped[dict[str, object]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=dict
    )
    oos_metrics_json: Mapped[dict[str, object]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=dict
    )
    oos_initial_equity: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    oos_final_equity: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    oos_net_return_pct: Mapped[Decimal | None] = mapped_column(MONEY_NUMERIC, nullable=True)
    oos_trades_count: Mapped[int] = mapped_column(Integer(), nullable=False, default=0)
    insufficient_data: Mapped[bool] = mapped_column(Boolean(), nullable=False, default=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="COMPLETED")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )


class OptimizationTrialModel(Base):
    """Individual hyperparameter trial evaluated strictly on train+validation data."""

    __tablename__ = "optimization_trials"
    __table_args__ = (
        CheckConstraint("trial_index >= 0", name="opt_trial_index_non_negative"),
        CheckConstraint(
            "status IN ('COMPLETED', 'FAILED', 'PRUNED', 'SKIPPED')",
            name="opt_trial_status_valid",
        ),
        UniqueConstraint("experiment_id", "trial_index", name="uq_opt_trial_experiment_idx"),
        Index("ix_opt_trials_experiment_selected", "experiment_id", "is_selected"),
    )

    id: Mapped[int] = mapped_column(BIGINT_PK_TYPE, primary_key=True, autoincrement=True)
    experiment_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("research_experiments.id", ondelete="CASCADE"),
        nullable=False,
    )
    trial_index: Mapped[int] = mapped_column(Integer(), nullable=False)
    params_json: Mapped[dict[str, object]] = mapped_column(JSON_VARIANT_TYPE, nullable=False)
    params_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="COMPLETED")
    train_score: Mapped[Decimal | None] = mapped_column(MONEY_NUMERIC, nullable=True)
    val_score: Mapped[Decimal | None] = mapped_column(MONEY_NUMERIC, nullable=True)
    train_metrics_json: Mapped[dict[str, object] | None] = mapped_column(
        JSON_VARIANT_TYPE, nullable=True
    )
    val_metrics_json: Mapped[dict[str, object] | None] = mapped_column(
        JSON_VARIANT_TYPE, nullable=True
    )
    is_selected: Mapped[bool] = mapped_column(Boolean(), nullable=False, default=False)
    failure_reason: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )


class RobustnessResultModel(Base):
    """Persisted Monte Carlo, Bootstrap, Sensitivity, and Overfitting diagnostic output."""

    __tablename__ = "robustness_results"
    __table_args__ = (
        CheckConstraint(
            "analysis_type IN ('MONTE_CARLO', 'BOOTSTRAP', 'SENSITIVITY', 'OVERFITTING', "
            "'MARKET_REGIME')",
            name="robustness_analysis_type_valid",
        ),
        CheckConstraint("sample_size >= 0", name="robustness_sample_size_non_negative"),
        Index("ix_robustness_results_experiment", "experiment_id", "analysis_type"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    experiment_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("research_experiments.id", ondelete="CASCADE"),
        nullable=False,
    )
    backtest_run_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(),
        ForeignKey("backtest_runs.id", ondelete="RESTRICT"),
        nullable=True,
    )
    analysis_type: Mapped[str] = mapped_column(String(32), nullable=False)
    sample_size: Mapped[int] = mapped_column(Integer(), nullable=False, default=0)
    sufficient_sample: Mapped[bool] = mapped_column(Boolean(), nullable=False, default=False)
    assumptions_json: Mapped[dict[str, object]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=dict
    )
    results_json: Mapped[dict[str, object]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=dict
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )


class PortfolioResearchRunModel(Base):
    """Persisted long-only, cash-settled multi-sleeve portfolio allocation research run."""

    __tablename__ = "portfolio_research_runs"
    __table_args__ = (
        CheckConstraint(
            "optimization_method IN ('EQUAL_WEIGHT', 'INVERSE_VOLATILITY', "
            "'MIN_VARIANCE', 'RISK_PARITY', 'MAX_SHARPE')",
            name="portfolio_research_method_valid",
        ),
        Index("ix_portfolio_research_experiment", "experiment_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    experiment_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("research_experiments.id", ondelete="CASCADE"),
        nullable=False,
    )
    optimization_method: Mapped[str] = mapped_column(String(32), nullable=False)
    estimation_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    estimation_end: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    oos_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    oos_end: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    weights_json: Mapped[dict[str, str]] = mapped_column(JSON_VARIANT_TYPE, nullable=False)
    correlation_matrix_json: Mapped[dict[str, object]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False
    )
    covariance_matrix_json: Mapped[dict[str, object]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False
    )
    risk_contributions_json: Mapped[dict[str, str]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False
    )
    in_sample_metrics_json: Mapped[dict[str, object]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False
    )
    oos_metrics_json: Mapped[dict[str, object]] = mapped_column(JSON_VARIANT_TYPE, nullable=False)
    constraints_json: Mapped[dict[str, object]] = mapped_column(JSON_VARIANT_TYPE, nullable=False)
    warnings_json: Mapped[list[str]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=list
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )


class StrategyComparisonRunModel(Base):
    """Persisted multi-criteria balanced ranking across verified matching backtest runs."""

    __tablename__ = "strategy_comparison_runs"
    __table_args__ = (Index("ix_strategy_comparison_experiment", "experiment_id"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    experiment_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("research_experiments.id", ondelete="CASCADE"),
        nullable=False,
    )
    backtest_run_ids_json: Mapped[list[str]] = mapped_column(JSON_VARIANT_TYPE, nullable=False)
    weights_json: Mapped[dict[str, str]] = mapped_column(JSON_VARIANT_TYPE, nullable=False)
    scorecard_json: Mapped[list[dict[str, object]]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False
    )
    ranking_json: Mapped[list[dict[str, object]]] = mapped_column(JSON_VARIANT_TYPE, nullable=False)
    assumptions_matched: Mapped[bool] = mapped_column(Boolean(), nullable=False, default=True)
    warnings_json: Mapped[list[str]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=list
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )


class StrategyEvaluationReportModel(Base):
    """Consolidated Phase 7 unified strategy evaluation research report."""

    __tablename__ = "strategy_evaluation_reports"
    __table_args__ = (
        CheckConstraint(
            "robustness_classification IN ('ROBUST_EVIDENCE', 'MODERATE_CAUTION', "
            "'FRAGILE_OVERFIT_RISK', 'INSUFFICIENT_EVIDENCE')",
            name="strategy_evaluation_classification_valid",
        ),
        Index(
            "ix_strategy_eval_reports_strategy_dataset",
            "strategy_id",
            "dataset_id",
            "created_at",
        ),
        Index(
            "ix_strategy_eval_reports_classification",
            "robustness_classification",
            "created_at",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    experiment_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("research_experiments.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    baseline_backtest_run_id: Mapped[uuid.UUID] = mapped_column(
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
    sensitivity_experiment_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(),
        ForeignKey("research_experiments.id", ondelete="RESTRICT"),
        nullable=True,
    )
    overfitting_experiment_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(),
        ForeignKey("research_experiments.id", ondelete="RESTRICT"),
        nullable=True,
    )
    regime_experiment_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(),
        ForeignKey("research_experiments.id", ondelete="RESTRICT"),
        nullable=True,
    )
    execution_experiment_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(),
        ForeignKey("research_experiments.id", ondelete="RESTRICT"),
        nullable=True,
    )
    strategy_id: Mapped[str] = mapped_column(String(64), nullable=False)
    strategy_version: Mapped[str] = mapped_column(String(32), nullable=False)
    dataset_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("historical_datasets.id", ondelete="RESTRICT"),
        nullable=False,
    )
    dataset_version: Mapped[int] = mapped_column(Integer(), nullable=False)
    dataset_checksum_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    timeframe: Mapped[str] = mapped_column(String(16), nullable=False)
    random_seed: Mapped[int] = mapped_column(Integer(), nullable=False)
    start_timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    end_timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    robustness_classification: Mapped[str] = mapped_column(String(32), nullable=False)
    report_json: Mapped[dict[str, object]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=dict
    )
    assumptions_json: Mapped[dict[str, object]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=dict
    )
    warnings_json: Mapped[list[str]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=list
    )
    reproducibility_hash_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )
