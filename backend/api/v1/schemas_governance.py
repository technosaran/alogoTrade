"""Pydantic v2 API schemas for Phase 5.5 research-to-paper promotion governance."""

from datetime import datetime
from decimal import Decimal
import uuid

from pydantic import BaseModel, Field

from backend.api.v1.schemas import StrictDecimal


class EligibilityPolicyRequest(BaseModel):
    max_validation_age_hours: int = Field(default=168, ge=1, le=720)
    require_walk_forward: bool = True
    min_oos_windows: int = Field(default=2, ge=1, le=50)
    require_valid_dataset: bool = True
    require_verified_calendar: bool = True
    require_slippage_above_zero: bool = False
    max_drawdown_pct: StrictDecimal | None = Field(
        default=Decimal("35"), gt=Decimal("0"), le=Decimal("100")
    )
    max_annualized_volatility_pct: StrictDecimal | None = Field(
        default=Decimal("60"), gt=Decimal("0"), le=Decimal("500")
    )
    min_sharpe_ratio: StrictDecimal | None = Field(
        default=None, ge=Decimal("-10"), le=Decimal("20")
    )
    min_calmar_ratio: StrictDecimal | None = Field(
        default=None, ge=Decimal("-10"), le=Decimal("50")
    )
    min_oos_return_pct: StrictDecimal | None = Field(
        default=None, ge=Decimal("-100"), le=Decimal("10000")
    )
    require_monte_carlo: bool = False
    require_bootstrap: bool = False
    max_mc_ruin_probability: StrictDecimal | None = Field(
        default=Decimal("0.25"), ge=Decimal("0"), le=Decimal("1")
    )
    require_overfitting_check: bool = False
    max_pbo: StrictDecimal | None = Field(default=Decimal("0.50"), ge=Decimal("0"), le=Decimal("1"))
    min_dsr: StrictDecimal | None = Field(default=None, ge=Decimal("0"), le=Decimal("1"))
    require_sensitivity_check: bool = False
    require_portfolio_research: bool = False
    min_sample_bars: int = Field(default=60, ge=10, le=100000)
    min_trades_count: int = Field(default=5, ge=0, le=10000)
    max_position_pct_limit: StrictDecimal = Field(
        default=Decimal("1.00"), gt=Decimal("0"), le=Decimal("1.00")
    )
    max_capital_allocation_pct_limit: StrictDecimal = Field(
        default=Decimal("1.00"), gt=Decimal("0"), le=Decimal("1.00")
    )


class CreateStrategyVersionRequest(BaseModel):
    backtest_run_id: uuid.UUID
    created_by: str | None = Field(default=None, min_length=2, max_length=64)
    version_tag: str | None = Field(default=None, max_length=64)
    walk_forward_experiment_id: uuid.UUID | None = None
    monte_carlo_experiment_id: uuid.UUID | None = None
    bootstrap_experiment_id: uuid.UUID | None = None
    overfitting_experiment_id: uuid.UUID | None = None
    sensitivity_experiment_id: uuid.UUID | None = None
    portfolio_experiment_id: uuid.UUID | None = None
    idempotency_key: str | None = Field(default=None, max_length=128)


class EvaluateEligibilityRequest(BaseModel):
    actor: str | None = Field(default=None, min_length=2, max_length=64)
    policy: EligibilityPolicyRequest = Field(default_factory=EligibilityPolicyRequest)


class ReviewPromotionRequest(BaseModel):
    decision: str = Field(min_length=6, max_length=16)  # APPROVED | REJECTED
    reviewer_id: str | None = Field(default=None, max_length=64)
    reviewer_role: str | None = Field(default=None, max_length=32)
    approval_notes: str = Field(default="", max_length=1000)
    rejection_reason: str | None = Field(default=None, max_length=500)
    account_id: uuid.UUID | None = None
    starting_paper_capital: StrictDecimal | None = None
    slippage_bps: StrictDecimal | None = None
    max_participation_rate: StrictDecimal | None = None
    fee_schedule_code: str | None = Field(default=None, max_length=64)
    gap_policy: str = Field(default="REJECT_INCOMPLETE", max_length=32)
    override_warnings: bool = False
    idempotency_key: str | None = Field(default=None, max_length=128)


class DeploymentLifecycleRequest(BaseModel):
    actor: str | None = Field(default=None, max_length=64)
    reviewer_role: str | None = Field(default=None, max_length=32)
    reason: str = Field(default="Operator lifecycle update", min_length=1, max_length=500)
    session_name: str | None = Field(default=None, max_length=128)


class ControlledSnapshotRevisionRequest(BaseModel):
    reviewer_id: str | None = Field(default=None, max_length=64)
    reviewer_role: str | None = Field(default=None, max_length=32)
    starting_paper_capital: StrictDecimal
    slippage_bps: StrictDecimal | None = None
    max_participation_rate: StrictDecimal | None = None
    gap_policy: str | None = Field(default=None, max_length=32)
    reason: str = Field(min_length=3, max_length=500)


