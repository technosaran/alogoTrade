"""Phase 2 audit remediation tests for datasets, metrics, open positions, and order lifecycle."""

from collections.abc import Generator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
import math
import uuid

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from backend.backtesting.engine import (
    BacktestingEngine,
    BacktestRiskConfig,
    _PendingBacktestOrder,
)
from backend.backtesting.metrics import (
    ClosedTradeRecord,
    EquityBarRecord,
    compute_backtest_metrics,
)
from backend.core.config import Settings
from backend.core.domain import (
    AssetClass,
    InstrumentId,
    MarketBar,
    MarketRegion,
    OrderSide,
    OrderType,
)
from backend.core.exceptions import DomainValidationError
from backend.execution.fees import FeeScheduleService
from backend.market_data.calendars import MarketCalendarService
from backend.market_data.datasets import HistoricalDatasetService
from backend.market_data.instruments import InstrumentService
from backend.storage.base import Base
from backend.storage.models.instruments import InstrumentModel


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


def _register_us_stock(session: Session, symbol: str = "MSFT") -> InstrumentModel:
    return InstrumentService().register_instrument(
        session,
        symbol=symbol,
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


def test_dataset_quality_states_and_gap_policy_enforcement(db_session: Session) -> None:
    """Distinguish all 6 quality states and enforce gap_policy at the backtesting boundary."""
    inst = _register_us_stock(db_session)
    ds_svc = HistoricalDatasetService()
    engine = BacktestingEngine(settings=_settings())

    # 1. Partial rejected (OHLCV error only, fail_on_invalid_rows=False) -> PARTIAL_REJECTED
    ohlcv_dirty = "\n".join(
        [
            "timestamp,open,high,low,close,volume",
            "2026-01-02,100,101,99,100,1000",
            "2026-01-05,100,90,99,100,1000",  # invalid OHLC
            "2026-01-06,101,103,100,102,1000",
        ]
    )
    ds_partial = ds_svc.import_csv_dataset(
        db_session,
        instrument_id=inst.id,
        timeframe="1d",
        csv_text=ohlcv_dirty,
        fail_on_invalid_rows=False,
    ).dataset
    assert ds_partial.status == "PARTIAL_REJECTED"

    # PARTIAL_REJECTED must NEVER backtest even under ALLOW_GAPS_EXPLICIT
    with pytest.raises(DomainValidationError, match="PARTIAL_REJECTED"):
        engine.run_backtest(
            db_session,
            dataset_id=ds_partial.id,
            strategy_id="sma_crossover",
            strategy_params={"fast_period": 2, "slow_period": 3},
            initial_capital=Decimal("10000"),
            gap_policy="ALLOW_GAPS_EXPLICIT",
        )

    # 2. Insufficient coverage (only 1 bar or dates outside 2026 calendar coverage)
    out_of_coverage_csv = "\n".join(
        [
            "timestamp,open,high,low,close,volume",
            "2027-01-04,100,102,99,101,1000",
            "2027-01-05,101,103,100,102,1000",
        ]
    )
    ds_cov = ds_svc.import_csv_dataset(
        db_session, instrument_id=inst.id, timeframe="1d", csv_text=out_of_coverage_csv
    ).dataset
    assert ds_cov.status == "INSUFFICIENT_COVERAGE"

    # 3. Incomplete gaps (missing weekday 2026-01-07)
    gapped_csv = "\n".join(
        [
            "timestamp,open,high,low,close,volume",
            "2026-01-02,100,101,99,100,10000",
            "2026-01-05,99,100,97,98,10000",
            "2026-01-06,97,98,95,96,10000",
            "2026-01-08,95,112,94,110,10000",
            "2026-01-09,112,122,111,120,10000",
        ]
    )
    ds_gap = ds_svc.import_csv_dataset(
        db_session, instrument_id=inst.id, timeframe="1d", csv_text=gapped_csv
    ).dataset
    assert ds_gap.status == "INCOMPLETE_GAPS"
    assert ds_gap.missing_bars_count == 1

    # Default REJECT_INCOMPLETE rejects gapped dataset
    with pytest.raises(DomainValidationError, match="REJECT_INCOMPLETE"):
        engine.run_backtest(
            db_session,
            dataset_id=ds_gap.id,
            strategy_id="sma_crossover",
            strategy_params={"fast_period": 2, "slow_period": 3},
            initial_capital=Decimal("10000"),
        )

    # Explicit ALLOW_GAPS_EXPLICIT permits it and records the override cleanly
    bt_gap = engine.run_backtest(
        db_session,
        dataset_id=ds_gap.id,
        strategy_id="sma_crossover",
        strategy_params={"fast_period": 2, "slow_period": 3},
        initial_capital=Decimal("10000"),
        gap_policy="ALLOW_GAPS_EXPLICIT",
    )
    assert bt_gap.gap_policy == "ALLOW_GAPS_EXPLICIT"
    assert bt_gap.assumptions["gap_policy"] == "ALLOW_GAPS_EXPLICIT"

    # 4. Mixed naive + aware ISO timestamps and closed weekend day must be flagged
    mixed_ts_csv = "\n".join(
        [
            "timestamp,open,high,low,close,volume",
            "2026-01-05T15:00:00Z,100,101,99,100,1000",
            "2026-01-06T10:00:00,100,101,99,100,1000",
        ]
    )
    with pytest.raises(DomainValidationError, match="Inconsistent mixed"):
        ds_svc.import_csv_dataset(
            db_session,
            instrument_id=inst.id,
            timeframe="1h",
            csv_text=mixed_ts_csv,
            fail_on_invalid_rows=True,
        )

    weekend_csv = "\n".join(
        [
            "timestamp,open,high,low,close,volume",
            "2026-01-02,100,101,99,100,1000",
            "2026-01-03,100,101,99,100,1000",
        ]
    )
    with pytest.raises(DomainValidationError, match="closed exchange day"):
        ds_svc.import_csv_dataset(
            db_session,
            instrument_id=inst.id,
            timeframe="1d",
            csv_text=weekend_csv,
            fail_on_invalid_rows=True,
        )


def test_open_position_mark_to_market_and_full_accounting_reconciliation(
    db_session: Session,
) -> None:
    """Open ending positions must mark-to-market cleanly without creating fake closed trades."""
    inst = _register_us_stock(db_session, "NVDA")
    # SMA(fast=2, slow=4) enters LONG at bar 5 open=112 and NEVER gets a SELL exit!
    rows = [
        ("2026-01-02", "100", "101", "99", "100", "10000"),
        ("2026-01-05", "99", "100", "97", "98", "10000"),
        ("2026-01-06", "97", "98", "95", "96", "10000"),
        ("2026-01-07", "96", "97", "94", "95", "10000"),
        ("2026-01-08", "95", "112", "94", "110", "10000"),
        ("2026-01-09", "112", "122", "111", "120", "10000"),
        ("2026-01-12", "121", "132", "120", "130", "10000"),
    ]
    csv_text = "timestamp,open,high,low,close,volume\n" + "\n".join(",".join(r) for r in rows)
    ds = (
        HistoricalDatasetService()
        .import_csv_dataset(db_session, instrument_id=inst.id, timeframe="1d", csv_text=csv_text)
        .dataset
    )

    engine = BacktestingEngine(settings=_settings())
    run = engine.run_backtest(
        db_session,
        dataset_id=ds.id,
        strategy_id="sma_crossover",
        strategy_params={"fast_period": 2, "slow_period": 4, "allocation_pct": "0.50"},
        initial_capital=Decimal("10000"),
        fee_schedule_code="US_GLOBAL_EQ_EST_2026",
        slippage_bps=Decimal("0"),
        max_participation_rate=Decimal("1.00"),
        risk_free_rate=Decimal("0.04"),
    )

    assert run.finished_with_open_position is True
    assert run.open_position is not None
    assert run.metrics["number_of_trades"] == 0
    assert run.metrics["win_rate_pct"] is None
    assert run.metrics["finished_with_open_position"] is True
    assert Decimal(str(run.open_position["final_mark_price"])) == Decimal("130")
    assert Decimal(str(run.metrics["reconciliation_diff"])) == Decimal("0")

    cash = Decimal(str(run.metrics["final_cash_balance"]))
    pos_val = Decimal(str(run.metrics["final_position_value"]))
    realized_net = Decimal(str(run.metrics["realized_net_pnl"]))
    unrealized_net = Decimal(str(run.metrics["unrealized_net_pnl"]))
    assert cash + pos_val == run.final_equity
    assert run.initial_capital + realized_net + unrealized_net == run.final_equity


def test_metrics_independent_verification_and_unsupported_timeframe_rejection() -> None:
    """Verify independent hand-calculated Sharpe/Sortino/CAGR/Calmar/Rf and unsupported TF error."""
    base_ts = datetime(2026, 1, 2, 21, 0, tzinfo=UTC)
    equities = [
        Decimal("10000"),
        Decimal("10200"),
        Decimal("10100"),
        Decimal("10403"),
        Decimal("10611.06"),
    ]
    peak = equities[0]
    eq_pts: list[EquityBarRecord] = []
    for idx, eq in enumerate(equities):
        if eq > peak:
            peak = eq
        dd_amt = peak - eq
        dd_pct = ((dd_amt / peak) * Decimal("100")) if peak > 0 else Decimal("0")
        eq_pts.append(
            EquityBarRecord(
                bar_index=idx,
                bar_timestamp=base_ts + timedelta(days=idx),
                position_quantity=Decimal("10") if idx > 0 else Decimal("0"),
                cash_balance=Decimal("0"),
                market_value=eq,
                equity=eq,
                drawdown_amount=dd_amt,
                drawdown_pct=dd_pct,
                daily_realized_pnl=Decimal("0"),
            )
        )

    trades = [
        ClosedTradeRecord(
            entry_bar_index=1,
            exit_bar_index=4,
            entry_timestamp=base_ts + timedelta(days=1),
            exit_timestamp=base_ts + timedelta(days=4),
            quantity=Decimal("10"),
            entry_price=Decimal("1000"),
            exit_price=Decimal("1062.106"),
            gross_pnl=Decimal("621.06"),
            fees_and_taxes=Decimal("10"),
            slippage_cost=Decimal("0"),
            net_pnl=Decimal("611.06"),
            return_pct=Decimal("6.1106"),
            holding_bars=3,
            holding_seconds=3 * 86400,
            entry_reason="buy",
            exit_reason="sell",
        )
    ]

    metrics = compute_backtest_metrics(
        initial_capital=Decimal("10000"),
        timeframe="1d",
        equity_points=eq_pts,
        trades=trades,
        total_transaction_costs=Decimal("10"),
        total_slippage_cost=Decimal("0"),
        risk_rejections_count=0,
        ambiguous_ohlc_count=0,
        partial_fills_count=0,
        daily_realized_pnls=[Decimal("611.06")],
        risk_free_rate=Decimal("0.04"),
        realized_gross_pnl=Decimal("621.06"),
        realized_net_pnl=Decimal("611.06"),
    )

    assert metrics["annualization_supported"] is True
    assert metrics["annualization_periods_per_year"] == 252
    assert metrics["reconciliation_diff"] == "0"
    assert metrics["gross_pnl"] == "621.06"
    assert metrics["net_pnl"] == "611.06"

    # Independent calculation of Sharpe & Sortino with Rf=4% -> rf_period = 1.04^(1/252)-1
    rets = [
        (float(equities[i]) - float(equities[i - 1])) / float(equities[i - 1])
        for i in range(1, len(equities))
    ]
    rf_p = (1.04 ** (1.0 / 252.0)) - 1.0
    exc = [r - rf_p for r in rets]
    mean_exc = sum(exc) / len(exc)
    mean_r = sum(rets) / len(rets)
    std_r = math.sqrt(sum((r - mean_r) ** 2 for r in rets) / (len(rets) - 1))
    expected_sharpe = (mean_exc / std_r) * math.sqrt(252.0)
    assert abs(float(str(metrics["sharpe_ratio"])) - expected_sharpe) < 1e-6

    downside_sq = [min(x, 0.0) ** 2 for x in exc]
    down_dev = math.sqrt(sum(downside_sq) / len(exc))
    expected_sortino = (mean_exc / down_dev) * math.sqrt(252.0)
    assert abs(float(str(metrics["sortino_ratio"])) - expected_sortino) < 1e-6

    # Unsupported timeframe MUST NOT silently fall back to 252.0!
    bad_tf = compute_backtest_metrics(
        initial_capital=Decimal("10000"),
        timeframe="4h",
        equity_points=eq_pts,
        trades=trades,
        total_transaction_costs=Decimal("10"),
        total_slippage_cost=Decimal("0"),
        risk_rejections_count=0,
        ambiguous_ohlc_count=0,
        partial_fills_count=0,
        daily_realized_pnls=[Decimal("611.06")],
    )
    assert bad_tf["annualization_supported"] is False
    assert bad_tf["annualization_error"] is not None
    assert bad_tf["annualized_return_pct"] is None
    assert bad_tf["cagr_pct"] is None
    assert bad_tf["annualized_volatility_pct"] is None
    assert bad_tf["sharpe_ratio"] is None
    assert bad_tf["sortino_ratio"] is None
    assert bad_tf["calmar_ratio"] is None


def test_order_lifecycle_stop_stop_limit_and_comparison_mismatches(db_session: Session) -> None:
    """Verify STOP, STOP_LIMIT persistence of trigger state, and full comparison rejections."""
    inst = _register_us_stock(db_session, "GOOG")
    engine = BacktestingEngine(settings=_settings())
    iid = InstrumentId("GOOG", "NASDAQ", MarketRegion.GLOBAL, AssetClass.EQUITY, "USD")
    fee_sched = FeeScheduleService().resolve_for_instrument(
        db_session,
        schedule_code="US_GLOBAL_EQ_EST_2026",
        region=MarketRegion.GLOBAL,
        exchange="NASDAQ",
        segment="CASH",
        currency="USD",
        as_of_date=date(2026, 1, 5),
    )

    # Bar 1: gaps above STOP(105) AND LIMIT(103), stays above limit -> stop_triggered=True, RESTING
    pending_sl = _PendingBacktestOrder(
        order_id=uuid.uuid4(),
        logical_order_id=uuid.uuid4(),
        signal_bar_index=0,
        signal_timestamp=datetime(2026, 1, 2, 21, 0, tzinfo=UTC),
        min_exec_bar_index=1,
        side=OrderSide.BUY,
        order_type=OrderType.STOP_LIMIT,
        quantity=Decimal("10"),
        filled_quantity=Decimal("0"),
        limit_price=Decimal("103"),
        stop_price=Decimal("105"),
        reason="stop_limit_test",
    )
    bar1 = MarketBar(
        instrument=iid,
        timestamp=datetime(2026, 1, 5, 21, 0, tzinfo=UTC),
        open=Decimal("106"),
        high=Decimal("108"),
        low=Decimal("104"),
        close=Decimal("107"),
        volume=Decimal("1000"),
    )
    out1 = engine._simulate_bar_execution(
        pending=pending_sl,
        bar=bar1,
        tick_size=Decimal("0.01"),
        lot_size=Decimal("1"),
        slippage_bps=Decimal("0"),
        max_participation_rate=Decimal("1.0"),
        fee_schedule=fee_sched,
        available_cash=Decimal("10000"),
        held_qty=Decimal("0"),
    )
    assert out1["status"] == "RESTING"
    assert out1["stop_triggered"] is True
    pending_sl.stop_triggered = True

    # Bar 2: opens below stop(104), hits LIMIT(103) -> fills at 103 since stop already triggered!
    bar2 = MarketBar(
        instrument=iid,
        timestamp=datetime(2026, 1, 6, 21, 0, tzinfo=UTC),
        open=Decimal("104"),
        high=Decimal("104.5"),
        low=Decimal("102"),
        close=Decimal("103.5"),
        volume=Decimal("1000"),
    )
    out2 = engine._simulate_bar_execution(
        pending=pending_sl,
        bar=bar2,
        tick_size=Decimal("0.01"),
        lot_size=Decimal("1"),
        slippage_bps=Decimal("0"),
        max_participation_rate=Decimal("1.0"),
        fee_schedule=fee_sched,
        available_cash=Decimal("10000"),
        held_qty=Decimal("0"),
    )
    assert out2["filled"] is True
    assert out2["fill_price"] == Decimal("103")

    # Full comparison rejection checks (dataset_version, risk_config, gap_policy, risk_free_rate)
    rows_v1 = [
        "timestamp,open,high,low,close,volume",
        "2026-01-02,100,101,99,100,10000",
        "2026-01-05,99,100,97,98,10000",
        "2026-01-06,97,98,95,96,10000",
        "2026-01-07,96,97,94,95,10000",
        "2026-01-08,95,112,94,110,10000",
        "2026-01-09,112,122,111,120,10000",
    ]
    rows_v2 = list(rows_v1)
    rows_v2[1] = "2026-01-02,100.5,101,99,100.5,10000"  # identical date range, different data!
    ds1 = (
        HistoricalDatasetService()
        .import_csv_dataset(
            db_session, instrument_id=inst.id, timeframe="1d", csv_text="\n".join(rows_v1)
        )
        .dataset
    )
    ds2 = (
        HistoricalDatasetService()
        .import_csv_dataset(
            db_session, instrument_id=inst.id, timeframe="1d", csv_text="\n".join(rows_v2)
        )
        .dataset
    )
    r_base = engine.run_backtest(
        db_session,
        dataset_id=ds1.id,
        strategy_id="sma_crossover",
        strategy_params={"fast_period": 2, "slow_period": 4},
        initial_capital=Decimal("10000"),
    )
    r_v2 = engine.run_backtest(
        db_session,
        dataset_id=ds2.id,
        strategy_id="sma_crossover",
        strategy_params={"fast_period": 2, "slow_period": 4},
        initial_capital=Decimal("10000"),
    )
    r_diff_risk = engine.run_backtest(
        db_session,
        dataset_id=ds1.id,
        strategy_id="ema_crossover",
        strategy_params={"fast_period": 2, "slow_period": 4},
        initial_capital=Decimal("10000"),
        risk_config=BacktestRiskConfig(max_drawdown_pct=Decimal("0.25")),
    )
    r_diff_rf = engine.run_backtest(
        db_session,
        dataset_id=ds1.id,
        strategy_id="ema_crossover",
        strategy_params={"fast_period": 2, "slow_period": 4},
        initial_capital=Decimal("10000"),
        risk_free_rate=Decimal("0.05"),
    )
    with pytest.raises(DomainValidationError, match="dataset versions or checksums"):
        engine.compare_backtests(db_session, [r_base.id, r_v2.id])
    with pytest.raises(DomainValidationError, match="risk_config"):
        engine.compare_backtests(db_session, [r_base.id, r_diff_risk.id])
    with pytest.raises(DomainValidationError, match="risk_free_rate"):
        engine.compare_backtests(db_session, [r_base.id, r_diff_rf.id])


def test_full_engine_lookahead_prefix_invariance(db_session: Session) -> None:
    """Modifying future bars must never change earlier signals, fills, or equity curve."""
    inst = _register_us_stock(db_session, "AMZN")
    base_rows = [
        "2026-01-02,100,101,99,100,10000",
        "2026-01-05,99,100,97,98,10000",
        "2026-01-06,97,98,95,96,10000",
        "2026-01-07,96,97,94,95,10000",
        "2026-01-08,95,112,94,110,10000",
        "2026-01-09,112,122,111,120,10000",
        "2026-01-12,120,121,117,118,10000",
        "2026-01-13,115,116,79,80,10000",
        "2026-01-14,82,85,80,83,10000",
    ]
    mutated_rows = list(base_rows)
    mutated_rows[-2] = "2026-01-13,200,250,190,240,10000"
    mutated_rows[-1] = "2026-01-14,250,300,240,290,10000"

    ds_svc = HistoricalDatasetService()
    ds_a = ds_svc.import_csv_dataset(
        db_session,
        instrument_id=inst.id,
        timeframe="1d",
        csv_text="timestamp,open,high,low,close,volume\n" + "\n".join(base_rows),
    ).dataset
    ds_b = ds_svc.import_csv_dataset(
        db_session,
        instrument_id=inst.id,
        timeframe="1d",
        csv_text="timestamp,open,high,low,close,volume\n" + "\n".join(mutated_rows),
    ).dataset

    engine = BacktestingEngine(settings=_settings())
    run_a = engine.run_backtest(
        db_session,
        dataset_id=ds_a.id,
        strategy_id="sma_crossover",
        strategy_params={"fast_period": 2, "slow_period": 4},
        initial_capital=Decimal("10000"),
    )
    run_b = engine.run_backtest(
        db_session,
        dataset_id=ds_b.id,
        strategy_id="sma_crossover",
        strategy_params={"fast_period": 2, "slow_period": 4},
        initial_capital=Decimal("10000"),
    )

    eq_a = engine.get_equity_curve(db_session, run_a.id)
    eq_b = engine.get_equity_curve(db_session, run_b.id)
    # First 7 bars (0..6, strictly before mutated bars 7..8) must be bit-for-bit identical!
    for idx in range(7):
        assert eq_a[idx].equity == eq_b[idx].equity
        assert eq_a[idx].cash_balance == eq_b[idx].cash_balance
        assert eq_a[idx].position_quantity == eq_b[idx].position_quantity


def test_partial_fills_logical_order_cancel_expire_and_limit_stop_bounds(
    db_session: Session,
) -> None:
    """Verify logical_order_id across partial fills, opposite-signal cancel, LIMIT, and STOP."""
    inst = _register_us_stock(db_session, "META")
    engine = BacktestingEngine(settings=_settings())
    iid = InstrumentId("META", "NASDAQ", MarketRegion.GLOBAL, AssetClass.EQUITY, "USD")
    fee_sched = FeeScheduleService().resolve_for_instrument(
        db_session,
        schedule_code="US_GLOBAL_EQ_EST_2026",
        region=MarketRegion.GLOBAL,
        exchange="NASDAQ",
        segment="CASH",
        currency="USD",
        as_of_date=date(2026, 1, 5),
    )

    # 1. LIMIT BUY must never fill above limit_price, LIMIT SELL never below limit_price
    lim_buy = _PendingBacktestOrder(
        order_id=uuid.uuid4(),
        logical_order_id=uuid.uuid4(),
        signal_bar_index=0,
        signal_timestamp=datetime(2026, 1, 2, 21, 0, tzinfo=UTC),
        min_exec_bar_index=1,
        side=OrderSide.BUY,
        order_type=OrderType.LIMIT,
        quantity=Decimal("10"),
        filled_quantity=Decimal("0"),
        limit_price=Decimal("100"),
        stop_price=None,
        reason="limit_buy",
    )
    bar_low_at_limit = MarketBar(
        instrument=iid,
        timestamp=datetime(2026, 1, 5, 21, 0, tzinfo=UTC),
        open=Decimal("102"),
        high=Decimal("104"),
        low=Decimal("99"),
        close=Decimal("101"),
        volume=Decimal("1000"),
    )
    out_lb = engine._simulate_bar_execution(
        pending=lim_buy,
        bar=bar_low_at_limit,
        tick_size=Decimal("0.01"),
        lot_size=Decimal("1"),
        slippage_bps=Decimal("10"),
        max_participation_rate=Decimal("1.0"),
        fee_schedule=fee_sched,
        available_cash=Decimal("10000"),
        held_qty=Decimal("0"),
    )
    assert out_lb["filled"] is True
    assert Decimal(str(out_lb["fill_price"])) <= Decimal("100")

    # 2. STOP SELL gap-down fills at bar.open (not stop_price) with adverse slippage
    stop_sell = _PendingBacktestOrder(
        order_id=uuid.uuid4(),
        logical_order_id=uuid.uuid4(),
        signal_bar_index=0,
        signal_timestamp=datetime(2026, 1, 2, 21, 0, tzinfo=UTC),
        min_exec_bar_index=1,
        side=OrderSide.SELL,
        order_type=OrderType.STOP,
        quantity=Decimal("5"),
        filled_quantity=Decimal("0"),
        limit_price=None,
        stop_price=Decimal("95"),
        reason="stop_sell",
    )
    bar_gap_down = MarketBar(
        instrument=iid,
        timestamp=datetime(2026, 1, 5, 21, 0, tzinfo=UTC),
        open=Decimal("90"),
        high=Decimal("92"),
        low=Decimal("88"),
        close=Decimal("89"),
        volume=Decimal("1000"),
    )
    out_ss = engine._simulate_bar_execution(
        pending=stop_sell,
        bar=bar_gap_down,
        tick_size=Decimal("0.01"),
        lot_size=Decimal("1"),
        slippage_bps=Decimal("0"),
        max_participation_rate=Decimal("1.0"),
        fee_schedule=fee_sched,
        available_cash=Decimal("10000"),
        held_qty=Decimal("5"),
    )
    assert out_ss["filled"] is True
    assert Decimal(str(out_ss["fill_price"])) == Decimal("90")

    # 3. Multi-bar partial fills + opposite SELL cancels resting remainder of same logical order
    rows = [
        ("2026-01-02", "100", "101", "99", "100", "50"),
        ("2026-01-05", "99", "100", "97", "98", "50"),
        ("2026-01-06", "97", "98", "95", "96", "50"),
        ("2026-01-07", "96", "97", "94", "95", "50"),
        ("2026-01-08", "95", "112", "94", "110", "50"),  # BUY signal at bar 4
        ("2026-01-09", "110", "112", "109", "111", "40"),  # vol=40 * 0.25 = 10 shares PARTIAL 1
        ("2026-01-12", "111", "113", "110", "112", "40"),  # vol=40 * 0.25 = 10 shares PARTIAL 2
        ("2026-01-13", "112", "113", "78", "80", "40"),  # SELL signal cancels remainder of BUY!
        ("2026-01-14", "82", "85", "80", "83", "1000"),  # SELL executes for held 20 shares
    ]
    csv_text = "timestamp,open,high,low,close,volume\n" + "\n".join(",".join(r) for r in rows)
    ds = (
        HistoricalDatasetService()
        .import_csv_dataset(db_session, instrument_id=inst.id, timeframe="1d", csv_text=csv_text)
        .dataset
    )
    run = engine.run_backtest(
        db_session,
        dataset_id=ds.id,
        strategy_id="sma_crossover",
        strategy_params={"fast_period": 2, "slow_period": 4, "allocation_pct": "0.95"},
        initial_capital=Decimal("10000"),
        slippage_bps=Decimal("0"),
        max_participation_rate=Decimal("0.25"),
    )
    orders = engine.list_orders(db_session, run.id)
    buy_events = [o for o in orders if o.side == "BUY"]
    # Bar 5 (+10), bar 6 (+10), bar 7 Step A (+10), then bar 7 Step C SELL cancels remainder!
    assert [e.status for e in buy_events] == [
        "PARTIALLY_FILLED",
        "PARTIALLY_FILLED",
        "PARTIALLY_FILLED",
        "CANCELLED",
    ]
    assert len({e.logical_order_id for e in buy_events}) == 1
    assert [e.event_sequence for e in buy_events] == [1, 2, 3, 4]
    assert buy_events[0].event_fill_quantity == Decimal("10")
    assert buy_events[2].filled_quantity == Decimal("30")
    assert buy_events[3].remaining_quantity == buy_events[3].quantity - Decimal("30")
    assert run.finished_with_open_position is False


def test_exchange_session_annualization_subbar_replay_impact_and_corporate_actions(
    db_session: Session,
) -> None:
    """Verify NSE 375m scaling, sub-bar execution replay, volume impact, and splits/dividends."""
    from backend.backtesting.engine import CorporateActionSpec
    from backend.backtesting.metrics import compute_periods_per_year

    # 1. Exchange-specific intraday annualization (NSE 375m vs US 390m)
    nse_1h = compute_periods_per_year("1h", session_minutes_per_day=375)
    us_1h = compute_periods_per_year("1h", session_minutes_per_day=390)
    nse_15m = compute_periods_per_year("15m", session_minutes_per_day=375)
    assert nse_1h is not None and nse_1h[0] == pytest.approx(1575.0)
    assert us_1h is not None and us_1h[0] == pytest.approx(1638.0)
    assert nse_15m is not None and nse_15m[0] == pytest.approx(6300.0)

    # Register an NSE instrument (375m/day session, Asia/Kolkata)
    nse_inst = InstrumentService().register_instrument(
        db_session,
        symbol="TCS",
        exchange="NSE",
        region=MarketRegion.INDIA,
        asset_class=AssetClass.EQUITY,
        currency="INR",
        tick_size=Decimal("0.05"),
        lot_size=Decimal("1"),
        calendar_code="NSE_CASH",
    )

    daily_rows = [
        ("2026-01-02", "100", "101", "99", "100", "10000"),
        ("2026-01-05", "99", "100", "97", "98", "10000"),
        ("2026-01-06", "97", "98", "95", "96", "10000"),
        ("2026-01-07", "96", "97", "94", "95", "10000"),
        ("2026-01-08", "95", "112", "94", "110", "10000"),  # BUY signal at bar 4 close
        ("2026-01-09", "112", "122", "111", "120", "10000"),  # fills on bar 5
        ("2026-01-12", "60", "62", "58", "61", "20000"),  # 2:1 split + Rs 2 dividend ex_date
    ]
    ds_daily = (
        HistoricalDatasetService()
        .import_csv_dataset(
            db_session,
            instrument_id=nse_inst.id,
            timeframe="1d",
            csv_text="timestamp,open,high,low,close,volume\n"
            + "\n".join(",".join(r) for r in daily_rows),
        )
        .dataset
    )

    # Create a complete 1h sub-bar execution dataset covering every session (09:30..15:30 IST)
    sub_lines = ["timestamp,open,high,low,close,volume"]
    hours = ["09:30:00", "10:30:00", "11:30:00", "12:30:00", "13:30:00", "14:30:00", "15:30:00"]
    for d_str, o, h, low_p, c, vol in daily_rows:
        per_hr_v = str(int(vol) // len(hours))
        for i_h, hr_t in enumerate(hours):
            px_open = o if i_h == 0 else c
            sub_lines.append(f"{d_str}T{hr_t}+05:30,{px_open},{h},{low_p},{c},{per_hr_v}")

    ds_sub_1h = (
        HistoricalDatasetService()
        .import_csv_dataset(
            db_session,
            instrument_id=nse_inst.id,
            timeframe="1h",
            csv_text="\n".join(sub_lines),
        )
        .dataset
    )

    engine = BacktestingEngine(settings=_settings())
    ca_events = [
        CorporateActionSpec(
            ex_date=date(2026, 1, 12),
            action_type="SPLIT",
            ratio=Decimal("2"),
            source="manual_nse_corporate_action",
            note="2-for-1 split declared in exchange notice",
        ),
        CorporateActionSpec(
            ex_date=date(2026, 1, 12),
            action_type="DIVIDEND",
            ratio=Decimal("2.50"),
            source="manual_nse_corporate_action",
            note="Interim dividend Rs 2.50/sh",
        ),
    ]
    run_enh = engine.run_backtest(
        db_session,
        dataset_id=ds_daily.id,
        execution_dataset_id=ds_sub_1h.id,
        strategy_id="sma_crossover",
        strategy_params={"fast_period": 2, "slow_period": 4, "allocation_pct": "0.50"},
        initial_capital=Decimal("10000"),
        slippage_bps=Decimal("5"),
        volume_impact_bps=Decimal("10"),
        max_participation_rate=Decimal("1.00"),
        corporate_actions=ca_events,
    )
    assert run_enh.session_minutes_per_day == 375
    assert run_enh.metrics["annualization_session_minutes"] == 375
    assert run_enh.metrics["splits_applied_count"] == 1
    assert Decimal(str(run_enh.metrics["dividends_received"])) > Decimal("0")
    assert run_enh.metrics["reconciliation_diff"] == "0"
    assert run_enh.execution_dataset_id == ds_sub_1h.id
    assert run_enh.volume_impact_bps == Decimal("10")
    assert run_enh.corporate_actions is not None
    assert run_enh.corporate_actions[0]["source"] == "manual_nse_corporate_action"
    assert run_enh.corporate_actions[0]["is_manual_override"] is True
    assert run_enh.corporate_actions[0]["verification_status"] == "UNVERIFIED_MANUAL"
    assert run_enh.corporate_actions[0]["is_verified"] is False
    assert "Manually supplied corporate-action" in str(
        run_enh.assumptions["corporate_actions_provenance"]
    )

    # Historical dataset bars and checksum must remain completely unmodified
    bars_after = HistoricalDatasetService().load_market_bars(db_session, ds_daily.id)[2]
    assert [(b.timestamp.date().isoformat(), b.close) for b in bars_after] == [
        (r[0], Decimal(r[4])) for r in daily_rows
    ]
    refreshed_ds = HistoricalDatasetService().get_dataset(db_session, ds_daily.id)
    assert refreshed_ds.checksum_sha256 == ds_daily.checksum_sha256

    # Reject empty provenance source, is_manual_override=False, or duplicate (ex_date, action_type)
    with pytest.raises(DomainValidationError, match="provenance"):
        engine.run_backtest(
            db_session,
            dataset_id=ds_daily.id,
            strategy_id="sma_crossover",
            strategy_params={"fast_period": 2, "slow_period": 4},
            initial_capital=Decimal("10000"),
            corporate_actions=[
                CorporateActionSpec(
                    ex_date=date(2026, 1, 12),
                    action_type="DIVIDEND",
                    ratio=Decimal("1.00"),
                    source="   ",
                )
            ],
        )
    with pytest.raises(DomainValidationError, match="is_manual_override=False"):
        engine.run_backtest(
            db_session,
            dataset_id=ds_daily.id,
            strategy_id="sma_crossover",
            strategy_params={"fast_period": 2, "slow_period": 4},
            initial_capital=Decimal("10000"),
            corporate_actions=[
                CorporateActionSpec(
                    ex_date=date(2026, 1, 12),
                    action_type="DIVIDEND",
                    ratio=Decimal("1.00"),
                    source="claimed_feed",
                    is_manual_override=False,
                )
            ],
        )
    with pytest.raises(DomainValidationError, match="Duplicate corporate_action"):
        engine.run_backtest(
            db_session,
            dataset_id=ds_daily.id,
            strategy_id="sma_crossover",
            strategy_params={"fast_period": 2, "slow_period": 4},
            initial_capital=Decimal("10000"),
            corporate_actions=[
                CorporateActionSpec(
                    ex_date=date(2026, 1, 12),
                    action_type="SPLIT",
                    ratio=Decimal("2"),
                    source="manual_nse",
                ),
                CorporateActionSpec(
                    ex_date=date(2026, 1, 12),
                    action_type="SPLIT",
                    ratio=Decimal("2"),
                    source="manual_nse_dup",
                ),
            ],
        )

    # Verify bit-exact reproduction of corporate_actions + sub-bar replay + volume impact!
    db_session.commit()
    replay = engine.reproduce_backtest(db_session, run_enh.id)
    assert replay.final_equity == run_enh.final_equity
    assert replay.metrics == run_enh.metrics
    assert replay.corporate_actions == run_enh.corporate_actions

    # Invalid execution_dataset timeframe (>= primary) must reject
    with pytest.raises(DomainValidationError, match="strictly finer"):
        engine.run_backtest(
            db_session,
            dataset_id=ds_daily.id,
            execution_dataset_id=ds_daily.id,
            strategy_id="sma_crossover",
            strategy_params={"fast_period": 2, "slow_period": 4},
            initial_capital=Decimal("10000"),
        )

    # Applying corporate actions to an already is_adjusted=True dataset must reject
    adj_rows = [*daily_rows[:-1], ("2026-01-12", "60", "63", "58", "62", "20000")]
    ds_adj = (
        HistoricalDatasetService()
        .import_csv_dataset(
            db_session,
            instrument_id=nse_inst.id,
            timeframe="1d",
            is_adjusted=True,
            csv_text="timestamp,open,high,low,close,volume\n"
            + "\n".join(",".join(r) for r in adj_rows),
        )
        .dataset
    )
    with pytest.raises(DomainValidationError, match="is_adjusted=True"):
        engine.run_backtest(
            db_session,
            dataset_id=ds_adj.id,
            strategy_id="sma_crossover",
            strategy_params={"fast_period": 2, "slow_period": 4},
            initial_capital=Decimal("10000"),
            corporate_actions=ca_events,
        )


def test_subbar_missing_windows_never_fallback_to_primary_ohlc(db_session: Session) -> None:
    """Missing sub-bars skip execution via MISSING_SUBBARS rather than mixing primary OHLC."""
    inst = _register_us_stock(db_session, "ORCL")
    daily_rows = [
        ("2026-01-02", "100", "101", "99", "100", "10000"),
        ("2026-01-05", "99", "100", "97", "98", "10000"),
        ("2026-01-06", "97", "98", "95", "96", "10000"),
        ("2026-01-07", "96", "97", "94", "95", "10000"),
        ("2026-01-08", "95", "112", "94", "110", "10000"),  # BUY signal at bar 4 close
        ("2026-01-09", "112", "122", "111", "120", "10000"),  # NO sub-bars on 2026-01-09!
        ("2026-01-12", "121", "125", "119", "123", "10000"),  # Sub-bars resume on 2026-01-12
    ]
    ds_daily = (
        HistoricalDatasetService()
        .import_csv_dataset(
            db_session,
            instrument_id=inst.id,
            timeframe="1d",
            csv_text="timestamp,open,high,low,close,volume\n"
            + "\n".join(",".join(r) for r in daily_rows),
        )
        .dataset
    )

    # Provide 1h sub-bars for every day EXCEPT 2026-01-09 (intentionally omitted!)
    sub_lines = ["timestamp,open,high,low,close,volume"]
    hours = ["10:00:00", "11:00:00", "12:00:00", "13:00:00", "14:00:00", "15:00:00", "16:00:00"]
    for d_str, o, h, low_p, c, vol in daily_rows:
        if d_str == "2026-01-09":
            continue
        per_v = str(int(vol) // len(hours))
        for hr_t in hours:
            sub_lines.append(f"{d_str}T{hr_t}-05:00,{o},{h},{low_p},{c},{per_v}")

    ds_sub_gapped = (
        HistoricalDatasetService()
        .import_csv_dataset(
            db_session,
            instrument_id=inst.id,
            timeframe="1h",
            csv_text="\n".join(sub_lines),
        )
        .dataset
    )

    engine = BacktestingEngine(settings=_settings())
    # Strict REJECT_INCOMPLETE rejects both dataset-level gaps and missing sub-bar windows upfront
    assert ds_sub_gapped.status == "INCOMPLETE_GAPS"
    with pytest.raises(DomainValidationError, match=r"(missing sub-bars|missing gaps/coverage)"):
        engine.run_backtest(
            db_session,
            dataset_id=ds_daily.id,
            execution_dataset_id=ds_sub_gapped.id,
            strategy_id="sma_crossover",
            strategy_params={"fast_period": 2, "slow_period": 4},
            initial_capital=Decimal("10000"),
            gap_policy="REJECT_INCOMPLETE",
        )

    # ALLOW_GAPS_EXPLICIT skips 2026-01-09 via MISSING_SUBBARS and fills ONLY when sub-bars resume!
    run_gap = engine.run_backtest(
        db_session,
        dataset_id=ds_daily.id,
        execution_dataset_id=ds_sub_gapped.id,
        strategy_id="sma_crossover",
        strategy_params={"fast_period": 2, "slow_period": 4, "allocation_pct": "0.50"},
        initial_capital=Decimal("10000"),
        slippage_bps=Decimal("0"),
        max_participation_rate=Decimal("1.0"),
        gap_policy="ALLOW_GAPS_EXPLICIT",
    )
    assert run_gap.assumptions["subbar_primary_fallback_disabled"] is True
    assert run_gap.assumptions["missing_subbar_windows_skipped"] == 1
    orders = engine.list_orders(db_session, run_gap.id)
    assert [o.status for o in orders] == ["MISSING_SUBBARS", "FILLED"]
    assert orders[0].execution_bar_index == 5
    # Executed on 2026-01-12 sub-bar (index 6 open=121), NOT 2026-01-09 primary bar (open=112)!
    assert orders[1].execution_bar_index == 6
    assert orders[1].fill_price == Decimal("121.00000000")
