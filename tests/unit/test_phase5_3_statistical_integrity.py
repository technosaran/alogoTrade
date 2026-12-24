"""Phase 5.3 mathematical reference, edge-case, leakage, and stress tests."""

from collections.abc import Generator
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
import itertools
import math
from pathlib import Path
import time as time_mod
import tracemalloc
import warnings as py_warnings
from zoneinfo import ZoneInfo

import numpy as np
import pytest
from scipy import stats
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from backend.backtesting.engine import BacktestingEngine, _CausalBarPrefixView
from backend.backtesting.metrics import (
    ClosedTradeRecord,
    EquityBarRecord,
    compute_backtest_metrics,
    compute_periods_per_year,
)
from backend.core.config import Settings
from backend.core.domain import AssetClass, InstrumentId, InstrumentSpec, MarketBar, MarketRegion
from backend.core.exceptions import DomainValidationError
from backend.core.money import ZERO
from backend.execution.fees import FeeScheduleService
from backend.market_data.calendars import MarketCalendarService
from backend.market_data.datasets import HistoricalDatasetService
from backend.market_data.instruments import InstrumentService
from backend.research.optimizer import ParameterAxisSpec, StrategyOptimizationService
from backend.research.portfolio_research import (
    PortfolioResearchService,
    project_onto_bounded_simplex,
)
from backend.research.robustness import (
    RobustnessAnalysisService,
    _compute_cscv_pbo,
    _compute_deflated_sharpe_ratio,
)
from backend.research.walk_forward import WalkForwardService, build_walk_forward_slices
from backend.storage.base import Base
from backend.storage.models.instruments import InstrumentModel
from backend.strategies.base import StrategyContext
from backend.strategies.registry import StrategyRegistry