class RunValidationRequest(BaseModel):
    actor: str | None = Field(default=None, min_length=2, max_length=64)
    portfolio_experiment_id: uuid.UUID | None = None
    idempotency_key: str | None = Field(default=None, max_length=128)


class RevokePromotionRequest(BaseModel):
    actor: str | None = Field(default=None, min_length=2, max_length=64)
    reviewer_role: str | None = Field(default=None, max_length=32)
    reason: str = Field(min_length=3, max_length=500)


class InvalidateValidationRequest(BaseModel):
    actor: str | None = Field(default=None, min_length=2, max_length=64)
    reviewer_role: str | None = Field(default=None, max_length=32)
    reason: str = Field(min_length=3, max_length=500)


class ValidationRunResponse(BaseModel):
    id: uuid.UUID
    strategy_version_id: uuid.UUID
    strategy_id: str
    version_number: int
    config_hash_sha256: str
    backtest_run_id: uuid.UUID
    dataset_id: uuid.UUID
    dataset_checksum_sha256: str
    quant_engine_version: str
    reference_validation_version: str
    test_suite_id: str
    tolerance_profile: dict[str, object]
    validation_status: str
    failed_check_count: int
    total_check_count: int
    results_summary: dict[str, object]
    failure_reason: str | None
    validated_by: str
    validation_timestamp: datetime
    invalidated_reason: str | None
    invalidated_at: datetime | None
    created_at: datetime


class StrategyVersionResponse(BaseModel):
    id: uuid.UUID
    strategy_id: str
    version_number: int
    version_tag: str
    config_hash_sha256: str
    strategy_source_ref: str
    strategy_code_version: str
    parameters: dict[str, object]
    instrument_universe: list[dict[str, object]]
    market_region: str
    timeframe: str
    indicator_config: dict[str, object]
    entry_rules: str
    exit_rules: str
    position_sizing_rule: str
    risk_constraints_rule: str
    risk_config: dict[str, object]
    backtest_run_id: uuid.UUID
    walk_forward_experiment_id: uuid.UUID | None
    monte_carlo_experiment_id: uuid.UUID | None
    bootstrap_experiment_id: uuid.UUID | None
    overfitting_experiment_id: uuid.UUID | None
    sensitivity_experiment_id: uuid.UUID | None
    dataset_id: uuid.UUID
    dataset_version: int
    dataset_checksum_sha256: str
    data_provenance: dict[str, object]
    calendar_code: str
    calendar_verification_status: str
    calendar_provenance: dict[str, object]
    fee_schedule_code: str
    slippage_bps: str
    execution_assumptions: dict[str, object]
    is_locked: bool
    lifecycle_status: str
    created_by: str
    created_at: datetime


class StrategyPromotionResponse(BaseModel):
    id: uuid.UUID
    strategy_version_id: uuid.UUID
    current_state: str
    eligibility_status: str
    eligibility_policy: dict[str, object]
    eligibility_report: dict[str, object] | None
    reviewer_id: str | None
    reviewer_role: str | None
    approval_timestamp: datetime | None
    approval_decision: str | None
    approval_notes: str | None
    rejection_reason: str | None
    validation_evidence: dict[str, object] | None
    approved_risk_config: dict[str, object] | None
    created_at: datetime
    updated_at: datetime


class PaperDeploymentSnapshotResponse(BaseModel):
    id: uuid.UUID
    snapshot_version: int
    strategy_version_id: uuid.UUID
    promotion_id: uuid.UUID
    paper_session_id: uuid.UUID | None
    account_id: uuid.UUID
    instrument_id: uuid.UUID
    instrument_universe: list[dict[str, object]]
    parameters: dict[str, object]
    risk_config: dict[str, object]
    starting_paper_capital: str
    calendar_code: str
    calendar_verification_status: str
    fee_schedule_code: str
    execution_assumptions: dict[str, object]
    dataset_id: uuid.UUID
    dataset_version: int
    dataset_checksum_sha256: str
    session_config: dict[str, object]
    snapshot_checksum_sha256: str
    deployment_status: str
    approved_by: str
    approved_at: datetime
    created_at: datetime
    updated_at: datetime


class CreateVersionBundleResponse(BaseModel):
    version: StrategyVersionResponse
    promotion: StrategyPromotionResponse


class PromotionReviewBundleResponse(BaseModel):
    promotion: StrategyPromotionResponse
    snapshot: PaperDeploymentSnapshotResponse | None = None


class DeploymentActivationResponse(BaseModel):
    snapshot: PaperDeploymentSnapshotResponse
    paper_session_id: uuid.UUID
    paper_session_status: str


class PromotionAuditEventResponse(BaseModel):
    id: int
    promotion_id: uuid.UUID
    strategy_version_id: uuid.UUID
    from_state: str | None
    to_state: str
    action: str
    actor: str
    request_id: str
    reason: str
    evidence: dict[str, object]
    occurred_at: datetime
