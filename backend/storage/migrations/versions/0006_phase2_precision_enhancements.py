"""Phase 2 precision enhancements: sub-bar execution dataset, volume impact, and corporate actions.

Revision ID: 0006_phase2_precision
Revises: 0005_phase2_remediation
Create Date: 2026-12-22 14:05:00+00:00
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "0006_phase2_precision"
down_revision: str | Sequence[str] | None = "0005_phase2_remediation"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_MONEY = sa.Numeric(precision=20, scale=8)
_JSON_TYPE = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    """Add sub-bar execution dataset, volume impact, session minutes, and corporate actions."""
    op.add_column(
        "backtest_runs",
        sa.Column(
            "volume_impact_bps",
            _MONEY,
            nullable=False,
            server_default="0",
        ),
    )
    op.add_column(
        "backtest_runs",
        sa.Column("execution_dataset_id", sa.Uuid(), nullable=True),
    )
    op.add_column(
        "backtest_runs",
        sa.Column(
            "session_minutes_per_day",
            sa.Integer(),
            nullable=False,
            server_default="390",
        ),
    )
    op.add_column(
        "backtest_runs",
        sa.Column("corporate_actions", _JSON_TYPE, nullable=True),
    )

    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.create_foreign_key(
            op.f("fk_backtest_runs_execution_dataset_id_historical_datasets"),
            "backtest_runs",
            "historical_datasets",
            ["execution_dataset_id"],
            ["id"],
            ondelete="RESTRICT",
        )
        op.create_check_constraint(
            op.f("ck_backtest_runs_backtest_volume_impact_non_negative"),
            "backtest_runs",
            "volume_impact_bps >= 0",
        )
        op.create_check_constraint(
            op.f("ck_backtest_runs_backtest_session_minutes_range"),
            "backtest_runs",
            "session_minutes_per_day > 0 AND session_minutes_per_day <= 1440",
        )


def downgrade() -> None:
    """Revert Phase 2 precision enhancement columns cleanly."""
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.drop_constraint(
            op.f("ck_backtest_runs_backtest_session_minutes_range"),
            "backtest_runs",
            type_="check",
        )
        op.drop_constraint(
            op.f("ck_backtest_runs_backtest_volume_impact_non_negative"),
            "backtest_runs",
            type_="check",
        )
        op.drop_constraint(
            op.f("fk_backtest_runs_execution_dataset_id_historical_datasets"),
            "backtest_runs",
            type_="foreignkey",
        )

    op.drop_column("backtest_runs", "corporate_actions")
    op.drop_column("backtest_runs", "session_minutes_per_day")
    op.drop_column("backtest_runs", "execution_dataset_id")
    op.drop_column("backtest_runs", "volume_impact_bps")
