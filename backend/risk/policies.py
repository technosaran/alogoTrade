"""Configurable risk policy management."""

from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.core.exceptions import DomainValidationError, ResourceNotFoundError
from backend.storage.models.orders_and_audit import RiskPolicyModel

DEFAULT_RISK_POLICY_NAME = "default-phase1-paper"


class RiskPolicyService:
    """Manages active pre-trade risk limits stored in PostgreSQL."""

    def seed_default_policy(self, session: Session) -> RiskPolicyModel:
        """Idempotently seed a conservative default Phase 1 paper risk policy."""
        existing = session.execute(
            select(RiskPolicyModel).where(RiskPolicyModel.name == DEFAULT_RISK_POLICY_NAME)
        ).scalar_one_or_none()
        if existing is not None:
            return existing

        policy = RiskPolicyModel(
            name=DEFAULT_RISK_POLICY_NAME,
            max_order_notional=Decimal("100000"),
            max_position_pct=Decimal("0.25"),
            max_daily_loss=Decimal("10000"),
            max_open_orders=20,
            enforce_market_hours=True,
            allow_short_selling=False,
            daily_loss_scope="ACCOUNT",
            kill_switch_enabled=False,
            is_active=True,
            updated_at=datetime.now(UTC),
        )
        session.add(policy)
        session.flush()
        return policy

    def get_active_policy(self, session: Session) -> RiskPolicyModel:
        """Return the currently active RiskPolicyModel or raise ResourceNotFoundError."""
        policy = session.execute(
            select(RiskPolicyModel)
            .where(RiskPolicyModel.is_active.is_(True))
            .order_by(RiskPolicyModel.updated_at.desc())
            .limit(1)
        ).scalar_one_or_none()
        if policy is None:
            raise ResourceNotFoundError("No active risk policy configured.")
        return policy

    def update_active_policy(
        self,
        session: Session,
        *,
        max_order_notional: Decimal,
        max_position_pct: Decimal,
        max_daily_loss: Decimal,
        max_open_orders: int,
        enforce_market_hours: bool,
        kill_switch_enabled: bool | None = None,
    ) -> RiskPolicyModel:
        """Update active risk policy parameters while keeping short-selling disabled."""
        if max_order_notional <= 0 or max_daily_loss <= 0:
            raise DomainValidationError("max_order_notional and max_daily_loss must be positive.")
        if max_position_pct <= 0 or max_position_pct > Decimal("1"):
            raise DomainValidationError("max_position_pct must be in (0, 1].")
        if max_open_orders < 1:
            raise DomainValidationError("max_open_orders must be >= 1.")

        policy = self.get_active_policy(session)
        policy.max_order_notional = max_order_notional
        policy.max_position_pct = max_position_pct
        policy.max_daily_loss = max_daily_loss
        policy.max_open_orders = max_open_orders
        policy.enforce_market_hours = enforce_market_hours
        if kill_switch_enabled is not None:
            policy.kill_switch_enabled = bool(kill_switch_enabled)
        policy.allow_short_selling = False  # Phase 1 enforces long-only 1x cash trading.
        policy.updated_at = datetime.now(UTC)
        session.flush()
        return policy
