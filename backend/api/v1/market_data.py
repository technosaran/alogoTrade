"""Market data ingestion, providers, quality monitoring, and corporate action endpoints."""

from dataclasses import asdict
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal
import uuid

from fastapi import APIRouter, Query, status

from backend.api.deps import AppSettings, DbSession, RequestId
from backend.api.v1.schemas import (
    AdjustedBarPointResponse,
    AdjustedSeriesResponse,
    AppliedCorporateActionResponse,
    CorporateActionAttestRequest,
    CorporateActionCreateRequest,
    CorporateActionDiscrepancyResponse,
    CorporateActionResponse,
    DataQualityEventResponse,
    ExcludedCorporateActionResponse,
    IngestionRunResponse,
    IngestionSummaryResponse,
    IngestMarketDataRequest,
    MarketDataDashboardResponse,
    MarketDataQualityResponse,
    OhlcvBarResponse,
    ProviderCapabilitiesResponse,
    ProviderHealthResponse,
    UnavailableCorporateActionResponse,
)
from backend.core.exceptions import DomainValidationError
from backend.core.responses import ApiResponse, build_success_response
from backend.market_data.calendars import MarketCalendarService
from backend.market_data.corporate_actions import CorporateActionRegistryService
from backend.market_data.ingestion import SUPPORTED_BAR_TIMEFRAMES, MarketDataIngestionService
from backend.market_data.instruments import InstrumentService
from backend.market_data.providers import build_default_provider_registry
from backend.market_data.providers.csv_provider import (
    CsvMarketDataProvider,
    NseBhavcopyCsvAdapter,
)
from backend.market_data.providers.external_eod import StooqEodProvider
from backend.monitoring.audit import AuditService

router = APIRouter(prefix="/market-data", tags=["market-data"])


