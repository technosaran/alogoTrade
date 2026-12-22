"""Phase 2 remediation: dataset states, gap policies, risk-free rate, and open positions.

Revision ID: 0005_phase2_remediation
Revises: 0004_phase2_research_engine
Create Date: 2026-12-21 23:45:00+00:00
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "0005_phase2_remediation"
down_revision: str | Sequence[str] | None = "0004_phase2_research_engine"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_MONEY = sa.Numeric(precision=20, scale=8)
_JSON_TYPE = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    """Add Phase 2 audit remediation columns, quality constraints, and duplicate dataset guard."""
    op.add_column(
        "historical_datasets",
        sa.Column(
            "source_timezone",
            sa.String(length=64),
            nullable=False,
            server_default="UTC",
        ),
    )
    op.add_column(
        "historical_datasets",
        sa.Column(
            "normalized_timezone",
            sa.String(length=16),
            nullable=False,
            server_default="UTC",
        ),
    )
    op.add_column(
        "backtest_runs",
        sa.Column(
            "gap_policy",
            sa.String(length=32),
            nullable=False,
            server_default="REJECT_INCOMPLETE",
        ),
    )
    op.add_column(
        "backtest_runs",
        sa.Column(
            "execution_model",
            sa.String(length=64),
            nullable=False,
            server_default="deterministic-ohlc-v2.0",
        ),
    )
    op.add_column(
        "backtest_runs",
        sa.Column(
            "risk_free_rate",
            _MONEY,
            nullable=False,
            server_default="0",
        ),
    )
    op.add_column(
        "backtest_runs",
        sa.Column(
            "finished_with_open_position",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
    op.add_column(
        "backtest_runs",
        sa.Column("open_position", _JSON_TYPE, nullable=True),
    )
    op.add_column(
        "backtest_orders",
        sa.Column("logical_order_id", sa.Uuid(), nullable=True),
    )
    op.add_column(
        "backtest_orders",
        sa.Column(
            "event_sequence",
            sa.Integer(),
            nullable=False,
            server_default="1",
        ),
    )
    op.add_column(
        "backtest_orders",
        sa.Column(
            "event_fill_quantity",
            _MONEY,
            nullable=False,
            server_default="0",
        ),
    )
    op.add_column(
        "backtest_orders",
        sa.Column(
            "remaining_quantity",
            _MONEY,
            nullable=False,
            server_default="0",
        ),
    )

    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.drop_constraint(
            op.f("ck_historical_datasets_dataset_status_valid"),
            "historical_datasets",
            type_="check",
        )
        op.create_check_constraint(
            op.f("ck_historical_datasets_dataset_status_valid"),
            "historical_datasets",
            (
                "status IN ("
                "'VALID', 'PARTIAL_REJECTED', 'INCOMPLETE_GAPS', "
                "'INSUFFICIENT_COVERAGE', 'INVALID_TIMESTAMPS', 'REJECTED'"
                ")"
            ),
        )
        op.create_unique_constraint(
            op.f("uq_historical_datasets_checksum"),
            "historical_datasets",
            ["instrument_id", "timeframe", "checksum_sha256"],
        )
        op.create_check_constraint(
            op.f("ck_backtest_runs_backtest_gap_policy_valid"),
            "backtest_runs",
            "gap_policy IN ('REJECT_INCOMPLETE', 'ALLOW_GAPS_EXPLICIT')",
        )
        op.create_check_constraint(
            op.f("ck_backtest_runs_backtest_risk_free_rate_range"),
            "backtest_runs",
            "risk_free_rate >= 0 AND risk_free_rate <= 1",
        )


def downgrade() -> None:
    """Revert Phase 2 remediation columns and constraints cleanly."""
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.drop_constraint(
            op.f("ck_backtest_runs_backtest_risk_free_rate_range"),
            "backtest_runs",
            type_="check",
        )
        op.drop_constraint(
            op.f("ck_backtest_runs_backtest_gap_policy_valid"),
            "backtest_runs",
            type_="check",
        )
        op.drop_constraint(
            op.f("uq_historical_datasets_checksum"),
            "historical_datasets",
            type_="unique",
        )
        op.drop_constraint(
            op.f("ck_historical_datasets_dataset_status_valid"),
            "historical_datasets",
            type_="check",
        )
        op.create_check_constraint(
            op.f("ck_historical_datasets_dataset_status_valid"),
            "historical_datasets",
            "status IN ('VALID', 'PARTIAL_REJECTED', 'REJECTED')",
        )

    op.drop_column("backtest_orders", "remaining_quantity")
    op.drop_column("backtest_orders", "event_fill_quantity")
    op.drop_column("backtest_orders", "event_sequence")
    op.drop_column("backtest_orders", "logical_order_id")
    op.drop_column("backtest_runs", "open_position")
    op.drop_column("backtest_runs", "finished_with_open_position")
    op.drop_column("backtest_runs", "risk_free_rate")
    op.drop_column("backtest_runs", "execution_model")
    op.drop_column("backtest_runs", "gap_policy")
    op.drop_column("historical_datasets", "normalized_timezone")
    op.drop_column("historical_datasets", "source_timezone")
