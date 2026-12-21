"""Phase 1 remediation: calendar coverage/override types and immutable ledger triggers.

Revision ID: 0002_phase1_remediation
Revises: 0001_phase1_core_engine
Create Date: 2026-12-21 22:45:00+00:00
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

revision: str = "0002_phase1_remediation"
down_revision: str | Sequence[str] | None = "0001_phase1_core_engine"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add calendar coverage metadata, override types, and immutable ledger triggers."""
    op.add_column(
        "trading_calendars",
        sa.Column("coverage_start_date", sa.Date(), nullable=True),
    )
    op.add_column(
        "trading_calendars",
        sa.Column("coverage_end_date", sa.Date(), nullable=True),
    )
    op.add_column(
        "trading_calendars",
        sa.Column(
            "completeness_status",
            sa.String(length=24),
            nullable=False,
            server_default="SAMPLE_DEFAULT",
        ),
    )
    op.add_column(
        "calendar_overrides",
        sa.Column(
            "override_type",
            sa.String(length=24),
            nullable=False,
            server_default="HOLIDAY",
        ),
    )

    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.create_check_constraint(
            "ck_trading_calendars_completeness_status",
            "trading_calendars",
            "completeness_status IN ('COMPLETE', 'SAMPLE_DEFAULT')",
        )
        op.create_check_constraint(
            "ck_calendar_overrides_override_type",
            "calendar_overrides",
            "override_type IN ('HOLIDAY', 'EMERGENCY_CLOSURE', 'EARLY_CLOSE', 'SPECIAL_SESSION')",
        )
        op.execute(
            """
            CREATE OR REPLACE FUNCTION prevent_posted_ledger_mutation()
            RETURNS TRIGGER AS $$
            BEGIN
                RAISE EXCEPTION
                    'Posted double-entry ledger records (%) are immutable',
                    TG_TABLE_NAME
                    USING ERRCODE = 'check_violation';
            END;
            $$ LANGUAGE plpgsql;
            """
        )
        op.execute(
            """
            CREATE TRIGGER trg_journal_entries_immutable
            BEFORE UPDATE OR DELETE ON journal_entries
            FOR EACH ROW
            EXECUTE FUNCTION prevent_posted_ledger_mutation();
            """
        )
        op.execute(
            """
            CREATE TRIGGER trg_ledger_postings_immutable
            BEFORE UPDATE OR DELETE ON ledger_postings
            FOR EACH ROW
            EXECUTE FUNCTION prevent_posted_ledger_mutation();
            """
        )


def downgrade() -> None:
    """Revert Phase 1 remediation schema additions without altering core ledger tables."""
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute("DROP TRIGGER IF EXISTS trg_ledger_postings_immutable ON ledger_postings;")
        op.execute("DROP TRIGGER IF EXISTS trg_journal_entries_immutable ON journal_entries;")
        op.execute("DROP FUNCTION IF EXISTS prevent_posted_ledger_mutation();")
        op.drop_constraint(
            "ck_calendar_overrides_override_type",
            "calendar_overrides",
            type_="check",
        )
        op.drop_constraint(
            "ck_trading_calendars_completeness_status",
            "trading_calendars",
            type_="check",
        )

    op.drop_column("calendar_overrides", "override_type")
    op.drop_column("trading_calendars", "completeness_status")
    op.drop_column("trading_calendars", "coverage_end_date")
    op.drop_column("trading_calendars", "coverage_start_date")
