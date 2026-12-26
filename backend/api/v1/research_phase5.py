"""Phase 5 API endpoints for walk-forward, optimization, robustness, and portfolio research."""

from typing import Annotated
import uuid

from fastapi import APIRouter, Query, Response
from sqlalchemy import select

from backend.api.deps import AppSettings, DbSession, DbSessionFactory, RequestId
from backend.api.v1.schemas import BacktestRiskConfigRequest, CorporateActionRequest
from backend.api.v1.schemas_phase5 import (
    BootstrapRequest,
    EvaluationComparisonRequest,
    ExecutionAnalysisRequest,
    MarketRegimeRequest,
    MonteCarloRequest,
    MultiComparisonRequest,
    MultiComparisonResponse,
    OptimizationRequest,
    OptimizationRunResponse,
    OptimizationTrialResponse,
    OverfittingDiagnosticsRequest,
    PortfolioAnalysisRequest,
    PortfolioAnalysisResponse,
    ResearchExperimentResponse,
    RobustnessResponse,
    SensitivityRequest,
    StrategyEvaluationReportPayload,
    StrategyEvaluationRequest,
    StrategyEvaluationResponse,
    WalkForwardRequest,
    WalkForwardRunResponse,
    WalkForwardWindowResponse,
)
from backend.backtesting.engine import BacktestingEngine, BacktestRiskConfig, CorporateActionSpec
from backend.core.exceptions import ResourceNotFoundError
from backend.core.responses import ApiResponse, build_success_response
from backend.research.comparison import MultiCriteriaComparisonService
from backend.research.evaluation import StrategyEvaluationService
from backend.research.execution_analysis import ExecutionAnalysisService
from backend.research.optimizer import ParameterAxisSpec, StrategyOptimizationService
from backend.research.portfolio_research import PortfolioResearchService, PortfolioSleeveSpec
from backend.research.regime import MarketRegimeService
from backend.research.robustness import RobustnessAnalysisService
from backend.research.walk_forward import WalkForwardService
from backend.storage.models.phase5_research import (
    OptimizationTrialModel,
    PortfolioResearchRunModel,
    ResearchExperimentModel,
    RobustnessResultModel,
    StrategyComparisonRunModel,
    StrategyEvaluationReportModel,
    WalkForwardWindowModel,
)

router = APIRouter(prefix="/research", tags=["research-phase5"])


def _to_risk_config(req: BacktestRiskConfigRequest | None) -> BacktestRiskConfig | None:
    if req is None:
        return None
    return BacktestRiskConfig(
        max_position_pct=req.max_position_pct,
        max_capital_allocation_pct=req.max_capital_allocation_pct,
        max_order_notional=req.max_order_notional,
        max_daily_loss=req.max_daily_loss,
        max_drawdown_pct=req.max_drawdown_pct,
    )


def _to_corporate_actions(items: list[CorporateActionRequest]) -> list[CorporateActionSpec]:
    return [
        CorporateActionSpec(
            ex_date=ca.ex_date,
            action_type=ca.action_type,
            ratio=ca.ratio,
            source=ca.source,
            note=ca.note,
            is_manual_override=ca.is_manual_override,
        )
        for ca in items
    ]


def _serialize_experiment(exp: ResearchExperimentModel) -> ResearchExperimentResponse:
    return ResearchExperimentResponse(
        id=exp.id,
        experiment_type=exp.experiment_type,
        name=exp.name,
        status=exp.status,
        strategy_id=exp.strategy_id,
        strategy_version=exp.strategy_version,
        dataset_id=exp.dataset_id,
        dataset_version=exp.dataset_version,
        dataset_checksum_sha256=exp.dataset_checksum_sha256,
        timeframe=exp.timeframe,
        random_seed=exp.random_seed,
        config=dict(exp.config_json or {}),
        assumptions=dict(exp.assumptions_json or {}),
        summary=dict(exp.summary_json) if exp.summary_json is not None else None,
        warnings=list(exp.warnings_json or []),
        error_message=exp.error_message,
        cancel_requested=exp.cancel_requested,
        progress_completed=exp.progress_completed,
        progress_total=exp.progress_total,
        idempotency_key=exp.idempotency_key,
        started_at=exp.started_at,
        completed_at=exp.completed_at,
        created_at=exp.created_at,
    )


