"""Phase 1 core trading engine schema.

Revision ID: 0001_phase1_core_engine
Revises:
Create Date: 2026-12-21 16:35:00+00:00
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "0001_phase1_core_engine"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_MONEY = sa.Numeric(precision=20, scale=8)
_BIGINT_PK = sa.BigInteger().with_variant(sa.Integer(), "sqlite")
_JSON_TYPE = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    """Create Phase 1 core engine tables and constraints."""
    op.create_table(
        "trading_calendars",
        sa.Column("code", sa.String(length=32), nullable=False),
        sa.Column("exchange", sa.String(length=32), nullable=False),
        sa.Column("timezone", sa.String(length=64), nullable=False),
        sa.Column("session_open_local", sa.Time(), nullable=False),
        sa.Column("session_close_local", sa.Time(), nullable=False),
        sa.Column("trading_weekdays", _JSON_TYPE, nullable=False),
        sa.Column("version", sa.String(length=32), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("code", name=op.f("pk_trading_calendars")),
    )

    op.create_table(
        "calendar_overrides",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("calendar_code", sa.String(length=32), nullable=False),
        sa.Column("session_date", sa.Date(), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("is_closed", sa.Boolean(), nullable=False),
        sa.Column("open_local", sa.Time(), nullable=True),
        sa.Column("close_local", sa.Time(), nullable=True),
        sa.Column("version", sa.String(length=32), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["calendar_code"],
            ["trading_calendars.code"],
            name=op.f("fk_calendar_overrides_calendar_code_trading_calendars"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_calendar_overrides")),
        sa.UniqueConstraint(
            "calendar_code",
            "session_date",
            name=op.f("uq_calendar_overrides_calendar_code"),
        ),
    )

    op.create_table(
        "instruments",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("symbol", sa.String(length=64), nullable=False),
        sa.Column("exchange", sa.String(length=32), nullable=False),
        sa.Column("region", sa.String(length=16), nullable=False),
        sa.Column("asset_class", sa.String(length=24), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("tick_size", _MONEY, nullable=False),
        sa.Column("lot_size", _MONEY, nullable=False),
        sa.Column("calendar_code", sa.String(length=32), nullable=False),
        sa.Column("timezone", sa.String(length=64), nullable=False),
        sa.Column("isin", sa.String(length=32), nullable=True),
        sa.Column("segment", sa.String(length=32), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("lot_size > 0", name=op.f("ck_instruments_lot_size_positive")),
        sa.CheckConstraint("tick_size > 0", name=op.f("ck_instruments_tick_size_positive")),
        sa.ForeignKeyConstraint(
            ["calendar_code"],
            ["trading_calendars.code"],
            name=op.f("fk_instruments_calendar_code_trading_calendars"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_instruments")),
        sa.UniqueConstraint("exchange", "symbol", name=op.f("uq_instruments_exchange")),
    )

    op.create_table(
        "ingestion_runs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("provider", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("is_delayed", sa.Boolean(), nullable=False),
        sa.Column("delay_minutes", sa.Integer(), nullable=False),
        sa.Column("license_note", sa.String(length=255), nullable=False),
        sa.Column("bars_inserted", sa.Integer(), nullable=False),
        sa.Column("bars_skipped", sa.Integer(), nullable=False),
        sa.Column("error_detail", sa.String(length=500), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ingestion_runs")),
    )

    op.create_table(
        "ohlcv_bars",
        sa.Column("id", _BIGINT_PK, autoincrement=True, nullable=False),
        sa.Column("instrument_id", sa.Uuid(), nullable=False),
        sa.Column("timeframe", sa.String(length=16), nullable=False),
        sa.Column("bar_timestamp", sa.DateTime(timezone=True), nullable=False),
        sa.Column("open", _MONEY, nullable=False),
        sa.Column("high", _MONEY, nullable=False),
        sa.Column("low", _MONEY, nullable=False),
        sa.Column("close", _MONEY, nullable=False),
        sa.Column("volume", _MONEY, nullable=False),
        sa.Column("source", sa.String(length=64), nullable=False),
        sa.Column("is_delayed", sa.Boolean(), nullable=False),
        sa.Column("delay_minutes", sa.Integer(), nullable=False),
        sa.Column("license_note", sa.String(length=255), nullable=False),
        sa.Column("is_adjusted", sa.Boolean(), nullable=False),
        sa.Column("ingestion_run_id", sa.Uuid(), nullable=False),
        sa.Column("ingested_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("close > 0", name=op.f("ck_ohlcv_bars_close_positive")),
        sa.CheckConstraint("high >= low", name=op.f("ck_ohlcv_bars_high_gte_low")),
        sa.CheckConstraint("low > 0", name=op.f("ck_ohlcv_bars_low_positive")),
        sa.CheckConstraint("open > 0", name=op.f("ck_ohlcv_bars_open_positive")),
        sa.CheckConstraint("volume >= 0", name=op.f("ck_ohlcv_bars_volume_non_negative")),
        sa.ForeignKeyConstraint(
            ["ingestion_run_id"],
            ["ingestion_runs.id"],
            name=op.f("fk_ohlcv_bars_ingestion_run_id_ingestion_runs"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["instrument_id"],
            ["instruments.id"],
            name=op.f("fk_ohlcv_bars_instrument_id_instruments"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ohlcv_bars")),
        sa.UniqueConstraint(
            "instrument_id",
            "timeframe",
            "bar_timestamp",
            name=op.f("uq_ohlcv_bars_instrument_id"),
        ),
    )
    op.create_index(
        "ix_ohlcv_bars_lookup",
        "ohlcv_bars",
        ["instrument_id", "timeframe", "bar_timestamp"],
        unique=False,
    )

    op.create_table(
        "portfolio_accounts",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("environment", sa.String(length=16), nullable=False),
        sa.Column("base_currency", sa.String(length=3), nullable=False),
        sa.Column("cash_balance", _MONEY, nullable=False),
        sa.Column("reserved_cash", _MONEY, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "cash_balance >= 0", name=op.f("ck_portfolio_accounts_cash_non_negative")
        ),
        sa.CheckConstraint(
            "reserved_cash >= 0", name=op.f("ck_portfolio_accounts_reserved_cash_non_negative")
        ),
        sa.CheckConstraint(
            "reserved_cash <= cash_balance", name=op.f("ck_portfolio_accounts_reserved_lte_cash")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_portfolio_accounts")),
        sa.UniqueConstraint("name", name=op.f("uq_portfolio_accounts_name")),
    )

    op.create_table(
        "positions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("instrument_id", sa.Uuid(), nullable=False),
        sa.Column("quantity", _MONEY, nullable=False),
        sa.Column("avg_entry_price", _MONEY, nullable=False),
        sa.Column("realized_pnl", _MONEY, nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "avg_entry_price >= 0", name=op.f("ck_positions_avg_entry_price_non_negative")
        ),
        sa.CheckConstraint("quantity >= 0", name=op.f("ck_positions_quantity_non_negative")),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["portfolio_accounts.id"],
            name=op.f("fk_positions_account_id_portfolio_accounts"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["instrument_id"],
            ["instruments.id"],
            name=op.f("fk_positions_instrument_id_instruments"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_positions")),
        sa.UniqueConstraint("account_id", "instrument_id", name=op.f("uq_positions_account_id")),
    )

    op.create_table(
        "journal_entries",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("reference_type", sa.String(length=32), nullable=False),
        sa.Column("reference_id", sa.String(length=128), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("memo", sa.String(length=255), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["portfolio_accounts.id"],
            name=op.f("fk_journal_entries_account_id_portfolio_accounts"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_journal_entries")),
    )
    op.create_index(
        "ix_journal_entries_account_time",
        "journal_entries",
        ["account_id", "occurred_at"],
        unique=False,
    )

    op.create_table(
        "ledger_postings",
        sa.Column("id", _BIGINT_PK, autoincrement=True, nullable=False),
        sa.Column("journal_entry_id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("account_code", sa.String(length=64), nullable=False),
        sa.Column("account_category", sa.String(length=16), nullable=False),
        sa.Column("side", sa.String(length=6), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("amount", _MONEY, nullable=False),
        sa.Column("description", sa.String(length=255), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("amount > 0", name=op.f("ck_ledger_postings_amount_positive")),
        sa.CheckConstraint(
            "side IN ('DEBIT', 'CREDIT')", name=op.f("ck_ledger_postings_valid_entry_side")
        ),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["portfolio_accounts.id"],
            name=op.f("fk_ledger_postings_account_id_portfolio_accounts"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["journal_entry_id"],
            ["journal_entries.id"],
            name=op.f("fk_ledger_postings_journal_entry_id_journal_entries"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ledger_postings")),
    )
    op.create_index(
        "ix_ledger_postings_account_code",
        "ledger_postings",
        ["account_id", "account_code"],
        unique=False,
    )

    op.create_table(
        "fee_schedules",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("schedule_code", sa.String(length=64), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("region", sa.String(length=16), nullable=False),
        sa.Column("exchange", sa.String(length=32), nullable=False),
        sa.Column("segment", sa.String(length=32), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("effective_from", sa.Date(), nullable=False),
        sa.Column("effective_to", sa.Date(), nullable=True),
        sa.Column("is_estimate", sa.Boolean(), nullable=False),
        sa.Column("commission_bps", _MONEY, nullable=False),
        sa.Column("commission_flat", _MONEY, nullable=False),
        sa.Column("min_commission", _MONEY, nullable=False),
        sa.Column("stt_buy_bps", _MONEY, nullable=False),
        sa.Column("stt_sell_bps", _MONEY, nullable=False),
        sa.Column("exchange_txn_bps", _MONEY, nullable=False),
        sa.Column("sebi_turnover_bps", _MONEY, nullable=False),
        sa.Column("stamp_duty_buy_bps", _MONEY, nullable=False),
        sa.Column("gst_on_charges_bps", _MONEY, nullable=False),
        sa.Column("sec_sell_bps", _MONEY, nullable=False),
        sa.Column("notes", sa.String(length=500), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_fee_schedules")),
        sa.UniqueConstraint("schedule_code", name=op.f("uq_fee_schedules_schedule_code")),
    )

    op.create_table(
        "risk_policies",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column("max_order_notional", _MONEY, nullable=False),
        sa.Column("max_position_pct", _MONEY, nullable=False),
        sa.Column("max_daily_loss", _MONEY, nullable=False),
        sa.Column("max_open_orders", sa.Integer(), nullable=False),
        sa.Column("enforce_market_hours", sa.Boolean(), nullable=False),
        sa.Column("allow_short_selling", sa.Boolean(), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "max_daily_loss > 0", name=op.f("ck_risk_policies_max_daily_loss_positive")
        ),
        sa.CheckConstraint(
            "max_open_orders >= 1", name=op.f("ck_risk_policies_max_open_orders_positive")
        ),
        sa.CheckConstraint(
            "max_order_notional > 0", name=op.f("ck_risk_policies_max_order_notional_positive")
        ),
        sa.CheckConstraint(
            "max_position_pct > 0 AND max_position_pct <= 1",
            name=op.f("ck_risk_policies_max_position_pct_range"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_risk_policies")),
        sa.UniqueConstraint("name", name=op.f("uq_risk_policies_name")),
    )

    op.create_table(
        "orders",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("instrument_id", sa.Uuid(), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("client_order_id", sa.String(length=64), nullable=False),
        sa.Column("request_hash", sa.String(length=64), nullable=False),
        sa.Column("environment", sa.String(length=16), nullable=False),
        sa.Column("strategy_id", sa.String(length=64), nullable=False),
        sa.Column("side", sa.String(length=8), nullable=False),
        sa.Column("order_type", sa.String(length=16), nullable=False),
        sa.Column("time_in_force", sa.String(length=8), nullable=False),
        sa.Column("quantity", _MONEY, nullable=False),
        sa.Column("filled_quantity", _MONEY, nullable=False),
        sa.Column("limit_price", _MONEY, nullable=True),
        sa.Column("stop_price", _MONEY, nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("rejection_reason", sa.String(length=500), nullable=True),
        sa.Column("fee_schedule_code", sa.String(length=64), nullable=True),
        sa.Column("reserved_cash_amount", _MONEY, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("filled_quantity <= quantity", name=op.f("ck_orders_filled_lte_qty")),
        sa.CheckConstraint("filled_quantity >= 0", name=op.f("ck_orders_filled_qty_non_negative")),
        sa.CheckConstraint("quantity > 0", name=op.f("ck_orders_quantity_positive")),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["portfolio_accounts.id"],
            name=op.f("fk_orders_account_id_portfolio_accounts"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["instrument_id"],
            ["instruments.id"],
            name=op.f("fk_orders_instrument_id_instruments"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_orders")),
        sa.UniqueConstraint("client_order_id", name=op.f("uq_orders_client_order_id")),
        sa.UniqueConstraint("idempotency_key", name=op.f("uq_orders_idempotency_key")),
    )
    op.create_index("ix_orders_account_status", "orders", ["account_id", "status"], unique=False)

    op.create_table(
        "risk_evaluations",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("order_id", sa.Uuid(), nullable=False),
        sa.Column("policy_id", sa.Uuid(), nullable=False),
        sa.Column("approved", sa.Boolean(), nullable=False),
        sa.Column("reason", sa.String(length=500), nullable=False),
        sa.Column("rule_results", _JSON_TYPE, nullable=False),
        sa.Column("evaluated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["order_id"],
            ["orders.id"],
            name=op.f("fk_risk_evaluations_order_id_orders"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["policy_id"],
            ["risk_policies.id"],
            name=op.f("fk_risk_evaluations_policy_id_risk_policies"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_risk_evaluations")),
    )

    op.create_table(
        "order_state_transitions",
        sa.Column("id", _BIGINT_PK, autoincrement=True, nullable=False),
        sa.Column("order_id", sa.Uuid(), nullable=False),
        sa.Column("from_status", sa.String(length=32), nullable=True),
        sa.Column("to_status", sa.String(length=32), nullable=False),
        sa.Column("reason", sa.String(length=500), nullable=False),
        sa.Column("metadata_json", _JSON_TYPE, nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["order_id"],
            ["orders.id"],
            name=op.f("fk_order_state_transitions_order_id_orders"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_order_state_transitions")),
    )
    op.create_index(
        "ix_order_transitions_order_time",
        "order_state_transitions",
        ["order_id", "occurred_at"],
        unique=False,
    )

    op.create_table(
        "order_fills",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("order_id", sa.Uuid(), nullable=False),
        sa.Column("external_fill_id", sa.String(length=128), nullable=False),
        sa.Column("fill_quantity", _MONEY, nullable=False),
        sa.Column("fill_price", _MONEY, nullable=False),
        sa.Column("reference_price", _MONEY, nullable=False),
        sa.Column("slippage_bps", _MONEY, nullable=False),
        sa.Column("slippage_cost", _MONEY, nullable=False),
        sa.Column("commission", _MONEY, nullable=False),
        sa.Column("tax_cost", _MONEY, nullable=False),
        sa.Column("exchange_fee", _MONEY, nullable=False),
        sa.Column("other_charges", _MONEY, nullable=False),
        sa.Column("fee_schedule_code", sa.String(length=64), nullable=False),
        sa.Column("fees_are_estimate", sa.Boolean(), nullable=False),
        sa.Column("net_cash_delta", _MONEY, nullable=False),
        sa.Column("filled_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("fill_price > 0", name=op.f("ck_order_fills_fill_price_positive")),
        sa.CheckConstraint("fill_quantity > 0", name=op.f("ck_order_fills_fill_qty_positive")),
        sa.ForeignKeyConstraint(
            ["order_id"],
            ["orders.id"],
            name=op.f("fk_order_fills_order_id_orders"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_order_fills")),
        sa.UniqueConstraint("order_id", "external_fill_id", name=op.f("uq_order_fills_order_id")),
    )

    op.create_table(
        "audit_events",
        sa.Column("id", _BIGINT_PK, autoincrement=True, nullable=False),
        sa.Column("request_id", sa.String(length=64), nullable=False),
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column("entity_type", sa.String(length=64), nullable=False),
        sa.Column("entity_id", sa.String(length=128), nullable=False),
        sa.Column("actor", sa.String(length=64), nullable=False),
        sa.Column("payload", _JSON_TYPE, nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_audit_events")),
    )
    op.create_index("ix_audit_events_entity", "audit_events", ["entity_type", "entity_id"])
    op.create_index("ix_audit_events_occurred", "audit_events", ["occurred_at"])


def downgrade() -> None:
    """Drop Phase 1 core engine tables in reverse dependency order."""
    op.drop_index("ix_audit_events_occurred", table_name="audit_events")
    op.drop_index("ix_audit_events_entity", table_name="audit_events")
    op.drop_table("audit_events")
    op.drop_table("order_fills")
    op.drop_index("ix_order_transitions_order_time", table_name="order_state_transitions")
    op.drop_table("order_state_transitions")
    op.drop_table("risk_evaluations")
    op.drop_index("ix_orders_account_status", table_name="orders")
    op.drop_table("orders")
    op.drop_table("risk_policies")
    op.drop_table("fee_schedules")
    op.drop_index("ix_ledger_postings_account_code", table_name="ledger_postings")
    op.drop_table("ledger_postings")
    op.drop_index("ix_journal_entries_account_time", table_name="journal_entries")
    op.drop_table("journal_entries")
    op.drop_table("positions")
    op.drop_table("portfolio_accounts")
    op.drop_index("ix_ohlcv_bars_lookup", table_name="ohlcv_bars")
    op.drop_table("ohlcv_bars")
    op.drop_table("ingestion_runs")
    op.drop_table("instruments")
    op.drop_table("calendar_overrides")
    op.drop_table("trading_calendars")
