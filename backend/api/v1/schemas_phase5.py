"""Pydantic v2 API schemas for Phase 5 quantitative research and optimization."""

from datetime import date, datetime
from decimal import Decimal
from typing import Literal
import uuid

from pydantic import BaseModel, Field

from backend.api.v1.schemas import (
    BacktestRiskConfigRequest,
    CorporateActionRequest,
    StrictDecimal,
)


class ResearchExperimentResponse(BaseModel):
    id: uuid.UUID
    experiment_type: str
    name: str
    status: str
    strategy_id: str | None
    strategy_version: str | None
    dataset_id: uuid.UUID | None
    dataset_version: int | None
    dataset_checksum_sha256: str | None
    timeframe: str | None
    random_seed: int | None
    config: dict[str, object]
    assumptions: dict[str, object]
    summary: dict[str, object] | None
    warnings: list[str]
    error_message: str | None
    cancel_requested: bool
    progress_completed: int
    progress_total: int
    idempotency_key: str | None
    started_at: datetime | None
    completed_at: datetime | None
    created_at: datetime


class WalkForwardRequest(BaseModel):
    name: str = Field(default="Walk-Forward Validation", min_length=1, max_length=128)
    dataset_id: uuid.UUID
    strategy_id: str = Field(min_length=1, max_length=64)
    window_mode: Literal["ROLLING", "EXPANDING"] = "ROLLING"
    train_bars: int = Field(ge=5, le=20000)
    val_bars: int = Field(ge=3, le=10000)
    test_bars: int = Field(ge=2, le=10000)
    step_bars: int = Field(ge=1, le=10000)
    purge_bars: int = Field(default=0, ge=0, le=500)
    embargo_bars: int = Field(default=0, ge=0, le=500)
    warmup_bars: int = Field(default=0, ge=0, le=500)
    initial_capital: StrictDecimal = Decimal("100000.00")
    base_params: dict[str, object] | None = None
    candidate_params_list: list[dict[str, object]] | None = None
    axes: list["ParameterAxisRequest"] = Field(default_factory=list, max_length=10)
    search_method: Literal["GRID", "RANDOM"] = "GRID"
    max_trials: int = Field(default=50, ge=1, le=500)
    selection_objective: str = Field(default="BALANCED_SCORE", max_length=32)
    slippage_bps: StrictDecimal = Decimal("5")
    volume_impact_bps: StrictDecimal = Decimal("0")
    spread_bps: StrictDecimal = Decimal("0")
    execution_delay_bars: int = Field(default=0, ge=0, le=10)
    max_participation_rate: StrictDecimal = Decimal("0.10")
    risk_config: BacktestRiskConfigRequest | None = None
    gap_policy: Literal["REJECT_INCOMPLETE", "ALLOW_GAPS_EXPLICIT"] = "REJECT_INCOMPLETE"
    fee_schedule_code: str | None = None
    corporate_actions: list[CorporateActionRequest] = Field(default_factory=list)
    start_timestamp: datetime | None = None
    end_timestamp: datetime | None = None
    adjustment_mode: Literal["DATASET_DEFAULT", "CA_ADJUSTED"] = "DATASET_DEFAULT"
    ca_eligibility_policy: Literal["VERIFIED_ONLY", "INCLUDE_UNVERIFIED"] = "VERIFIED_ONLY"
    include_unverified_ca: bool = False
    include_dividend_adjustments: bool = False
    ca_cutoff_mode: Literal["POINT_IN_TIME", "CURRENT_RETROSPECTIVE"] = "POINT_IN_TIME"
    ca_cutoff_date: date | None = None
    rights_entitlement_policy: (
        Literal["SUBSCRIBE", "SELL_ENTITLEMENT", "EXPIRE", "IGNORE"] | None
    ) = None
    rights_entitlement_sale_price: StrictDecimal | None = None
    random_seed: int | None = None
    enforce_non_overlapping_oos: bool = False
    execution_mode: Literal["SYNC", "ASYNC"] = "SYNC"
    idempotency_key: str | None = Field(default=None, max_length=128)


