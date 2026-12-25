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
            assert report.max_drawdown_amount is not None
            assert report.max_drawdown_pct is not None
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


def test_delayed_data_execution_policy_blocks_intraday_and_stooq_by_default() -> None:
    """Delayed intraday bars and delayed Stooq EOD fail closed unless explicitly permitted."""
    engine, factory = _make_session()
    try:
        from backend.backtesting.engine import BacktestingEngine
        from backend.core.domain import MarketBar, MarketBarMetadata
        from backend.market_data.datasets import HistoricalDatasetService
        from backend.market_data.providers import ProviderIngestionBatch

        strict_settings = Settings(
            _env_file=None,
            TRADING_MODE="paper",
            LIVE_TRADING_ENABLED=False,
            PAPER_ALLOW_EOD_FILLS=True,  # EOD enabled, delayed still disabled!
            PAPER_ALLOW_DELAYED_EXECUTION=False,
            PAPER_MAX_INTRADAY_DELAY_MINUTES=0,
            PAPER_MAX_INTRADAY_BAR_AGE_MINUTES=60,
        )
        with factory() as session:
            MarketCalendarService().seed_defaults(session)
            FeeScheduleService().seed_defaults(session)
            pol = RiskPolicyService().seed_default_policy(session)
            pol.enforce_market_hours = False
            acct = PortfolioAccountingService().create_account(
                session,
                name="DelayedPolicyAcct",
                base_currency="INR",
                initial_cash=Decimal("100000.00"),
                reporting_timezone="Asia/Kolkata",
            )
            inst = InstrumentService().register_instrument(
                session,
                symbol="DELTST",
                exchange="NSE",
                region=MarketRegion.INDIA,
                asset_class=AssetClass.EQUITY,
                currency="INR",
                tick_size=Decimal("0.05"),
                lot_size=Decimal("1"),
                calendar_code="NSE_CASH",
            )
            spec = InstrumentService().to_spec(inst)
            now_utc = datetime(2026, 6, 17, 9, 0, tzinfo=UTC)

            # 1. Delayed intraday bar (delay_minutes=15) MUST NOT execute even at t=now_utc
            delayed_intraday_batch = ProviderIngestionBatch(
                bars=(
                    MarketBar(
                        instrument=spec.instrument_id,
                        timestamp=now_utc,
                        open=Decimal("100"),
                        high=Decimal("102"),
                        low=Decimal("99"),
                        close=Decimal("101"),
                        volume=Decimal("5000"),
                    ),
                ),
                metadata=MarketBarMetadata(
                    timeframe="1m",
                    source="delayed_vendor_feed",
                    is_delayed=True,
                    delay_minutes=15,
                    license_note="Delayed 15m test feed",
                ),
            )
            MarketDataIngestionService().ingest_batch(session, inst.id, delayed_intraday_batch)

            oms = OrderManagementService(settings=strict_settings)
            rej_intra = oms.submit_order(
                session,
                account_id=acct.id,
                instrument_id=inst.id,
                idempotency_key="delay-intra-rej",
                side=OrderSide.BUY,
                order_type=OrderType.MARKET,
                time_in_force=TimeInForce.DAY,
                quantity=Decimal("10"),
                reference_timeframe="1m",
                as_of_utc=now_utc,
                simulate_fill=True,
            )
            assert rej_intra.order.status == "RISK_REJECTED"
            assert "delayed" in (rej_intra.order.rejection_reason or "").lower()

            # PaperTradingEngine blocks delayed bar cleanly as DELAYED_DATA -> BAR_DELAYED
            sess = PaperTradingEngine(settings=strict_settings).create_session(
                session,
                name="DelayedCheckSess",
                account_id=acct.id,
                instrument_id=inst.id,
                strategy_id="manual-paper",
                timeframe="1m",
            )
            PaperTradingEngine(settings=strict_settings).start_session(session, sess.id)
            bars_1m = MarketDataIngestionService().query_bars(session, inst.id, timeframe="1m")
            bar_res = PaperTradingEngine(settings=strict_settings).process_market_bar_event(
                session,
                paper_session_id=sess.id,
                bar_id=bars_1m[0].id,
                as_of_utc=now_utc,
            )
            assert bar_res.status == "DELAYED_DATA"
            assert bar_res.execution_decision == "BLOCKED_DELAYED"
            assert bar_res.orders_filled == 0

            # 2. Delayed Stooq EOD bar (delay_minutes=1440) is blocked by default even when EOD=True
            stooq = StooqEodProvider(
                fetcher=lambda _u, _t: (
                    "Date,Open,High,Low,Close,Volume\n2026-06-17,100,102,99,101,10000\n"
                )
            )
            MarketDataIngestionService().ingest_batch(
                session,
                inst.id,
                stooq.fetch_daily_bars(spec, "deltst.ns"),
            )
            rej_stooq = oms.submit_order(
                session,
                account_id=acct.id,
                instrument_id=inst.id,
                idempotency_key="delay-stooq-rej",
                side=OrderSide.BUY,
                order_type=OrderType.MARKET,
                time_in_force=TimeInForce.DAY,
                quantity=Decimal("10"),
                reference_timeframe="1d",
                as_of_utc=datetime(2026, 6, 17, 11, 0, tzinfo=UTC),
                simulate_fill=True,
            )
            assert rej_stooq.order.status == "RISK_REJECTED"
            assert "delayed" in (rej_stooq.order.rejection_reason or "").lower()

            # 3. Historical research backtest continues cleanly using CSV/EOD datasets
            weekdays = [
                (datetime(2026, 6, 1) + timedelta(days=i)).strftime("%Y-%m-%d")
                for i in range(25)
                if (datetime(2026, 6, 1) + timedelta(days=i)).weekday() < 5
            ][:15]
            csv_hist = "\n".join(
                ["timestamp,open,high,low,close,volume"]
                + [f"{day},100,102,99,{100 + idx % 3},5000" for idx, day in enumerate(weekdays)]
            )
            ds = HistoricalDatasetService().import_csv_dataset(
                session,
                instrument_id=inst.id,
                timeframe="1d",
                csv_text=csv_hist,
                source="stooq_eod",
                license_note="Historical research check",
            )
            bt = BacktestingEngine().run_backtest(
                session,
                dataset_id=ds.dataset.id,
                strategy_id="sma_crossover",
                strategy_params={"fast_period": 2, "slow_period": 5},
                initial_capital=Decimal("50000.00"),
            )
            assert bt.status == "SUCCEEDED"
    finally:
        engine.dispose()


