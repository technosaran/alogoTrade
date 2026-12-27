"""Phase 10 portfolio construction configs, optimization runs, and rebalancing simulations.

Revision ID: 0022_phase10_portfolio_construction
Revises: 0021_phase9_portfolio_risk
Create Date: 2026-12-27 20:00:00+00:00
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "0022_phase10_portfolio_construction"
down_revision: str | Sequence[str] | None = "0021_phase9_portfolio_risk"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_MONEY_NUMERIC = sa.Numeric(precision=20, scale=8)
_JSON_TYPE = sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")

_GRANT_FUNC_PHASE9 = """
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
                'stress_scenario_runs'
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
                'portfolio_risk_limits'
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

_GRANT_FUNC_PHASE10 = _GRANT_FUNC_PHASE9.replace(
    "'stress_scenario_runs'",
    "'stress_scenario_runs',\n"
    "                'portfolio_construction_runs',\n"
    "                'portfolio_rebalance_simulations'",
).replace(
    "'portfolio_risk_limits'",
    "'portfolio_risk_limits',\n                'portfolio_construction_configs'",
)


def upgrade() -> None:
    """Create Phase 10 portfolio construction tables, constraints, triggers, and ACLs."""
    op.create_table(
        "portfolio_construction_configs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("cash_reserve_pct", _MONEY_NUMERIC, nullable=False, server_default="0.05000000"),
        sa.Column("max_position_pct", _MONEY_NUMERIC, nullable=False, server_default="0.35000000"),
        sa.Column("max_sector_pct", _MONEY_NUMERIC, nullable=False, server_default="0.50000000"),
        sa.Column(
            "rebalance_frequency",
            sa.String(length=24),
            nullable=False,
            server_default="MONTHLY",
        ),
        sa.Column(
            "rebalance_threshold_pct",
            _MONEY_NUMERIC,
            nullable=False,
            server_default="0.05000000",
        ),
        sa.Column(
            "min_trade_value", _MONEY_NUMERIC, nullable=False, server_default="1000.00000000"
        ),
        sa.Column("slippage_bps", _MONEY_NUMERIC, nullable=False, server_default="5.00000000"),
        sa.Column("lookback_days", sa.Integer(), nullable=False, server_default="60"),
        sa.Column("min_observations", sa.Integer(), nullable=False, server_default="20"),
        sa.Column("estimation_ratio", _MONEY_NUMERIC, nullable=False, server_default="0.70000000"),
        sa.Column(
            "covariance_method",
            sa.String(length=32),
            nullable=False,
            server_default="LEDOIT_WOLF_SHRINKAGE",
        ),
        sa.Column(
            "expected_return_method",
            sa.String(length=32),
            nullable=False,
            server_default="NONE",
        ),
        sa.Column("config_json", _JSON_TYPE, nullable=False),
        sa.Column(
            "updated_by",
            sa.String(length=128),
            nullable=False,
            server_default="system_operator",
        ),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "version >= 1", name=op.f("ck_portfolio_construction_configs_pcc_version_positive")
        ),
        sa.CheckConstraint(
            "cash_reserve_pct >= 0 AND cash_reserve_pct < 1",
            name=op.f("ck_portfolio_construction_configs_pcc_cash_reserve_range"),
        ),
        sa.CheckConstraint(
            "max_position_pct > 0 AND max_position_pct <= 1",
            name=op.f("ck_portfolio_construction_configs_pcc_max_position_range"),
        ),
        sa.CheckConstraint(
            "max_sector_pct > 0 AND max_sector_pct <= 1",
            name=op.f("ck_portfolio_construction_configs_pcc_max_sector_range"),
        ),
        sa.CheckConstraint(
            "rebalance_threshold_pct >= 0 AND rebalance_threshold_pct <= 1",
            name=op.f("ck_portfolio_construction_configs_pcc_rebal_threshold_range"),
        ),
        sa.CheckConstraint(
            "min_trade_value >= 0",
            name=op.f("ck_portfolio_construction_configs_pcc_min_trade_non_negative"),
        ),
        sa.CheckConstraint(
            "slippage_bps >= 0 AND slippage_bps <= 500",
            name=op.f("ck_portfolio_construction_configs_pcc_slippage_range"),
        ),
        sa.CheckConstraint(
            "lookback_days >= 20", name=op.f("ck_portfolio_construction_configs_pcc_lookback_min")
        ),
        sa.CheckConstraint(
            "min_observations >= 10",
            name=op.f("ck_portfolio_construction_configs_pcc_min_obs_min"),
        ),
        sa.CheckConstraint(
            "estimation_ratio > 0.2 AND estimation_ratio < 0.95",
            name=op.f("ck_portfolio_construction_configs_pcc_est_ratio_range"),
        ),
        sa.CheckConstraint(
            "rebalance_frequency IN ('WEEKLY', 'MONTHLY', 'QUARTERLY', 'THRESHOLD', 'HYBRID')",
            name=op.f("ck_portfolio_construction_configs_pcc_rebal_freq_valid"),
        ),
        sa.CheckConstraint(
            "covariance_method IN ('SAMPLE', 'LEDOIT_WOLF_SHRINKAGE')",
            name=op.f("ck_portfolio_construction_configs_pcc_cov_method_valid"),
        ),
        sa.CheckConstraint(
            "expected_return_method IN "
            "('NONE', 'HISTORICAL_MEAN', 'USER_SUPPLIED', 'JAMES_STEIN_SHRINKAGE')",
            name=op.f("ck_portfolio_construction_configs_pcc_exp_ret_method_valid"),
        ),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["portfolio_accounts.id"],
            name=op.f("fk_portfolio_construction_configs_account_id_portfolio_accounts"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_portfolio_construction_configs")),
        sa.UniqueConstraint("account_id", "name", name=op.f("uq_pcc_account_name")),
    )

    op.create_table(
        "portfolio_construction_runs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("config_id", sa.Uuid(), nullable=True),
        sa.Column("run_name", sa.String(length=128), nullable=False),
        sa.Column("optimization_method", sa.String(length=32), nullable=False),
        sa.Column("expected_return_method", sa.String(length=32), nullable=False),
        sa.Column("covariance_method", sa.String(length=32), nullable=False),
        sa.Column("solver_status", sa.String(length=24), nullable=False),
        sa.Column("as_of_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("base_currency", sa.String(length=3), nullable=False),
        sa.Column("observations_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("in_sample_observations", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("out_of_sample_observations", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("cash_reserve_pct", _MONEY_NUMERIC, nullable=False),
        sa.Column("config_hash_sha256", sa.String(length=64), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("result_json", _JSON_TYPE, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "optimization_method IN ('EQUAL_WEIGHT', 'MINIMUM_VARIANCE', 'MEAN_VARIANCE', "
            "'RISK_PARITY', 'MAXIMUM_DIVERSIFICATION', 'USER_DEFINED')",
            name=op.f("ck_portfolio_construction_runs_pcr_opt_method_valid"),
        ),
        sa.CheckConstraint(
            "solver_status IN ('ANALYTICAL', 'CONVERGED', 'FAILED_TO_CONVERGE', 'INFEASIBLE')",
            name=op.f("ck_portfolio_construction_runs_pcr_solver_status_valid"),
        ),
        sa.CheckConstraint(
            "cash_reserve_pct >= 0 AND cash_reserve_pct <= 1",
            name=op.f("ck_portfolio_construction_runs_pcr_cash_range"),
        ),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["portfolio_accounts.id"],
            name=op.f("fk_portfolio_construction_runs_account_id_portfolio_accounts"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["config_id"],
            ["portfolio_construction_configs.id"],
            name=op.f("fk_portfolio_construction_runs_config_id_portfolio_construction_configs"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_portfolio_construction_runs")),
        sa.UniqueConstraint(
            "idempotency_key", name=op.f("uq_portfolio_construction_runs_idempotency_key")
        ),
    )
    op.create_index(
        "ix_pcr_account_created",
        "portfolio_construction_runs",
        ["account_id", "created_at"],
        unique=False,
    )

    op.create_table(
        "portfolio_rebalance_simulations",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("construction_run_id", sa.Uuid(), nullable=True),
        sa.Column("simulation_name", sa.String(length=128), nullable=False),
        sa.Column("simulation_kind", sa.String(length=24), nullable=False),
        sa.Column("is_simulation", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("as_of_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("base_currency", sa.String(length=3), nullable=False),
        sa.Column("rebalance_frequency", sa.String(length=24), nullable=False),
        sa.Column("rebalance_threshold_pct", _MONEY_NUMERIC, nullable=False),
        sa.Column("estimated_turnover_pct", _MONEY_NUMERIC, nullable=True),
        sa.Column("estimated_total_fees", _MONEY_NUMERIC, nullable=True),
        sa.Column("estimated_slippage_cost", _MONEY_NUMERIC, nullable=True),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("result_json", _JSON_TYPE, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "simulation_kind IN ('PREVIEW', 'HISTORICAL_BACKTEST')",
            name=op.f("ck_portfolio_rebalance_simulations_prs10_kind_valid"),
        ),
        sa.CheckConstraint(
            "is_simulation IS TRUE",
            name=op.f("ck_portfolio_rebalance_simulations_prs10_is_sim_true"),
        ),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["portfolio_accounts.id"],
            name=op.f("fk_portfolio_rebalance_simulations_account_id_portfolio_accounts"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["construction_run_id"],
            ["portfolio_construction_runs.id"],
            name=op.f(
                "fk_portfolio_rebalance_simulations_construction_run_id_portfolio_construction_runs"
            ),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_portfolio_rebalance_simulations")),
        sa.UniqueConstraint(
            "idempotency_key",
            name=op.f("uq_portfolio_rebalance_simulations_idempotency_key"),
        ),
    )
    op.create_index(
        "ix_prs10_account_created",
        "portfolio_rebalance_simulations",
        ["account_id", "created_at"],
        unique=False,
    )

    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        for tbl in (
            "portfolio_construction_runs",
            "portfolio_rebalance_simulations",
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

        op.execute(_GRANT_FUNC_PHASE10)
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
    """Revert Phase 10 schema cleanly while restoring Phase 9 runtime ACL function."""
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        for tbl in (
            "portfolio_rebalance_simulations",
            "portfolio_construction_runs",
        ):
            op.execute(f"DROP TRIGGER IF EXISTS trg_{tbl}_no_truncate ON {tbl};")
            op.execute(f"DROP TRIGGER IF EXISTS trg_{tbl}_immutable ON {tbl};")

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

    op.drop_index("ix_prs10_account_created", table_name="portfolio_rebalance_simulations")
    op.drop_table("portfolio_rebalance_simulations")

    op.drop_index("ix_pcr_account_created", table_name="portfolio_construction_runs")
    op.drop_table("portfolio_construction_runs")

    op.drop_table("portfolio_construction_configs")