class WalkForwardWindowResponse(BaseModel):
    window_index: int
    window_mode: str
    train_start: datetime
    train_end: datetime
    val_start: datetime
    val_end: datetime
    oos_start: datetime
    oos_end: datetime
    purge_bars: int
    embargo_bars: int
    warmup_bars: int
    selected_params: dict[str, object]
    selection_objective: str
    train_metrics: dict[str, object]
    val_metrics: dict[str, object]
    oos_metrics: dict[str, object]
    oos_initial_equity: StrictDecimal
    oos_final_equity: StrictDecimal
    oos_net_return_pct: StrictDecimal | None
    oos_trades_count: int
    insufficient_data: bool
    status: str


class WalkForwardRunResponse(BaseModel):
    experiment: ResearchExperimentResponse
    windows: list[WalkForwardWindowResponse]


class ParameterAxisRequest(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    values: list[int | str] = Field(default_factory=list)
    min_value: int | StrictDecimal | None = None
    max_value: int | StrictDecimal | None = None
    step: int | StrictDecimal | None = None


class OptimizationRequest(BaseModel):
    name: str = Field(default="Strategy Parameter Optimization", min_length=1, max_length=128)
    dataset_id: uuid.UUID
    strategy_id: str = Field(min_length=1, max_length=64)
    axes: list[ParameterAxisRequest] = Field(min_length=1, max_length=10)
    fixed_params: dict[str, object] | None = None
    search_method: Literal["GRID", "RANDOM"] = "GRID"
    selection_objective: str = Field(default="BALANCED_SCORE", max_length=32)
    max_trials: int = Field(default=50, ge=1, le=500)
    random_seed: int = 42
    train_ratio: StrictDecimal = Decimal("0.50")
    val_ratio: StrictDecimal = Decimal("0.25")
    oos_ratio: StrictDecimal = Decimal("0.25")
    purge_bars: int = Field(default=0, ge=0, le=500)
    embargo_bars: int = Field(default=0, ge=0, le=500)
    warmup_bars: int = Field(default=0, ge=0, le=500)
    evaluate_final_oos: bool = True
    initial_capital: StrictDecimal = Decimal("100000.00")
    slippage_bps: StrictDecimal = Decimal("5")
    volume_impact_bps: StrictDecimal = Decimal("0")
    spread_bps: StrictDecimal = Decimal("0")
    execution_delay_bars: int = Field(default=0, ge=0, le=10)
    max_participation_rate: StrictDecimal = Decimal("0.10")
    risk_config: BacktestRiskConfigRequest | None = None
    gap_policy: Literal["REJECT_INCOMPLETE", "ALLOW_GAPS_EXPLICIT"] = "REJECT_INCOMPLETE"
    fee_schedule_code: str | None = None
    corporate_actions: list[CorporateActionRequest] = Field(default_factory=list)
    start_timestamp: datetime | None = None
    end_timestamp: datetime | None = None
    adjustment_mode: Literal["DATASET_DEFAULT", "CA_ADJUSTED"] = "DATASET_DEFAULT"
    ca_eligibility_policy: Literal["VERIFIED_ONLY", "INCLUDE_UNVERIFIED"] = "VERIFIED_ONLY"
    include_unverified_ca: bool = False
    include_dividend_adjustments: bool = False
    ca_cutoff_mode: Literal["POINT_IN_TIME", "CURRENT_RETROSPECTIVE"] = "POINT_IN_TIME"
    ca_cutoff_date: date | None = None
    rights_entitlement_policy: (
        Literal["SUBSCRIBE", "SELL_ENTITLEMENT", "EXPIRE", "IGNORE"] | None
    ) = None
    rights_entitlement_sale_price: StrictDecimal | None = None
    execution_mode: Literal["SYNC", "ASYNC"] = "SYNC"
    idempotency_key: str | None = Field(default=None, max_length=128)


class OptimizationTrialResponse(BaseModel):
    trial_index: int
    params: dict[str, object]
    params_hash: str
    status: str
    train_score: StrictDecimal | None
    val_score: StrictDecimal | None
    train_metrics: dict[str, object] | None
    val_metrics: dict[str, object] | None
    is_selected: bool
    failure_reason: str | None


class OptimizationRunResponse(BaseModel):
    experiment: ResearchExperimentResponse
    trials: list[OptimizationTrialResponse]


class MonteCarloRequest(BaseModel):
    name: str = Field(default="Monte Carlo Robustness", min_length=1, max_length=128)
    backtest_run_id: uuid.UUID | None = None
    source_experiment_id: uuid.UUID | None = None
    trade_pnls: list[StrictDecimal] | None = Field(default=None, max_length=20000)
    bar_returns: list[StrictDecimal] | None = Field(default=None, max_length=50000)
    initial_capital: StrictDecimal | None = None
    simulations: int = Field(default=500, ge=50, le=10000)
    random_seed: int = Field(default=42, ge=0)
    ruin_drawdown_threshold_pct: StrictDecimal = Field(
        default=Decimal("40"), gt=Decimal("0"), lt=Decimal("100")
    )
    drawdown_limit_pct: StrictDecimal = Field(
        default=Decimal("20"), gt=Decimal("0"), lt=Decimal("100")
    )
    resample_mode: Literal["TRADES", "RETURNS", "BOTH"] = "BOTH"
    block_size: int = Field(default=1, ge=1, le=60)
    idempotency_key: str | None = Field(default=None, max_length=128)


class BootstrapRequest(BaseModel):
    name: str = Field(default="Bootstrap Confidence Intervals", min_length=1, max_length=128)
    backtest_run_id: uuid.UUID | None = None
    source_experiment_id: uuid.UUID | None = None
    trade_pnls: list[StrictDecimal] | None = Field(default=None, max_length=20000)
    bar_returns: list[StrictDecimal] | None = Field(default=None, max_length=50000)
    resamples: int = Field(default=1000, ge=100, le=10000)
    confidence_level: StrictDecimal = Field(
        default=Decimal("0.95"), gt=Decimal("0.50"), lt=Decimal("1.00")
    )
    block_size: int = Field(default=1, ge=1, le=60)
    random_seed: int = Field(default=42, ge=0)
    idempotency_key: str | None = Field(default=None, max_length=128)


class SensitivityRequest(BaseModel):
    name: str = Field(default="Parameter Sensitivity Analysis", min_length=1, max_length=128)
    dataset_id: uuid.UUID
    strategy_id: str = Field(min_length=1, max_length=64)
    base_params: dict[str, object]
    parameter_name: str = Field(min_length=1, max_length=64)
    candidate_values: list[int | StrictDecimal | str] = Field(min_length=1, max_length=100)
    secondary_parameter_name: str | None = Field(default=None, min_length=1, max_length=64)
    secondary_candidate_values: list[int | StrictDecimal | str] | None = Field(
        default=None, max_length=50
    )
    objective: str = Field(default="NET_RETURN_PCT", max_length=32)
    evaluation_scope: Literal["FULL_DATASET", "TRAIN_VAL_ONLY"] = "FULL_DATASET"
    train_val_ratio: StrictDecimal = Field(
        default=Decimal("0.75"), gt=Decimal("0.10"), le=Decimal("1.00")
    )
    initial_capital: StrictDecimal = Decimal("100000.00")
    slippage_bps: StrictDecimal = Decimal("5")
    gap_policy: Literal["REJECT_INCOMPLETE", "ALLOW_GAPS_EXPLICIT"] = "REJECT_INCOMPLETE"
    fee_schedule_code: str | None = None
    corporate_actions: list[CorporateActionRequest] = Field(default_factory=list)
    risk_config: BacktestRiskConfigRequest | None = None


class OverfittingDiagnosticsRequest(BaseModel):
    name: str = Field(default="Overfitting & DSR Diagnostics", min_length=1, max_length=128)
    source_experiment_id: uuid.UUID | None = None
    backtest_run_id: uuid.UUID | None = None
    num_trials_tested: int = Field(default=1, ge=1, le=10000)
    in_sample_return_pct: StrictDecimal | None = None
    out_of_sample_return_pct: StrictDecimal | None = None
    trial_return_matrix: list[list[StrictDecimal]] | None = Field(default=None, max_length=200)
    cscv_partitions: int | None = Field(default=None, ge=4, le=12)
    trade_pnls: list[StrictDecimal] | None = Field(default=None, max_length=20000)
    strategy_params_count: int | None = Field(default=None, ge=1, le=50)


class MarketRegimeRequest(BaseModel):
    name: str = Field(default="Causal Market Regime Analysis", min_length=1, max_length=128)
    backtest_run_id: uuid.UUID | None = None
    dataset_id: uuid.UUID | None = None
    strategy_id: str | None = Field(default=None, min_length=1, max_length=64)
    strategy_params: dict[str, object] | None = None
    trend_window: int = Field(default=14, ge=3, le=100)
    vol_window: int = Field(default=14, ge=3, le=100)
    vol_lookback: int = Field(default=60, ge=5, le=1000)
    adx_threshold: StrictDecimal = Field(default=Decimal("22"), ge=Decimal("5"), le=Decimal("60"))
    efficiency_threshold: StrictDecimal = Field(
        default=Decimal("0.35"), ge=Decimal("0.05"), le=Decimal("0.95")
    )
    initial_capital: StrictDecimal = Decimal("100000.00")
    slippage_bps: StrictDecimal = Decimal("5")
    gap_policy: Literal["REJECT_INCOMPLETE", "ALLOW_GAPS_EXPLICIT"] = "REJECT_INCOMPLETE"
    fee_schedule_code: str | None = None
    corporate_actions: list[CorporateActionRequest] = Field(default_factory=list)
    risk_config: BacktestRiskConfigRequest | None = None


class StrategyEvaluationRequest(BaseModel):
    name: str = Field(default="Unified Strategy Evaluation", min_length=1, max_length=128)
    dataset_id: uuid.UUID
    strategy_id: str = Field(min_length=1, max_length=64)
    strategy_params: dict[str, object] | None = None
    candidate_axes: list[ParameterAxisRequest] = Field(default_factory=list, max_length=10)
    candidate_params_list: list[dict[str, object]] | None = None
    initial_capital: StrictDecimal = Decimal("100000.00")
    slippage_bps: StrictDecimal = Decimal("5")
    volume_impact_bps: StrictDecimal = Decimal("0")
    spread_bps: StrictDecimal = Decimal("0")
    execution_delay_bars: int = Field(default=0, ge=0, le=10)
    max_participation_rate: StrictDecimal = Decimal("0.10")
    risk_config: BacktestRiskConfigRequest | None = None
    gap_policy: Literal["REJECT_INCOMPLETE", "ALLOW_GAPS_EXPLICIT"] = "REJECT_INCOMPLETE"
    fee_schedule_code: str | None = None
    corporate_actions: list[CorporateActionRequest] = Field(default_factory=list)
    start_timestamp: datetime | None = None
    end_timestamp: datetime | None = None
    wf_window_mode: Literal["ROLLING", "EXPANDING"] = "ROLLING"
    wf_train_bars: int | None = Field(default=None, ge=5, le=20000)
    wf_val_bars: int | None = Field(default=None, ge=3, le=10000)
    wf_test_bars: int | None = Field(default=None, ge=2, le=10000)
    wf_step_bars: int | None = Field(default=None, ge=1, le=10000)
    wf_purge_bars: int = Field(default=2, ge=0, le=500)
    wf_embargo_bars: int = Field(default=1, ge=0, le=500)
    wf_warmup_bars: int = Field(default=0, ge=0, le=500)
    selection_objective: str = Field(default="BALANCED_SCORE", max_length=32)
    mc_simulations: int = Field(default=500, ge=50, le=10000)
    bootstrap_resamples: int = Field(default=500, ge=100, le=10000)
    block_size: int = Field(default=1, ge=1, le=60)
    drawdown_limit_pct: StrictDecimal = Field(
        default=Decimal("25"), gt=Decimal("0"), lt=Decimal("100")
    )
    ruin_drawdown_threshold_pct: StrictDecimal = Field(
        default=Decimal("40"), gt=Decimal("0"), lt=Decimal("100")
    )
    sensitivity_param: str | None = Field(default=None, min_length=1, max_length=64)
    sensitivity_values: list[int | StrictDecimal | str] | None = Field(default=None, max_length=100)
    sensitivity_secondary_param: str | None = Field(default=None, min_length=1, max_length=64)
    sensitivity_secondary_values: list[int | StrictDecimal | str] | None = Field(
        default=None, max_length=50
    )
    execution_slippage_grid: list[StrictDecimal] = Field(
        default_factory=lambda: [Decimal("0"), Decimal("5"), Decimal("15")],
        min_length=1,
    )
    execution_fee_multipliers: list[StrictDecimal] = Field(
        default_factory=lambda: [Decimal("1.0"), Decimal("1.5")],
        min_length=1,
    )
    trend_window: int = Field(default=14, ge=3, le=100)
    vol_window: int = Field(default=14, ge=3, le=100)
    vol_lookback: int = Field(default=60, ge=5, le=1000)
    random_seed: int = Field(default=42, ge=0)
    execution_mode: Literal["SYNC", "ASYNC"] = "SYNC"
    idempotency_key: str | None = Field(default=None, max_length=128)


class StrategyEvaluationReportPayload(BaseModel):
    id: uuid.UUID
    experiment_id: uuid.UUID
    baseline_backtest_run_id: uuid.UUID
    walk_forward_experiment_id: uuid.UUID | None
    monte_carlo_experiment_id: uuid.UUID | None
    bootstrap_experiment_id: uuid.UUID | None
    sensitivity_experiment_id: uuid.UUID | None
    overfitting_experiment_id: uuid.UUID | None
    regime_experiment_id: uuid.UUID | None
    execution_experiment_id: uuid.UUID | None
    strategy_id: str
    strategy_version: str
    dataset_id: uuid.UUID
    dataset_version: int
    dataset_checksum_sha256: str
    timeframe: str
    random_seed: int
    start_timestamp: datetime
    end_timestamp: datetime
    robustness_classification: str
    reproducibility_hash_sha256: str
    report: dict[str, object]
    assumptions: dict[str, object]
    warnings: list[str]
    created_at: datetime


class StrategyEvaluationResponse(BaseModel):
    experiment: ResearchExperimentResponse
    evaluation: StrategyEvaluationReportPayload | None = None


class EvaluationComparisonRequest(BaseModel):
    evaluation_ids: list[uuid.UUID] = Field(min_length=2, max_length=10)


class RobustnessResponse(BaseModel):
    experiment: ResearchExperimentResponse
    robustness_id: uuid.UUID
    analysis_type: str
    sample_size: int
    sufficient_sample: bool
    assumptions: dict[str, object]
    results: dict[str, object]


class PortfolioSleeveInput(BaseModel):
    label: str = Field(min_length=1, max_length=64)
    dataset_id: uuid.UUID
    strategy_id: str = Field(min_length=1, max_length=64)
    strategy_params: dict[str, object] | None = None
    initial_capital: StrictDecimal = Decimal("100000.00")
    slippage_bps: StrictDecimal = Decimal("5")
    gap_policy: Literal["REJECT_INCOMPLETE", "ALLOW_GAPS_EXPLICIT"] = "REJECT_INCOMPLETE"


class PortfolioAnalysisRequest(BaseModel):
    name: str = Field(default="Portfolio Allocation Research", min_length=1, max_length=128)
    backtest_run_ids: list[uuid.UUID] = Field(default_factory=list)
    sleeves: list[PortfolioSleeveInput] = Field(default_factory=list)
    optimization_method: Literal[
        "EQUAL_WEIGHT", "INVERSE_VOLATILITY", "MIN_VARIANCE", "RISK_PARITY", "MAX_SHARPE"
    ] = "EQUAL_WEIGHT"
    estimation_ratio: StrictDecimal = Decimal("0.60")
    min_weight: StrictDecimal = Decimal("0")
    max_weight: StrictDecimal = Decimal("0.60")
    risk_free_rate: StrictDecimal = Decimal("0")
    target_currency: str | None = Field(default=None, min_length=3, max_length=3)
    fx_dataset_by_currency: dict[str, uuid.UUID] | None = None
    idempotency_key: str | None = Field(default=None, max_length=128)


class PortfolioAnalysisResponse(BaseModel):
    experiment: ResearchExperimentResponse
    portfolio_run_id: uuid.UUID
    optimization_method: str
    estimation_start: datetime
    estimation_end: datetime
    oos_start: datetime
    oos_end: datetime
    weights: dict[str, str]
    correlation_matrix: dict[str, object]
    covariance_matrix: dict[str, object]
    risk_contributions: dict[str, str]
    in_sample_metrics: dict[str, object]
    oos_metrics: dict[str, object]
    constraints: dict[str, object]
    warnings: list[str]


class ExecutionAnalysisRequest(BaseModel):
    name: str = Field(default="Execution Cost Sensitivity", min_length=1, max_length=128)
    dataset_id: uuid.UUID
    strategy_id: str = Field(min_length=1, max_length=64)
    strategy_params: dict[str, object] | None = None
    slippage_bps_grid: list[StrictDecimal] = Field(
        default_factory=lambda: [Decimal("0"), Decimal("5"), Decimal("15")],
        min_length=1,
    )
    fee_multipliers: list[StrictDecimal] = Field(
        default_factory=lambda: [Decimal("1.0"), Decimal("1.5")],
        min_length=1,
    )
    spread_bps_grid: list[StrictDecimal] = Field(
        default_factory=lambda: [Decimal("0"), Decimal("5")],
        min_length=1,
    )
    volume_impact_bps_grid: list[StrictDecimal] = Field(
        default_factory=lambda: [Decimal("0")],
        min_length=1,
    )
    execution_delay_bars_grid: list[int] = Field(default_factory=lambda: [0, 1], min_length=1)
    max_participation_rate: StrictDecimal = Decimal("0.10")
    initial_capital: StrictDecimal = Decimal("100000.00")
    gap_policy: Literal["REJECT_INCOMPLETE", "ALLOW_GAPS_EXPLICIT"] = "REJECT_INCOMPLETE"
    fee_schedule_code: str | None = None
    corporate_actions: list[CorporateActionRequest] = Field(default_factory=list)
    risk_config: BacktestRiskConfigRequest | None = None


class MultiComparisonRequest(BaseModel):
    name: str = Field(default="Multi-Criteria Strategy Ranking", min_length=1, max_length=128)
    backtest_run_ids: list[uuid.UUID] = Field(min_length=2, max_length=20)
    criteria_weights: dict[str, StrictDecimal] | None = None
    require_matching_assumptions: bool = True


class MultiComparisonResponse(BaseModel):
    experiment: ResearchExperimentResponse
    comparison_id: uuid.UUID
    assumptions_matched: bool
    assumption_report: dict[str, object] = Field(default_factory=dict)
    weights: dict[str, str]
    scorecard: list[dict[str, object]]
    ranking: list[dict[str, object]]
    warnings: list[str]
