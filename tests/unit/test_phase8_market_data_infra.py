"""Phase 8 unit tests: providers, Bhavcopy normalization, conflicts, calendars, CAs & lifecycle."""

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
import uuid

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from backend.core.config import Settings
from backend.core.domain import (
    AssetClass,
    MarketRegion,
    OrderSide,
    OrderStatus,
    OrderType,
)
from backend.core.exceptions import ConflictError, DependencyUnavailableError, DomainValidationError
from backend.execution.fees import FeeScheduleService
from backend.execution.oms import OrderManagementService
from backend.market_data.calendars import (
    SUPPORTED_VERIFICATION_METHODS,
    MarketCalendarService,
)
from backend.market_data.corporate_actions import CorporateActionRegistryService
from backend.market_data.ingestion import MarketDataIngestionService
from backend.market_data.instruments import InstrumentService
from backend.market_data.providers import (
    MAX_CSV_BYTES,
    build_default_provider_registry,
    sanitize_csv_cell,
)
from backend.market_data.providers.csv_provider import (
    CsvMarketDataProvider,
    NseBhavcopyCsvAdapter,
)
from backend.market_data.providers.external_eod import StooqEodProvider, _default_http_get
from backend.portfolio.ledger import PortfolioAccountingService
from backend.risk.policies import RiskPolicyService
from backend.storage.base import Base
import backend.storage.models  # noqa: F401
from backend.storage.models.market_data import DataQualityEventModel, OhlcvBarModel


def _make_session() -> Session:
    engine = create_engine("sqlite+pysqlite:///:memory:", future=True)

    @event.listens_for(engine, "connect")
    def _enable_fk(dbapi_conn: Any, _conn_record: Any) -> None:
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(engine)
    session_local = sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True)
    return session_local()


def _seed_tcs(session: Session) -> tuple[uuid.UUID, InstrumentService]:
    cal_svc = MarketCalendarService()
    cal_svc.seed_defaults(session)
    inst_svc = InstrumentService(cal_svc)
    tcs = inst_svc.register_instrument(
        session,
        symbol="TCS",
        exchange="NSE",
        region=MarketRegion.INDIA,
        asset_class=AssetClass.EQUITY,
        currency="INR",
        tick_size=Decimal("0.05"),
        lot_size=Decimal("1"),
        calendar_code="NSE_CASH",
        isin="INE467B01029",
    )
    return tcs.id, inst_svc


def test_provider_registry_contracts_health_and_security_guards() -> None:
    registry = build_default_provider_registry()
    caps = {c.provider_name: c for c in registry.list_capabilities()}
    assert set(caps) == {"local_csv", "nse_bhavcopy_csv", "stooq_eod"}
    assert caps["stooq_eod"].is_delayed is True
    assert caps["stooq_eod"].default_delay_minutes == 1440
    assert caps["nse_bhavcopy_csv"].supported_exchanges == ("NSE",)
    assert len(caps["local_csv"].limitations) >= 2

    passive_health = {h.provider_name: h for h in registry.check_all_health(probe_network=False)}
    assert all(h.is_available for h in passive_health.values())

    # HTTP scheme check and bounded retry exhaustion
    with pytest.raises(DomainValidationError, match="HTTPS"):
        _default_http_get("http://example.com/data.csv", 1.0)

    attempts = {"count": 0}

    def _flaky_fetcher(_url: str, _timeout: float) -> str:
        attempts["count"] += 1
        raise TimeoutError("transient timeout")

    stooq = StooqEodProvider(
        fetcher=_flaky_fetcher,
        max_retries=2,
        retry_backoff_seconds=0.0,
    )
    session = _make_session()
    try:
        tcs_id, inst_svc = _seed_tcs(session)
        spec = inst_svc.to_spec(inst_svc.get_instrument(session, tcs_id))
        with pytest.raises(DependencyUnavailableError, match="after 3 attempt"):
            stooq.fetch_daily_bars(spec, "tcs.in")
        assert attempts["count"] == 3

        # Oversized CSV rejected cleanly
        huge = "timestamp,open,high,low,close,volume\n" + ("x" * MAX_CSV_BYTES)
        with pytest.raises(DomainValidationError, match="maximum allowed size"):
            CsvMarketDataProvider().parse_csv_text(huge, spec)
    finally:
        session.close()

    # Formula injection neutralization
    assert sanitize_csv_cell("=CMD|' /C calc'!A0") == "'=CMD|' /C calc'!A0"
    assert sanitize_csv_cell("+SUM(1,2)") == "'+SUM(1,2)"
    assert sanitize_csv_cell("-12.5", allow_signed_number=True) == "-12.5"


