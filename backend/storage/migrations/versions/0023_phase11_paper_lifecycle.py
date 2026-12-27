"""Phase 11 paper portfolio lifecycle, rebalance proposals, OMS links, and health checks.

Revision ID: 0023_phase11_paper_lifecycle
Revises: 0022_phase10_portfolio
Create Date: 2026-12-27 20:30:00+00:00
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "0023_phase11_paper_lifecycle"
down_revision: str | Sequence[str] | None = "0022_phase10_portfolio"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_MONEY_NUMERIC = sa.Numeric(precision=20, scale=8)
_JSON_TYPE = sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")

_GRANT_FUNC_PHASE10 = """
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
                'portfolio_rebalance_simulations'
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
                'portfolio_construction_configs'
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

_GRANT_FUNC_PHASE11 = (
    _GRANT_FUNC_PHASE10.replace(
        "'portfolio_rebalance_simulations'",
        "'portfolio_rebalance_simulations',\n"
        "                'portfolio_allocation_audit_events',\n"
        "                'portfolio_rebalance_order_links',\n"
        "                'portfolio_health_checks'",
    )
    .replace(
        "'portfolio_construction_configs'",
        "'portfolio_construction_configs',\n"
        "                'portfolio_allocation_versions',\n"
        "                'portfolio_rebalance_proposals'",
    )
    .replace(
        "        END;\n        $$ LANGUAGE plpgsql;",
        "            IF pg_catalog.to_regclass(\n"
        "                'public.portfolio_allocation_versions'\n"
        "            ) IS NOT NULL THEN\n"
        "                EXECUTE pg_catalog.format(\n"
        "                    'REVOKE UPDATE ON TABLE '\n"
        "                    'public.portfolio_allocation_versions FROM %I',\n"
        "                    target_role\n"
        "                );\n"
        "                EXECUTE pg_catalog.format(\n"
        "                    'GRANT UPDATE (lifecycle_status, is_locked, '\n"
        "                    'reviewed_by, reviewer_role, review_notes, '\n"
        "                    'rejection_reason, approved_at, activated_at, '\n"
        "                    'paused_at, retired_at, updated_at) '\n"
        "                    'ON TABLE public.portfolio_allocation_versions TO %I',\n"
        "                    target_role\n"
        "                );\n"
        "            END IF;\n"
        "        END;\n        $$ LANGUAGE plpgsql;",
    )
)


