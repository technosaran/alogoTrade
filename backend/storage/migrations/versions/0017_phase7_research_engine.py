"""Phase 7 advanced quantitative research engine: regime analysis & unified evaluation.

Revision ID: 0017_phase7_research_engine
Revises: 0016_phase55_5_complete_audit
Create Date: 2026-12-25 16:15:00+00:00
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "0017_phase7_research_engine"
down_revision: str | Sequence[str] | None = "0016_phase55_5_complete_audit"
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

_GRANT_FUNC_PHASE555 = """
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
                'strategy_comparison_runs'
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
    """Extend research constraints and add strategy_evaluation_reports with ACL preservation."""
    with op.batch_alter_table("research_experiments") as batch_op:
        batch_op.drop_constraint(
            op.f("ck_research_experiments_research_experiment_type_valid"),
            type_="check",
        )
        batch_op.create_check_constraint(
            "research_experiment_type_valid",
            "experiment_type IN ('WALK_FORWARD', 'OPTIMIZATION', 'ROBUSTNESS', "
            "'EXECUTION_SENSITIVITY', 'PORTFOLIO_RESEARCH', 'MULTI_COMPARISON', "
            "'MARKET_REGIME', 'STRATEGY_EVALUATION')",
        )

    with op.batch_alter_table("robustness_results") as batch_op:
        batch_op.drop_constraint(
            op.f("ck_robustness_results_robustness_analysis_type_valid"),
            type_="check",
        )
        batch_op.create_check_constraint(
            "robustness_analysis_type_valid",
            "analysis_type IN ('MONTE_CARLO', 'BOOTSTRAP', 'SENSITIVITY', 'OVERFITTING', "
            "'MARKET_REGIME')",
        )

    op.create_table(
        "strategy_evaluation_reports",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("experiment_id", sa.Uuid(), nullable=False),
        sa.Column("baseline_backtest_run_id", sa.Uuid(), nullable=False),
        sa.Column("walk_forward_experiment_id", sa.Uuid(), nullable=True),
        sa.Column("monte_carlo_experiment_id", sa.Uuid(), nullable=True),
        sa.Column("bootstrap_experiment_id", sa.Uuid(), nullable=True),
        sa.Column("sensitivity_experiment_id", sa.Uuid(), nullable=True),
        sa.Column("overfitting_experiment_id", sa.Uuid(), nullable=True),
        sa.Column("regime_experiment_id", sa.Uuid(), nullable=True),
        sa.Column("execution_experiment_id", sa.Uuid(), nullable=True),
        sa.Column("strategy_id", sa.String(length=64), nullable=False),
        sa.Column("strategy_version", sa.String(length=32), nullable=False),
        sa.Column("dataset_id", sa.Uuid(), nullable=False),
        sa.Column("dataset_version", sa.Integer(), nullable=False),
        sa.Column("dataset_checksum_sha256", sa.String(length=64), nullable=False),
        sa.Column("timeframe", sa.String(length=16), nullable=False),
        sa.Column("random_seed", sa.Integer(), nullable=False),
        sa.Column("start_timestamp", sa.DateTime(timezone=True), nullable=False),
        sa.Column("end_timestamp", sa.DateTime(timezone=True), nullable=False),
        sa.Column("robustness_classification", sa.String(length=32), nullable=False),
        sa.Column("report_json", _JSON_TYPE, nullable=False),
        sa.Column("assumptions_json", _JSON_TYPE, nullable=False),
        sa.Column("warnings_json", _JSON_TYPE, nullable=False),
        sa.Column("reproducibility_hash_sha256", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "robustness_classification IN ('ROBUST_EVIDENCE', 'MODERATE_CAUTION', "
            "'FRAGILE_OVERFIT_RISK', 'INSUFFICIENT_EVIDENCE')",
            name=op.f("ck_strategy_evaluation_reports_strategy_evaluation_classification_valid"),
        ),
        sa.ForeignKeyConstraint(
            ["baseline_backtest_run_id"],
            ["backtest_runs.id"],
            name=op.f("fk_strategy_evaluation_reports_baseline_backtest_run_id_backtest_runs"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["bootstrap_experiment_id"],
            ["research_experiments.id"],
            name=op.f(
                "fk_strategy_evaluation_reports_bootstrap_experiment_id_research_experiments"
            ),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["dataset_id"],
            ["historical_datasets.id"],
            name=op.f("fk_strategy_evaluation_reports_dataset_id_historical_datasets"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["execution_experiment_id"],
            ["research_experiments.id"],
            name=op.f(
                "fk_strategy_evaluation_reports_execution_experiment_id_research_experiments"
            ),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["experiment_id"],
            ["research_experiments.id"],
            name=op.f("fk_strategy_evaluation_reports_experiment_id_research_experiments"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["monte_carlo_experiment_id"],
            ["research_experiments.id"],
            name=op.f(
                "fk_strategy_evaluation_reports_monte_carlo_experiment_id_research_experiments"
            ),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["overfitting_experiment_id"],
            ["research_experiments.id"],
            name=op.f(
                "fk_strategy_evaluation_reports_overfitting_experiment_id_research_experiments"
            ),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["regime_experiment_id"],
            ["research_experiments.id"],
            name=op.f("fk_strategy_evaluation_reports_regime_experiment_id_research_experiments"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["sensitivity_experiment_id"],
            ["research_experiments.id"],
            name=op.f(
                "fk_strategy_evaluation_reports_sensitivity_experiment_id_research_experiments"
            ),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["walk_forward_experiment_id"],
            ["research_experiments.id"],
            name=op.f(
                "fk_strategy_evaluation_reports_walk_forward_experiment_id_research_experiments"
            ),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_strategy_evaluation_reports")),
        sa.UniqueConstraint(
            "experiment_id",
            name=op.f("uq_strategy_evaluation_reports_experiment_id"),
        ),
    )
    op.create_index(
        "ix_strategy_eval_reports_strategy_dataset",
        "strategy_evaluation_reports",
        ["strategy_id", "dataset_id", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_strategy_eval_reports_classification",
        "strategy_evaluation_reports",
        ["robustness_classification", "created_at"],
        unique=False,
    )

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


def downgrade() -> None:
    """Revert Phase 7 evaluation tables, constraints, and Phase 5.5.5 privilege function."""
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute(_GRANT_FUNC_PHASE555)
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

    op.drop_index(
        "ix_strategy_eval_reports_classification", table_name="strategy_evaluation_reports"
    )
    op.drop_index(
        "ix_strategy_eval_reports_strategy_dataset", table_name="strategy_evaluation_reports"
    )
    op.drop_table("strategy_evaluation_reports")

    if bind.dialect.name == "postgresql":
        op.execute("DELETE FROM robustness_results WHERE analysis_type = 'MARKET_REGIME';")
        op.execute(
            "DELETE FROM research_experiments "
            "WHERE experiment_type IN ('MARKET_REGIME', 'STRATEGY_EVALUATION');"
        )

    with op.batch_alter_table("robustness_results") as batch_op:
        batch_op.drop_constraint(
            op.f("ck_robustness_results_robustness_analysis_type_valid"),
            type_="check",
        )
        batch_op.create_check_constraint(
            "robustness_analysis_type_valid",
            "analysis_type IN ('MONTE_CARLO', 'BOOTSTRAP', 'SENSITIVITY', 'OVERFITTING')",
        )

    with op.batch_alter_table("research_experiments") as batch_op:
        batch_op.drop_constraint(
            op.f("ck_research_experiments_research_experiment_type_valid"),
            type_="check",
        )
        batch_op.create_check_constraint(
            "research_experiment_type_valid",
            "experiment_type IN ('WALK_FORWARD', 'OPTIMIZATION', 'ROBUSTNESS', "
            "'EXECUTION_SENSITIVITY', 'PORTFOLIO_RESEARCH', 'MULTI_COMPARISON')",
        )
