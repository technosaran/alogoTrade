"""Phase 3 remediation: gap_policy, corporate_actions table, and DB-level audit immutability.

Revision ID: 0009_phase3_remediation
Revises: 0008_phase3_paper_trading
Create Date: 2026-12-22 17:00:00+00:00
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

from backend.storage.models.types import MONEY_NUMERIC

revision: str = "0009_phase3_remediation"
down_revision: str | Sequence[str] | None = "0008_phase3_paper_trading"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_IMMUTABLE_AUDIT_TABLES: tuple[str, ...] = (
    "paper_session_events",
    "execution_reconciliation_runs",
    "audit_events",
    "order_state_transitions",
    "corporate_actions",
)


def upgrade() -> None:
    """Add paper session gap_policy, persisted corporate actions, and stronger DB immutability."""
    with op.batch_alter_table("paper_trading_sessions") as batch_op:
        batch_op.add_column(
            sa.Column(
                "gap_policy",
                sa.String(length=32),
                nullable=False,
                server_default="REJECT_INCOMPLETE",
            )
        )
        batch_op.create_check_constraint(
            "paper_session_gap_policy_valid",
            "gap_policy IN ('REJECT_INCOMPLETE', 'ALLOW_GAPS_EXPLICIT')",
        )

    op.create_table(
        "corporate_actions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("instrument_id", sa.Uuid(), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("action_type", sa.String(length=16), nullable=False),
        sa.Column("ex_date", sa.Date(), nullable=False),
        sa.Column("effective_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ratio", MONEY_NUMERIC, nullable=False),
        sa.Column("rounding_mode", sa.String(length=24), nullable=False),
        sa.Column("pre_action_quantity", MONEY_NUMERIC, nullable=False),
        sa.Column("post_action_quantity", MONEY_NUMERIC, nullable=False),
        sa.Column("applied_cash_amount", MONEY_NUMERIC, nullable=False),
        sa.Column("applied_to_position", sa.Boolean(), nullable=False),
        sa.Column("source", sa.String(length=128), nullable=False),
        sa.Column("note", sa.String(length=500), nullable=False),
        sa.Column("is_manual_override", sa.Boolean(), nullable=False),
        sa.Column("verification_status", sa.String(length=32), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "action_type IN ('SPLIT', 'DIVIDEND')",
            name=op.f("ck_corporate_actions_ca_action_type_valid"),
        ),
        sa.CheckConstraint("ratio > 0", name=op.f("ck_corporate_actions_ca_ratio_positive")),
        sa.CheckConstraint(
            "rounding_mode IN ('ROUND_DOWN', 'ROUND_HALF_UP', 'EXACT')",
            name=op.f("ck_corporate_actions_ca_rounding_mode_valid"),
        ),
        sa.CheckConstraint(
            "pre_action_quantity >= 0",
            name=op.f("ck_corporate_actions_ca_pre_qty_non_negative"),
        ),
        sa.CheckConstraint(
            "post_action_quantity >= 0",
            name=op.f("ck_corporate_actions_ca_post_qty_non_negative"),
        ),
        sa.CheckConstraint(
            "applied_cash_amount >= 0",
            name=op.f("ck_corporate_actions_ca_applied_cash_non_negative"),
        ),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["portfolio_accounts.id"],
            name=op.f("fk_corporate_actions_account_id_portfolio_accounts"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["instrument_id"],
            ["instruments.id"],
            name=op.f("fk_corporate_actions_instrument_id_instruments"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_corporate_actions")),
        sa.UniqueConstraint("idempotency_key", name=op.f("uq_corporate_actions_idempotency_key")),
        sa.UniqueConstraint(
            "account_id",
            "instrument_id",
            "action_type",
            "ex_date",
            name="uq_corporate_actions_account_inst_type_date",
        ),
    )
    op.create_index(
        "ix_corporate_actions_account_inst_ts",
        "corporate_actions",
        ["account_id", "instrument_id", "effective_at"],
    )

    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute(
            """
            CREATE OR REPLACE FUNCTION prevent_phase3_audit_truncate()
            RETURNS trigger AS $$
            BEGIN
                RAISE EXCEPTION 'Audit table (%) cannot be truncated.', TG_TABLE_NAME
                    USING ERRCODE = 'check_violation';
            END;
            $$ LANGUAGE plpgsql;
            """
        )
        for tbl in ("audit_events", "order_state_transitions", "corporate_actions"):
            op.execute(
                f"""
                CREATE TRIGGER trg_{tbl}_immutable
                BEFORE UPDATE OR DELETE ON {tbl}
                FOR EACH ROW
                EXECUTE FUNCTION prevent_phase3_audit_mutation();
                """
            )
        for tbl in _IMMUTABLE_AUDIT_TABLES:
            op.execute(
                f"""
                CREATE TRIGGER trg_{tbl}_no_truncate
                BEFORE TRUNCATE ON {tbl}
                FOR EACH STATEMENT
                EXECUTE FUNCTION prevent_phase3_audit_truncate();
                """
            )
            op.execute(f"REVOKE UPDATE, DELETE, TRUNCATE ON TABLE {tbl} FROM PUBLIC;")


def downgrade() -> None:
    """Revert Phase 3 remediation schema additions cleanly."""
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        for tbl in _IMMUTABLE_AUDIT_TABLES:
            op.execute(f"DROP TRIGGER IF EXISTS trg_{tbl}_no_truncate ON {tbl};")
        for tbl in ("corporate_actions", "order_state_transitions", "audit_events"):
            op.execute(f"DROP TRIGGER IF EXISTS trg_{tbl}_immutable ON {tbl};")
        op.execute("DROP FUNCTION IF EXISTS prevent_phase3_audit_truncate();")

    op.drop_index("ix_corporate_actions_account_inst_ts", table_name="corporate_actions")
    op.drop_table("corporate_actions")

    with op.batch_alter_table("paper_trading_sessions") as batch_op:
        batch_op.drop_constraint("paper_session_gap_policy_valid", type_="check")
        batch_op.drop_column("gap_policy")
