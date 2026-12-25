"""Phase 3 paper trading sessions, event execution, and reconciliation endpoints."""

from datetime import datetime
from typing import Annotated
import uuid

from fastapi import APIRouter, Header, Query, status

from backend.api.deps import AppSettings, DbSession, RequestId
from backend.api.v1.schemas import (
    BarProcessingResponse,
    CreatePaperSessionRequest,
    PaperOperationsReportResponse,
    PaperSessionEventResponse,
    PaperSessionResponse,
    PaperSessionStopRequest,
    PaperSessionTransitionRequest,
    ProcessMarketBarRequest,
    ProcessPendingBarsRequest,
    ReconciliationRunResponse,
)
from backend.core.exceptions import ResourceNotFoundError
from backend.core.responses import ApiResponse, build_success_response
from backend.execution.fees import FeeScheduleService
from backend.execution.operations_report import PaperOperationsReportService
from backend.execution.paper_engine import BarProcessingResult, PaperTradingEngine
from backend.execution.reconciliation import ExecutionReconciliationService, ReconciliationReport
from backend.governance.service import PromotionGovernanceService
from backend.market_data.calendars import MarketCalendarService
from backend.risk.policies import RiskPolicyService
from backend.storage.models.paper_trading import (
    ExecutionReconciliationRunModel,
    PaperTradingSessionModel,
)

router = APIRouter(prefix="/paper-trading", tags=["paper-trading", "reconciliation"])


def _serialize_bar_result(res: BarProcessingResult) -> BarProcessingResponse:
    return BarProcessingResponse(
        session_id=res.session_id,
        bar_id=res.bar_id,
        bar_timestamp=res.bar_timestamp,
        status=res.status,
        idempotent_replay=res.idempotent_replay,
        gap_detected=res.gap_detected,
        orders_evaluated=res.orders_evaluated,
        orders_filled=res.orders_filled,
        orders_expired=res.orders_expired,
        strategy_orders_submitted=res.strategy_orders_submitted,
        summary=res.summary,
        order_outcomes=res.order_outcomes,
        gap_policy=res.gap_policy,
        execution_decision=res.execution_decision,
    )


def _serialize_reconciliation_report(rep: ReconciliationReport) -> ReconciliationRunResponse:
    return ReconciliationRunResponse(
        id=rep.id,
        account_id=rep.account_id,
        status=rep.status,
        orders_inspected=rep.orders_inspected,
        fills_inspected=rep.fills_inspected,
        positions_inspected=rep.positions_inspected,
        sessions_inspected=rep.sessions_inspected,
        ledger_balance=rep.ledger_balance,
        cash_balance=rep.cash_balance,
        reserved_cash=rep.reserved_cash,
        discrepancy_count=rep.discrepancy_count,
        discrepancies=rep.discrepancies,
        actions_taken=rep.actions_taken,
        occurred_at=rep.occurred_at,
    )


def _serialize_reconciliation_model(
    row: ExecutionReconciliationRunModel,
) -> ReconciliationRunResponse:
    return ReconciliationRunResponse(
        id=row.id,
        account_id=row.account_id,
        status=row.status,
        orders_inspected=row.orders_inspected,
        fills_inspected=row.fills_inspected,
        positions_inspected=row.positions_inspected,
        sessions_inspected=row.sessions_inspected,
        ledger_balance=row.ledger_balance,
        cash_balance=row.cash_balance,
        reserved_cash=row.reserved_cash,
        discrepancy_count=row.discrepancy_count,
        discrepancies=row.discrepancies_json,
        actions_taken=row.actions_taken_json,
        occurred_at=row.occurred_at,
    )


