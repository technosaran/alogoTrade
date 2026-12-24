"""Phase 5.5 research-to-paper promotion governance, versioning, and deployment snapshots.

Revision ID: 0012_phase55_promotion_gov
Revises: 0011_fx_base_quote_currencies
Create Date: 2026-12-24 21:00:00+00:00
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

from backend.storage.models.types import BIGINT_PK_TYPE, JSON_VARIANT_TYPE, MONEY_NUMERIC

revision: str = "0012_phase55_promotion_gov"
down_revision: str | Sequence[str] | None = "0011_fx_base_quote_currencies"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create strategy_versions, strategy_promotions, promotion_audit_events, and snapshots."""
    op.create_table(
        "strategy_versions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("strategy_id", sa.String(length=64), nullable=False),
        sa.Column("version_number", sa.Integer(), nullable=False),
        sa.Column("version_tag", sa.String(length=64), nullable=False),
        sa.Column("config_hash_sha256", sa.String(length=64), nullable=False),
        sa.Column("strategy_source_ref", sa.String(length=256), nullable=False),
        sa.Column("strategy_code_version", sa.String(length=32), nullable=False),
        sa.Column("parameters_json", JSON_VARIANT_TYPE, nullable=False),
        sa.Column("instrument_universe_json", JSON_VARIANT_TYPE, nullable=False),
        sa.Column("market_region", sa.String(length=32), nullable=False),
        sa.Column("timeframe", sa.String(length=16), nullable=False),
        sa.Column("indicator_config_json", JSON_VARIANT_TYPE, nullable=False),
        sa.Column("entry_rules", sa.Text(), nullable=False),
        sa.Column("exit_rules", sa.Text(), nullable=False),
        sa.Column("position_sizing_rule", sa.Text(), nullable=False),
        sa.Column("risk_constraints_rule", sa.Text(), nullable=False),
        sa.Column("risk_config_json", JSON_VARIANT_TYPE, nullable=False),
        sa.Column("backtest_run_id", sa.Uuid(), nullable=False),
        sa.Column("walk_forward_experiment_id", sa.Uuid(), nullable=True),
        sa.Column("monte_carlo_experiment_id", sa.Uuid(), nullable=True),
        sa.Column("bootstrap_experiment_id", sa.Uuid(), nullable=True),
        sa.Column("overfitting_experiment_id", sa.Uuid(), nullable=True),
        sa.Column("sensitivity_experiment_id", sa.Uuid(), nullable=True),
        sa.Column("dataset_id", sa.Uuid(), nullable=False),
        sa.Column("dataset_version", sa.Integer(), nullable=False),
        sa.Column("dataset_checksum_sha256", sa.String(length=64), nullable=False),
        sa.Column("data_provenance_json", JSON_VARIANT_TYPE, nullable=False),
        sa.Column("calendar_code", sa.String(length=64), nullable=False),
        sa.Column("calendar_verification_status", sa.String(length=32), nullable=False),
        sa.Column("calendar_provenance_json", JSON_VARIANT_TYPE, nullable=False),
        sa.Column("fee_schedule_code", sa.String(length=64), nullable=False),
        sa.Column("fee_assumptions_json", JSON_VARIANT_TYPE, nullable=False),
        sa.Column("slippage_bps", MONEY_NUMERIC, nullable=False),
        sa.Column("execution_assumptions_json", JSON_VARIANT_TYPE, nullable=False),
        sa.Column("is_locked", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("lifecycle_status", sa.String(length=32), nullable=False, server_default="DRAFT"),
        sa.Column("created_by", sa.String(length=64), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("version_number >= 1", name="sv_version_number_positive"),
        sa.CheckConstraint("slippage_bps >= 0", name="sv_slippage_non_negative"),
        sa.CheckConstraint(
            "lifecycle_status IN ('DRAFT', 'RESEARCH_VALIDATION_PENDING', "
            "'RESEARCH_REJECTED', 'ELIGIBLE_FOR_REVIEW', 'APPROVED_FOR_PAPER', "
            "'PAPER_ACTIVE', 'PAPER_PAUSED', 'PAPER_REJECTED', 'PAPER_ARCHIVED')",
            name="sv_lifecycle_status_valid",
        ),
        sa.ForeignKeyConstraint(["backtest_run_id"], ["backtest_runs.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["dataset_id"], ["historical_datasets.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(
            ["walk_forward_experiment_id"], ["research_experiments.id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["monte_carlo_experiment_id"], ["research_experiments.id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["bootstrap_experiment_id"], ["research_experiments.id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["overfitting_experiment_id"], ["research_experiments.id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["sensitivity_experiment_id"], ["research_experiments.id"], ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("idempotency_key"),
        sa.UniqueConstraint("strategy_id", "version_number", name="uq_strategy_version_num"),
    )
    op.create_index(
        "ix_strategy_versions_strategy_status",
        "strategy_versions",
        ["strategy_id", "lifecycle_status"],
    )
    op.create_index("ix_strategy_versions_created", "strategy_versions", ["created_at"])

    op.create_table(
        "strategy_promotions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("strategy_version_id", sa.Uuid(), nullable=False),
        sa.Column("current_state", sa.String(length=32), nullable=False, server_default="DRAFT"),
        sa.Column(
            "eligibility_status",
            sa.String(length=24),
            nullable=False,
            server_default="NOT_EVALUATED",
        ),
        sa.Column("eligibility_policy_json", JSON_VARIANT_TYPE, nullable=False),
        sa.Column("eligibility_report_json", JSON_VARIANT_TYPE, nullable=True),
        sa.Column("reviewer_id", sa.String(length=64), nullable=True),
        sa.Column("reviewer_role", sa.String(length=32), nullable=True),
        sa.Column("approval_timestamp", sa.DateTime(timezone=True), nullable=True),
        sa.Column("approval_decision", sa.String(length=24), nullable=True),
        sa.Column("approval_notes", sa.String(length=1000), nullable=True),
        sa.Column("rejection_reason", sa.String(length=500), nullable=True),
        sa.Column("validation_evidence_json", JSON_VARIANT_TYPE, nullable=True),
        sa.Column("approved_risk_config_json", JSON_VARIANT_TYPE, nullable=True),
        sa.Column("idempotency_key", sa.String(length=128), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "current_state IN ('DRAFT', 'RESEARCH_VALIDATION_PENDING', "
            "'RESEARCH_REJECTED', 'ELIGIBLE_FOR_REVIEW', 'APPROVED_FOR_PAPER', "
            "'PAPER_ACTIVE', 'PAPER_PAUSED', 'PAPER_REJECTED', 'PAPER_ARCHIVED')",
            name="sp_current_state_valid",
        ),
        sa.CheckConstraint(
            "eligibility_status IN ('NOT_EVALUATED', 'ELIGIBLE', 'REVIEW_REQUIRED', 'BLOCKED')",
            name="sp_eligibility_status_valid",
        ),
        sa.ForeignKeyConstraint(
            ["strategy_version_id"], ["strategy_versions.id"], ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("idempotency_key"),
        sa.UniqueConstraint("strategy_version_id", name="uq_sp_strategy_version"),
    )
    op.create_index(
        "ix_strategy_promotions_state", "strategy_promotions", ["current_state", "updated_at"]
    )

    op.create_table(
        "promotion_audit_events",
        sa.Column("id", BIGINT_PK_TYPE, autoincrement=True, nullable=False),
        sa.Column("promotion_id", sa.Uuid(), nullable=False),
        sa.Column("strategy_version_id", sa.Uuid(), nullable=False),
        sa.Column("from_state", sa.String(length=32), nullable=True),
        sa.Column("to_state", sa.String(length=32), nullable=False),
        sa.Column("action", sa.String(length=48), nullable=False),
        sa.Column("actor", sa.String(length=64), nullable=False),
        sa.Column("request_id", sa.String(length=128), nullable=False),
        sa.Column("reason", sa.String(length=500), nullable=False),
        sa.Column("evidence_json", JSON_VARIANT_TYPE, nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "to_state IN ('DRAFT', 'RESEARCH_VALIDATION_PENDING', "
            "'RESEARCH_REJECTED', 'ELIGIBLE_FOR_REVIEW', 'APPROVED_FOR_PAPER', "
            "'PAPER_ACTIVE', 'PAPER_PAUSED', 'PAPER_REJECTED', 'PAPER_ARCHIVED')",
            name="pae_to_state_valid",
        ),
        sa.ForeignKeyConstraint(["promotion_id"], ["strategy_promotions.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(
            ["strategy_version_id"], ["strategy_versions.id"], ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_promotion_audit_events_promo_time",
        "promotion_audit_events",
        ["promotion_id", "occurred_at"],
    )
    op.create_index(
        "ix_promotion_audit_events_sv_time",
        "promotion_audit_events",
        ["strategy_version_id", "occurred_at"],
    )

    with op.batch_alter_table("paper_trading_sessions", schema=None) as batch_op:
        batch_op.add_column(sa.Column("strategy_version_id", sa.Uuid(), nullable=True))
        batch_op.create_foreign_key(
            "fk_paper_sessions_strategy_version",
            "strategy_versions",
            ["strategy_version_id"],
            ["id"],
            ondelete="RESTRICT",
        )

    op.create_index(
        "uq_paper_session_active_strategy_version",
        "paper_trading_sessions",
        ["strategy_version_id"],
        unique=True,
        sqlite_where=sa.text(
            "strategy_version_id IS NOT NULL AND status IN ('CREATED', 'RUNNING', 'PAUSED')"
        ),
        postgresql_where=sa.text(
            "strategy_version_id IS NOT NULL AND status IN ('CREATED', 'RUNNING', 'PAUSED')"
        ),
    )

    op.create_table(
        "paper_deployment_snapshots",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("snapshot_version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("strategy_version_id", sa.Uuid(), nullable=False),
        sa.Column("promotion_id", sa.Uuid(), nullable=False),
        sa.Column("paper_session_id", sa.Uuid(), nullable=True),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("instrument_id", sa.Uuid(), nullable=False),
        sa.Column("instrument_universe_json", JSON_VARIANT_TYPE, nullable=False),
        sa.Column("parameters_json", JSON_VARIANT_TYPE, nullable=False),
        sa.Column("risk_config_json", JSON_VARIANT_TYPE, nullable=False),
        sa.Column("starting_paper_capital", MONEY_NUMERIC, nullable=False),
        sa.Column("calendar_code", sa.String(length=64), nullable=False),
        sa.Column("calendar_verification_status", sa.String(length=32), nullable=False),
        sa.Column("fee_schedule_code", sa.String(length=64), nullable=False),
        sa.Column("execution_assumptions_json", JSON_VARIANT_TYPE, nullable=False),
        sa.Column("dataset_id", sa.Uuid(), nullable=False),
        sa.Column("dataset_version", sa.Integer(), nullable=False),
        sa.Column("dataset_checksum_sha256", sa.String(length=64), nullable=False),
        sa.Column("session_config_json", JSON_VARIANT_TYPE, nullable=False),
        sa.Column("snapshot_checksum_sha256", sa.String(length=64), nullable=False),
        sa.Column(
            "deployment_status",
            sa.String(length=24),
            nullable=False,
            server_default="APPROVED_READY",
        ),
        sa.Column("approved_by", sa.String(length=64), nullable=False),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("snapshot_version >= 1", name="pds_snapshot_version_positive"),
        sa.CheckConstraint("starting_paper_capital > 0", name="pds_starting_capital_positive"),
        sa.CheckConstraint(
            "deployment_status IN ('APPROVED_READY', 'ACTIVE', 'PAUSED', 'ARCHIVED')",
            name="pds_deployment_status_valid",
        ),
        sa.ForeignKeyConstraint(
            ["strategy_version_id"], ["strategy_versions.id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(["promotion_id"], ["strategy_promotions.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(
            ["paper_session_id"], ["paper_trading_sessions.id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(["account_id"], ["portfolio_accounts.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["instrument_id"], ["instruments.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["dataset_id"], ["historical_datasets.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("idempotency_key"),
        sa.UniqueConstraint("paper_session_id", name="uq_pds_paper_session"),
        sa.UniqueConstraint(
            "strategy_version_id", "snapshot_version", name="uq_pds_sv_snapshot_version"
        ),
    )
    op.create_index(
        "ix_pds_strategy_version_status",
        "paper_deployment_snapshots",
        ["strategy_version_id", "deployment_status"],
    )
    op.create_index(
        "ix_pds_account_status", "paper_deployment_snapshots", ["account_id", "deployment_status"]
    )
    op.create_index(
        "uq_pds_one_live_deployment_per_version",
        "paper_deployment_snapshots",
        ["strategy_version_id"],
        unique=True,
        sqlite_where=sa.text("deployment_status IN ('APPROVED_READY', 'ACTIVE', 'PAUSED')"),
        postgresql_where=sa.text("deployment_status IN ('APPROVED_READY', 'ACTIVE', 'PAUSED')"),
    )

    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        op.execute(
            "CREATE TRIGGER IF NOT EXISTS trg_promotion_audit_events_no_update "
            "BEFORE UPDATE ON promotion_audit_events "
            "BEGIN SELECT RAISE(ABORT, 'promotion_audit_events records are immutable'); END;"
        )
        op.execute(
            "CREATE TRIGGER IF NOT EXISTS trg_promotion_audit_events_no_delete "
            "BEFORE DELETE ON promotion_audit_events "
            "BEGIN SELECT RAISE(ABORT, 'promotion_audit_events records are immutable'); END;"
        )
    elif bind.dialect.name == "postgresql":
        op.execute(
            """
            CREATE TRIGGER trg_promotion_audit_events_immutable
            BEFORE UPDATE OR DELETE ON promotion_audit_events
            FOR EACH ROW
            EXECUTE FUNCTION prevent_phase3_audit_mutation();
            """
        )
        op.execute(
            """
            CREATE TRIGGER trg_promotion_audit_events_no_truncate
            BEFORE TRUNCATE ON promotion_audit_events
            FOR EACH STATEMENT
            EXECUTE FUNCTION prevent_phase3_audit_truncate();
            """
        )
        op.execute("REVOKE UPDATE, DELETE, TRUNCATE ON TABLE promotion_audit_events FROM PUBLIC;")


def downgrade() -> None:
    """Drop Phase 5.5 governance tables and paper session version column cleanly."""
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute(
            "DROP TRIGGER IF EXISTS trg_promotion_audit_events_no_truncate "
            "ON promotion_audit_events;"
        )
        op.execute(
            "DROP TRIGGER IF EXISTS trg_promotion_audit_events_immutable ON promotion_audit_events;"
        )
    elif bind.dialect.name == "sqlite":
        op.execute("DROP TRIGGER IF EXISTS trg_promotion_audit_events_no_delete;")
        op.execute("DROP TRIGGER IF EXISTS trg_promotion_audit_events_no_update;")

    op.drop_index("uq_pds_one_live_deployment_per_version", table_name="paper_deployment_snapshots")
    op.drop_index("ix_pds_account_status", table_name="paper_deployment_snapshots")
    op.drop_index("ix_pds_strategy_version_status", table_name="paper_deployment_snapshots")
    op.drop_table("paper_deployment_snapshots")

    op.drop_index("uq_paper_session_active_strategy_version", table_name="paper_trading_sessions")
    with op.batch_alter_table("paper_trading_sessions", schema=None) as batch_op:
        batch_op.drop_constraint("fk_paper_sessions_strategy_version", type_="foreignkey")
        batch_op.drop_column("strategy_version_id")

    op.drop_index("ix_promotion_audit_events_sv_time", table_name="promotion_audit_events")
    op.drop_index("ix_promotion_audit_events_promo_time", table_name="promotion_audit_events")
    op.drop_table("promotion_audit_events")

    op.drop_index("ix_strategy_promotions_state", table_name="strategy_promotions")
    op.drop_table("strategy_promotions")

    op.drop_index("ix_strategy_versions_created", table_name="strategy_versions")
    op.drop_index("ix_strategy_versions_strategy_status", table_name="strategy_versions")
    op.drop_table("strategy_versions")
