"""Exchange trading calendar and holiday override API endpoints."""

from datetime import datetime

from fastapi import APIRouter

from backend.api.deps import AppSettings, DbSession, RequestId
from backend.api.v1.schemas import (
    CalendarImportRequest,
    CalendarImportResponse,
    CalendarOverrideRequest,
    CalendarStatusResponse,
)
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
    require_complete: bool = False,
) -> ApiResponse[CalendarStatusResponse]:
    """Evaluate whether an exchange calendar is open at the specified UTC timestamp."""
    svc = MarketCalendarService()
    svc.seed_defaults(session)
    status_obj = svc.evaluate_session(
        session, code, at_utc=at, require_complete_coverage=require_complete
    )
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
            completeness_status=status_obj.completeness_status,
            coverage_known=status_obj.coverage_known,
            override_type=status_obj.override_type,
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
    """Create or update a holiday, emergency closure, early close, or special session."""
    svc = MarketCalendarService()
    svc.seed_defaults(session)
    model = svc.upsert_override(
        session,
        MarketCalendarOverride(
            calendar_code=code.upper(),
            session_date=body.session_date,
            name=body.name,
            override_type=body.override_type,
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
        payload={
            "calendar_code": model.calendar_code,
            "session_date": str(model.session_date),
            "override_type": model.override_type,
        },
    )
    return build_success_response(
        data={"id": str(model.id), "calendar_code": model.calendar_code},
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.post("/{code}/import", response_model=ApiResponse[CalendarImportResponse])
def import_calendar_overrides(
    code: str,
    body: CalendarImportRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[CalendarImportResponse]:
    """Import verified calendar overrides and declare coverage dates for 2027+ maintenance."""
    svc = MarketCalendarService()
    svc.seed_defaults(session)
    summary = svc.import_overrides_from_payload(
        session,
        calendar_code=code.upper(),
        fmt=body.format,
        payload_text=body.payload_text,
        version=body.version,
        completeness_status=body.completeness_status,
        coverage_start_date=body.coverage_start_date,
        coverage_end_date=body.coverage_end_date,
        verification_source=body.verification_source,
    )
    AuditService().record(
        session,
        request_id=request_id,
        event_type="CALENDAR_SCHEDULE_IMPORTED",
        entity_type="trading_calendar",
        entity_id=summary.calendar_code,
        payload={
            "version": summary.version,
            "completeness_status": summary.completeness_status,
            "coverage_start_date": str(summary.coverage_start_date),
            "coverage_end_date": str(summary.coverage_end_date),
            "overrides_upserted": summary.overrides_upserted,
            "verification_source": summary.verification_source,
        },
    )
    return build_success_response(
        data=CalendarImportResponse(
            calendar_code=summary.calendar_code,
            version=summary.version,
            completeness_status=summary.completeness_status,
            coverage_start_date=summary.coverage_start_date,
            coverage_end_date=summary.coverage_end_date,
            overrides_upserted=summary.overrides_upserted,
            verification_source=summary.verification_source,
        ),
        request_id=request_id,
        version=settings.APP_VERSION,
    )
