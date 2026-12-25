"""Order Management System (OMS) paper order endpoints."""

from typing import Annotated
import uuid

from fastapi import APIRouter, Header, Query, status
from fastapi.responses import JSONResponse
from sqlalchemy import select

from backend.api.deps import AppSettings, DbSession, RequestId
from backend.api.v1.schemas import (
    CancelOrderRequest,
    OrderDetailResponse,
    OrderFillResponse,
    OrderResponse,
    OrderTransitionResponse,
    RiskEvaluationResponse,
    SubmitOrderRequest,
)
from backend.core.responses import ApiResponse, build_success_response
from backend.execution.fees import FeeScheduleService
from backend.execution.oms import OrderManagementService
from backend.governance.service import PromotionGovernanceService
from backend.market_data.calendars import MarketCalendarService
from backend.risk.policies import RiskPolicyService
from backend.storage.models.orders_and_audit import OrderModel
from backend.storage.models.paper_trading import PaperTradingSessionModel

router = APIRouter(prefix="/orders", tags=["orders"])


def _serialize_order(order: OrderModel, *, idempotent_replay: bool = False) -> OrderResponse:
    return OrderResponse(
        id=order.id,
        account_id=order.account_id,
        instrument_id=order.instrument_id,
        paper_session_id=order.paper_session_id,
        idempotency_key=order.idempotency_key,
        client_order_id=order.client_order_id,
        environment=order.environment,
        strategy_id=order.strategy_id,
        side=order.side,
        order_type=order.order_type,
        time_in_force=order.time_in_force,
        quantity=order.quantity,
        filled_quantity=order.filled_quantity,
        limit_price=order.limit_price,
        stop_price=order.stop_price,
        stop_triggered=order.stop_triggered,
        status=order.status,
        rejection_reason=order.rejection_reason,
        fee_schedule_code=order.fee_schedule_code,
        reserved_cash_amount=order.reserved_cash_amount,
        eligible_after_ts=order.eligible_after_ts,
        last_evaluated_bar_ts=order.last_evaluated_bar_ts,
        expires_at_utc=order.expires_at_utc,
        idempotent_replay=idempotent_replay,
        created_at=order.created_at,
        updated_at=order.updated_at,
    )


@router.post("", response_model=ApiResponse[OrderResponse])
def submit_order(
    body: SubmitOrderRequest,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128)],
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    x_reviewer_token: Annotated[str | None, Header(alias="X-Reviewer-Token")] = None,
) -> JSONResponse:
    """Submit an idempotent paper order through Risk Validation -> Paper OMS."""
    MarketCalendarService().seed_defaults(session)
    FeeScheduleService().seed_defaults(session)
    RiskPolicyService().seed_default_policy(session)

    if body.paper_session_id is not None:
        target_sess = session.get(PaperTradingSessionModel, body.paper_session_id)
        if target_sess is not None and target_sess.strategy_version_id is not None:
            PromotionGovernanceService(settings=settings).validate_reviewer_authorization(
                required_action="DEPLOYMENT_PAUSE",
                provided_token=x_reviewer_token,
            )

    oms = OrderManagementService(settings=settings)
    result = oms.submit_order(
        session,
        account_id=body.account_id,
        instrument_id=body.instrument_id,
        idempotency_key=idempotency_key,
        side=body.side,
        order_type=body.order_type,
        quantity=body.quantity,
        limit_price=body.limit_price,
        stop_price=body.stop_price,
        time_in_force=body.time_in_force,
        strategy_id=body.strategy_id,
        fee_schedule_code=body.fee_schedule_code,
        reference_timeframe=body.reference_timeframe,
        environment=body.environment,
        simulate_fill=body.simulate_fill,
        request_id=request_id,
        paper_session_id=body.paper_session_id,
        eligible_after_ts=body.eligible_after_ts,
    )
    payload = build_success_response(
        data=_serialize_order(result.order, idempotent_replay=result.idempotent_replay),
        request_id=request_id,
        version=settings.APP_VERSION,
    )
    http_status = status.HTTP_200_OK if result.idempotent_replay else status.HTTP_201_CREATED
    return JSONResponse(status_code=http_status, content=payload.model_dump(mode="json"))


