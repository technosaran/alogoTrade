"""Deterministic OMS order lifecycle state machine."""

from datetime import UTC, datetime
from typing import Any

from sqlalchemy.orm import Session

from backend.core.domain import TERMINAL_ORDER_STATUSES, OrderStatus
from backend.core.exceptions import DomainValidationError
from backend.storage.models.orders_and_audit import OrderModel, OrderStateTransitionModel

ALLOWED_ORDER_TRANSITIONS: dict[OrderStatus, frozenset[OrderStatus]] = {
    OrderStatus.CREATED: frozenset(
        {
            OrderStatus.VALIDATED,
            OrderStatus.PENDING_RISK,
            OrderStatus.RISK_REJECTED,
            OrderStatus.FAILED,
        }
    ),
    OrderStatus.VALIDATED: frozenset(
        {
            OrderStatus.PENDING_RISK,
            OrderStatus.APPROVED,
            OrderStatus.RISK_REJECTED,
            OrderStatus.FAILED,
        }
    ),
    OrderStatus.PENDING_RISK: frozenset(
        {OrderStatus.RISK_REJECTED, OrderStatus.APPROVED, OrderStatus.FAILED}
    ),
    OrderStatus.APPROVED: frozenset({OrderStatus.SUBMITTED, OrderStatus.FAILED}),
    OrderStatus.SUBMITTED: frozenset({OrderStatus.ACKNOWLEDGED, OrderStatus.FAILED}),
    OrderStatus.ACKNOWLEDGED: frozenset(
        {
            OrderStatus.PARTIALLY_FILLED,
            OrderStatus.FILLED,
            OrderStatus.CANCEL_REQUESTED,
            OrderStatus.EXPIRED,
            OrderStatus.FAILED,
        }
    ),
    OrderStatus.PARTIALLY_FILLED: frozenset(
        {
            OrderStatus.PARTIALLY_FILLED,
            OrderStatus.FILLED,
            OrderStatus.CANCEL_REQUESTED,
            OrderStatus.EXPIRED,
        }
    ),
    OrderStatus.CANCEL_REQUESTED: frozenset(
        {OrderStatus.CANCELLED, OrderStatus.FILLED, OrderStatus.EXPIRED}
    ),
    OrderStatus.RISK_REJECTED: frozenset(),
    OrderStatus.FILLED: frozenset(),
    OrderStatus.CANCELLED: frozenset(),
    OrderStatus.EXPIRED: frozenset(),
    OrderStatus.FAILED: frozenset(),
}


def _ensure_utc(value: datetime | None) -> datetime:
    if value is None:
        return datetime.now(UTC)
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


class OrderStateMachine:
    """Enforces valid OMS state transitions and appends immutable transition logs."""

    @staticmethod
    def record_initial(
        session: Session,
        order: OrderModel,
        *,
        reason: str = "Order created",
        occurred_at: datetime | None = None,
    ) -> OrderStateTransitionModel:
        """Record the initial creation transition into PENDING_RISK."""
        ts = _ensure_utc(occurred_at)
        transition = OrderStateTransitionModel(
            order_id=order.id,
            from_status=None,
            to_status=order.status,
            reason=reason,
            metadata_json={},
            occurred_at=ts,
        )
        session.add(transition)
        session.flush()
        return transition

    @staticmethod
    def transition(
        session: Session,
        order: OrderModel,
        to_status: OrderStatus,
        *,
        reason: str = "",
        metadata: dict[str, Any] | None = None,
        occurred_at: datetime | None = None,
    ) -> OrderStateTransitionModel:
        """Validate and apply an order state transition, appending audit history."""
        current = OrderStatus(order.status)
        allowed = ALLOWED_ORDER_TRANSITIONS[current]
        if to_status not in allowed:
            raise DomainValidationError(
                f"Invalid order transition from {current.value} to {to_status.value}.",
                code="INVALID_ORDER_TRANSITION",
            )

        ts = _ensure_utc(occurred_at)
        order.status = to_status.value
        order.updated_at = ts
        if to_status in {OrderStatus.RISK_REJECTED, OrderStatus.FAILED} and reason:
            order.rejection_reason = reason

        entry = OrderStateTransitionModel(
            order_id=order.id,
            from_status=current.value,
            to_status=to_status.value,
            reason=reason,
            metadata_json=metadata or {},
            occurred_at=ts,
        )
        session.add(entry)
        session.flush()
        return entry

    @staticmethod
    def is_terminal(status_value: str | OrderStatus) -> bool:
        """Return True if the order status is terminal."""
        return OrderStatus(status_value) in TERMINAL_ORDER_STATUSES
