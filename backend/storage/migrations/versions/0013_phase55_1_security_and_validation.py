"""Phase 5.5.1 persistent independent validation evidence table.

Revision ID: 0013_phase55_1_validation
Revises: 0012_phase55_promotion_gov
Create Date: 2026-12-25 05:00:00+00:00
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

from backend.storage.models.types import JSON_VARIANT_TYPE

revision: str = "0013_phase55_1_validation"
down_revision: str | Sequence[str] | None = "0012_phase55_promotion_gov"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create validation_runs table with strict constraints and indexes."""
    op.create_table(
        "validation_runs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("strategy_version_id", sa.Uuid(), nullable=False),
        sa.Column("strategy_id", sa.String(length=64), nullable=False),
        sa.Column("version_number", sa.Integer(), nullable=False),
        sa.Column("config_hash_sha256", sa.String(length=64), nullable=False),
        sa.Column("backtest_run_id", sa.Uuid(), nullable=False),
        sa.Column("dataset_id", sa.Uuid(), nullable=False),
        sa.Column("dataset_checksum_sha256", sa.String(length=64), nullable=False),
        sa.Column("quant_engine_version", sa.String(length=64), nullable=False),
        sa.Column("reference_validation_version", sa.String(length=32), nullable=False),
        sa.Column("test_suite_id", sa.String(length=64), nullable=False),
        sa.Column("tolerance_profile_json", JSON_VARIANT_TYPE, nullable=False),
        sa.Column(
            "validation_status",
            sa.String(length=24),
            nullable=False,
            server_default="PENDING",
        ),
        sa.Column("failed_check_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("total_check_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("results_summary_json", JSON_VARIANT_TYPE, nullable=False),
        sa.Column("failure_reason", sa.String(length=500), nullable=True),
        sa.Column("validated_by", sa.String(length=64), nullable=False),
        sa.Column("validation_timestamp", sa.DateTime(timezone=True), nullable=False),
        sa.Column("invalidated_reason", sa.String(length=500), nullable=True),
        sa.Column("invalidated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("idempotency_key", sa.String(length=128), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "validation_status IN ('PENDING', 'PASSED', 'FAILED', 'INVALIDATED')",
            name="vr_validation_status_valid",
        ),
        sa.CheckConstraint("failed_check_count >= 0", name="vr_failed_count_non_negative"),
        sa.CheckConstraint("total_check_count >= 0", name="vr_total_count_non_negative"),
        sa.ForeignKeyConstraint(
            ["strategy_version_id"], ["strategy_versions.id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(["backtest_run_id"], ["backtest_runs.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["dataset_id"], ["historical_datasets.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("idempotency_key"),
    )
    op.create_index(
        "ix_validation_runs_sv_time",
        "validation_runs",
        ["strategy_version_id", "validation_timestamp"],
    )
    op.create_index(
        "ix_validation_runs_status",
        "validation_runs",
        ["validation_status", "validation_timestamp"],
    )


def downgrade() -> None:
    """Drop validation_runs table and indexes cleanly."""
    op.drop_index("ix_validation_runs_status", table_name="validation_runs")
    op.drop_index("ix_validation_runs_sv_time", table_name="validation_runs")
    op.drop_table("validation_runs")
