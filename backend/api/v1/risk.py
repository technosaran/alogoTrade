"""Risk policy configuration API endpoints."""

from typing import Annotated

from fastapi import APIRouter, Header
from sqlalchemy import select

from backend.api.deps import AppSettings, DbSession, RequestId
from backend.api.v1.schemas import RiskPolicyResponse, UpdateRiskPolicyRequest
from backend.core.responses import ApiResponse, build_success_response
from backend.governance.service import PromotionGovernanceService
from backend.monitoring.audit import AuditService
from backend.risk.policies import RiskPolicyService
from backend.storage.models.governance import (
    PaperDeploymentSnapshotModel,
    StrategyPromotionModel,
)

router = APIRouter(prefix="/risk", tags=["risk"])


@router.get("/policy", response_model=ApiResponse[RiskPolicyResponse])
def get_active_risk_policy(
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[RiskPolicyResponse]:
    """Return the currently active pre-trade risk policy."""
    svc = RiskPolicyService()
    svc.seed_default_policy(session)
    policy = svc.get_active_policy(session)
    return build_success_response(
        data=RiskPolicyResponse.model_validate(policy, from_attributes=True),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.put("/policy", response_model=ApiResponse[RiskPolicyResponse])
def update_active_risk_policy(
    body: UpdateRiskPolicyRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    x_reviewer_token: Annotated[str | None, Header(alias="X-Reviewer-Token")] = None,
) -> ApiResponse[RiskPolicyResponse]:
    """Update pre-trade risk policy parameters (long-only remains enforced)."""
    svc = RiskPolicyService()
    svc.seed_default_policy(session)
    current = svc.get_active_policy(session)

    # Require authenticated PORTFOLIO_MANAGER or RISK_REVIEWER credentials before clearing an
    # active emergency kill switch or weakening market-hours enforcement on live deployments.
    has_live_governed = (
        session.execute(
            select(StrategyPromotionModel.id)
            .where(
                StrategyPromotionModel.current_state.in_(
                    ("APPROVED_FOR_PAPER", "PAPER_ACTIVE", "PAPER_PAUSED")
                )
            )
            .limit(1)
        ).first()
        is not None
        or session.execute(
            select(PaperDeploymentSnapshotModel.id)
            .where(
                PaperDeploymentSnapshotModel.deployment_status.in_(
                    ("APPROVED_READY", "ACTIVE", "PAUSED")
                )
            )
            .limit(1)
        ).first()
        is not None
    )
    clearing_kill_switch = current.kill_switch_enabled and not body.kill_switch_enabled
    weakening_market_hours = current.enforce_market_hours and not body.enforce_market_hours
    weakening_limits = (
        body.max_order_notional > current.max_order_notional
        or body.max_position_pct > current.max_position_pct
        or body.max_daily_loss > current.max_daily_loss
        or body.max_open_orders > current.max_open_orders
    )
    auth_actor = "system_operator"
    if clearing_kill_switch or ((weakening_market_hours or weakening_limits) and has_live_governed):
        gov = PromotionGovernanceService(settings=settings)
        auth_actor, _ = gov.validate_reviewer_authorization(
            required_action="DEPLOYMENT_PAUSE",
            provided_token=x_reviewer_token,
        )

    policy = svc.update_active_policy(
        session,
        max_order_notional=body.max_order_notional,
        max_position_pct=body.max_position_pct,
        max_daily_loss=body.max_daily_loss,
        max_open_orders=body.max_open_orders,
        enforce_market_hours=body.enforce_market_hours,
        kill_switch_enabled=body.kill_switch_enabled,
    )
    AuditService().record(
        session,
        request_id=request_id,
        event_type="RISK_POLICY_UPDATED",
        entity_type="risk_policy",
        entity_id=str(policy.id),
        actor=auth_actor,
        payload={
            "max_order_notional": str(policy.max_order_notional),
            "max_position_pct": str(policy.max_position_pct),
            "enforce_market_hours": policy.enforce_market_hours,
            "kill_switch_enabled": policy.kill_switch_enabled,
        },
    )
    return build_success_response(
        data=RiskPolicyResponse.model_validate(policy, from_attributes=True),
        request_id=request_id,
        version=settings.APP_VERSION,
    )
