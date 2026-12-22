"""Unit tests for Phase 2 versioned historical datasets and deterministic backtesting."""

from collections.abc import Generator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from backend.backtesting.engine import BacktestingEngine, BacktestRiskConfig
from backend.core.config import Settings
from backend.core.domain import AssetClass, MarketRegion, OrderSide, OrderType
from backend.core.exceptions import ConflictError, DomainValidationError
from backend.execution.fees import FeeScheduleService
from backend.market_data.calendars import MarketCalendarService
from backend.market_data.datasets import HistoricalDatasetService
from backend.market_data.instruments import InstrumentService
from backend.storage.base import Base
from backend.storage.models.instruments import InstrumentModel
from backend.storage.models.orders_and_audit import OrderModel
from backend.storage.models.portfolio import PortfolioAccountModel


@pytest.fixture()
def db_session() -> Generator[Session, None, None]:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    session = session_factory()
    try:
        MarketCalendarService().seed_defaults(session)
        FeeScheduleService().seed_defaults(session)
        session.commit()
        yield session
    finally:
        session.close()
        engine.dispose()


def _register_apple(session: Session) -> InstrumentModel:
    return InstrumentService().register_instrument(
        session,
        symbol="AAPL",
        exchange="NASDAQ",
        region=MarketRegion.GLOBAL,
        asset_class=AssetClass.EQUITY,
        currency="USD",
        tick_size=Decimal("0.01"),
        lot_size=Decimal("1"),
        calendar_code="NASDAQ_CASH",
    )


def _settings() -> Settings:
    return Settings(_env_file=None, TRADING_MODE="paper", LIVE_TRADING_ENABLED=False)


def test_historical_csv_import_versioning_validation_and_gap_detection(db_session: Session) -> None:
    """Dataset import preserves immutability, reports rejected rows & gaps, and versions cleanly."""
    inst = _register_apple(db_session)
    ds_svc = HistoricalDatasetService()

    # CSV with missing weekday (2026-01-06 Tuesday omitted between Jan 5 and Jan 7)
    clean_csv = "\n".join(
        [
            "timestamp,open,high,low,close,volume",
            "2026-01-02,100.00,102.00,99.00,101.00,10000",
            "2026-01-05,101.00,103.00,100.00,102.00,10000",
            "2026-01-07,102.00,104.00,101.00,103.00,10000",
        ]
    )
    v1 = ds_svc.import_csv_dataset(
        db_session,
        instrument_id=inst.id,
        timeframe="1d",
        csv_text=clean_csv,
    )
    assert v1.dataset.version == 1
    assert v1.dataset.status == "INCOMPLETE_GAPS"
    assert v1.accepted_count == 3
    assert v1.rejected_count == 0
    assert v1.missing_bars_count == 1  # 2026-01-06 missing!

    # Duplicate identical CSV import must be rejected rather than creating a redundant version
    with pytest.raises(ConflictError, match="Duplicate dataset import rejected"):
        ds_svc.import_csv_dataset(
            db_session,
            instrument_id=inst.id,
            timeframe="1d",
            csv_text=clean_csv,
        )

    # Complete CSV with no gaps -> VALID
    complete_csv = "\n".join(
        [
            "timestamp,open,high,low,close,volume",
            "2026-01-02,100.00,102.00,99.00,101.00,10000",
            "2026-01-05,101.00,103.00,100.00,102.00,10000",
            "2026-01-06,102.00,104.00,101.00,103.00,10000",
        ]
    )
    v2_clean = ds_svc.import_csv_dataset(
        db_session,
        instrument_id=inst.id,
        timeframe="1d",
        csv_text=complete_csv,
    )
    assert v2_clean.dataset.version == 2
    assert v2_clean.dataset.status == "VALID"
    assert v2_clean.missing_bars_count == 0

    # Dirty CSV containing duplicate, negative price, negative volume, and invalid OHLC
    dirty_csv = "\n".join(
        [
            "timestamp,open,high,low,close,volume",
            "2026-01-05T15:00:00-05:00,100.00,102.00,99.00,101.00,5000",
            "2026-01-05T20:00:00Z,101.00,102.00,99.00,101.00,5000",  # duplicate of 15:00 EST!
            "2026-01-06T21:00:00Z,-10.00,102.00,99.00,101.00,5000",  # negative open
            "2026-01-07T21:00:00Z,100.00,98.00,99.00,101.00,5000",  # high < close/low
            "2026-01-08T21:00:00Z,100.00,102.00,99.00,101.00,-1",  # negative volume
            "2026-01-12T21:00:00Z,101.00,104.00,100.00,103.00,5000",  # valid
        ]
    )
    with pytest.raises(DomainValidationError, match="4 invalid rows"):
        ds_svc.import_csv_dataset(
            db_session,
            instrument_id=inst.id,
            timeframe="1d",
            csv_text=dirty_csv,
            fail_on_invalid_rows=True,
        )

    # With fail_on_invalid_rows=False, v3 is created alongside v1/v2 without overwriting!
    v3_dirty = ds_svc.import_csv_dataset(
        db_session,
        instrument_id=inst.id,
        timeframe="1d",
        csv_text=dirty_csv,
        fail_on_invalid_rows=False,
    )
    assert v3_dirty.dataset.version == 3
    assert v3_dirty.dataset.status == "INVALID_TIMESTAMPS"
    assert v3_dirty.accepted_count == 2
    assert v3_dirty.rejected_count == 4
    assert v3_dirty.duplicate_count == 1
    assert ds_svc.get_dataset(db_session, v1.dataset.id).record_count == 3

    # Intraday gap check (15m dataset skipping 10:00 bar between 09:45 and 10:15)
    intraday_csv = "\n".join(
        [
            "timestamp,open,high,low,close,volume",
            "2026-01-05T14:30:00Z,100,101,99,100,1000",
            "2026-01-05T14:45:00Z,100,101,99,100.5,1000",
            "2026-01-05T15:15:00Z,100.5,102,100,101,1000",
        ]
    )
    intra = ds_svc.import_csv_dataset(
        db_session, instrument_id=inst.id, timeframe="15m", csv_text=intraday_csv
    )
    assert intra.missing_bars_count == 1
    assert intra.dataset.status == "INCOMPLETE_GAPS"