def upgrade() -> None:
    """Create Phase 11 lifecycle, rebalance proposal, OMS link, health tables & triggers."""
    op.create_table(
        "portfolio_allocation_versions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("version_number", sa.Integer(), nullable=False),
        sa.Column("version_label", sa.String(length=64), nullable=False),
        sa.Column("strategy_evaluation_id", sa.Uuid(), nullable=True),
        sa.Column("construction_run_id", sa.Uuid(), nullable=True),
        sa.Column("strategy_version_id", sa.Uuid(), nullable=True),
        sa.Column("lifecycle_status", sa.String(length=24), nullable=False, server_default="DRAFT"),
        sa.Column("is_locked", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("is_live_deployment", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("cash_reserve_pct", _MONEY_NUMERIC, nullable=False),
        sa.Column("max_gross_exposure_pct", _MONEY_NUMERIC, nullable=False),
        sa.Column("target_gross_exposure_pct", _MONEY_NUMERIC, nullable=False),
        sa.Column("spec_hash_sha256", sa.String(length=64), nullable=False),
        sa.Column("target_allocations_json", _JSON_TYPE, nullable=False),
        sa.Column("source_summary_json", _JSON_TYPE, nullable=False),
        sa.Column("created_by", sa.String(length=128), nullable=False),
        sa.Column("reviewed_by", sa.String(length=128), nullable=True),
        sa.Column("reviewer_role", sa.String(length=64), nullable=True),
        sa.Column("review_notes", sa.String(length=500), nullable=True),
        sa.Column("rejection_reason", sa.String(length=500), nullable=True),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("activated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("paused_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("retired_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "version_number >= 1",
            name=op.f("ck_portfolio_allocation_versions_pav11_version_positive"),
        ),
        sa.CheckConstraint(
            "cash_reserve_pct >= 0 AND cash_reserve_pct < 1",
            name=op.f("ck_portfolio_allocation_versions_pav11_cash_reserve_range"),
        ),
        sa.CheckConstraint(
            "max_gross_exposure_pct > 0 AND max_gross_exposure_pct <= 1",
            name=op.f("ck_portfolio_allocation_versions_pav11_max_gross_range"),
        ),
        sa.CheckConstraint(
            "target_gross_exposure_pct >= 0 "
            "AND target_gross_exposure_pct <= max_gross_exposure_pct",
            name=op.f("ck_portfolio_allocation_versions_pav11_target_gross_range"),
        ),
        sa.CheckConstraint(
            "is_live_deployment IS FALSE",
            name=op.f("ck_portfolio_allocation_versions_pav11_paper_only"),
        ),
        sa.CheckConstraint(
            "lifecycle_status IN ('DRAFT', 'UNDER_REVIEW', 'APPROVED', 'ACTIVE_PAPER', "
            "'PAUSED', 'RETIRED', 'REJECTED')",
            name=op.f("ck_portfolio_allocation_versions_pav11_status_valid"),
        ),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["portfolio_accounts.id"],
            name=op.f("fk_portfolio_allocation_versions_account_id_portfolio_accounts"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["strategy_evaluation_id"],
            ["strategy_evaluation_reports.id"],
            name=op.f(
                "fk_portfolio_allocation_versions_strategy_evaluation_id_"
                "strategy_evaluation_reports"
            ),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["construction_run_id"],
            ["portfolio_construction_runs.id"],
            name=op.f(
                "fk_portfolio_allocation_versions_construction_run_id_portfolio_construction_runs"
            ),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["strategy_version_id"],
            ["strategy_versions.id"],
            name=op.f("fk_portfolio_allocation_versions_strategy_version_id_strategy_versions"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_portfolio_allocation_versions")),
        sa.UniqueConstraint("account_id", "version_number", name="uq_pav11_account_version"),
        sa.UniqueConstraint(
            "idempotency_key", name=op.f("uq_portfolio_allocation_versions_idempotency_key")
        ),
    )
    op.create_index(
        "uq_pav11_single_active_per_account",
        "portfolio_allocation_versions",
        ["account_id"],
        unique=True,
        sqlite_where=sa.text("lifecycle_status = 'ACTIVE_PAPER'"),
        postgresql_where=sa.text("lifecycle_status = 'ACTIVE_PAPER'"),
    )
    op.create_index(
        "ix_pav11_account_created",
        "portfolio_allocation_versions",
        ["account_id", "created_at"],
        unique=False,
    )

    op.create_table(
        "portfolio_rebalance_proposals",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("allocation_version_id", sa.Uuid(), nullable=False),
        sa.Column("proposal_name", sa.String(length=128), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False, server_default="PROPOSED"),
        sa.Column("as_of_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("rebalance_threshold_pct", _MONEY_NUMERIC, nullable=False),
        sa.Column("min_trade_value", _MONEY_NUMERIC, nullable=False),
        sa.Column("slippage_bps", _MONEY_NUMERIC, nullable=False),
        sa.Column("fee_schedule_code", sa.String(length=64), nullable=True),
        sa.Column("total_equity", _MONEY_NUMERIC, nullable=False),
        sa.Column("available_cash", _MONEY_NUMERIC, nullable=False),
        sa.Column("reserved_cash", _MONEY_NUMERIC, nullable=False),
        sa.Column("max_abs_drift_pct", _MONEY_NUMERIC, nullable=False),
        sa.Column("estimated_turnover_pct", _MONEY_NUMERIC, nullable=False),
        sa.Column("estimated_total_fees", _MONEY_NUMERIC, nullable=False),
        sa.Column("estimated_slippage_cost", _MONEY_NUMERIC, nullable=False),
        sa.Column("proposed_orders_json", _JSON_TYPE, nullable=False),
        sa.Column("rejected_orders_json", _JSON_TYPE, nullable=False),
        sa.Column("exposure_before_json", _JSON_TYPE, nullable=False),
        sa.Column("exposure_after_json", _JSON_TYPE, nullable=False),
        sa.Column("risk_check_summary_json", _JSON_TYPE, nullable=False),
        sa.Column("created_by", sa.String(length=128), nullable=False),
        sa.Column("approved_by", sa.String(length=128), nullable=True),
        sa.Column("reviewer_role", sa.String(length=64), nullable=True),
        sa.Column("approval_notes", sa.String(length=500), nullable=True),
        sa.Column("rejection_reason", sa.String(length=500), nullable=True),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("executed_by", sa.String(length=128), nullable=True),
        sa.Column("executed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("execution_summary_json", _JSON_TYPE, nullable=True),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "status IN ('PROPOSED', 'APPROVED', 'EXECUTING', 'EXECUTED', "
            "'PARTIALLY_EXECUTED', 'FAILED', 'REJECTED', 'CANCELLED')",
            name=op.f("ck_portfolio_rebalance_proposals_prp11_status_valid"),
        ),
        sa.CheckConstraint(
            "rebalance_threshold_pct >= 0 AND rebalance_threshold_pct <= 1",
            name=op.f("ck_portfolio_rebalance_proposals_prp11_threshold_range"),
        ),
        sa.CheckConstraint(
            "min_trade_value >= 0",
            name=op.f("ck_portfolio_rebalance_proposals_prp11_min_trade_non_neg"),
        ),
        sa.CheckConstraint(
            "slippage_bps >= 0 AND slippage_bps <= 500",
            name=op.f("ck_portfolio_rebalance_proposals_prp11_slippage_range"),
        ),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["portfolio_accounts.id"],
            name=op.f("fk_portfolio_rebalance_proposals_account_id_portfolio_accounts"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["allocation_version_id"],
            ["portfolio_allocation_versions.id"],
            name=op.f(
                "fk_portfolio_rebalance_proposals_allocation_version_id_"
                "portfolio_allocation_versions"
            ),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_portfolio_rebalance_proposals")),
        sa.UniqueConstraint(
            "idempotency_key", name=op.f("uq_portfolio_rebalance_proposals_idempotency_key")
        ),
    )
    op.create_index(
        "ix_prp11_account_created",
        "portfolio_rebalance_proposals",
        ["account_id", "created_at"],
        unique=False,
    )

    op.create_table(
        "portfolio_rebalance_order_links",
        sa.Column(
            "id",
            sa.BigInteger().with_variant(sa.Integer(), "sqlite"),
            autoincrement=True,
            nullable=False,
        ),
        sa.Column("proposal_id", sa.Uuid(), nullable=False),
        sa.Column("order_id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("instrument_id", sa.Uuid(), nullable=False),
        sa.Column("strategy_id", sa.String(length=64), nullable=False),
        sa.Column("side", sa.String(length=8), nullable=False),
        sa.Column("requested_quantity", _MONEY_NUMERIC, nullable=False),
        sa.Column("reference_price", _MONEY_NUMERIC, nullable=False),
        sa.Column("child_idempotency_key", sa.String(length=160), nullable=False),
        sa.Column("oms_status_at_submit", sa.String(length=24), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "requested_quantity > 0",
            name=op.f("ck_portfolio_rebalance_order_links_prol11_qty_positive"),
        ),
        sa.CheckConstraint(
            "side IN ('BUY', 'SELL')",
            name=op.f("ck_portfolio_rebalance_order_links_prol11_side_valid"),
        ),
        sa.ForeignKeyConstraint(
            ["proposal_id"],
            ["portfolio_rebalance_proposals.id"],
            name=op.f(
                "fk_portfolio_rebalance_order_links_proposal_id_portfolio_rebalance_proposals"
            ),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["order_id"],
            ["orders.id"],
            name=op.f("fk_portfolio_rebalance_order_links_order_id_orders"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["portfolio_accounts.id"],
            name=op.f("fk_portfolio_rebalance_order_links_account_id_portfolio_accounts"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["instrument_id"],
            ["instruments.id"],
            name=op.f("fk_portfolio_rebalance_order_links_instrument_id_instruments"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_portfolio_rebalance_order_links")),
        sa.UniqueConstraint(
            "child_idempotency_key",
            name=op.f("uq_portfolio_rebalance_order_links_child_idempotency_key"),
        ),
    )
    op.create_index(
        "ix_prol11_proposal", "portfolio_rebalance_order_links", ["proposal_id"], unique=False
    )

    op.create_table(
        "portfolio_allocation_audit_events",
        sa.Column(
            "id",
            sa.BigInteger().with_variant(sa.Integer(), "sqlite"),
            autoincrement=True,
            nullable=False,
        ),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("allocation_version_id", sa.Uuid(), nullable=True),
        sa.Column("proposal_id", sa.Uuid(), nullable=True),
        sa.Column("event_type", sa.String(length=48), nullable=False),
        sa.Column("from_state", sa.String(length=24), nullable=True),
        sa.Column("to_state", sa.String(length=24), nullable=True),
        sa.Column("actor", sa.String(length=128), nullable=False),
        sa.Column("actor_role", sa.String(length=64), nullable=False),
        sa.Column("request_id", sa.String(length=64), nullable=False),
        sa.Column("reason", sa.String(length=500), nullable=False),
        sa.Column("details_json", _JSON_TYPE, nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["portfolio_accounts.id"],
            name=op.f("fk_portfolio_allocation_audit_events_account_id_portfolio_accounts"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["allocation_version_id"],
            ["portfolio_allocation_versions.id"],
            name=op.f(
                "fk_portfolio_allocation_audit_events_allocation_version_id_"
                "portfolio_allocation_versions"
            ),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["proposal_id"],
            ["portfolio_rebalance_proposals.id"],
            name=op.f(
                "fk_portfolio_allocation_audit_events_proposal_id_portfolio_rebalance_proposals"
            ),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_portfolio_allocation_audit_events")),
    )
    op.create_index(
        "ix_paae11_account_occurred",
        "portfolio_allocation_audit_events",
        ["account_id", "occurred_at"],
        unique=False,
    )
    op.create_index(
        "ix_paae11_version_occurred",
        "portfolio_allocation_audit_events",
        ["allocation_version_id", "occurred_at"],
        unique=False,
    )

    op.create_table(
        "portfolio_health_checks",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("allocation_version_id", sa.Uuid(), nullable=True),
        sa.Column("overall_status", sa.String(length=24), nullable=False),
        sa.Column("blocks_new_orders", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("strategy_health_json", _JSON_TYPE, nullable=False),
        sa.Column("portfolio_metrics_json", _JSON_TYPE, nullable=False),
        sa.Column("breaches_json", _JSON_TYPE, nullable=False),
        sa.Column("reconciliation_summary_json", _JSON_TYPE, nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=True),
        sa.Column("evaluated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "overall_status IN ('HEALTHY', 'WARNING', 'CRITICAL_BREACH', 'UNAVAILABLE')",
            name=op.f("ck_portfolio_health_checks_phc11_status_valid"),
        ),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["portfolio_accounts.id"],
            name=op.f("fk_portfolio_health_checks_account_id_portfolio_accounts"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["allocation_version_id"],
            ["portfolio_allocation_versions.id"],
            name=op.f(
                "fk_portfolio_health_checks_allocation_version_id_portfolio_allocation_versions"
            ),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_portfolio_health_checks")),
        sa.UniqueConstraint(
            "idempotency_key", name=op.f("uq_portfolio_health_checks_idempotency_key")
        ),
    )
    op.create_index(
        "ix_phc11_account_evaluated",
        "portfolio_health_checks",
        ["account_id", "evaluated_at"],
        unique=False,
    )

    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        for tbl in (
            "portfolio_allocation_audit_events",
            "portfolio_rebalance_order_links",
            "portfolio_health_checks",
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

        op.execute(
            """
            CREATE OR REPLACE FUNCTION public.prevent_phase11_locked_alloc_mutation()
            RETURNS trigger
            SET search_path = pg_catalog
            AS $$
            BEGIN
                IF OLD.is_locked IS TRUE THEN
                    IF NEW.account_id IS DISTINCT FROM OLD.account_id
                        OR NEW.version_number IS DISTINCT FROM OLD.version_number
                        OR NEW.version_label IS DISTINCT FROM OLD.version_label
                        OR NEW.strategy_evaluation_id IS DISTINCT FROM OLD.strategy_evaluation_id
                        OR NEW.construction_run_id IS DISTINCT FROM OLD.construction_run_id
                        OR NEW.strategy_version_id IS DISTINCT FROM OLD.strategy_version_id
                        OR NEW.is_live_deployment IS DISTINCT FROM OLD.is_live_deployment
                        OR NEW.cash_reserve_pct IS DISTINCT FROM OLD.cash_reserve_pct
                        OR NEW.max_gross_exposure_pct IS DISTINCT FROM OLD.max_gross_exposure_pct
                        OR NEW.target_gross_exposure_pct
                            IS DISTINCT FROM OLD.target_gross_exposure_pct
                        OR NEW.spec_hash_sha256 IS DISTINCT FROM OLD.spec_hash_sha256
                        OR NEW.target_allocations_json::text
                            IS DISTINCT FROM OLD.target_allocations_json::text
                        OR NEW.source_summary_json::text
                            IS DISTINCT FROM OLD.source_summary_json::text
                        OR NEW.created_by IS DISTINCT FROM OLD.created_by
                    THEN
                        RAISE EXCEPTION
                            'Locked Phase 11 allocation version (%) target spec is immutable.',
                            OLD.id
                            USING ERRCODE = 'check_violation';
                    END IF;
                END IF;
                RETURN NEW;
            END;
            $$ LANGUAGE plpgsql;
            """
        )
        op.execute(
            """
            CREATE TRIGGER trg_pav11_locked_update
            BEFORE UPDATE ON portfolio_allocation_versions
            FOR EACH ROW
            EXECUTE FUNCTION public.prevent_phase11_locked_alloc_mutation();
            """
        )
        op.execute(
            """
            CREATE TRIGGER trg_pav11_no_delete
            BEFORE DELETE ON portfolio_allocation_versions
            FOR EACH ROW
            EXECUTE FUNCTION public.prevent_phase3_audit_mutation();
            """
        )
        op.execute(
            """
            CREATE TRIGGER trg_pav11_no_truncate
            BEFORE TRUNCATE ON portfolio_allocation_versions
            FOR EACH STATEMENT
            EXECUTE FUNCTION public.prevent_phase3_audit_truncate();
            """
        )
        op.execute("REVOKE DELETE, TRUNCATE ON TABLE portfolio_allocation_versions FROM PUBLIC;")
        op.execute(
            """
            CREATE TRIGGER trg_prp11_no_delete
            BEFORE DELETE ON portfolio_rebalance_proposals
            FOR EACH ROW
            EXECUTE FUNCTION public.prevent_phase3_audit_mutation();
            """
        )
        op.execute(
            """
            CREATE TRIGGER trg_prp11_no_truncate
            BEFORE TRUNCATE ON portfolio_rebalance_proposals
            FOR EACH STATEMENT
            EXECUTE FUNCTION public.prevent_phase3_audit_truncate();
            """
        )
        op.execute("REVOKE DELETE, TRUNCATE ON TABLE portfolio_rebalance_proposals FROM PUBLIC;")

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


def downgrade() -> None:
    """Revert Phase 11 schema while restoring Phase 10 ACL function."""
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute("DROP TRIGGER IF EXISTS trg_prp11_no_truncate ON portfolio_rebalance_proposals;")
        op.execute("DROP TRIGGER IF EXISTS trg_prp11_no_delete ON portfolio_rebalance_proposals;")
        op.execute("DROP TRIGGER IF EXISTS trg_pav11_no_truncate ON portfolio_allocation_versions;")
        op.execute("DROP TRIGGER IF EXISTS trg_pav11_no_delete ON portfolio_allocation_versions;")
        op.execute(
            "DROP TRIGGER IF EXISTS trg_pav11_locked_update ON portfolio_allocation_versions;"
        )
        op.execute("DROP FUNCTION IF EXISTS public.prevent_phase11_locked_alloc_mutation();")
        for tbl in (
            "portfolio_health_checks",
            "portfolio_rebalance_order_links",
            "portfolio_allocation_audit_events",
        ):
            op.execute(f"DROP TRIGGER IF EXISTS trg_{tbl}_no_truncate ON {tbl};")
            op.execute(f"DROP TRIGGER IF EXISTS trg_{tbl}_immutable ON {tbl};")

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

    op.drop_index("ix_phc11_account_evaluated", table_name="portfolio_health_checks")
    op.drop_table("portfolio_health_checks")

    op.drop_index("ix_paae11_version_occurred", table_name="portfolio_allocation_audit_events")
    op.drop_index("ix_paae11_account_occurred", table_name="portfolio_allocation_audit_events")
    op.drop_table("portfolio_allocation_audit_events")

    op.drop_index("ix_prol11_proposal", table_name="portfolio_rebalance_order_links")
    op.drop_table("portfolio_rebalance_order_links")

    op.drop_index("ix_prp11_account_created", table_name="portfolio_rebalance_proposals")
    op.drop_table("portfolio_rebalance_proposals")

    op.drop_index("ix_pav11_account_created", table_name="portfolio_allocation_versions")
    op.drop_index("uq_pav11_single_active_per_account", table_name="portfolio_allocation_versions")
    op.drop_table("portfolio_allocation_versions")
