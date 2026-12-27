"""Phase 10 Portfolio Construction, Optimization, Risk Budgeting, & Rebalancing API."""

from datetime import datetime
from typing import Annotated
import uuid

from fastapi import APIRouter, Query, status

from backend.api.deps import AppSettings, DbSession, RequestId
from backend.api.v1.schemas_phase10 import (
    ComparePortfoliosRequest,
    PreviewRebalanceRequest,
    RunPortfolioConstructionRequest,
    RunRebalanceBacktestRequest,
    SavePortfolioConstructionConfigRequest,
)
from backend.core.responses import ApiResponse, build_success_response
from backend.portfolio_construction.rebalancer import RebalancingSimulationService
from backend.portfolio_construction.service import PortfolioConstructionService

router = APIRouter(prefix="/portfolio-construction", tags=["portfolio-construction"])


@router.get("/accounts/{account_id}/configs", response_model=ApiResponse[list[dict[str, object]]])
def list_portfolio_construction_configs(
    account_id: uuid.UUID,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[list[dict[str, object]]]:
    """List saved versioned portfolio construction configurations."""
    rows = PortfolioConstructionService(settings=settings).list_configs(session, account_id)
    return build_success_response(data=rows, request_id=request_id, version=settings.APP_VERSION)


@router.put("/accounts/{account_id}/configs", response_model=ApiResponse[dict[str, object]])
def save_portfolio_construction_config(
    account_id: uuid.UUID,
    body: SavePortfolioConstructionConfigRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[dict[str, object]]:
    """Create or version a portfolio construction constraint configuration."""
    data = PortfolioConstructionService(settings=settings).upsert_config(
        session,
        account_id,
        name=body.name,
        cash_reserve_pct=body.cash_reserve_pct,
        max_position_pct=body.max_position_pct,
        max_sector_pct=body.max_sector_pct,
        rebalance_frequency=body.rebalance_frequency,
        rebalance_threshold_pct=body.rebalance_threshold_pct,
        min_trade_value=body.min_trade_value,
        slippage_bps=body.slippage_bps,
        lookback_days=body.lookback_days,
        min_observations=body.min_observations,
        estimation_ratio=body.estimation_ratio,
        covariance_method=body.covariance_method,
        expected_return_method=body.expected_return_method,
        config_json=body.config_json,
        request_id=request_id,
    )
    return build_success_response(data=data, request_id=request_id, version=settings.APP_VERSION)


@router.post(
    "/accounts/{account_id}/runs",
    response_model=ApiResponse[dict[str, object]],
    status_code=status.HTTP_201_CREATED,
)
def run_portfolio_construction(
    account_id: uuid.UUID,
    body: RunPortfolioConstructionRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[dict[str, object]]:
    """Execute reproducible long-only portfolio construction & risk-budget run."""
    constituents_raw = [c.model_dump() for c in body.constituents]
    data = PortfolioConstructionService(settings=settings).run_construction(
        session,
        account_id,
        run_name=body.run_name,
        constituents_raw=constituents_raw,
        optimization_method=body.optimization_method,
        covariance_method=body.covariance_method,
        expected_return_method=body.expected_return_method,
        cash_reserve_pct=body.cash_reserve_pct,
        max_position_pct=body.max_position_pct,
        max_sector_pct=body.max_sector_pct,
        sector_limits=body.sector_limits,
        risk_free_rate=body.risk_free_rate,
        risk_aversion=body.risk_aversion,
        lookback_days=body.lookback_days,
        min_observations=body.min_observations,
        estimation_ratio=body.estimation_ratio,
        user_weights=body.user_weights,
        config_id=body.config_id,
        as_of_utc=body.as_of_utc,
        persist=body.persist,
        idempotency_key=body.idempotency_key,
        request_id=request_id,
    )
    return build_success_response(data=data, request_id=request_id, version=settings.APP_VERSION)


@router.get("/accounts/{account_id}/runs", response_model=ApiResponse[list[dict[str, object]]])
def list_portfolio_construction_runs(
    account_id: uuid.UUID,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> ApiResponse[list[dict[str, object]]]:
    """List persisted portfolio construction runs."""
    rows = PortfolioConstructionService(settings=settings).list_runs(
        session, account_id, limit=limit
    )
    return build_success_response(data=rows, request_id=request_id, version=settings.APP_VERSION)


@router.get("/accounts/{account_id}/risk-budget", response_model=ApiResponse[dict[str, object]])
def get_account_risk_budget(
    account_id: uuid.UUID,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    as_of_utc: datetime | None = None,
    lookback_days: Annotated[int, Query(ge=20, le=2000)] = 60,
    min_observations: Annotated[int, Query(ge=10, le=500)] = 20,
) -> ApiResponse[dict[str, object]]:
    """Compute Phase 9 verified-gated risk budgeting for current account holdings."""
    data = PortfolioConstructionService(settings=settings).evaluate_account_risk_budget(
        session,
        account_id,
        as_of_utc=as_of_utc,
        lookback_days=lookback_days,
        min_observations=min_observations,
    )
    return build_success_response(data=data, request_id=request_id, version=settings.APP_VERSION)


@router.post("/accounts/{account_id}/compare", response_model=ApiResponse[dict[str, object]])
def compare_portfolio_constructions(
    account_id: uuid.UUID,
    body: ComparePortfoliosRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[dict[str, object]]:
    """Compare all 5 optimizers, user-defined, and existing portfolio over one window."""
    data = PortfolioConstructionService(settings=settings).compare_portfolios(
        session,
        account_id,
        constituents_raw=[c.model_dump() for c in body.constituents],
        cash_reserve_pct=body.cash_reserve_pct,
        max_position_pct=body.max_position_pct,
        max_sector_pct=body.max_sector_pct,
        sector_limits=body.sector_limits,
        covariance_method=body.covariance_method,
        expected_return_method=body.expected_return_method,
        risk_free_rate=body.risk_free_rate,
        lookback_days=body.lookback_days,
        min_observations=body.min_observations,
        estimation_ratio=body.estimation_ratio,
        slippage_bps=body.slippage_bps,
        fee_bps=body.fee_bps,
        user_weights=body.user_weights,
        as_of_utc=body.as_of_utc,
    )
    return build_success_response(data=data, request_id=request_id, version=settings.APP_VERSION)


@router.post(
    "/accounts/{account_id}/rebalance/preview",
    response_model=ApiResponse[dict[str, object]],
    status_code=status.HTTP_201_CREATED,
)
def preview_portfolio_rebalance(
    account_id: uuid.UUID,
    body: PreviewRebalanceRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[dict[str, object]]:
    """Research-only rebalancing drift, suggested trades, and cost simulation."""
    data = RebalancingSimulationService(settings=settings).preview_rebalance(
        session,
        account_id,
        simulation_name=body.simulation_name,
        target_weights_by_instrument=body.target_weights_by_instrument,
        cash_reserve_pct=body.cash_reserve_pct,
        max_position_pct=body.max_position_pct,
        max_sector_pct=body.max_sector_pct,
        rebalance_threshold_pct=body.rebalance_threshold_pct,
        min_trade_value=body.min_trade_value,
        slippage_bps=body.slippage_bps,
        rebalance_frequency=body.rebalance_frequency,
        fee_schedule_code=body.fee_schedule_code,
        construction_run_id=body.construction_run_id,
        as_of_utc=body.as_of_utc,
        persist=body.persist,
        idempotency_key=body.idempotency_key,
        request_id=request_id,
    )
    return build_success_response(data=data, request_id=request_id, version=settings.APP_VERSION)


@router.post(
    "/accounts/{account_id}/rebalance/backtest",
    response_model=ApiResponse[dict[str, object]],
    status_code=status.HTTP_201_CREATED,
)
def run_rebalance_backtest(
    account_id: uuid.UUID,
    body: RunRebalanceBacktestRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[dict[str, object]]:
    """Run strict OOS historical rebalancing simulation with PIT corporate actions."""
    data = RebalancingSimulationService(settings=settings).run_rebalancing_backtest(
        session,
        account_id,
        simulation_name=body.simulation_name,
        instrument_ids=body.instrument_ids,
        start_date=body.start_date,
        end_date=body.end_date,
        optimization_method=body.optimization_method,
        covariance_method=body.covariance_method,
        expected_return_method=body.expected_return_method,
        rebalance_frequency=body.rebalance_frequency,
        rebalance_every_n_days=body.rebalance_every_n_days,
        rebalance_threshold_pct=body.rebalance_threshold_pct,
        lookback_days=body.lookback_days,
        cash_reserve_pct=body.cash_reserve_pct,
        max_position_pct=body.max_position_pct,
        max_sector_pct=body.max_sector_pct,
        fee_bps=body.fee_bps,
        slippage_bps=body.slippage_bps,
        initial_capital=body.initial_capital,
        benchmark_instrument_id=body.benchmark_instrument_id,
        user_weights_by_instrument=body.user_weights_by_instrument,
        as_of_utc=body.as_of_utc,
        persist=body.persist,
        idempotency_key=body.idempotency_key,
        request_id=request_id,
    )
    return build_success_response(data=data, request_id=request_id, version=settings.APP_VERSION)


@router.get(
    "/accounts/{account_id}/simulations", response_model=ApiResponse[list[dict[str, object]]]
)
def list_rebalance_simulations(
    account_id: uuid.UUID,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> ApiResponse[list[dict[str, object]]]:
    """List persisted research-only rebalancing previews and backtest simulations."""
    rows = RebalancingSimulationService(settings=settings).list_simulations(
        session, account_id, limit=limit
    )
    return build_success_response(data=rows, request_id=request_id, version=settings.APP_VERSION)