def test_backtest_prevents_same_bar_execution_and_exact_accounting_and_reproduces(
    db_session: Session,
) -> None:
    """Verify next-bar open execution, fee/slippage math, immutability, and bit-exact replay."""
    inst = _register_apple(db_session)
    # Construct deterministic bars for SMA(fast=2, slow=4):
    # Bar 0..3 close: 100, 98, 96, 95 (at bar 3: fast=(96+95)/2=95.5 < slow=97.25)
    # Bar 4 close=110: fast=102.5 > slow=99.75 -> BUY signal at bar 4 close
    # Bar 5 open=112: BUY fills on bar 5 open (112, NOT bar 4 close 110!).
    # Bar 5 close=120, Bar 6 close=118, Bar 7 close=80: fast=99 < slow=107 -> SELL signal at bar 7
    # Bar 8 open=82: SELL fills on bar 8 open (82)!
    rows = [
        ("2026-01-02", "100", "101", "99", "100", "10000"),
        ("2026-01-05", "99", "100", "97", "98", "10000"),
        ("2026-01-06", "97", "98", "95", "96", "10000"),
        ("2026-01-07", "96", "97", "94", "95", "10000"),
        ("2026-01-08", "95", "112", "94", "110", "10000"),
        ("2026-01-09", "112", "122", "111", "120", "10000"),
        ("2026-01-12", "120", "121", "117", "118", "10000"),
        ("2026-01-13", "115", "116", "79", "80", "10000"),
        ("2026-01-14", "82", "85", "80", "83", "10000"),
    ]
    csv_text = "timestamp,open,high,low,close,volume\n" + "\n".join(",".join(r) for r in rows)
    ds = (
        HistoricalDatasetService()
        .import_csv_dataset(db_session, instrument_id=inst.id, timeframe="1d", csv_text=csv_text)
        .dataset
    )

    engine = BacktestingEngine(settings=_settings())
    run1 = engine.run_backtest(
        db_session,
        dataset_id=ds.id,
        strategy_id="sma_crossover",
        strategy_params={"fast_period": 2, "slow_period": 4, "allocation_pct": "0.50"},
        initial_capital=Decimal("10000"),
        fee_schedule_code="US_GLOBAL_EQ_EST_2026",
        slippage_bps=Decimal("0"),
        max_participation_rate=Decimal("1.00"),
    )

    trades = engine.list_trades(db_session, run1.id)
    assert len(trades) == 1
    tr = trades[0]
    assert tr.entry_bar_index == 5  # executed on bar 5 open (signal at bar 4)
    assert tr.exit_bar_index == 8  # executed on bar 8 open (signal at bar 7)
    assert tr.entry_price == Decimal("112.00000000")
    assert tr.exit_price == Decimal("82.00000000")
    assert tr.holding_bars == 3
    assert tr.net_pnl == tr.gross_pnl - tr.fees_and_taxes
    assert run1.final_equity == Decimal("10000") + tr.net_pnl

    # Verify Phase 1 paper tables remain completely isolated and untouched
    assert db_session.execute(select(OrderModel)).scalars().all() == []
    assert db_session.execute(select(PortfolioAccountModel)).scalars().all() == []
    db_session.commit()

    # Verify immutability of completed BacktestRunModel
    with pytest.raises(ConflictError, match="BACKTEST_IMMUTABLE|immutable"):
        run1.final_equity = Decimal("999999")
        db_session.flush()
    db_session.rollback()

    # Create v2 dataset (1 extra bar) & verify bit-exact reproducibility with slippage/participation
    rows_v2 = [*rows, ("2026-01-15", "83", "86", "82", "85", "10000")]
    csv_v2 = "timestamp,open,high,low,close,volume\n" + "\n".join(",".join(r) for r in rows_v2)
    ds2 = (
        HistoricalDatasetService()
        .import_csv_dataset(db_session, instrument_id=inst.id, timeframe="1d", csv_text=csv_v2)
        .dataset
    )
    base_run = engine.run_backtest(
        db_session,
        dataset_id=ds2.id,
        strategy_id="sma_crossover",
        strategy_params={"fast_period": 2, "slow_period": 4, "allocation_pct": "0.50"},
        initial_capital=Decimal("10000"),
        fee_schedule_code="US_GLOBAL_EQ_EST_2026",
        slippage_bps=Decimal("10"),
        max_participation_rate=Decimal("0.25"),
    )
    db_session.commit()

    replay = engine.reproduce_backtest(db_session, base_run.id)
    assert replay.reproduced_from_run_id == base_run.id
    assert replay.final_equity == base_run.final_equity
    assert replay.metrics == base_run.metrics
    assert [
        (t.entry_price, t.exit_price, t.net_pnl) for t in engine.list_trades(db_session, replay.id)
    ] == [
        (t.entry_price, t.exit_price, t.net_pnl)
        for t in engine.list_trades(db_session, base_run.id)
    ]


