"""Phase 12 Global Market Expansion, Exchange Registry, FX & Cross-Market Risk endpoints."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Annotated
import uuid

from fastapi import APIRouter, Query, status

from backend.api.deps import AppSettings, DbSession, RequestId
from backend.api.v1.schemas_phase12 import RecordFxRateRequest, UpsertExchangeRequest
from backend.core.money import format_decimal
from backend.core.responses import ApiResponse, build_success_response
from backend.global_markets.service import GlobalMarketService

router = APIRouter(prefix="/global-markets", tags=["global-markets"])


@router.get("/exchanges", response_model=ApiResponse[list[dict[str, object]]])
def list_exchanges(
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[list[dict[str, object]]]:
    rows = GlobalMarketService(settings=settings).list_exchanges(session)
    return build_success_response(data=rows, request_id=request_id, version=settings.APP_VERSION)


@router.get("/exchanges/{exchange_code}", response_model=ApiResponse[dict[str, object]])
def get_exchange(
    exchange_code: str,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[dict[str, object]]:
    data = GlobalMarketService(settings=settings).get_exchange(session, exchange_code)
    return build_success_response(data=data, request_id=request_id, version=settings.APP_VERSION)


@router.put("/exchanges/{exchange_code}", response_model=ApiResponse[dict[str, object]])
def upsert_exchange(
    exchange_code: str,
    body: UpsertExchangeRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[dict[str, object]]:
    data = GlobalMarketService(settings=settings).upsert_exchange(
        session,
        code=exchange_code,
        canonical_name=body.canonical_name,
        mic_code=body.mic_code,
        country_code=body.country_code,
        market_region=body.market_region,
        trading_currency=body.trading_currency,
        timezone=body.timezone,
        calendar_code=body.calendar_code,
        trading_days=body.trading_days,
        session_windows=body.session_windows,
        supported_asset_classes=body.supported_asset_classes,
        supported_timeframes=body.supported_timeframes,
        settlement_cycle=body.settlement_cycle,
        settlement_conventions=body.settlement_conventions,
        default_tick_size=body.default_tick_size,
        default_lot_size=body.default_lot_size,
        compatible_providers=body.compatible_providers,
        support_tier=body.support_tier,
        limitations=body.limitations,
    )
    return build_success_response(data=data, request_id=request_id, version=settings.APP_VERSION)


@router.get("/corporate-action-rules", response_model=ApiResponse[list[dict[str, object]]])
def list_exchange_ca_rules(
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    exchange_code: str | None = None,
) -> ApiResponse[list[dict[str, object]]]:
    rows = GlobalMarketService(settings=settings).list_ca_rules(
        session, exchange_code=exchange_code
    )
    return build_success_response(data=rows, request_id=request_id, version=settings.APP_VERSION)


@router.get("/instruments/resolve", response_model=ApiResponse[dict[str, object]])
def resolve_global_instruments(
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    query: Annotated[str, Query(min_length=1, max_length=64)],
    exchange: str | None = None,
    as_of_date: date | None = None,
    include_inactive: bool = True,
) -> ApiResponse[dict[str, object]]:
    data = GlobalMarketService(settings=settings).resolve_instruments(
        session,
        query=query,
        exchange=exchange,
        as_of_date=as_of_date,
        include_inactive=include_inactive,
    )
    return build_success_response(data=data, request_id=request_id, version=settings.APP_VERSION)


@router.get("/fx/rates", response_model=ApiResponse[list[dict[str, object]]])
def list_fx_rates(
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    base_currency: str | None = None,
    quote_currency: str | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> ApiResponse[list[dict[str, object]]]:
    rows = GlobalMarketService(settings=settings).list_fx_rates(
        session, base_currency=base_currency, quote_currency=quote_currency, limit=limit
    )
    return build_success_response(data=rows, request_id=request_id, version=settings.APP_VERSION)


@router.post(
    "/fx/rates",
    response_model=ApiResponse[dict[str, object]],
    status_code=status.HTTP_201_CREATED,
)
def record_fx_rate(
    body: RecordFxRateRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[dict[str, object]]:
    data = GlobalMarketService(settings=settings).record_fx_rate(
        session,
        base_currency=body.base_currency,
        quote_currency=body.quote_currency,
        rate=body.rate,
        effective_at=body.effective_at,
        source=body.source,
        provenance_note=body.provenance_note,
        is_estimated=body.is_estimated,
        verification_status=body.verification_status,
        recorded_by=body.recorded_by,
        idempotency_key=body.idempotency_key,
    )
    return build_success_response(data=data, request_id=request_id, version=settings.APP_VERSION)


@router.get("/fx/convert", response_model=ApiResponse[dict[str, object]])
def resolve_fx_conversion(
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    from_currency: Annotated[str, Query(min_length=3, max_length=3)],
    to_currency: Annotated[str, Query(min_length=3, max_length=3)],
    as_of_utc: datetime | None = None,
    max_age_hours: Annotated[int, Query(ge=1, le=8760)] = 72,
) -> ApiResponse[dict[str, object]]:
    eval_now = as_of_utc if as_of_utc is not None else datetime.now(UTC)
    res = GlobalMarketService(settings=settings).resolve_fx_rate(
        session,
        from_currency,
        to_currency,
        as_of_utc=eval_now,
        max_age_hours=max_age_hours,
    )
    return build_success_response(
        data={
            "from_currency": res.from_currency,
            "to_currency": res.to_currency,
            "status": res.status,
            "rate": format_decimal(res.rate) if res.rate is not None else None,
            "fx_rate_id": str(res.fx_rate_id) if res.fx_rate_id else None,
            "effective_at": res.effective_at.isoformat() if res.effective_at else None,
            "age_hours": round(res.age_hours, 2) if res.age_hours is not None else None,
            "inverted": res.inverted,
            "source": res.source,
            "verification_status": res.verification_status,
            "reason": res.reason,
        },
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.get("/accounts/{account_id}/valuation", response_model=ApiResponse[dict[str, object]])
def get_global_account_valuation(
    account_id: uuid.UUID,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    as_of_utc: datetime | None = None,
    max_fx_age_hours: Annotated[int, Query(ge=1, le=8760)] = 72,
    record_fx_audit: bool = False,
) -> ApiResponse[dict[str, object]]:
    data = GlobalMarketService(settings=settings).evaluate_global_portfolio_valuation(
        session,
        account_id,
        as_of_utc=as_of_utc,
        max_fx_age_hours=max_fx_age_hours,
        record_fx_audit=record_fx_audit,
    )
    return build_success_response(data=data, request_id=request_id, version=settings.APP_VERSION)


@router.get(
    "/accounts/{account_id}/cross-market-risk", response_model=ApiResponse[dict[str, object]]
)
def get_global_cross_market_risk(
    account_id: uuid.UUID,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    as_of_utc: datetime | None = None,
    lookback_days: Annotated[int, Query(ge=10, le=2000)] = 60,
    min_observations: Annotated[int, Query(ge=5, le=500)] = 15,
    max_fx_age_hours: Annotated[int, Query(ge=1, le=8760)] = 72,
) -> ApiResponse[dict[str, object]]:
    data = GlobalMarketService(settings=settings).compute_cross_market_risk(
        session,
        account_id,
        as_of_utc=as_of_utc,
        lookback_days=lookback_days,
        min_observations=min_observations,
        max_fx_age_hours=max_fx_age_hours,
    )
    return build_success_response(data=data, request_id=request_id, version=settings.APP_VERSION)


@router.get("/providers/matrix", response_model=ApiResponse[dict[str, object]])
def get_global_provider_matrix(
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[dict[str, object]]:
    data = GlobalMarketService(settings=settings).get_provider_matrix(session)
    return build_success_response(data=data, request_id=request_id, version=settings.APP_VERSION)
