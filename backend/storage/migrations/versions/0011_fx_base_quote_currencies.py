"""Add explicit base_currency and quote_currency columns for FX pair direction safety.

Revision ID: 0011_fx_base_quote_currencies
Revises: 0010_phase5_quant_research
Create Date: 2026-12-24 19:15:00+00:00
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

revision: str = "0011_fx_base_quote_currencies"
down_revision: str | Sequence[str] | None = "0010_phase5_quant_research"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add nullable base/quote currency metadata; legacy FX rows stay NULL (fail-closed)."""
    with op.batch_alter_table("instruments", schema=None) as batch_op:
        batch_op.add_column(sa.Column("base_currency", sa.String(length=3), nullable=True))
        batch_op.add_column(sa.Column("quote_currency", sa.String(length=3), nullable=True))
        batch_op.create_check_constraint(
            op.f("ck_instruments_fx_distinct_currencies"),
            "base_currency IS NULL OR quote_currency IS NULL OR base_currency <> quote_currency",
        )


def downgrade() -> None:
    """Remove FX base/quote metadata columns cleanly."""
    with op.batch_alter_table("instruments", schema=None) as batch_op:
        batch_op.drop_constraint(
            op.f("ck_instruments_fx_distinct_currencies"),
            type_="check",
        )
        batch_op.drop_column("quote_currency")
        batch_op.drop_column("base_currency")
