"""Transactional Order Management System (OMS) coordinating risk, ledger, and paper adapter."""

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
import hashlib
import json
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.core.config import Settings
from backend.core.domain import (
    ExecutionEnvironment,
    FeeBreakdown,
    OrderSide,
    OrderStatus,
    OrderType,
    PaperSessionStatus,
    TimeInForce,
)
from backend.core.exceptions import (
    ConflictError,
    DomainValidationError,
    LiveTradingDisabledError,
    ResourceNotFoundError,
)
from backend.core.money import ZERO, format_decimal, round_money
from backend.execution.fees import FeeScheduleService
from backend.execution.paper_adapter import PaperExecutionAdapter
from backend.execution.state_machine import OrderStateMachine
from backend.market_data.calendars import MarketCalendarService, is_order_expired_at
from backend.market_data.ingestion import MarketDataIngestionService
from backend.market_data.instruments import InstrumentService
from backend.monitoring.audit import AuditService
from backend.portfolio.ledger import PortfolioAccountingService
from backend.risk.validator import PreTradeRiskValidator
from backend.storage.models.orders_and_audit import (
    OrderFillModel,
    OrderModel,
    OrderStateTransitionModel,
    RiskEvaluationModel,
)
from backend.storage.models.paper_trading import PaperTradingSessionModel
from backend.storage.models.portfolio import PortfolioAccountModel


def _ensure_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


@dataclass(frozen=True, slots=True)
class OrderSubmissionResult:
    """Outcome of submitting an order intent through OMS, Risk, and Paper Execution."""

    order: OrderModel
    idempotent_replay: bool
    risk_approved: bool