@router.get("", response_model=ApiResponse[list[OrderResponse]])
def list_orders(
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    account_id: uuid.UUID | None = None,
    paper_session_id: uuid.UUID | None = None,
    order_status: Annotated[str | None, Query(alias="status")] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> ApiResponse[list[OrderResponse]]:
    """List OMS orders with optional account, session, and status filters."""
    stmt = select(OrderModel)
    if account_id is not None:
        stmt = stmt.where(OrderModel.account_id == account_id)
    if paper_session_id is not None:
        stmt = stmt.where(OrderModel.paper_session_id == paper_session_id)
    if order_status is not None:
        stmt = stmt.where(OrderModel.status == order_status.strip().upper())
    stmt = stmt.order_by(OrderModel.created_at.desc()).limit(limit).offset(offset)
    orders = list(session.execute(stmt).scalars().all())
    return build_success_response(
        data=[_serialize_order(o) for o in orders],
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.get("/{order_id}", response_model=ApiResponse[OrderDetailResponse])
def get_order_detail(
    order_id: uuid.UUID,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[OrderDetailResponse]:
    """Fetch complete order state, transition history, fills, and risk evaluation."""
    order, transitions, fills, risks = OrderManagementService(settings=settings).get_order_details(
        session, order_id
    )
    detail = OrderDetailResponse(
        order=_serialize_order(order),
        transitions=[
            OrderTransitionResponse(
                id=t.id,
                from_status=t.from_status,
                to_status=t.to_status,
                reason=t.reason,
                metadata=t.metadata_json,
                occurred_at=t.occurred_at,
            )
            for t in transitions
        ],
        fills=[OrderFillResponse.model_validate(f, from_attributes=True) for f in fills],
        risk_evaluations=[
            RiskEvaluationResponse.model_validate(r, from_attributes=True) for r in risks
        ],
    )
    return build_success_response(
        data=detail,
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.post("/{order_id}/cancel", response_model=ApiResponse[OrderResponse])
def cancel_order(
    order_id: uuid.UUID,
    body: CancelOrderRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    x_reviewer_token: Annotated[str | None, Header(alias="X-Reviewer-Token")] = None,
) -> ApiResponse[OrderResponse]:
    """Cancel an active or partially filled order and release unexecuted cash."""
    existing = session.get(OrderModel, order_id)
    allow_gov = False
    if existing is not None and existing.paper_session_id is not None:
        parent_sess = session.get(PaperTradingSessionModel, existing.paper_session_id)
        if parent_sess is not None and parent_sess.strategy_version_id is not None:
            PromotionGovernanceService(settings=settings).validate_reviewer_authorization(
                required_action="DEPLOYMENT_PAUSE",
                provided_token=x_reviewer_token,
            )
            allow_gov = True
    order = OrderManagementService(settings=settings).cancel_order(
        session,
        order_id=order_id,
        reason=body.reason,
        request_id=request_id,
        allow_governed_caller=allow_gov,
    )
    return build_success_response(
        data=_serialize_order(order),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.post("/{order_id}/expire", response_model=ApiResponse[OrderResponse])
def expire_order(
    order_id: uuid.UUID,
    body: CancelOrderRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    x_reviewer_token: Annotated[str | None, Header(alias="X-Reviewer-Token")] = None,
) -> ApiResponse[OrderResponse]:
    """Expire an open or partially filled order and release remaining reserved cash."""
    existing = session.get(OrderModel, order_id)
    allow_gov = False
    if existing is not None and existing.paper_session_id is not None:
        parent_sess = session.get(PaperTradingSessionModel, existing.paper_session_id)
        if parent_sess is not None and parent_sess.strategy_version_id is not None:
            PromotionGovernanceService(settings=settings).validate_reviewer_authorization(
                required_action="DEPLOYMENT_PAUSE",
                provided_token=x_reviewer_token,
            )
            allow_gov = True
    order = OrderManagementService(settings=settings).expire_order(
        session,
        order_id=order_id,
        reason=body.reason,
        request_id=request_id,
        allow_governed_caller=allow_gov,
    )
    return build_success_response(
        data=_serialize_order(order),
        request_id=request_id,
        version=settings.APP_VERSION,
    )