def test_nse_bhavcopy_classic_udiff_lineage_and_conflict_preservation() -> None:
    session = _make_session()
    try:
        tcs_id, inst_svc = _seed_tcs(session)
        spec = inst_svc.to_spec(inst_svc.get_instrument(session, tcs_id))

        classic_csv = (
            "SYMBOL,SERIES,OPEN,HIGH,LOW,CLOSE,TOTTRDQTY,TIMESTAMP\n"
            "INFY,EQ,1500,1520,1495,1510,1000,02-JAN-2026\n"
            "TCS,EQ,4000,4050,3980,4020,2500,02-JAN-2026\n"
        )
        batch1 = NseBhavcopyCsvAdapter().parse_bhavcopy_csv(classic_csv, spec)
        assert len(batch1.bars) == 1
        assert batch1.bars[0].close == Decimal("4020")
        assert batch1.bars[0].timestamp == datetime(2026, 1, 2, 10, 0, tzinfo=UTC)
        assert batch1.raw_timestamps == ("02-JAN-2026",)
        assert batch1.raw_payload_checksum_sha256 is not None

        svc = MarketDataIngestionService(inst_svc)
        sum1 = svc.ingest_batch(session, tcs_id, batch1, ingest_actor="unit-test")
        assert sum1.bars_inserted == 1
        assert sum1.bars_conflicted == 0

        # Idempotent re-ingest skips without conflict
        sum_dup = svc.ingest_batch(session, tcs_id, batch1, ingest_actor="unit-test")
        assert sum_dup.bars_inserted == 0
        assert sum_dup.bars_skipped == 1
        assert sum_dup.bars_conflicted == 0

        # Conflicting UDiFF payload at same timestamp must NOT overwrite persisted bar
        udiff_conflict_csv = (
            "TckrSymb,SctySrs,OpnPric,HghPric,LwPric,ClsPric,TtlTradgVol,TradDt\n"
            "TCS,EQ,4000,4100,3980,4099,2500,2026-01-02\n"
            "TCS,EQ,4025,4060,4010,4045,3000,2026-01-05\n"
        )
        batch2 = NseBhavcopyCsvAdapter().parse_bhavcopy_csv(udiff_conflict_csv, spec)
        sum2 = svc.ingest_batch(session, tcs_id, batch2, ingest_actor="unit-test")
        assert sum2.bars_inserted == 1
        assert sum2.bars_skipped == 1
        assert sum2.bars_conflicted == 1
        assert sum2.data_quality_event_count == 1

        stored_bars = svc.query_bars(session, tcs_id, timeframe="1d")
        assert len(stored_bars) == 2
        assert stored_bars[0].close == Decimal("4020")
        assert stored_bars[0].raw_timestamp_str == "02-JAN-2026"
        assert stored_bars[1].close == Decimal("4045")

        events = svc.list_data_quality_events(
            session, instrument_id=tcs_id, event_type="CONFLICT_BAR"
        )
        assert len(events) == 1
        assert isinstance(events[0], DataQualityEventModel)
    finally:
        session.close()


