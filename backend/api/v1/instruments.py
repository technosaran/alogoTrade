"""Instrument master API endpoints."""

from typing import Annotated

from fastapi import APIRouter, Query, status

from backend.api.deps import AppSettings, DbSession, RequestId
from backend.api.v1.schemas import InstrumentResponse, RegisterInstrumentRequest
from backend.core.domain import MarketRegion
from backend.core.responses import ApiResponse, build_success_response
from backend.market_data.calendars import MarketCalendarService
from backend.market_data.instruments import InstrumentService
from backend.monitoring.audit import AuditService

router = APIRouter(prefix="/instruments", tags=["instruments"])


@router.post(
    "",
    response_model=ApiResponse[InstrumentResponse],
    status_code=status.HTTP_201_CREATED,
)
def register_instrument(
    body: RegisterInstrumentRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[InstrumentResponse]:
    """Register a tradable financial instrument in the master registry."""
    MarketCalendarService().seed_defaults(session)
    inst = InstrumentService().register_instrument(
        session,
        symbol=body.symbol,
        exchange=body.exchange,
        region=body.region,
        asset_class=body.asset_class,
        currency=body.currency,
        tick_size=body.tick_size,
        lot_size=body.lot_size,
        calendar_code=body.calendar_code,
        timezone=body.timezone,
        isin=body.isin,
        segment=body.segment,
        base_currency=body.base_currency,
        quote_currency=body.quote_currency,
    )
    AuditService().record(
        session,
        request_id=request_id,
        event_type="INSTRUMENT_REGISTERED",
        entity_type="instrument",
        entity_id=str(inst.id),
        payload={"exchange": inst.exchange, "symbol": inst.symbol, "currency": inst.currency},
    )
    return build_success_response(
        data=InstrumentResponse.model_validate(inst, from_attributes=True),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.get("", response_model=ApiResponse[list[InstrumentResponse]])
def list_instruments(
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    region: MarketRegion | None = None,
    exchange: str | None = None,
    active_only: bool = True,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> ApiResponse[list[InstrumentResponse]]:
    """List registered instruments with optional region/exchange filters."""
    items = InstrumentService().list_instruments(
        session,
        region=region,
        exchange=exchange,
        active_only=active_only,
        limit=limit,
        offset=offset,
    )
    return build_success_response(
        data=[InstrumentResponse.model_validate(i, from_attributes=True) for i in items],
        request_id=request_id,
        version=settings.APP_VERSION,
    )
