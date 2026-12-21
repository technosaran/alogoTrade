"""Phase 2 research datasets, strategies, and immutable backtesting engine tables.

Revision ID: 0004_phase2_research_engine
Revises: 0003_phase1_final_safety
Create Date: 2026-12-21 23:25:00+00:00
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "0004_phase2_research_engine"
down_revision: str | Sequence[str] | None = "0003_phase1_final_safety"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_MONEY = sa.Numeric(precision=20, scale=8)
_BIGINT_PK = sa.BigInteger().with_variant(sa.Integer(), "sqlite")
_JSON_TYPE = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    """Create Phase 2 historical dataset and immutable backtesting tables and triggers."""
    op.create_table(
        "historical_datasets",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("instrument_id", sa.Uuid(), nullable=False),
        sa.Column("exchange", sa.String(length=32), nullable=False),
        sa.Column("symbol", sa.String(length=64), nullable=False),
        sa.Column("timeframe", sa.String(length=16), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("dataset_tag", sa.String(length=128), nullable=False),
        sa.Column("source", sa.String(length=64), nullable=False),
        sa.Column("license_note", sa.String(length=255), nullable=False),
        sa.Column("is_adjusted", sa.Boolean(), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("record_count", sa.Integer(), nullable=False),
        sa.Column("accepted_count", sa.Integer(), nullable=False),
        sa.Column("rejected_count", sa.Integer(), nullable=False),
        sa.Column("missing_bars_count", sa.Integer(), nullable=False),
        sa.Column("start_timestamp", sa.DateTime(timezone=True), nullable=False),
        sa.Column("end_timestamp", sa.DateTime(timezone=True), nullable=False),
        sa.Column("checksum_sha256", sa.String(length=64), nullable=False),
        sa.Column("validation_report", _JSON_TYPE, nullable=False),
        sa.Column("imported_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "version >= 1", name=op.f("ck_historical_datasets_dataset_version_positive")
        ),
        sa.CheckConstraint(
            "record_count >= 0",
            name=op.f("ck_historical_datasets_dataset_record_count_non_negative"),
        ),
        sa.CheckConstraint(
            "accepted_count >= 0",
            name=op.f("ck_historical_datasets_dataset_accepted_non_negative"),
        ),
        sa.CheckConstraint(
            "rejected_count >= 0",
            name=op.f("ck_historical_datasets_dataset_rejected_non_negative"),
        ),
        sa.CheckConstraint(
            "status IN ('VALID', 'PARTIAL_REJECTED', 'REJECTED')",
            name=op.f("ck_historical_datasets_dataset_status_valid"),
        ),
        sa.ForeignKeyConstraint(
            ["instrument_id"],
            ["instruments.id"],
            name=op.f("fk_historical_datasets_instrument_id_instruments"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_historical_datasets")),
        sa.UniqueConstraint(
            "instrument_id",
            "timeframe",
            "version",
            name=op.f("uq_historical_datasets_instrument_id"),
        ),
    )
    op.create_index(
        "ix_historical_datasets_lookup",
        "historical_datasets",
        ["instrument_id", "timeframe", "imported_at"],
        unique=False,
    )

    op.create_table(
        "historical_dataset_bars",
        sa.Column("id", _BIGINT_PK, autoincrement=True, nullable=False),
        sa.Column("dataset_id", sa.Uuid(), nullable=False),
        sa.Column("bar_index", sa.Integer(), nullable=False),
        sa.Column("bar_timestamp", sa.DateTime(timezone=True), nullable=False),
        sa.Column("open", _MONEY, nullable=False),
        sa.Column("high", _MONEY, nullable=False),
        sa.Column("low", _MONEY, nullable=False),
        sa.Column("close", _MONEY, nullable=False),
        sa.Column("volume", _MONEY, nullable=False),
        sa.CheckConstraint(
            "bar_index >= 0",
            name=op.f("ck_historical_dataset_bars_dataset_bar_index_non_negative"),
        ),
        sa.CheckConstraint(
            "open > 0", name=op.f("ck_historical_dataset_bars_dataset_bar_open_positive")
        ),
        sa.CheckConstraint(
            "high >= low", name=op.f("ck_historical_dataset_bars_dataset_bar_high_gte_low")
        ),
        sa.CheckConstraint(
            "low > 0", name=op.f("ck_historical_dataset_bars_dataset_bar_low_positive")
        ),
        sa.CheckConstraint(
            "close > 0", name=op.f("ck_historical_dataset_bars_dataset_bar_close_positive")
        ),
        sa.CheckConstraint(
            "volume >= 0",
            name=op.f("ck_historical_dataset_bars_dataset_bar_volume_non_negative"),
        ),
        sa.ForeignKeyConstraint(
            ["dataset_id"],
            ["historical_datasets.id"],
            name=op.f("fk_historical_dataset_bars_dataset_id_historical_datasets"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_historical_dataset_bars")),
        sa.UniqueConstraint(
            "dataset_id",
            "bar_timestamp",
            name=op.f("uq_historical_dataset_bars_dataset_id"),
        ),
    )
    op.create_index(
        "ix_historical_dataset_bars_order",
        "historical_dataset_bars",
        ["dataset_id", "bar_index"],
        unique=False,
    )

    op.create_table(
        "backtest_runs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("reproduced_from_run_id", sa.Uuid(), nullable=True),
        sa.Column("dataset_id", sa.Uuid(), nullable=False),
        sa.Column("dataset_version", sa.Integer(), nullable=False),
        sa.Column("dataset_checksum_sha256", sa.String(length=64), nullable=False),
        sa.Column("instrument_id", sa.Uuid(), nullable=False),
        sa.Column("timeframe", sa.String(length=16), nullable=False),
        sa.Column("strategy_id", sa.String(length=64), nullable=False),
        sa.Column("strategy_version", sa.String(length=32), nullable=False),
        sa.Column("strategy_params", _JSON_TYPE, nullable=False),
        sa.Column("initial_capital", _MONEY, nullable=False),
        sa.Column("final_equity", _MONEY, nullable=False),
        sa.Column("fee_schedule_code", sa.String(length=64), nullable=False),
        sa.Column("fee_schedule_snapshot", _JSON_TYPE, nullable=False),
        sa.Column("slippage_bps", _MONEY, nullable=False),
        sa.Column("max_participation_rate", _MONEY, nullable=False),
        sa.Column("risk_config", _JSON_TYPE, nullable=False),
        sa.Column("assumptions", _JSON_TYPE, nullable=False),
        sa.Column("metrics", _JSON_TYPE, nullable=False),
        sa.Column("engine_version", sa.String(length=32), nullable=False),
        sa.Column("start_timestamp", sa.DateTime(timezone=True), nullable=False),
        sa.Column("end_timestamp", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("error_detail", sa.String(length=500), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "initial_capital > 0",
            name=op.f("ck_backtest_runs_backtest_initial_capital_positive"),
        ),
        sa.CheckConstraint(
            "final_equity >= 0",
            name=op.f("ck_backtest_runs_backtest_final_equity_non_negative"),
        ),
        sa.CheckConstraint(
            "slippage_bps >= 0",
            name=op.f("ck_backtest_runs_backtest_slippage_non_negative"),
        ),
        sa.CheckConstraint(
            "max_participation_rate > 0 AND max_participation_rate <= 1",
            name=op.f("ck_backtest_runs_backtest_participation_range"),
        ),
        sa.CheckConstraint(
            "status IN ('SUCCEEDED', 'FAILED')",
            name=op.f("ck_backtest_runs_backtest_status_valid"),
        ),
        sa.ForeignKeyConstraint(
            ["dataset_id"],
            ["historical_datasets.id"],
            name=op.f("fk_backtest_runs_dataset_id_historical_datasets"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["instrument_id"],
            ["instruments.id"],
            name=op.f("fk_backtest_runs_instrument_id_instruments"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["reproduced_from_run_id"],
            ["backtest_runs.id"],
            name=op.f("fk_backtest_runs_reproduced_from_run_id_backtest_runs"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_backtest_runs")),
    )
    op.create_index(
        "ix_backtest_runs_lookup",
        "backtest_runs",
        ["instrument_id", "strategy_id", "created_at"],
        unique=False,
    )

    op.create_table(
        "backtest_orders",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("backtest_run_id", sa.Uuid(), nullable=False),
        sa.Column("signal_bar_index", sa.Integer(), nullable=False),
        sa.Column("signal_timestamp", sa.DateTime(timezone=True), nullable=False),
        sa.Column("execution_bar_index", sa.Integer(), nullable=True),
        sa.Column("execution_timestamp", sa.DateTime(timezone=True), nullable=True),
        sa.Column("side", sa.String(length=8), nullable=False),
        sa.Column("order_type", sa.String(length=16), nullable=False),
        sa.Column("quantity", _MONEY, nullable=False),
        sa.Column("filled_quantity", _MONEY, nullable=False),
        sa.Column("limit_price", _MONEY, nullable=True),
        sa.Column("stop_price", _MONEY, nullable=True),
        sa.Column("fill_price", _MONEY, nullable=True),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("reason", sa.String(length=500), nullable=False),
        sa.CheckConstraint(
            "quantity > 0",
            name=op.f("ck_backtest_orders_backtest_order_qty_positive"),
        ),
        sa.CheckConstraint(
            "filled_quantity >= 0",
            name=op.f("ck_backtest_orders_backtest_order_filled_non_negative"),
        ),
        sa.ForeignKeyConstraint(
            ["backtest_run_id"],
            ["backtest_runs.id"],
            name=op.f("fk_backtest_orders_backtest_run_id_backtest_runs"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_backtest_orders")),
    )
    op.create_index(
        "ix_backtest_orders_run",
        "backtest_orders",
        ["backtest_run_id", "signal_bar_index"],
        unique=False,
    )

    op.create_table(
        "backtest_trades",
        sa.Column("id", _BIGINT_PK, autoincrement=True, nullable=False),
        sa.Column("backtest_run_id", sa.Uuid(), nullable=False),
        sa.Column("entry_bar_index", sa.Integer(), nullable=False),
        sa.Column("exit_bar_index", sa.Integer(), nullable=False),
        sa.Column("entry_timestamp", sa.DateTime(timezone=True), nullable=False),
        sa.Column("exit_timestamp", sa.DateTime(timezone=True), nullable=False),
        sa.Column("side", sa.String(length=8), nullable=False),
        sa.Column("quantity", _MONEY, nullable=False),
        sa.Column("entry_price", _MONEY, nullable=False),
        sa.Column("exit_price", _MONEY, nullable=False),
        sa.Column("gross_pnl", _MONEY, nullable=False),
        sa.Column("fees_and_taxes", _MONEY, nullable=False),
        sa.Column("slippage_cost", _MONEY, nullable=False),
        sa.Column("net_pnl", _MONEY, nullable=False),
        sa.Column("return_pct", _MONEY, nullable=False),
        sa.Column("holding_bars", sa.Integer(), nullable=False),
        sa.Column("holding_seconds", sa.Integer(), nullable=False),
        sa.Column("entry_reason", sa.String(length=255), nullable=False),
        sa.Column("exit_reason", sa.String(length=255), nullable=False),
        sa.CheckConstraint(
            "quantity > 0",
            name=op.f("ck_backtest_trades_backtest_trade_qty_positive"),
        ),
        sa.ForeignKeyConstraint(
            ["backtest_run_id"],
            ["backtest_runs.id"],
            name=op.f("fk_backtest_trades_backtest_run_id_backtest_runs"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_backtest_trades")),
    )
    op.create_index(
        "ix_backtest_trades_run",
        "backtest_trades",
        ["backtest_run_id", "exit_bar_index"],
        unique=False,
    )

    op.create_table(
        "backtest_equity_points",
        sa.Column("id", _BIGINT_PK, autoincrement=True, nullable=False),
        sa.Column("backtest_run_id", sa.Uuid(), nullable=False),
        sa.Column("bar_index", sa.Integer(), nullable=False),
        sa.Column("bar_timestamp", sa.DateTime(timezone=True), nullable=False),
        sa.Column("position_quantity", _MONEY, nullable=False),
        sa.Column("cash_balance", _MONEY, nullable=False),
        sa.Column("market_value", _MONEY, nullable=False),
        sa.Column("equity", _MONEY, nullable=False),
        sa.Column("drawdown_amount", _MONEY, nullable=False),
        sa.Column("drawdown_pct", _MONEY, nullable=False),
        sa.Column("daily_realized_pnl", _MONEY, nullable=False),
        sa.ForeignKeyConstraint(
            ["backtest_run_id"],
            ["backtest_runs.id"],
            name=op.f("fk_backtest_equity_points_backtest_run_id_backtest_runs"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_backtest_equity_points")),
        sa.UniqueConstraint(
            "backtest_run_id",
            "bar_index",
            name=op.f("uq_backtest_equity_points_backtest_run_id"),
        ),
    )
    op.create_index(
        "ix_backtest_equity_run",
        "backtest_equity_points",
        ["backtest_run_id", "bar_index"],
        unique=False,
    )

    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute(
            """
            CREATE OR REPLACE FUNCTION prevent_backtest_update()
            RETURNS TRIGGER AS $$
            BEGIN
                RAISE EXCEPTION
                    'Historical backtest records (%) are immutable once recorded',
                    TG_TABLE_NAME
                    USING ERRCODE = 'check_violation';
            END;
            $$ LANGUAGE plpgsql;
            """
        )
        for tbl in (
            "historical_datasets",
            "historical_dataset_bars",
            "backtest_runs",
            "backtest_orders",
            "backtest_trades",
            "backtest_equity_points",
        ):
            op.execute(
                f"""
                CREATE TRIGGER trg_{tbl}_immutable_update
                BEFORE UPDATE ON {tbl}
                FOR EACH ROW
                EXECUTE FUNCTION prevent_backtest_update();
                """
            )


def downgrade() -> None:
    """Drop Phase 2 research and backtesting tables cleanly without touching Phase 1 tables."""
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        for tbl in (
            "backtest_equity_points",
            "backtest_trades",
            "backtest_orders",
            "backtest_runs",
            "historical_dataset_bars",
            "historical_datasets",
        ):
            op.execute(f"DROP TRIGGER IF EXISTS trg_{tbl}_immutable_update ON {tbl};")
        op.execute("DROP FUNCTION IF EXISTS prevent_backtest_update();")

    op.drop_index("ix_backtest_equity_run", table_name="backtest_equity_points")
    op.drop_table("backtest_equity_points")
    op.drop_index("ix_backtest_trades_run", table_name="backtest_trades")
    op.drop_table("backtest_trades")
    op.drop_index("ix_backtest_orders_run", table_name="backtest_orders")
    op.drop_table("backtest_orders")
    op.drop_index("ix_backtest_runs_lookup", table_name="backtest_runs")
    op.drop_table("backtest_runs")
    op.drop_index("ix_historical_dataset_bars_order", table_name="historical_dataset_bars")
    op.drop_table("historical_dataset_bars")
    op.drop_index("ix_historical_datasets_lookup", table_name="historical_datasets")
    op.drop_table("historical_datasets")
