"""Phase 3 paper trading sessions, event log, order extensions, and reconciliation runs.

Revision ID: 0008_phase3_paper_trading
Revises: 0007_calendar_verification
Create Date: 2026-12-22 16:00:00+00:00
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

from backend.storage.models.types import BIGINT_PK_TYPE, JSON_VARIANT_TYPE, MONEY_NUMERIC

revision: str = "0008_phase3_paper_trading"
down_revision: str | Sequence[str] | None = "0007_calendar_verification"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create Phase 3 paper trading tables, order columns, and immutability triggers."""
    op.create_table(
        "paper_trading_sessions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("instrument_id", sa.Uuid(), nullable=False),
        sa.Column("strategy_id", sa.String(length=64), nullable=False),
        sa.Column("strategy_params", JSON_VARIANT_TYPE, nullable=False),
        sa.Column("timeframe", sa.String(length=16), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("slippage_bps", MONEY_NUMERIC, nullable=False),
        sa.Column("max_participation_rate", MONEY_NUMERIC, nullable=False),
        sa.Column("fee_schedule_code", sa.String(length=64), nullable=True),
        sa.Column("last_processed_bar_ts", sa.DateTime(timezone=True), nullable=True),
        sa.Column("processed_bars_count", sa.Integer(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("paused_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("stopped_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "status IN ('CREATED', 'RUNNING', 'PAUSED', 'STOPPED')",
            name=op.f("ck_paper_trading_sessions_paper_session_status_valid"),
        ),
        sa.CheckConstraint(
            "slippage_bps >= 0",
            name=op.f("ck_paper_trading_sessions_paper_session_slippage_non_negative"),
        ),
        sa.CheckConstraint(
            "max_participation_rate > 0 AND max_participation_rate <= 1",
            name=op.f("ck_paper_trading_sessions_paper_session_participation_valid"),
        ),
        sa.CheckConstraint(
            "processed_bars_count >= 0",
            name=op.f("ck_paper_trading_sessions_paper_session_bars_non_negative"),
        ),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["portfolio_accounts.id"],
            name=op.f("fk_paper_trading_sessions_account_id_portfolio_accounts"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["instrument_id"],
            ["instruments.id"],
            name=op.f("fk_paper_trading_sessions_instrument_id_instruments"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_paper_trading_sessions")),
    )
    op.create_index(
        "ix_paper_sessions_account_status",
        "paper_trading_sessions",
        ["account_id", "status"],
    )

    op.create_table(
        "paper_session_events",
        sa.Column("id", BIGINT_PK_TYPE, autoincrement=True, nullable=False),
        sa.Column("paper_session_id", sa.Uuid(), nullable=False),
        sa.Column("event_type", sa.String(length=40), nullable=False),
        sa.Column("bar_id", sa.Integer(), nullable=True),
        sa.Column("bar_timestamp", sa.DateTime(timezone=True), nullable=True),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("orders_evaluated", sa.Integer(), nullable=False),
        sa.Column("orders_filled", sa.Integer(), nullable=False),
        sa.Column("orders_expired", sa.Integer(), nullable=False),
        sa.Column("summary", sa.String(length=500), nullable=False),
        sa.Column("details_json", JSON_VARIANT_TYPE, nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["paper_session_id"],
            ["paper_trading_sessions.id"],
            name=op.f("fk_paper_session_events_paper_session_id_paper_trading_sessions"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["bar_id"],
            ["ohlcv_bars.id"],
            name=op.f("fk_paper_session_events_bar_id_ohlcv_bars"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_paper_session_events")),
        sa.UniqueConstraint(
            "paper_session_id",
            "idempotency_key",
            name="uq_paper_session_event_key",
        ),
    )
    op.create_index(
        "ix_paper_session_events_session_time",
        "paper_session_events",
        ["paper_session_id", "occurred_at"],
    )

    op.create_table(
        "execution_reconciliation_runs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("request_id", sa.String(length=128), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("orders_inspected", sa.Integer(), nullable=False),
        sa.Column("fills_inspected", sa.Integer(), nullable=False),
        sa.Column("positions_inspected", sa.Integer(), nullable=False),
        sa.Column("sessions_inspected", sa.Integer(), nullable=False),
        sa.Column("ledger_balance", MONEY_NUMERIC, nullable=False),
        sa.Column("cash_balance", MONEY_NUMERIC, nullable=False),
        sa.Column("reserved_cash", MONEY_NUMERIC, nullable=False),
        sa.Column("discrepancy_count", sa.Integer(), nullable=False),
        sa.Column("discrepancies_json", JSON_VARIANT_TYPE, nullable=False),
        sa.Column("actions_taken_json", JSON_VARIANT_TYPE, nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "status IN ('BALANCED', 'DISCREPANCIES_FOUND', 'RECOVERED')",
            name=op.f("ck_execution_reconciliation_runs_reconciliation_status_valid"),
        ),
        sa.CheckConstraint(
            "orders_inspected >= 0",
            name=op.f("ck_execution_reconciliation_runs_reconciliation_orders_non_neg"),
        ),
        sa.CheckConstraint(
            "fills_inspected >= 0",
            name=op.f("ck_execution_reconciliation_runs_reconciliation_fills_non_neg"),
        ),
        sa.CheckConstraint(
            "positions_inspected >= 0",
            name=op.f("ck_execution_reconciliation_runs_reconciliation_positions_non_neg"),
        ),
        sa.CheckConstraint(
            "sessions_inspected >= 0",
            name=op.f("ck_execution_reconciliation_runs_reconciliation_sessions_non_neg"),
        ),
        sa.CheckConstraint(
            "discrepancy_count >= 0",
            name=op.f("ck_execution_reconciliation_runs_reconciliation_discrepancies_non_neg"),
        ),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["portfolio_accounts.id"],
            name=op.f("fk_execution_reconciliation_runs_account_id_portfolio_accounts"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_execution_reconciliation_runs")),
    )
    op.create_index(
        "ix_reconciliation_runs_account_time",
        "execution_reconciliation_runs",
        ["account_id", "occurred_at"],
    )

    with op.batch_alter_table("orders") as batch_op:
        batch_op.add_column(sa.Column("paper_session_id", sa.Uuid(), nullable=True))
        batch_op.add_column(
            sa.Column("stop_triggered", sa.Boolean(), nullable=False, server_default=sa.false())
        )
        batch_op.add_column(
            sa.Column("eligible_after_ts", sa.DateTime(timezone=True), nullable=True)
        )
        batch_op.add_column(
            sa.Column("last_evaluated_bar_ts", sa.DateTime(timezone=True), nullable=True)
        )
        batch_op.add_column(sa.Column("expires_at_utc", sa.DateTime(timezone=True), nullable=True))
        batch_op.create_foreign_key(
            op.f("fk_orders_paper_session_id_paper_trading_sessions"),
            "paper_trading_sessions",
            ["paper_session_id"],
            ["id"],
            ondelete="RESTRICT",
        )
        batch_op.create_index("ix_orders_session_status", ["paper_session_id", "status"])

    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute(
            """
            CREATE OR REPLACE FUNCTION prevent_phase3_audit_mutation()
            RETURNS trigger AS $$
            BEGIN
                RAISE EXCEPTION 'Phase 3 audit table (%) is immutable.', TG_TABLE_NAME
                    USING ERRCODE = 'check_violation';
            END;
            $$ LANGUAGE plpgsql;
            """
        )
        op.execute(
            """
            CREATE TRIGGER trg_paper_session_events_immutable
            BEFORE UPDATE OR DELETE ON paper_session_events
            FOR EACH ROW
            EXECUTE FUNCTION prevent_phase3_audit_mutation();
            """
        )
        op.execute(
            """
            CREATE TRIGGER trg_reconciliation_runs_immutable
            BEFORE UPDATE OR DELETE ON execution_reconciliation_runs
            FOR EACH ROW
            EXECUTE FUNCTION prevent_phase3_audit_mutation();
            """
        )


def downgrade() -> None:
    """Safely remove Phase 3 paper trading schema additions."""
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute(
            "DROP TRIGGER IF EXISTS trg_reconciliation_runs_immutable "
            "ON execution_reconciliation_runs;"
        )
        op.execute(
            "DROP TRIGGER IF EXISTS trg_paper_session_events_immutable ON paper_session_events;"
        )
        op.execute("DROP FUNCTION IF EXISTS prevent_phase3_audit_mutation();")

    with op.batch_alter_table("orders") as batch_op:
        batch_op.drop_index("ix_orders_session_status")
        batch_op.drop_constraint(
            op.f("fk_orders_paper_session_id_paper_trading_sessions"),
            type_="foreignkey",
        )
        batch_op.drop_column("expires_at_utc")
        batch_op.drop_column("last_evaluated_bar_ts")
        batch_op.drop_column("eligible_after_ts")
        batch_op.drop_column("stop_triggered")
        batch_op.drop_column("paper_session_id")

    op.drop_index("ix_reconciliation_runs_account_time", table_name="execution_reconciliation_runs")
    op.drop_table("execution_reconciliation_runs")

    op.drop_index("ix_paper_session_events_session_time", table_name="paper_session_events")
    op.drop_table("paper_session_events")

    op.drop_index("ix_paper_sessions_account_status", table_name="paper_trading_sessions")
    op.drop_table("paper_trading_sessions")
