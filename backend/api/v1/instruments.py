"""Instrument master, lifecycle transition, symbol history, and provider mapping endpoints."""

from datetime import date
from typing import Annotated
import uuid

from fastapi import APIRouter, Query, status

from backend.api.deps import AppSettings, DbSession, RequestId
from backend.api.v1.schemas import (
    InstrumentClassificationUpdateRequest,
    InstrumentLifecycleUpdateRequest,
    InstrumentProviderMappingRequest,
    InstrumentProviderMappingResponse,
    InstrumentRenameRequest,
    InstrumentResponse,
    InstrumentSymbolHistoryResponse,
    RegisterInstrumentRequest,
)
from backend.core.domain import AssetClass, MarketRegion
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
        sector=body.sector,
        industry=body.industry,
        base_currency=body.base_currency,
        quote_currency=body.quote_currency,
        lifecycle_status=body.lifecycle_status,
        underlying_symbol=body.underlying_symbol,
        expiry_date=body.expiry_date,
        strike_price=body.strike_price,
        option_type=body.option_type,
    )
    AuditService().record(
        session,
        request_id=request_id,
        event_type="INSTRUMENT_REGISTERED",
        entity_type="instrument",
        entity_id=str(inst.id),
        payload={
            "exchange": inst.exchange,
            "symbol": inst.symbol,
            "currency": inst.currency,
            "lifecycle_status": inst.lifecycle_status,
        },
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
    asset_class: AssetClass | None = None,
    lifecycle_status: str | None = None,
    query: str | None = None,
    active_only: bool = True,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> ApiResponse[list[InstrumentResponse]]:
    """List or search registered instruments with optional filters."""
    svc = InstrumentService()
    if query is not None or asset_class is not None or lifecycle_status is not None:
        items = svc.search_instruments(
            session,
            query=query,
            region=region,
            exchange=exchange,
            asset_class=asset_class,
            lifecycle_status=lifecycle_status,
            active_only=active_only,
            limit=limit,
            offset=offset,
        )
    else:
        items = svc.list_instruments(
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


@router.get(
    "/provider-mappings/resolve",
    response_model=ApiResponse[dict[str, object]],
)
def resolve_provider_mapping(
    provider: str,
    provider_symbol: str,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    as_of_date: date | None = None,
) -> ApiResponse[dict[str, object]]:
    """Resolve an external vendor symbol deterministically to a canonical instrument."""
    inst, mapping = InstrumentService().resolve_provider_symbol(
        session,
        provider=provider,
        provider_symbol=provider_symbol,
        as_of_date=as_of_date,
    )
    return build_success_response(
        data={
            "instrument": InstrumentResponse.model_validate(inst, from_attributes=True).model_dump(
                mode="json"
            ),
            "mapping": InstrumentProviderMappingResponse.model_validate(
                mapping, from_attributes=True
            ).model_dump(mode="json"),
        },
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.get(
    "/provider-mappings",
    response_model=ApiResponse[list[InstrumentProviderMappingResponse]],
)
def list_provider_mappings(
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    instrument_id: uuid.UUID | None = None,
    provider: str | None = None,
    active_only: bool = True,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> ApiResponse[list[InstrumentProviderMappingResponse]]:
    """List explicit vendor-to-canonical symbol mappings."""
    rows = InstrumentService().list_provider_mappings(
        session,
        instrument_id=instrument_id,
        provider=provider,
        active_only=active_only,
        limit=limit,
    )
    return build_success_response(
        data=[
            InstrumentProviderMappingResponse.model_validate(r, from_attributes=True) for r in rows
        ],
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.post(
    "/provider-mappings/{mapping_id}/deactivate",
    response_model=ApiResponse[InstrumentProviderMappingResponse],
)
def deactivate_provider_mapping(
    mapping_id: uuid.UUID,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    effective_to: date | None = None,
) -> ApiResponse[InstrumentProviderMappingResponse]:
    """Deactivate a vendor symbol mapping cleanly without deleting audit history."""
    mapping = InstrumentService().deactivate_provider_mapping(
        session, mapping_id, effective_to=effective_to
    )
    AuditService().record(
        session,
        request_id=request_id,
        event_type="INSTRUMENT_PROVIDER_MAPPING_DEACTIVATED",
        entity_type="instrument_provider_mapping",
        entity_id=str(mapping.id),
        payload={"provider": mapping.provider, "provider_symbol": mapping.provider_symbol},
    )
    return build_success_response(
        data=InstrumentProviderMappingResponse.model_validate(mapping, from_attributes=True),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.get("/{instrument_id}", response_model=ApiResponse[InstrumentResponse])
def get_instrument(
    instrument_id: uuid.UUID,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[InstrumentResponse]:
    """Fetch a single canonical instrument by UUID."""
    inst = InstrumentService().get_instrument(session, instrument_id)
    return build_success_response(
        data=InstrumentResponse.model_validate(inst, from_attributes=True),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.post("/{instrument_id}/lifecycle", response_model=ApiResponse[InstrumentResponse])
def update_instrument_lifecycle(
    instrument_id: uuid.UUID,
    body: InstrumentLifecycleUpdateRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[InstrumentResponse]:
    """Update instrument lifecycle status (ACTIVE/SUSPENDED/DELISTED/MERGED/RENAMED)."""
    inst = InstrumentService().update_lifecycle_status(
        session,
        instrument_id,
        lifecycle_status=body.lifecycle_status,
        reason=body.reason,
        source=body.source,
        effective_date=body.effective_date,
    )
    AuditService().record(
        session,
        request_id=request_id,
        event_type="INSTRUMENT_LIFECYCLE_UPDATED",
        entity_type="instrument",
        entity_id=str(inst.id),
        actor=body.source,
        payload={
            "lifecycle_status": inst.lifecycle_status,
            "is_active": inst.is_active,
            "reason": body.reason,
        },
    )
    return build_success_response(
        data=InstrumentResponse.model_validate(inst, from_attributes=True),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.post("/{instrument_id}/rename", response_model=ApiResponse[InstrumentResponse])
def rename_instrument_symbol(
    instrument_id: uuid.UUID,
    body: InstrumentRenameRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[InstrumentResponse]:
    """Rename canonical instrument symbol while preserving immutable symbol history."""
    inst = InstrumentService().rename_instrument_symbol(
        session,
        instrument_id,
        new_symbol=body.new_symbol,
        effective_date=body.effective_date,
        reason=body.reason,
        source=body.source,
    )
    AuditService().record(
        session,
        request_id=request_id,
        event_type="INSTRUMENT_SYMBOL_RENAMED",
        entity_type="instrument",
        entity_id=str(inst.id),
        actor=body.source,
        payload={"new_symbol": inst.symbol, "effective_date": str(body.effective_date)},
    )
    return build_success_response(
        data=InstrumentResponse.model_validate(inst, from_attributes=True),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.get(
    "/{instrument_id}/symbol-history",
    response_model=ApiResponse[list[InstrumentSymbolHistoryResponse]],
)
def list_instrument_symbol_history(
    instrument_id: uuid.UUID,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> ApiResponse[list[InstrumentSymbolHistoryResponse]]:
    """List append-only symbol rename and lifecycle audit entries for an instrument."""
    rows = InstrumentService().list_symbol_history(session, instrument_id, limit=limit)
    return build_success_response(
        data=[
            InstrumentSymbolHistoryResponse.model_validate(r, from_attributes=True) for r in rows
        ],
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.post(
    "/{instrument_id}/provider-mappings",
    response_model=ApiResponse[InstrumentProviderMappingResponse],
    status_code=status.HTTP_201_CREATED,
)
def create_instrument_provider_mapping(
    instrument_id: uuid.UUID,
    body: InstrumentProviderMappingRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[InstrumentProviderMappingResponse]:
    """Attach an explicit vendor symbol mapping to a canonical instrument."""
    mapping = InstrumentService().add_provider_mapping(
        session,
        instrument_id=instrument_id,
        provider=body.provider,
        provider_symbol=body.provider_symbol,
        provider_exchange=body.provider_exchange,
        effective_from=body.effective_from,
        effective_to=body.effective_to,
        is_primary=body.is_primary,
        notes=body.notes,
    )
    AuditService().record(
        session,
        request_id=request_id,
        event_type="INSTRUMENT_PROVIDER_MAPPING_CREATED",
        entity_type="instrument_provider_mapping",
        entity_id=str(mapping.id),
        payload={
            "instrument_id": str(instrument_id),
            "provider": mapping.provider,
            "provider_symbol": mapping.provider_symbol,
        },
    )
    return build_success_response(
        data=InstrumentProviderMappingResponse.model_validate(mapping, from_attributes=True),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.patch(
    "/{instrument_id}/classification",
    response_model=ApiResponse[InstrumentResponse],
)
def update_instrument_classification(
    instrument_id: uuid.UUID,
    body: InstrumentClassificationUpdateRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[InstrumentResponse]:
    """Set explicit sector/industry metadata for portfolio risk attribution."""
    inst = InstrumentService().update_sector_classification(
        session,
        instrument_id,
        sector=body.sector,
        industry=body.industry,
    )
    AuditService().record(
        session,
        request_id=request_id,
        event_type="INSTRUMENT_CLASSIFICATION_UPDATED",
        entity_type="instrument",
        entity_id=str(inst.id),
        actor=body.source,
        payload={"sector": inst.sector, "industry": inst.industry},
    )
    return build_success_response(
        data=InstrumentResponse.model_validate(inst, from_attributes=True),
        request_id=request_id,
        version=settings.APP_VERSION,
    )
