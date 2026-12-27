"""Phase 12 global exchange registry, FX provenance, and CA rule tables.

Revision ID: 0024_phase12_global_markets
Revises: 0023_phase11_paper_lifecycle
Create Date: 2026-12-27 21:00:00+00:00
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "0024_phase12_global_markets"
down_revision: str | Sequence[str] | None = "0023_phase11_paper_lifecycle"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_MONEY_NUMERIC = sa.Numeric(precision=20, scale=8)
_JSON_TYPE = sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")

_GRANT_FUNC_PHASE11 = """
        CREATE OR REPLACE FUNCTION public.grant_quant_runtime_privileges(target_role text)
        RETURNS void
        SET search_path = pg_catalog
        AS $$
        DECLARE
            is_super boolean;
            tbl text;
        BEGIN
            SELECT rolsuper INTO is_super FROM pg_catalog.pg_roles WHERE rolname = target_role;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Target role (%) does not exist.', target_role
                    USING ERRCODE = 'undefined_object';
            END IF;
            IF is_super THEN
                RAISE EXCEPTION 'Runtime role (%) must not be a PostgreSQL superuser.', target_role
                    USING ERRCODE = 'check_violation';
            END IF;

            EXECUTE pg_catalog.format(
                'REVOKE TEMP ON DATABASE %I FROM %I',
                pg_catalog.current_database(),
                target_role
            );
            EXECUTE pg_catalog.format(
                'REVOKE ALL ON SCHEMA governance_internal FROM %I',
                target_role
            );
            EXECUTE pg_catalog.format(
                'REVOKE ALL ON TABLE governance_internal.tx_audit_marks FROM %I',
                target_role
            );

            EXECUTE pg_catalog.format('GRANT USAGE ON SCHEMA public TO %I', target_role);
            EXECUTE pg_catalog.format(
                'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO %I',
                target_role
            );
            EXECUTE pg_catalog.format(
                'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO %I',
                target_role
            );
            EXECUTE pg_catalog.format('REVOKE CREATE ON SCHEMA public FROM %I', target_role);
            EXECUTE pg_catalog.format('REVOKE CREATE ON SCHEMA public FROM PUBLIC');
            EXECUTE pg_catalog.format(
                'REVOKE TRUNCATE, TRIGGER, REFERENCES ON ALL TABLES IN SCHEMA public FROM %I',
                target_role
            );
            EXECUTE pg_catalog.format(
                'ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON TABLES FROM PUBLIC'
            );
            EXECUTE pg_catalog.format(
                'ALTER DEFAULT PRIVILEGES IN SCHEMA public '
                'GRANT SELECT, INSERT, UPDATE ON TABLES TO %I',
                target_role
            );
            EXECUTE pg_catalog.format(
                'ALTER DEFAULT PRIVILEGES IN SCHEMA public '
                'GRANT USAGE, SELECT ON SEQUENCES TO %I',
                target_role
            );

            FOREACH tbl IN ARRAY ARRAY[
                'journal_entries',
                'ledger_postings',
                'paper_session_events',
                'execution_reconciliation_runs',
                'audit_events',
                'order_state_transitions',
                'corporate_actions',
                'promotion_audit_events',
                'order_fills',
                'risk_evaluations',
                'calendar_verification_history',
                'historical_datasets',
                'historical_dataset_bars',
                'backtest_runs',
                'backtest_orders',
                'backtest_trades',
                'backtest_equity_points',
                'instrument_symbol_history',
                'data_quality_events',
                'portfolio_risk_breaches',
                'portfolio_risk_snapshots',
                'stress_scenario_runs',
                'portfolio_construction_runs',
                'portfolio_rebalance_simulations',
                'portfolio_allocation_audit_events',
                'portfolio_rebalance_order_links',
                'portfolio_health_checks'
            ] LOOP
                IF pg_catalog.to_regclass('public.' || tbl) IS NOT NULL THEN
                    EXECUTE pg_catalog.format(
                        'REVOKE UPDATE, DELETE, TRUNCATE, TRIGGER ON TABLE public.%I FROM %I',
                        tbl,
                        target_role
                    );
                    EXECUTE pg_catalog.format(
                        'GRANT SELECT, INSERT ON TABLE public.%I TO %I',
                        tbl,
                        target_role
                    );
                END IF;
            END LOOP;

            FOREACH tbl IN ARRAY ARRAY[
                'strategy_versions',
                'validation_runs',
                'strategy_promotions',
                'paper_deployment_snapshots',
                'research_experiments',
                'walk_forward_windows',
                'optimization_trials',
                'robustness_results',
                'portfolio_research_runs',
                'strategy_comparison_runs',
                'strategy_evaluation_reports',
                'instrument_provider_mappings',
                'instrument_corporate_actions',
                'portfolio_risk_limits',
                'portfolio_construction_configs',
                'portfolio_allocation_versions',
                'portfolio_rebalance_proposals'
            ] LOOP
                IF pg_catalog.to_regclass('public.' || tbl) IS NOT NULL THEN
                    EXECUTE pg_catalog.format(
                        'REVOKE DELETE, TRUNCATE, TRIGGER ON TABLE public.%I FROM %I',
                        tbl,
                        target_role
                    );
                END IF;
            END LOOP;

            IF pg_catalog.to_regclass('public.strategy_versions') IS NOT NULL THEN
                EXECUTE pg_catalog.format(
                    'REVOKE UPDATE ON TABLE public.strategy_versions FROM %I',
                    target_role
                );
                EXECUTE pg_catalog.format(
                    'GRANT UPDATE (is_locked, lifecycle_status) '
                    'ON TABLE public.strategy_versions TO %I',
                    target_role
                );
            END IF;

            IF pg_catalog.to_regclass(
                'public.portfolio_allocation_versions'
            ) IS NOT NULL THEN
                EXECUTE pg_catalog.format(
                    'REVOKE UPDATE ON TABLE '
                    'public.portfolio_allocation_versions FROM %I',
                    target_role
                );
                EXECUTE pg_catalog.format(
                    'GRANT UPDATE (lifecycle_status, is_locked, '
                    'reviewed_by, reviewer_role, review_notes, '
                    'rejection_reason, approved_at, activated_at, '
                    'paused_at, retired_at, updated_at) '
                    'ON TABLE public.portfolio_allocation_versions TO %I',
                    target_role
                );
            END IF;
        END;
        $$ LANGUAGE plpgsql;
