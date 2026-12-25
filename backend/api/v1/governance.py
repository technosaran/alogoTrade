"""Phase 5.5 research-to-paper strategy promotion governance endpoints."""

from typing import Annotated
import uuid

from fastapi import APIRouter, Header, Query, status

from backend.api.deps import AppSettings, DbSession, RequestId
from backend.api.v1.schemas_governance import (
    ControlledSnapshotRevisionRequest,
    CreateStrategyVersionRequest,
    CreateVersionBundleResponse,
    DeploymentActivationResponse,
    DeploymentLifecycleRequest,
    EvaluateEligibilityRequest,
    InvalidateValidationRequest,
    PaperDeploymentSnapshotResponse,
    PromotionAuditEventResponse,
    PromotionReviewBundleResponse,
    ReviewPromotionRequest,
    RevokePromotionRequest,
    RunValidationRequest,
    StrategyPromotionResponse,
    StrategyVersionResponse,
    ValidationRunResponse,
)
from backend.core.exceptions import ResourceNotFoundError
from backend.core.money import format_decimal
from backend.core.responses import ApiResponse, build_success_response
from backend.execution.fees import FeeScheduleService
from backend.governance.eligibility import EligibilityPolicyConfig
from backend.governance.service import PromotionGovernanceService
from backend.market_data.calendars import MarketCalendarService
from backend.risk.policies import RiskPolicyService
from backend.storage.models.governance import (
    PaperDeploymentSnapshotModel,
    PromotionAuditEventModel,
    StrategyPromotionModel,
    StrategyVersionModel,
    ValidationRunModel,
)

router = APIRouter(prefix="/governance", tags=["governance-phase55"])


def _serialize_version(row: StrategyVersionModel) -> StrategyVersionResponse:
    return StrategyVersionResponse(
        id=row.id,
        strategy_id=row.strategy_id,
        version_number=row.version_number,
        version_tag=row.version_tag,
        config_hash_sha256=row.config_hash_sha256,
        strategy_source_ref=row.strategy_source_ref,
        strategy_code_version=row.strategy_code_version,
        parameters=dict(row.parameters_json or {}),
        instrument_universe=list(row.instrument_universe_json or []),
        market_region=row.market_region,
        timeframe=row.timeframe,
        indicator_config=dict(row.indicator_config_json or {}),
        entry_rules=row.entry_rules,
        exit_rules=row.exit_rules,
        position_sizing_rule=row.position_sizing_rule,
        risk_constraints_rule=row.risk_constraints_rule,
        risk_config=dict(row.risk_config_json or {}),
        backtest_run_id=row.backtest_run_id,
        walk_forward_experiment_id=row.walk_forward_experiment_id,
        monte_carlo_experiment_id=row.monte_carlo_experiment_id,
        bootstrap_experiment_id=row.bootstrap_experiment_id,
        overfitting_experiment_id=row.overfitting_experiment_id,
        sensitivity_experiment_id=row.sensitivity_experiment_id,
        dataset_id=row.dataset_id,
        dataset_version=row.dataset_version,
        dataset_checksum_sha256=row.dataset_checksum_sha256,
        data_provenance=dict(row.data_provenance_json or {}),
        calendar_code=row.calendar_code,
        calendar_verification_status=row.calendar_verification_status,
        calendar_provenance=dict(row.calendar_provenance_json or {}),
        fee_schedule_code=row.fee_schedule_code,
        slippage_bps=format_decimal(row.slippage_bps),
        execution_assumptions=dict(row.execution_assumptions_json or {}),
        is_locked=row.is_locked,
        lifecycle_status=row.lifecycle_status,
        created_by=row.created_by,
        created_at=row.created_at,
    )