def test_phase8_calendars_and_muhurat_special_session() -> None:
    session = _make_session()
    try:
        assert SUPPORTED_VERIFICATION_METHODS == frozenset()
        cal_svc = MarketCalendarService()
        cal_svc.seed_defaults(session)
        cals = {c.code: c for c in cal_svc.list_calendars(session)}
        assert {"NSE_CASH", "BSE_CASH", "NYSE_CASH", "NASDAQ_CASH", "LSE_CASH", "FX_24X5"} <= set(
            cals
        )
        assert all(c.verification_status == "SAMPLE_DEFAULT" for c in cals.values())

        bse_ov = cal_svc.list_overrides(session, "BSE_CASH")
        bse_dates = {o.session_date: o for o in bse_ov}
        assert date(2026, 8, 15) in bse_dates
        assert date(2026, 11, 8) in bse_dates
        muhurat = bse_dates[date(2026, 11, 8)]
        assert muhurat.override_type == "SPECIAL_SESSION"
        assert muhurat.is_closed is False

        # Diwali Muhurat 2026-11-08 18:30 IST (= 13:00 UTC) is open without require_verified
        status_muhurat = cal_svc.evaluate_session(
            session,
            "BSE_CASH",
            at_utc=datetime(2026, 11, 8, 13, 0, tzinfo=UTC),
            require_verified_coverage=False,
        )
        assert status_muhurat.is_open is True
        assert status_muhurat.override_type == "SPECIAL_SESSION"

        # Verify fail-closed remains when require_verified_coverage=True
        status_strict = cal_svc.evaluate_session(
            session,
            "BSE_CASH",
            at_utc=datetime(2026, 11, 8, 13, 0, tzinfo=UTC),
            require_verified_coverage=True,
        )
        assert status_strict.is_open is False
    finally:
        session.close()


def test_corporate_actions_adjusted_series_and_reconciliation() -> None:
    session = _make_session()
    try:
        tcs_id, inst_svc = _seed_tcs(session)
        spec = inst_svc.to_spec(inst_svc.get_instrument(session, tcs_id))

        # Raw 2-for-1 unadjusted split drop from 4000 -> 2000 on 2026-01-12
        csv_bars = (
            "timestamp,open,high,low,close,volume\n"
            "2026-01-08,3950,4020,3940,4000,1000\n"
            "2026-01-09,4000,4040,3990,4000,1000\n"
            "2026-01-12,2000,2030,1990,2000,2000\n"
        )
        batch = CsvMarketDataProvider().parse_csv_text(csv_bars, spec, timeframe="1d")
        MarketDataIngestionService(inst_svc).ingest_batch(session, tcs_id, batch)

        ca_svc = CorporateActionRegistryService(inst_svc)
        # Missing CA flagged as CA_PRICE_DISCONTINUITY
        missing_disc = ca_svc.reconcile_bars_with_corporate_actions(
            session, tcs_id, timeframe="1d", persist_events=True
        )
        assert any(d.discrepancy_type == "MISSING_CORPORATE_ACTION" for d in missing_disc)

        # Record 2:1 SPLIT on 2026-01-12 (stays UNVERIFIED_MANUAL; VERIFIED forbidden)
        with pytest.raises(DomainValidationError, match="VERIFIED"):
            ca_svc.record_action(
                session,
                instrument_id=tcs_id,
                action_type="SPLIT",
                ex_date=date(2026, 1, 12),
                ratio=Decimal("2"),
                verification_status="VERIFIED",
            )

        ca = ca_svc.record_action(
            session,
            instrument_id=tcs_id,
            action_type="SPLIT",
            ex_date=date(2026, 1, 12),
            ratio=Decimal("2"),
            note="2-for-1 split",
        )
        assert ca.verification_status == "UNVERIFIED_MANUAL"

        # Conflicting terms on same (instrument_id, action_type, ex_date) fails closed
        with pytest.raises(ConflictError):
            ca_svc.record_action(
                session,
                instrument_id=tcs_id,
                action_type="SPLIT",
                ex_date=date(2026, 1, 12),
                ratio=Decimal("3"),
                idempotency_key="conflict-key",
            )

        # Fail-closed default excludes UNVERIFIED_MANUAL split
        default_adj = ca_svc.compute_adjusted_series(session, tcs_id, timeframe="1d")
        assert len(default_adj.applied_actions) == 0
        assert len(default_adj.excluded_actions) == 1
        assert default_adj.bars[0].adjusted_close == Decimal("4000.00000000")

        # Raw bars in DB remain unaltered while explicit exploratory opt-in scales pre-ex-date rows
        opt_in_adj = ca_svc.compute_adjusted_series(
            session, tcs_id, timeframe="1d", include_unverified=True
        )
        assert opt_in_adj.is_verified_adjustment is False
        assert len(opt_in_adj.applied_actions) == 1
        assert opt_in_adj.bars[0].raw_close == Decimal("4000")
        assert opt_in_adj.bars[0].adjusted_close == Decimal("2000.00000000")
        assert opt_in_adj.bars[0].adjusted_volume == Decimal("2000.00000000")
        assert opt_in_adj.bars[2].adjusted_close == Decimal("2000.00000000")
        assert isinstance(
            session.execute(
                OhlcvBarModel.__table__.select().where(OhlcvBarModel.instrument_id == tcs_id)
            ).first(),
            object,
        )
    finally:
        session.close()


