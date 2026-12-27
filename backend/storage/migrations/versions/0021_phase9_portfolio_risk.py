"""Phase 9 portfolio intelligence, configurable risk limits, immutable breaches, and scenarios.

Revision ID: 0021_phase9_portfolio_risk
Revises: 0020_phase8_rights_accounting
Create Date: 2026-12-26 19:20:00+00:00
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "0021_phase9_portfolio_risk"
down_revision: str | Sequence[str] | None = "0020_phase8_rights_accounting"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_MONEY_NUMERIC = sa.Numeric(precision=20, scale=8)
_JSON_TYPE = sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")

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

_GRANT_FUNC_PHASE9 = _GRANT_FUNC_PHASE8.replace(
    "'data_quality_events'",
    "'data_quality_events',\n"
    "                'portfolio_risk_breaches',\n"
    "                'portfolio_risk_snapshots',\n"
    "                'stress_scenario_runs'",
).replace(
    "'instrument_corporate_actions'",
    "'instrument_corporate_actions',\n                'portfolio_risk_limits'",
)


def upgrade() -> None:
    """Add Phase 9 sector/industry fields, risk limits, breaches, snapshots, and scenarios."""
    with op.batch_alter_table("instruments") as batch_op:
        batch_op.add_column(sa.Column("sector", sa.String(length=64), nullable=True))
        batch_op.add_column(sa.Column("industry", sa.String(length=64), nullable=True))

    op.create_table(
        "portfolio_risk_limits",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column(
            "max_single_instrument_pct",
            _MONEY_NUMERIC,
            nullable=False,
            server_default="0.25000000",
        ),
        sa.Column(
            "warn_single_instrument_pct",
            _MONEY_NUMERIC,
            nullable=False,
            server_default="0.20000000",
        ),
        sa.Column(
            "max_sector_pct",
            _MONEY_NUMERIC,
            nullable=False,
            server_default="0.40000000",
        ),
        sa.Column(
            "warn_sector_pct",
            _MONEY_NUMERIC,
            nullable=False,
            server_default="0.32000000",
        ),
        sa.Column(
            "max_portfolio_drawdown_pct",
            _MONEY_NUMERIC,
            nullable=False,
            server_default="0.20000000",
        ),
        sa.Column(
            "warn_portfolio_drawdown_pct",
            _MONEY_NUMERIC,
            nullable=False,
            server_default="0.15000000",
        ),
        sa.Column(
            "max_gross_exposure_pct",
            _MONEY_NUMERIC,
            nullable=False,
            server_default="1.00000000",
        ),
        sa.Column(
            "warn_gross_exposure_pct",
            _MONEY_NUMERIC,
            nullable=False,
            server_default="0.90000000",
        ),
        sa.Column(
            "min_cash_reserve_pct",
            _MONEY_NUMERIC,
            nullable=False,
            server_default="0.05000000",
        ),
        sa.Column(
            "warn_cash_reserve_pct",
            _MONEY_NUMERIC,
            nullable=False,
            server_default="0.10000000",
        ),
        sa.Column(
            "max_correlated_exposure_pct",
            _MONEY_NUMERIC,
            nullable=False,
            server_default="0.50000000",
        ),
        sa.Column(
            "warn_correlated_exposure_pct",
            _MONEY_NUMERIC,
            nullable=False,
            server_default="0.40000000",
        ),
        sa.Column(
            "max_portfolio_volatility_pct",
            _MONEY_NUMERIC,
            nullable=False,
            server_default="0.35000000",
        ),
        sa.Column(
            "warn_portfolio_volatility_pct",
            _MONEY_NUMERIC,
            nullable=False,
            server_default="0.28000000",
        ),
        sa.Column(
            "correlation_threshold",
            _MONEY_NUMERIC,
            nullable=False,
            server_default="0.70000000",
        ),
        sa.Column("lookback_days", sa.Integer(), nullable=False, server_default="60"),
        sa.Column(
            "confidence_level",
            _MONEY_NUMERIC,
            nullable=False,
            server_default="0.95000000",
        ),
        sa.Column(
            "fail_closed_on_missing_data",
            sa.Boolean(),
            nullable=False,
            server_default=sa.true(),
        ),
        sa.Column(
            "updated_by",
            sa.String(length=128),
            nullable=False,
            server_default="system_default",
        ),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "version >= 1", name=op.f("ck_portfolio_risk_limits_prl_version_positive")
        ),
        sa.CheckConstraint(
            "max_single_instrument_pct > 0 AND max_single_instrument_pct <= 1",
            name=op.f("ck_portfolio_risk_limits_prl_max_inst_pct_range"),
        ),
        sa.CheckConstraint(
            "warn_single_instrument_pct > 0 AND "
            "warn_single_instrument_pct <= max_single_instrument_pct",
            name=op.f("ck_portfolio_risk_limits_prl_warn_inst_pct_range"),
        ),
        sa.CheckConstraint(
            "max_sector_pct > 0 AND max_sector_pct <= 1",
            name=op.f("ck_portfolio_risk_limits_prl_max_sector_pct_range"),
        ),
        sa.CheckConstraint(
            "warn_sector_pct > 0 AND warn_sector_pct <= max_sector_pct",
            name=op.f("ck_portfolio_risk_limits_prl_warn_sector_pct_range"),
        ),
        sa.CheckConstraint(
            "max_portfolio_drawdown_pct > 0 AND max_portfolio_drawdown_pct <= 1",
            name=op.f("ck_portfolio_risk_limits_prl_max_dd_pct_range"),
        ),
        sa.CheckConstraint(
            "warn_portfolio_drawdown_pct > 0 AND "
            "warn_portfolio_drawdown_pct <= max_portfolio_drawdown_pct",
            name=op.f("ck_portfolio_risk_limits_prl_warn_dd_pct_range"),
        ),
        sa.CheckConstraint(
            "max_gross_exposure_pct > 0 AND max_gross_exposure_pct <= 1",
            name=op.f("ck_portfolio_risk_limits_prl_max_gross_exp_range"),
        ),
        sa.CheckConstraint(
            "warn_gross_exposure_pct > 0 AND warn_gross_exposure_pct <= max_gross_exposure_pct",
            name=op.f("ck_portfolio_risk_limits_prl_warn_gross_exp_range"),
        ),
        sa.CheckConstraint(
            "min_cash_reserve_pct >= 0 AND min_cash_reserve_pct <= 1",
            name=op.f("ck_portfolio_risk_limits_prl_min_cash_range"),
        ),
        sa.CheckConstraint(
            "warn_cash_reserve_pct >= min_cash_reserve_pct AND warn_cash_reserve_pct <= 1",
            name=op.f("ck_portfolio_risk_limits_prl_warn_cash_range"),
        ),
        sa.CheckConstraint(
            "max_correlated_exposure_pct > 0 AND max_correlated_exposure_pct <= 1",
            name=op.f("ck_portfolio_risk_limits_prl_max_corr_exp_range"),
        ),
        sa.CheckConstraint(
            "warn_correlated_exposure_pct > 0 AND "
            "warn_correlated_exposure_pct <= max_correlated_exposure_pct",
            name=op.f("ck_portfolio_risk_limits_prl_warn_corr_exp_range"),
        ),
        sa.CheckConstraint(
            "max_portfolio_volatility_pct > 0 AND max_portfolio_volatility_pct <= 5",
            name=op.f("ck_portfolio_risk_limits_prl_max_vol_range"),
        ),
        sa.CheckConstraint(
            "warn_portfolio_volatility_pct > 0 AND "
            "warn_portfolio_volatility_pct <= max_portfolio_volatility_pct",
            name=op.f("ck_portfolio_risk_limits_prl_warn_vol_range"),
        ),
        sa.CheckConstraint(
            "correlation_threshold > 0 AND correlation_threshold < 1",
            name=op.f("ck_portfolio_risk_limits_prl_corr_thresh_range"),
        ),
        sa.CheckConstraint(
            "lookback_days >= 20",
            name=op.f("ck_portfolio_risk_limits_prl_lookback_min"),
        ),
        sa.CheckConstraint(
            "confidence_level > 0.5 AND confidence_level < 1",
            name=op.f("ck_portfolio_risk_limits_prl_confidence_range"),
        ),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["portfolio_accounts.id"],
            name=op.f("fk_portfolio_risk_limits_account_id_portfolio_accounts"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_portfolio_risk_limits")),
        sa.UniqueConstraint("account_id", name="uq_portfolio_risk_limits_account"),
    )

    op.create_table(
        "portfolio_risk_breaches",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("limit_version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("limit_name", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("measured_value", _MONEY_NUMERIC, nullable=True),
        sa.Column("warning_threshold", _MONEY_NUMERIC, nullable=True),
        sa.Column("breach_threshold", _MONEY_NUMERIC, nullable=True),
        sa.Column("reason", sa.String(length=500), nullable=False),
        sa.Column("details_json", _JSON_TYPE, nullable=False),
        sa.Column("as_of_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.CheckConstraint(
            "status IN ('WARNING', 'BREACH', 'UNAVAILABLE')",
            name=op.f("ck_portfolio_risk_breaches_prb_status_valid"),
        ),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["portfolio_accounts.id"],
            name=op.f("fk_portfolio_risk_breaches_account_id_portfolio_accounts"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_portfolio_risk_breaches")),
        sa.UniqueConstraint(
            "idempotency_key", name=op.f("uq_portfolio_risk_breaches_idempotency_key")
        ),
    )
    op.create_index(
        "ix_prb_account_recorded",
        "portfolio_risk_breaches",
        ["account_id", "recorded_at"],
        unique=False,
    )

    op.create_table(
        "portfolio_risk_snapshots",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("as_of_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("base_currency", sa.String(length=3), nullable=False),
        sa.Column("equity_value", _MONEY_NUMERIC, nullable=True),
        sa.Column("cash_balance", _MONEY_NUMERIC, nullable=False),
        sa.Column("reserved_cash", _MONEY_NUMERIC, nullable=False),
        sa.Column("invested_capital", _MONEY_NUMERIC, nullable=True),
        sa.Column("overall_risk_status", sa.String(length=16), nullable=False),
        sa.Column("snapshot_hash_sha256", sa.String(length=64), nullable=False),
        sa.Column("payload_json", _JSON_TYPE, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "overall_risk_status IN ('OK', 'WARNING', 'BREACH', 'UNAVAILABLE')",
            name=op.f("ck_portfolio_risk_snapshots_prs_status_valid"),
        ),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["portfolio_accounts.id"],
            name=op.f("fk_portfolio_risk_snapshots_account_id_portfolio_accounts"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_portfolio_risk_snapshots")),
    )
    op.create_index(
        "ix_prs_account_as_of",
        "portfolio_risk_snapshots",
        ["account_id", "as_of_utc"],
        unique=False,
    )

    op.create_table(
        "stress_scenario_runs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("scenario_name", sa.String(length=128), nullable=False),
        sa.Column("scenario_kind", sa.String(length=24), nullable=False),
        sa.Column("is_simulation", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("as_of_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("base_currency", sa.String(length=3), nullable=False),
        sa.Column("portfolio_equity_before", _MONEY_NUMERIC, nullable=True),
        sa.Column("estimated_pnl_impact", _MONEY_NUMERIC, nullable=True),
        sa.Column("estimated_equity_impact_pct", _MONEY_NUMERIC, nullable=True),
        sa.Column("result_json", _JSON_TYPE, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "scenario_kind IN ('HISTORICAL', 'HYPOTHETICAL')",
            name=op.f("ck_stress_scenario_runs_ssr_kind_valid"),
        ),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["portfolio_accounts.id"],
            name=op.f("fk_stress_scenario_runs_account_id_portfolio_accounts"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_stress_scenario_runs")),
    )
    op.create_index(
        "ix_ssr_account_created",
        "stress_scenario_runs",
        ["account_id", "created_at"],
        unique=False,
    )

    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        for tbl in (
            "portfolio_risk_breaches",
            "portfolio_risk_snapshots",
            "stress_scenario_runs",
        ):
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

        op.execute(_GRANT_FUNC_PHASE9)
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
    """Revert Phase 9 schema additions cleanly while restoring Phase 8 runtime ACL function."""
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        for tbl in (
            "stress_scenario_runs",
            "portfolio_risk_snapshots",
            "portfolio_risk_breaches",
        ):
            op.execute(f"DROP TRIGGER IF EXISTS trg_{tbl}_no_truncate ON {tbl};")
            op.execute(f"DROP TRIGGER IF EXISTS trg_{tbl}_immutable ON {tbl};")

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

    op.drop_index("ix_ssr_account_created", table_name="stress_scenario_runs")
    op.drop_table("stress_scenario_runs")

    op.drop_index("ix_prs_account_as_of", table_name="portfolio_risk_snapshots")
    op.drop_table("portfolio_risk_snapshots")

    op.drop_index("ix_prb_account_recorded", table_name="portfolio_risk_breaches")
    op.drop_table("portfolio_risk_breaches")

    op.drop_table("portfolio_risk_limits")

    with op.batch_alter_table("instruments") as batch_op:
        batch_op.drop_column("industry")
        batch_op.drop_column("sector")
