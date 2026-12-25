"""Phase 6 unit tests for market-data quality assessment and read-only operations reporting."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import Session, sessionmaker

from backend.core.config import Settings
from backend.core.domain import AssetClass, MarketRegion, OrderSide, OrderType, TimeInForce
from backend.execution.fees import FeeScheduleService
from backend.execution.oms import OrderManagementService
from backend.execution.operations_report import PaperOperationsReportService
from backend.execution.paper_engine import PaperTradingEngine
from backend.market_data.calendars import MarketCalendarService
from backend.market_data.ingestion import MarketDataIngestionService
from backend.market_data.instruments import InstrumentService
from backend.market_data.providers.csv_provider import CsvMarketDataProvider
from backend.market_data.providers.external_eod import StooqEodProvider
from backend.portfolio.ledger import PortfolioAccountingService
from backend.risk.policies import RiskPolicyService
from backend.storage.base import Base


def _make_session() -> tuple[Engine, sessionmaker[Session]]:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    return engine, factory


def test_market_data_quality_detects_gaps_delays_and_staleness() -> None:
    """Quality inspector exposes gaps, delayed feeds, and staleness without fabrication."""
    engine, factory = _make_session()
    try:
        settings = Settings(
            _env_file=None,
            TRADING_MODE="paper",
            LIVE_TRADING_ENABLED=False,
            PAPER_ALLOW_EOD_FILLS=False,
            PAPER_MAX_INTRADAY_BAR_AGE_MINUTES=60,
        )
        with factory() as session:
            MarketCalendarService().seed_defaults(session)
            inst = InstrumentService().register_instrument(
                session,
                symbol="INFY",
                exchange="NSE",
                region=MarketRegion.INDIA,
                asset_class=AssetClass.EQUITY,
                currency="INR",
                tick_size=Decimal("0.05"),
                lot_size=Decimal("1"),
                calendar_code="NSE_CASH",
            )
            spec = InstrumentService().to_spec(inst)

            # Free Stooq EOD delayed CSV fetch (skipping 2026-06-16 weekday -> 1 gap)
            stooq = StooqEodProvider(
                fetcher=lambda _url, _to: (
                    "Date,Open,High,Low,Close,Volume\n"
                    "2026-06-15,1500,1520,1495,1510,50000\n"
                    "2026-06-17,1515,1535,1510,1530,60000\n"
                )
            )
            batch_eod = stooq.fetch_daily_bars(spec, "infy.ns")
            MarketDataIngestionService().ingest_batch(session, inst.id, batch_eod)

            q_eod = MarketDataIngestionService().assess_bar_stream_quality(
                session,
                inst.id,
                timeframe="1d",
                as_of_utc=datetime(2026, 6, 17, 11, 0, tzinfo=UTC),
                settings=settings,
            )
            assert q_eod["bar_count"] == 2
            assert q_eod["has_delayed_data"] is True
            assert q_eod["max_delay_minutes"] == 1440
            assert q_eod["missing_interval_count"] == 1
            assert q_eod["execution_ready"] is False
            assert q_eod["execution_status"] == "EOD_DISALLOWED"
            assert any("delayed" in str(w).lower() for w in q_eod["warnings"])  # type: ignore[attr-defined]

            # Valid fresh intraday CSV stream passes execution readiness
            t_bar = datetime(2026, 6, 17, 9, 0, tzinfo=UTC)
            batch_1m = CsvMarketDataProvider().parse_csv_text(
                f"timestamp,open,high,low,close,volume\n{t_bar.isoformat()},1525,1532,1524,1530,10000\n",
                spec,
                timeframe="1m",
            )
            MarketDataIngestionService().ingest_batch(session, inst.id, batch_1m)
            q_1m = MarketDataIngestionService().assess_bar_stream_quality(
                session,
                inst.id,
                timeframe="1m",
                as_of_utc=t_bar + timedelta(minutes=10),
                settings=settings,
            )
            assert q_1m["bar_count"] == 1
            assert q_1m["max_delay_minutes"] == 0
            assert q_1m["missing_interval_count"] == 0
            assert q_1m["execution_ready"] is True
            assert q_1m["execution_status"] == "OK"
    finally:
        engine.dispose()


def test_operations_report_equity_drawdown_risk_slippage_and_strategy_attribution() -> None:
    """Read-only operations report reconstructs equity/drawdown, strategy P&L, and risk breaches."""
    engine, factory = _make_session()
    try:
        settings = Settings(
            _env_file=None,
            TRADING_MODE="paper",
            LIVE_TRADING_ENABLED=False,
            PAPER_ALLOW_EOD_FILLS=True,
            PAPER_MAX_BAR_AGE_HOURS=8760,
            PAPER_SLIPPAGE_BPS=Decimal("10"),
            PAPER_MAX_PARTICIPATION_RATE=Decimal("0.50"),
        )
        with factory() as session:
            MarketCalendarService().seed_defaults(session)
            FeeScheduleService().seed_defaults(session)
            pol = RiskPolicyService().seed_default_policy(session)
            pol.enforce_market_hours = False
            pol.max_order_notional = Decimal("25000")
            pol.max_position_pct = Decimal("0.80")
            pol.max_daily_loss = Decimal("5000")

            acct = PortfolioAccountingService().create_account(
                session,
                name="Phase6 Unit Acct",
                base_currency="INR",
                initial_cash=Decimal("100000.00"),
                reporting_timezone="Asia/Kolkata",
            )
            inst = InstrumentService().register_instrument(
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
            spec = InstrumentService().to_spec(inst)

            base_ts = acct.created_at.replace(microsecond=0)
            t0 = base_ts + timedelta(minutes=1)
            t1 = base_ts + timedelta(minutes=2)
            t2 = base_ts + timedelta(days=1, minutes=2)
            t3 = base_ts + timedelta(days=2, minutes=2)
            # Chronological ingestion: ingest t0 before order submission at t0
            MarketDataIngestionService().ingest_batch(
                session,
                inst.id,
                CsvMarketDataProvider().parse_csv_text(
                    "timestamp,open,high,low,close,volume\n"
                    f"{t0.isoformat()},100.00,101.00,99.00,100.00,1000\n",
                    spec,
                    timeframe="1m",
                ),
            )

            oms = OrderManagementService(settings=settings)
            # Risk breach: order notional > 25000 (qty 300 * 100 = 30000)
            rej_res = oms.submit_order(
                session,
                account_id=acct.id,
                instrument_id=inst.id,
                idempotency_key="p6-rej-1",
                strategy_id="sma_crossover",
                side=OrderSide.BUY,
                order_type=OrderType.MARKET,
                time_in_force=TimeInForce.DAY,
                quantity=Decimal("300"),
                reference_timeframe="1m",
                as_of_utc=t0,
                simulate_fill=True,
            )
            assert rej_res.order.status == "RISK_REJECTED"

            # Valid BUY via PaperTradingEngine across subsequent bars
            sess = PaperTradingEngine(settings=settings).create_session(
                session,
                name="Phase6 Strat Sess",
                account_id=acct.id,
                instrument_id=inst.id,
                strategy_id="sma_crossover",
                timeframe="1m",
                slippage_bps=Decimal("10"),
                max_participation_rate=Decimal("0.50"),
                gap_policy="ALLOW_GAPS_EXPLICIT",
            )
            PaperTradingEngine(settings=settings).start_session(session, sess.id)
            buy_res = oms.submit_order(
                session,
                account_id=acct.id,
                instrument_id=inst.id,
                paper_session_id=sess.id,
                idempotency_key="p6-buy-1",
                strategy_id="sma_crossover",
                side=OrderSide.BUY,
                order_type=OrderType.MARKET,
                time_in_force=TimeInForce.GTC,
                quantity=Decimal("100"),
                reference_timeframe="1m",
                as_of_utc=t0,
                simulate_fill=False,
            )
            assert buy_res.order.status == "ACKNOWLEDGED", buy_res.order.rejection_reason

            # Ingest t1 and t2 chronologically
            MarketDataIngestionService().ingest_batch(
                session,
                inst.id,
                CsvMarketDataProvider().parse_csv_text(
                    "timestamp,open,high,low,close,volume\n"
                    f"{t1.isoformat()},100.00,102.00,99.00,100.00,1000\n"
                    f"{t2.isoformat()},95.00,96.00,88.00,90.00,1000\n",
                    spec,
                    timeframe="1m",
                ),
            )
            bars = MarketDataIngestionService().query_bars(session, inst.id, timeframe="1m")
            PaperTradingEngine(settings=settings).process_market_bar_event(
                session,
                paper_session_id=sess.id,
                bar_id=bars[1].id,
                as_of_utc=t1 + timedelta(minutes=5),
                generate_strategy_signal=False,
            )
            # Mark through dip bar t2 -> introduces genuine drawdown
            PaperTradingEngine(settings=settings).process_market_bar_event(
                session,
                paper_session_id=sess.id,
                bar_id=bars[2].id,
                as_of_utc=t2 + timedelta(minutes=5),
                generate_strategy_signal=False,
            )
            # Submit SELL at profit after dip closes; ingest t3 and fill
            sell_res = oms.submit_order(
                session,
                account_id=acct.id,
                instrument_id=inst.id,
                paper_session_id=sess.id,
                idempotency_key="p6-sell-1",
                strategy_id="sma_crossover",
                side=OrderSide.SELL,
                order_type=OrderType.MARKET,
                time_in_force=TimeInForce.GTC,
                quantity=Decimal("100"),
                reference_timeframe="1m",
                as_of_utc=t2,
                simulate_fill=False,
            )
            assert sell_res.order.status == "ACKNOWLEDGED", sell_res.order.rejection_reason
            MarketDataIngestionService().ingest_batch(
                session,
                inst.id,
                CsvMarketDataProvider().parse_csv_text(
                    "timestamp,open,high,low,close,volume\n"
                    f"{t3.isoformat()},110.00,112.00,91.00,110.00,1000\n",
                    spec,
                    timeframe="1m",
                ),
            )
            bars = MarketDataIngestionService().query_bars(session, inst.id, timeframe="1m")
            PaperTradingEngine(settings=settings).process_market_bar_event(
                session,
                paper_session_id=sess.id,
                bar_id=bars[3].id,
                as_of_utc=t3 + timedelta(minutes=5),
                generate_strategy_signal=False,
            )

            report = PaperOperationsReportService(settings=settings).build_account_report(
                session,
                account_id=acct.id,
                as_of_utc=t3 + timedelta(minutes=10),
            )
            assert len(report.equity_curve) >= 3
            assert report.max_drawdown_amount > Decimal("0")
            assert report.max_drawdown_pct > Decimal("0")
            assert report.execution_quality["total_orders"] == 3
            assert report.execution_quality["filled_orders"] == 2
            assert report.execution_quality["rejected_orders"] == 1
            assert Decimal(str(report.execution_quality["total_fees"])) > Decimal("0")
            assert Decimal(str(report.execution_quality["total_slippage_cost"])) > Decimal("0")
            assert Decimal(str(report.execution_quality["avg_realized_slippage_bps"])) > Decimal(
                "0"
            )
            assert len(report.risk_breaches) == 1
            assert report.risk_breaches[0]["breached_rules"] == ["max_order_notional"]
            assert len(report.strategy_performance) == 1
            strat = report.strategy_performance[0]
            assert strat["strategy_id"] == "sma_crossover"
            assert strat["winning_sell_fills"] == 1
            assert strat["realized_pnl"] == report.cash_balance - Decimal("100000.00")
            assert len(report.daily_summaries) >= 3
            assert report.risk_status["gross_exposure_pct"] == Decimal("0.00")
            assert report.risk_status["daily_loss_remaining"] == Decimal("5000.00")
    finally:
        engine.dispose()


def test_operations_report_never_fabricates_equity_when_mtm_bar_missing() -> None:
    """When held positions lack persisted OHLCV bars, equity stays None with a HIGH warning."""
    engine, factory = _make_session()
    try:
        settings = Settings(_env_file=None, TRADING_MODE="paper", LIVE_TRADING_ENABLED=False)
        with factory() as session:
            MarketCalendarService().seed_defaults(session)
            RiskPolicyService().seed_default_policy(session)
            acct = PortfolioAccountingService().create_account(
                session,
                name="Missing Bar Acct",
                base_currency="INR",
                initial_cash=Decimal("50000.00"),
                reporting_timezone="Asia/Kolkata",
            )
            inst = InstrumentService().register_instrument(
                session,
                symbol="NOPX",
                exchange="NSE",
                region=MarketRegion.INDIA,
                asset_class=AssetClass.EQUITY,
                currency="INR",
                tick_size=Decimal("0.05"),
                lot_size=Decimal("1"),
                calendar_code="NSE_CASH",
            )
            # Create open position row directly to simulate missing bar history
            from backend.storage.models.portfolio import PositionModel

            session.add(
                PositionModel(
                    account_id=acct.id,
                    instrument_id=inst.id,
                    quantity=Decimal("10"),
                    avg_entry_price=Decimal("100.00"),
                    realized_pnl=Decimal("0"),
                )
            )
            session.flush()

            rep = PaperOperationsReportService(settings=settings).build_account_report(
                session, account_id=acct.id
            )
            assert rep.equity_value is None
            assert rep.unrealized_pnl is None
            assert rep.risk_status["unvalued_positions_count"] == 1
            assert rep.risk_status["gross_exposure_amount"] is None
            assert any(
                w["category"] == "MISSING_MARKET_PRICE" and w["severity"] == "HIGH"
                for w in rep.data_quality_warnings
            )
    finally:
        engine.dispose()


def test_paper_cycle_runner_ingests_files_processes_sessions_and_reconciles(
    tmp_path: object,
) -> None:
    """Automated local cycle script executes CSV ingest, bar replay, and reconciliation safely."""
    from pathlib import Path

    from scripts.run_paper_cycle import execute_paper_cycle

    engine, factory = _make_session()
    try:
        settings = Settings(
            _env_file=None,
            TRADING_MODE="paper",
            LIVE_TRADING_ENABLED=False,
            PAPER_ALLOW_EOD_FILLS=True,
            PAPER_MAX_BAR_AGE_HOURS=8760,
            PAPER_MAX_INTRADAY_BAR_AGE_MINUTES=1440,
            PAPER_SLIPPAGE_BPS=Decimal("5"),
            PAPER_MAX_PARTICIPATION_RATE=Decimal("0.20"),
        )
        csv_path = Path(str(tmp_path)) / "cycle_bars.csv"
        now_utc = datetime.now(UTC).replace(second=0, microsecond=0)
        b0 = now_utc - timedelta(minutes=2)
        b1 = now_utc - timedelta(minutes=1)
        csv_path.write_text(
            "timestamp,open,high,low,close,volume\n"
            f"{b0.isoformat()},100.00,101.00,99.00,100.00,5000\n"
            f"{b1.isoformat()},101.00,103.00,100.00,102.00,5000\n",
            encoding="utf-8",
        )
        with factory() as session:
            MarketCalendarService().seed_defaults(session)
            FeeScheduleService().seed_defaults(session)
            pol = RiskPolicyService().seed_default_policy(session)
            pol.enforce_market_hours = False
            acct = PortfolioAccountingService().create_account(
                session,
                name="CycleRunnerAcct",
                base_currency="INR",
                initial_cash=Decimal("100000.00"),
                reporting_timezone="Asia/Kolkata",
            )
            inst = InstrumentService().register_instrument(
                session,
                symbol="WIPRO",
                exchange="NSE",
                region=MarketRegion.INDIA,
                asset_class=AssetClass.EQUITY,
                currency="INR",
                tick_size=Decimal("0.05"),
                lot_size=Decimal("1"),
                calendar_code="NSE_CASH",
            )
            sess = PaperTradingEngine(settings=settings).create_session(
                session,
                name="CycleRunnerSess",
                account_id=acct.id,
                instrument_id=inst.id,
                strategy_id="manual-paper",
                timeframe="1m",
                gap_policy="ALLOW_GAPS_EXPLICIT",
            )
            PaperTradingEngine(settings=settings).start_session(session, sess.id)

            res = execute_paper_cycle(
                session,
                settings,
                csv_imports=[("NSE:WIPRO", "1m", csv_path)],
                process_all_running=True,
                reconcile_accounts=True,
                as_of_utc=now_utc,
            )
            assert res["live_trading_enabled"] is False
            assert res["discrepancies_total"] == 0
            assert len(res["ingested"]) == 1  # type: ignore[arg-type]
            assert res["ingested"][0]["bars_inserted"] == 2  # type: ignore[index]
            assert res["sessions"][0]["bars_evaluated"] == 2  # type: ignore[index]
            assert res["reconciliations"][0]["status"] == "BALANCED"  # type: ignore[index]
    finally:
        engine.dispose()