def compute_order_request_hash(
    *,
    account_id: uuid.UUID,
    instrument_id: uuid.UUID,
    side: OrderSide,
    order_type: OrderType,
    quantity: Decimal,
    limit_price: Decimal | None,
    stop_price: Decimal | None,
    time_in_force: TimeInForce,
    paper_session_id: uuid.UUID | None = None,
) -> str:
    """Compute a deterministic SHA-256 digest of order parameters for idempotency checks."""
    canonical: dict[str, object] = {
        "account_id": str(account_id),
        "instrument_id": str(instrument_id),
        "side": side.value,
        "order_type": order_type.value,
        "quantity": format_decimal(quantity),
        "limit_price": format_decimal(limit_price) if limit_price is not None else None,
        "stop_price": format_decimal(stop_price) if stop_price is not None else None,
        "time_in_force": time_in_force.value,
    }
    if paper_session_id is not None:
        canonical["paper_session_id"] = str(paper_session_id)
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class OrderManagementService:
    """Coordinates idempotent order creation, risk validation, locking, and paper fills."""

    def __init__(
        self,
        *,
        settings: Settings,
        instruments: InstrumentService | None = None,
        ingestion: MarketDataIngestionService | None = None,
        portfolio: PortfolioAccountingService | None = None,
        fees: FeeScheduleService | None = None,
        calendars: MarketCalendarService | None = None,
        risk_validator: PreTradeRiskValidator | None = None,
        paper_adapter: PaperExecutionAdapter | None = None,
        audit: AuditService | None = None,
    ) -> None:
        self._settings = settings
        self._instruments = instruments or InstrumentService()
        self._ingestion = ingestion or MarketDataIngestionService(self._instruments)
        self._portfolio = portfolio or PortfolioAccountingService(self._ingestion)
        self._fees = fees or FeeScheduleService()
        self._calendars = calendars or MarketCalendarService()
        self._audit = audit or AuditService()
        self._risk = risk_validator or PreTradeRiskValidator(
            settings=settings,
            calendar_service=self._calendars,
            ingestion_service=self._ingestion,
            audit_service=self._audit,
        )
        self._adapter = paper_adapter or PaperExecutionAdapter(settings)

    def _lock_order(self, session: Session, order_id: uuid.UUID) -> OrderModel:
        stmt = select(OrderModel).where(OrderModel.id == order_id)
        if session.get_bind().dialect.name == "postgresql":
            stmt = stmt.with_for_update()
        order = session.execute(stmt).scalar_one_or_none()
        if order is None:
            raise ResourceNotFoundError(f"Order '{order_id}' not found.")
        return order

    def _lock_account(self, session: Session, account_id: uuid.UUID) -> PortfolioAccountModel:
        stmt = select(PortfolioAccountModel).where(PortfolioAccountModel.id == account_id)
        if session.get_bind().dialect.name == "postgresql":
            stmt = stmt.with_for_update()
        account = session.execute(stmt).scalar_one_or_none()
        if account is None:
            raise ResourceNotFoundError(f"Portfolio account '{account_id}' not found.")
        return account

    def submit_order(
        self,
        session: Session,
        *,
        account_id: uuid.UUID,
        instrument_id: uuid.UUID,
        idempotency_key: str,
        side: OrderSide,
        order_type: OrderType,
        quantity: Decimal,
        limit_price: Decimal | None = None,
        stop_price: Decimal | None = None,
        time_in_force: TimeInForce = TimeInForce.DAY,
        strategy_id: str = "manual-paper",
        fee_schedule_code: str | None = None,
        reference_timeframe: str | None = None,
        environment: ExecutionEnvironment = ExecutionEnvironment.PAPER,
        simulate_fill: bool = True,
        request_id: str = "system",
        as_of_utc: datetime | None = None,
        paper_session_id: uuid.UUID | None = None,
        eligible_after_ts: datetime | None = None,
        allow_governed_caller: bool = False,
    ) -> OrderSubmissionResult:
        """Validate, risk-check, reserve cash, and submit an idempotent paper order."""
        if environment == ExecutionEnvironment.LIVE or self._settings.LIVE_TRADING_ENABLED:
            raise LiveTradingDisabledError("Live order submission is forbidden in Phase 1.")

        clean_key = idempotency_key.strip()
        if not clean_key or len(clean_key) > 128:
            raise DomainValidationError("Idempotency-Key must be 1 to 128 characters.")
        if quantity <= ZERO:
            raise DomainValidationError("Order quantity must be strictly positive.")

        req_hash = compute_order_request_hash(
            account_id=account_id,
            instrument_id=instrument_id,
            side=side,
            order_type=order_type,
            quantity=quantity,
            limit_price=limit_price,
            stop_price=stop_price,
            time_in_force=time_in_force,
            paper_session_id=paper_session_id,
        )

        existing = session.execute(
            select(OrderModel).where(OrderModel.idempotency_key == clean_key)
        ).scalar_one_or_none()
        if existing is not None:
            if existing.request_hash != req_hash:
                raise ConflictError(
                    "Idempotency-Key already used with different order parameters.",
                    code="IDEMPOTENCY_CONFLICT",
                )
            return OrderSubmissionResult(
                order=existing,
                idempotent_replay=True,
                risk_approved=existing.status != OrderStatus.RISK_REJECTED.value,
            )

        now_utc = _ensure_utc(as_of_utc) or datetime.now(UTC)
        account = self._lock_account(session, account_id)
        instrument = self._instruments.get_instrument(session, instrument_id)
        spec = self._instruments.to_spec(instrument)

        paper_sess: PaperTradingSessionModel | None = None
        if paper_session_id is not None:
            paper_sess = session.get(PaperTradingSessionModel, paper_session_id)
            if paper_sess is None:
                raise ResourceNotFoundError(
                    f"Paper trading session '{paper_session_id}' not found."
                )
            if paper_sess.account_id != account.id or paper_sess.instrument_id != instrument.id:
                raise DomainValidationError(
                    "Order account/instrument does not match target paper trading session."
                )
            if paper_sess.strategy_version_id is not None and not allow_governed_caller:
                raise ConflictError(
                    "Governed paper sessions only accept strategy-generated orders; "
                    "direct manual order injection is forbidden.",
                    code="GOVERNED_SESSION_PROTECTED",
                )
            if paper_sess.status == PaperSessionStatus.STOPPED.value:
                raise ConflictError(
                    "Cannot submit orders into a STOPPED paper trading session.",
                    code="SESSION_STOPPED",
                )
            if simulate_fill and paper_sess.status == PaperSessionStatus.PAUSED.value:
                raise ConflictError(
                    "Cannot immediately execute fill while paper trading session is PAUSED.",
                    code="SESSION_PAUSED",
                )
            if fee_schedule_code is None and paper_sess.fee_schedule_code is not None:
                fee_schedule_code = paper_sess.fee_schedule_code
            if reference_timeframe is None:
                reference_timeframe = paper_sess.timeframe

        fee_schedule = self._fees.resolve_for_instrument(
            session,
            schedule_code=fee_schedule_code,
            region=spec.instrument_id.region,
            exchange=spec.instrument_id.exchange,
            segment=spec.segment,
            currency=spec.instrument_id.currency,
            as_of_date=now_utc.date(),
        )

        expires_at_utc: datetime | None = None
        if time_in_force == TimeInForce.DAY:
            expires_at_utc = self._calendars.compute_day_order_expiry_utc(
                session,
                instrument.calendar_code,
                submitted_at_utc=now_utc,
            )

        effective_eligible_after: datetime | None
        if eligible_after_ts is not None:
            effective_eligible_after = _ensure_utc(eligible_after_ts)
        elif paper_sess is not None and paper_sess.last_processed_bar_ts is not None:
            sess_bar_ts = _ensure_utc(paper_sess.last_processed_bar_ts)
            effective_eligible_after = (
                max(now_utc, sess_bar_ts) if sess_bar_ts is not None else now_utc
            )
        else:
            effective_eligible_after = now_utc

        order = OrderModel(
            account_id=account.id,
            instrument_id=instrument.id,
            paper_session_id=paper_session_id,
            idempotency_key=clean_key,
            client_order_id=f"CLI-{uuid.uuid4().hex[:20]}",
            request_hash=req_hash,
            environment=ExecutionEnvironment.PAPER.value,
            strategy_id=strategy_id,
            side=side.value,
            order_type=order_type.value,
            time_in_force=time_in_force.value,
            quantity=quantity,
            filled_quantity=ZERO,
            limit_price=limit_price,
            stop_price=stop_price,
            stop_triggered=False,
            status=OrderStatus.CREATED.value,
            fee_schedule_code=fee_schedule.schedule_id,
            reserved_cash_amount=ZERO,
            eligible_after_ts=effective_eligible_after,
            last_evaluated_bar_ts=None,
            expires_at_utc=expires_at_utc,
            created_at=now_utc,
            updated_at=now_utc,
        )
        session.add(order)
        session.flush()
        OrderStateMachine.record_initial(
            session, order, reason="Order created", occurred_at=now_utc
        )
        OrderStateMachine.transition(
            session,
            order,
            OrderStatus.VALIDATED,
            reason="Order structure and instrument parameters validated",
            occurred_at=now_utc,
        )
        OrderStateMachine.transition(
            session,
            order,
            OrderStatus.PENDING_RISK,
            reason="Queued for independent pre-trade risk validation",
            occurred_at=now_utc,
        )

        decision, reserve_needed = self._risk.evaluate_order(
            session,
            order=order,
            account=account,
            instrument=instrument,
            fee_schedule=fee_schedule,
            request_id=request_id,
            evaluated_at=now_utc,
            reference_timeframe=reference_timeframe,
        )
        if not decision.approved or decision.validated_order is None:
            OrderStateMachine.transition(
                session,
                order,
                OrderStatus.RISK_REJECTED,
                reason=decision.reason,
                occurred_at=now_utc,
            )
            return OrderSubmissionResult(order=order, idempotent_replay=False, risk_approved=False)

        if side == OrderSide.BUY and reserve_needed > ZERO:
            reserved = self._portfolio.reserve_cash(session, account.id, order.id, reserve_needed)
            order.reserved_cash_amount = reserved

        OrderStateMachine.transition(
            session,
            order,
            OrderStatus.APPROVED,
            reason="Pre-trade risk approved",
            occurred_at=now_utc,
        )

        OrderStateMachine.transition(
            session,
            order,
            OrderStatus.SUBMITTED,
            reason="Dispatched to paper execution adapter",
            occurred_at=now_utc,
        )
        receipt = self._adapter.submit_order(decision.validated_order, submitted_at=now_utc)
        OrderStateMachine.transition(
            session,
            order,
            OrderStatus.ACKNOWLEDGED,
            reason=f"Paper receipt {receipt.broker_order_id}",
            metadata={"broker_order_id": receipt.broker_order_id or ""},
            occurred_at=receipt.submitted_at,
        )

        if simulate_fill:
            latest_bar = self._ingestion.get_latest_execution_bar(
                session,
                instrument.id,
                timeframe=reference_timeframe,
            )
            outcome = self._adapter.simulate_fill(
                order=decision.validated_order,
                instrument=instrument,
                remaining_quantity=order.quantity - order.filled_quantity,
                reference_bar=latest_bar,
                fee_schedule=fee_schedule,
                as_of_utc=now_utc,
                expected_timeframe=reference_timeframe,
                stop_already_triggered=order.stop_triggered,
                slippage_bps_override=paper_sess.slippage_bps if paper_sess is not None else None,
                max_participation_rate_override=(
                    paper_sess.max_participation_rate if paper_sess is not None else None
                ),
            )
            if outcome.stop_triggered_now and not order.stop_triggered:
                order.stop_triggered = True
            if outcome.filled and outcome.fees is not None and outcome.external_fill_id:
                self.apply_fill(
                    session,
                    order_id=order.id,
                    external_fill_id=outcome.external_fill_id,
                    fill_quantity=outcome.fill_quantity,
                    fill_price=outcome.fill_price,
                    reference_price=outcome.reference_price,
                    slippage_bps=outcome.slippage_bps,
                    fees=outcome.fees,
                    request_id=request_id,
                    filled_at=now_utc,
                )
            if (
                time_in_force == TimeInForce.IOC
                and order.filled_quantity < order.quantity
                and not OrderStateMachine.is_terminal(order.status)
            ):
                self.expire_order(
                    session,
                    order_id=order.id,
                    reason=(
                        f"IOC order unfilled remainder expired immediately ({outcome.status}: "
                        f"{outcome.reason})."
                    ),
                    request_id=request_id,
                    expired_at=now_utc,
                    allow_governed_caller=True,
                )

        self._audit.record(
            session,
            request_id=request_id,
            event_type="ORDER_PROCESSED",
            entity_type="order",
            entity_id=str(order.id),
            actor="oms",
            payload={"status": order.status, "filled_quantity": str(order.filled_quantity)},
            occurred_at=now_utc,
        )
        return OrderSubmissionResult(order=order, idempotent_replay=False, risk_approved=True)

    def apply_fill(
        self,
        session: Session,
        *,
        order_id: uuid.UUID,
        external_fill_id: str,
        fill_quantity: Decimal,
        fill_price: Decimal,
        reference_price: Decimal,
        slippage_bps: Decimal,
        fees: FeeBreakdown,
        request_id: str = "system",
        filled_at: datetime | None = None,
    ) -> OrderFillModel:
        """Idempotently apply a partial or full fill and settle double-entry accounting."""
        order = self._lock_order(session, order_id)
        existing_fill = session.execute(
            select(OrderFillModel).where(
                OrderFillModel.order_id == order.id,
                OrderFillModel.external_fill_id == external_fill_id,
            )
        ).scalar_one_or_none()
        if existing_fill is not None:
            return existing_fill

        if OrderStateMachine.is_terminal(order.status):
            raise ConflictError(
                f"Cannot apply fill to terminal order in status {order.status}.",
                code="ORDER_TERMINAL",
            )
        if fill_quantity <= ZERO or fill_price <= ZERO:
            raise DomainValidationError("Fill quantity and price must be strictly positive.")
        if order.filled_quantity + fill_quantity > order.quantity:
            raise DomainValidationError(
                f"Overfill rejected: {order.filled_quantity} + {fill_quantity} > {order.quantity}."
            )
        if (
            order.status == OrderStatus.CANCEL_REQUESTED.value
            and order.filled_quantity + fill_quantity < order.quantity
        ):
            raise ConflictError(
                "Cannot record partial fill while order cancellation is in progress.",
                code="CANCEL_IN_PROGRESS",
            )

        now_utc = _ensure_utc(filled_at) or datetime.now(UTC)
        if order.time_in_force == TimeInForce.DAY.value and is_order_expired_at(
            order.expires_at_utc, now_utc
        ):
            raise ConflictError(
                f"Cannot apply fill to expired DAY order (expired at {order.expires_at_utc}).",
                code="ORDER_EXPIRED",
            )
        instrument = self._instruments.get_instrument(session, order.instrument_id)
        fill_id = uuid.uuid4()

        net_cash_delta, reserved_consumed = self._portfolio.apply_fill_settlement(
            session,
            account_id=order.account_id,
            instrument=instrument,
            order_id=order.id,
            fill_id=fill_id,
            side=OrderSide(order.side),
            fill_quantity=fill_quantity,
            fill_price=fill_price,
            fees=fees,
            order_reserved_remaining=order.reserved_cash_amount,
            occurred_at=now_utc,
        )

        fill_model = OrderFillModel(
            id=fill_id,
            order_id=order.id,
            external_fill_id=external_fill_id,
            fill_quantity=fill_quantity,
            fill_price=fill_price,
            reference_price=reference_price,
            slippage_bps=slippage_bps,
            slippage_cost=fees.slippage_cost,
            commission=fees.commission,
            tax_cost=fees.tax_cost,
            exchange_fee=fees.exchange_fee,
            other_charges=fees.other_charges,
            fee_schedule_code=fees.schedule_id,
            fees_are_estimate=fees.is_estimate,
            net_cash_delta=net_cash_delta,
            filled_at=now_utc,
        )
        session.add(fill_model)

        order.filled_quantity = round_money(order.filled_quantity + fill_quantity)
        order.reserved_cash_amount = round_money(order.reserved_cash_amount - reserved_consumed)

        next_status = (
            OrderStatus.FILLED
            if order.filled_quantity == order.quantity
            else OrderStatus.PARTIALLY_FILLED
        )
        OrderStateMachine.transition(
            session,
            order,
            next_status,
            reason=f"Fill {external_fill_id}: qty={fill_quantity} @ {fill_price}",
            metadata={"fill_id": str(fill_id), "net_cash_delta": str(net_cash_delta)},
            occurred_at=now_utc,
        )

        if next_status == OrderStatus.FILLED and order.reserved_cash_amount > ZERO:
            released = self._portfolio.release_reserved_cash(
                session,
                order.account_id,
                order.id,
                order.reserved_cash_amount,
                reason="Release surplus cash reservation after FILLED",
            )
            order.reserved_cash_amount = round_money(order.reserved_cash_amount - released)

        session.flush()
        self._audit.record(
            session,
            request_id=request_id,
            event_type="ORDER_FILL_APPLIED",
            entity_type="order",
            entity_id=str(order.id),
            actor="oms",
            payload={
                "fill_id": str(fill_id),
                "fill_quantity": str(fill_quantity),
                "fill_price": str(fill_price),
                "status": order.status,
            },
            occurred_at=now_utc,
        )
        return fill_model

    def cancel_order(
        self,
        session: Session,
        *,
        order_id: uuid.UUID,
        reason: str = "User requested cancellation",
        request_id: str = "system",
        cancelled_at: datetime | None = None,
        allow_governed_caller: bool = False,
    ) -> OrderModel:
        """Cancel an open/partially filled order and release unexecuted cash reserve."""
        order = self._lock_order(session, order_id)
        if order.paper_session_id is not None and not allow_governed_caller:
            parent_sess = session.get(PaperTradingSessionModel, order.paper_session_id)
            if parent_sess is not None and parent_sess.strategy_version_id is not None:
                raise ConflictError(
                    "Orders in a governed paper session require governance authorization "
                    "to cancel.",
                    code="GOVERNED_SESSION_PROTECTED",
                )
        if OrderStateMachine.is_terminal(order.status):
            raise ConflictError(
                f"Cannot cancel order in terminal status {order.status}.",
                code="ORDER_TERMINAL",
            )

        now_utc = _ensure_utc(cancelled_at) or datetime.now(UTC)
        OrderStateMachine.transition(
            session,
            order,
            OrderStatus.CANCEL_REQUESTED,
            reason=reason,
            occurred_at=now_utc,
        )
        if order.reserved_cash_amount > ZERO:
            released = self._portfolio.release_reserved_cash(
                session,
                order.account_id,
                order.id,
                order.reserved_cash_amount,
                reason=f"Order cancelled: {reason}",
            )
            order.reserved_cash_amount = round_money(order.reserved_cash_amount - released)

        OrderStateMachine.transition(
            session,
            order,
            OrderStatus.CANCELLED,
            reason=reason,
            occurred_at=now_utc,
        )
        self._audit.record(
            session,
            request_id=request_id,
            event_type="ORDER_CANCELLED",
            entity_type="order",
            entity_id=str(order.id),
            actor="oms",
            payload={"reason": reason, "filled_quantity": str(order.filled_quantity)},
            occurred_at=now_utc,
        )
        return order

    def expire_order(
        self,
        session: Session,
        *,
        order_id: uuid.UUID,
        reason: str = "Session ended / Time-in-force expired",
        request_id: str = "system",
        expired_at: datetime | None = None,
        allow_governed_caller: bool = False,
    ) -> OrderModel:
        """Expire an open/partially filled order and release unused cash reserve."""
        order = self._lock_order(session, order_id)
        if order.paper_session_id is not None and not allow_governed_caller:
            parent_sess = session.get(PaperTradingSessionModel, order.paper_session_id)
            if parent_sess is not None and parent_sess.strategy_version_id is not None:
                raise ConflictError(
                    "Orders in a governed paper session require governance authorization "
                    "to expire.",
                    code="GOVERNED_SESSION_PROTECTED",
                )
        if OrderStateMachine.is_terminal(order.status):
            raise ConflictError(
                f"Cannot expire order in terminal status {order.status}.",
                code="ORDER_TERMINAL",
            )
        now_utc = _ensure_utc(expired_at) or datetime.now(UTC)
        if order.reserved_cash_amount > ZERO:
            released = self._portfolio.release_reserved_cash(
                session,
                order.account_id,
                order.id,
                order.reserved_cash_amount,
                reason=reason,
            )
            order.reserved_cash_amount = round_money(order.reserved_cash_amount - released)

        OrderStateMachine.transition(
            session, order, OrderStatus.EXPIRED, reason=reason, occurred_at=now_utc
        )
        self._audit.record(
            session,
            request_id=request_id,
            event_type="ORDER_EXPIRED",
            entity_type="order",
            entity_id=str(order.id),
            actor="oms",
            payload={"reason": reason, "filled_quantity": str(order.filled_quantity)},
            occurred_at=now_utc,
        )
        return order

    def get_order_details(
        self,
        session: Session,
        order_id: uuid.UUID,
    ) -> tuple[
        OrderModel,
        list[OrderStateTransitionModel],
        list[OrderFillModel],
        list[RiskEvaluationModel],
    ]:
        """Fetch an order with its full transition history, fills, and risk evaluations."""
        order = session.get(OrderModel, order_id)
        if order is None:
            raise ResourceNotFoundError(f"Order '{order_id}' not found.")
        transitions = list(
            session.execute(
                select(OrderStateTransitionModel)
                .where(OrderStateTransitionModel.order_id == order_id)
                .order_by(OrderStateTransitionModel.id.asc())
            )
            .scalars()
            .all()
        )
        fills = list(
            session.execute(
                select(OrderFillModel)
                .where(OrderFillModel.order_id == order_id)
                .order_by(OrderFillModel.filled_at.asc())
            )
            .scalars()
            .all()
        )
        risks = list(
            session.execute(
                select(RiskEvaluationModel)
                .where(RiskEvaluationModel.order_id == order_id)
                .order_by(RiskEvaluationModel.evaluated_at.asc())
            )
            .scalars()
            .all()
        )
        return order, transitions, fills, risks