@router.get("/providers", response_model=ApiResponse[list[ProviderCapabilitiesResponse]])
def list_market_data_providers(
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[list[ProviderCapabilitiesResponse]]:
    """Return explicit capability, delay, licensing, and limitation specs for all providers."""
    registry = build_default_provider_registry()
    caps = [ProviderCapabilitiesResponse(**asdict(c)) for c in registry.list_capabilities()]
    return build_success_response(
        data=caps,
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.get("/providers/health", response_model=ApiResponse[list[ProviderHealthResponse]])
def check_market_data_provider_health(
    settings: AppSettings,
    request_id: RequestId,
    probe_network: bool = False,
) -> ApiResponse[list[ProviderHealthResponse]]:
    """Check health across configured free market data providers (passive unless probe_network)."""
    registry = build_default_provider_registry()
    reports = [
        ProviderHealthResponse(**asdict(r))
        for r in registry.check_all_health(probe_network=probe_network)
    ]
    return build_success_response(
        data=reports,
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.post("/ingest", response_model=ApiResponse[IngestionSummaryResponse])
def ingest_market_data(
    body: IngestMarketDataRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[IngestionSummaryResponse]:
    """Ingest normalized OHLCV bars from CSV, NSE Bhavcopy CSV, or optional free Stooq EOD."""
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
            is_delayed=True if body.is_delayed is None else body.is_delayed,
            delay_minutes=0 if body.delay_minutes is None else body.delay_minutes,
            source_symbol=body.source_symbol,
        )
    elif body.provider == "nse_bhavcopy_csv":
        if clean_tf != "1d":
            raise DomainValidationError(
                "nse_bhavcopy_csv provider only supports daily ('1d') EOD Bhavcopy files."
            )
        if not body.csv_text:
            raise DomainValidationError("csv_text is required when provider='nse_bhavcopy_csv'.")
        batch = NseBhavcopyCsvAdapter().parse_bhavcopy_csv(
            body.csv_text,
            spec,
            session_close_local=cal.session_close_local,
            is_adjusted=body.is_adjusted,
        )
    else:
        if clean_tf != "1d":
            raise DomainValidationError(
                "stooq_eod provider only supports delayed daily ('1d') bars."
            )
        resolved_sym = body.stooq_symbol
        if not resolved_sym:
            mappings = inst_svc.list_provider_mappings(
                session, instrument_id=inst.id, provider="stooq_eod", active_only=True
            )
            if mappings:
                resolved_sym = mappings[0].provider_symbol
        if not resolved_sym:
            raise DomainValidationError(
                "stooq_symbol is required when provider='stooq_eod' and no active "
                "provider mapping exists."
            )
        batch = StooqEodProvider().fetch_daily_bars(
            spec,
            resolved_sym,
            start_date=body.start_date,
            end_date=body.end_date,
            session_close_local=cal.session_close_local,
        )

    summary = MarketDataIngestionService(inst_svc).ingest_batch(
        session,
        inst.id,
        batch,
        ingest_actor=f"api:{request_id}",
    )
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
            "bars_conflicted": summary.bars_conflicted,
            "checksum_sha256": summary.raw_payload_checksum_sha256,
        },
    )
    return build_success_response(
        data=IngestionSummaryResponse(
            run_id=summary.run_id,
            provider=summary.provider,
            bars_inserted=summary.bars_inserted,
            bars_skipped=summary.bars_skipped,
            bars_conflicted=summary.bars_conflicted,
            is_delayed=summary.is_delayed,
            delay_minutes=summary.delay_minutes,
            license_note=summary.license_note,
            raw_payload_checksum_sha256=summary.raw_payload_checksum_sha256,
            data_quality_event_count=summary.data_quality_event_count,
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
    """Query persisted raw immutable OHLCV bars for an instrument."""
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


@router.get("/adjusted-bars", response_model=ApiResponse[AdjustedSeriesResponse])
def get_adjusted_market_bars(
    instrument_id: uuid.UUID,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    timeframe: str = "1d",
    start: datetime | None = None,
    end: datetime | None = None,
    include_dividends: bool = False,
    eligibility_policy: str = "VERIFIED_ONLY",
    include_unverified: bool = False,
    cutoff_mode: Literal["CURRENT_RETROSPECTIVE", "POINT_IN_TIME"] = "CURRENT_RETROSPECTIVE",
    ca_cutoff_date: date | None = None,
    limit: Annotated[int | None, Query(ge=1, le=5000)] = None,
) -> ApiResponse[AdjustedSeriesResponse]:
    """Return raw and CA-adjusted OHLCV bars enforcing explicit eligibility rules."""
    result = CorporateActionRegistryService().compute_adjusted_series(
        session,
        instrument_id,
        timeframe=timeframe,
        start=start,
        end=end,
        include_dividends=include_dividends,
        eligibility_policy=eligibility_policy,
        include_unverified=include_unverified,
        cutoff_mode=cutoff_mode,
        ca_cutoff_date=ca_cutoff_date,
        limit=limit,
    )
    return build_success_response(
        data=AdjustedSeriesResponse(
            instrument_id=result.instrument_id,
            timeframe=result.timeframe,
            eligibility_policy=result.eligibility_policy,
            include_dividends=result.include_dividends,
            methodology_version=result.methodology_version,
            cutoff_mode=result.cutoff_mode,
            ca_cutoff_date=result.ca_cutoff_date,
            is_point_in_time_safe=result.is_point_in_time_safe,
            is_verified_adjustment=result.is_verified_adjustment,
            adjustment_available=result.adjustment_available,
            applied_actions=[
                AppliedCorporateActionResponse(**asdict(a)) for a in result.applied_actions
            ],
            excluded_actions=[
                ExcludedCorporateActionResponse(**asdict(e)) for e in result.excluded_actions
            ],
            unavailable_actions=[
                UnavailableCorporateActionResponse(**asdict(u)) for u in result.unavailable_actions
            ],
            warnings=list(result.warnings),
            bars=[AdjustedBarPointResponse(**asdict(p)) for p in result.bars],
        ),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.get("/runs", response_model=ApiResponse[list[IngestionRunResponse]])
def list_ingestion_runs(
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    instrument_id: uuid.UUID | None = None,
    provider: str | None = None,
    status_filter: Annotated[str | None, Query(alias="status")] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> ApiResponse[list[IngestionRunResponse]]:
    """List reverse-chronological ingestion runs with raw checksum and conflict metrics."""
    rows = MarketDataIngestionService().list_ingestion_runs(
        session,
        instrument_id=instrument_id,
        provider=provider,
        status=status_filter,
        limit=limit,
    )
    return build_success_response(
        data=[IngestionRunResponse.model_validate(r, from_attributes=True) for r in rows],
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


@router.post("/quality/snapshot", response_model=ApiResponse[MarketDataQualityResponse])
def record_market_data_quality_snapshot(
    instrument_id: uuid.UUID,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    timeframe: str = "1d",
    as_of_utc: datetime | None = None,
) -> ApiResponse[MarketDataQualityResponse]:
    """Evaluate bar quality and persist an immutable trend snapshot into data_quality_events."""
    report, snap = MarketDataIngestionService().record_quality_snapshot(
        session,
        instrument_id,
        timeframe=timeframe,
        provider="system_snapshot",
        as_of_utc=as_of_utc,
        settings=settings,
    )
    AuditService().record(
        session,
        request_id=request_id,
        event_type="DATA_QUALITY_SNAPSHOT_RECORDED",
        entity_type="data_quality_event",
        entity_id=str(snap.id),
        payload={"instrument_id": str(instrument_id), "timeframe": timeframe},
    )
    return build_success_response(
        data=MarketDataQualityResponse.model_validate(report),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.get("/quality/events", response_model=ApiResponse[list[DataQualityEventResponse]])
def list_data_quality_events(
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    instrument_id: uuid.UUID | None = None,
    event_type: str | None = None,
    severity: str | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> ApiResponse[list[DataQualityEventResponse]]:
    """List append-only conflict, discontinuity, and quality snapshot trend events."""
    rows = MarketDataIngestionService().list_data_quality_events(
        session,
        instrument_id=instrument_id,
        event_type=event_type,
        severity=severity,
        limit=limit,
    )
    return build_success_response(
        data=[DataQualityEventResponse.model_validate(r, from_attributes=True) for r in rows],
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.get("/dashboard", response_model=ApiResponse[MarketDataDashboardResponse])
def get_market_data_dashboard(
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    timeframe: str = "1d",
    as_of_utc: datetime | None = None,
) -> ApiResponse[MarketDataDashboardResponse]:
    """Return multi-instrument coverage, freshness, providers, runs, and quality trends."""
    summary = MarketDataIngestionService().get_dashboard_summary(
        session,
        timeframe=timeframe,
        as_of_utc=as_of_utc,
        settings=settings,
    )
    registry = build_default_provider_registry()
    raw_inst_count = summary.get("instrument_count")
    inst_count = raw_inst_count if isinstance(raw_inst_count, int) else 0
    return build_success_response(
        data=MarketDataDashboardResponse(
            timeframe=str(summary["timeframe"]),
            instrument_count=inst_count,
            instruments=[
                MarketDataQualityResponse.model_validate(item)
                for item in summary["instruments"]  # type: ignore[attr-defined]
            ],
            providers=[
                ProviderCapabilitiesResponse(**asdict(c)) for c in registry.list_capabilities()
            ],
            recent_runs=[
                IngestionRunResponse.model_validate(r, from_attributes=True)
                for r in summary["recent_runs"]  # type: ignore[attr-defined]
            ],
            recent_quality_events=[
                DataQualityEventResponse.model_validate(e, from_attributes=True)
                for e in summary["recent_quality_events"]  # type: ignore[attr-defined]
            ],
        ),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.post(
    "/corporate-actions",
    response_model=ApiResponse[CorporateActionResponse],
    status_code=status.HTTP_201_CREATED,
)
def record_corporate_action(
    body: CorporateActionCreateRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[CorporateActionResponse]:
    """Record a canonical instrument corporate action with explicit verification provenance."""
    ca = CorporateActionRegistryService().record_action(
        session,
        instrument_id=body.instrument_id,
        action_type=body.action_type,
        ex_date=body.ex_date,
        ratio=body.ratio,
        cash_amount=body.cash_amount,
        subscription_price=body.subscription_price,
        rights_existing_shares=body.rights_existing_shares,
        rights_new_shares=body.rights_new_shares,
        record_date=body.record_date,
        effective_date=body.effective_date,
        new_symbol=body.new_symbol,
        target_instrument_id=body.target_instrument_id,
        source=body.source,
        source_url=body.source_url,
        source_document_checksum=body.source_document_checksum,
        verification_status=body.verification_status,
        is_manual_override=body.is_manual_override,
        note=body.note,
        idempotency_key=body.idempotency_key,
        apply_instrument_lifecycle=body.apply_instrument_lifecycle,
    )
    AuditService().record(
        session,
        request_id=request_id,
        event_type="INSTRUMENT_CORPORATE_ACTION_RECORDED",
        entity_type="instrument_corporate_action",
        entity_id=str(ca.id),
        payload={
            "instrument_id": str(ca.instrument_id),
            "action_type": ca.action_type,
            "ex_date": str(ca.ex_date),
            "verification_status": ca.verification_status,
        },
    )
    return build_success_response(
        data=CorporateActionResponse.model_validate(ca, from_attributes=True),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.get("/corporate-actions", response_model=ApiResponse[list[CorporateActionResponse]])
def list_corporate_actions(
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    instrument_id: uuid.UUID | None = None,
    action_type: str | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    limit: Annotated[int, Query(ge=1, le=2000)] = 200,
) -> ApiResponse[list[CorporateActionResponse]]:
    """List canonical instrument corporate actions chronologically."""
    rows = CorporateActionRegistryService().list_actions(
        session,
        instrument_id=instrument_id,
        action_type=action_type,
        start_date=start_date,
        end_date=end_date,
        limit=limit,
    )
    return build_success_response(
        data=[CorporateActionResponse.model_validate(r, from_attributes=True) for r in rows],
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.post(
    "/corporate-actions/{action_id}/attest",
    response_model=ApiResponse[CorporateActionResponse],
)
def attest_corporate_action(
    action_id: uuid.UUID,
    body: CorporateActionAttestRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[CorporateActionResponse]:
    """Update operator attestation metadata on a corporate action (never marks VERIFIED)."""
    ca = CorporateActionRegistryService().attest_action(
        session,
        action_id,
        verification_status=body.verification_status,
        note=body.note,
        source_document_checksum=body.source_document_checksum,
    )
    AuditService().record(
        session,
        request_id=request_id,
        event_type="INSTRUMENT_CORPORATE_ACTION_ATTESTED",
        entity_type="instrument_corporate_action",
        entity_id=str(ca.id),
        payload={"verification_status": ca.verification_status},
    )
    return build_success_response(
        data=CorporateActionResponse.model_validate(ca, from_attributes=True),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.post(
    "/corporate-actions/reconcile",
    response_model=ApiResponse[list[CorporateActionDiscrepancyResponse]],
)
def reconcile_corporate_actions(
    instrument_id: uuid.UUID,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    timeframe: str = "1d",
    discontinuity_threshold: Decimal = Decimal("0.25"),
    persist_events: bool = True,
) -> ApiResponse[list[CorporateActionDiscrepancyResponse]]:
    """Run corporate-action vs price-discontinuity diagnostic reconciliation."""
    discrepancies = CorporateActionRegistryService().reconcile_bars_with_corporate_actions(
        session,
        instrument_id,
        timeframe=timeframe,
        discontinuity_threshold=discontinuity_threshold,
        persist_events=persist_events,
    )
    return build_success_response(
        data=[CorporateActionDiscrepancyResponse(**asdict(d)) for d in discrepancies],
        request_id=request_id,
        version=settings.APP_VERSION,
    )