@router.post(
    "/sessions",
    response_model=ApiResponse[PaperSessionResponse],
    status_code=status.HTTP_201_CREATED,
)
def create_paper_session(
    body: CreatePaperSessionRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[PaperSessionResponse]:
    """Create a persistent paper trading session."""
    MarketCalendarService().seed_defaults(session)
    FeeScheduleService().seed_defaults(session)
    RiskPolicyService().seed_default_policy(session)
    created = PaperTradingEngine(settings=settings).create_session(
        session,
        name=body.name,
        account_id=body.account_id,
        instrument_id=body.instrument_id,
        strategy_id=body.strategy_id,
        strategy_params=body.strategy_params,
        timeframe=body.timeframe,
        slippage_bps=body.slippage_bps,
        max_participation_rate=body.max_participation_rate,
        fee_schedule_code=body.fee_schedule_code,
        gap_policy=body.gap_policy,
        request_id=request_id,
    )
    return build_success_response(
        data=PaperSessionResponse.model_validate(created, from_attributes=True),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.get("/sessions", response_model=ApiResponse[list[PaperSessionResponse]])
def list_paper_sessions(
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    account_id: uuid.UUID | None = None,
    session_status: Annotated[str | None, Query(alias="status")] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> ApiResponse[list[PaperSessionResponse]]:
    """List paper trading sessions with optional account and status filtering."""
    rows = PaperTradingEngine(settings=settings).list_sessions(
        session,
        account_id=account_id,
        status=session_status,
        limit=limit,
        offset=offset,
    )
    return build_success_response(
        data=[PaperSessionResponse.model_validate(r, from_attributes=True) for r in rows],
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.get("/sessions/{session_id}", response_model=ApiResponse[PaperSessionResponse])
def get_paper_session(
    session_id: uuid.UUID,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[PaperSessionResponse]:
    """Fetch a single paper trading session."""
    row = session.get(PaperTradingSessionModel, session_id)
    if row is None:
        raise ResourceNotFoundError(f"Paper trading session '{session_id}' not found.")
    return build_success_response(
        data=PaperSessionResponse.model_validate(row, from_attributes=True),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.post("/sessions/{session_id}/start", response_model=ApiResponse[PaperSessionResponse])
def start_paper_session(
    session_id: uuid.UUID,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[PaperSessionResponse]:
    """Start a paper trading session."""
    row = PaperTradingEngine(settings=settings).start_session(
        session, session_id, request_id=request_id
    )
    return build_success_response(
        data=PaperSessionResponse.model_validate(row, from_attributes=True),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.post("/sessions/{session_id}/pause", response_model=ApiResponse[PaperSessionResponse])
def pause_paper_session(
    session_id: uuid.UUID,
    body: PaperSessionTransitionRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[PaperSessionResponse]:
    """Pause a running paper trading session."""
    row = PaperTradingEngine(settings=settings).pause_session(
        session, session_id, reason=body.reason, request_id=request_id
    )
    return build_success_response(
        data=PaperSessionResponse.model_validate(row, from_attributes=True),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.post("/sessions/{session_id}/resume", response_model=ApiResponse[PaperSessionResponse])
def resume_paper_session(
    session_id: uuid.UUID,
    body: PaperSessionTransitionRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[PaperSessionResponse]:
    """Resume a paused paper trading session."""
    row = PaperTradingEngine(settings=settings).resume_session(
        session, session_id, reason=body.reason, request_id=request_id
    )
    return build_success_response(
        data=PaperSessionResponse.model_validate(row, from_attributes=True),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.post("/sessions/{session_id}/stop", response_model=ApiResponse[PaperSessionResponse])
def stop_paper_session(
    session_id: uuid.UUID,
    body: PaperSessionStopRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[PaperSessionResponse]:
    """Stop a paper trading session and optionally cancel its open orders."""
    row = PaperTradingEngine(settings=settings).stop_session(
        session,
        session_id,
        cancel_open_orders=body.cancel_open_orders,
        reason=body.reason,
        request_id=request_id,
    )
    return build_success_response(
        data=PaperSessionResponse.model_validate(row, from_attributes=True),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.get(
    "/sessions/{session_id}/events",
    response_model=ApiResponse[list[PaperSessionEventResponse]],
)
def list_paper_session_events(
    session_id: uuid.UUID,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    limit: Annotated[int, Query(ge=1, le=500)] = 200,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> ApiResponse[list[PaperSessionEventResponse]]:
    """Fetch immutable lifecycle and bar-processing history for a paper trading session."""
    events = PaperTradingEngine(settings=settings).list_session_events(
        session, session_id, limit=limit, offset=offset
    )
    return build_success_response(
        data=[PaperSessionEventResponse.model_validate(e, from_attributes=True) for e in events],
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.post(
    "/sessions/{session_id}/process-bar",
    response_model=ApiResponse[BarProcessingResponse],
)
def process_session_market_bar(
    session_id: uuid.UUID,
    body: ProcessMarketBarRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    x_reviewer_token: Annotated[str | None, Header(alias="X-Reviewer-Token")] = None,
) -> ApiResponse[BarProcessingResponse]:
    """Idempotently evaluate resting orders and optional strategy signals on a market bar."""
    MarketCalendarService().seed_defaults(session)
    FeeScheduleService().seed_defaults(session)
    RiskPolicyService().seed_default_policy(session)
    existing_sess = session.get(PaperTradingSessionModel, session_id)
    if existing_sess is not None and existing_sess.strategy_version_id is not None:
        PromotionGovernanceService(settings=settings).validate_reviewer_authorization(
            required_action="DEPLOYMENT_PAUSE",
            provided_token=x_reviewer_token,
        )
    result = PaperTradingEngine(settings=settings).process_market_bar_event(
        session,
        paper_session_id=session_id,
        bar_id=body.bar_id,
        as_of_utc=body.as_of_utc,
        generate_strategy_signal=body.generate_strategy_signal,
        request_id=request_id,
    )
    return build_success_response(
        data=_serialize_bar_result(result),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.post(
    "/sessions/{session_id}/process-pending",
    response_model=ApiResponse[list[BarProcessingResponse]],
)
def process_pending_session_bars(
    session_id: uuid.UUID,
    body: ProcessPendingBarsRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    x_reviewer_token: Annotated[str | None, Header(alias="X-Reviewer-Token")] = None,
) -> ApiResponse[list[BarProcessingResponse]]:
    """Chronologically process all newer persisted bars for a RUNNING paper session."""
    MarketCalendarService().seed_defaults(session)
    FeeScheduleService().seed_defaults(session)
    RiskPolicyService().seed_default_policy(session)
    existing_sess = session.get(PaperTradingSessionModel, session_id)
    if existing_sess is not None and existing_sess.strategy_version_id is not None:
        PromotionGovernanceService(settings=settings).validate_reviewer_authorization(
            required_action="DEPLOYMENT_PAUSE",
            provided_token=x_reviewer_token,
        )
    results = PaperTradingEngine(settings=settings).process_pending_bars(
        session,
        paper_session_id=session_id,
        as_of_utc=body.as_of_utc,
        limit=body.limit,
        request_id=request_id,
    )
    return build_success_response(
        data=[_serialize_bar_result(r) for r in results],
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.post(
    "/reconciliation/{account_id}",
    response_model=ApiResponse[ReconciliationRunResponse],
)
def run_account_reconciliation(
    account_id: uuid.UUID,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[ReconciliationRunResponse]:
    """Run read-only auditable reconciliation across orders, fills, positions, and ledger."""
    report = ExecutionReconciliationService(settings=settings).reconcile_account(
        session, account_id=account_id, persist=True, request_id=request_id
    )
    return build_success_response(
        data=_serialize_reconciliation_report(report),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.post(
    "/reconciliation/{account_id}/recover",
    response_model=ApiResponse[ReconciliationRunResponse],
)
def recover_account_execution_state(
    account_id: uuid.UUID,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[ReconciliationRunResponse]:
    """Safely recover interrupted intermediate orders and overdue DAY orders, then reconcile."""
    report = ExecutionReconciliationService(settings=settings).recover_interrupted_state(
        session, account_id=account_id, request_id=request_id
    )
    return build_success_response(
        data=_serialize_reconciliation_report(report),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.get("/reconciliation", response_model=ApiResponse[list[ReconciliationRunResponse]])
def list_reconciliation_runs(
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    account_id: uuid.UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> ApiResponse[list[ReconciliationRunResponse]]:
    """List persisted execution reconciliation and recovery reports."""
    rows = ExecutionReconciliationService(settings=settings).list_runs(
        session, account_id=account_id, limit=limit, offset=offset
    )
    return build_success_response(
        data=[_serialize_reconciliation_model(r) for r in rows],
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.get(
    "/accounts/{account_id}/operations-report",
    response_model=ApiResponse[PaperOperationsReportResponse],
)
def get_account_operations_report(
    account_id: uuid.UUID,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    as_of_utc: datetime | None = None,
) -> ApiResponse[PaperOperationsReportResponse]:
    """Return read-only Phase 6 paper portfolio monitoring, equity curve, risk, and reporting."""
    rep = PaperOperationsReportService(settings=settings).build_account_report(
        session, account_id=account_id, as_of_utc=as_of_utc
    )
    return build_success_response(
        data=PaperOperationsReportResponse.model_validate(rep, from_attributes=True),
        request_id=request_id,
        version=settings.APP_VERSION,
    )
