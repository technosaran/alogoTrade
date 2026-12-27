"""Phase 11 Paper Portfolio Lifecycle & Strategy Orchestration FastAPI endpoints."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated
import uuid

from fastapi import APIRouter, Header, Query, status

from backend.api.deps import AppSettings, DbSession, RequestId
from backend.api.v1.schemas_phase11 import (
    CreateAllocationDraftRequest,
    CreateRebalanceProposalRequest,
    EvaluateHealthRequest,
    ExecuteRebalanceProposalRequest,
    LifecycleActionRequest,
)
from backend.core.responses import ApiResponse, build_success_response
from backend.portfolio_lifecycle.rebalancer import PortfolioOrchestrationService
from backend.portfolio_lifecycle.service import PortfolioLifecycleService

router = APIRouter(prefix="/portfolio-lifecycle", tags=["portfolio-lifecycle"])


@router.get(
    "/accounts/{account_id}/allocations", response_model=ApiResponse[list[dict[str, object]]]
)
def list_allocation_versions(
    account_id: uuid.UUID,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[list[dict[str, object]]]:
    rows = PortfolioLifecycleService(settings=settings).list_allocation_versions(
        session, account_id
    )
    return build_success_response(data=rows, request_id=request_id, version=settings.APP_VERSION)


@router.post(
    "/accounts/{account_id}/allocations/draft",
    response_model=ApiResponse[dict[str, object]],
    status_code=status.HTTP_201_CREATED,
)
def create_allocation_draft(
    account_id: uuid.UUID,
    body: CreateAllocationDraftRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    x_reviewer_token: Annotated[str | None, Header(alias="X-Reviewer-Token")] = None,
) -> ApiResponse[dict[str, object]]:
    allocs = (
        [item.model_dump() for item in body.target_allocations]
        if body.target_allocations is not None
        else None
    )
    data = PortfolioLifecycleService(settings=settings).create_allocation_draft(
        session,
        account_id,
        version_label=body.version_label,
        strategy_evaluation_id=body.strategy_evaluation_id,
        construction_run_id=body.construction_run_id,
        strategy_version_id=body.strategy_version_id,
        target_allocations=allocs,
        cash_reserve_pct=body.cash_reserve_pct,
        max_gross_exposure_pct=body.max_gross_exposure_pct,
        reason=body.reason,
        created_by=body.created_by,
        provided_token=x_reviewer_token,
        idempotency_key=body.idempotency_key,
        request_id=request_id,
    )
    return build_success_response(data=data, request_id=request_id, version=settings.APP_VERSION)


@router.post(
    "/allocations/{version_id}/submit-review",
    response_model=ApiResponse[dict[str, object]],
)
def submit_allocation_for_review(
    version_id: uuid.UUID,
    body: LifecycleActionRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    x_reviewer_token: Annotated[str | None, Header(alias="X-Reviewer-Token")] = None,
) -> ApiResponse[dict[str, object]]:
    data = PortfolioLifecycleService(settings=settings).submit_for_review(
        session,
        version_id,
        reason=body.reason,
        provided_token=x_reviewer_token,
        request_id=request_id,
    )
    return build_success_response(data=data, request_id=request_id, version=settings.APP_VERSION)


@router.post("/allocations/{version_id}/approve", response_model=ApiResponse[dict[str, object]])
def approve_allocation_version(
    version_id: uuid.UUID,
    body: LifecycleActionRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    x_reviewer_token: Annotated[str | None, Header(alias="X-Reviewer-Token")] = None,
) -> ApiResponse[dict[str, object]]:
    data = PortfolioLifecycleService(settings=settings).approve_allocation(
        session,
        version_id,
        reason=body.reason,
        notes=body.notes,
        provided_token=x_reviewer_token,
        request_id=request_id,
    )
    return build_success_response(data=data, request_id=request_id, version=settings.APP_VERSION)


@router.post("/allocations/{version_id}/reject", response_model=ApiResponse[dict[str, object]])
def reject_allocation_version(
    version_id: uuid.UUID,
    body: LifecycleActionRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    x_reviewer_token: Annotated[str | None, Header(alias="X-Reviewer-Token")] = None,
) -> ApiResponse[dict[str, object]]:
    data = PortfolioLifecycleService(settings=settings).reject_allocation(
        session,
        version_id,
        reason=body.reason,
        provided_token=x_reviewer_token,
        request_id=request_id,
    )
    return build_success_response(data=data, request_id=request_id, version=settings.APP_VERSION)


@router.post("/allocations/{version_id}/activate", response_model=ApiResponse[dict[str, object]])
def activate_allocation_version(
    version_id: uuid.UUID,
    body: LifecycleActionRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    x_reviewer_token: Annotated[str | None, Header(alias="X-Reviewer-Token")] = None,
) -> ApiResponse[dict[str, object]]:
    data = PortfolioLifecycleService(settings=settings).activate_allocation(
        session,
        version_id,
        reason=body.reason,
        provided_token=x_reviewer_token,
        request_id=request_id,
    )
    return build_success_response(data=data, request_id=request_id, version=settings.APP_VERSION)


@router.post("/allocations/{version_id}/pause", response_model=ApiResponse[dict[str, object]])
def pause_allocation_version(
    version_id: uuid.UUID,
    body: LifecycleActionRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    x_reviewer_token: Annotated[str | None, Header(alias="X-Reviewer-Token")] = None,
) -> ApiResponse[dict[str, object]]:
    data = PortfolioLifecycleService(settings=settings).pause_allocation(
        session,
        version_id,
        reason=body.reason,
        provided_token=x_reviewer_token,
        request_id=request_id,
    )
    return build_success_response(data=data, request_id=request_id, version=settings.APP_VERSION)


@router.post("/allocations/{version_id}/retire", response_model=ApiResponse[dict[str, object]])
def retire_allocation_version(
    version_id: uuid.UUID,
    body: LifecycleActionRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    x_reviewer_token: Annotated[str | None, Header(alias="X-Reviewer-Token")] = None,
) -> ApiResponse[dict[str, object]]:
    data = PortfolioLifecycleService(settings=settings).retire_allocation(
        session,
        version_id,
        reason=body.reason,
        provided_token=x_reviewer_token,
        request_id=request_id,
    )
    return build_success_response(data=data, request_id=request_id, version=settings.APP_VERSION)


@router.get("/accounts/{account_id}/exposure", response_model=ApiResponse[dict[str, object]])
def get_account_exposure(
    account_id: uuid.UUID,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    allocation_version_id: uuid.UUID | None = None,
    as_of_utc: datetime | None = None,
) -> ApiResponse[dict[str, object]]:
    data = PortfolioLifecycleService(settings=settings).get_exposure_overview(
        session,
        account_id,
        allocation_version_id=allocation_version_id,
        as_of_utc=as_of_utc,
    )
    return build_success_response(data=data, request_id=request_id, version=settings.APP_VERSION)


@router.get("/accounts/{account_id}/proposals", response_model=ApiResponse[list[dict[str, object]]])
def list_rebalance_proposals(
    account_id: uuid.UUID,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[list[dict[str, object]]]:
    rows = PortfolioOrchestrationService(settings=settings).list_rebalance_proposals(
        session, account_id
    )
    return build_success_response(data=rows, request_id=request_id, version=settings.APP_VERSION)


@router.post(
    "/accounts/{account_id}/proposals",
    response_model=ApiResponse[dict[str, object]],
    status_code=status.HTTP_201_CREATED,
)
def create_rebalance_proposal(
    account_id: uuid.UUID,
    body: CreateRebalanceProposalRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    x_reviewer_token: Annotated[str | None, Header(alias="X-Reviewer-Token")] = None,
) -> ApiResponse[dict[str, object]]:
    data = PortfolioOrchestrationService(settings=settings).create_rebalance_proposal(
        session,
        account_id,
        allocation_version_id=body.allocation_version_id,
        proposal_name=body.proposal_name,
        rebalance_threshold_pct=body.rebalance_threshold_pct,
        min_trade_value=body.min_trade_value,
        slippage_bps=body.slippage_bps,
        max_position_pct=body.max_position_pct,
        max_sector_pct=body.max_sector_pct,
        fee_schedule_code=body.fee_schedule_code,
        as_of_utc=body.as_of_utc,
        provided_token=x_reviewer_token,
        idempotency_key=body.idempotency_key,
        request_id=request_id,
    )
    return build_success_response(data=data, request_id=request_id, version=settings.APP_VERSION)


@router.post("/proposals/{proposal_id}/approve", response_model=ApiResponse[dict[str, object]])
def approve_rebalance_proposal(
    proposal_id: uuid.UUID,
    body: LifecycleActionRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    x_reviewer_token: Annotated[str | None, Header(alias="X-Reviewer-Token")] = None,
) -> ApiResponse[dict[str, object]]:
    data = PortfolioOrchestrationService(settings=settings).approve_rebalance_proposal(
        session,
        proposal_id,
        reason=body.reason,
        notes=body.notes,
        provided_token=x_reviewer_token,
        request_id=request_id,
    )
    return build_success_response(data=data, request_id=request_id, version=settings.APP_VERSION)


@router.post("/proposals/{proposal_id}/reject", response_model=ApiResponse[dict[str, object]])
def reject_rebalance_proposal(
    proposal_id: uuid.UUID,
    body: LifecycleActionRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    x_reviewer_token: Annotated[str | None, Header(alias="X-Reviewer-Token")] = None,
) -> ApiResponse[dict[str, object]]:
    data = PortfolioOrchestrationService(settings=settings).reject_rebalance_proposal(
        session,
        proposal_id,
        reason=body.reason,
        provided_token=x_reviewer_token,
        request_id=request_id,
    )
    return build_success_response(data=data, request_id=request_id, version=settings.APP_VERSION)


@router.post("/proposals/{proposal_id}/execute", response_model=ApiResponse[dict[str, object]])
def execute_rebalance_proposal(
    proposal_id: uuid.UUID,
    body: ExecuteRebalanceProposalRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    x_reviewer_token: Annotated[str | None, Header(alias="X-Reviewer-Token")] = None,
) -> ApiResponse[dict[str, object]]:
    data = PortfolioOrchestrationService(settings=settings).execute_rebalance_proposal(
        session,
        proposal_id,
        simulate_fill=body.simulate_fill,
        reference_timeframe=body.reference_timeframe,
        provided_token=x_reviewer_token,
        request_id=request_id,
    )
    return build_success_response(data=data, request_id=request_id, version=settings.APP_VERSION)


@router.get("/accounts/{account_id}/health", response_model=ApiResponse[list[dict[str, object]]])
def list_portfolio_health_checks(
    account_id: uuid.UUID,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
) -> ApiResponse[list[dict[str, object]]]:
    rows = PortfolioOrchestrationService(settings=settings).list_health_checks(
        session, account_id, limit=limit
    )
    return build_success_response(data=rows, request_id=request_id, version=settings.APP_VERSION)


@router.post(
    "/accounts/{account_id}/health/evaluate",
    response_model=ApiResponse[dict[str, object]],
    status_code=status.HTTP_201_CREATED,
)
def evaluate_portfolio_health(
    account_id: uuid.UUID,
    body: EvaluateHealthRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[dict[str, object]]:
    data = PortfolioOrchestrationService(settings=settings).evaluate_portfolio_health(
        session,
        account_id,
        allocation_version_id=body.allocation_version_id,
        drift_warn_pct=body.drift_warn_pct,
        drift_breach_pct=body.drift_breach_pct,
        drawdown_warn_pct=body.drawdown_warn_pct,
        drawdown_breach_pct=body.drawdown_breach_pct,
        concentration_warn_pct=body.concentration_warn_pct,
        concentration_breach_pct=body.concentration_breach_pct,
        stale_allocation_days=body.stale_allocation_days,
        rejected_orders_warn_count=body.rejected_orders_warn_count,
        as_of_utc=body.as_of_utc,
        persist=body.persist,
        idempotency_key=body.idempotency_key,
    )
    return build_success_response(data=data, request_id=request_id, version=settings.APP_VERSION)


@router.post(
    "/accounts/{account_id}/health/{health_check_id}/acknowledge",
    response_model=ApiResponse[dict[str, object]],
)
def acknowledge_health_breach(
    account_id: uuid.UUID,
    health_check_id: uuid.UUID,
    body: LifecycleActionRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    x_reviewer_token: Annotated[str | None, Header(alias="X-Reviewer-Token")] = None,
) -> ApiResponse[dict[str, object]]:
    data = PortfolioOrchestrationService(settings=settings).acknowledge_health_breach(
        session,
        account_id,
        health_check_id,
        reason=body.reason,
        provided_token=x_reviewer_token,
        request_id=request_id,
    )
    return build_success_response(data=data, request_id=request_id, version=settings.APP_VERSION)


@router.get("/accounts/{account_id}/attribution", response_model=ApiResponse[dict[str, object]])
def get_portfolio_attribution(
    account_id: uuid.UUID,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    as_of_utc: datetime | None = None,
) -> ApiResponse[dict[str, object]]:
    data = PortfolioOrchestrationService(settings=settings).compute_portfolio_attribution(
        session, account_id, as_of_utc=as_of_utc
    )
    return build_success_response(data=data, request_id=request_id, version=settings.APP_VERSION)


@router.post("/accounts/{account_id}/reconcile", response_model=ApiResponse[dict[str, object]])
def run_lifecycle_reconciliation(
    account_id: uuid.UUID,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    x_reviewer_token: Annotated[str | None, Header(alias="X-Reviewer-Token")] = None,
) -> ApiResponse[dict[str, object]]:
    data = PortfolioOrchestrationService(settings=settings).run_lifecycle_reconciliation(
        session,
        account_id,
        provided_token=x_reviewer_token,
        request_id=request_id,
    )
    return build_success_response(data=data, request_id=request_id, version=settings.APP_VERSION)


@router.get(
    "/accounts/{account_id}/audit-events", response_model=ApiResponse[list[dict[str, object]]]
)
def list_lifecycle_audit_events(
    account_id: uuid.UUID,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
) -> ApiResponse[list[dict[str, object]]]:
    rows = PortfolioLifecycleService(settings=settings).list_audit_events(
        session, account_id, limit=limit
    )
    return build_success_response(data=rows, request_id=request_id, version=settings.APP_VERSION)
