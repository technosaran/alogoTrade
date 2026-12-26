"""Phase 2 Quantitative Research, Indicators, Strategies, and Backtesting API endpoints."""

from datetime import date, datetime
from decimal import Decimal
from typing import Annotated
import uuid

from fastapi import APIRouter, Query, status
from sqlalchemy import select

from backend.api.deps import AppSettings, DbSession, RequestId
from backend.api.v1.schemas import (
    BacktestComparisonItemResponse,
    BacktestComparisonResponse,
    BacktestEquityPointResponse,
    BacktestOrderResponse,
    BacktestRunResponse,
    BacktestTradeResponse,
    CompareBacktestsRequest,
    DatasetBarPreviewResponse,
    DeriveAdjustedDatasetRequest,
    HistoricalDatasetReportResponse,
    HistoricalDatasetResponse,
    ImportHistoricalDatasetRequest,
    IndicatorCalculationResponse,
    RunBacktestRequest,
    StrategyDefinitionResponse,
    StrategyParameterSpecResponse,
    ValidateStrategyRequest,
    ValidateStrategyResponse,
)
from backend.backtesting.engine import (
    BacktestingEngine,
    BacktestRiskConfig,
    CorporateActionSpec,
)
from backend.core.money import format_decimal
from backend.core.responses import ApiResponse, build_success_response
from backend.market_data.datasets import HistoricalDatasetService
from backend.market_data.instruments import InstrumentService
from backend.monitoring.audit import AuditService
from backend.research.service import ResearchIndicatorService
from backend.storage.models.research import HistoricalDatasetBarModel
from backend.strategies.registry import StrategyRegistry

router = APIRouter(prefix="/research", tags=["research"])


def _serialize_dataset(model: object) -> HistoricalDatasetResponse:
    return HistoricalDatasetResponse.model_validate(model, from_attributes=True)


def _serialize_run(model: object) -> BacktestRunResponse:
    return BacktestRunResponse.model_validate(model, from_attributes=True)