"""

_GRANT_FUNC_PHASE12 = _GRANT_FUNC_PHASE11.replace(
    "'portfolio_health_checks'",
    "'portfolio_health_checks',\n"
    "                'fx_rates',\n"
    "                'fx_conversion_audit_events'",
).replace(
    "'portfolio_rebalance_proposals'",
    "'portfolio_rebalance_proposals',\n"
    "                'exchange_registries',\n"
    "                'exchange_corporate_action_rules'",
)


def upgrade() -> None:
    """Create Phase 12 global exchange registry, FX, & CA rule tables + ACLs."""
    op.create_table(
        "exchange_registries",
        sa.Column("code", sa.String(length=32), nullable=False),
        sa.Column("canonical_name", sa.String(length=128), nullable=False),
        sa.Column("mic_code", sa.String(length=16), nullable=False),
        sa.Column("country_code", sa.String(length=2), nullable=False),
        sa.Column("market_region", sa.String(length=16), nullable=False),
        sa.Column("trading_currency", sa.String(length=3), nullable=False),
        sa.Column("timezone", sa.String(length=64), nullable=False),
        sa.Column("calendar_code", sa.String(length=32), nullable=False),
        sa.Column("trading_days_json", _JSON_TYPE, nullable=False),
        sa.Column("session_windows_json", _JSON_TYPE, nullable=False),
        sa.Column("supported_asset_classes_json", _JSON_TYPE, nullable=False),
        sa.Column("supported_timeframes_json", _JSON_TYPE, nullable=False),
        sa.Column("settlement_cycle", sa.String(length=16), nullable=False),
        sa.Column("settlement_conventions_json", _JSON_TYPE, nullable=False),
        sa.Column("default_tick_size", _MONEY_NUMERIC, nullable=False),
        sa.Column("default_lot_size", _MONEY_NUMERIC, nullable=False),
        sa.Column("compatible_providers_json", _JSON_TYPE, nullable=False),
        sa.Column(
            "support_tier",
            sa.String(length=32),
            nullable=False,
            server_default="RESEARCH_IMPORT_ONLY",
        ),
        sa.Column(
            "is_operationally_supported",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
        sa.Column("limitations_json", _JSON_TYPE, nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "market_region IN ('INDIA', 'GLOBAL')",
            name=op.f("ck_exchange_registries_exreg12_region_valid"),
        ),
        sa.CheckConstraint(
            "support_tier IN ('PRIMARY_SUPPORTED', 'RESEARCH_IMPORT_ONLY', 'EXTENSIBLE_TEMPLATE')",
            name=op.f("ck_exchange_registries_exreg12_tier_valid"),
        ),
        sa.CheckConstraint(
            "default_tick_size > 0",
            name=op.f("ck_exchange_registries_exreg12_tick_pos"),
        ),
        sa.CheckConstraint(
            "default_lot_size > 0",
            name=op.f("ck_exchange_registries_exreg12_lot_pos"),
        ),
        sa.ForeignKeyConstraint(
            ["calendar_code"],
            ["trading_calendars.code"],
            name=op.f("fk_exchange_registries_calendar_code_trading_calendars"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("code", name=op.f("pk_exchange_registries")),
    )

    op.create_table(
        "fx_rates",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("base_currency", sa.String(length=3), nullable=False),
        sa.Column("quote_currency", sa.String(length=3), nullable=False),
        sa.Column("rate", _MONEY_NUMERIC, nullable=False),
        sa.Column("rate_date", sa.Date(), nullable=False),
        sa.Column("effective_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("source", sa.String(length=64), nullable=False),
        sa.Column("provenance_note", sa.String(length=255), nullable=False),
        sa.Column("is_estimated", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column(
            "verification_status",
            sa.String(length=24),
            nullable=False,
            server_default="UNVERIFIED",
        ),
        sa.Column("recorded_by", sa.String(length=128), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("rate > 0", name=op.f("ck_fx_rates_fx12_rate_positive")),
        sa.CheckConstraint(
            "base_currency <> quote_currency",
            name=op.f("ck_fx_rates_fx12_distinct_ccy"),
        ),
        sa.CheckConstraint(
            "verification_status IN ('USER_ATTESTED', 'UNVERIFIED', 'VERIFIED')",
            name=op.f("ck_fx_rates_fx12_ver_valid"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_fx_rates")),
        sa.UniqueConstraint("idempotency_key", name=op.f("uq_fx_rates_idempotency_key")),
    )
    op.create_index(
        "ix_fx12_pair_effective",
        "fx_rates",
        ["base_currency", "quote_currency", "effective_at"],
        unique=False,
    )

    op.create_table(
        "fx_conversion_audit_events",
        sa.Column(
            "id",
            sa.BigInteger().with_variant(sa.Integer(), "sqlite"),
            autoincrement=True,
            nullable=False,
        ),
        sa.Column("account_id", sa.Uuid(), nullable=True),
        sa.Column("from_currency", sa.String(length=3), nullable=False),
        sa.Column("to_currency", sa.String(length=3), nullable=False),
        sa.Column("fx_rate_id", sa.Uuid(), nullable=True),
        sa.Column("rate_used", _MONEY_NUMERIC, nullable=True),
        sa.Column("fx_effective_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("as_of_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("fx_status", sa.String(length=24), nullable=False),
        sa.Column("context", sa.String(length=128), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "fx_status IN ('SAME_CURRENCY', 'OK', 'STALE', 'MISSING')",
            name=op.f("ck_fx_conversion_audit_events_fcae12_status_valid"),
        ),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["portfolio_accounts.id"],
            name=op.f("fk_fx_conversion_audit_events_account_id_portfolio_accounts"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["fx_rate_id"],
            ["fx_rates.id"],
            name=op.f("fk_fx_conversion_audit_events_fx_rate_id_fx_rates"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_fx_conversion_audit_events")),
    )
    op.create_index(
        "ix_fcae12_account_occurred",
        "fx_conversion_audit_events",
        ["account_id", "occurred_at"],
        unique=False,
    )

    op.create_table(
        "exchange_corporate_action_rules",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("exchange_code", sa.String(length=32), nullable=False),
        sa.Column("action_type", sa.String(length=24), nullable=False),
        sa.Column("settlement_basis", sa.String(length=32), nullable=False),
        sa.Column("ex_date_convention", sa.String(length=64), nullable=False),
        sa.Column("price_adjustment_formula", sa.String(length=255), nullable=False),
        sa.Column("tax_withholding_note", sa.String(length=255), nullable=False),
        sa.Column(
            "requires_manual_attestation",
            sa.Boolean(),
            nullable=False,
            server_default=sa.true(),
        ),
        sa.Column("validated", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("notes", sa.String(length=500), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "action_type IN ('SPLIT', 'BONUS', 'DIVIDEND', 'RIGHTS', "
            "'SYMBOL_CHANGE', 'MERGER', 'DELISTING')",
            name=op.f("ck_exchange_corporate_action_rules_ecar12_action_valid"),
        ),
        sa.ForeignKeyConstraint(
            ["exchange_code"],
            ["exchange_registries.code"],
            name=op.f("fk_exchange_corporate_action_rules_exchange_code_exchange_registries"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_exchange_corporate_action_rules")),
        sa.UniqueConstraint("exchange_code", "action_type", name="uq_ecar12_ex_action"),
    )

    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        for tbl in ("fx_rates", "fx_conversion_audit_events"):
            op.execute(
                f"""
                CREATE TRIGGER trg_{tbl}_immutable
                BEFORE UPDATE OR DELETE ON {tbl}
                FOR EACH ROW
                EXECUTE FUNCTION public.prevent_phase3_audit_mutation();
                """
            )
            op.execute(
                f"""
                CREATE TRIGGER trg_{tbl}_no_truncate
                BEFORE TRUNCATE ON {tbl}
                FOR EACH STATEMENT
                EXECUTE FUNCTION public.prevent_phase3_audit_truncate();
                """
            )
            op.execute(f"REVOKE UPDATE, DELETE, TRUNCATE ON TABLE {tbl} FROM PUBLIC;")

        for tbl in ("exchange_registries", "exchange_corporate_action_rules"):
            op.execute(f"REVOKE DELETE, TRUNCATE ON TABLE {tbl} FROM PUBLIC;")

        op.execute(_GRANT_FUNC_PHASE12)
        op.execute(
            "REVOKE ALL ON FUNCTION public.grant_quant_runtime_privileges(text) FROM PUBLIC;"
        )
        op.execute(
            """
            DO $$
            DECLARE
                r text;
            BEGIN
                FOREACH r IN ARRAY ARRAY['quant_app_role', 'quant_app'] LOOP
                    IF EXISTS (
                        SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = r AND NOT rolsuper
                    ) THEN
                        PERFORM public.grant_quant_runtime_privileges(r);
                    END IF;
                END LOOP;
            END
            $$;
            """
        )


def downgrade() -> None:
    """Revert Phase 12 tables and restore Phase 11 runtime ACL function."""
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        for tbl in ("fx_conversion_audit_events", "fx_rates"):
            op.execute(f"DROP TRIGGER IF EXISTS trg_{tbl}_no_truncate ON {tbl};")
            op.execute(f"DROP TRIGGER IF EXISTS trg_{tbl}_immutable ON {tbl};")

        op.execute(_GRANT_FUNC_PHASE11)
        op.execute(
            "REVOKE ALL ON FUNCTION public.grant_quant_runtime_privileges(text) FROM PUBLIC;"
        )
        op.execute(
            """
            DO $$
            DECLARE
                r text;
            BEGIN
                FOREACH r IN ARRAY ARRAY['quant_app_role', 'quant_app'] LOOP
                    IF EXISTS (
                        SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = r AND NOT rolsuper
                    ) THEN
                        PERFORM public.grant_quant_runtime_privileges(r);
                    END IF;
                END LOOP;
            END
            $$;
            """
        )

    op.drop_table("exchange_corporate_action_rules")
    op.drop_index("ix_fcae12_account_occurred", table_name="fx_conversion_audit_events")
    op.drop_table("fx_conversion_audit_events")
    op.drop_index("ix_fx12_pair_effective", table_name="fx_rates")
    op.drop_table("fx_rates")
    op.drop_table("exchange_registries")
