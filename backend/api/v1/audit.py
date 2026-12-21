"""Audit event and fee schedule inspection endpoints."""

from typing import Annotated

from fastapi import APIRouter, Query
from sqlalchemy import select

from backend.api.deps import AppSettings, DbSession, RequestId
from backend.api.v1.schemas import AuditEventResponse, FeeScheduleResponse
from backend.core.responses import ApiResponse, build_success_response
from backend.execution.fees import FeeScheduleService
from backend.monitoring.audit import AuditService
from backend.storage.models.orders_and_audit import FeeScheduleModel

router = APIRouter(tags=["audit", "fees"])


@router.get("/audit-events", response_model=ApiResponse[list[AuditEventResponse]])
def list_audit_events(
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    entity_type: str | None = None,
    entity_id: str | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> ApiResponse[list[AuditEventResponse]]:
    """Return immutable audit events in reverse chronological order."""
    events = AuditService().list_events(
        session,
        entity_type=entity_type,
        entity_id=entity_id,
        limit=limit,
        offset=offset,
    )
    return build_success_response(
        data=[AuditEventResponse.model_validate(e, from_attributes=True) for e in events],
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.get("/fee-schedules", response_model=ApiResponse[list[FeeScheduleResponse]])
def list_fee_schedules(
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[list[FeeScheduleResponse]]:
    """List configurable fee and statutory tax estimate schedules."""
    FeeScheduleService().seed_defaults(session)
    rows = list(
        session.execute(
            select(FeeScheduleModel).order_by(
                FeeScheduleModel.region, FeeScheduleModel.schedule_code
            )
        )
        .scalars()
        .all()
    )
    return build_success_response(
        data=[FeeScheduleResponse.model_validate(r, from_attributes=True) for r in rows],
        request_id=request_id,
        version=settings.APP_VERSION,
    )
