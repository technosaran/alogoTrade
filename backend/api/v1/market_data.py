"""Market data ingestion and normalized OHLCV query endpoints."""

from datetime import datetime
from typing import Annotated
import uuid

from fastapi import APIRouter, Query

from backend.api.deps import AppSettings, DbSession, RequestId
from backend.api.v1.schemas import (
    IngestionSummaryResponse,
    IngestMarketDataRequest,
    MarketDataQualityResponse,
    OhlcvBarResponse,
)
from backend.core.exceptions import DomainValidationError
from backend.core.responses import ApiResponse, build_success_response
from backend.market_data.calendars import MarketCalendarService
from backend.market_data.ingestion import SUPPORTED_BAR_TIMEFRAMES, MarketDataIngestionService
from backend.market_data.instruments import InstrumentService
from backend.market_data.providers.csv_provider import CsvMarketDataProvider
from backend.market_data.providers.external_eod import StooqEodProvider
from backend.monitoring.audit import AuditService

router = APIRouter(prefix="/market-data", tags=["market-data"])


@router.post("/ingest", response_model=ApiResponse[IngestionSummaryResponse])
def ingest_market_data(
    body: IngestMarketDataRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[IngestionSummaryResponse]:
    """Ingest normalized OHLCV bars from offline CSV or optional free Stooq EOD."""
    clean_tf = body.timeframe.strip()
    if clean_tf not in SUPPORTED_BAR_TIMEFRAMES:
        raise DomainValidationError(f"Unsupported timeframe '{body.timeframe}'.")

    inst_svc = InstrumentService()
    inst = inst_svc.get_instrument(session, body.instrument_id)
    spec = inst_svc.to_spec(inst)
    cal = MarketCalendarService().get_calendar(session, inst.calendar_code)

    if body.provider == "csv":
        if not body.csv_text:
            raise DomainValidationError("csv_text is required when provider='csv'.")
        batch = CsvMarketDataProvider().parse_csv_text(
            body.csv_text,
            spec,
            timeframe=clean_tf,
            session_close_local=cal.session_close_local,
            is_adjusted=body.is_adjusted,
        )
    else:
        if clean_tf != "1d":
            raise DomainValidationError(
                "stooq_eod provider only supports delayed daily ('1d') bars."
            )
        if not body.stooq_symbol:
            raise DomainValidationError("stooq_symbol is required when provider='stooq_eod'.")
        batch = StooqEodProvider().fetch_daily_bars(
            spec,
            body.stooq_symbol,
            start_date=body.start_date,
            end_date=body.end_date,
            session_close_local=cal.session_close_local,
        )

    summary = MarketDataIngestionService(inst_svc).ingest_batch(session, inst.id, batch)
    AuditService().record(
        session,
        request_id=request_id,
        event_type="MARKET_DATA_INGESTED",
        entity_type="ingestion_run",
        entity_id=str(summary.run_id),
        payload={
            "provider": summary.provider,
            "bars_inserted": summary.bars_inserted,
            "bars_skipped": summary.bars_skipped,
        },
    )
    return build_success_response(
        data=IngestionSummaryResponse(
            run_id=summary.run_id,
            provider=summary.provider,
            bars_inserted=summary.bars_inserted,
            bars_skipped=summary.bars_skipped,
            is_delayed=summary.is_delayed,
            delay_minutes=summary.delay_minutes,
            license_note=summary.license_note,
        ),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.get("/bars", response_model=ApiResponse[list[OhlcvBarResponse]])
def get_market_bars(
    instrument_id: uuid.UUID,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    timeframe: str = "1d",
    start: datetime | None = None,
    end: datetime | None = None,
    limit: Annotated[int, Query(ge=1, le=2000)] = 500,
) -> ApiResponse[list[OhlcvBarResponse]]:
    """Query persisted OHLCV bars for an instrument."""
    bars = MarketDataIngestionService().query_bars(
        session,
        instrument_id,
        timeframe=timeframe,
        start=start,
        end=end,
        limit=limit,
    )
    return build_success_response(
        data=[OhlcvBarResponse.model_validate(b, from_attributes=True) for b in bars],
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.get("/quality", response_model=ApiResponse[MarketDataQualityResponse])
def get_market_data_quality(
    instrument_id: uuid.UUID,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    timeframe: str = "1d",
    as_of_utc: datetime | None = None,
) -> ApiResponse[MarketDataQualityResponse]:
    """Inspect persisted OHLCV bars read-only for completeness, delay provenance, and readiness."""
    report = MarketDataIngestionService().assess_bar_stream_quality(
        session,
        instrument_id,
        timeframe=timeframe,
        as_of_utc=as_of_utc,
        settings=settings,
    )
    return build_success_response(
        data=MarketDataQualityResponse.model_validate(report),
        request_id=request_id,
        version=settings.APP_VERSION,
    )
