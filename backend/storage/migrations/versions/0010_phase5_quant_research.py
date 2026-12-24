"""Phase 5 quantitative research, walk-forward, optimization, robustness, and portfolio tables.

Revision ID: 0010_phase5_quant_research
Revises: 0009_phase3_remediation
Create Date: 2026-12-24 12:35:00+00:00
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "0010_phase5_quant_research"
down_revision: str | Sequence[str] | None = "0009_phase3_remediation"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_MONEY = sa.Numeric(precision=20, scale=8)
_BIGINT_PK = sa.BigInteger().with_variant(sa.Integer(), "sqlite")
_JSON_TYPE = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    """Create Phase 5 quantitative research persistence tables."""
    op.create_table(
        "research_experiments",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("experiment_type", sa.String(length=32), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("strategy_id", sa.String(length=64), nullable=True),
        sa.Column("strategy_version", sa.String(length=32), nullable=True),
        sa.Column("dataset_id", sa.Uuid(), nullable=True),
        sa.Column("dataset_version", sa.Integer(), nullable=True),
        sa.Column("dataset_checksum_sha256", sa.String(length=64), nullable=True),
        sa.Column("timeframe", sa.String(length=16), nullable=True),
        sa.Column("random_seed", sa.Integer(), nullable=True),
        sa.Column("config_json", _JSON_TYPE, nullable=False),
        sa.Column("assumptions_json", _JSON_TYPE, nullable=False),
        sa.Column("summary_json", _JSON_TYPE, nullable=True),
        sa.Column("warnings_json", _JSON_TYPE, nullable=False),
        sa.Column("error_message", sa.String(length=512), nullable=True),
        sa.Column("cancel_requested", sa.Boolean(), nullable=False),
        sa.Column("progress_completed", sa.Integer(), nullable=False),
        sa.Column("progress_total", sa.Integer(), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "experiment_type IN ('WALK_FORWARD', 'OPTIMIZATION', 'ROBUSTNESS', "
            "'EXECUTION_SENSITIVITY', 'PORTFOLIO_RESEARCH', 'MULTI_COMPARISON')",
            name=op.f("ck_research_experiments_research_experiment_type_valid"),
        ),
        sa.CheckConstraint(
            "status IN ('PENDING', 'RUNNING', 'COMPLETED', 'FAILED', "
            "'CANCEL_REQUESTED', 'CANCELLED')",
            name=op.f("ck_research_experiments_research_experiment_status_valid"),
        ),
        sa.CheckConstraint(
            "progress_completed >= 0 AND progress_total >= 0",
            name=op.f("ck_research_experiments_research_experiment_progress_non_negative"),
        ),
        sa.ForeignKeyConstraint(
            ["dataset_id"],
            ["historical_datasets.id"],
            name=op.f("fk_research_experiments_dataset_id_historical_datasets"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_research_experiments")),
        sa.UniqueConstraint(
            "idempotency_key",
            name=op.f("uq_research_experiments_idempotency_key"),
        ),
    )
    op.create_index(
        "ix_research_experiments_type_status",
        "research_experiments",
        ["experiment_type", "status", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_research_experiments_strategy_dataset",
        "research_experiments",
        ["strategy_id", "dataset_id"],
        unique=False,
    )

    op.create_table(
        "walk_forward_windows",
        sa.Column("id", _BIGINT_PK, autoincrement=True, nullable=False),
        sa.Column("experiment_id", sa.Uuid(), nullable=False),
        sa.Column("window_index", sa.Integer(), nullable=False),
        sa.Column("window_mode", sa.String(length=16), nullable=False),
        sa.Column("train_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("train_end", sa.DateTime(timezone=True), nullable=False),
        sa.Column("val_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("val_end", sa.DateTime(timezone=True), nullable=False),
        sa.Column("oos_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("oos_end", sa.DateTime(timezone=True), nullable=False),
        sa.Column("purge_bars", sa.Integer(), nullable=False),
        sa.Column("embargo_bars", sa.Integer(), nullable=False),
        sa.Column("warmup_bars", sa.Integer(), nullable=False),
        sa.Column("selected_params_json", _JSON_TYPE, nullable=False),
        sa.Column("selection_objective", sa.String(length=32), nullable=False),
        sa.Column("train_metrics_json", _JSON_TYPE, nullable=False),
        sa.Column("val_metrics_json", _JSON_TYPE, nullable=False),
        sa.Column("oos_metrics_json", _JSON_TYPE, nullable=False),
        sa.Column("oos_initial_equity", _MONEY, nullable=False),
        sa.Column("oos_final_equity", _MONEY, nullable=False),
        sa.Column("oos_net_return_pct", _MONEY, nullable=True),
        sa.Column("oos_trades_count", sa.Integer(), nullable=False),
        sa.Column("insufficient_data", sa.Boolean(), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "window_index >= 0",
            name=op.f("ck_walk_forward_windows_walk_forward_window_index_non_negative"),
        ),
        sa.CheckConstraint(
            "window_mode IN ('ROLLING', 'EXPANDING')",
            name=op.f("ck_walk_forward_windows_walk_forward_window_mode_valid"),
        ),
        sa.CheckConstraint(
            "status IN ('COMPLETED', 'INSUFFICIENT_DATA', 'REJECTED')",
            name=op.f("ck_walk_forward_windows_walk_forward_window_status_valid"),
        ),
        sa.ForeignKeyConstraint(
            ["experiment_id"],
            ["research_experiments.id"],
            name=op.f("fk_walk_forward_windows_experiment_id_research_experiments"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_walk_forward_windows")),
        sa.UniqueConstraint(
            "experiment_id",
            "window_index",
            name="uq_wf_window_experiment_idx",
        ),
    )

    op.create_table(
        "optimization_trials",
        sa.Column("id", _BIGINT_PK, autoincrement=True, nullable=False),
        sa.Column("experiment_id", sa.Uuid(), nullable=False),
        sa.Column("trial_index", sa.Integer(), nullable=False),
        sa.Column("params_json", _JSON_TYPE, nullable=False),
        sa.Column("params_hash", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("train_score", _MONEY, nullable=True),
        sa.Column("val_score", _MONEY, nullable=True),
        sa.Column("train_metrics_json", _JSON_TYPE, nullable=True),
        sa.Column("val_metrics_json", _JSON_TYPE, nullable=True),
        sa.Column("is_selected", sa.Boolean(), nullable=False),
        sa.Column("failure_reason", sa.String(length=255), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "trial_index >= 0",
            name=op.f("ck_optimization_trials_opt_trial_index_non_negative"),
        ),
        sa.CheckConstraint(
            "status IN ('COMPLETED', 'FAILED', 'PRUNED', 'SKIPPED')",
            name=op.f("ck_optimization_trials_opt_trial_status_valid"),
        ),
        sa.ForeignKeyConstraint(
            ["experiment_id"],
            ["research_experiments.id"],
            name=op.f("fk_optimization_trials_experiment_id_research_experiments"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_optimization_trials")),
        sa.UniqueConstraint(
            "experiment_id",
            "trial_index",
            name="uq_opt_trial_experiment_idx",
        ),
    )
    op.create_index(
        "ix_opt_trials_experiment_selected",
        "optimization_trials",
        ["experiment_id", "is_selected"],
        unique=False,
    )

    op.create_table(
        "robustness_results",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("experiment_id", sa.Uuid(), nullable=False),
        sa.Column("backtest_run_id", sa.Uuid(), nullable=True),
        sa.Column("analysis_type", sa.String(length=32), nullable=False),
        sa.Column("sample_size", sa.Integer(), nullable=False),
        sa.Column("sufficient_sample", sa.Boolean(), nullable=False),
        sa.Column("assumptions_json", _JSON_TYPE, nullable=False),
        sa.Column("results_json", _JSON_TYPE, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "analysis_type IN ('MONTE_CARLO', 'BOOTSTRAP', 'SENSITIVITY', 'OVERFITTING')",
            name=op.f("ck_robustness_results_robustness_analysis_type_valid"),
        ),
        sa.CheckConstraint(
            "sample_size >= 0",
            name=op.f("ck_robustness_results_robustness_sample_size_non_negative"),
        ),
        sa.ForeignKeyConstraint(
            ["backtest_run_id"],
            ["backtest_runs.id"],
            name=op.f("fk_robustness_results_backtest_run_id_backtest_runs"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["experiment_id"],
            ["research_experiments.id"],
            name=op.f("fk_robustness_results_experiment_id_research_experiments"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_robustness_results")),
    )
    op.create_index(
        "ix_robustness_results_experiment",
        "robustness_results",
        ["experiment_id", "analysis_type"],
        unique=False,
    )

    op.create_table(
        "portfolio_research_runs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("experiment_id", sa.Uuid(), nullable=False),
        sa.Column("optimization_method", sa.String(length=32), nullable=False),
        sa.Column("estimation_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("estimation_end", sa.DateTime(timezone=True), nullable=False),
        sa.Column("oos_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("oos_end", sa.DateTime(timezone=True), nullable=False),
        sa.Column("weights_json", _JSON_TYPE, nullable=False),
        sa.Column("correlation_matrix_json", _JSON_TYPE, nullable=False),
        sa.Column("covariance_matrix_json", _JSON_TYPE, nullable=False),
        sa.Column("risk_contributions_json", _JSON_TYPE, nullable=False),
        sa.Column("in_sample_metrics_json", _JSON_TYPE, nullable=False),
        sa.Column("oos_metrics_json", _JSON_TYPE, nullable=False),
        sa.Column("constraints_json", _JSON_TYPE, nullable=False),
        sa.Column("warnings_json", _JSON_TYPE, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "optimization_method IN ('EQUAL_WEIGHT', 'INVERSE_VOLATILITY', "
            "'MIN_VARIANCE', 'RISK_PARITY', 'MAX_SHARPE')",
            name=op.f("ck_portfolio_research_runs_portfolio_research_method_valid"),
        ),
        sa.ForeignKeyConstraint(
            ["experiment_id"],
            ["research_experiments.id"],
            name=op.f("fk_portfolio_research_runs_experiment_id_research_experiments"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_portfolio_research_runs")),
    )
    op.create_index(
        "ix_portfolio_research_experiment",
        "portfolio_research_runs",
        ["experiment_id"],
        unique=False,
    )

    op.create_table(
        "strategy_comparison_runs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("experiment_id", sa.Uuid(), nullable=False),
        sa.Column("backtest_run_ids_json", _JSON_TYPE, nullable=False),
        sa.Column("weights_json", _JSON_TYPE, nullable=False),
        sa.Column("scorecard_json", _JSON_TYPE, nullable=False),
        sa.Column("ranking_json", _JSON_TYPE, nullable=False),
        sa.Column("assumptions_matched", sa.Boolean(), nullable=False),
        sa.Column("warnings_json", _JSON_TYPE, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["experiment_id"],
            ["research_experiments.id"],
            name=op.f("fk_strategy_comparison_runs_experiment_id_research_experiments"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_strategy_comparison_runs")),
    )
    op.create_index(
        "ix_strategy_comparison_experiment",
        "strategy_comparison_runs",
        ["experiment_id"],
        unique=False,
    )


def downgrade() -> None:
    """Drop Phase 5 quantitative research tables in reverse dependency order."""
    op.drop_index("ix_strategy_comparison_experiment", table_name="strategy_comparison_runs")
    op.drop_table("strategy_comparison_runs")

    op.drop_index("ix_portfolio_research_experiment", table_name="portfolio_research_runs")
    op.drop_table("portfolio_research_runs")

    op.drop_index("ix_robustness_results_experiment", table_name="robustness_results")
    op.drop_table("robustness_results")

    op.drop_index("ix_opt_trials_experiment_selected", table_name="optimization_trials")
    op.drop_table("optimization_trials")

    op.drop_table("walk_forward_windows")

    op.drop_index("ix_research_experiments_strategy_dataset", table_name="research_experiments")
    op.drop_index("ix_research_experiments_type_status", table_name="research_experiments")
    op.drop_table("research_experiments")