def _serialize_promotion(row: StrategyPromotionModel) -> StrategyPromotionResponse:
    return StrategyPromotionResponse(
        id=row.id,
        strategy_version_id=row.strategy_version_id,
        current_state=row.current_state,
        eligibility_status=row.eligibility_status,
        eligibility_policy=dict(row.eligibility_policy_json or {}),
        eligibility_report=dict(row.eligibility_report_json)
        if row.eligibility_report_json is not None
        else None,
        reviewer_id=row.reviewer_id,
        reviewer_role=row.reviewer_role,
        approval_timestamp=row.approval_timestamp,
        approval_decision=row.approval_decision,
        approval_notes=row.approval_notes,
        rejection_reason=row.rejection_reason,
        validation_evidence=dict(row.validation_evidence_json)
        if row.validation_evidence_json is not None
        else None,
        approved_risk_config=dict(row.approved_risk_config_json)
        if row.approved_risk_config_json is not None
        else None,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _serialize_snapshot(row: PaperDeploymentSnapshotModel) -> PaperDeploymentSnapshotResponse:
    return PaperDeploymentSnapshotResponse(
        id=row.id,
        snapshot_version=row.snapshot_version,
        strategy_version_id=row.strategy_version_id,
        promotion_id=row.promotion_id,
        paper_session_id=row.paper_session_id,
        account_id=row.account_id,
        instrument_id=row.instrument_id,
        instrument_universe=list(row.instrument_universe_json or []),
        parameters=dict(row.parameters_json or {}),
        risk_config=dict(row.risk_config_json or {}),
        starting_paper_capital=format_decimal(row.starting_paper_capital),
        calendar_code=row.calendar_code,
        calendar_verification_status=row.calendar_verification_status,
        fee_schedule_code=row.fee_schedule_code,
        execution_assumptions=dict(row.execution_assumptions_json or {}),
        dataset_id=row.dataset_id,
        dataset_version=row.dataset_version,
        dataset_checksum_sha256=row.dataset_checksum_sha256,
        session_config=dict(row.session_config_json or {}),
        snapshot_checksum_sha256=row.snapshot_checksum_sha256,
        deployment_status=row.deployment_status,
        approved_by=row.approved_by,
        approved_at=row.approved_at,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _serialize_audit(row: PromotionAuditEventModel) -> PromotionAuditEventResponse:
    return PromotionAuditEventResponse(
        id=row.id,
        promotion_id=row.promotion_id,
        strategy_version_id=row.strategy_version_id,
        from_state=row.from_state,
        to_state=row.to_state,
        action=row.action,
        actor=row.actor,
        request_id=row.request_id,
        reason=row.reason,
        evidence=dict(row.evidence_json or {}),
        occurred_at=row.occurred_at,
    )


def _serialize_validation(row: ValidationRunModel) -> ValidationRunResponse:
    return ValidationRunResponse(
        id=row.id,
        strategy_version_id=row.strategy_version_id,
        strategy_id=row.strategy_id,
        version_number=row.version_number,
        config_hash_sha256=row.config_hash_sha256,
        backtest_run_id=row.backtest_run_id,
        dataset_id=row.dataset_id,
        dataset_checksum_sha256=row.dataset_checksum_sha256,
        quant_engine_version=row.quant_engine_version,
        reference_validation_version=row.reference_validation_version,
        test_suite_id=row.test_suite_id,
        tolerance_profile=dict(row.tolerance_profile_json or {}),
        validation_status=row.validation_status,
        failed_check_count=row.failed_check_count,
        total_check_count=row.total_check_count,
        results_summary=dict(row.results_summary_json or {}),
        failure_reason=row.failure_reason,
        validated_by=row.validated_by,
        validation_timestamp=row.validation_timestamp,
        invalidated_reason=row.invalidated_reason,
        invalidated_at=row.invalidated_at,
        created_at=row.created_at,
    )


@router.post(
    "/versions",
    response_model=ApiResponse[CreateVersionBundleResponse],
    status_code=status.HTTP_201_CREATED,
)
def create_strategy_version(
    body: CreateStrategyVersionRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    x_reviewer_token: Annotated[str | None, Header(alias="X-Reviewer-Token")] = None,
) -> ApiResponse[CreateVersionBundleResponse]:
    """Capture an immutable strategy version and DRAFT promotion record from research outputs."""
    MarketCalendarService().seed_defaults(session)
    FeeScheduleService().seed_defaults(session)
    RiskPolicyService().seed_default_policy(session)
    sv, promo = PromotionGovernanceService(settings=settings).create_strategy_version(
        session,
        backtest_run_id=body.backtest_run_id,
        created_by=body.created_by,
        provided_token=x_reviewer_token,
        version_tag=body.version_tag,
        walk_forward_experiment_id=body.walk_forward_experiment_id,
        monte_carlo_experiment_id=body.monte_carlo_experiment_id,
        bootstrap_experiment_id=body.bootstrap_experiment_id,
        overfitting_experiment_id=body.overfitting_experiment_id,
        sensitivity_experiment_id=body.sensitivity_experiment_id,
        portfolio_experiment_id=body.portfolio_experiment_id,
        idempotency_key=body.idempotency_key,
        request_id=request_id,
    )
    return build_success_response(
        data=CreateVersionBundleResponse(
            version=_serialize_version(sv),
            promotion=_serialize_promotion(promo),
        ),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.get("/versions", response_model=ApiResponse[list[StrategyVersionResponse]])
def list_strategy_versions(
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[list[StrategyVersionResponse]]:
    rows = PromotionGovernanceService(settings=settings).list_versions(session)
    return build_success_response(
        data=[_serialize_version(r) for r in rows],
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.get("/versions/{version_id}", response_model=ApiResponse[StrategyVersionResponse])
def get_strategy_version(
    version_id: uuid.UUID,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[StrategyVersionResponse]:
    row = session.get(StrategyVersionModel, version_id)
    if row is None:
        raise ResourceNotFoundError(f"Strategy version '{version_id}' not found.")
    return build_success_response(
        data=_serialize_version(row),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.get("/promotions", response_model=ApiResponse[list[StrategyPromotionResponse]])
def list_promotions(
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[list[StrategyPromotionResponse]]:
    rows = PromotionGovernanceService(settings=settings).list_promotions(session)
    return build_success_response(
        data=[_serialize_promotion(r) for r in rows],
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.get("/promotions/{promotion_id}", response_model=ApiResponse[StrategyPromotionResponse])
def get_promotion(
    promotion_id: uuid.UUID,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[StrategyPromotionResponse]:
    row = session.get(StrategyPromotionModel, promotion_id)
    if row is None:
        raise ResourceNotFoundError(f"Strategy promotion '{promotion_id}' not found.")
    return build_success_response(
        data=_serialize_promotion(row),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.post(
    "/promotions/{promotion_id}/evaluate",
    response_model=ApiResponse[StrategyPromotionResponse],
)
def evaluate_promotion_eligibility(
    promotion_id: uuid.UUID,
    body: EvaluateEligibilityRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    x_reviewer_token: Annotated[str | None, Header(alias="X-Reviewer-Token")] = None,
) -> ApiResponse[StrategyPromotionResponse]:
    """Run configurable research eligibility checks without auto-approving."""
    p_req = body.policy
    pol = EligibilityPolicyConfig(
        max_validation_age_hours=p_req.max_validation_age_hours,
        require_walk_forward=p_req.require_walk_forward,
        min_oos_windows=p_req.min_oos_windows,
        require_valid_dataset=p_req.require_valid_dataset,
        require_verified_calendar=p_req.require_verified_calendar,
        require_slippage_above_zero=p_req.require_slippage_above_zero,
        max_drawdown_pct=p_req.max_drawdown_pct,
        max_annualized_volatility_pct=p_req.max_annualized_volatility_pct,
        min_sharpe_ratio=p_req.min_sharpe_ratio,
        min_calmar_ratio=p_req.min_calmar_ratio,
        min_oos_return_pct=p_req.min_oos_return_pct,
        require_monte_carlo=p_req.require_monte_carlo,
        require_bootstrap=p_req.require_bootstrap,
        max_mc_ruin_probability=p_req.max_mc_ruin_probability,
        require_overfitting_check=p_req.require_overfitting_check,
        max_pbo=p_req.max_pbo,
        min_dsr=p_req.min_dsr,
        require_sensitivity_check=p_req.require_sensitivity_check,
        require_portfolio_research=p_req.require_portfolio_research,
        min_sample_bars=p_req.min_sample_bars,
        min_trades_count=p_req.min_trades_count,
        max_position_pct_limit=p_req.max_position_pct_limit,
        max_capital_allocation_pct_limit=p_req.max_capital_allocation_pct_limit,
    )
    promo, _ = PromotionGovernanceService(settings=settings).evaluate_eligibility(
        session,
        promotion_id,
        policy=pol,
        actor=body.actor,
        provided_token=x_reviewer_token,
        request_id=request_id,
    )
    return build_success_response(
        data=_serialize_promotion(promo),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.post(
    "/promotions/{promotion_id}/review",
    response_model=ApiResponse[PromotionReviewBundleResponse],
)
def review_promotion(
    promotion_id: uuid.UUID,
    body: ReviewPromotionRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    x_reviewer_token: Annotated[str | None, Header(alias="X-Reviewer-Token")] = None,
) -> ApiResponse[PromotionReviewBundleResponse]:
    """Human approval or rejection creating an immutable PaperDeploymentSnapshot when approved."""
    MarketCalendarService().seed_defaults(session)
    FeeScheduleService().seed_defaults(session)
    RiskPolicyService().seed_default_policy(session)
    promo, snap = PromotionGovernanceService(settings=settings).review_promotion(
        session,
        promotion_id,
        decision=body.decision,
        reviewer_id=body.reviewer_id,
        reviewer_role=body.reviewer_role,
        provided_token=x_reviewer_token,
        approval_notes=body.approval_notes,
        rejection_reason=body.rejection_reason,
        account_id=body.account_id,
        starting_paper_capital=body.starting_paper_capital,
        slippage_bps=body.slippage_bps,
        max_participation_rate=body.max_participation_rate,
        fee_schedule_code=body.fee_schedule_code,
        gap_policy=body.gap_policy,
        override_warnings=body.override_warnings,
        idempotency_key=body.idempotency_key,
        request_id=request_id,
    )
    return build_success_response(
        data=PromotionReviewBundleResponse(
            promotion=_serialize_promotion(promo),
            snapshot=_serialize_snapshot(snap) if snap is not None else None,
        ),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.post(
    "/versions/{version_id}/validate",
    response_model=ApiResponse[ValidationRunResponse],
    status_code=status.HTTP_201_CREATED,
)
def run_version_validation(
    version_id: uuid.UUID,
    body: RunValidationRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    x_reviewer_token: Annotated[str | None, Header(alias="X-Reviewer-Token")] = None,
) -> ApiResponse[ValidationRunResponse]:
    """Execute independent quant reference verification and persist ValidationRunModel."""
    val_run = PromotionGovernanceService(settings=settings).run_independent_validation(
        session,
        version_id,
        actor=body.actor,
        provided_token=x_reviewer_token,
        portfolio_experiment_id=body.portfolio_experiment_id,
        idempotency_key=body.idempotency_key,
        request_id=request_id,
    )
    return build_success_response(
        data=_serialize_validation(val_run),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.get("/validations", response_model=ApiResponse[list[ValidationRunResponse]])
def list_validations(
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    strategy_version_id: Annotated[uuid.UUID | None, Query()] = None,
) -> ApiResponse[list[ValidationRunResponse]]:
    rows = PromotionGovernanceService(settings=settings).list_validations(
        session, strategy_version_id=strategy_version_id
    )
    return build_success_response(
        data=[_serialize_validation(r) for r in rows],
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.post(
    "/validations/{validation_run_id}/invalidate",
    response_model=ApiResponse[ValidationRunResponse],
)
def invalidate_validation_run(
    validation_run_id: uuid.UUID,
    body: InvalidateValidationRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    x_reviewer_token: Annotated[str | None, Header(alias="X-Reviewer-Token")] = None,
) -> ApiResponse[ValidationRunResponse]:
    """Explicitly invalidate a PASSED ValidationRunModel cleanly (authenticated)."""
    row = PromotionGovernanceService(settings=settings).invalidate_validation(
        session,
        validation_run_id,
        reason=body.reason,
        actor=body.actor,
        reviewer_role=body.reviewer_role,
        provided_token=x_reviewer_token,
        request_id=request_id,
    )
    return build_success_response(
        data=_serialize_validation(row),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.post(
    "/promotions/{promotion_id}/revoke",
    response_model=ApiResponse[StrategyPromotionResponse],
)
def revoke_promotion(
    promotion_id: uuid.UUID,
    body: RevokePromotionRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    x_reviewer_token: Annotated[str | None, Header(alias="X-Reviewer-Token")] = None,
) -> ApiResponse[StrategyPromotionResponse]:
    """Revoke an approved/paused promotion and archive its deployment snapshots."""
    promo = PromotionGovernanceService(settings=settings).revoke_promotion(
        session,
        promotion_id,
        reason=body.reason,
        actor=body.actor,
        reviewer_role=body.reviewer_role,
        provided_token=x_reviewer_token,
        request_id=request_id,
    )
    return build_success_response(
        data=_serialize_promotion(promo),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.post(
    "/promotions/{promotion_id}/archive",
    response_model=ApiResponse[StrategyPromotionResponse],
)
def archive_promotion(
    promotion_id: uuid.UUID,
    body: DeploymentLifecycleRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    x_reviewer_token: Annotated[str | None, Header(alias="X-Reviewer-Token")] = None,
) -> ApiResponse[StrategyPromotionResponse]:
    """Stop bound paper sessions cleanly and archive promotion (authenticated)."""
    promo = PromotionGovernanceService(settings=settings).archive_paper_deployment(
        session,
        promotion_id,
        actor=body.actor,
        reviewer_role=body.reviewer_role,
        provided_token=x_reviewer_token,
        reason=body.reason,
        request_id=request_id,
    )
    return build_success_response(
        data=_serialize_promotion(promo),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.get("/deployments", response_model=ApiResponse[list[PaperDeploymentSnapshotResponse]])
def list_deployments(
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[list[PaperDeploymentSnapshotResponse]]:
    rows = PromotionGovernanceService(settings=settings).list_snapshots(session)
    return build_success_response(
        data=[_serialize_snapshot(r) for r in rows],
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.post(
    "/deployments/{snapshot_id}/activate",
    response_model=ApiResponse[DeploymentActivationResponse],
)
def activate_deployment(
    snapshot_id: uuid.UUID,
    body: DeploymentLifecycleRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    x_reviewer_token: Annotated[str | None, Header(alias="X-Reviewer-Token")] = None,
) -> ApiResponse[DeploymentActivationResponse]:
    """Create and start an isolated simulated paper session from an approved snapshot."""
    RiskPolicyService().seed_default_policy(session)
    snap, ps = PromotionGovernanceService(settings=settings).activate_paper_deployment(
        session,
        snapshot_id,
        actor=body.actor,
        reviewer_role=body.reviewer_role,
        provided_token=x_reviewer_token,
        session_name=body.session_name,
        request_id=request_id,
    )
    return build_success_response(
        data=DeploymentActivationResponse(
            snapshot=_serialize_snapshot(snap),
            paper_session_id=ps.id,
            paper_session_status=ps.status,
        ),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.post(
    "/deployments/{snapshot_id}/pause",
    response_model=ApiResponse[PaperDeploymentSnapshotResponse],
)
def pause_deployment(
    snapshot_id: uuid.UUID,
    body: DeploymentLifecycleRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    x_reviewer_token: Annotated[str | None, Header(alias="X-Reviewer-Token")] = None,
) -> ApiResponse[PaperDeploymentSnapshotResponse]:
    snap = PromotionGovernanceService(settings=settings).pause_paper_deployment(
        session,
        snapshot_id,
        actor=body.actor,
        reviewer_role=body.reviewer_role,
        provided_token=x_reviewer_token,
        reason=body.reason,
        request_id=request_id,
    )
    return build_success_response(
        data=_serialize_snapshot(snap),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.post(
    "/deployments/{snapshot_id}/resume",
    response_model=ApiResponse[PaperDeploymentSnapshotResponse],
)
def resume_deployment(
    snapshot_id: uuid.UUID,
    body: DeploymentLifecycleRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    x_reviewer_token: Annotated[str | None, Header(alias="X-Reviewer-Token")] = None,
) -> ApiResponse[PaperDeploymentSnapshotResponse]:
    RiskPolicyService().seed_default_policy(session)
    snap = PromotionGovernanceService(settings=settings).resume_paper_deployment(
        session,
        snapshot_id,
        actor=body.actor,
        reviewer_role=body.reviewer_role,
        provided_token=x_reviewer_token,
        reason=body.reason,
        request_id=request_id,
    )
    return build_success_response(
        data=_serialize_snapshot(snap),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.post(
    "/deployments/{snapshot_id}/revise",
    response_model=ApiResponse[PaperDeploymentSnapshotResponse],
    status_code=status.HTTP_201_CREATED,
)
def revise_deployment_snapshot(
    snapshot_id: uuid.UUID,
    body: ControlledSnapshotRevisionRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    x_reviewer_token: Annotated[str | None, Header(alias="X-Reviewer-Token")] = None,
) -> ApiResponse[PaperDeploymentSnapshotResponse]:
    """Create a controlled new immutable deployment snapshot version cleanly."""
    snap = PromotionGovernanceService(settings=settings).create_controlled_snapshot_revision(
        session,
        snapshot_id,
        reviewer_id=body.reviewer_id,
        reviewer_role=body.reviewer_role,
        provided_token=x_reviewer_token,
        starting_paper_capital=body.starting_paper_capital,
        slippage_bps=body.slippage_bps,
        max_participation_rate=body.max_participation_rate,
        gap_policy=body.gap_policy,
        reason=body.reason,
        request_id=request_id,
    )
    return build_success_response(
        data=_serialize_snapshot(snap),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.get("/deployments/{snapshot_id}/monitoring", response_model=ApiResponse[dict[str, object]])
def get_deployment_monitoring(
    snapshot_id: uuid.UUID,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[dict[str, object]]:
    """Return strategy-level monitoring strictly separating Backtest, OOS, and Paper metrics."""
    payload = PromotionGovernanceService(settings=settings).get_deployment_monitoring(
        session, snapshot_id
    )
    return build_success_response(
        data=payload,
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.get("/audit-events", response_model=ApiResponse[list[PromotionAuditEventResponse]])
def list_promotion_audit_events(
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    promotion_id: Annotated[uuid.UUID | None, Query()] = None,
) -> ApiResponse[list[PromotionAuditEventResponse]]:
    rows = PromotionGovernanceService(settings=settings).list_audit_events(
        session, promotion_id=promotion_id
    )
    return build_success_response(
        data=[_serialize_audit(r) for r in rows],
        request_id=request_id,
        version=settings.APP_VERSION,
    )