@router.post("/walk-forward", response_model=ApiResponse[WalkForwardRunResponse])
def run_walk_forward(
    body: WalkForwardRequest,
    response: Response,
    db: DbSession,
    session_factory: DbSessionFactory,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[WalkForwardRunResponse]:
    """Execute strict zero-leakage chronological walk-forward validation."""
    svc = WalkForwardService(
        backtesting_engine=BacktestingEngine(settings=settings),
        settings=settings,
    )
    wf_axes = [
        ParameterAxisSpec(
            name=a.name,
            values=tuple(a.values),
            min_value=a.min_value,
            max_value=a.max_value,
            step=a.step,
        )
        for a in body.axes
    ]
    exp, windows = svc.run_walk_forward(
        db,
        name=body.name,
        dataset_id=body.dataset_id,
        strategy_id=body.strategy_id,
        window_mode=body.window_mode,
        train_bars=body.train_bars,
        val_bars=body.val_bars,
        test_bars=body.test_bars,
        step_bars=body.step_bars,
        purge_bars=body.purge_bars,
        embargo_bars=body.embargo_bars,
        warmup_bars=body.warmup_bars,
        initial_capital=body.initial_capital,
        base_params=body.base_params,
        candidate_params_list=body.candidate_params_list,
        axes=wf_axes if wf_axes else None,
        search_method=body.search_method,
        max_trials=body.max_trials,
        selection_objective=body.selection_objective,
        slippage_bps=body.slippage_bps,
        volume_impact_bps=body.volume_impact_bps,
        spread_bps=body.spread_bps,
        execution_delay_bars=body.execution_delay_bars,
        max_participation_rate=body.max_participation_rate,
        risk_config=_to_risk_config(body.risk_config),
        gap_policy=body.gap_policy,
        fee_schedule_code=body.fee_schedule_code,
        corporate_actions=_to_corporate_actions(body.corporate_actions),
        start_timestamp=body.start_timestamp,
        end_timestamp=body.end_timestamp,
        adjustment_mode=body.adjustment_mode,
        ca_eligibility_policy=body.ca_eligibility_policy,
        include_unverified_ca=body.include_unverified_ca,
        include_dividend_adjustments=body.include_dividend_adjustments,
        ca_cutoff_mode=body.ca_cutoff_mode,
        ca_cutoff_date=body.ca_cutoff_date,
        rights_entitlement_policy=body.rights_entitlement_policy,
        rights_entitlement_sale_price=body.rights_entitlement_sale_price,
        random_seed=body.random_seed,
        enforce_non_overlapping_oos=body.enforce_non_overlapping_oos,
        execution_mode=body.execution_mode,
        session_factory=session_factory,
        idempotency_key=body.idempotency_key,
        request_id=request_id,
    )
    if exp.status == "PENDING" or body.execution_mode == "ASYNC":
        response.status_code = 202
    resp = WalkForwardRunResponse(
        experiment=_serialize_experiment(exp),
        windows=[
            WalkForwardWindowResponse(
                window_index=w.window_index,
                window_mode=w.window_mode,
                train_start=w.train_start,
                train_end=w.train_end,
                val_start=w.val_start,
                val_end=w.val_end,
                oos_start=w.oos_start,
                oos_end=w.oos_end,
                purge_bars=w.purge_bars,
                embargo_bars=w.embargo_bars,
                warmup_bars=w.warmup_bars,
                selected_params=dict(w.selected_params_json),
                selection_objective=w.selection_objective,
                train_metrics=dict(w.train_metrics_json),
                val_metrics=dict(w.val_metrics_json),
                oos_metrics=dict(w.oos_metrics_json),
                oos_initial_equity=w.oos_initial_equity,
                oos_final_equity=w.oos_final_equity,
                oos_net_return_pct=w.oos_net_return_pct,
                oos_trades_count=w.oos_trades_count,
                insufficient_data=w.insufficient_data,
                status=w.status,
            )
            for w in windows
        ],
    )
    return build_success_response(
        data=resp,
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.post("/optimize", response_model=ApiResponse[OptimizationRunResponse])
def run_optimization(
    body: OptimizationRequest,
    response: Response,
    db: DbSession,
    session_factory: DbSessionFactory,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[OptimizationRunResponse]:
    """Run bounded strategy optimization strictly on train+validation data."""
    svc = StrategyOptimizationService(
        backtesting_engine=BacktestingEngine(settings=settings),
        settings=settings,
    )
    axes = [
        ParameterAxisSpec(
            name=a.name,
            values=tuple(a.values),
            min_value=a.min_value,
            max_value=a.max_value,
            step=a.step,
        )
        for a in body.axes
    ]
    exp, trials = svc.run_optimization(
        db,
        name=body.name,
        dataset_id=body.dataset_id,
        strategy_id=body.strategy_id,
        axes=axes,
        fixed_params=body.fixed_params,
        search_method=body.search_method,
        selection_objective=body.selection_objective,
        max_trials=body.max_trials,
        random_seed=body.random_seed,
        train_ratio=body.train_ratio,
        val_ratio=body.val_ratio,
        oos_ratio=body.oos_ratio,
        purge_bars=body.purge_bars,
        embargo_bars=body.embargo_bars,
        warmup_bars=body.warmup_bars,
        evaluate_final_oos=body.evaluate_final_oos,
        initial_capital=body.initial_capital,
        slippage_bps=body.slippage_bps,
        volume_impact_bps=body.volume_impact_bps,
        spread_bps=body.spread_bps,
        execution_delay_bars=body.execution_delay_bars,
        max_participation_rate=body.max_participation_rate,
        risk_config=_to_risk_config(body.risk_config),
        gap_policy=body.gap_policy,
        fee_schedule_code=body.fee_schedule_code,
        corporate_actions=_to_corporate_actions(body.corporate_actions),
        start_timestamp=body.start_timestamp,
        end_timestamp=body.end_timestamp,
        adjustment_mode=body.adjustment_mode,
        ca_eligibility_policy=body.ca_eligibility_policy,
        include_unverified_ca=body.include_unverified_ca,
        include_dividend_adjustments=body.include_dividend_adjustments,
        ca_cutoff_mode=body.ca_cutoff_mode,
        ca_cutoff_date=body.ca_cutoff_date,
        rights_entitlement_policy=body.rights_entitlement_policy,
        rights_entitlement_sale_price=body.rights_entitlement_sale_price,
        execution_mode=body.execution_mode,
        session_factory=session_factory,
        idempotency_key=body.idempotency_key,
        request_id=request_id,
    )
    if exp.status == "PENDING" or body.execution_mode == "ASYNC":
        response.status_code = 202
    resp = OptimizationRunResponse(
        experiment=_serialize_experiment(exp),
        trials=[
            OptimizationTrialResponse(
                trial_index=t.trial_index,
                params=dict(t.params_json),
                params_hash=t.params_hash,
                status=t.status,
                train_score=t.train_score,
                val_score=t.val_score,
                train_metrics=dict(t.train_metrics_json) if t.train_metrics_json else None,
                val_metrics=dict(t.val_metrics_json) if t.val_metrics_json else None,
                is_selected=t.is_selected,
                failure_reason=t.failure_reason,
            )
            for t in trials
        ],
    )
    return build_success_response(
        data=resp,
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.get("/experiments", response_model=ApiResponse[list[ResearchExperimentResponse]])
def list_research_experiments(
    db: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    experiment_type: str | None = None,
    status: str | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> ApiResponse[list[ResearchExperimentResponse]]:
    """List persisted Phase 5 quantitative research experiments."""
    stmt = select(ResearchExperimentModel)
    if experiment_type:
        stmt = stmt.where(
            ResearchExperimentModel.experiment_type == experiment_type.strip().upper()
        )
    if status:
        stmt = stmt.where(ResearchExperimentModel.status == status.strip().upper())
    stmt = stmt.order_by(ResearchExperimentModel.created_at.desc()).limit(limit).offset(offset)
    rows = list(db.execute(stmt).scalars().all())
    return build_success_response(
        data=[_serialize_experiment(r) for r in rows],
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.get("/experiments/{experiment_id}", response_model=ApiResponse[dict[str, object]])
def get_research_experiment_detail(
    experiment_id: uuid.UUID,
    db: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[dict[str, object]]:
    """Return full details for any persisted Phase 5 experiment."""
    exp = db.get(ResearchExperimentModel, experiment_id)
    if exp is None:
        raise ResourceNotFoundError(f"Research experiment '{experiment_id}' not found.")

    windows = list(
        db.execute(
            select(WalkForwardWindowModel)
            .where(WalkForwardWindowModel.experiment_id == exp.id)
            .order_by(WalkForwardWindowModel.window_index.asc())
        )
        .scalars()
        .all()
    )
    trials = list(
        db.execute(
            select(OptimizationTrialModel)
            .where(OptimizationTrialModel.experiment_id == exp.id)
            .order_by(OptimizationTrialModel.trial_index.asc())
        )
        .scalars()
        .all()
    )
    robustness = list(
        db.execute(
            select(RobustnessResultModel).where(RobustnessResultModel.experiment_id == exp.id)
        )
        .scalars()
        .all()
    )
    portfolios = list(
        db.execute(
            select(PortfolioResearchRunModel).where(
                PortfolioResearchRunModel.experiment_id == exp.id
            )
        )
        .scalars()
        .all()
    )
    comparisons = list(
        db.execute(
            select(StrategyComparisonRunModel).where(
                StrategyComparisonRunModel.experiment_id == exp.id
            )
        )
        .scalars()
        .all()
    )
    eval_rep = db.execute(
        select(StrategyEvaluationReportModel).where(
            StrategyEvaluationReportModel.experiment_id == exp.id
        )
    ).scalar_one_or_none()

    detail: dict[str, object] = {
        "experiment": _serialize_experiment(exp).model_dump(mode="json"),
        "windows": [
            {
                "window_index": w.window_index,
                "train_start": w.train_start.isoformat(),
                "train_end": w.train_end.isoformat(),
                "val_start": w.val_start.isoformat(),
                "val_end": w.val_end.isoformat(),
                "oos_start": w.oos_start.isoformat(),
                "oos_end": w.oos_end.isoformat(),
                "selected_params": w.selected_params_json,
                "oos_net_return_pct": str(w.oos_net_return_pct)
                if w.oos_net_return_pct is not None
                else None,
                "oos_trades_count": w.oos_trades_count,
                "train_metrics": w.train_metrics_json,
                "val_metrics": w.val_metrics_json,
                "oos_metrics": w.oos_metrics_json,
            }
            for w in windows
        ],
        "trials": [
            {
                "trial_index": t.trial_index,
                "params": t.params_json,
                "status": t.status,
                "train_score": str(t.train_score) if t.train_score is not None else None,
                "val_score": str(t.val_score) if t.val_score is not None else None,
                "is_selected": t.is_selected,
            }
            for t in trials
        ],
        "robustness": [
            {
                "id": str(r.id),
                "analysis_type": r.analysis_type,
                "sample_size": r.sample_size,
                "sufficient_sample": r.sufficient_sample,
                "results": r.results_json,
            }
            for r in robustness
        ],
        "portfolio_runs": [
            {
                "id": str(p.id),
                "optimization_method": p.optimization_method,
                "weights": p.weights_json,
                "correlation_matrix": p.correlation_matrix_json,
                "risk_contributions": p.risk_contributions_json,
                "in_sample_metrics": p.in_sample_metrics_json,
                "oos_metrics": p.oos_metrics_json,
            }
            for p in portfolios
        ],
        "comparisons": [
            {
                "id": str(c.id),
                "assumptions_matched": c.assumptions_matched,
                "weights": c.weights_json,
                "ranking": c.ranking_json,
                "scorecard": c.scorecard_json,
            }
            for c in comparisons
        ],
        "evaluation_report": _serialize_evaluation_report(eval_rep).model_dump(mode="json")
        if eval_rep is not None
        else None,
    }
    return build_success_response(
        data=detail,
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.post(
    "/experiments/{experiment_id}/cancel",
    response_model=ApiResponse[ResearchExperimentResponse],
)
def cancel_research_experiment(
    experiment_id: uuid.UUID,
    db: DbSession,
    session_factory: DbSessionFactory,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[ResearchExperimentResponse]:
    """Request cooperative cancellation of an active research experiment."""
    svc = StrategyOptimizationService(settings=settings)
    exp = svc.request_cancellation(
        db,
        experiment_id,
        session_factory=session_factory,
        request_id=request_id,
    )
    return build_success_response(
        data=_serialize_experiment(exp),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.post(
    "/experiments/recover",
    response_model=ApiResponse[list[ResearchExperimentResponse]],
)
def recover_interrupted_research_experiments(
    db: DbSession,
    session_factory: DbSessionFactory,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[list[ResearchExperimentResponse]]:
    """Recover interrupted PENDING / RUNNING / CANCEL_REQUESTED research experiments cleanly."""
    svc = StrategyOptimizationService(settings=settings)
    recovered = svc.recover_interrupted_experiments(
        db,
        session_factory=session_factory,
        request_id=request_id,
    )
    return build_success_response(
        data=[_serialize_experiment(e) for e in recovered],
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.post("/robustness/monte-carlo", response_model=ApiResponse[RobustnessResponse])
def run_monte_carlo(
    body: MonteCarloRequest,
    db: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[RobustnessResponse]:
    """Run Monte Carlo trade and/or return resampling diagnostics."""
    svc = RobustnessAnalysisService(settings=settings)
    exp, rob = svc.run_monte_carlo(
        db,
        name=body.name,
        backtest_run_id=body.backtest_run_id,
        source_experiment_id=body.source_experiment_id,
        trade_pnls=body.trade_pnls,
        bar_returns=body.bar_returns,
        initial_capital=body.initial_capital,
        simulations=body.simulations,
        random_seed=body.random_seed,
        ruin_drawdown_threshold_pct=body.ruin_drawdown_threshold_pct,
        drawdown_limit_pct=body.drawdown_limit_pct,
        resample_mode=body.resample_mode,
        block_size=body.block_size,
        idempotency_key=body.idempotency_key,
        request_id=request_id,
    )
    db.commit()
    return build_success_response(
        data=RobustnessResponse(
            experiment=_serialize_experiment(exp),
            robustness_id=rob.id,
            analysis_type=rob.analysis_type,
            sample_size=rob.sample_size,
            sufficient_sample=rob.sufficient_sample,
            assumptions=dict(rob.assumptions_json),
            results=dict(rob.results_json),
        ),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.post("/robustness/bootstrap", response_model=ApiResponse[RobustnessResponse])
def run_bootstrap(
    body: BootstrapRequest,
    db: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[RobustnessResponse]:
    """Compute bootstrap confidence intervals with sample-size sufficiency guards."""
    svc = RobustnessAnalysisService(settings=settings)
    exp, rob = svc.run_bootstrap(
        db,
        name=body.name,
        backtest_run_id=body.backtest_run_id,
        source_experiment_id=body.source_experiment_id,
        trade_pnls=body.trade_pnls,
        bar_returns=body.bar_returns,
        resamples=body.resamples,
        confidence_level=body.confidence_level,
        block_size=body.block_size,
        random_seed=body.random_seed,
        idempotency_key=body.idempotency_key,
        request_id=request_id,
    )
    db.commit()
    return build_success_response(
        data=RobustnessResponse(
            experiment=_serialize_experiment(exp),
            robustness_id=rob.id,
            analysis_type=rob.analysis_type,
            sample_size=rob.sample_size,
            sufficient_sample=rob.sufficient_sample,
            assumptions=dict(rob.assumptions_json),
            results=dict(rob.results_json),
        ),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.post("/robustness/sensitivity", response_model=ApiResponse[RobustnessResponse])
def run_sensitivity(
    body: SensitivityRequest,
    db: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[RobustnessResponse]:
    """Evaluate local parameter sensitivity and neighborhood fragility."""
    svc = RobustnessAnalysisService(
        backtesting_engine=BacktestingEngine(settings=settings),
        settings=settings,
    )
    exp, rob = svc.run_sensitivity(
        db,
        name=body.name,
        dataset_id=body.dataset_id,
        strategy_id=body.strategy_id,
        base_params=body.base_params,
        parameter_name=body.parameter_name,
        candidate_values=body.candidate_values,
        secondary_parameter_name=body.secondary_parameter_name,
        secondary_candidate_values=body.secondary_candidate_values,
        objective=body.objective,
        evaluation_scope=body.evaluation_scope,
        train_val_ratio=body.train_val_ratio,
        initial_capital=body.initial_capital,
        slippage_bps=body.slippage_bps,
        gap_policy=body.gap_policy,
        fee_schedule_code=body.fee_schedule_code,
        corporate_actions=_to_corporate_actions(body.corporate_actions),
        risk_config=_to_risk_config(body.risk_config),
        request_id=request_id,
    )
    db.commit()
    return build_success_response(
        data=RobustnessResponse(
            experiment=_serialize_experiment(exp),
            robustness_id=rob.id,
            analysis_type=rob.analysis_type,
            sample_size=rob.sample_size,
            sufficient_sample=rob.sufficient_sample,
            assumptions=dict(rob.assumptions_json),
            results=dict(rob.results_json),
        ),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.post("/robustness/overfitting", response_model=ApiResponse[RobustnessResponse])
def run_overfitting(
    body: OverfittingDiagnosticsRequest,
    db: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[RobustnessResponse]:
    """Compute IS/OOS performance decay, parameter instability, and Deflated Sharpe Ratio."""
    svc = RobustnessAnalysisService(settings=settings)
    exp, rob = svc.run_overfitting_diagnostics(
        db,
        name=body.name,
        source_experiment_id=body.source_experiment_id,
        backtest_run_id=body.backtest_run_id,
        num_trials_tested=body.num_trials_tested,
        in_sample_return_pct=body.in_sample_return_pct,
        out_of_sample_return_pct=body.out_of_sample_return_pct,
        trial_return_matrix=body.trial_return_matrix,
        cscv_partitions=body.cscv_partitions,
        trade_pnls=body.trade_pnls,
        strategy_params_count=body.strategy_params_count,
        request_id=request_id,
    )
    db.commit()
    return build_success_response(
        data=RobustnessResponse(
            experiment=_serialize_experiment(exp),
            robustness_id=rob.id,
            analysis_type=rob.analysis_type,
            sample_size=rob.sample_size,
            sufficient_sample=rob.sufficient_sample,
            assumptions=dict(rob.assumptions_json),
            results=dict(rob.results_json),
        ),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.post("/portfolio-analysis", response_model=ApiResponse[PortfolioAnalysisResponse])
def run_portfolio_analysis(
    body: PortfolioAnalysisRequest,
    db: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[PortfolioAnalysisResponse]:
    """Analyze long-only multi-sleeve correlation, covariance, risk parity, and OOS evaluation."""
    svc = PortfolioResearchService(
        backtesting_engine=BacktestingEngine(settings=settings),
        settings=settings,
    )
    sleeves = [
        PortfolioSleeveSpec(
            label=s.label,
            dataset_id=s.dataset_id,
            strategy_id=s.strategy_id,
            strategy_params=s.strategy_params,
            initial_capital=s.initial_capital,
            slippage_bps=s.slippage_bps,
            gap_policy=s.gap_policy,
        )
        for s in body.sleeves
    ]
    exp, pr = svc.run_portfolio_research(
        db,
        name=body.name,
        backtest_run_ids=body.backtest_run_ids,
        sleeves=sleeves,
        optimization_method=body.optimization_method,
        estimation_ratio=body.estimation_ratio,
        min_weight=body.min_weight,
        max_weight=body.max_weight,
        risk_free_rate=body.risk_free_rate,
        target_currency=body.target_currency,
        fx_dataset_by_currency=body.fx_dataset_by_currency,
        idempotency_key=body.idempotency_key,
        request_id=request_id,
    )
    db.commit()
    return build_success_response(
        data=PortfolioAnalysisResponse(
            experiment=_serialize_experiment(exp),
            portfolio_run_id=pr.id,
            optimization_method=pr.optimization_method,
            estimation_start=pr.estimation_start,
            estimation_end=pr.estimation_end,
            oos_start=pr.oos_start,
            oos_end=pr.oos_end,
            weights=dict(pr.weights_json),
            correlation_matrix=dict(pr.correlation_matrix_json),
            covariance_matrix=dict(pr.covariance_matrix_json),
            risk_contributions=dict(pr.risk_contributions_json),
            in_sample_metrics=dict(pr.in_sample_metrics_json),
            oos_metrics=dict(pr.oos_metrics_json),
            constraints=dict(pr.constraints_json),
            warnings=list(pr.warnings_json),
        ),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.post("/execution-analysis", response_model=ApiResponse[ResearchExperimentResponse])
def run_execution_analysis(
    body: ExecutionAnalysisRequest,
    db: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[ResearchExperimentResponse]:
    """Run slippage, fee, spread, participation, and execution-delay sensitivity grid."""
    svc = ExecutionAnalysisService(
        backtesting_engine=BacktestingEngine(settings=settings),
        settings=settings,
    )
    exp = svc.run_execution_analysis(
        db,
        name=body.name,
        dataset_id=body.dataset_id,
        strategy_id=body.strategy_id,
        strategy_params=body.strategy_params,
        slippage_bps_grid=body.slippage_bps_grid,
        fee_multipliers=body.fee_multipliers,
        spread_bps_grid=body.spread_bps_grid,
        volume_impact_bps_grid=body.volume_impact_bps_grid,
        execution_delay_bars_grid=body.execution_delay_bars_grid,
        max_participation_rate=body.max_participation_rate,
        initial_capital=body.initial_capital,
        gap_policy=body.gap_policy,
        fee_schedule_code=body.fee_schedule_code,
        corporate_actions=_to_corporate_actions(body.corporate_actions),
        risk_config=_to_risk_config(body.risk_config),
        request_id=request_id,
    )
    db.commit()
    return build_success_response(
        data=_serialize_experiment(exp),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


def _serialize_evaluation_report(
    rep: StrategyEvaluationReportModel,
) -> StrategyEvaluationReportPayload:
    return StrategyEvaluationReportPayload(
        id=rep.id,
        experiment_id=rep.experiment_id,
        baseline_backtest_run_id=rep.baseline_backtest_run_id,
        walk_forward_experiment_id=rep.walk_forward_experiment_id,
        monte_carlo_experiment_id=rep.monte_carlo_experiment_id,
        bootstrap_experiment_id=rep.bootstrap_experiment_id,
        sensitivity_experiment_id=rep.sensitivity_experiment_id,
        overfitting_experiment_id=rep.overfitting_experiment_id,
        regime_experiment_id=rep.regime_experiment_id,
        execution_experiment_id=rep.execution_experiment_id,
        strategy_id=rep.strategy_id,
        strategy_version=rep.strategy_version,
        dataset_id=rep.dataset_id,
        dataset_version=rep.dataset_version,
        dataset_checksum_sha256=rep.dataset_checksum_sha256,
        timeframe=rep.timeframe,
        random_seed=rep.random_seed,
        start_timestamp=rep.start_timestamp,
        end_timestamp=rep.end_timestamp,
        robustness_classification=rep.robustness_classification,
        reproducibility_hash_sha256=rep.reproducibility_hash_sha256,
        report=dict(rep.report_json or {}),
        assumptions=dict(rep.assumptions_json or {}),
        warnings=list(rep.warnings_json or []),
        created_at=rep.created_at,
    )


@router.post("/regime-analysis", response_model=ApiResponse[RobustnessResponse])
def run_regime_analysis(
    body: MarketRegimeRequest,
    db: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[RobustnessResponse]:
    """Run causal market regime attribution (Trending, Sideways, High/Low Volatility)."""
    svc = MarketRegimeService(
        backtesting_engine=BacktestingEngine(settings=settings),
        settings=settings,
    )
    exp, rob = svc.analyze_regimes(
        db,
        name=body.name,
        backtest_run_id=body.backtest_run_id,
        dataset_id=body.dataset_id,
        strategy_id=body.strategy_id,
        strategy_params=body.strategy_params,
        trend_window=body.trend_window,
        vol_window=body.vol_window,
        vol_lookback=body.vol_lookback,
        adx_threshold=body.adx_threshold,
        efficiency_threshold=body.efficiency_threshold,
        initial_capital=body.initial_capital,
        slippage_bps=body.slippage_bps,
        gap_policy=body.gap_policy,
        fee_schedule_code=body.fee_schedule_code,
        corporate_actions=_to_corporate_actions(body.corporate_actions),
        risk_config=_to_risk_config(body.risk_config),
        request_id=request_id,
    )
    db.commit()
    return build_success_response(
        data=RobustnessResponse(
            experiment=_serialize_experiment(exp),
            robustness_id=rob.id,
            analysis_type=rob.analysis_type,
            sample_size=rob.sample_size,
            sufficient_sample=rob.sufficient_sample,
            assumptions=dict(rob.assumptions_json),
            results=dict(rob.results_json),
        ),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.post("/evaluations", response_model=ApiResponse[StrategyEvaluationResponse])
def run_strategy_evaluation(
    body: StrategyEvaluationRequest,
    response: Response,
    db: DbSession,
    session_factory: DbSessionFactory,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[StrategyEvaluationResponse]:
    """Run unified Phase 7 strategy evaluation combining all research modules."""
    svc = StrategyEvaluationService(
        backtesting_engine=BacktestingEngine(settings=settings),
        settings=settings,
    )
    axes = [
        ParameterAxisSpec(
            name=a.name,
            values=tuple(a.values),
            min_value=a.min_value,
            max_value=a.max_value,
            step=a.step,
        )
        for a in body.candidate_axes
    ]
    exp, rep = svc.run_evaluation(
        db,
        name=body.name,
        dataset_id=body.dataset_id,
        strategy_id=body.strategy_id,
        strategy_params=body.strategy_params,
        candidate_axes=axes,
        candidate_params_list=body.candidate_params_list,
        initial_capital=body.initial_capital,
        slippage_bps=body.slippage_bps,
        volume_impact_bps=body.volume_impact_bps,
        spread_bps=body.spread_bps,
        execution_delay_bars=body.execution_delay_bars,
        max_participation_rate=body.max_participation_rate,
        risk_config=_to_risk_config(body.risk_config),
        gap_policy=body.gap_policy,
        fee_schedule_code=body.fee_schedule_code,
        corporate_actions=_to_corporate_actions(body.corporate_actions),
        start_timestamp=body.start_timestamp,
        end_timestamp=body.end_timestamp,
        wf_window_mode=body.wf_window_mode,
        wf_train_bars=body.wf_train_bars,
        wf_val_bars=body.wf_val_bars,
        wf_test_bars=body.wf_test_bars,
        wf_step_bars=body.wf_step_bars,
        wf_purge_bars=body.wf_purge_bars,
        wf_embargo_bars=body.wf_embargo_bars,
        wf_warmup_bars=body.wf_warmup_bars,
        selection_objective=body.selection_objective,
        mc_simulations=body.mc_simulations,
        bootstrap_resamples=body.bootstrap_resamples,
        block_size=body.block_size,
        drawdown_limit_pct=body.drawdown_limit_pct,
        ruin_drawdown_threshold_pct=body.ruin_drawdown_threshold_pct,
        sensitivity_param=body.sensitivity_param,
        sensitivity_values=body.sensitivity_values,
        sensitivity_secondary_param=body.sensitivity_secondary_param,
        sensitivity_secondary_values=body.sensitivity_secondary_values,
        execution_slippage_grid=body.execution_slippage_grid,
        execution_fee_multipliers=body.execution_fee_multipliers,
        trend_window=body.trend_window,
        vol_window=body.vol_window,
        vol_lookback=body.vol_lookback,
        random_seed=body.random_seed,
        execution_mode=body.execution_mode,
        session_factory=session_factory,
        idempotency_key=body.idempotency_key,
        request_id=request_id,
    )
    if exp.status == "PENDING" or body.execution_mode == "ASYNC":
        response.status_code = 202
    return build_success_response(
        data=StrategyEvaluationResponse(
            experiment=_serialize_experiment(exp),
            evaluation=_serialize_evaluation_report(rep) if rep is not None else None,
        ),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.get(
    "/evaluations",
    response_model=ApiResponse[list[StrategyEvaluationReportPayload]],
)
def list_strategy_evaluations(
    db: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    strategy_id: str | None = None,
    classification: str | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> ApiResponse[list[StrategyEvaluationReportPayload]]:
    """List persisted unified Phase 7 strategy evaluation reports."""
    stmt = select(StrategyEvaluationReportModel)
    if strategy_id:
        stmt = stmt.where(StrategyEvaluationReportModel.strategy_id == strategy_id.strip())
    if classification:
        stmt = stmt.where(
            StrategyEvaluationReportModel.robustness_classification
            == classification.strip().upper()
        )
    stmt = (
        stmt.order_by(StrategyEvaluationReportModel.created_at.desc()).limit(limit).offset(offset)
    )
    rows = list(db.execute(stmt).scalars().all())
    return build_success_response(
        data=[_serialize_evaluation_report(r) for r in rows],
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.get(
    "/evaluations/{evaluation_id}",
    response_model=ApiResponse[StrategyEvaluationResponse],
)
def get_strategy_evaluation_detail(
    evaluation_id: uuid.UUID,
    db: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[StrategyEvaluationResponse]:
    """Fetch a persisted unified strategy evaluation report by report ID or experiment ID."""
    rep = db.execute(
        select(StrategyEvaluationReportModel).where(
            (StrategyEvaluationReportModel.id == evaluation_id)
            | (StrategyEvaluationReportModel.experiment_id == evaluation_id)
        )
    ).scalar_one_or_none()
    if rep is None:
        raise ResourceNotFoundError(f"Strategy evaluation '{evaluation_id}' not found.")
    exp = db.get(ResearchExperimentModel, rep.experiment_id)
    if exp is None:
        raise ResourceNotFoundError(f"Experiment '{rep.experiment_id}' not found.")
    return build_success_response(
        data=StrategyEvaluationResponse(
            experiment=_serialize_experiment(exp),
            evaluation=_serialize_evaluation_report(rep),
        ),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.post("/evaluations/compare", response_model=ApiResponse[dict[str, object]])
def compare_strategy_evaluations(
    body: EvaluationComparisonRequest,
    db: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[dict[str, object]]:
    """Compare 2 to 10 unified strategy evaluation reports across assumptions and evidence."""
    svc = StrategyEvaluationService(settings=settings)
    result = svc.compare_evaluations(db, evaluation_ids=body.evaluation_ids)
    return build_success_response(
        data=result,
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.post("/compare-multi", response_model=ApiResponse[MultiComparisonResponse])
def run_multi_criteria_comparison(
    body: MultiComparisonRequest,
    db: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[MultiComparisonResponse]:
    """Compare backtest runs across balanced criteria and persist ranking."""
    svc = MultiCriteriaComparisonService()
    exp, comp = svc.compare_runs(
        db,
        name=body.name,
        backtest_run_ids=body.backtest_run_ids,
        criteria_weights=body.criteria_weights,
        require_matching_assumptions=body.require_matching_assumptions,
        request_id=request_id,
    )
    db.commit()
    raw_report = (exp.assumptions_json or {}).get("assumption_comparison_report")
    report_dict = dict(raw_report) if isinstance(raw_report, dict) else {}
    return build_success_response(
        data=MultiComparisonResponse(
            experiment=_serialize_experiment(exp),
            comparison_id=comp.id,
            assumptions_matched=comp.assumptions_matched,
            assumption_report=report_dict,
            weights=dict(comp.weights_json),
            scorecard=list(comp.scorecard_json),
            ranking=list(comp.ranking_json),
            warnings=list(comp.warnings_json),
        ),
        request_id=request_id,
        version=settings.APP_VERSION,
    )