def test_cycle_runner_isolates_failures_preserves_reconciliation_and_is_idempotent(
    tmp_path: object,
) -> None:
    """Failed session does not roll back healthy session or silence errors; reconciliation runs."""
    from pathlib import Path

    from scripts.run_paper_cycle import execute_isolated_cycle

    engine, factory = _make_session()
    try:
        settings = Settings(
            _env_file=None,
            TRADING_MODE="paper",
            LIVE_TRADING_ENABLED=False,
            PAPER_ALLOW_EOD_FILLS=True,
            PAPER_MAX_BAR_AGE_HOURS=8760,
            PAPER_MAX_INTRADAY_BAR_AGE_MINUTES=1440,
        )
        now_utc = datetime.now(UTC).replace(second=0, microsecond=0)
        b0 = now_utc - timedelta(minutes=2)
        b1 = now_utc - timedelta(minutes=1)
        csv_good = Path(str(tmp_path)) / "good.csv"
        csv_good.write_text(
            f"timestamp,open,high,low,close,volume\n{b0.isoformat()},100,101,99,100,1000\n",
            encoding="utf-8",
        )
        csv_bad = Path(str(tmp_path)) / "bad.csv"
        csv_bad.write_text(
            "timestamp,open,high,low,close,volume\nbad-date,1,2,1,1,1\n", encoding="utf-8"
        )

        with factory() as s:
            MarketCalendarService().seed_defaults(s)
            FeeScheduleService().seed_defaults(s)
            pol = RiskPolicyService().seed_default_policy(s)
            pol.enforce_market_hours = False
            acct = PortfolioAccountingService().create_account(
                s,
                name="CycleIsoAcct",
                base_currency="INR",
                initial_cash=Decimal("100000.00"),
                reporting_timezone="Asia/Kolkata",
            )
            inst_ok = InstrumentService().register_instrument(
                s,
                symbol="OKSYM",
                exchange="NSE",
                region=MarketRegion.INDIA,
                asset_class=AssetClass.EQUITY,
                currency="INR",
                tick_size=Decimal("0.05"),
                lot_size=Decimal("1"),
                calendar_code="NSE_CASH",
            )
            inst_bad = InstrumentService().register_instrument(
                s,
                symbol="CORRSYM",
                exchange="NSE",
                region=MarketRegion.INDIA,
                asset_class=AssetClass.EQUITY,
                currency="INR",
                tick_size=Decimal("0.05"),
                lot_size=Decimal("1"),
                calendar_code="NSE_CASH",
            )
            sess_ok = PaperTradingEngine(settings=settings).create_session(
                s,
                name="HealthySess",
                account_id=acct.id,
                instrument_id=inst_ok.id,
                strategy_id="manual-paper",
                timeframe="1m",
            )
            PaperTradingEngine(settings=settings).start_session(s, sess_ok.id)
            sess_corrupt = PaperTradingEngine(settings=settings).create_session(
                s,
                name="BrokenStratSess",
                account_id=acct.id,
                instrument_id=inst_bad.id,
                strategy_id="sma_crossover",
                timeframe="1m",
            )
            PaperTradingEngine(settings=settings).start_session(s, sess_corrupt.id)
            sess_corrupt.strategy_id = "unknown_strategy_fails"
            s.flush()
            MarketDataIngestionService().ingest_batch(
                s,
                inst_bad.id,
                CsvMarketDataProvider().parse_csv_text(
                    f"timestamp,open,high,low,close,volume\n{b1.isoformat()},50,51,49,50,1000\n",
                    InstrumentService().to_spec(inst_bad),
                    timeframe="1m",
                ),
            )
            s.commit()

        out = execute_isolated_cycle(
            factory,
            settings,
            csv_imports=[("NSE:OKSYM", "1m", csv_good), ("NSE:CORRSYM", "1m", csv_bad)],
            process_all_running=True,
            reconcile_accounts=True,
            as_of_utc=now_utc,
        )
        # Failed session & CSV stay in errors while healthy imports, session & recon commit.
        assert out["errors_total"] == 2
        assert len(out["ingested"]) == 1  # type: ignore[arg-type]
        ing_list = out["ingested"]
        assert isinstance(ing_list, list) and ing_list[0]["bars_inserted"] == 1
        sess_raw = out["sessions"]
        assert isinstance(sess_raw, list)
        sess_map = {item["name"]: item for item in sess_raw if isinstance(item, dict)}
        assert sess_map["HealthySess"]["status"] == "OK"
        assert sess_map["HealthySess"]["bars_evaluated"] == 1
        assert sess_map["BrokenStratSess"]["status"] == "FAILED"
        assert out["reconciliations"][0]["status"] == "BALANCED"  # type: ignore[index]
        assert out["discrepancies_total"] == 0

        # Re-run with valid CSV only -> idempotent skip and healthy progress
        out2 = execute_isolated_cycle(
            factory,
            settings,
            csv_imports=[("NSE:OKSYM", "1m", csv_good)],
            process_all_running=True,
            reconcile_accounts=True,
            as_of_utc=now_utc,
        )
        assert out2["ingested"][0]["bars_skipped"] == 1  # type: ignore[index]
        assert out2["reconciliations"][0]["status"] == "BALANCED"  # type: ignore[index]
    finally:
        engine.dispose()


