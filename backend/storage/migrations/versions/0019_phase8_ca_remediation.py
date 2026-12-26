"""Phase 8 corporate-action accuracy, rights TERP fields, and adjusted dataset provenance.

Revision ID: 0019_phase8_ca_remediation
Revises: 0018_phase8_market_data_infra
Create Date: 2026-12-26 09:30:00+00:00
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "0019_phase8_ca_remediation"
down_revision: str | Sequence[str] | None = "0018_phase8_market_data_infra"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_JSON_TYPE = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    """Add rights TERP fields, chronological CA index, and dataset CA adjustment provenance."""
    with op.batch_alter_table("instrument_corporate_actions") as batch_op:
        batch_op.add_column(
            sa.Column("subscription_price", sa.Numeric(precision=20, scale=8), nullable=True)
        )
        batch_op.add_column(
            sa.Column("rights_existing_shares", sa.Numeric(precision=20, scale=8), nullable=True)
        )
        batch_op.add_column(
            sa.Column("rights_new_shares", sa.Numeric(precision=20, scale=8), nullable=True)
        )
        batch_op.create_check_constraint(
            "inst_ca_subscription_price_positive",
            "subscription_price IS NULL OR subscription_price > 0",
        )
        batch_op.create_check_constraint(
            "inst_ca_rights_existing_positive",
            "rights_existing_shares IS NULL OR rights_existing_shares > 0",
        )
        batch_op.create_check_constraint(
            "inst_ca_rights_new_positive",
            "rights_new_shares IS NULL OR rights_new_shares > 0",
        )

    op.create_index(
        "ix_inst_ca_chronological",
        "instrument_corporate_actions",
        ["instrument_id", "ex_date", "created_at", "id"],
        unique=False,
    )

    with op.batch_alter_table("historical_datasets") as batch_op:
        batch_op.add_column(sa.Column("parent_dataset_id", sa.Uuid(), nullable=True))
        batch_op.add_column(sa.Column("adjustment_metadata_json", _JSON_TYPE, nullable=True))
        batch_op.create_foreign_key(
            op.f("fk_historical_datasets_parent_dataset_id_historical_datasets"),
            "historical_datasets",
            ["parent_dataset_id"],
            ["id"],
            ondelete="RESTRICT",
        )


def downgrade() -> None:
    """Revert Phase 8 corporate-action remediation schema additions."""
    with op.batch_alter_table("historical_datasets") as batch_op:
        batch_op.drop_constraint(
            op.f("fk_historical_datasets_parent_dataset_id_historical_datasets"),
            type_="foreignkey",
        )
        batch_op.drop_column("adjustment_metadata_json")
        batch_op.drop_column("parent_dataset_id")

    op.drop_index("ix_inst_ca_chronological", table_name="instrument_corporate_actions")

    with op.batch_alter_table("instrument_corporate_actions") as batch_op:
        batch_op.drop_constraint(
            op.f("ck_instrument_corporate_actions_inst_ca_rights_new_positive"),
            type_="check",
        )
        batch_op.drop_constraint(
            op.f("ck_instrument_corporate_actions_inst_ca_rights_existing_positive"),
            type_="check",
        )
        batch_op.drop_constraint(
            op.f("ck_instrument_corporate_actions_inst_ca_subscription_price_positive"),
            type_="check",
        )
        batch_op.drop_column("rights_new_shares")
        batch_op.drop_column("rights_existing_shares")
        batch_op.drop_column("subscription_price")