@router.post(
    "/datasets/import",
    response_model=ApiResponse[HistoricalDatasetReportResponse],
    status_code=status.HTTP_201_CREATED,
)
def import_historical_dataset(
    body: ImportHistoricalDatasetRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[HistoricalDatasetReportResponse]:
    """Import and validate an immutable versioned historical OHLCV CSV dataset."""
    svc = HistoricalDatasetService()
    res = svc.import_csv_dataset(
        session,
        instrument_id=body.instrument_id,
        timeframe=body.timeframe,
        csv_text=body.csv_text,
        source=body.source,
        license_note=body.license_note,
        is_adjusted=body.is_adjusted,
        fail_on_invalid_rows=body.fail_on_invalid_rows,
        expected_start_date=body.expected_start_date,
        expected_end_date=body.expected_end_date,
        require_complete_calendar=body.require_complete_calendar,
    )
    bars_preview = list(
        session.execute(
            select(HistoricalDatasetBarModel)
            .where(HistoricalDatasetBarModel.dataset_id == res.dataset.id)
            .order_by(HistoricalDatasetBarModel.bar_index.asc())
            .limit(50)
        )
        .scalars()
        .all()
    )
    AuditService().record(
        session,
        request_id=request_id,
        event_type="HISTORICAL_DATASET_IMPORTED",
        entity_type="historical_dataset",
        entity_id=str(res.dataset.id),
        payload={
            "dataset_tag": res.dataset.dataset_tag,
            "version": res.dataset.version,
            "accepted": res.accepted_count,
            "rejected": res.rejected_count,
            "missing_bars": res.missing_bars_count,
        },
    )
    return build_success_response(
        data=HistoricalDatasetReportResponse(
            dataset=_serialize_dataset(res.dataset),
            validation_report=dict(res.dataset.validation_report),
            bars_preview=[
                DatasetBarPreviewResponse.model_validate(b, from_attributes=True)
                for b in bars_preview
            ],
        ),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.get("/datasets", response_model=ApiResponse[list[HistoricalDatasetResponse]])
def list_historical_datasets(
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    instrument_id: uuid.UUID | None = None,
    timeframe: str | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> ApiResponse[list[HistoricalDatasetResponse]]:
    """List immutable versioned historical datasets."""
    datasets = HistoricalDatasetService().list_datasets(
        session, instrument_id=instrument_id, timeframe=timeframe, limit=limit, offset=offset
    )
    return build_success_response(
        data=[_serialize_dataset(d) for d in datasets],
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.get("/datasets/{dataset_id}", response_model=ApiResponse[HistoricalDatasetResponse])
def get_historical_dataset(
    dataset_id: uuid.UUID,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[HistoricalDatasetResponse]:
    """Fetch metadata and provenance for one historical dataset."""
    dataset = HistoricalDatasetService().get_dataset(session, dataset_id)
    return build_success_response(
        data=_serialize_dataset(dataset),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.get(
    "/datasets/{dataset_id}/report",
    response_model=ApiResponse[HistoricalDatasetReportResponse],
)
def get_historical_dataset_report(
    dataset_id: uuid.UUID,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> ApiResponse[HistoricalDatasetReportResponse]:
    """Return dataset validation diagnostics (duplicates, rejected rows, missing gaps) & bars."""
    dataset = HistoricalDatasetService().get_dataset(session, dataset_id)
    bars = list(
        session.execute(
            select(HistoricalDatasetBarModel)
            .where(HistoricalDatasetBarModel.dataset_id == dataset.id)
            .order_by(HistoricalDatasetBarModel.bar_index.asc())
            .limit(limit)
            .offset(offset)
        )
        .scalars()
        .all()
    )
    return build_success_response(
        data=HistoricalDatasetReportResponse(
            dataset=_serialize_dataset(dataset),
            validation_report=dict(dataset.validation_report),
            bars_preview=[
                DatasetBarPreviewResponse.model_validate(b, from_attributes=True) for b in bars
            ],
        ),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.post(
    "/datasets/{dataset_id}/adjust",
    response_model=ApiResponse[HistoricalDatasetReportResponse],
    status_code=status.HTTP_201_CREATED,
)
def derive_adjusted_dataset(
    dataset_id: uuid.UUID,
    body: DeriveAdjustedDatasetRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[HistoricalDatasetReportResponse]:
    """Derive a versioned adjusted dataset from a raw dataset using CA eligibility rules."""
    derived = HistoricalDatasetService().derive_adjusted_dataset(
        session,
        raw_dataset_id=dataset_id,
        include_dividends=body.include_dividends,
        eligibility_policy=body.eligibility_policy,
        include_unverified=body.include_unverified,
        ca_cutoff_mode=body.ca_cutoff_mode,
        ca_cutoff_date=body.ca_cutoff_date,
        fail_on_unavailable_adjustment=body.fail_on_unavailable_adjustment,
        dataset_tag=body.dataset_tag,
    )
    bars_preview = list(
        session.execute(
            select(HistoricalDatasetBarModel)
            .where(HistoricalDatasetBarModel.dataset_id == derived.id)
            .order_by(HistoricalDatasetBarModel.bar_index.asc())
            .limit(50)
        )
        .scalars()
        .all()
    )
    AuditService().record(
        session,
        request_id=request_id,
        event_type="HISTORICAL_ADJUSTED_DATASET_DERIVED",
        entity_type="historical_dataset",
        entity_id=str(derived.id),
        payload={
            "parent_dataset_id": str(derived.parent_dataset_id),
            "version": derived.version,
            "eligibility_policy": body.eligibility_policy,
            "include_unverified": body.include_unverified,
        },
    )
    return build_success_response(
        data=HistoricalDatasetReportResponse(
            dataset=_serialize_dataset(derived),
            validation_report=dict(derived.validation_report),
            bars_preview=[
                DatasetBarPreviewResponse.model_validate(b, from_attributes=True)
                for b in bars_preview
            ],
        ),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.get("/indicators", response_model=ApiResponse[IndicatorCalculationResponse])
def compute_indicators(
    dataset_id: uuid.UUID,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    indicators: str = "sma,ema,rsi,macd,bbands,atr,volatility,volume_ma",
    sma_period: Annotated[int, Query(ge=1, le=400)] = 20,
    ema_period: Annotated[int, Query(ge=1, le=400)] = 20,
    rsi_period: Annotated[int, Query(ge=2, le=100)] = 14,
    macd_fast: Annotated[int, Query(ge=1, le=100)] = 12,
    macd_slow: Annotated[int, Query(ge=2, le=200)] = 26,
    macd_signal: Annotated[int, Query(ge=1, le=100)] = 9,
    bb_period: Annotated[int, Query(ge=2, le=200)] = 20,
    bb_std_dev: Decimal = Decimal("2"),
    atr_period: Annotated[int, Query(ge=1, le=100)] = 14,
    volatility_period: Annotated[int, Query(ge=2, le=252)] = 20,
    volume_ma_period: Annotated[int, Query(ge=1, le=200)] = 20,
    start: datetime | None = None,
    end: datetime | None = None,
    adjustment_mode: str = "DATASET_DEFAULT",
    ca_eligibility_policy: str = "VERIFIED_ONLY",
    include_unverified_ca: bool = False,
    include_dividend_adjustments: bool = False,
    ca_cutoff_mode: str = "POINT_IN_TIME",
    ca_cutoff_date: date | None = None,
) -> ApiResponse[IndicatorCalculationResponse]:
    """Calculate zero-lookahead technical indicators on a persisted historical dataset."""
    names = [part.strip() for part in indicators.split(",") if part.strip()]
    res = ResearchIndicatorService().calculate_for_dataset(
        session,
        dataset_id=dataset_id,
        indicators=names,
        sma_period=sma_period,
        ema_period=ema_period,
        rsi_period=rsi_period,
        macd_fast=macd_fast,
        macd_slow=macd_slow,
        macd_signal=macd_signal,
        bb_period=bb_period,
        bb_std_dev=bb_std_dev,
        atr_period=atr_period,
        volatility_period=volatility_period,
        volume_ma_period=volume_ma_period,
        start=start,
        end=end,
        adjustment_mode=adjustment_mode,
        ca_eligibility_policy=ca_eligibility_policy,
        include_unverified_ca=include_unverified_ca,
        include_dividend_adjustments=include_dividend_adjustments,
        ca_cutoff_mode=ca_cutoff_mode,
        ca_cutoff_date=ca_cutoff_date,
    )
    return build_success_response(
        data=IndicatorCalculationResponse(
            dataset_id=res.dataset_id,
            dataset_version=res.dataset_version,
            timeframe=res.timeframe,
            timestamps=list(res.timestamps),
            closes=list(res.closes),
            series={k: list(v) for k, v in res.series.items()},
            adjustment_provenance=res.adjustment_provenance,
        ),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.get("/strategies", response_model=ApiResponse[list[StrategyDefinitionResponse]])
def list_strategies(
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[list[StrategyDefinitionResponse]]:
    """List allowlisted Phase 2 research strategies with parameter schemas & rule specs."""
    defs = [
        StrategyDefinitionResponse(
            strategy_id=meta.strategy_id,
            name=meta.name,
            description=meta.description,
            version=meta.version,
            supported_asset_classes=[ac.value for ac in meta.supported_asset_classes],
            supported_regions=[r.value for r in meta.supported_regions],
            supported_timeframes=list(meta.supported_timeframes),
            parameters=[
                StrategyParameterSpecResponse(
                    name=p.name,
                    param_type=p.param_type,
                    default=p.default,
                    description=p.description,
                    min_value=str(p.min_value) if p.min_value is not None else None,
                    max_value=str(p.max_value) if p.max_value is not None else None,
                    choices=list(p.choices),
                )
                for p in meta.parameters
            ],
            entry_conditions=meta.entry_conditions,
            exit_conditions=meta.exit_conditions,
            position_sizing=meta.position_sizing,
            risk_constraints=meta.risk_constraints,
            disclaimer=meta.disclaimer,
        )
        for meta in StrategyRegistry.list_metadata()
    ]
    return build_success_response(
        data=defs,
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.post("/strategies/validate", response_model=ApiResponse[ValidateStrategyResponse])
def validate_strategy_parameters(
    body: ValidateStrategyRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[ValidateStrategyResponse]:
    """Validate strategy ID, parameter bounds, cross-parameter rules, and compatibility."""
    strategy = StrategyRegistry.create(body.strategy_id, params=dict(body.parameters))
    if body.instrument_id is not None:
        inst_svc = InstrumentService()
        inst = inst_svc.get_instrument(session, body.instrument_id)
        tf = body.timeframe or "1d"
        strategy.validate_compatibility(inst_svc.to_spec(inst), tf)
    normalized = {
        k: (format_decimal(v) if isinstance(v, Decimal) else v) for k, v in strategy.params.items()
    }
    return build_success_response(
        data=ValidateStrategyResponse(
            valid=True,
            strategy_id=strategy.strategy_id,
            strategy_version=strategy.METADATA.version,
            normalized_parameters=normalized,
        ),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.post(
    "/backtests",
    response_model=ApiResponse[BacktestRunResponse],
    status_code=status.HTTP_201_CREATED,
)
def run_backtest(
    body: RunBacktestRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[BacktestRunResponse]:
    """Run a deterministic historical backtest isolated from Phase 1 paper trading."""
    engine = BacktestingEngine(settings=settings)
    risk_cfg = BacktestRiskConfig(
        max_position_pct=body.risk_config.max_position_pct,
        max_capital_allocation_pct=body.risk_config.max_capital_allocation_pct,
        max_order_notional=body.risk_config.max_order_notional,
        max_daily_loss=body.risk_config.max_daily_loss,
        max_drawdown_pct=body.risk_config.max_drawdown_pct,
    )
    ca_specs = [
        CorporateActionSpec(
            ex_date=ca.ex_date,
            action_type=ca.action_type,
            ratio=ca.ratio,
            source=ca.source,
            note=ca.note,
            is_manual_override=ca.is_manual_override,
        )
        for ca in body.corporate_actions
    ]
    run_model = engine.run_backtest(
        session,
        dataset_id=body.dataset_id,
        strategy_id=body.strategy_id,
        strategy_params=dict(body.strategy_params),
        initial_capital=body.initial_capital,
        fee_schedule_code=body.fee_schedule_code,
        slippage_bps=body.slippage_bps,
        volume_impact_bps=body.volume_impact_bps,
        max_participation_rate=body.max_participation_rate,
        risk_config=risk_cfg,
        gap_policy=body.gap_policy,
        risk_free_rate=body.risk_free_rate,
        execution_dataset_id=body.execution_dataset_id,
        corporate_actions=ca_specs,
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
        request_id=request_id,
    )
    return build_success_response(
        data=_serialize_run(run_model),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.get("/backtests", response_model=ApiResponse[list[BacktestRunResponse]])
def list_backtests(
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    instrument_id: uuid.UUID | None = None,
    strategy_id: str | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> ApiResponse[list[BacktestRunResponse]]:
    """List immutable historical backtest runs."""
    runs = BacktestingEngine(settings=settings).list_backtests(
        session, instrument_id=instrument_id, strategy_id=strategy_id, limit=limit, offset=offset
    )
    return build_success_response(
        data=[_serialize_run(r) for r in runs],
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.post("/backtests/compare", response_model=ApiResponse[BacktestComparisonResponse])
def compare_backtests(
    body: CompareBacktestsRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[BacktestComparisonResponse]:
    """Compare 2-10 backtests with identical instrument, period, capital, and cost settings."""
    report = BacktestingEngine(settings=settings).compare_backtests(session, body.run_ids)
    return build_success_response(
        data=BacktestComparisonResponse(
            dataset_id=report.dataset_id,
            dataset_version=report.dataset_version,
            dataset_checksum_sha256=report.dataset_checksum_sha256,
            instrument_id=report.instrument_id,
            timeframe=report.timeframe,
            start_timestamp=report.start_timestamp,
            end_timestamp=report.end_timestamp,
            initial_capital=report.initial_capital,
            fee_schedule_code=report.fee_schedule_code,
            slippage_bps=report.slippage_bps,
            volume_impact_bps=report.volume_impact_bps,
            max_participation_rate=report.max_participation_rate,
            execution_dataset_id=report.execution_dataset_id,
            session_minutes_per_day=report.session_minutes_per_day,
            gap_policy=report.gap_policy,
            execution_model=report.execution_model,
            risk_free_rate=report.risk_free_rate,
            runs=[
                BacktestComparisonItemResponse(
                    run=_serialize_run(r),
                    equity_curve=[
                        BacktestEquityPointResponse.model_validate(pt, from_attributes=True)
                        for pt in report.equity_series_by_run[r.id]
                    ],
                )
                for r in report.runs
            ],
        ),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.get("/backtests/{run_id}", response_model=ApiResponse[BacktestRunResponse])
def get_backtest_detail(
    run_id: uuid.UUID,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[BacktestRunResponse]:
    """Retrieve status, recorded inputs/assumptions, and metrics summary of a backtest."""
    run = BacktestingEngine(settings=settings).get_backtest(session, run_id)
    return build_success_response(
        data=_serialize_run(run),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.get("/backtests/{run_id}/metrics", response_model=ApiResponse[dict[str, object]])
def get_backtest_metrics(
    run_id: uuid.UUID,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[dict[str, object]]:
    """Retrieve performance & risk analytics report for a completed backtest."""
    run = BacktestingEngine(settings=settings).get_backtest(session, run_id)
    return build_success_response(
        data=dict(run.metrics),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.get("/backtests/{run_id}/trades", response_model=ApiResponse[list[BacktestTradeResponse]])
def get_backtest_trades(
    run_id: uuid.UUID,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    limit: Annotated[int, Query(ge=1, le=500)] = 200,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> ApiResponse[list[BacktestTradeResponse]]:
    """Retrieve paginated round-trip trade history for a backtest run."""
    trades = BacktestingEngine(settings=settings).list_trades(
        session, run_id, limit=limit, offset=offset
    )
    return build_success_response(
        data=[BacktestTradeResponse.model_validate(t, from_attributes=True) for t in trades],
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.get("/backtests/{run_id}/orders", response_model=ApiResponse[list[BacktestOrderResponse]])
def get_backtest_orders(
    run_id: uuid.UUID,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    limit: Annotated[int, Query(ge=1, le=500)] = 200,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> ApiResponse[list[BacktestOrderResponse]]:
    """Retrieve simulated order and risk rejection log for a backtest run."""
    orders = BacktestingEngine(settings=settings).list_orders(
        session, run_id, limit=limit, offset=offset
    )
    return build_success_response(
        data=[BacktestOrderResponse.model_validate(o, from_attributes=True) for o in orders],
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.get(
    "/backtests/{run_id}/equity-curve",
    response_model=ApiResponse[list[BacktestEquityPointResponse]],
)
def get_backtest_equity_curve(
    run_id: uuid.UUID,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    limit: Annotated[int, Query(ge=1, le=5000)] = 2000,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> ApiResponse[list[BacktestEquityPointResponse]]:
    """Retrieve per-bar equity, cash, market value, and drawdown series."""
    points = BacktestingEngine(settings=settings).get_equity_curve(
        session, run_id, limit=limit, offset=offset
    )
    return build_success_response(
        data=[BacktestEquityPointResponse.model_validate(p, from_attributes=True) for p in points],
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.post(
    "/backtests/{run_id}/reproduce",
    response_model=ApiResponse[BacktestRunResponse],
    status_code=status.HTTP_201_CREATED,
)
def reproduce_backtest(
    run_id: uuid.UUID,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[BacktestRunResponse]:
    """Reproduce an earlier backtest run verbatim using its stored inputs & dataset checksum."""
    reproduced = BacktestingEngine(settings=settings).reproduce_backtest(
        session, run_id, request_id=request_id
    )
    return build_success_response(
        data=_serialize_run(reproduced),
        request_id=request_id,
        version=settings.APP_VERSION,
    )
