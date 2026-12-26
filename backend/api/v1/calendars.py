"""Exchange trading calendar, verification provenance, and override API endpoints."""

from datetime import UTC, date, datetime
from typing import Annotated

from fastapi import APIRouter, Query

from backend.api.deps import AppSettings, DbSession, RequestId
from backend.api.v1.schemas import (
    CalendarImportRequest,
    CalendarImportResponse,
    CalendarOverrideRequest,
    CalendarOverrideResponse,
    CalendarStatusResponse,
    CalendarSummaryResponse,
    CalendarVerificationHistoryResponse,
)
from backend.core.domain import MarketCalendarOverride
from backend.core.exceptions import ResourceNotFoundError
from backend.core.responses import ApiResponse, build_success_response
from backend.market_data.calendars import DEFAULT_CALENDARS, MarketCalendarService
from backend.monitoring.audit import AuditService
from backend.storage.models.calendars import TradingCalendarModel

router = APIRouter(prefix="/calendars", tags=["calendars"])


@router.get("", response_model=ApiResponse[list[CalendarSummaryResponse]])
def list_calendars(
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[list[CalendarSummaryResponse]]:
    """List persisted exchange trading calendars read-only (with sample fallback if empty)."""
    svc = MarketCalendarService()
    rows = svc.list_calendars(session)
    if not rows:
        now_utc = datetime.now(UTC)
        rows = [
            TradingCalendarModel(
                code=spec.code,
                exchange=spec.exchange,
                timezone=spec.timezone,
                session_open_local=spec.session_open_local,
                session_close_local=spec.session_close_local,
                trading_weekdays=list(spec.trading_weekdays),
                version=spec.version,
                verification_status=spec.verification_status,
                coverage_start_date=spec.coverage_start_date,
                coverage_end_date=spec.coverage_end_date,
                source_name="bundled_sample_default",
                imported_at=now_utc,
                updated_at=now_utc,
            )
            for spec in DEFAULT_CALENDARS
        ]
    return build_success_response(
        data=[
            CalendarSummaryResponse(
                code=c.code,
                exchange=c.exchange,
                timezone=c.timezone,
                session_open_local=c.session_open_local,
                session_close_local=c.session_close_local,
                version=c.version,
                coverage_start_date=c.coverage_start_date,
                coverage_end_date=c.coverage_end_date,
                verification_status=c.verification_status,
                source_name=c.source_name,
                source_url=c.source_url,
                document_reference=c.document_reference,
                source_document_checksum=c.source_document_checksum,
                verification_method=c.verification_method,
                verified_at=c.verified_at,
                verification_expires_at=c.verification_expires_at,
                imported_at=c.imported_at,
                imported_by=c.imported_by,
                verified_by=c.verified_by,
                status_change_reason=c.status_change_reason,
                updated_at=c.updated_at,
            )
            for c in rows
        ],
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.get(
    "/{code}/history", response_model=ApiResponse[list[CalendarVerificationHistoryResponse]]
)
def get_calendar_verification_history(
    code: str,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> ApiResponse[list[CalendarVerificationHistoryResponse]]:
    """Return immutable verification status history and provenance transitions for a calendar."""
    svc = MarketCalendarService()
    try:
        history = svc.list_verification_history(session, code, limit=limit)
    except ResourceNotFoundError:
        if any(spec.code == code.strip().upper() for spec in DEFAULT_CALENDARS):
            history = []
        else:
            raise
    return build_success_response(
        data=[
            CalendarVerificationHistoryResponse(
                id=h.id,
                calendar_code=h.calendar_code,
                calendar_version=h.calendar_version,
                previous_status=h.previous_status,
                new_status=h.new_status,
                coverage_start_date=h.coverage_start_date,
                coverage_end_date=h.coverage_end_date,
                source_name=h.source_name,
                source_url=h.source_url,
                document_reference=h.document_reference,
                source_document_checksum=h.source_document_checksum,
                verification_method=h.verification_method,
                actor=h.actor,
                reason=h.reason,
                imported_at=h.imported_at,
                verified_at=h.verified_at,
                verification_expires_at=h.verification_expires_at,
                recorded_at=h.recorded_at,
            )
            for h in history
        ],
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.get("/{code}/status", response_model=ApiResponse[CalendarStatusResponse])
def get_calendar_status(
    code: str,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    at: datetime | None = None,
    require_verified: bool = False,
    require_complete: bool = False,
) -> ApiResponse[CalendarStatusResponse]:
    """Evaluate whether an exchange calendar is open at the specified UTC timestamp."""
    svc = MarketCalendarService()
    enforce_verified = require_verified or require_complete
    if session.get(TradingCalendarModel, code.strip().upper()) is None:
        default_spec = next(
            (spec for spec in DEFAULT_CALENDARS if spec.code == code.strip().upper()),
            None,
        )
        if default_spec is None:
            raise ResourceNotFoundError(f"Trading calendar '{code}' not found.")
        utc_ts = (
            (at.astimezone(UTC) if at.tzinfo else at.replace(tzinfo=UTC))
            if at
            else datetime.now(UTC)
        )
        return build_success_response(
            data=CalendarStatusResponse(
                calendar_code=default_spec.code,
                exchange=default_spec.exchange,
                timezone=default_spec.timezone,
                calendar_version=default_spec.version,
                evaluated_at_utc=utc_ts,
                local_timestamp=utc_ts,
                is_open=False,
                reason=(
                    f"Trading calendar '{default_spec.code}' is not seeded in database yet; "
                    "failing closed read-only."
                ),
                session_open_local=None,
                session_close_local=None,
                override_name=None,
                verification_status=default_spec.verification_status,
                completeness_status=default_spec.verification_status,
                coverage_known=False,
                override_type=None,
                source_name="bundled_sample_default",
                verification_method=None,
                verified_at=None,
                verification_expires_at=None,
                verified_for_market_hours=False,
            ),
            request_id=request_id,
            version=settings.APP_VERSION,
        )
    status_obj = svc.evaluate_session(
        session, code, at_utc=at, require_verified_coverage=enforce_verified
    )
    cal_model = svc.get_calendar(session, code)
    verified_ok, _ = svc.check_verified_evidence(
        session, cal_model, as_of_utc=status_obj.evaluated_at_utc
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
            verification_status=status_obj.verification_status,
            completeness_status=status_obj.verification_status,
            coverage_known=status_obj.coverage_known,
            override_type=status_obj.override_type,
            source_name=status_obj.source_name,
            verification_method=status_obj.verification_method,
            verified_at=status_obj.verified_at,
            verification_expires_at=status_obj.verification_expires_at,
            verified_for_market_hours=verified_ok and status_obj.coverage_known,
        ),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.get("/{code}/overrides", response_model=ApiResponse[list[CalendarOverrideResponse]])
def list_calendar_overrides(
    code: str,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    start_date: date | None = None,
    end_date: date | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 200,
) -> ApiResponse[list[CalendarOverrideResponse]]:
    """List persisted calendar holiday, early close, and special session overrides."""
    svc = MarketCalendarService()
    svc.seed_defaults(session)
    rows = svc.list_overrides(
        session,
        code,
        start_date=start_date,
        end_date=end_date,
        limit=limit,
    )
    return build_success_response(
        data=[CalendarOverrideResponse.model_validate(r, from_attributes=True) for r in rows],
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
        actor=f"api:{request_id}",
    )
    cal = svc.get_calendar(session, code)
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
            "verification_status": cal.verification_status,
        },
    )
    return build_success_response(
        data={
            "id": str(model.id),
            "calendar_code": model.calendar_code,
            "verification_status": cal.verification_status,
        },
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
    """Import a manual exchange holiday schedule as USER_ATTESTED (never self-verified)."""
    svc = MarketCalendarService()
    svc.seed_defaults(session)
    requested_status = (
        body.completeness_status
        if body.completeness_status is not None
        else body.verification_status
    )
    summary = svc.import_overrides_from_payload(
        session,
        calendar_code=code.upper(),
        fmt=body.format,
        payload_text=body.payload_text,
        version=body.version,
        coverage_start_date=body.coverage_start_date,
        coverage_end_date=body.coverage_end_date,
        source_name=body.source_name,
        source_url=body.source_url,
        document_reference=body.document_reference,
        source_document_checksum=body.source_document_checksum,
        actor=body.actor,
        reason=body.reason,
        verification_status=requested_status,
        verification_source=body.verification_source,
    )
    AuditService().record(
        session,
        request_id=request_id,
        event_type="CALENDAR_SCHEDULE_IMPORTED",
        entity_type="trading_calendar",
        entity_id=summary.calendar_code,
        actor=summary.imported_by,
        payload={
            "version": summary.version,
            "previous_status": summary.previous_status,
            "verification_status": summary.verification_status,
            "coverage_start_date": str(summary.coverage_start_date),
            "coverage_end_date": str(summary.coverage_end_date),
            "overrides_upserted": summary.overrides_upserted,
            "source_name": summary.source_name,
            "source_url": summary.source_url,
            "document_reference": summary.document_reference,
            "source_document_checksum": summary.source_document_checksum,
            "verification_method": summary.verification_method,
        },
    )
    return build_success_response(
        data=CalendarImportResponse(
            calendar_code=summary.calendar_code,
            version=summary.version,
            previous_status=summary.previous_status,
            verification_status=summary.verification_status,
            coverage_start_date=summary.coverage_start_date,
            coverage_end_date=summary.coverage_end_date,
            overrides_upserted=summary.overrides_upserted,
            source_name=summary.source_name,
            source_url=summary.source_url,
            document_reference=summary.document_reference,
            source_document_checksum=summary.source_document_checksum,
            verification_method=summary.verification_method,
            imported_at=summary.imported_at,
            imported_by=summary.imported_by,
            reason=summary.reason,
            is_verified=False,
            verification_note=(
                "Manual calendar imports record USER_ATTESTED provenance and are refused by "
                "VERIFIED market-hours enforcement because no automated independent exchange "
                "calendar verification provider is implemented in Phase 2."
            ),
        ),
        request_id=request_id,
        version=settings.APP_VERSION,
    )
