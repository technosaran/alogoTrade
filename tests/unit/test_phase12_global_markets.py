"""Unit tests for Phase 12 Global Market Expansion & Multi-Exchange Infrastructure."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
import uuid

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from backend.core.config import Settings
from backend.core.domain import (
    AssetClass,
    ExecutionEnvironment,
    FeeBreakdown,
    MarketRegion,
    OrderSide,
)
from backend.core.exceptions import ConflictError, DomainValidationError
from backend.global_markets.service import GlobalMarketService
from backend.market_data.calendars import MarketCalendarService
from backend.market_data.ingestion import MarketDataIngestionService
from backend.market_data.instruments import InstrumentService
from backend.market_data.providers import build_default_provider_registry
from backend.market_data.providers.csv_provider import CsvMarketDataProvider
from backend.portfolio.ledger import PortfolioAccountingService
from backend.storage.base import Base
import backend.storage.models  # noqa: F401
from backend.storage.models.orders_and_audit import OrderFillModel, OrderModel
from backend.storage.models.portfolio import PortfolioAccountModel


def _setup_session() -> tuple[Session, Settings]:
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        future=True,
    )

    @event.listens_for(engine, "connect")
    def _fk_on(dbapi_conn: Any, _rec: Any) -> None:
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    session = factory()
    settings = Settings(_env_file=None, TRADING_MODE="paper", LIVE_TRADING_ENABLED=False)
    GlobalMarketService(settings=settings).seed_defaults(session)
    session.flush()
    return session, settings


def _record_fill(
    session: Session,
    ledger: PortfolioAccountingService,
    account: PortfolioAccountModel,
    instrument: Any,
    *,
    qty: Decimal,
    price: Decimal,
    filled_at: datetime,
) -> None:
    ord_id, fill_id = uuid.uuid4(), uuid.uuid4()
    session.add(
        OrderModel(
            id=ord_id,
            account_id=account.id,
            instrument_id=instrument.id,
            idempotency_key=f"p12-ord-{ord_id}",
            client_order_id=f"p12-cli-{ord_id}",
            request_hash="c" * 64,
            environment="PAPER",
            strategy_id="global_strat",
            side="BUY",
            order_type="MARKET",
            time_in_force="DAY",
            quantity=qty,
            filled_quantity=qty,
            status="FILLED",
            fee_schedule_code="ZERO_FEE",
            reserved_cash_amount=Decimal("0"),
            created_at=filled_at,
            updated_at=filled_at,
        )
    )
    session.flush()
    session.add(
        OrderFillModel(
            id=fill_id,
            order_id=ord_id,
            external_fill_id=f"p12-fill-{fill_id}",
            fill_quantity=qty,
            fill_price=price,
            reference_price=price,
            fee_schedule_code="ZERO_FEE",
            fees_are_estimate=False,
            net_cash_delta=-(qty * price),
            filled_at=filled_at,
        )
    )
    session.flush()
    if account.base_currency.upper() == instrument.currency.upper():
        ledger.apply_fill_settlement(
            session,
            account_id=account.id,
            instrument=instrument,
            order_id=ord_id,
            fill_id=fill_id,
            side=OrderSide.BUY,
            fill_quantity=qty,
            fill_price=price,
            fees=FeeBreakdown(
                Decimal("0"),
                Decimal("0"),
                Decimal("0"),
                Decimal("0"),
                Decimal("0"),
                False,
                "ZERO_FEE",
            ),
            order_reserved_remaining=Decimal("0"),
            occurred_at=filled_at,
        )


def test_exchange_registry_support_tiers_and_validation() -> None:
    """Only NSE is PRIMARY_SUPPORTED; unverified statuses or bad timezones fail closed."""
    session, settings = _setup_session()
    try:
        gm = GlobalMarketService(settings=settings)
        exchanges = {str(e["code"]): e for e in gm.list_exchanges(session)}
        assert exchanges["NSE"]["support_tier"] == "PRIMARY_SUPPORTED"
        assert exchanges["NSE"]["is_operationally_supported"] is True
        assert exchanges["BSE"]["support_tier"] == "RESEARCH_IMPORT_ONLY"
        assert exchanges["NYSE"]["support_tier"] == "RESEARCH_IMPORT_ONLY"
        assert exchanges["NASDAQ"]["support_tier"] == "RESEARCH_IMPORT_ONLY"
        assert exchanges["LSE"]["support_tier"] == "EXTENSIBLE_TEMPLATE"
        assert exchanges["NYSE"]["is_operationally_supported"] is False

        with pytest.raises(DomainValidationError):
            gm.upsert_exchange(
                session,
                code="TYO",
                canonical_name="Tokyo Stock Exchange",
                mic_code="XTKS",
                country_code="JP",
                market_region="GLOBAL",
                trading_currency="JPY",
                timezone="Invalid/Zone",
                calendar_code="NSE_CASH",
                trading_days=[0, 1, 2, 3, 4],
                session_windows={"open_local": "09:00", "close_local": "15:00"},
                supported_asset_classes=["EQUITY"],
                supported_timeframes=["1d"],
                settlement_cycle="T+2",
                settlement_conventions={"cycle": "T+2"},
                default_tick_size=Decimal("1"),
                default_lot_size=Decimal("100"),
                compatible_providers=["local_csv"],
                support_tier="EXTENSIBLE_TEMPLATE",
                limitations=["Sample template only."],
            )
    finally:
        session.close()


def test_cross_exchange_symbol_collision_and_rename_history() -> None:
    """Identical symbols across NSE and NYSE never collide globally and resolve cleanly."""
    session, settings = _setup_session()
    try:
        inst_svc = InstrumentService()
        nse_tcs = inst_svc.register_instrument(
            session,
            symbol="TCS",
            exchange="NSE",
            region=MarketRegion.INDIA,
            asset_class=AssetClass.EQUITY,
            currency="INR",
            tick_size=Decimal("0.05"),
            lot_size=Decimal("1"),
            calendar_code="NSE_CASH",
        )
        nyse_tcs = inst_svc.register_instrument(
            session,
            symbol="TCS",
            exchange="NYSE",
            region=MarketRegion.GLOBAL,
            asset_class=AssetClass.EQUITY,
            currency="USD",
            tick_size=Decimal("0.01"),
            lot_size=Decimal("1"),
            calendar_code="NYSE_CASH",
        )
        assert nse_tcs.id != nyse_tcs.id

        # Duplicate on same exchange must fail with ConflictError
        with pytest.raises(ConflictError):
            inst_svc.register_instrument(
                session,
                symbol="TCS",
                exchange="NSE",
                region=MarketRegion.INDIA,
                asset_class=AssetClass.EQUITY,
                currency="INR",
                tick_size=Decimal("0.05"),
                lot_size=Decimal("1"),
                calendar_code="NSE_CASH",
            )

        gm = GlobalMarketService(settings=settings)
        unqualified = gm.resolve_instruments(session, query="TCS")
        assert unqualified["collision_detected"] is True
        assert unqualified["warning"] is not None
        raw_unq = unqualified["matches"]
        assert isinstance(raw_unq, list)
        assert len(raw_unq) == 2

        qualified = gm.resolve_instruments(session, query="NYSE:TCS")
        assert qualified["collision_detected"] is False
        raw_matches = qualified["matches"]
        assert isinstance(raw_matches, list)
        matches = [m for m in raw_matches if isinstance(m, dict)]
        assert len(matches) == 1
        assert matches[0]["canonical_symbol"] == "NYSE:TCS"
        assert matches[0]["currency"] == "USD"

        # Ticker change history resolution
        inst_svc.rename_instrument_symbol(
            session,
            nyse_tcs.id,
            new_symbol="TCSX",
            effective_date=date(2026, 6, 1),
            reason="Global ticker change",
        )
        hist = gm.resolve_instruments(
            session, query="TCS", exchange="NYSE", as_of_date=date(2026, 5, 1)
        )
        raw_h = hist["matches"]
        assert isinstance(raw_h, list)
        h_matches = [m for m in raw_h if isinstance(m, dict)]
        assert any(m["canonical_symbol"] == "NYSE:TCSX" for m in h_matches)
    finally:
        session.close()


def test_daylight_saving_transitions_preserve_exact_utc_bounds() -> None:
    """NYSE and LSE session UTC close timestamps shift accurately across DST transitions."""
    session, _settings = _setup_session()
    try:
        cal = MarketCalendarService()
        # Before US DST (2026-03-06, EST = UTC-5 -> 16:00 local = 21:00 UTC)
        assert (
            cal.evaluate_session(
                session, "NYSE_CASH", datetime(2026, 3, 6, 20, 55, tzinfo=UTC)
            ).is_open
            is True
        )
        assert (
            cal.evaluate_session(
                session, "NYSE_CASH", datetime(2026, 3, 6, 21, 5, tzinfo=UTC)
            ).is_open
            is False
        )
        # After US spring-forward (2026-03-09, EDT = UTC-4 -> 16:00 local = 20:00 UTC)
        assert (
            cal.evaluate_session(
                session, "NYSE_CASH", datetime(2026, 3, 9, 19, 55, tzinfo=UTC)
            ).is_open
            is True
        )
        assert (
            cal.evaluate_session(
                session, "NYSE_CASH", datetime(2026, 3, 9, 20, 5, tzinfo=UTC)
            ).is_open
            is False
        )
        # After US fall-back (2026-11-02, EST = UTC-5 -> 16:00 local = 21:00 UTC)
        assert (
            cal.evaluate_session(
                session, "NYSE_CASH", datetime(2026, 11, 2, 20, 55, tzinfo=UTC)
            ).is_open
            is True
        )
        assert (
            cal.evaluate_session(
                session, "NYSE_CASH", datetime(2026, 11, 2, 21, 5, tzinfo=UTC)
            ).is_open
            is False
        )
        # UK BST transition (2026-03-27 GMT 16:30 vs 2026-03-30 BST 15:30 UTC)
        assert (
            cal.evaluate_session(
                session, "LSE_CASH", datetime(2026, 3, 27, 16, 25, tzinfo=UTC)
            ).is_open
            is True
        )
        assert (
            cal.evaluate_session(
                session, "LSE_CASH", datetime(2026, 3, 30, 15, 35, tzinfo=UTC)
            ).is_open
            is False
        )
    finally:
        session.close()


def test_provider_matrix_capabilities_and_free_tier_honesty() -> None:
    """Provider registry accurately reports delayed/EOD limits and never claims realtime."""
    session, settings = _setup_session()
    try:
        reg = build_default_provider_registry()
        caps = reg.list_capabilities()
        by_name = {c.provider_name: c for c in caps}
        assert any("csv" in name and not c.requires_api_key for name, c in by_name.items())
        assert by_name["stooq_eod"].is_delayed is True
        assert by_name["stooq_eod"].default_delay_minutes > 0

        matrix = GlobalMarketService(settings=settings).get_provider_matrix(session)
        assert matrix["realtime_global_data_available"] is False
    finally:
        session.close()


def test_pit_fx_conversion_staleness_and_multicurrency_valuation() -> None:
    """PIT FX blocks future rates, detects stale FX fail-closed, and decomposes FX P&L."""
    session, settings = _setup_session()
    try:
        gm = GlobalMarketService(settings=settings)
        inst_svc = InstrumentService()
        nyse_aapl = inst_svc.register_instrument(
            session,
            symbol="AAPL",
            exchange="NYSE",
            region=MarketRegion.GLOBAL,
            asset_class=AssetClass.EQUITY,
            currency="USD",
            tick_size=Decimal("0.01"),
            lot_size=Decimal("1"),
            calendar_code="NYSE_CASH",
            sector="TECH",
        )
        ing = MarketDataIngestionService(inst_svc)
        batch = CsvMarketDataProvider().parse_csv_text(
            "timestamp,open,high,low,close,volume\n"
            "2026-01-15T21:00:00+00:00,100,101,99,100,10000\n"
            "2026-01-16T21:00:00+00:00,110,111,109,110,10000\n",
            inst_svc.to_spec(nyse_aapl),
            timeframe="1d",
        )
        ing.ingest_batch(session, nyse_aapl.id, batch, ingest_actor="p12_unit")

        ledger = PortfolioAccountingService(ing)
        acct = ledger.create_account(
            session,
            name="P12-Global-FX",
            base_currency="INR",
            initial_cash=Decimal("100000"),
            environment=ExecutionEnvironment.PAPER,
            created_at=datetime(2026, 1, 15, 20, 0, tzinfo=UTC),
        )
        _record_fill(
            session,
            ledger,
            acct,
            nyse_aapl,
            qty=Decimal("10"),
            price=Decimal("100"),
            filled_at=datetime(2026, 1, 15, 21, 0, tzinfo=UTC),
        )

        # Without FX rate -> price_complete=True, fx_complete=False, valuation_complete=False
        eval_t2 = datetime(2026, 1, 16, 21, 5, tzinfo=UTC)
        val_missing = gm.evaluate_global_portfolio_valuation(session, acct.id, as_of_utc=eval_t2)
        assert val_missing["price_complete"] is True
        assert val_missing["fx_complete"] is False
        assert val_missing["valuation_complete"] is False
        assert val_missing["total_equity_base"] is None

        # Record PIT USD/INR at t1 (80.0) and t2 (85.0), plus future t3 (95.0)
        gm.record_fx_rate(
            session,
            base_currency="USD",
            quote_currency="INR",
            rate=Decimal("80.0"),
            effective_at=datetime(2026, 1, 15, 21, 0, tzinfo=UTC),
            source="rbi_ref",
        )
        gm.record_fx_rate(
            session,
            base_currency="USD",
            quote_currency="INR",
            rate=Decimal("85.0"),
            effective_at=datetime(2026, 1, 16, 20, 0, tzinfo=UTC),
            source="rbi_ref",
        )
        gm.record_fx_rate(
            session,
            base_currency="USD",
            quote_currency="INR",
            rate=Decimal("95.0"),
            effective_at=datetime(2026, 1, 20, 20, 0, tzinfo=UTC),
            source="future_rate",
        )

        # Future rate at 2026-01-20 must NOT leak into eval_t2!
        fx_res = gm.resolve_fx_rate(session, "USD", "INR", as_of_utc=eval_t2)
        assert fx_res.status == "OK"
        assert fx_res.rate == Decimal("85")

        # Inverse lookup INR -> USD works consistently
        inv_res = gm.resolve_fx_rate(session, "INR", "USD", as_of_utc=eval_t2)
        assert inv_res.status == "OK"
        assert inv_res.inverted is True

        val_ok = gm.evaluate_global_portfolio_valuation(
            session, acct.id, as_of_utc=eval_t2, record_fx_audit=True
        )
        assert val_ok["fx_complete"] is True
        assert val_ok["price_complete"] is True
        assert val_ok["valuation_complete"] is True
        # Local gain = 10*(110-100)*85 = +8500 INR; FX translation = 10*100*(85-80) = +5000 INR
        assert Decimal(str(val_ok["total_local_price_pnl_base"])) == Decimal("8500")
        assert Decimal(str(val_ok["total_fx_translation_pnl_base"])) == Decimal("5000")

        # At +100h (Jan 21 01:05Z), future t3 (Jan 20 20:00Z) FX is fresh (5h),
        # while Jan 16 price bar is stale (>72h) -> fx_complete=True, price_complete=False!
        val_stale_px = gm.evaluate_global_portfolio_valuation(
            session,
            acct.id,
            as_of_utc=eval_t2 + timedelta(hours=100),
            max_fx_age_hours=48,
        )
        assert val_stale_px["fx_complete"] is True
        assert val_stale_px["price_complete"] is False
        assert val_stale_px["valuation_complete"] is False

        # At +200h both price & t3 FX exceed max age -> both False
        val_both_stale = gm.evaluate_global_portfolio_valuation(
            session,
            acct.id,
            as_of_utc=eval_t2 + timedelta(hours=200),
            max_fx_age_hours=48,
        )
        assert val_both_stale["fx_complete"] is False
        assert val_both_stale["price_complete"] is False
        assert val_both_stale["valuation_complete"] is False

        # Stale FX ONLY (bar age limit relaxed, FX age limit tight) isolates fx_complete=False
        val_fx_only = gm.evaluate_global_portfolio_valuation(
            session,
            acct.id,
            as_of_utc=eval_t2 + timedelta(hours=6),
            max_bar_age_hours=24,
            max_fx_age_hours=5,
        )
        assert val_fx_only["price_complete"] is True
        assert val_fx_only["fx_complete"] is False
        assert val_fx_only["valuation_complete"] is False

        # Same-currency position needs zero FX rows (missing price -> price_complete=False)
        nse_tcs = inst_svc.register_instrument(
            session,
            symbol="TCS_SC",
            exchange="NSE",
            region=MarketRegion.INDIA,
            asset_class=AssetClass.EQUITY,
            currency="INR",
            tick_size=Decimal("0.05"),
            lot_size=Decimal("1"),
            calendar_code="NSE_CASH",
            sector="IT",
        )
        acct_inr = ledger.create_account(
            session,
            name="P12-SameCcy",
            base_currency="INR",
            initial_cash=Decimal("50000"),
            environment=ExecutionEnvironment.PAPER,
            created_at=datetime(2026, 1, 15, 20, 0, tzinfo=UTC),
        )
        _record_fill(
            session,
            ledger,
            acct_inr,
            nse_tcs,
            qty=Decimal("5"),
            price=Decimal("100"),
            filled_at=datetime(2026, 1, 15, 21, 0, tzinfo=UTC),
        )
        val_no_px = gm.evaluate_global_portfolio_valuation(session, acct_inr.id, as_of_utc=eval_t2)
        assert val_no_px["fx_complete"] is True
        assert val_no_px["price_complete"] is False
        assert val_no_px["valuation_complete"] is False
    finally:
        session.close()


def test_cross_market_risk_timezone_alignment_and_close_spread_warning() -> None:
    """Cross-market risk aligns UTC close timestamps and flags asynchronous close spreads."""
    session, settings = _setup_session()
    try:
        gm = GlobalMarketService(settings=settings)
        inst_svc = InstrumentService()
        cal_svc = MarketCalendarService()
        nse_infy = inst_svc.register_instrument(
            session,
            symbol="INFY",
            exchange="NSE",
            region=MarketRegion.INDIA,
            asset_class=AssetClass.EQUITY,
            currency="INR",
            tick_size=Decimal("0.05"),
            lot_size=Decimal("1"),
            calendar_code="NSE_CASH",
            sector="IT",
        )
        nyse_msft = inst_svc.register_instrument(
            session,
            symbol="MSFT",
            exchange="NYSE",
            region=MarketRegion.GLOBAL,
            asset_class=AssetClass.EQUITY,
            currency="USD",
            tick_size=Decimal("0.01"),
            lot_size=Decimal("1"),
            calendar_code="NYSE_CASH",
            sector="TECH",
        )
        ing = MarketDataIngestionService(inst_svc)

        # Build 20 common NSE & NYSE trading days in Jan 2026
        common_days: list[date] = []
        cand = date(2026, 1, 2)
        while len(common_days) < 20:
            nse_open = cal_svc.evaluate_session(
                session, "NSE_CASH", datetime(cand.year, cand.month, cand.day, 5, 0, tzinfo=UTC)
            ).is_open
            nyse_open = cal_svc.evaluate_session(
                session, "NYSE_CASH", datetime(cand.year, cand.month, cand.day, 16, 0, tzinfo=UTC)
            ).is_open
            if nse_open and nyse_open:
                common_days.append(cand)
            cand += timedelta(days=1)

        in_lines = ["timestamp,open,high,low,close,volume"]
        us_lines = ["timestamp,open,high,low,close,volume"]
        for i, d in enumerate(common_days):
            p1 = 100.0 + i * 1.2 + ((i % 3) - 1) * 1.5
            p2 = 200.0 + i * 1.5 + ((i % 4) - 1) * 2.0
            in_lines.append(f"{d.isoformat()}T10:00:00+00:00,{p1},{p1 + 2},{p1 - 2},{p1},10000")
            us_lines.append(f"{d.isoformat()}T21:00:00+00:00,{p2},{p2 + 2},{p2 - 2},{p2},10000")

        ing.ingest_batch(
            session,
            nse_infy.id,
            CsvMarketDataProvider().parse_csv_text(
                "\n".join(in_lines), inst_svc.to_spec(nse_infy), timeframe="1d"
            ),
            ingest_actor="p12_cm",
        )
        ing.ingest_batch(
            session,
            nyse_msft.id,
            CsvMarketDataProvider().parse_csv_text(
                "\n".join(us_lines), inst_svc.to_spec(nyse_msft), timeframe="1d"
            ),
            ingest_actor="p12_cm",
        )

        ledger = PortfolioAccountingService(ing)
        acct = ledger.create_account(
            session,
            name="P12-CrossMarket",
            base_currency="INR",
            initial_cash=Decimal("200000"),
            environment=ExecutionEnvironment.PAPER,
            created_at=datetime(2026, 1, 2, 9, 0, tzinfo=UTC),
        )
        _record_fill(
            session,
            ledger,
            acct,
            nse_infy,
            qty=Decimal("10"),
            price=Decimal("100"),
            filled_at=datetime(2026, 1, 2, 10, 0, tzinfo=UTC),
        )
        _record_fill(
            session,
            ledger,
            acct,
            nyse_msft,
            qty=Decimal("2"),
            price=Decimal("200"),
            filled_at=datetime(2026, 1, 2, 21, 0, tzinfo=UTC),
        )
        eval_ts = datetime(
            common_days[-1].year, common_days[-1].month, common_days[-1].day, 21, 5, tzinfo=UTC
        )
        for idx, c_day in enumerate(common_days):
            gm.record_fx_rate(
                session,
                base_currency="USD",
                quote_currency="INR",
                rate=Decimal("84.5") + Decimal(str(idx)) * Decimal("0.05"),
                effective_at=datetime(c_day.year, c_day.month, c_day.day, 19, 0, tzinfo=UTC),
                source="rbi_ref",
            )

        cm = gm.compute_cross_market_risk(
            session, acct.id, as_of_utc=eval_ts, lookback_days=60, min_observations=12
        )
        assert cm["status"] == "VERIFIED"
        assert Decimal(str(cm["max_close_spread_hours"])) >= Decimal("10")
        raw_corr = cm["cross_market_correlation"]
        raw_warn = cm["warnings"]
        assert isinstance(raw_corr, list) and len(raw_corr) == 1
        assert isinstance(raw_warn, list)
        assert any("simultaneous" in str(w).lower() for w in raw_warn)
    finally:
        session.close()
