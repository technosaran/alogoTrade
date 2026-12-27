"""Phase 9 Portfolio Intelligence, Risk Analytics, Limits, Stress Testing & Attribution API."""

from datetime import datetime
from decimal import Decimal
from typing import Annotated
import uuid

from fastapi import APIRouter, Header, Query, status
from sqlalchemy import select

from backend.api.deps import AppSettings, DbSession, RequestId
from backend.api.v1.schemas_phase9 import (
    CaptureRiskSnapshotRequest,
    EvaluateRiskLimitsRequest,
    HistoricalStressScenarioRequest,
    HypotheticalStressScenarioRequest,
    UpdatePortfolioRiskLimitsRequest,
)
from backend.core.money import ZERO
from backend.core.responses import ApiResponse, build_success_response
from backend.governance.service import PromotionGovernanceService
from backend.risk.advanced_metrics import AdvancedRiskMetricsService
from backend.risk.attribution import RiskAttributionService
from backend.risk.correlation import CorrelationDiversificationService
from backend.risk.integrations import PortfolioRiskIntegrationService
from backend.risk.limits import PortfolioRiskLimitService
from backend.risk.portfolio_intelligence import PortfolioIntelligenceService
from backend.risk.scenarios import StressScenarioService
from backend.storage.models.governance import (
    PaperDeploymentSnapshotModel,
    StrategyPromotionModel,
)
from backend.storage.models.portfolio_risk import PortfolioRiskLimitModel

router = APIRouter(prefix="/portfolio-risk", tags=["portfolio-risk"])


@router.get("/accounts/{account_id}/overview", response_model=ApiResponse[dict[str, object]])
def get_portfolio_risk_overview(
    account_id: uuid.UUID,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    as_of_utc: datetime | None = None,
    lookback_bars: Annotated[int, Query(ge=5, le=2000)] = 90,
    confidence_level: Decimal = Decimal("0.95"),
    risk_free_rate: Decimal = ZERO,
    benchmark_instrument_id: uuid.UUID | None = None,
) -> ApiResponse[dict[str, object]]:
    """Read-only consolidated portfolio intelligence, risk, limits, & research context."""
    data = PortfolioRiskIntegrationService(settings=settings).build_integrated_overview(
        session,
        account_id,
        as_of_utc=as_of_utc,
        lookback_bars=lookback_bars,
        confidence_level=confidence_level,
        risk_free_rate=risk_free_rate,
        benchmark_instrument_id=benchmark_instrument_id,
    )
    return build_success_response(data=data, request_id=request_id, version=settings.APP_VERSION)


@router.get("/accounts/{account_id}/intelligence", response_model=ApiResponse[dict[str, object]])
def get_portfolio_intelligence(
    account_id: uuid.UUID,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    as_of_utc: datetime | None = None,
    stale_after_hours: Annotated[int, Query(ge=1, le=8760)] = 72,
) -> ApiResponse[dict[str, object]]:
    """Compute point-in-time as-of portfolio equity, allocation, exposure & returns."""
    data = PortfolioIntelligenceService(settings=settings).analyze_portfolio(
        session,
        account_id,
        as_of_utc=as_of_utc,
        stale_after_hours=stale_after_hours,
    )
    return build_success_response(data=data, request_id=request_id, version=settings.APP_VERSION)


