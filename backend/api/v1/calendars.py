"""Exchange trading calendar and holiday override API endpoints."""

from datetime import datetime

from fastapi import APIRouter

from backend.api.deps import AppSettings, DbSession, RequestId
from backend.api.v1.schemas import CalendarOverrideRequest, CalendarStatusResponse
from backend.core.domain import MarketCalendarOverride
from backend.core.responses import ApiResponse, build_success_response
from backend.market_data.calendars import MarketCalendarService
from backend.monitoring.audit import AuditService

router = APIRouter(prefix="/calendars", tags=["calendars"])


@router.get("/{code}/status", response_model=ApiResponse[CalendarStatusResponse])
def get_calendar_status(
    code: str,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    at: datetime | None = None,
) -> ApiResponse[CalendarStatusResponse]:
    """Evaluate whether an exchange calendar is open at the specified UTC timestamp."""
    svc = MarketCalendarService()
    svc.seed_defaults(session)
    status_obj = svc.evaluate_session(session, code, at_utc=at)
    return build_success_response(
        data=CalendarStatusResponse(
            calendar_code=status_obj.calendar_code,
            exchange=status_obj.exchange,
            timezone=status_obj.timezone,
            calendar_version=status_obj.calendar_version,
            evaluated_at_utc=status_obj.evaluated_at_utc,
            local_timestamp=status_obj.local_timestamp,
            is_open=status_obj.is_open,
            reason=status_obj.reason,
            session_open_local=status_obj.session_open_local,
            session_close_local=status_obj.session_close_local,
            override_name=status_obj.override_name,
        ),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.put("/{code}/overrides", response_model=ApiResponse[dict[str, str]])
def upsert_calendar_override(
    code: str,
    body: CalendarOverrideRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[dict[str, str]]:
    """Create or update a holiday, exceptional closure, or special session override."""
    svc = MarketCalendarService()
    svc.seed_defaults(session)
    model = svc.upsert_override(
        session,
        MarketCalendarOverride(
            calendar_code=code.upper(),
            session_date=body.session_date,
            name=body.name,
            is_closed=body.is_closed,
            open_local=body.open_local,
            close_local=body.close_local,
            version=body.version,
        ),
    )
    AuditService().record(
        session,
        request_id=request_id,
        event_type="CALENDAR_OVERRIDE_UPSERTED",
        entity_type="calendar_override",
        entity_id=str(model.id),
        payload={"calendar_code": model.calendar_code, "session_date": str(model.session_date)},
    )
    return build_success_response(
        data={"id": str(model.id), "calendar_code": model.calendar_code},
        request_id=request_id,
        version=settings.APP_VERSION,
    )