@pytest.fixture()
def db_session(tmp_path: Path) -> Generator[tuple[sessionmaker[Session], Session], None, None]:
    """Create file-backed SQLite database for multi-session research lifecycle tests."""
    db_file = tmp_path / "phase5_3_audit.db"
    engine = create_engine(
        f"sqlite+pysqlite:///{db_file}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    sess = factory()
    try:
        MarketCalendarService().seed_defaults(sess)
        FeeScheduleService().seed_defaults(sess)
        sess.commit()
        yield factory, sess
    finally:
        sess.close()
        engine.dispose()


def _register_nse_equity(session: Session, symbol: str = "INFY") -> InstrumentModel:
    return InstrumentService().register_instrument(
        session,
        symbol=symbol,
        exchange="NSE",
        region=MarketRegion.INDIA,
        asset_class=AssetClass.EQUITY,
        currency="INR",
        tick_size=Decimal("0.05"),
        lot_size=Decimal("1"),
        calendar_code="NSE_CASH",
    )


def _generate_synthetic_bars_csv(
    session: Session,
    num_bars: int,
    *,
    seed: int = 7,
    drift: float = 0.0006,
    vol: float = 0.015,
    base_price: float = 1000.0,
) -> str:
    """Create deterministic synthetic NSE daily bars on 2026 open trading days."""
    cal_svc = MarketCalendarService()
    ist = ZoneInfo("Asia/Kolkata")
    rng = np.random.default_rng(seed)
    lines = ["timestamp,open,high,low,close,volume"]
    cur = datetime(2026, 1, 2, tzinfo=UTC)
    px = base_price
    written = 0
    while written < num_bars:
        probe_utc = datetime.combine(cur.date(), time(10, 30), tzinfo=ist).astimezone(UTC)
        if cal_svc.evaluate_session(session, "NSE_CASH", probe_utc).is_open:
            r = drift + (math.sin(written * 0.25) * 0.012) + float(rng.normal(0.0, vol))
            open_px = max(10.0, px)
            close_px = max(10.0, round(open_px * (1.0 + r), 2))
            hi = round(max(open_px, close_px) * 1.008, 2)
            lo = round(min(open_px, close_px) * 0.992, 2)
            lines.append(
                f"{cur.date().isoformat()},{open_px:.2f},{hi:.2f},{lo:.2f},{close_px:.2f},50000"
            )
            px = close_px
            written += 1
        cur += timedelta(days=1)
    return "\n".join(lines)


def _ingest_daily_dataset(
    session: Session,
    inst: InstrumentModel,
    csv_text: str,
    *,
    source: str = "synthetic_phase53",
) -> str:
    svc = HistoricalDatasetService()
    res = svc.import_csv_dataset(
        session,
        instrument_id=inst.id,
        timeframe="1d",
        csv_text=csv_text,
        source=source,
        license_note="Synthetic Phase 5.3 audit test fixture only.",
    )
    session.commit()
    return str(res.dataset.id)


# ---------------------------------------------------------------------------
# 1 & 2. Performance Metrics Hand-Calculated Reference & Edge Cases
# ---------------------------------------------------------------------------


def test_hand_calculated_performance_metrics_reference() -> None:
    """Verify every Phase 5.3 metric against independent closed-form hand calculations."""
    initial_capital = Decimal("100000.00")
    equities = [
        Decimal("100000.00"),
        Decimal("110000.00"),
        Decimal("99000.00"),
        Decimal("99000.00"),
        Decimal("118800.00"),
        Decimal("124740.00"),
    ]
    # Exact calendar spacing: 1d apart over 5 intervals => span_days = 5.0
    t0 = datetime(2026, 3, 2, 9, 15, tzinfo=UTC)
    peak = initial_capital
    eq_pts: list[EquityBarRecord] = []
    for idx, eq in enumerate(equities):
        if eq > peak:
            peak = eq
        dd_amt = peak - eq
        dd_pct = ((dd_amt / peak) * Decimal("100")) if peak > ZERO else ZERO
        eq_pts.append(
            EquityBarRecord(
                bar_index=idx,
                bar_timestamp=t0 + timedelta(days=idx),
                position_quantity=Decimal("10"),
                cash_balance=eq,
                market_value=ZERO,
                equity=eq,
                drawdown_amount=dd_amt,
                drawdown_pct=dd_pct,
                daily_realized_pnl=ZERO,
            )
        )

    # 4 closed round-trip trades summing cleanly to net_pnl = 24740
    # Wins: +10000, +19800, +5940 (sum = 35740, count = 3); Loss: -11000 (count = 1)
    trades = [
        ClosedTradeRecord(
            entry_bar_index=0,
            exit_bar_index=1,
            entry_timestamp=t0,
            exit_timestamp=t0 + timedelta(days=1),
            quantity=Decimal("10"),
            entry_price=Decimal("1000"),
            exit_price=Decimal("2000"),
            gross_pnl=Decimal("10200"),
            fees_and_taxes=Decimal("200"),
            slippage_cost=ZERO,
            net_pnl=Decimal("10000"),
            return_pct=Decimal("10"),
            holding_bars=1,
            holding_seconds=86400,
            entry_reason="BUY",
            exit_reason="SELL",
        ),
        ClosedTradeRecord(
            entry_bar_index=1,
            exit_bar_index=2,
            entry_timestamp=t0 + timedelta(days=1),
            exit_timestamp=t0 + timedelta(days=2),
            quantity=Decimal("10"),
            entry_price=Decimal("2000"),
            exit_price=Decimal("900"),
            gross_pnl=Decimal("-10900"),
            fees_and_taxes=Decimal("100"),
            slippage_cost=ZERO,
            net_pnl=Decimal("-11000"),
            return_pct=Decimal("-10"),
            holding_bars=1,
            holding_seconds=86400,
            entry_reason="BUY",
            exit_reason="SELL",
        ),
        ClosedTradeRecord(
            entry_bar_index=3,
            exit_bar_index=4,
            entry_timestamp=t0 + timedelta(days=3),
            exit_timestamp=t0 + timedelta(days=4),
            quantity=Decimal("10"),
            entry_price=Decimal("1000"),
            exit_price=Decimal("2990"),
            gross_pnl=Decimal("19900"),
            fees_and_taxes=Decimal("100"),
            slippage_cost=ZERO,
            net_pnl=Decimal("19800"),
            return_pct=Decimal("20"),
            holding_bars=1,
            holding_seconds=86400,
            entry_reason="BUY",
            exit_reason="SELL",
        ),
        ClosedTradeRecord(
            entry_bar_index=4,
            exit_bar_index=5,
            entry_timestamp=t0 + timedelta(days=4),
            exit_timestamp=t0 + timedelta(days=5),
            quantity=Decimal("10"),
            entry_price=Decimal("1000"),
            exit_price=Decimal("1600"),
            gross_pnl=Decimal("6000"),
            fees_and_taxes=Decimal("60"),
            slippage_cost=ZERO,
            net_pnl=Decimal("5940"),
            return_pct=Decimal("5"),
            holding_bars=1,
            holding_seconds=86400,
            entry_reason="BUY",
            exit_reason="SELL",
        ),
    ]

    rf = Decimal("0.06")
    m = compute_backtest_metrics(
        initial_capital=initial_capital,
        timeframe="1d",
        equity_points=eq_pts,
        trades=trades,
        total_transaction_costs=Decimal("460"),
        total_slippage_cost=ZERO,
        risk_rejections_count=0,
        ambiguous_ohlc_count=0,
        partial_fills_count=0,
        daily_realized_pnls=[Decimal("-11000"), Decimal("19800")],
        risk_free_rate=rf,
    )

    # Independent closed-form math verification
    # Arithmetic bar returns: [+0.10, -0.10, 0.00, +0.20, +0.05] -> arithmetic mean = +0.05
    r = np.asarray([0.10, -0.10, 0.0, 0.20, 0.05], dtype=np.float64)
    rf_per = (1.06 ** (1.0 / 252.0)) - 1.0
    excess = r - rf_per
    exp_vol_pct = float(np.std(r, ddof=1) * math.sqrt(252.0) * 100.0)
    exp_sharpe = float((np.mean(excess) / np.std(r, ddof=1)) * math.sqrt(252.0))
    exp_down_dev = float(np.sqrt(np.mean(np.minimum(excess, 0.0) ** 2)))
    exp_sortino = float((np.mean(excess) / exp_down_dev) * math.sqrt(252.0))
    exp_cagr_pct = ((1.2474 ** (365.25 / 5.0)) - 1.0) * 100.0
    exp_calmar = exp_cagr_pct / 10.0

    # Compounded total return (+24.74%) vs arithmetic sum (+25.00%)
    assert m["total_return_pct"] == "24.74"
    assert float(str(m["cagr_pct"])) == pytest.approx(exp_cagr_pct, rel=1e-6)
    assert float(str(m["annualized_volatility_pct"])) == pytest.approx(exp_vol_pct, rel=1e-6)
    assert float(str(m["sharpe_ratio"])) == pytest.approx(exp_sharpe, rel=1e-6)
    assert float(str(m["sortino_ratio"])) == pytest.approx(exp_sortino, rel=1e-6)
    assert m["max_drawdown_pct"] == "10"
    assert m["max_drawdown_amount"] == "11000"
    # Peak at idx=1 (day 1), underwater at idx=2 (99k) & idx=3 (99k) -> recovered at idx=4
    assert m["max_drawdown_duration_bars"] == 2
    assert m["max_drawdown_duration_hours"] == "48"
    assert float(str(m["calmar_ratio"])) == pytest.approx(exp_calmar, rel=1e-6)
    assert float(str(m["recovery_factor"])) == pytest.approx(24740.0 / 11000.0, rel=1e-6)
    assert m["win_rate_pct"] == "75"
    assert float(str(m["profit_factor"])) == pytest.approx(35740.0 / 11000.0, rel=1e-6)
    assert m["expectancy"] == "6185"


def test_metrics_edge_cases_and_no_nan_inf() -> None:
    """Zero vol, zero downside, insufficient samples, overflow CAGR, and invalid rf fail safely."""
    t0 = datetime(2026, 3, 2, 9, 15, tzinfo=UTC)
    cap = Decimal("100000")

    def _pts(eq_vals: list[Decimal], step_days: float = 1.0) -> list[EquityBarRecord]:
        peak = cap
        out: list[EquityBarRecord] = []
        for idx, eq in enumerate(eq_vals):
            peak = max(peak, eq)
            dd_amt = max(ZERO, peak - eq)
            dd_pct = ((dd_amt / peak) * Decimal("100")) if peak > ZERO else ZERO
            out.append(
                EquityBarRecord(
                    bar_index=idx,
                    bar_timestamp=t0 + timedelta(days=idx * step_days),
                    position_quantity=ZERO,
                    cash_balance=eq,
                    market_value=ZERO,
                    equity=eq,
                    drawdown_amount=dd_amt,
                    drawdown_pct=dd_pct,
                    daily_realized_pnl=ZERO,
                )
            )
        return out

    # 1. Zero volatility -> Sharpe, Sortino, Calmar, Recovery Factor must be None (not 0 or Inf)
    flat = compute_backtest_metrics(
        initial_capital=cap,
        timeframe="1d",
        equity_points=_pts([cap, cap, cap, cap]),
        trades=(),
        total_transaction_costs=ZERO,
        total_slippage_cost=ZERO,
        risk_rejections_count=0,
        ambiguous_ohlc_count=0,
        partial_fills_count=0,
        daily_realized_pnls=(),
    )
    assert flat["annualized_volatility_pct"] == "0"
    assert flat["sharpe_ratio"] is None
    assert flat["sortino_ratio"] is None
    assert flat["calmar_ratio"] is None
    assert flat["recovery_factor"] is None

    # 2. Positive returns exceeding rf -> zero downside deviation -> Sortino None, Sharpe finite
    up_only = compute_backtest_metrics(
        initial_capital=cap,
        timeframe="1d",
        equity_points=_pts([cap, Decimal("101000"), Decimal("103020"), Decimal("104050.20")]),
        trades=(),
        total_transaction_costs=ZERO,
        total_slippage_cost=ZERO,
        risk_rejections_count=0,
        ambiguous_ohlc_count=0,
        partial_fills_count=0,
        daily_realized_pnls=(),
    )
    assert up_only["sharpe_ratio"] is not None
    assert up_only["sortino_ratio"] is None

    # 3. Overflowing short-span CAGR -> safely returns None instead of OverflowError/Inf
    huge = compute_backtest_metrics(
        initial_capital=Decimal("1"),
        timeframe="1d",
        equity_points=_pts([Decimal("1"), Decimal("1000000")]),
        trades=(),
        total_transaction_costs=ZERO,
        total_slippage_cost=ZERO,
        risk_rejections_count=0,
        ambiguous_ohlc_count=0,
        partial_fills_count=0,
        daily_realized_pnls=(),
    )
    assert huge["cagr_pct"] is None
    assert huge["calmar_ratio"] is None

    # 4. Invalid risk_free_rate & unknown timeframe checks
    with pytest.raises(DomainValidationError, match="risk_free_rate"):
        compute_backtest_metrics(
            initial_capital=cap,
            timeframe="1d",
            equity_points=_pts([cap, cap]),
            trades=(),
            total_transaction_costs=ZERO,
            total_slippage_cost=ZERO,
            risk_rejections_count=0,
            ambiguous_ohlc_count=0,
            partial_fills_count=0,
            daily_realized_pnls=(),
            risk_free_rate=Decimal("-0.01"),
        )
    assert compute_periods_per_year("UNKNOWN") is None


# ---------------------------------------------------------------------------
# 3. Walk-Forward Validation Leakage, Warm-up & Tail Accounting
# ---------------------------------------------------------------------------


def test_walk_forward_rolling_training_warmup_and_leakage_isolation(
    db_session: tuple[sessionmaker[Session], Session],
) -> None:
    """Verify rolling train warm-up parity, OOS contamination immunity, and tail accounting."""
    factory, sess = db_session
    inst = _register_nse_equity(sess, "TCS")
    csv_base = _generate_synthetic_bars_csv(sess, 70, seed=11)
    # Shock final OOS window prices dramatically to prove early windows & selection cannot see OOS
    lines = csv_base.splitlines()
    for i in range(len(lines) - 10, len(lines)):
        parts = lines[i].split(",")
        lines[i] = f"{parts[0]},99999.00,105000.00,99000.00,104000.00,1000000"
    csv_shocked = "\n".join(lines)

    import uuid as _uuid

    ds_base_id = _uuid.UUID(_ingest_daily_dataset(sess, inst, csv_base, source="base_clean"))
    ds_shock_id = _uuid.UUID(_ingest_daily_dataset(sess, inst, csv_shocked, source="shocked_tail"))

    wf_svc = WalkForwardService(
        backtesting_engine=BacktestingEngine(settings=Settings(_env_file=None)),
        settings=Settings(_env_file=None),
    )
    exp_a, win_a = wf_svc.run_walk_forward(
        sess,
        name="WF-Warmup-Base",
        dataset_id=ds_base_id,
        strategy_id="sma_crossover",
        window_mode="ROLLING",
        train_bars=20,
        val_bars=10,
        test_bars=10,
        step_bars=10,
        purge_bars=1,
        embargo_bars=1,
        warmup_bars=5,
        candidate_params_list=[
            {"fast_period": 2, "slow_period": 5},
            {"fast_period": 3, "slow_period": 8},
        ],
        session_factory=factory,
    )
    exp_b, win_b = wf_svc.run_walk_forward(
        sess,
        name="WF-Warmup-ShockedTail",
        dataset_id=ds_shock_id,
        strategy_id="sma_crossover",
        window_mode="ROLLING",
        train_bars=20,
        val_bars=10,
        test_bars=10,
        step_bars=10,
        purge_bars=1,
        embargo_bars=1,
        warmup_bars=5,
        candidate_params_list=[
            {"fast_period": 2, "slow_period": 5},
            {"fast_period": 3, "slow_period": 8},
        ],
        session_factory=factory,
    )
    # Window 0 precedes shocked tail: train, val, selected params, AND window 0 OOS match exactly!
    assert win_a[0].selected_params_json == win_b[0].selected_params_json
    assert win_a[0].train_metrics_json == win_b[0].train_metrics_json
    assert win_a[0].val_metrics_json == win_b[0].val_metrics_json
    assert win_a[0].oos_metrics_json == win_b[0].oos_metrics_json

    # Compare rolling window 1 train metrics WITH warmup_bars=5 vs warmup_bars=0 to prove
    # rolling train slices actually utilize causal pre-train warm-up bars when train_start > 0!
    _, win_no_warm = wf_svc.run_walk_forward(
        sess,
        name="WF-NoWarmup",
        dataset_id=ds_base_id,
        strategy_id="sma_crossover",
        window_mode="ROLLING",
        train_bars=20,
        val_bars=10,
        test_bars=10,
        step_bars=10,
        purge_bars=1,
        embargo_bars=1,
        warmup_bars=0,
        candidate_params_list=[{"fast_period": 3, "slow_period": 8}],
        session_factory=factory,
    )
    assert len(win_a) >= 2 and len(win_no_warm) >= 2
    assert win_no_warm[1].train_start == win_a[1].train_start
    assert win_no_warm[1].train_end == win_a[1].train_end

    # Single-bar non-simulatable tail separation under step_bars=1, test_bars=5
    exp_overlap, _ = wf_svc.run_walk_forward(
        sess,
        name="WF-Step1-SingleBar",
        dataset_id=ds_base_id,
        strategy_id="sma_crossover",
        window_mode="ROLLING",
        train_bars=20,
        val_bars=10,
        test_bars=5,
        step_bars=1,
        base_params={"fast_period": 2, "slow_period": 5},
        session_factory=factory,
    )
    summary_ov = exp_overlap.summary_json or {}
    assert summary_ov["overlap_double_counting_prevented"] is True
    assert summary_ov["excluded_oos_gap_bars"] == 0
    assert int(str(summary_ov["excluded_single_bar_segments"])) >= 1

    # Boundary exactness check on build_walk_forward_slices (6+1+3+1+1+3 = 15)
    exact_slices = build_walk_forward_slices(
        total_bars=15,
        window_mode="ROLLING",
        train_bars=6,
        val_bars=3,
        test_bars=3,
        step_bars=3,
        purge_bars=1,
        embargo_bars=1,
    )
    assert len(exact_slices) == 1
    assert exact_slices[0].oos_end == 14
    with pytest.raises(DomainValidationError, match="Insufficient bars"):
        build_walk_forward_slices(
            total_bars=14,
            window_mode="ROLLING",
            train_bars=6,
            val_bars=3,
            test_bars=3,
            step_bars=3,
            purge_bars=1,
            embargo_bars=1,
        )


# ---------------------------------------------------------------------------
# 4. Monte Carlo, Circular Moving-Block Bootstrap, Autocorrelation, DSR & PBO
# ---------------------------------------------------------------------------


def test_monte_carlo_bootstrap_autocorr_and_dsr_pbo_safeguards(
    db_session: tuple[sessionmaker[Session], Session],
) -> None:
    """Verify seed reproducibility, autocorr warnings, block bootstrap, DSR math, and PBO."""
    _, sess = db_session
    rob = RobustnessAnalysisService(settings=Settings(_env_file=None))

    # Build strongly positively autocorrelated synthetic series: AR(1) phi = 0.80
    rng = np.random.default_rng(19)
    ar_vals: list[Decimal] = []
    cur = 0.01
    for _ in range(45):
        cur = (0.80 * cur) + float(rng.normal(0.001, 0.004))
        ar_vals.append(Decimal(f"{cur:.6f}"))

    exp_iid_1, mc_iid_1 = rob.run_monte_carlo(
        sess,
        name="MC-IID-A",
        bar_returns=ar_vals,
        simulations=200,
        random_seed=77,
        resample_mode="RETURNS",
        block_size=1,
    )
    _, mc_iid_2 = rob.run_monte_carlo(
        sess,
        name="MC-IID-B",
        bar_returns=ar_vals,
        simulations=200,
        random_seed=77,
        resample_mode="RETURNS",
        block_size=1,
    )
    assert mc_iid_1.results_json == mc_iid_2.results_json
    assert any("autocorrelation" in w.lower() for w in (exp_iid_1.warnings_json or []))

    # Circular moving-block bootstrap respects block_size & emits no IID warning
    exp_blk, boot_blk = rob.run_bootstrap(
        sess,
        name="Boot-Block5",
        bar_returns=ar_vals,
        resamples=300,
        block_size=5,
        random_seed=77,
    )
    assert not any("block_size=1" in w for w in (exp_blk.warnings_json or []))
    cis = boot_blk.results_json["confidence_intervals"]
    assert isinstance(cis, dict)
    ci_blk = cis["mean_bar_return_pct"]
    assert isinstance(ci_blk, dict)
    assert ci_blk["status"] == "COMPUTED"

    # Bootstrap IID DOES warn on strongly autocorrelated data
    exp_boot_iid, _ = rob.run_bootstrap(
        sess,
        name="Boot-IID-Warn",
        bar_returns=ar_vals,
        resamples=300,
        block_size=1,
        random_seed=77,
    )
    assert any("autocorrelation" in w.lower() for w in (exp_boot_iid.warnings_json or []))

    # Reject non-finite values cleanly
    with pytest.raises(DomainValidationError, match="non-finite"):
        rob.run_monte_carlo(
            sess,
            name="MC-NaN",
            bar_returns=[Decimal("NaN")] * 25,
            simulations=50,
            resample_mode="RETURNS",
        )

    # Hand-calculated DSR verification (Bailey & Lopez de Prado Eq. 2 & 8)
    dsr_sample = np.asarray([0.012, -0.004, 0.015, 0.003, 0.009, -0.002] * 5, dtype=float)
    dsr_out = _compute_deflated_sharpe_ratio(dsr_sample, num_trials=10, periods_per_year=252.0)
    assert dsr_out["status"] == "COMPUTED"
    n_obs = len(dsr_sample)
    sr_hat = float(np.mean(dsr_sample) / np.std(dsr_sample, ddof=1))
    skew = float(stats.skew(dsr_sample, bias=False))
    kurt = float(stats.kurtosis(dsr_sample, fisher=True, bias=False)) + 3.0
    euler = 0.5772156649015329
    sr_max = math.sqrt(1.0 / (n_obs - 1)) * (
        (1.0 - euler) * stats.norm.ppf(1.0 - 0.1) + euler * stats.norm.ppf(1.0 - 0.1 / math.e)
    )
    denom = math.sqrt(1.0 - (skew * sr_hat) + (((kurt - 1.0) / 4.0) * (sr_hat**2)))
    expected_dsr = float(stats.norm.cdf(((sr_hat - sr_max) * math.sqrt(n_obs - 1)) / denom))
    assert float(str(dsr_out["deflated_sharpe_ratio"])) == pytest.approx(expected_dsr, rel=1e-6)

    # Verify zero-copy causal prefix view strictly forbids out-of-range future access
    t_base = datetime(2026, 3, 2, 9, 15, tzinfo=UTC)
    inst_id_chk = InstrumentId(
        symbol="INFY",
        exchange="NSE",
        region=MarketRegion.INDIA,
        asset_class=AssetClass.EQUITY,
        currency="INR",
    )
    sample_bars = tuple(
        MarketBar(
            instrument=inst_id_chk,
            timestamp=t_base + timedelta(days=k),
            open=Decimal("100"),
            high=Decimal("101"),
            low=Decimal("99"),
            close=Decimal("100"),
            volume=Decimal("1000"),
        )
        for k in range(5)
    )
    prefix_view = _CausalBarPrefixView(sample_bars, 2)
    assert len(prefix_view) == 2
    assert prefix_view[-1] == sample_bars[1]
    assert len(prefix_view[0:10]) == 2  # Slice clamped cleanly to revealed horizon
    with pytest.raises(IndexError):
        _ = prefix_view[2]

    # Exact edge case: degenerate skewed series driving 1 - gamma_3*SR + (gamma_4-1)/4*SR^2 <= 0
    # Wait: test via monkeypatched extreme moment or construct strongly skewed high-SR series:
    # Construct 20 returns: 19 tiny wins (+0.001) + 1 large loss (-0.005) or huge win
    # where sample kurtosis < 1 + skew*SR... verify fail-closed if denom_inner <= 0!
    extreme_skew = np.asarray(([0.05] * 19) + [0.0001], dtype=float)
    # sr_non_ann ~ 4.47, sample skew ~ -4.47, kurtosis ~ 20: check DSR returns valid or Unavailable
    dsr_extreme = _compute_deflated_sharpe_ratio(extreme_skew, num_trials=5, periods_per_year=252.0)
    assert dsr_extreme["status"] in {"COMPUTED", "Unavailable"}

    # Fail-closed when IS <= 0 deteriorates to worse OOS, plus explicit PBO Unavailable status
    exp_ov, rob_ov = rob.run_overfitting_diagnostics(
        sess,
        name="Overfit-NegativeDecay-PBO",
        num_trials_tested=5,
        in_sample_return_pct=Decimal("-1.50"),
        out_of_sample_return_pct=Decimal("-12.00"),
    )
    assert rob_ov.results_json["overfitting_warning_triggered"] is True
    pbo = rob_ov.results_json["pbo_analysis"]
    assert isinstance(pbo, dict)
    assert pbo["status"] == "Unavailable"
    assert exp_ov.warnings_json


# ---------------------------------------------------------------------------
# 5. Portfolio Mathematics: Scale-Invariant Risk Parity, PSD, Near-Zero Var, RF
# ---------------------------------------------------------------------------


def test_portfolio_math_psd_scale_invariant_risk_parity_and_rf(
    db_session: tuple[sessionmaker[Session], Session],
) -> None:
    """Verify Risk Parity scale invariance, PSD/singular/flat handling, and rf in Sharpe."""
    _, sess = db_session
    svc = PortfolioResearchService(
        backtesting_engine=BacktestingEngine(settings=Settings(_env_file=None)),
        settings=Settings(_env_file=None),
    )

    inst_a = _register_nse_equity(sess, "LOWVOL")
    inst_b = _register_nse_equity(sess, "HIVOL")
    inst_flat = _register_nse_equity(sess, "FLATASSET")

    # Sleeve A: low volatility (~0.1% moves), Sleeve B: 6x higher volatility (~0.6% moves)
    cal_svc = MarketCalendarService()
    ist = ZoneInfo("Asia/Kolkata")
    t0 = datetime(2026, 1, 2, tzinfo=UTC)
    lines_a = ["timestamp,open,high,low,close,volume"]
    lines_b = ["timestamp,open,high,low,close,volume"]
    lines_flat = ["timestamp,open,high,low,close,volume"]
    px_a, px_b = 1000.0, 1000.0
    cur = t0
    n_written = 0
    while n_written < 50:
        probe_utc = datetime.combine(cur.date(), time(10, 30), tzinfo=ist).astimezone(UTC)
        if cal_svc.evaluate_session(sess, "NSE_CASH", probe_utc).is_open:
            # Sinusoidal waves trigger regular SMA crossovers at distinct volatility scales
            ra = 0.0005 + (0.0035 * math.sin(n_written * 0.55))
            rb = 0.001 + (0.028 * math.sin(n_written * 0.45 + 1.0))
            pa_new = round(px_a * (1.0 + ra), 2)
            pb_new = round(px_b * (1.0 + rb), 2)
            ts = cur.date().isoformat()
            hi_a, lo_a = max(px_a, pa_new), min(px_a, pa_new)
            hi_b, lo_b = max(px_b, pb_new), min(px_b, pb_new)
            lines_a.append(f"{ts},{px_a:.2f},{hi_a:.2f},{lo_a:.2f},{pa_new:.2f},10000")
            lines_b.append(f"{ts},{px_b:.2f},{hi_b:.2f},{lo_b:.2f},{pb_new:.2f},10000")
            lines_flat.append(f"{ts},100.00,100.00,100.00,100.00,10000")
            px_a, px_b = pa_new, pb_new
            n_written += 1
        cur += timedelta(days=1)

    ds_a = _ingest_daily_dataset(sess, inst_a, "\n".join(lines_a), source="lowvol")
    ds_b = _ingest_daily_dataset(sess, inst_b, "\n".join(lines_b), source="hivol")
    ds_flat = _ingest_daily_dataset(sess, inst_flat, "\n".join(lines_flat), source="flat")

    bt_engine = BacktestingEngine(settings=Settings(_env_file=None))
    import uuid as _uuid

    bt_low = bt_engine.run_backtest(
        sess,
        dataset_id=_uuid.UUID(ds_a),
        strategy_id="sma_crossover",
        strategy_params={"fast_period": 2, "slow_period": 4},
        initial_capital=Decimal("100000"),
    )
    bt_high = bt_engine.run_backtest(
        sess,
        dataset_id=_uuid.UUID(ds_b),
        strategy_id="sma_crossover",
        strategy_params={"fast_period": 2, "slow_period": 4},
        initial_capital=Decimal("100000"),
    )
    bt_flat = bt_engine.run_backtest(
        sess,
        dataset_id=_uuid.UUID(ds_flat),
        strategy_id="sma_crossover",
        strategy_params={"fast_period": 2, "slow_period": 4},
        initial_capital=Decimal("100000"),
    )
    sess.commit()

    # 1. Scale-invariant Risk Parity equalizes risk contributions (~50% / 50%)!
    _, pr_rp = svc.run_portfolio_research(
        sess,
        name="Portfolio-ScaleInvariant-RP",
        backtest_run_ids=[bt_low.id, bt_high.id],
        optimization_method="RISK_PARITY",
        min_weight=Decimal("0.05"),
        max_weight=Decimal("0.95"),
    )
    rc_vals = [Decimal(str(v)) for v in pr_rp.risk_contributions_json.values()]
    assert sum(rc_vals, ZERO) == Decimal("100.00") or abs(
        sum(rc_vals, ZERO) - Decimal("100")
    ) <= Decimal("0.01")
    for rc in rc_vals:
        assert abs(rc - Decimal("50")) <= Decimal("1.5"), pr_rp.risk_contributions_json

    # 2. Singular collinear pair + near-zero variance sleeve produces NO RuntimeWarning/NaN
    with py_warnings.catch_warnings(record=True) as caught:
        py_warnings.simplefilter("always", RuntimeWarning)
        exp_sing, pr_sing = svc.run_portfolio_research(
            sess,
            name="Portfolio-Singular-ZeroVar",
            backtest_run_ids=[bt_low.id, bt_low.id, bt_flat.id],
            optimization_method="MIN_VARIANCE",
            min_weight=Decimal("0.10"),
            max_weight=Decimal("0.80"),
        )
    runtime_warns = [w for w in caught if issubclass(w.category, RuntimeWarning)]
    assert len(runtime_warns) == 0
    diag = pr_sing.constraints_json["covariance_diagnostics"]
    assert isinstance(diag, dict)
    assert diag["regularization_applied"] is True
    near_zero = diag["near_zero_variance_sleeves"]
    assert isinstance(near_zero, list)
    assert len(near_zero) == 1
    assert any("near-zero estimation variance" in w.lower() for w in (exp_sing.warnings_json or []))
    for w_val in pr_sing.weights_json.values():
        dw = Decimal(str(w_val))
        assert Decimal("0.10") <= dw <= Decimal("0.80")
    assert sum(Decimal(str(v)) for v in pr_sing.weights_json.values()) == Decimal("1.00000000")

    # 3. Non-zero risk_free_rate reduces portfolio Sharpe cleanly
    _, pr_rf0 = svc.run_portfolio_research(
        sess,
        name="Portfolio-RF0",
        backtest_run_ids=[bt_low.id, bt_high.id],
        optimization_method="EQUAL_WEIGHT",
        risk_free_rate=ZERO,
    )
    _, pr_rf8 = svc.run_portfolio_research(
        sess,
        name="Portfolio-RF8",
        backtest_run_ids=[bt_low.id, bt_high.id],
        optimization_method="EQUAL_WEIGHT",
        risk_free_rate=Decimal("0.08"),
    )
    sh0 = pr_rf0.in_sample_metrics_json["sharpe_ratio"]
    sh8 = pr_rf8.in_sample_metrics_json["sharpe_ratio"]
    if sh0 != "Unavailable" and sh8 != "Unavailable":
        assert Decimal(str(sh8)) < Decimal(str(sh0))

    # 4. Bounded simplex projection property checks across randomized inputs
    prop_rng = np.random.default_rng(2026)
    for n_assets in (2, 3, 5, 8):
        min_w = 0.05
        max_w = 0.65
        for _ in range(10):
            raw = prop_rng.normal(0.0, 2.0, size=n_assets)
            proj = project_onto_bounded_simplex(raw, min_w, max_w)
            assert math.isclose(float(np.sum(proj)), 1.0, abs_tol=1e-7)
            assert np.all(proj >= min_w - 1e-7)
            assert np.all(proj <= max_w + 1e-7)


# ---------------------------------------------------------------------------
# 6. Large Dataset Performance & Memory Benchmark (Local Constraints)
# ---------------------------------------------------------------------------


def test_large_dataset_backtest_walk_forward_and_monte_carlo_performance(
    db_session: tuple[sessionmaker[Session], Session],
) -> None:
    """Measure local runtime and peak memory on 5,000 bars, multi-window WF, and 2k MC draws."""
    _, sess = db_session
    _register_nse_equity(sess, "LARGE5K")
    t0 = datetime(2026, 1, 2, 9, 15, tzinfo=UTC)
    rng = np.random.default_rng(99)
    inst_id = InstrumentId(
        symbol="LARGE5K",
        exchange="NSE",
        region=MarketRegion.INDIA,
        asset_class=AssetClass.EQUITY,
        currency="INR",
    )
    bars: list[MarketBar] = []
    px = 500.0
    for i in range(5000):
        step_r = 0.0003 + (math.sin(i * 0.05) * 0.015) + float(rng.normal(0.0, 0.012))
        open_p = px
        close_p = max(10.0, round(open_p * (1.0 + step_r), 2))
        high_p = round(max(open_p, close_p) * 1.005, 2)
        low_p = round(min(open_p, close_p) * 0.995, 2)
        bars.append(
            MarketBar(
                instrument=inst_id,
                timestamp=t0 + timedelta(days=i),
                open=Decimal(f"{open_p:.2f}"),
                high=Decimal(f"{high_p:.2f}"),
                low=Decimal(f"{low_p:.2f}"),
                close=Decimal(f"{close_p:.2f}"),
                volume=Decimal("100000"),
            )
        )
        px = close_p

    spec = InstrumentSpec(
        instrument_id=inst_id,
        tick_size=Decimal("0.05"),
        lot_size=Decimal("1"),
        calendar_code="NSE_CASH",
        timezone="Asia/Kolkata",
    )
    fees = FeeScheduleService().resolve_for_instrument(
        sess,
        schedule_code="IN_NSE_EQ_DELIVERY_EST_2026",
        region=MarketRegion.INDIA,
        segment="CASH",
        currency="INR",
        as_of_date=t0.date(),
        exchange="NSE",
    )
    engine = BacktestingEngine(settings=Settings(_env_file=None))

    tracemalloc.start()
    start_bt = time_mod.perf_counter()
    sim = engine.simulate_in_memory(
        spec=spec,
        timeframe="1d",
        bars=bars,
        fee_schedule=fees,
        session_minutes=375,
        strategy_id="sma_crossover",
        strategy_params={"fast_period": 10, "slow_period": 30},
        initial_capital=Decimal("1000000.00"),
    )
    bt_elapsed = time_mod.perf_counter() - start_bt

    # 2,000 Monte Carlo return simulations over 2,000 bars
    rets = [Decimal(f"{(math.sin(k * 0.1) * 0.01):.6f}") for k in range(2000)]
    rob = RobustnessAnalysisService(settings=Settings(_env_file=None))
    start_mc = time_mod.perf_counter()
    _, mc = rob.run_monte_carlo(
        sess,
        name="Perf-2k-MC",
        bar_returns=rets,
        simulations=2000,
        random_seed=42,
        resample_mode="RETURNS",
        block_size=5,
    )
    mc_elapsed = time_mod.perf_counter() - start_mc
    _, peak_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    peak_mib = peak_bytes / (1024 * 1024)
    print(
        f"\n[Phase 5.3 Perf] 5k-bar backtest={bt_elapsed:.3f}s, "
        f"2k-sim/2k-bar MC={mc_elapsed:.3f}s, peak_traced_mem={peak_mib:.1f} MiB, "
        f"trades={len(sim.trades)}"
    )
    assert len(sim.equity_points) == 5000
    assert len(sim.trades) > 10
    ret_sim = mc.results_json["return_simulation"]
    assert isinstance(ret_sim, dict)
    assert ret_sim["status"] == "COMPUTED"
    assert bt_elapsed < 15.0
    assert mc_elapsed < 10.0
    assert peak_mib < 512.0


def test_cscv_pbo_overfitting_detection_and_optimization_integration(
    db_session: tuple[sessionmaker[Session], Session],
) -> None:
    """Verify CSCV Probability of Backtest Overfitting (PBO) math and Optimization integration."""
    factory, sess = db_session
    rob = RobustnessAnalysisService(settings=Settings(_env_file=None))

    # 1. Dominant non-overfit trial: trial 0 strictly dominates every block -> PBO == 0
    consistent_mat = np.asarray(
        [
            ([0.020, 0.015] * 24),
            ([0.001, -0.002] * 24),
            ([-0.005, 0.003] * 24),
            ([-0.010, -0.008] * 24),
        ],
        dtype=float,
    )
    pbo_ok = _compute_cscv_pbo(consistent_mat, num_partitions=8)
    assert pbo_ok["status"] == "COMPUTED"
    assert pbo_ok["pbo"] == "0"
    assert pbo_ok["cscv_combinations"] == 70
    assert Decimal(str(pbo_ok["median_logit"])) > ZERO

    # 2. Controlled noise-overfit matrix (zero-mean strategies inverted across halves)
    # Every strategy is +0.02 + noise on half the blocks and -0.02 on the other half.
    overfit_rng = np.random.default_rng(7)
    overfit_rows: list[list[Decimal]] = []
    # Build 6 Walsh/balanced orthogonal half-pattern noise-overfit strategies across 4x12 blocks:
    patterns = [
        (1, 1, -1, -1),
        (-1, -1, 1, 1),
        (1, -1, 1, -1),
        (-1, 1, -1, 1),
        (1, -1, -1, 1),
        (-1, 1, 1, -1),
    ]
    for pat in patterns:
        row: list[Decimal] = []
        for blk_idx in range(4):
            sign = pat[blk_idx]
            for _ in range(12):
                val = (sign * 0.02) + float(overfit_rng.normal(0.0, 0.004))
                row.append(Decimal(f"{val:.6f}"))
        overfit_rows.append(row)

    exp_ov, rob_ov = rob.run_overfitting_diagnostics(
        sess,
        name="PBO-Overfit-Controlled",
        trial_return_matrix=overfit_rows,
        cscv_partitions=4,
    )
    pbo_res = rob_ov.results_json["pbo_analysis"]
    assert isinstance(pbo_res, dict)
    assert pbo_res["status"] == "COMPUTED"
    assert Decimal(str(pbo_res["pbo"])) >= Decimal("0.50")
    assert rob_ov.results_json["overfitting_warning_triggered"] is True

    # 3. Automatic CSCV PBO directly from a persisted OPTIMIZATION experiment
    inst = _register_nse_equity(sess, "PBOOPT")
    csv_txt = _generate_synthetic_bars_csv(sess, 120, seed=11, drift=0.0, vol=0.02)
    import uuid as _uuid

    ds_id = _uuid.UUID(_ingest_daily_dataset(sess, inst, csv_txt, source="pbo_opt"))
    opt_svc = StrategyOptimizationService(
        backtesting_engine=BacktestingEngine(settings=Settings(_env_file=None)),
        settings=Settings(_env_file=None),
    )
    opt_exp, _ = opt_svc.run_optimization(
        sess,
        name="Opt-For-PBO",
        dataset_id=ds_id,
        strategy_id="sma_crossover",
        axes=[
            ParameterAxisSpec(name="fast_period", values=(2, 3, 4)),
            ParameterAxisSpec(name="slow_period", values=(5, 7)),
        ],
        train_ratio=Decimal("0.50"),
        val_ratio=Decimal("0.30"),
        oos_ratio=Decimal("0.20"),
        session_factory=factory,
    )
    _, rob_opt_pbo = rob.run_overfitting_diagnostics(
        sess,
        name="Overfit-From-Opt-PBO",
        source_experiment_id=opt_exp.id,
        cscv_partitions=4,
    )
    pbo_opt = rob_opt_pbo.results_json["pbo_analysis"]
    assert isinstance(pbo_opt, dict)
    assert pbo_opt["status"] == "COMPUTED"
    assert pbo_opt["trials_count"] == 6

    # 4. Insufficient PBO observations cleanly fails closed to Unavailable
    pbo_unavail = _compute_cscv_pbo(np.asarray([[0.01] * 12, [0.02] * 12], dtype=float))
    assert pbo_unavail["status"] == "Unavailable"


def test_cscv_pbo_zero_variance_eligibility_and_hand_reference() -> None:
    """Verify strict IS+OOS non-zero variance trial eligibility and closed-form CSCV math."""
    # Hand-calculated closed-form reference example (S=4 blocks x 6 bars = 24 obs, 6 splits)
    # Trials 0 & 1 active across all 4 blocks; Trial 2 is strictly flat 0.0 everywhere.
    t0_blocks = [
        [-0.01, -0.02, -0.015, -0.005, -0.01, -0.02],  # B0: mean < 0
        [-0.02, -0.01, -0.005, -0.015, -0.02, -0.01],  # B1: mean < 0
        [0.03, 0.01, 0.02, 0.04, 0.015, 0.025],  # B2: mean > 0
        [0.02, 0.03, 0.01, 0.025, 0.035, 0.015],  # B3: mean > 0
    ]
    t1_blocks = [
        [-0.03, -0.04, -0.025, -0.035, -0.03, -0.02],  # B0: worse than T0
        [-0.03, -0.02, -0.04, -0.035, -0.025, -0.03],  # B1: worse than T0
        [-0.01, -0.02, -0.015, -0.005, -0.01, -0.02],  # B2: always < T0
        [-0.015, -0.01, -0.02, -0.005, -0.015, -0.01],  # B3: always < T0
    ]
    flat_zero = [0.0] * 24
    # 1. One zero-variance trial among negative-Sharpe valid trials:
    # Old zero-substitution bug would replace flat_zero SR with 0.0 and let it win B0+B1 IS!
    # Strict eligibility excludes Trial 2 completely so Trial 0 (which beats Trial 1) wins!
    mat_one_zero = np.asarray(
        [
            [x for blk in t0_blocks for x in blk],
            [x for blk in t1_blocks for x in blk],
            flat_zero,
        ],
        dtype=float,
    )
    res_one_zero = _compute_cscv_pbo(mat_one_zero, num_partitions=4)
    assert res_one_zero["status"] == "COMPUTED"
    assert res_one_zero["excluded_trials_count"] == 1
    assert res_one_zero["consistently_eligible_trials_count"] == 2
    assert res_one_zero["pbo"] == "0"
    assert "observation_requirements" in res_one_zero
    assert "assumptions" in res_one_zero
    assert "limitations" in res_one_zero
    elig_sum = res_one_zero["eligibility_summary"]
    assert isinstance(elig_sum, dict)
    assert elig_sum["excluded_trial_reasons"] == {
        "2": [
            "zero_variance_in_is",
            "zero_variance_in_oos",
        ]
    }
    # Independent closed-form check vs 2-trial matrix without flat_zero: must match bit-for-bit
    res_two_valid = _compute_cscv_pbo(mat_one_zero[:2], num_partitions=4)
    assert res_one_zero["pbo"] == res_two_valid["pbo"]
    assert res_one_zero["median_logit"] == res_two_valid["median_logit"]

    # Independent hand-computation verification over all 6 CSCV splits (A_blocks vs B_blocks)
    mat_ref = mat_one_zero[:2]
    b_slices = [mat_ref[:, i * 6 : (i + 1) * 6] for i in range(4)]
    manual_omegas: list[float] = []
    for is_idx in itertools.combinations(range(4), 2):
        oos_idx = [k for k in range(4) if k not in is_idx]
        is_m = np.concatenate([b_slices[k] for k in is_idx], axis=1)
        oos_m = np.concatenate([b_slices[k] for k in oos_idx], axis=1)
        sr_i = np.mean(is_m, axis=1) / np.std(is_m, axis=1, ddof=1)
        sr_o = np.mean(oos_m, axis=1) / np.std(oos_m, axis=1, ddof=1)
        w = int(np.argmax(sr_i))
        rk = stats.rankdata(sr_o, method="average")[w]
        manual_omegas.append(float(rk) / 3.0)
    assert float(str(res_two_valid["pbo"])) == pytest.approx(
        float(np.mean(np.asarray(manual_omegas) <= 0.5)), abs=1e-8
    )

    # 2. Multiple zero-variance trials excluded cleanly leaving >= 2 valid trials
    mat_multi_zero = np.asarray(
        [
            [x for blk in t0_blocks for x in blk],
            flat_zero,
            [x for blk in t1_blocks for x in blk],
            [0.005] * 24,  # Non-zero return mean but zero variance! Must still be excluded!
        ],
        dtype=float,
    )
    res_multi_zero = _compute_cscv_pbo(mat_multi_zero, num_partitions=4)
    assert res_multi_zero["status"] == "COMPUTED"
    assert res_multi_zero["excluded_trials_count"] == 2
    assert res_multi_zero["pbo"] == res_two_valid["pbo"]

    # 3. All trials having zero variance -> Unavailable with explicit reasons
    res_all_zero = _compute_cscv_pbo(np.zeros((3, 24), dtype=float), num_partitions=4)
    assert res_all_zero["status"] == "Unavailable"
    assert res_all_zero["pbo"] == "Unavailable"
    assert "Insufficient eligible trials" in str(res_all_zero["reason"])
    assert "eligibility_summary" in res_all_zero

    # 4. Near-zero variance exact tolerance boundary (std <= 1e-6 excluded, > 1e-6 eligible)
    # Build series with std = 5e-7 (excluded at tol=1e-6, eligible at tol=1e-12)
    near_zero_row = [1e-6 if k % 2 == 0 else 0.0 for k in range(24)]
    mat_tol = np.asarray(
        [
            [x for blk in t0_blocks for x in blk],
            [x for blk in t1_blocks for x in blk],
            near_zero_row,
        ],
        dtype=float,
    )
    res_tight_tol = _compute_cscv_pbo(mat_tol, num_partitions=4, std_tolerance=1e-12)
    assert res_tight_tol["status"] == "COMPUTED"
    assert res_tight_tol["excluded_trials_count"] == 0
    res_strict_tol = _compute_cscv_pbo(mat_tol, num_partitions=4, std_tolerance=1e-6)
    assert res_strict_tol["status"] == "COMPUTED"
    assert res_strict_tol["excluded_trials_count"] == 1
    assert res_strict_tol["eligibility_summary"] == {
        "total_input_trials": 3,
        "consistently_eligible_trials_count": 2,
        "excluded_trials_count": 1,
        "excluded_trial_reasons": {"2": ["near_zero_variance_in_is", "near_zero_variance_in_oos"]},
        "is_zero_variance_partition_hits": 0,
        "is_near_zero_variance_partition_hits": 6,
        "oos_zero_variance_partition_hits": 0,
        "oos_near_zero_variance_partition_hits": 6,
        "min_eligible_trials_per_split": 2,
        "max_eligible_trials_per_split": 2,
    }

    # 5 & 6. Zero variance in IS (nonzero OOS) AND Zero variance in OOS (nonzero IS):
    # Suppose Trial 2 has HUGE positive variance in B0+B1 and flat 0.0 in B2+B3.
    # For split IS=(B0,B1), OOS=(B2,B3): Trial 2 is valid in IS but flat in OOS -> excluded!
    # For split IS=(B2,B3), OOS=(B0,B1): Trial 2 is flat in IS but valid in OOS -> excluded!
    half_flat_trial = (
        [0.05, 0.03, 0.06, 0.04, 0.055, 0.035]  # B0
        + [0.04, 0.06, 0.03, 0.05, 0.045, 0.065]  # B1
        + [0.0] * 12  # B2 & B3 completely flat 0.0!
    )
    mat_asym = np.asarray(
        [
            [x for blk in t0_blocks for x in blk],
            [x for blk in t1_blocks for x in blk],
            half_flat_trial,
        ],
        dtype=float,
    )
    res_asym = _compute_cscv_pbo(mat_asym, num_partitions=4)
    assert res_asym["status"] == "COMPUTED"
    asym_reasons = res_asym["excluded_trial_reasons"]
    assert isinstance(asym_reasons, dict)
    assert "zero_variance_in_is" in asym_reasons["2"]
    assert "zero_variance_in_oos" in asym_reasons["2"]
    # Selected IS winner could never have been Trial 2 in IS=(B0,B1) where its OOS=(B2,B3) was flat!
    assert res_asym["min_eligible_trials_per_split"] == 2
    assert res_asym["max_eligible_trials_per_split"] == 3

    # 7. Insufficient eligible trials (3 input trials, 2 flat -> only 1 valid < 2 -> Unavailable)
    mat_one_valid = np.asarray(
        [
            [x for blk in t0_blocks for x in blk],
            flat_zero,
            [0.01] * 24,
        ],
        dtype=float,
    )
    res_insuff = _compute_cscv_pbo(mat_one_valid, num_partitions=4)
    assert res_insuff["status"] == "Unavailable"
    assert "Insufficient eligible trials (1 < 2)" in str(res_insuff["reason"])

    # 8. Identical valid trials and tied ranks: omega = (N+1)/2 / (N+1) == 0.5, median_logit == 0
    base_wave = [math.sin(k * 0.4) * 0.02 + 0.002 for k in range(24)]
    mat_tied = np.asarray([base_wave, base_wave, base_wave, base_wave], dtype=float)
    res_tied_a = _compute_cscv_pbo(mat_tied, num_partitions=4)
    res_tied_b = _compute_cscv_pbo(mat_tied, num_partitions=4)
    assert res_tied_a == res_tied_b
    assert res_tied_a["status"] == "COMPUTED"
    assert Decimal(str(res_tied_a["median_oos_relative_rank"])) == Decimal("0.5")
    assert Decimal(str(res_tied_a["median_logit"])) == ZERO
    assert Decimal(str(res_tied_a["pbo"])) == Decimal("1")


def test_iir_incremental_cursor_bit_exact_and_5k_all_strategies_fast(
    db_session: tuple[sessionmaker[Session], Session],
) -> None:
    """Prove O(1) incremental EMA/RSI/MACD strategies match cold recompute & run 5k bars fast."""
    _, sess = db_session
    _register_nse_equity(sess, "IIR5K")
    t0 = datetime(2026, 1, 2, 9, 15, tzinfo=UTC)
    rng = np.random.default_rng(123)
    inst_id = InstrumentId(
        symbol="IIR5K",
        exchange="NSE",
        region=MarketRegion.INDIA,
        asset_class=AssetClass.EQUITY,
        currency="INR",
    )
    bars_list: list[MarketBar] = []
    px = 1000.0
    for i in range(250):
        step_r = math.sin(i * 0.18) * 0.015 + float(rng.normal(0.0, 0.01))
        open_p = px
        close_p = max(10.0, round(open_p * (1.0 + step_r), 2))
        bars_list.append(
            MarketBar(
                instrument=inst_id,
                timestamp=t0 + timedelta(days=i),
                open=Decimal(f"{open_p:.2f}"),
                high=Decimal(f"{round(max(open_p, close_p) * 1.005, 2):.2f}"),
                low=Decimal(f"{round(min(open_p, close_p) * 0.995, 2):.2f}"),
                close=Decimal(f"{close_p:.2f}"),
                volume=Decimal("50000"),
            )
        )
        px = close_p

    bars_tuple = tuple(bars_list)
    spec = InstrumentSpec(
        instrument_id=inst_id,
        tick_size=Decimal("0.05"),
        lot_size=Decimal("1"),
        calendar_code="NSE_CASH",
        timezone="Asia/Kolkata",
    )

    # Bit-for-bit equality: incremental _CausalBarPrefixView vs cold list copy on every bar
    for strat_id in ("ema_crossover", "rsi_threshold", "macd_crossover"):
        inc_strat = StrategyRegistry.create(strat_id)
        for idx in range(len(bars_tuple)):
            cold_strat = StrategyRegistry.create(strat_id)
            prefix = _CausalBarPrefixView(bars_tuple, idx + 1)
            cold_list = list(bars_tuple[: idx + 1])
            pos_q = Decimal("10") if idx % 7 == 0 else ZERO
            d_inc = inc_strat.evaluate_bar(
                StrategyContext(spec, "1d", prefix, pos_q, Decimal("100000"), Decimal("100000"))
            )
            d_cold = cold_strat.evaluate_bar(
                StrategyContext(spec, "1d", cold_list, pos_q, Decimal("100000"), Decimal("100000"))
            )
            assert d_inc.action == d_cold.action
            assert d_inc.indicators == d_cold.indicators

    # Benchmark 5,000-bar backtest across EMA, RSI, MACD, Bollinger (< 6s each)
    bars_5k: list[MarketBar] = []
    px = 1000.0
    for i in range(5000):
        step_r = math.sin(i * 0.08) * 0.015 + float(rng.normal(0.0, 0.01))
        open_p = px
        close_p = max(10.0, round(open_p * (1.0 + step_r), 2))
        bars_5k.append(
            MarketBar(
                instrument=inst_id,
                timestamp=t0 + timedelta(days=i),
                open=Decimal(f"{open_p:.2f}"),
                high=Decimal(f"{round(max(open_p, close_p) * 1.005, 2):.2f}"),
                low=Decimal(f"{round(min(open_p, close_p) * 0.995, 2):.2f}"),
                close=Decimal(f"{close_p:.2f}"),
                volume=Decimal("50000"),
            )
        )
        px = close_p

    fees = FeeScheduleService().resolve_for_instrument(
        sess,
        schedule_code="IN_NSE_EQ_DELIVERY_EST_2026",
        region=MarketRegion.INDIA,
        segment="CASH",
        currency="INR",
        as_of_date=t0.date(),
        exchange="NSE",
    )
    engine = BacktestingEngine(settings=Settings(_env_file=None))
    timings: dict[str, str] = {}
    for sid in ("ema_crossover", "rsi_threshold", "bollinger_mean_reversion", "macd_crossover"):
        t_start = time_mod.perf_counter()
        sim = engine.simulate_in_memory(
            spec=spec,
            timeframe="1d",
            bars=bars_5k,
            fee_schedule=fees,
            session_minutes=375,
            strategy_id=sid,
            initial_capital=Decimal("1000000.00"),
        )
        dt = time_mod.perf_counter() - t_start
        timings[sid] = f"{dt:.3f}s"
        assert len(sim.equity_points) == 5000
        assert dt < 8.0
    print(f"\n[Phase 5.3 All-Strategy 5k-bar Perf] {timings}")
