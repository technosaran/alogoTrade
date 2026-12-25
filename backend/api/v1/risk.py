"""Risk policy configuration API endpoints."""

from fastapi import APIRouter

from backend.api.deps import AppSettings, DbSession, RequestId
from backend.api.v1.schemas import RiskPolicyResponse, UpdateRiskPolicyRequest
from backend.core.responses import ApiResponse, build_success_response
from backend.monitoring.audit import AuditService
from backend.risk.policies import RiskPolicyService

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
) -> ApiResponse[RiskPolicyResponse]:
    """Update pre-trade risk policy parameters (long-only remains enforced)."""
    svc = RiskPolicyService()
    svc.seed_default_policy(session)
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