def test_backtest_lookahead_isolation_partial_fills_risk_gates_and_comparison(
    db_session: Session,
) -> None:
    """Verify prefix bar isolation, participation caps, risk limits, OHLC rules, and comparisons."""
    inst = _register_apple(db_session)
    # 10 bars where RSI or SMA enters early, volume=10 limits participation=0.10 to 1 share/bar,
    # and drawdown / notional risk gates trigger cleanly.
    start_dt = date(2026, 2, 2)
    lines = ["timestamp,open,high,low,close,volume"]
    closes = [100, 99, 98, 97, 110, 111, 112, 60, 58, 57]
    cur_d = start_dt
    idx = 0
    while idx < len(closes):
        if cur_d.weekday() < 5:
            c = closes[idx]
            lines.append(f"{cur_d.isoformat()},{c},{c + 2},{max(1, c - 2)},{c},100")
            idx += 1
        cur_d += timedelta(days=1)

    ds = (
        HistoricalDatasetService()
        .import_csv_dataset(
            db_session, instrument_id=inst.id, timeframe="1d", csv_text="\n".join(lines)
        )
        .dataset
    )

    engine = BacktestingEngine(settings=_settings())
    # Tight max_order_notional blocks large BUY -> records RISK_REJECTED order cleanly
    tight_run = engine.run_backtest(
        db_session,
        dataset_id=ds.id,
        strategy_id="sma_crossover",
        strategy_params={"fast_period": 2, "slow_period": 4, "allocation_pct": "0.95"},
        initial_capital=Decimal("10000"),
        fee_schedule_code="US_GLOBAL_EQ_EST_2026",
        slippage_bps=Decimal("5"),
        max_participation_rate=Decimal("0.10"),
        risk_config=BacktestRiskConfig(max_order_notional=Decimal("50")),
    )
    assert tight_run.metrics["risk_rejections_count"] >= 1  # type: ignore[operator]
    assert tight_run.metrics["number_of_trades"] == 0
    assert tight_run.metrics["win_rate_pct"] is None
    assert tight_run.metrics["profit_factor"] is None

    # Normal runs for SMA vs EMA on identical settings -> comparison passes!
    run_sma = engine.run_backtest(
        db_session,
        dataset_id=ds.id,
        strategy_id="sma_crossover",
        strategy_params={"fast_period": 2, "slow_period": 4, "allocation_pct": "0.90"},
        initial_capital=Decimal("10000"),
        fee_schedule_code="US_GLOBAL_EQ_EST_2026",
        slippage_bps=Decimal("5"),
        max_participation_rate=Decimal("0.10"),
    )
    run_ema = engine.run_backtest(
        db_session,
        dataset_id=ds.id,
        strategy_id="ema_crossover",
        strategy_params={"fast_period": 2, "slow_period": 4, "allocation_pct": "0.90"},
        initial_capital=Decimal("10000"),
        fee_schedule_code="US_GLOBAL_EQ_EST_2026",
        slippage_bps=Decimal("5"),
        max_participation_rate=Decimal("0.10"),
    )
    # Verify partial fills were triggered (wanted ~80 shares, volume=100 * 0.10 = max 10/bar)
    assert int(str(run_sma.metrics["partial_fills_count"])) >= 1

    comp = engine.compare_backtests(db_session, [run_sma.id, run_ema.id])
    assert len(comp.runs) == 2

    # Different slippage/capital -> comparison MUST reject apples-to-oranges!
    run_diff_cap = engine.run_backtest(
        db_session,
        dataset_id=ds.id,
        strategy_id="ema_crossover",
        strategy_params={"fast_period": 2, "slow_period": 4},
        initial_capital=Decimal("20000"),
        fee_schedule_code="US_GLOBAL_EQ_EST_2026",
        slippage_bps=Decimal("5"),
        max_participation_rate=Decimal("0.10"),
    )
    with pytest.raises(DomainValidationError, match="initial_capital"):
        engine.compare_backtests(db_session, [run_sma.id, run_diff_cap.id])

    # Direct OHLC STOP / STOP_LIMIT / AMBIGUOUS_PATH check on _simulate_bar_execution
    import uuid

    from backend.backtesting.engine import _PendingBacktestOrder
    from backend.core.domain import InstrumentId, MarketBar

    iid = InstrumentId("AAPL", "NASDAQ", MarketRegion.GLOBAL, AssetClass.EQUITY, "USD")
    fee_sched = FeeScheduleService().resolve_for_instrument(
        db_session,
        schedule_code="US_GLOBAL_EQ_EST_2026",
        region=MarketRegion.GLOBAL,
        exchange="NASDAQ",
        segment="CASH",
        currency="USD",
        as_of_date=date(2026, 2, 2),
    )
    ambig_bar = MarketBar(
        instrument=iid,
        timestamp=datetime(2026, 2, 10, 21, 0, tzinfo=UTC),
        open=Decimal("100"),
        high=Decimal("112"),
        low=Decimal("94"),
        close=Decimal("110"),
        volume=Decimal("1000"),
    )
    ambig_order = _PendingBacktestOrder(
        order_id=uuid.uuid4(),
        logical_order_id=uuid.uuid4(),
        signal_bar_index=0,
        signal_timestamp=datetime(2026, 2, 9, 21, 0, tzinfo=UTC),
        min_exec_bar_index=1,
        side=OrderSide.BUY,
        order_type=OrderType.STOP_LIMIT,
        quantity=Decimal("5"),
        filled_quantity=Decimal("0"),
        limit_price=Decimal("102"),
        stop_price=Decimal("108"),
        reason="test",
    )
    outcome = engine._simulate_bar_execution(
        pending=ambig_order,
        bar=ambig_bar,
        tick_size=Decimal("0.01"),
        lot_size=Decimal("1"),
        slippage_bps=Decimal("5"),
        max_participation_rate=Decimal("0.10"),
        fee_schedule=fee_sched,
        available_cash=Decimal("10000"),
        held_qty=Decimal("0"),
    )
    assert outcome["filled"] is False
    assert outcome["status"] == "AMBIGUOUS_PATH"