def test_operations_report_temporal_as_of_splits_timezone_and_currency_mismatch() -> None:
    """Operations report enforces as_of_utc, IST boundaries, splits, and currency checks."""
    engine, factory = _make_session()
    try:
        settings = Settings(
            _env_file=None,
            TRADING_MODE="paper",
            LIVE_TRADING_ENABLED=False,
            PAPER_ALLOW_EOD_FILLS=True,
            PAPER_MAX_BAR_AGE_HOURS=8760,
            PAPER_MAX_INTRADAY_BAR_AGE_MINUTES=1440,
            PAPER_SLIPPAGE_BPS=Decimal("0"),
            PAPER_MAX_PARTICIPATION_RATE=Decimal("1"),
        )
        with factory() as session:
            MarketCalendarService().seed_defaults(session)
            FeeScheduleService().seed_defaults(session)
            pol = RiskPolicyService().seed_default_policy(session)
            pol.enforce_market_hours = False
            acct = PortfolioAccountingService().create_account(
                session,
                name="TemporalReportAcct",
                base_currency="INR",
                initial_cash=Decimal("100000.00"),
                reporting_timezone="Asia/Kolkata",
            )
            inst = InstrumentService().register_instrument(
                session,
                symbol="HCLTECH",
                exchange="NSE",
                region=MarketRegion.INDIA,
                asset_class=AssetClass.EQUITY,
                currency="INR",
                tick_size=Decimal("0.05"),
                lot_size=Decimal("1"),
                calendar_code="NSE_CASH",
            )
            spec = InstrumentService().to_spec(inst)
            base = acct.created_at.replace(microsecond=0)
            # t1 = 18:15 UTC (23:45 IST same local day); t2 = 18:45 UTC (00:15 IST next local day!)
            t_day1 = (base + timedelta(days=1)).replace(hour=18, minute=15, second=0)
            t_day2 = t_day1 + timedelta(minutes=30)
            MarketDataIngestionService().ingest_batch(
                session,
                inst.id,
                CsvMarketDataProvider().parse_csv_text(
                    "timestamp,open,high,low,close,volume\n"
                    f"{t_day1.isoformat()},100,101,99,100,5000\n",
                    spec,
                    timeframe="1m",
                ),
            )
            oms = OrderManagementService(settings=settings)
            b1 = oms.submit_order(
                session,
                account_id=acct.id,
                instrument_id=inst.id,
                idempotency_key="tr-buy",
                side=OrderSide.BUY,
                order_type=OrderType.MARKET,
                time_in_force=TimeInForce.DAY,
                quantity=Decimal("10"),
                reference_timeframe="1m",
                as_of_utc=t_day1,
                simulate_fill=True,
            )
            assert b1.order.status == "FILLED"
            # Apply 2-for-1 split cleanly before ingesting day-2 bar and selling on day 2
            PortfolioAccountingService().apply_corporate_action(
                session,
                account_id=acct.id,
                instrument_id=inst.id,
                action_type="SPLIT",
                ex_date=t_day2.date(),
                effective_at=t_day1 + timedelta(minutes=10),
                ratio=Decimal("2"),
                idempotency_key="split-2-1",
            )
            MarketDataIngestionService().ingest_batch(
                session,
                inst.id,
                CsvMarketDataProvider().parse_csv_text(
                    "timestamp,open,high,low,close,volume\n"
                    f"{t_day2.isoformat()},200,202,198,200,5000\n",
                    spec,
                    timeframe="1m",
                ),
            )
            s1 = oms.submit_order(
                session,
                account_id=acct.id,
                instrument_id=inst.id,
                idempotency_key="tr-sell",
                side=OrderSide.SELL,
                order_type=OrderType.MARKET,
                time_in_force=TimeInForce.DAY,
                quantity=Decimal("20"),
                reference_timeframe="1m",
                as_of_utc=t_day2,
                simulate_fill=True,
            )
            assert s1.order.status == "FILLED"

            # Historical as_of_utc=t_day1 shows open holding (~99000 cash), not t_day2 exit!
            rep_t1 = PaperOperationsReportService(settings=settings).build_account_report(
                session, account_id=acct.id, as_of_utc=t_day1
            )
            assert rep_t1.cash_balance < Decimal("99100")
            assert rep_t1.equity_value is not None
            assert len(rep_t1.risk_status) > 0
            assert rep_t1.execution_quality["total_orders"] == 1

            # Full report at t_day2 reflects IST day rollover & profit
            rep_t2 = PaperOperationsReportService(settings=settings).build_account_report(
                session, account_id=acct.id, as_of_utc=t_day2 + timedelta(minutes=1)
            )
            assert rep_t2.execution_quality["total_orders"] == 2
            assert rep_t2.realized_pnl > Decimal("2900")
            assert len(rep_t2.daily_summaries) >= 2

            # Multi-currency mismatch safety check (USD position on INR account fails closed)
            usd_inst = InstrumentService().register_instrument(
                session,
                symbol="AAPL",
                exchange="NASDAQ",
                region=MarketRegion.GLOBAL,
                asset_class=AssetClass.EQUITY,
                currency="USD",
                tick_size=Decimal("0.01"),
                lot_size=Decimal("1"),
                calendar_code="NYSE_CASH",
            )
            from backend.storage.models.portfolio import PositionModel

            session.add(
                PositionModel(
                    account_id=acct.id,
                    instrument_id=usd_inst.id,
                    quantity=Decimal("2"),
                    avg_entry_price=Decimal("150"),
                    realized_pnl=Decimal("0"),
                )
            )
            session.flush()
            rep_fx = PaperOperationsReportService(settings=settings).build_account_report(
                session, account_id=acct.id, as_of_utc=t_day2 + timedelta(minutes=1)
            )
            assert rep_fx.equity_value is None
            assert rep_fx.current_drawdown_pct is None
            assert any(
                w["category"] == "CURRENCY_MISMATCH" and w["severity"] == "HIGH"
                for w in rep_fx.data_quality_warnings
            )

            # Verify get_account_snapshot also refuses mixed-currency summation
            snap_fx = PortfolioAccountingService().get_account_snapshot(session, acct.id)
            assert snap_fx.equity_value is None
            assert snap_fx.unrealized_pnl is None
    finally:
        engine.dispose()


