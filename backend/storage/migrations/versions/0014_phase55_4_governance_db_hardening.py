"""Phase 5.5.4 database-level governance immutability, state machine, and kill-switch hardening.

Revision ID: 0014_phase55_4_db_hardening
Revises: 0013_phase55_1_validation
Create Date: 2026-12-25 13:00:00+00:00
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

revision: str = "0014_phase55_4_db_hardening"
down_revision: str | Sequence[str] | None = "0013_phase55_1_validation"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_IMMUTABLE_GOVERNANCE_TABLES: tuple[str, ...] = (
    "strategy_versions",
    "strategy_promotions",
    "validation_runs",
    "paper_deployment_snapshots",
)


def upgrade() -> None:
    """Add kill_switch_enabled, snapshot idempotency hash, and DB-level governance triggers."""
    with op.batch_alter_table("risk_policies") as batch_op:
        batch_op.add_column(
            sa.Column(
                "kill_switch_enabled",
                sa.Boolean(),
                nullable=False,
                server_default=sa.text("false"),
            )
        )

    with op.batch_alter_table("paper_deployment_snapshots") as batch_op:
        batch_op.add_column(
            sa.Column("idempotency_request_hash", sa.String(length=64), nullable=True)
        )

    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute(
            """
            CREATE OR REPLACE FUNCTION prevent_governance_delete_or_truncate()
            RETURNS trigger AS $$
            BEGIN
                RAISE EXCEPTION 'Governance record deletion/truncation on (%) is forbidden.',
                    TG_TABLE_NAME
                    USING ERRCODE = 'check_violation';
            END;
            $$ LANGUAGE plpgsql;
            """
        )
        op.execute(
            """
            CREATE OR REPLACE FUNCTION guard_strategy_version_update()
            RETURNS trigger AS $$
            BEGIN
                IF OLD.strategy_id IS DISTINCT FROM NEW.strategy_id
                    OR OLD.version_number IS DISTINCT FROM NEW.version_number
                    OR OLD.version_tag IS DISTINCT FROM NEW.version_tag
                    OR OLD.config_hash_sha256 IS DISTINCT FROM NEW.config_hash_sha256
                    OR OLD.strategy_source_ref IS DISTINCT FROM NEW.strategy_source_ref
                    OR OLD.strategy_code_version IS DISTINCT FROM NEW.strategy_code_version
                    OR OLD.parameters_json IS DISTINCT FROM NEW.parameters_json
                    OR OLD.instrument_universe_json IS DISTINCT FROM NEW.instrument_universe_json
                    OR OLD.market_region IS DISTINCT FROM NEW.market_region
                    OR OLD.timeframe IS DISTINCT FROM NEW.timeframe
                    OR OLD.indicator_config_json IS DISTINCT FROM NEW.indicator_config_json
                    OR OLD.entry_rules IS DISTINCT FROM NEW.entry_rules
                    OR OLD.exit_rules IS DISTINCT FROM NEW.exit_rules
                    OR OLD.position_sizing_rule IS DISTINCT FROM NEW.position_sizing_rule
                    OR OLD.risk_constraints_rule IS DISTINCT FROM NEW.risk_constraints_rule
                    OR OLD.risk_config_json IS DISTINCT FROM NEW.risk_config_json
                    OR OLD.backtest_run_id IS DISTINCT FROM NEW.backtest_run_id
                    OR OLD.walk_forward_experiment_id IS DISTINCT FROM (
                        NEW.walk_forward_experiment_id
                    )
                    OR OLD.monte_carlo_experiment_id IS DISTINCT FROM (
                        NEW.monte_carlo_experiment_id
                    )
                    OR OLD.bootstrap_experiment_id IS DISTINCT FROM NEW.bootstrap_experiment_id
                    OR OLD.overfitting_experiment_id IS DISTINCT FROM NEW.overfitting_experiment_id
                    OR OLD.sensitivity_experiment_id IS DISTINCT FROM NEW.sensitivity_experiment_id
                    OR OLD.dataset_id IS DISTINCT FROM NEW.dataset_id
                    OR OLD.dataset_version IS DISTINCT FROM NEW.dataset_version
                    OR OLD.dataset_checksum_sha256 IS DISTINCT FROM NEW.dataset_checksum_sha256
                    OR OLD.data_provenance_json IS DISTINCT FROM NEW.data_provenance_json
                    OR OLD.calendar_code IS DISTINCT FROM NEW.calendar_code
                    OR OLD.calendar_verification_status IS DISTINCT FROM (
                        NEW.calendar_verification_status
                    )
                    OR OLD.calendar_provenance_json IS DISTINCT FROM NEW.calendar_provenance_json
                    OR OLD.fee_schedule_code IS DISTINCT FROM NEW.fee_schedule_code
                    OR OLD.fee_assumptions_json IS DISTINCT FROM NEW.fee_assumptions_json
                    OR OLD.slippage_bps IS DISTINCT FROM NEW.slippage_bps
                    OR OLD.execution_assumptions_json IS DISTINCT FROM (
                        NEW.execution_assumptions_json
                    )
                    OR OLD.created_by IS DISTINCT FROM NEW.created_by
                    OR OLD.created_at IS DISTINCT FROM NEW.created_at
                    OR (OLD.is_locked IS TRUE AND NEW.is_locked IS FALSE)
                THEN
                    RAISE EXCEPTION 'StrategyVersion configuration (%) is immutable.',
                        TG_TABLE_NAME
                        USING ERRCODE = 'check_violation';
                END IF;
                RETURN NEW;
            END;
            $$ LANGUAGE plpgsql;
            """
        )
        op.execute(
            """
            CREATE OR REPLACE FUNCTION guard_validation_run_update()
            RETURNS trigger AS $$
            BEGIN
                IF OLD.validation_status IN ('PASSED', 'FAILED', 'INVALIDATED') THEN
                    IF OLD.strategy_version_id IS DISTINCT FROM NEW.strategy_version_id
                        OR OLD.strategy_id IS DISTINCT FROM NEW.strategy_id
                        OR OLD.version_number IS DISTINCT FROM NEW.version_number
                        OR OLD.config_hash_sha256 IS DISTINCT FROM NEW.config_hash_sha256
                        OR OLD.backtest_run_id IS DISTINCT FROM NEW.backtest_run_id
                        OR OLD.dataset_id IS DISTINCT FROM NEW.dataset_id
                        OR OLD.dataset_checksum_sha256 IS DISTINCT FROM NEW.dataset_checksum_sha256
                        OR OLD.quant_engine_version IS DISTINCT FROM NEW.quant_engine_version
                        OR OLD.reference_validation_version IS DISTINCT FROM (
                            NEW.reference_validation_version
                        )
                        OR OLD.test_suite_id IS DISTINCT FROM NEW.test_suite_id
                        OR OLD.tolerance_profile_json IS DISTINCT FROM NEW.tolerance_profile_json
                        OR OLD.failed_check_count IS DISTINCT FROM NEW.failed_check_count
                        OR OLD.total_check_count IS DISTINCT FROM NEW.total_check_count
                        OR OLD.results_summary_json IS DISTINCT FROM NEW.results_summary_json
                        OR OLD.validated_by IS DISTINCT FROM NEW.validated_by
                        OR OLD.validation_timestamp IS DISTINCT FROM NEW.validation_timestamp
                        OR OLD.created_at IS DISTINCT FROM NEW.created_at
                    THEN
                        RAISE EXCEPTION 'Finalized ValidationRun evidence (%) is immutable.',
                            TG_TABLE_NAME
                            USING ERRCODE = 'check_violation';
                    END IF;
                    IF NEW.validation_status IS DISTINCT FROM OLD.validation_status
                        AND NOT (
                            OLD.validation_status = 'PASSED'
                            AND NEW.validation_status = 'INVALIDATED'
                        )
                    THEN
                        RAISE EXCEPTION 'Forbidden validation_runs transition: % -> %.',
                            OLD.validation_status, NEW.validation_status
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
            CREATE OR REPLACE FUNCTION guard_paper_snapshot_update()
            RETURNS trigger AS $$
            BEGIN
                IF OLD.snapshot_version IS DISTINCT FROM NEW.snapshot_version
                    OR OLD.strategy_version_id IS DISTINCT FROM NEW.strategy_version_id
                    OR OLD.promotion_id IS DISTINCT FROM NEW.promotion_id
                    OR OLD.account_id IS DISTINCT FROM NEW.account_id
                    OR OLD.instrument_id IS DISTINCT FROM NEW.instrument_id
                    OR OLD.instrument_universe_json IS DISTINCT FROM NEW.instrument_universe_json
                    OR OLD.parameters_json IS DISTINCT FROM NEW.parameters_json
                    OR OLD.risk_config_json IS DISTINCT FROM NEW.risk_config_json
                    OR OLD.starting_paper_capital IS DISTINCT FROM NEW.starting_paper_capital
                    OR OLD.calendar_code IS DISTINCT FROM NEW.calendar_code
                    OR OLD.calendar_verification_status IS DISTINCT FROM (
                        NEW.calendar_verification_status
                    )
                    OR OLD.fee_schedule_code IS DISTINCT FROM NEW.fee_schedule_code
                    OR OLD.execution_assumptions_json IS DISTINCT FROM (
                        NEW.execution_assumptions_json
                    )
                    OR OLD.dataset_id IS DISTINCT FROM NEW.dataset_id
                    OR OLD.dataset_version IS DISTINCT FROM NEW.dataset_version
                    OR OLD.dataset_checksum_sha256 IS DISTINCT FROM NEW.dataset_checksum_sha256
                    OR OLD.session_config_json IS DISTINCT FROM NEW.session_config_json
                    OR OLD.snapshot_checksum_sha256 IS DISTINCT FROM NEW.snapshot_checksum_sha256
                    OR OLD.approved_by IS DISTINCT FROM NEW.approved_by
                    OR OLD.approved_at IS DISTINCT FROM NEW.approved_at
                    OR OLD.idempotency_request_hash IS DISTINCT FROM NEW.idempotency_request_hash
                    OR OLD.created_at IS DISTINCT FROM NEW.created_at
                    OR (
                        OLD.paper_session_id IS NOT NULL
                        AND NEW.paper_session_id IS DISTINCT FROM OLD.paper_session_id
                    )
                THEN
                    RAISE EXCEPTION 'PaperDeploymentSnapshot (%) configuration is immutable.',
                        TG_TABLE_NAME
                        USING ERRCODE = 'check_violation';
                END IF;
                RETURN NEW;
            END;
            $$ LANGUAGE plpgsql;
            """
        )
        op.execute(
            """
            CREATE OR REPLACE FUNCTION guard_strategy_promotion_state_transition()
            RETURNS trigger AS $$
            BEGIN
                IF NEW.current_state IS DISTINCT FROM OLD.current_state THEN
                    IF NOT (
                        (OLD.current_state = 'DRAFT' AND NEW.current_state IN (
                            'RESEARCH_VALIDATION_PENDING', 'PAPER_REJECTED', 'PAPER_ARCHIVED'
                        ))
                        OR (OLD.current_state = 'RESEARCH_VALIDATION_PENDING'
                            AND NEW.current_state IN (
                                'ELIGIBLE_FOR_REVIEW', 'RESEARCH_REJECTED'
                            ))
                        OR (OLD.current_state = 'RESEARCH_REJECTED' AND NEW.current_state IN (
                            'RESEARCH_VALIDATION_PENDING', 'PAPER_ARCHIVED'
                        ))
                        OR (OLD.current_state = 'ELIGIBLE_FOR_REVIEW' AND NEW.current_state IN (
                            'APPROVED_FOR_PAPER', 'PAPER_REJECTED', 'RESEARCH_VALIDATION_PENDING'
                        ))
                        OR (OLD.current_state = 'APPROVED_FOR_PAPER' AND NEW.current_state IN (
                            'PAPER_ACTIVE', 'PAPER_PAUSED', 'PAPER_REJECTED', 'PAPER_ARCHIVED'
                        ))
                        OR (OLD.current_state = 'PAPER_ACTIVE' AND NEW.current_state IN (
                            'PAPER_PAUSED', 'PAPER_ARCHIVED'
                        ))
                        OR (OLD.current_state = 'PAPER_PAUSED' AND NEW.current_state IN (
                            'PAPER_ACTIVE', 'APPROVED_FOR_PAPER', 'PAPER_REJECTED',
                            'PAPER_ARCHIVED'
                        ))
                        OR (OLD.current_state = 'PAPER_REJECTED' AND NEW.current_state IN (
                            'PAPER_ARCHIVED'
                        ))
                        OR (OLD.current_state = 'PAPER_ARCHIVED' AND NEW.current_state IN (
                            'RESEARCH_VALIDATION_PENDING'
                        ))
                    ) THEN
                        RAISE EXCEPTION 'Forbidden promotion state transition: % -> %.',
                            OLD.current_state, NEW.current_state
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
            CREATE TRIGGER trg_strategy_versions_immutable_update
            BEFORE UPDATE ON strategy_versions
            FOR EACH ROW EXECUTE FUNCTION guard_strategy_version_update();
            """
        )
        op.execute(
            """
            CREATE TRIGGER trg_validation_runs_immutable_update
            BEFORE UPDATE ON validation_runs
            FOR EACH ROW EXECUTE FUNCTION guard_validation_run_update();
            """
        )
        op.execute(
            """
            CREATE TRIGGER trg_paper_snapshots_immutable_update
            BEFORE UPDATE ON paper_deployment_snapshots
            FOR EACH ROW EXECUTE FUNCTION guard_paper_snapshot_update();
            """
        )
        op.execute(
            """
            CREATE TRIGGER trg_strategy_promotions_state_machine
            BEFORE UPDATE ON strategy_promotions
            FOR EACH ROW EXECUTE FUNCTION guard_strategy_promotion_state_transition();
            """
        )

        for tbl in _IMMUTABLE_GOVERNANCE_TABLES:
            op.execute(
                f"""
                CREATE TRIGGER trg_{tbl}_no_delete
                BEFORE DELETE ON {tbl}
                FOR EACH ROW EXECUTE FUNCTION prevent_governance_delete_or_truncate();
                """
            )
            op.execute(
                f"""
                CREATE TRIGGER trg_{tbl}_no_truncate
                BEFORE TRUNCATE ON {tbl}
                FOR EACH STATEMENT EXECUTE FUNCTION prevent_governance_delete_or_truncate();
                """
            )
            op.execute(f"REVOKE DELETE, TRUNCATE ON TABLE {tbl} FROM PUBLIC;")


def downgrade() -> None:
    """Remove Phase 5.5.4 triggers, functions, and added columns cleanly."""
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        for tbl in _IMMUTABLE_GOVERNANCE_TABLES:
            op.execute(f"DROP TRIGGER IF EXISTS trg_{tbl}_no_truncate ON {tbl};")
            op.execute(f"DROP TRIGGER IF EXISTS trg_{tbl}_no_delete ON {tbl};")
        op.execute(
            "DROP TRIGGER IF EXISTS trg_strategy_promotions_state_machine ON strategy_promotions;"
        )
        op.execute(
            "DROP TRIGGER IF EXISTS trg_paper_snapshots_immutable_update "
            "ON paper_deployment_snapshots;"
        )
        op.execute(
            "DROP TRIGGER IF EXISTS trg_validation_runs_immutable_update ON validation_runs;"
        )
        op.execute(
            "DROP TRIGGER IF EXISTS trg_strategy_versions_immutable_update ON strategy_versions;"
        )
        op.execute("DROP FUNCTION IF EXISTS guard_strategy_promotion_state_transition();")
        op.execute("DROP FUNCTION IF EXISTS guard_paper_snapshot_update();")
        op.execute("DROP FUNCTION IF EXISTS guard_validation_run_update();")
        op.execute("DROP FUNCTION IF EXISTS guard_strategy_version_update();")
        op.execute("DROP FUNCTION IF EXISTS prevent_governance_delete_or_truncate();")

    with op.batch_alter_table("paper_deployment_snapshots") as batch_op:
        batch_op.drop_column("idempotency_request_hash")

    with op.batch_alter_table("risk_policies") as batch_op:
        batch_op.drop_column("kill_switch_enabled")
