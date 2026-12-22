"""Calendar verification provenance, history table, and safe migration of legacy COMPLETE rows.

Revision ID: 0007_calendar_verification
Revises: 0006_phase2_precision
Create Date: 2026-12-22 14:45:00+00:00
"""

from collections.abc import Sequence
from datetime import UTC, date, datetime
import uuid

from alembic import op
import sqlalchemy as sa

revision: str = "0007_calendar_verification"
down_revision: str | Sequence[str] | None = "0006_phase2_precision"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Replace misleading completeness_status with audited verification_status and provenance."""
    op.add_column(
        "trading_calendars",
        sa.Column(
            "verification_status",
            sa.String(length=24),
            nullable=False,
            server_default="SAMPLE_DEFAULT",
        ),
    )
    op.add_column(
        "trading_calendars",
        sa.Column("source_name", sa.String(length=255), nullable=True),
    )
    op.add_column(
        "trading_calendars",
        sa.Column("source_url", sa.String(length=512), nullable=True),
    )
    op.add_column(
        "trading_calendars",
        sa.Column("document_reference", sa.String(length=255), nullable=True),
    )
    op.add_column(
        "trading_calendars",
        sa.Column("source_document_checksum", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "trading_calendars",
        sa.Column("verification_method", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "trading_calendars",
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "trading_calendars",
        sa.Column("verification_expires_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "trading_calendars",
        sa.Column("imported_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "trading_calendars",
        sa.Column("imported_by", sa.String(length=128), nullable=True),
    )
    op.add_column(
        "trading_calendars",
        sa.Column("verified_by", sa.String(length=128), nullable=True),
    )
    op.add_column(
        "trading_calendars",
        sa.Column("status_change_reason", sa.String(length=500), nullable=True),
    )

    op.create_table(
        "calendar_verification_history",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("calendar_code", sa.String(length=32), nullable=False),
        sa.Column("calendar_version", sa.String(length=32), nullable=False),
        sa.Column("previous_status", sa.String(length=24), nullable=True),
        sa.Column("new_status", sa.String(length=24), nullable=False),
        sa.Column("coverage_start_date", sa.Date(), nullable=True),
        sa.Column("coverage_end_date", sa.Date(), nullable=True),
        sa.Column("source_name", sa.String(length=255), nullable=True),
        sa.Column("source_url", sa.String(length=512), nullable=True),
        sa.Column("document_reference", sa.String(length=255), nullable=True),
        sa.Column("source_document_checksum", sa.String(length=64), nullable=True),
        sa.Column("verification_method", sa.String(length=64), nullable=True),
        sa.Column("actor", sa.String(length=128), nullable=False),
        sa.Column("reason", sa.String(length=500), nullable=False),
        sa.Column("imported_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("verification_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["calendar_code"],
            ["trading_calendars.code"],
            name=op.f("fk_calendar_verification_history_calendar_code_trading_calendars"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_calendar_verification_history")),
    )
    op.create_index(
        "ix_calendar_verification_history_code_recorded",
        "calendar_verification_history",
        ["calendar_code", "recorded_at"],
    )

    bind = op.get_bind()
    now_utc = datetime.now(UTC)

    # Migrate legacy completeness_status rows safely into unverified states and record history.
    existing_rows = bind.execute(
        sa.text(
            "SELECT code, version, completeness_status, coverage_start_date, coverage_end_date "
            "FROM trading_calendars"
        )
    ).fetchall()

    hist_table = sa.table(
        "calendar_verification_history",
        sa.column("id", sa.Uuid()),
        sa.column("calendar_code", sa.String()),
        sa.column("calendar_version", sa.String()),
        sa.column("previous_status", sa.String()),
        sa.column("new_status", sa.String()),
        sa.column("coverage_start_date", sa.Date()),
        sa.column("coverage_end_date", sa.Date()),
        sa.column("source_name", sa.String()),
        sa.column("verification_method", sa.String()),
        sa.column("actor", sa.String()),
        sa.column("reason", sa.String()),
        sa.column("imported_at", sa.DateTime(timezone=True)),
        sa.column("recorded_at", sa.DateTime(timezone=True)),
    )

    cal_table = sa.table(
        "trading_calendars",
        sa.column("code", sa.String()),
        sa.column("verification_status", sa.String()),
        sa.column("source_name", sa.String()),
        sa.column("verification_method", sa.String()),
        sa.column("imported_at", sa.DateTime(timezone=True)),
        sa.column("imported_by", sa.String()),
        sa.column("status_change_reason", sa.String()),
    )

    for row in existing_rows:
        code = str(row.code)
        cal_ver = str(row.version)
        cov_start = (
            date.fromisoformat(row.coverage_start_date)
            if isinstance(row.coverage_start_date, str)
            else row.coverage_start_date
        )
        cov_end = (
            date.fromisoformat(row.coverage_end_date)
            if isinstance(row.coverage_end_date, str)
            else row.coverage_end_date
        )
        old_comp = str(row.completeness_status or "SAMPLE_DEFAULT").upper()
        if old_comp == "COMPLETE":
            new_status = "USER_ATTESTED"
            reason = (
                "Migrated legacy completeness_status='COMPLETE' calendar into "
                "'USER_ATTESTED' pending recorded verification evidence."
            )
            src_name = "Legacy pre-0007 schedule (unverified)"
            method = "LEGACY_MIGRATION"
        else:
            new_status = "SAMPLE_DEFAULT"
            reason = "Migrated legacy bundled sample calendar into 'SAMPLE_DEFAULT'."
            src_name = "Bundled Phase 1 Sample Calendar"
            method = "BUNDLED_SAMPLE"

        bind.execute(
            cal_table.update()
            .where(cal_table.c.code == code)
            .values(
                verification_status=new_status,
                source_name=src_name,
                verification_method=method,
                imported_at=now_utc,
                imported_by="alembic_0007_migration",
                status_change_reason=reason,
            )
        )
        bind.execute(
            hist_table.insert().values(
                id=uuid.uuid4(),
                calendar_code=code,
                calendar_version=cal_ver,
                previous_status=None,
                new_status=new_status,
                coverage_start_date=cov_start,
                coverage_end_date=cov_end,
                source_name=src_name,
                verification_method=method,
                actor="alembic_0007_migration",
                reason=reason,
                imported_at=now_utc,
                recorded_at=now_utc,
            )
        )

    if bind.dialect.name == "postgresql":
        op.drop_constraint(
            "ck_trading_calendars_completeness_status",
            "trading_calendars",
            type_="check",
        )
        op.create_check_constraint(
            "ck_trading_calendars_verification_status",
            "trading_calendars",
            "verification_status IN ('SAMPLE_DEFAULT', 'USER_ATTESTED', 'VERIFIED')",
        )
        op.create_check_constraint(
            "ck_trading_calendars_coverage_dates_order",
            "trading_calendars",
            "coverage_start_date IS NULL OR coverage_end_date IS NULL "
            "OR coverage_start_date <= coverage_end_date",
        )
        op.create_check_constraint(
            "ck_cal_ver_hist_prev_status",
            "calendar_verification_history",
            "previous_status IS NULL OR previous_status IN "
            "('SAMPLE_DEFAULT', 'USER_ATTESTED', 'VERIFIED')",
        )
        op.create_check_constraint(
            "ck_cal_ver_hist_new_status",
            "calendar_verification_history",
            "new_status IN ('SAMPLE_DEFAULT', 'USER_ATTESTED', 'VERIFIED')",
        )
        op.create_check_constraint(
            "ck_cal_ver_hist_coverage_dates_order",
            "calendar_verification_history",
            "coverage_start_date IS NULL OR coverage_end_date IS NULL "
            "OR coverage_start_date <= coverage_end_date",
        )
        op.execute(
            """
            CREATE OR REPLACE FUNCTION prevent_calendar_history_mutation()
            RETURNS TRIGGER AS $$
            BEGIN
                RAISE EXCEPTION
                    'Calendar verification history records (%) are immutable',
                    TG_TABLE_NAME
                    USING ERRCODE = 'check_violation';
            END;
            $$ LANGUAGE plpgsql;
            """
        )
        op.execute(
            """
            CREATE TRIGGER trg_calendar_verification_history_immutable
            BEFORE UPDATE OR DELETE ON calendar_verification_history
            FOR EACH ROW
            EXECUTE FUNCTION prevent_calendar_history_mutation();
            """
        )

    op.drop_column("trading_calendars", "completeness_status")


def downgrade() -> None:
    """Restore legacy completeness_status safely without marking unverified calendars COMPLETE."""
    op.add_column(
        "trading_calendars",
        sa.Column(
            "completeness_status",
            sa.String(length=24),
            nullable=False,
            server_default="SAMPLE_DEFAULT",
        ),
    )

    bind = op.get_bind()
    bind.execute(sa.text("UPDATE trading_calendars SET completeness_status = 'SAMPLE_DEFAULT'"))

    if bind.dialect.name == "postgresql":
        op.execute(
            "DROP TRIGGER IF EXISTS trg_calendar_verification_history_immutable "
            "ON calendar_verification_history;"
        )
        op.execute("DROP FUNCTION IF EXISTS prevent_calendar_history_mutation();")
        op.drop_constraint(
            "ck_cal_ver_hist_coverage_dates_order",
            "calendar_verification_history",
            type_="check",
        )
        op.drop_constraint(
            "ck_cal_ver_hist_new_status",
            "calendar_verification_history",
            type_="check",
        )
        op.drop_constraint(
            "ck_cal_ver_hist_prev_status",
            "calendar_verification_history",
            type_="check",
        )
        op.drop_constraint(
            "ck_trading_calendars_coverage_dates_order",
            "trading_calendars",
            type_="check",
        )
        op.drop_constraint(
            "ck_trading_calendars_verification_status",
            "trading_calendars",
            type_="check",
        )
        op.create_check_constraint(
            "ck_trading_calendars_completeness_status",
            "trading_calendars",
            "completeness_status IN ('COMPLETE', 'SAMPLE_DEFAULT')",
        )

    op.drop_index(
        "ix_calendar_verification_history_code_recorded",
        table_name="calendar_verification_history",
    )
    op.drop_table("calendar_verification_history")

    op.drop_column("trading_calendars", "status_change_reason")
    op.drop_column("trading_calendars", "verified_by")
    op.drop_column("trading_calendars", "imported_by")
    op.drop_column("trading_calendars", "imported_at")
    op.drop_column("trading_calendars", "verification_expires_at")
    op.drop_column("trading_calendars", "verified_at")
    op.drop_column("trading_calendars", "verification_method")
    op.drop_column("trading_calendars", "source_document_checksum")
    op.drop_column("trading_calendars", "document_reference")
    op.drop_column("trading_calendars", "source_url")
    op.drop_column("trading_calendars", "source_name")
    op.drop_column("trading_calendars", "verification_status")