@router.get("/accounts/{account_id}/metrics", response_model=ApiResponse[dict[str, object]])
def get_portfolio_risk_metrics(
    account_id: uuid.UUID,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    as_of_utc: datetime | None = None,
    lookback_bars: Annotated[int | None, Query(ge=2, le=5000)] = None,
    confidence_level: Decimal = Decimal("0.95"),
    risk_free_rate: Decimal = ZERO,
    rolling_window: Annotated[int, Query(ge=5, le=500)] = 20,
    min_observations: Annotated[int, Query(ge=5, le=500)] = 20,
    benchmark_instrument_id: uuid.UUID | None = None,
) -> ApiResponse[dict[str, object]]:
    """Compute validated VaR, CVaR, Sharpe, Sortino, drawdown duration/recovery & beta."""
    data = AdvancedRiskMetricsService(settings=settings).evaluate_account_risk_metrics(
        session,
        account_id,
        as_of_utc=as_of_utc,
        lookback_bars=lookback_bars,
        confidence_level=confidence_level,
        risk_free_rate=risk_free_rate,
        rolling_window=rolling_window,
        min_observations=min_observations,
        benchmark_instrument_id=benchmark_instrument_id,
    )
    return build_success_response(data=data, request_id=request_id, version=settings.APP_VERSION)


@router.get("/accounts/{account_id}/correlation", response_model=ApiResponse[dict[str, object]])
def get_portfolio_correlation(
    account_id: uuid.UUID,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    as_of_utc: datetime | None = None,
    timeframe: str = "1d",
    lookback_bars: Annotated[int, Query(ge=5, le=2000)] = 90,
    rolling_window: Annotated[int, Query(ge=5, le=500)] = 20,
    min_observations: Annotated[int, Query(ge=5, le=500)] = 20,
    correlation_threshold: Decimal = Decimal("0.70"),
) -> ApiResponse[dict[str, object]]:
    """Compute synchronized pairwise/rolling correlations & diversification diagnostics."""
    data = CorrelationDiversificationService(settings=settings).analyze_portfolio_correlations(
        session,
        account_id,
        as_of_utc=as_of_utc,
        timeframe=timeframe,
        lookback_bars=lookback_bars,
        rolling_window=rolling_window,
        min_observations=min_observations,
        correlation_threshold=correlation_threshold,
    )
    return build_success_response(data=data, request_id=request_id, version=settings.APP_VERSION)


@router.get("/accounts/{account_id}/attribution", response_model=ApiResponse[dict[str, object]])
def get_portfolio_risk_attribution(
    account_id: uuid.UUID,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    as_of_utc: datetime | None = None,
    lookback_bars: Annotated[int, Query(ge=5, le=2000)] = 90,
    min_observations: Annotated[int, Query(ge=5, le=500)] = 20,
) -> ApiResponse[dict[str, object]]:
    """Compute component volatility, drawdown, sector, & correlation risk attribution."""
    data = RiskAttributionService(settings=settings).analyze_attribution(
        session,
        account_id,
        as_of_utc=as_of_utc,
        lookback_bars=lookback_bars,
        min_observations=min_observations,
    )
    return build_success_response(data=data, request_id=request_id, version=settings.APP_VERSION)


