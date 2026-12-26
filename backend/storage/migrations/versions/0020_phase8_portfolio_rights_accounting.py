"""Phase 8 portfolio rights-issue entitlement accounting fields and constraints.

Revision ID: 0020_phase8_portfolio_rights_accounting
Revises: 0019_phase8_ca_remediation
Create Date: 2026-12-26 16:00:00+00:00
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

revision: str = "0020_phase8_portfolio_rights_accounting"
down_revision: str | Sequence[str] | None = "0019_phase8_ca_remediation"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_MONEY_NUMERIC = sa.Numeric(precision=20, scale=8)


def upgrade() -> None:
    """Extend corporate_actions table cleanly for explicit RIGHTS entitlement accounting."""
    with op.batch_alter_table("corporate_actions") as batch_op:
        batch_op.drop_constraint(
            op.f("ck_corporate_actions_ca_action_type_valid"),
            type_="check",
        )
        batch_op.create_check_constraint(
            "ca_action_type_valid",
            "action_type IN ('SPLIT', 'DIVIDEND', 'RIGHTS')",
        )
        batch_op.add_column(sa.Column("rights_policy", sa.String(length=32), nullable=True))
        batch_op.add_column(sa.Column("subscription_price", _MONEY_NUMERIC, nullable=True))
        batch_op.add_column(sa.Column("entitlement_sale_price", _MONEY_NUMERIC, nullable=True))
        batch_op.add_column(sa.Column("entitled_quantity", _MONEY_NUMERIC, nullable=True))
        batch_op.add_column(sa.Column("subscribed_quantity", _MONEY_NUMERIC, nullable=True))
        batch_op.add_column(sa.Column("cash_delta_amount", _MONEY_NUMERIC, nullable=True))
        batch_op.create_check_constraint(
            "ca_rights_policy_valid",
            "rights_policy IS NULL OR "
            "rights_policy IN ('SUBSCRIBE', 'SELL_ENTITLEMENT', 'EXPIRE', 'IGNORE')",
        )
        batch_op.create_check_constraint(
            "ca_subscription_price_positive",
            "subscription_price IS NULL OR subscription_price > 0",
        )
        batch_op.create_check_constraint(
            "ca_entitlement_sale_price_positive",
            "entitlement_sale_price IS NULL OR entitlement_sale_price > 0",
        )
        batch_op.create_check_constraint(
            "ca_entitled_qty_non_negative",
            "entitled_quantity IS NULL OR entitled_quantity >= 0",
        )
        batch_op.create_check_constraint(
            "ca_subscribed_qty_non_negative",
            "subscribed_quantity IS NULL OR subscribed_quantity >= 0",
        )


def downgrade() -> None:
    """Revert portfolio rights-issue columns and restore original CA check constraint."""
    with op.batch_alter_table("corporate_actions") as batch_op:
        batch_op.drop_constraint(
            op.f("ck_corporate_actions_ca_subscribed_qty_non_negative"),
            type_="check",
        )
        batch_op.drop_constraint(
            op.f("ck_corporate_actions_ca_entitled_qty_non_negative"),
            type_="check",
        )
        batch_op.drop_constraint(
            op.f("ck_corporate_actions_ca_entitlement_sale_price_positive"),
            type_="check",
        )
        batch_op.drop_constraint(
            op.f("ck_corporate_actions_ca_subscription_price_positive"),
            type_="check",
        )
        batch_op.drop_constraint(
            op.f("ck_corporate_actions_ca_rights_policy_valid"),
            type_="check",
        )
        batch_op.drop_column("cash_delta_amount")
        batch_op.drop_column("subscribed_quantity")
        batch_op.drop_column("entitled_quantity")
        batch_op.drop_column("entitlement_sale_price")
        batch_op.drop_column("subscription_price")
        batch_op.drop_column("rights_policy")
        batch_op.drop_constraint(
            op.f("ck_corporate_actions_ca_action_type_valid"),
            type_="check",
        )
        batch_op.create_check_constraint(
            "ca_action_type_valid",
            "action_type IN ('SPLIT', 'DIVIDEND')",
        )