def test_phase6_complete_hardening_as_of_isolation_split_dividend_cross_strategy_and_guards() -> (
    None
):
    """Comprehensive adversarial regression for Phase 6 final hardening invariants."""
    from fastapi.testclient import TestClient
    from sqlalchemy.pool import StaticPool

    from backend.api.deps import get_app_settings, get_db
    from backend.api.main import create_app
    from backend.monitoring.logging import sanitize_sensitive_text
    from backend.risk.validator import PreTradeRiskValidator
    from backend.storage.models.calendars import TradingCalendarModel
    from backend.storage.models.orders_and_audit import RiskPolicyModel

    # 1. Secret redaction covers quoted secrets cleanly
    redacted = sanitize_sensitive_text(
        """password='secret1' token="tok2" {"api_key": "key3"} postgres://u:pw@127.0.0.1/db"""
    )
    assert "secret1" not in redacted
    assert "tok2" not in redacted
    assert "key3" not in redacted
    assert ":pw@" not in redacted

    # 2. Read-only GET /risk/policy and GET /calendars do not write DB rows on unseeded DB
    ro_engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(ro_engine)
    ro_factory = sessionmaker(bind=ro_engine, autoflush=False, expire_on_commit=False)
    try:
        ro_settings = Settings(_env_file=None, TRADING_MODE="paper", LIVE_TRADING_ENABLED=False)
        app = create_app(ro_settings)

        def _override_db():  # type: ignore[no-untyped-def]
            s = ro_factory()
            try:
                yield s
                s.commit()
            finally:
                s.close()

        app.dependency_overrides[get_db] = _override_db
        app.dependency_overrides[get_app_settings] = lambda: ro_settings
        with TestClient(app) as client:
            assert client.get("/api/v1/risk/policy").status_code == 200
            assert client.get("/api/v1/calendars").status_code == 200
            assert client.get("/api/v1/calendars/NSE_CASH/status").status_code == 200
        with ro_factory() as check_s:
            assert check_s.query(RiskPolicyModel).count() == 0
            assert check_s.query(TradingCalendarModel).count() == 0
    finally:
        ro_engine.dispose()

    # 3. Historical as_of isolation, intraday cutoff, split equity stability, dividend sync,
    #    cross-strategy cost-basis isolation, and resting EOD_DISALLOWED / STOP reserve guard
    engine, factory = _make_session()
    try:
        settings = Settings(
            _env_file=None,
            TRADING_MODE="paper",
            LIVE_TRADING_ENABLED=False,
            PAPER_ALLOW_EOD_FILLS=True,
            PAPER_ALLOW_DELAYED_EXECUTION=True,
            PAPER_MAX_BAR_AGE_HOURS=8760,
            PAPER_MAX_INTRADAY_BAR_AGE_MINUTES=1440,
            PAPER_SLIPPAGE_BPS=Decimal("0"),
            PAPER_MAX_PARTICIPATION_RATE=Decimal("1"),
        )
        with factory() as session:
            MarketCalendarService().seed_defaults(session)
            FeeScheduleService().seed_defaults(session)
            pol = RiskPolicyService().seed_default_policy(session)
            pol.enforce_market_hours = False
            acct = PortfolioAccountingService().create_account(
                session,
                name="AdversarialIsolationAcct",
                base_currency="INR",
                initial_cash=Decimal("200000.00"),
                reporting_timezone="Asia/Kolkata",
            )
            inst = InstrumentService().register_instrument(
                session,
                symbol="SBIN",
                exchange="NSE",
                region=MarketRegion.INDIA,
                asset_class=AssetClass.EQUITY,
                currency="INR",
                tick_size=Decimal("0.05"),
                lot_size=Decimal("1"),
                calendar_code="NSE_CASH",
            )
            spec = InstrumentService().to_spec(inst)
            t0 = acct.created_at.replace(microsecond=0) + timedelta(minutes=1)
            t_mid = t0 + timedelta(minutes=10)
            t_later = t0 + timedelta(minutes=20)
            t_day2 = (t0 + timedelta(days=1)).replace(hour=6, minute=0, second=0)

            MarketDataIngestionService().ingest_batch(
                session,
                inst.id,
                CsvMarketDataProvider().parse_csv_text(
                    "timestamp,open,high,low,close,volume\n"
                    f"{t0.isoformat()},100,101,99,100,10000\n",
                    spec,
                    timeframe="1m",
                ),
            )
            oms = OrderManagementService(settings=settings)
            # Strategy A buys 10 @ 100 at t0; Strategy B buys 10 @ 200 at t_later (same instrument!)
            res_a1 = oms.submit_order(
                session,
                account_id=acct.id,
                instrument_id=inst.id,
                idempotency_key="iso-a1",
                strategy_id="strat_alpha",
                side=OrderSide.BUY,
                order_type=OrderType.MARKET,
                time_in_force=TimeInForce.DAY,
                quantity=Decimal("10"),
                reference_timeframe="1m",
                as_of_utc=t0,
                simulate_fill=True,
            )
            assert res_a1.order.status == "FILLED"

            # Apply 2:1 split at t_mid before ingesting post-split bar -> no fake 2x drawdown spike!
            PortfolioAccountingService().apply_corporate_action(
                session,
                account_id=acct.id,
                instrument_id=inst.id,
                action_type="SPLIT",
                ex_date=t_mid.date(),
                effective_at=t_mid,
                ratio=Decimal("2"),
                idempotency_key="iso-split-2",
            )
            MarketDataIngestionService().ingest_batch(
                session,
                inst.id,
                CsvMarketDataProvider().parse_csv_text(
                    "timestamp,open,high,low,close,volume\n"
                    f"{t_later.isoformat()},200,201,199,200,10000\n",
                    spec,
                    timeframe="1m",
                ),
            )
            # Apply cash dividend at t_later and have Strategy B buy 10 @ 200
            PortfolioAccountingService().apply_corporate_action(
                session,
                account_id=acct.id,
                instrument_id=inst.id,
                action_type="DIVIDEND",
                ex_date=t_later.date(),
                effective_at=t_later + timedelta(seconds=10),
                ratio=Decimal("5"),
                idempotency_key="iso-div-5",
            )
            res_b1 = oms.submit_order(
                session,
                account_id=acct.id,
                instrument_id=inst.id,
                idempotency_key="iso-b1",
                strategy_id="strat_beta",
                side=OrderSide.BUY,
                order_type=OrderType.MARKET,
                time_in_force=TimeInForce.DAY,
                quantity=Decimal("10"),
                reference_timeframe="1m",
                as_of_utc=t_later + timedelta(seconds=20),
                simulate_fill=True,
            )
            assert res_b1.order.status == "FILLED"

            # Future day session + order created at t_day2 must NOT leak into t_mid report!
            MarketDataIngestionService().ingest_batch(
                session,
                inst.id,
                CsvMarketDataProvider().parse_csv_text(
                    "timestamp,open,high,low,close,volume\n"
                    f"{t_day2.isoformat()},50,51,49,50,10000\n",
                    spec,
                    timeframe="1m",
                ),
            )
            res_a2 = oms.submit_order(
                session,
                account_id=acct.id,
                instrument_id=inst.id,
                idempotency_key="iso-a2",
                strategy_id="strat_alpha",
                side=OrderSide.SELL,
                order_type=OrderType.MARKET,
                time_in_force=TimeInForce.DAY,
                quantity=Decimal("20"),
                reference_timeframe="1m",
                as_of_utc=t_day2,
                simulate_fill=True,
            )
            assert res_a2.order.status == "FILLED"

            # Historical query at t_mid: Strategy B & t_day2 SELL do not exist yet,
            # and split-adjusted latest_close keeps max_drawdown near 0 instead of fake 50%!
            rep_mid = PaperOperationsReportService(settings=settings).build_account_report(
                session, account_id=acct.id, as_of_utc=t_mid + timedelta(seconds=1)
            )
            assert rep_mid.execution_quality["total_orders"] == 1
            assert rep_mid.max_drawdown_pct is not None
            assert rep_mid.max_drawdown_pct < Decimal("1")

            # Report at t_day2 + 1m: Strat Alpha cost basis remained unaffected by Strat Beta!
            rep_end = PaperOperationsReportService(settings=settings).build_account_report(
                session, account_id=acct.id, as_of_utc=t_day2 + timedelta(minutes=1)
            )
            strat_by_id = {row["strategy_id"]: row for row in rep_end.strategy_performance}
            assert Decimal(str(strat_by_id["strat_alpha"]["realized_pnl"])) < Decimal("50")
            sum_daily_realized = sum(
                (Decimal(str(d["realized_pnl"])) for d in rep_end.daily_summaries),
                start=Decimal("0"),
            )
            assert rep_end.realized_pnl == sum_daily_realized

            # Revalidate resting LIMIT order rejects EOD_DISALLOWED when PAPER_ALLOW_EOD_FILLS=false
            strict_eod_settings = Settings(
                _env_file=None,
                TRADING_MODE="paper",
                LIVE_TRADING_ENABLED=False,
                PAPER_ALLOW_EOD_FILLS=False,
            )
            eod_bars = MarketDataIngestionService().ingest_batch(
                session,
                inst.id,
                StooqEodProvider(
                    fetcher=lambda _u, _t: (
                        "Date,Open,High,Low,Close,Volume\n2026-06-17,100,101,99,100,5000\n"
                    )
                ).fetch_daily_bars(spec, "sbin.ns"),
            )
            assert eod_bars.bars_inserted == 1
            bar_1d = MarketDataIngestionService().query_bars(session, inst.id, timeframe="1d")[0]
            rest_lim = oms.submit_order(
                session,
                account_id=acct.id,
                instrument_id=inst.id,
                idempotency_key="rest-eod-limit",
                side=OrderSide.BUY,
                order_type=OrderType.LIMIT,
                limit_price=Decimal("100.00"),
                time_in_force=TimeInForce.GTC,
                quantity=Decimal("1"),
                reference_timeframe="1m",
                as_of_utc=t_day2,
                simulate_fill=False,
            )
            fee_sched = FeeScheduleService().resolve_for_instrument(
                session,
                schedule_code=None,
                region=spec.instrument_id.region,
                exchange=spec.instrument_id.exchange,
                segment=spec.segment,
                currency=spec.instrument_id.currency,
                as_of_date=bar_1d.bar_timestamp.date(),
            )
            reval = PreTradeRiskValidator(settings=strict_eod_settings).revalidate_resting_order(
                session,
                order=rest_lim.order,
                account=acct,
                instrument=inst,
                reference_bar=bar_1d,
                fee_schedule=fee_sched,
                request_id="req-eod-reval",
                evaluated_at=bar_1d.bar_timestamp,
                expected_timeframe="1d",
            )
            assert reval.approved is False
            assert "eod" in reval.reason.lower()
    finally:
        engine.dispose()
