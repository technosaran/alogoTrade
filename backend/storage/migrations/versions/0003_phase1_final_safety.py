"""Phase 1 final safety corrections: account reporting_timezone and daily_loss_scope.

Revision ID: 0003_phase1_final_safety
Revises: 0002_phase1_remediation
Create Date: 2026-12-21 23:05:00+00:00
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

revision: str = "0003_phase1_final_safety"
down_revision: str | Sequence[str] | None = "0002_phase1_remediation"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add explicit account reporting_timezone and policy daily_loss_scope columns."""
    op.add_column(
        "portfolio_accounts",
        sa.Column(
            "reporting_timezone",
            sa.String(length=64),
            nullable=False,
            server_default="UTC",
        ),
    )
    op.add_column(
        "risk_policies",
        sa.Column(
            "daily_loss_scope",
            sa.String(length=24),
            nullable=False,
            server_default="ACCOUNT",
        ),
    )
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.create_check_constraint(
            "ck_risk_policies_daily_loss_scope",
            "risk_policies",
            "daily_loss_scope IN ('ACCOUNT')",
        )


def downgrade() -> None:
    """Drop reporting_timezone and daily_loss_scope without modifying ledger balances."""
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.drop_constraint(
            "ck_risk_policies_daily_loss_scope",
            "risk_policies",
            type_="check",
        )
    op.drop_column("risk_policies", "daily_loss_scope")
    op.drop_column("portfolio_accounts", "reporting_timezone")
