"""Phase 8 institutional-grade market data, lineage, provider mapping, and corporate actions.

Revision ID: 0018_phase8_market_data_infra
Revises: 0017_phase7_research_engine
Create Date: 2026-12-26 09:00:00+00:00
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "0018_phase8_market_data_infra"
down_revision: str | Sequence[str] | None = "0017_phase7_research_engine"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_JSON_TYPE = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")

_GRANT_FUNC_PHASE7 = """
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
                'backtest_equity_points'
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
                'strategy_evaluation_reports'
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
        END;
        $$ LANGUAGE plpgsql;
"""

_GRANT_FUNC_PHASE8 = """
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
                'data_quality_events'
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
                'instrument_corporate_actions'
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
        END;
        $$ LANGUAGE plpgsql;
"""


def upgrade() -> None:
    """Add Phase 8 instrument lifecycle/mappings, raw bar lineage, quality logs, and CAs."""
    with op.batch_alter_table("instruments") as batch_op:
        batch_op.add_column(
            sa.Column(
                "lifecycle_status",
                sa.String(length=24),
                nullable=False,
                server_default="ACTIVE",
            )
        )
        batch_op.add_column(sa.Column("underlying_symbol", sa.String(length=64), nullable=True))
        batch_op.add_column(sa.Column("expiry_date", sa.Date(), nullable=True))
        batch_op.add_column(
            sa.Column("strike_price", sa.Numeric(precision=20, scale=8), nullable=True)
        )
        batch_op.add_column(sa.Column("option_type", sa.String(length=8), nullable=True))
        batch_op.add_column(sa.Column("delisted_at", sa.DateTime(timezone=True), nullable=True))
        batch_op.create_check_constraint(
            "instrument_lifecycle_status_valid",
            "lifecycle_status IN ('ACTIVE', 'SUSPENDED', 'DELISTED', 'MERGED', 'RENAMED')",
        )
        batch_op.create_check_constraint(
            "instrument_option_type_valid",
            "option_type IS NULL OR option_type IN ('CE', 'PE', 'CALL', 'PUT')",
        )
        batch_op.create_check_constraint(
            "instrument_strike_positive",
            "strike_price IS NULL OR strike_price > 0",
        )

    with op.batch_alter_table("ingestion_runs") as batch_op:
        batch_op.add_column(sa.Column("instrument_id", sa.Uuid(), nullable=True))
        batch_op.add_column(sa.Column("timeframe", sa.String(length=16), nullable=True))
        batch_op.add_column(sa.Column("source_symbol", sa.String(length=128), nullable=True))
        batch_op.add_column(sa.Column("source_url", sa.String(length=512), nullable=True))
        batch_op.add_column(
            sa.Column("raw_payload_checksum_sha256", sa.String(length=64), nullable=True)
        )
        batch_op.add_column(
            sa.Column(
                "data_format",
                sa.String(length=32),
                nullable=False,
                server_default="csv",
            )
        )
        batch_op.add_column(
            sa.Column(
                "verification_status",
                sa.String(length=32),
                nullable=False,
                server_default="UNVERIFIED",
            )
        )
        batch_op.add_column(sa.Column("ingest_actor", sa.String(length=128), nullable=True))
        batch_op.add_column(
            sa.Column(
                "bars_conflicted",
                sa.Integer(),
                nullable=False,
                server_default="0",
            )
        )
        batch_op.create_foreign_key(
            op.f("fk_ingestion_runs_instrument_id_instruments"),
            "instruments",
            ["instrument_id"],
            ["id"],
            ondelete="RESTRICT",
        )

    with op.batch_alter_table("ohlcv_bars") as batch_op:
        batch_op.add_column(sa.Column("source_symbol", sa.String(length=128), nullable=True))
        batch_op.add_column(sa.Column("raw_timestamp_str", sa.String(length=64), nullable=True))
        batch_op.add_column(
            sa.Column(
                "adjustment_factor",
                sa.Numeric(precision=20, scale=8),
                nullable=False,
                server_default="1",
            )
        )
        batch_op.add_column(
            sa.Column(
                "verification_status",
                sa.String(length=32),
                nullable=False,
                server_default="UNVERIFIED",
            )
        )

    op.create_table(
        "instrument_provider_mappings",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("instrument_id", sa.Uuid(), nullable=False),
        sa.Column("provider", sa.String(length=64), nullable=False),
        sa.Column("provider_symbol", sa.String(length=128), nullable=False),
        sa.Column("provider_exchange", sa.String(length=64), nullable=True),
        sa.Column("effective_from", sa.Date(), nullable=False),
        sa.Column("effective_to", sa.Date(), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("is_primary", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("notes", sa.String(length=255), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["instrument_id"],
            ["instruments.id"],
            name=op.f("fk_instrument_provider_mappings_instrument_id_instruments"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_instrument_provider_mappings")),
        sa.UniqueConstraint(
            "provider",
            "provider_symbol",
            "effective_from",
            name="uq_inst_provider_mapping_symbol_eff",
        ),
    )
    op.create_index(
        "ix_inst_provider_mapping_lookup",
        "instrument_provider_mappings",
        ["instrument_id", "provider", "is_active"],
        unique=False,
    )

    op.create_table(
        "instrument_symbol_history",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("instrument_id", sa.Uuid(), nullable=False),
        sa.Column("exchange", sa.String(length=32), nullable=False),
        sa.Column("old_symbol", sa.String(length=64), nullable=False),
        sa.Column("new_symbol", sa.String(length=64), nullable=False),
        sa.Column("effective_date", sa.Date(), nullable=False),
        sa.Column("change_reason", sa.String(length=128), nullable=False),
        sa.Column("source", sa.String(length=128), nullable=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["instrument_id"],
            ["instruments.id"],
            name=op.f("fk_instrument_symbol_history_instrument_id_instruments"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_instrument_symbol_history")),
    )
    op.create_index(
        "ix_inst_symbol_history_lookup",
        "instrument_symbol_history",
        ["instrument_id", "effective_date"],
        unique=False,
    )

    op.create_table(
        "data_quality_events",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("instrument_id", sa.Uuid(), nullable=False),
        sa.Column("timeframe", sa.String(length=16), nullable=False),
        sa.Column("provider", sa.String(length=64), nullable=False),
        sa.Column("ingestion_run_id", sa.Uuid(), nullable=True),
        sa.Column("event_type", sa.String(length=32), nullable=False),
        sa.Column("severity", sa.String(length=16), nullable=False),
        sa.Column("bar_timestamp", sa.DateTime(timezone=True), nullable=True),
        sa.Column("summary", sa.String(length=500), nullable=False),
        sa.Column("details_json", _JSON_TYPE, nullable=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "event_type IN ('CONFLICT_BAR', 'MISSING_INTERVAL', 'OUTLIER_GAP', "
            "'STALE_FEED', 'CA_PRICE_DISCONTINUITY', 'QUALITY_SNAPSHOT')",
            name=op.f("ck_data_quality_events_dq_event_type_valid"),
        ),
        sa.CheckConstraint(
            "severity IN ('INFO', 'WARNING', 'CRITICAL')",
            name=op.f("ck_data_quality_events_dq_severity_valid"),
        ),
        sa.ForeignKeyConstraint(
            ["ingestion_run_id"],
            ["ingestion_runs.id"],
            name=op.f("fk_data_quality_events_ingestion_run_id_ingestion_runs"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["instrument_id"],
            ["instruments.id"],
            name=op.f("fk_data_quality_events_instrument_id_instruments"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_data_quality_events")),
    )
    op.create_index(
        "ix_dq_events_inst_recorded",
        "data_quality_events",
        ["instrument_id", "recorded_at"],
        unique=False,
    )

    op.create_table(
        "instrument_corporate_actions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("instrument_id", sa.Uuid(), nullable=False),
        sa.Column("action_type", sa.String(length=24), nullable=False),
        sa.Column("ex_date", sa.Date(), nullable=False),
        sa.Column("record_date", sa.Date(), nullable=True),
        sa.Column("effective_date", sa.Date(), nullable=True),
        sa.Column(
            "ratio",
            sa.Numeric(precision=20, scale=8),
            nullable=False,
            server_default="1",
        ),
        sa.Column(
            "cash_amount",
            sa.Numeric(precision=20, scale=8),
            nullable=False,
            server_default="0",
        ),
        sa.Column("new_symbol", sa.String(length=64), nullable=True),
        sa.Column("target_instrument_id", sa.Uuid(), nullable=True),
        sa.Column("raw_payload_json", _JSON_TYPE, nullable=False),
        sa.Column("source", sa.String(length=128), nullable=False),
        sa.Column("source_url", sa.String(length=512), nullable=True),
        sa.Column("source_document_checksum", sa.String(length=64), nullable=True),
        sa.Column(
            "verification_status",
            sa.String(length=32),
            nullable=False,
            server_default="UNVERIFIED_MANUAL",
        ),
        sa.Column("is_manual_override", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("note", sa.String(length=500), nullable=False, server_default=""),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "action_type IN ('SPLIT', 'BONUS', 'DIVIDEND', 'RIGHTS', "
            "'SYMBOL_CHANGE', 'MERGER', 'DELISTING')",
            name=op.f("ck_instrument_corporate_actions_inst_ca_action_type_valid"),
        ),
        sa.CheckConstraint(
            "ratio > 0",
            name=op.f("ck_instrument_corporate_actions_inst_ca_ratio_positive"),
        ),
        sa.CheckConstraint(
            "cash_amount >= 0",
            name=op.f("ck_instrument_corporate_actions_inst_ca_cash_non_negative"),
        ),
        sa.CheckConstraint(
            "verification_status IN ('UNVERIFIED_MANUAL', 'USER_ATTESTED', 'VERIFIED')",
            name=op.f("ck_instrument_corporate_actions_inst_ca_verification_valid"),
        ),
        sa.ForeignKeyConstraint(
            ["instrument_id"],
            ["instruments.id"],
            name=op.f("fk_instrument_corporate_actions_instrument_id_instruments"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["target_instrument_id"],
            ["instruments.id"],
            name=op.f("fk_instrument_corporate_actions_target_instrument_id_instruments"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_instrument_corporate_actions")),
        sa.UniqueConstraint(
            "idempotency_key",
            name=op.f("uq_instrument_corporate_actions_idempotency_key"),
        ),
        sa.UniqueConstraint(
            "instrument_id",
            "action_type",
            "ex_date",
            name="uq_inst_ca_inst_type_date",
        ),
    )
    op.create_index(
        "ix_inst_ca_lookup",
        "instrument_corporate_actions",
        ["instrument_id", "ex_date"],
        unique=False,
    )

    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute(_GRANT_FUNC_PHASE8)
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
    """Revert Phase 8 schema additions and restore Phase 7 runtime privilege function."""
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute(_GRANT_FUNC_PHASE7)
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

    op.drop_index("ix_inst_ca_lookup", table_name="instrument_corporate_actions")
    op.drop_table("instrument_corporate_actions")

    op.drop_index("ix_dq_events_inst_recorded", table_name="data_quality_events")
    op.drop_table("data_quality_events")

    op.drop_index("ix_inst_symbol_history_lookup", table_name="instrument_symbol_history")
    op.drop_table("instrument_symbol_history")

    op.drop_index("ix_inst_provider_mapping_lookup", table_name="instrument_provider_mappings")
    op.drop_table("instrument_provider_mappings")

    with op.batch_alter_table("ohlcv_bars") as batch_op:
        batch_op.drop_column("verification_status")
        batch_op.drop_column("adjustment_factor")
        batch_op.drop_column("raw_timestamp_str")
        batch_op.drop_column("source_symbol")

    with op.batch_alter_table("ingestion_runs") as batch_op:
        batch_op.drop_constraint(
            op.f("fk_ingestion_runs_instrument_id_instruments"),
            type_="foreignkey",
        )
        batch_op.drop_column("bars_conflicted")
        batch_op.drop_column("ingest_actor")
        batch_op.drop_column("verification_status")
        batch_op.drop_column("data_format")
        batch_op.drop_column("raw_payload_checksum_sha256")
        batch_op.drop_column("source_url")
        batch_op.drop_column("source_symbol")
        batch_op.drop_column("timeframe")
        batch_op.drop_column("instrument_id")

    with op.batch_alter_table("instruments") as batch_op:
        batch_op.drop_constraint(
            op.f("ck_instruments_instrument_strike_positive"),
            type_="check",
        )
        batch_op.drop_constraint(
            op.f("ck_instruments_instrument_option_type_valid"),
            type_="check",
        )
        batch_op.drop_constraint(
            op.f("ck_instruments_instrument_lifecycle_status_valid"),
            type_="check",
        )
        batch_op.drop_column("delisted_at")
        batch_op.drop_column("option_type")
        batch_op.drop_column("strike_price")
        batch_op.drop_column("expiry_date")
        batch_op.drop_column("underlying_symbol")
        batch_op.drop_column("lifecycle_status")