def test_instrument_fno_mappings_symbol_history_and_lifecycle_risk_gate() -> None:
    session = _make_session()
    try:
        tcs_id, inst_svc = _seed_tcs(session)

        # F&O contract registration
        opt = inst_svc.register_instrument(
            session,
            symbol="NIFTY26JAN25000CE",
            exchange="NSE",
            region=MarketRegion.INDIA,
            asset_class=AssetClass.OPTIONS,
            currency="INR",
            tick_size=Decimal("0.05"),
            lot_size=Decimal("25"),
            calendar_code="NSE_CASH",
            segment="NFO",
            underlying_symbol="NIFTY",
            expiry_date=date(2026, 1, 29),
            strike_price=Decimal("25000"),
            option_type="CE",
        )
        assert opt.option_type == "CE"
        assert opt.lot_size == Decimal("25")

        # Provider mapping & collision protection
        inst_svc.add_provider_mapping(
            session,
            instrument_id=tcs_id,
            provider="stooq_eod",
            provider_symbol="tcs.in",
        )
        with pytest.raises(ConflictError, match="already mapped"):
            inst_svc.add_provider_mapping(
                session,
                instrument_id=opt.id,
                provider="stooq_eod",
                provider_symbol="tcs.in",
            )
        resolved_inst, _ = inst_svc.resolve_provider_symbol(
            session, provider="stooq_eod", provider_symbol="tcs.in"
        )
        assert resolved_inst.id == tcs_id

        # Symbol rename writes immutable history
        inst_svc.rename_instrument_symbol(
            session,
            tcs_id,
            new_symbol="TCS_NEW",
            effective_date=date(2026, 2, 1),
            reason="Test rename",
        )
        hist = inst_svc.list_symbol_history(session, tcs_id)
        assert len(hist) == 1
        assert hist[0].old_symbol == "TCS"
        assert hist[0].new_symbol == "TCS_NEW"

        # Delisted instrument fails pre-trade risk validation cleanly
        inst_svc.update_lifecycle_status(
            session,
            tcs_id,
            lifecycle_status="DELISTED",
            reason="Delisted test",
        )
        acct = PortfolioAccountingService().create_account(
            session,
            name="phase8-test",
            base_currency="INR",
            initial_cash=Decimal("100000"),
        )
        FeeScheduleService().seed_defaults(session)
        policy = RiskPolicyService().seed_default_policy(session)
        policy.enforce_market_hours = False
        session.flush()

        tcs_spec = inst_svc.to_spec(inst_svc.get_instrument(session, tcs_id))
        assert tcs_spec.lifecycle_status == "DELISTED"
        assert tcs_spec.is_active is False

        oms = OrderManagementService(
            settings=Settings(_env_file=None, TRADING_MODE="paper", LIVE_TRADING_ENABLED=False),
        )
        res = oms.submit_order(
            session,
            account_id=acct.id,
            instrument_id=tcs_id,
            idempotency_key="p8-delisted-rej",
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            quantity=Decimal("1"),
            limit_price=Decimal("100"),
            as_of_utc=datetime(2026, 2, 2, 10, 0, tzinfo=UTC),
        )
        assert res.risk_approved is False
        assert res.order.status == OrderStatus.RISK_REJECTED.value
        assert "DELISTED" in (res.order.rejection_reason or "")
    finally:
        session.close()