@router.get("/accounts/{account_id}/limits", response_model=ApiResponse[dict[str, object]])
def get_portfolio_risk_limits(
    account_id: uuid.UUID,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[dict[str, object]]:
    """Return configurable portfolio risk limits cleanly read-only."""
    data = PortfolioRiskLimitService(settings=settings).get_limits(session, account_id)
    return build_success_response(data=data, request_id=request_id, version=settings.APP_VERSION)


@router.put("/accounts/{account_id}/limits", response_model=ApiResponse[dict[str, object]])
def update_portfolio_risk_limits(
    account_id: uuid.UUID,
    body: UpdatePortfolioRiskLimitsRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    x_reviewer_token: Annotated[str | None, Header(alias="X-Reviewer-Token")] = None,
) -> ApiResponse[dict[str, object]]:
    """Configure portfolio risk warning & breach limits with governance guard on loosening."""
    svc = PortfolioRiskLimitService(settings=settings)
    cur_row = session.execute(
        select(PortfolioRiskLimitModel).where(PortfolioRiskLimitModel.account_id == account_id)
    ).scalar_one_or_none()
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
    weakening = cur_row is not None and (
        body.max_single_instrument_pct > cur_row.max_single_instrument_pct
        or body.max_sector_pct > cur_row.max_sector_pct
        or body.max_portfolio_drawdown_pct > cur_row.max_portfolio_drawdown_pct
        or body.max_gross_exposure_pct > cur_row.max_gross_exposure_pct
        or body.min_cash_reserve_pct < cur_row.min_cash_reserve_pct
        or body.max_correlated_exposure_pct > cur_row.max_correlated_exposure_pct
        or body.max_portfolio_volatility_pct > cur_row.max_portfolio_volatility_pct
        or (cur_row.fail_closed_on_missing_data and not body.fail_closed_on_missing_data)
    )
    actor = "system_operator"
    if has_live_governed and weakening:
        gov = PromotionGovernanceService(settings=settings)
        actor, _ = gov.validate_reviewer_authorization(
            required_action="DEPLOYMENT_PAUSE",
            provided_token=x_reviewer_token,
        )

    data = svc.update_limits(
        session,
        account_id,
        max_single_instrument_pct=body.max_single_instrument_pct,
        warn_single_instrument_pct=body.warn_single_instrument_pct,
        max_sector_pct=body.max_sector_pct,
        warn_sector_pct=body.warn_sector_pct,
        max_portfolio_drawdown_pct=body.max_portfolio_drawdown_pct,
        warn_portfolio_drawdown_pct=body.warn_portfolio_drawdown_pct,
        max_gross_exposure_pct=body.max_gross_exposure_pct,
        warn_gross_exposure_pct=body.warn_gross_exposure_pct,
        min_cash_reserve_pct=body.min_cash_reserve_pct,
        warn_cash_reserve_pct=body.warn_cash_reserve_pct,
        max_correlated_exposure_pct=body.max_correlated_exposure_pct,
        warn_correlated_exposure_pct=body.warn_correlated_exposure_pct,
        max_portfolio_volatility_pct=body.max_portfolio_volatility_pct,
        warn_portfolio_volatility_pct=body.warn_portfolio_volatility_pct,
        correlation_threshold=body.correlation_threshold,
        lookback_days=body.lookback_days,
        confidence_level=body.confidence_level,
        fail_closed_on_missing_data=body.fail_closed_on_missing_data,
        updated_by=actor,
        request_id=request_id,
    )
    return build_success_response(data=data, request_id=request_id, version=settings.APP_VERSION)


@router.post(
    "/accounts/{account_id}/limits/evaluate", response_model=ApiResponse[dict[str, object]]
)
def evaluate_portfolio_risk_limits(
    account_id: uuid.UUID,
    body: EvaluateRiskLimitsRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[dict[str, object]]:
    """Evaluate portfolio risk limits and idempotently log any warnings/breaches/blocks."""
    data = PortfolioRiskLimitService(settings=settings).evaluate_limits(
        session,
        account_id,
        as_of_utc=body.as_of_utc,
        persist_breaches=body.persist_breaches,
        idempotency_key=body.idempotency_key,
        request_id=request_id,
    )
    return build_success_response(data=data, request_id=request_id, version=settings.APP_VERSION)


@router.get("/accounts/{account_id}/breaches", response_model=ApiResponse[list[dict[str, object]]])
def list_portfolio_risk_breaches(
    account_id: uuid.UUID,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> ApiResponse[list[dict[str, object]]]:
    """List immutable historical risk limit warning/breach records."""
    rows = PortfolioRiskLimitService(settings=settings).list_breaches(
        session, account_id, limit=limit
    )
    return build_success_response(data=rows, request_id=request_id, version=settings.APP_VERSION)


@router.post(
    "/accounts/{account_id}/snapshots",
    response_model=ApiResponse[dict[str, object]],
    status_code=status.HTTP_201_CREATED,
)
def capture_portfolio_risk_snapshot(
    account_id: uuid.UUID,
    body: CaptureRiskSnapshotRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[dict[str, object]]:
    """Capture an immutable point-in-time hashed portfolio risk snapshot."""
    data = PortfolioRiskLimitService(settings=settings).capture_risk_snapshot(
        session,
        account_id,
        as_of_utc=body.as_of_utc,
        request_id=request_id,
    )
    return build_success_response(data=data, request_id=request_id, version=settings.APP_VERSION)


@router.get("/accounts/{account_id}/snapshots", response_model=ApiResponse[list[dict[str, object]]])
def list_portfolio_risk_snapshots(
    account_id: uuid.UUID,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> ApiResponse[list[dict[str, object]]]:
    """List immutable historical portfolio risk snapshots."""
    rows = PortfolioRiskLimitService(settings=settings).list_risk_snapshots(
        session, account_id, limit=limit
    )
    return build_success_response(data=rows, request_id=request_id, version=settings.APP_VERSION)


@router.post(
    "/accounts/{account_id}/scenarios/hypothetical",
    response_model=ApiResponse[dict[str, object]],
    status_code=status.HTTP_201_CREATED,
)
def run_hypothetical_stress_scenario(
    account_id: uuid.UUID,
    body: HypotheticalStressScenarioRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[dict[str, object]]:
    """Run a clearly-labeled hypothetical stress-testing simulation on the portfolio."""
    data = StressScenarioService(settings=settings).run_hypothetical_scenario(
        session,
        account_id,
        scenario_name=body.scenario_name,
        as_of_utc=body.as_of_utc,
        market_shock_pct=body.market_shock_pct,
        instrument_shocks_pct=body.instrument_shocks_pct,
        sector_shocks_pct=body.sector_shocks_pct,
        volatility_multiplier=body.volatility_multiplier,
        persist=body.persist,
        request_id=request_id,
    )
    return build_success_response(data=data, request_id=request_id, version=settings.APP_VERSION)


@router.post(
    "/accounts/{account_id}/scenarios/historical",
    response_model=ApiResponse[dict[str, object]],
    status_code=status.HTTP_201_CREATED,
)
def run_historical_stress_scenario(
    account_id: uuid.UUID,
    body: HistoricalStressScenarioRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[dict[str, object]]:
    """Replay observed historical OHLCV shock period [start_date, end_date] on portfolio."""
    data = StressScenarioService(settings=settings).run_historical_scenario(
        session,
        account_id,
        scenario_name=body.scenario_name,
        start_date=body.start_date,
        end_date=body.end_date,
        as_of_utc=body.as_of_utc,
        sector_filter=body.sector_filter,
        persist=body.persist,
        request_id=request_id,
    )
    return build_success_response(data=data, request_id=request_id, version=settings.APP_VERSION)


@router.get("/accounts/{account_id}/scenarios", response_model=ApiResponse[list[dict[str, object]]])
def list_stress_scenarios(
    account_id: uuid.UUID,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> ApiResponse[list[dict[str, object]]]:
    """List persisted stress scenario runs."""
    rows = StressScenarioService(settings=settings).list_scenario_runs(
        session, account_id, limit=limit
    )
    return build_success_response(data=rows, request_id=request_id, version=settings.APP_VERSION)


@router.get("/backtests/{backtest_run_id}/risk", response_model=ApiResponse[dict[str, object]])
def get_backtest_risk_profile(
    backtest_run_id: uuid.UUID,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    confidence_level: Decimal = Decimal("0.95"),
    rolling_window: Annotated[int, Query(ge=5, le=500)] = 20,
    benchmark_instrument_id: uuid.UUID | None = None,
) -> ApiResponse[dict[str, object]]:
    """Evaluate Phase 9 VaR/CVaR, downside deviation, & recovery on a persisted backtest."""
    data = PortfolioRiskIntegrationService(settings=settings).evaluate_backtest_risk_profile(
        session,
        backtest_run_id,
        confidence_level=confidence_level,
        rolling_window=rolling_window,
        benchmark_instrument_id=benchmark_instrument_id,
    )
    return build_success_response(data=data, request_id=request_id, version=settings.APP_VERSION)
