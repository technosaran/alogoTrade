"""Phase 5.1 regressions: durable jobs, OOS isolation, portfolio simplex, and comparisons."""

from collections.abc import Generator
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
import tempfile
import threading
import time as time_mod
from typing import Any, cast
from unittest.mock import patch
from zoneinfo import ZoneInfo

import numpy as np
import pytest
from scipy import optimize
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from backend.backtesting.engine import BacktestingEngine, BacktestRiskConfig, CorporateActionSpec
from backend.core.config import Settings
from backend.core.domain import AssetClass, MarketRegion
from backend.core.exceptions import ConflictError, DomainValidationError
from backend.execution.fees import FeeScheduleService
from backend.market_data.calendars import MarketCalendarService
from backend.market_data.datasets import HistoricalDatasetService
from backend.market_data.instruments import InstrumentService
from backend.research.comparison import MultiCriteriaComparisonService
from backend.research.job_runner import shutdown_research_workers
from backend.research.optimizer import ParameterAxisSpec, StrategyOptimizationService
from backend.research.portfolio_research import (
    PORTFOLIO_METHODS,
    PortfolioResearchService,
    PortfolioSleeveSpec,
    _normalize_weights_decimal,
)
from backend.research.robustness import RobustnessAnalysisService
from backend.research.walk_forward import WalkForwardService
from backend.storage.base import Base
from backend.storage.models.instruments import InstrumentModel
from backend.storage.models.phase5_research import ResearchExperimentModel


@pytest.fixture()
def file_db() -> Generator[tuple[sessionmaker[Session], Session], None, None]:
    """Isolated temp file SQLite DB supporting genuinely independent concurrent sessions."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        url = f"sqlite+pysqlite:///{Path(tmp_dir) / 'phase51_remediation.db'}"
        engine = create_engine(url, connect_args={"check_same_thread": False, "timeout": 15.0})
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


def _settings(max_jobs: int = 2) -> Settings:
    return Settings(
        _env_file=None,
        TRADING_MODE="paper",
        LIVE_TRADING_ENABLED=False,
        MAX_CONCURRENT_RESEARCH_JOBS=max_jobs,
    )


def _register_stock(session: Session, symbol: str) -> InstrumentModel:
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


def _make_synthetic_open_csv(
    session: Session,
    *,
    num_bars: int = 95,
    amplitude: Decimal = Decimal("4"),
    shift_phase: int = 0,
) -> str:
    """Create explicitly labeled synthetic open-session NSE_CASH OHLCV bars."""
    cal_svc = MarketCalendarService()
    ist = ZoneInfo("Asia/Kolkata")
    rows = ["timestamp,open,high,low,close,volume"]
    cur_date = datetime(2026, 1, 2, tzinfo=UTC).date()
    added = 0
    while added < num_bars:
        probe_utc = datetime.combine(cur_date, time(10, 30), tzinfo=ist).astimezone(UTC)
        if cal_svc.evaluate_session(session, "NSE_CASH", probe_utc).is_open:
            phase = (added + shift_phase) % 14
            wave = Decimal(str(phase if phase < 7 else 14 - phase)) * amplitude
            open_px = Decimal("100") + wave
            close_px = open_px + Decimal("1.25")
            high_px = max(open_px, close_px) + Decimal("2")
            low_px = min(open_px, close_px) - Decimal("2")
            rows.append(f"{cur_date.isoformat()},{open_px},{high_px},{low_px},{close_px},60000")
            added += 1
        cur_date += timedelta(days=1)
    return "\n".join(rows)


def test_durable_job_concurrent_cancellation_failure_persistence_and_recovery(
    file_db: tuple[sessionmaker[Session], Session],
) -> None:
    """Verify multi-session PENDING->RUNNING->CANCEL_REQUESTED->CANCELLED, FAILED & recovery."""
    factory, sess = file_db
    inst = _register_stock(sess, "RELIANCE")
    ds = HistoricalDatasetService().import_csv_dataset(
        sess,
        instrument_id=inst.id,
        timeframe="1d",
        csv_text=_make_synthetic_open_csv(sess, num_bars=80),
        source="synthetic_phase51_fixture",
        license_note="Synthetic Phase 5.1 job lifecycle fixture.",
    )
    sess.commit()

    engine = BacktestingEngine(settings=_settings())
    opt_svc = StrategyOptimizationService(backtesting_engine=engine, settings=_settings())

    # 1. Concurrent ASYNC cancellation across independent sessions
    first_trial_entered = threading.Event()
    proceed_signal = threading.Event()
    orig_sim = engine.simulate_in_memory

    def _slow_sim(*args: Any, **kwargs: Any) -> Any:
        first_trial_entered.set()
        proceed_signal.wait(timeout=0.05)
        return orig_sim(*args, **kwargs)

    with patch.object(engine, "simulate_in_memory", side_effect=_slow_sim):
        pending_exp, _ = opt_svc.run_optimization(
            sess,
            name="Concurrent-Cancel-Job",
            dataset_id=ds.dataset.id,
            strategy_id="sma_crossover",
            axes=[
                ParameterAxisSpec(name="fast_period", min_value=2, max_value=12, step=1),
                ParameterAxisSpec(name="slow_period", values=(15, 20)),
            ],
            search_method="GRID",
            max_trials=30,
            execution_mode="ASYNC",
            session_factory=factory,
            idempotency_key="p51-async-cancel",
        )
        assert pending_exp.status in {"PENDING", "RUNNING"}

        # Wait until worker is actively inside trial loop
        assert first_trial_entered.wait(timeout=5.0)
        cancel_sess = factory()
        try:
            cancel_res = opt_svc.request_cancellation(
                cancel_sess,
                pending_exp.id,
                session_factory=factory,
            )
            assert cancel_res.cancel_requested is True
            assert cancel_res.status == "CANCEL_REQUESTED"
        finally:
            cancel_sess.close()
        proceed_signal.set()

        # Wait for worker to finish cleanly into CANCELLED
        deadline = time_mod.monotonic() + 10.0
        final_status = "RUNNING"
        while time_mod.monotonic() < deadline:
            chk = factory()
            try:
                row = chk.get(ResearchExperimentModel, pending_exp.id)
                assert row is not None
                final_status = row.status
                if final_status in {"CANCELLED", "COMPLETED", "FAILED"}:
                    prog = row.progress_completed
                    tot = row.progress_total
                    break
            finally:
                chk.close()
            time_mod.sleep(0.05)
        assert final_status == "CANCELLED"
        assert prog < tot

    # Retrying identical idempotency key returns cancelled run without re-executing
    replay_exp, replay_trials = opt_svc.run_optimization(
        sess,
        name="Concurrent-Cancel-Job",
        dataset_id=ds.dataset.id,
        strategy_id="sma_crossover",
        axes=[
            ParameterAxisSpec(name="fast_period", min_value=2, max_value=12, step=1),
            ParameterAxisSpec(name="slow_period", values=(15, 20)),
        ],
        search_method="GRID",
        max_trials=30,
        session_factory=factory,
        idempotency_key="p51-async-cancel",
    )
    assert replay_exp.id == pending_exp.id
    assert len(replay_trials) >= 1

    # Completed/Cancelled terminal jobs cannot be cancelled again (409 ConflictError)
    with pytest.raises(ConflictError, match="already terminal"):
        opt_svc.request_cancellation(sess, pending_exp.id, session_factory=factory)

    # 2. Durable FAILED status even when worker raises outside trial catch with sensitive text
    def _boom_cancel_check(*args: Any, **kwargs: Any) -> bool:
        raise RuntimeError(
            "Execution crash postgresql+psycopg://user:SuperSecretPass99@127.0.0.1:5432/db"
        )

    with (
        patch("backend.research.optimizer.is_experiment_cancelled", side_effect=_boom_cancel_check),
        pytest.raises(RuntimeError, match="Execution crash"),
    ):
        opt_svc.run_optimization(
            sess,
            name="Fail-Durable-Job",
            dataset_id=ds.dataset.id,
            strategy_id="sma_crossover",
            axes=[ParameterAxisSpec(name="fast_period", values=(2, 3))],
            search_method="GRID",
            max_trials=5,
            execution_mode="SYNC",
            session_factory=factory,
        )

    verify_sess = factory()
    try:
        failed_row = verify_sess.execute(
            select(ResearchExperimentModel).where(
                ResearchExperimentModel.name == "Fail-Durable-Job"
            )
        ).scalar_one()
        assert failed_row.status == "FAILED"
        assert failed_row.completed_at is not None
        assert failed_row.error_message is not None
        assert "SuperSecretPass99" not in failed_row.error_message
        assert "***" in failed_row.error_message
    finally:
        verify_sess.close()

    # 3. DB active-job concurrency guard & crash/restart recovery
    abandoned_sess = factory()
    try:
        abandoned = ResearchExperimentModel(
            experiment_type="OPTIMIZATION",
            name="Abandoned-Crash-Job",
            status="RUNNING",
            cancel_requested=False,
            progress_completed=1,
            progress_total=5,
            config_json={},
            assumptions_json={},
            warnings_json=[],
        )
        abandoned_sess.add(abandoned)
        abandoned_sess.commit()
        abandoned_id = abandoned.id
    finally:
        abandoned_sess.close()

    opt_bounded = StrategyOptimizationService(
        backtesting_engine=BacktestingEngine(settings=_settings(max_jobs=1)),
        settings=_settings(max_jobs=1),
    )
    with pytest.raises(ConflictError, match="Maximum concurrent research jobs"):
        opt_bounded.run_optimization(
            sess,
            name="Blocked-By-DB-Limit",
            dataset_id=ds.dataset.id,
            strategy_id="sma_crossover",
            axes=[ParameterAxisSpec(name="fast_period", values=(2, 3))],
            max_trials=4,
            session_factory=factory,
        )

    recovered = opt_bounded.recover_interrupted_experiments(sess, session_factory=factory)
    assert any(r.id == abandoned_id for r in recovered)
    chk2 = factory()
    try:
        rec_row = chk2.get(ResearchExperimentModel, abandoned_id)
        assert rec_row is not None
        assert rec_row.status == "FAILED"
    finally:
        chk2.close()


def test_walk_forward_oos_overlap_deduplication_and_step_sizes(
    file_db: tuple[sessionmaker[Session], Session],
) -> None:
    """Verify step < test deduplicates overlap cleanly vs step == test and step > test."""
    factory, sess = file_db
    inst = _register_stock(sess, "TCS")
    ds = HistoricalDatasetService().import_csv_dataset(
        sess,
        instrument_id=inst.id,
        timeframe="1d",
        csv_text=_make_synthetic_open_csv(sess, num_bars=95),
        source="synthetic_phase51_fixture",
        license_note="Synthetic Phase 5.1 walk-forward fixture.",
    )
    sess.commit()

    wf_svc = WalkForwardService(settings=_settings())

    # 1. step_bars < test_bars rejected when enforce_non_overlapping_oos=True
    with pytest.raises(DomainValidationError, match="overlapping OOS windows"):
        wf_svc.run_walk_forward(
            sess,
            name="WF-Strict-Reject-Overlap",
            dataset_id=ds.dataset.id,
            strategy_id="sma_crossover",
            train_bars=25,
            val_bars=12,
            test_bars=14,
            step_bars=7,
            enforce_non_overlapping_oos=True,
            session_factory=factory,
        )

    # 2. step_bars < test_bars (overlap deduplicated cleanly)
    exp_ov, _ = wf_svc.run_walk_forward(
        sess,
        name="WF-Step-LT-Test",
        dataset_id=ds.dataset.id,
        strategy_id="sma_crossover",
        window_mode="ROLLING",
        train_bars=25,
        val_bars=12,
        test_bars=14,
        step_bars=7,
        base_params={"fast_period": 2, "slow_period": 5},
        session_factory=factory,
    )
    sum_ov = cast(dict[str, Any], exp_ov.summary_json)
    assert sum_ov["step_vs_test_relationship"] == "OVERLAPPING_DEDUPLICATED"
    assert sum_ov["overlap_double_counting_prevented"] is True
    assert sum_ov["excluded_oos_overlap_bars"] > 0
    periods_ov = cast(list[dict[str, Any]], sum_ov["included_oos_periods"])
    # Ensure aggregate included periods are strictly monotonically disjoint in timestamp
    for idx in range(1, len(periods_ov)):
        assert periods_ov[idx]["oos_start"] > periods_ov[idx - 1]["oos_end"]

    # 3. step_bars == test_bars (contiguous, zero exclusions)
    exp_eq, _ = wf_svc.run_walk_forward(
        sess,
        name="WF-Step-EQ-Test",
        dataset_id=ds.dataset.id,
        strategy_id="sma_crossover",
        window_mode="EXPANDING",
        train_bars=25,
        val_bars=12,
        test_bars=12,
        step_bars=12,
        base_params={"fast_period": 2, "slow_period": 5},
        session_factory=factory,
    )
    sum_eq = cast(dict[str, Any], exp_eq.summary_json)
    assert sum_eq["step_vs_test_relationship"] == "CONTIGUOUS"
    assert sum_eq["excluded_oos_overlap_bars"] == 0
    assert sum_eq["excluded_oos_gap_bars"] == 0

    # 4. step_bars > test_bars (gapped, gaps reported explicitly)
    exp_gt, _ = wf_svc.run_walk_forward(
        sess,
        name="WF-Step-GT-Test",
        dataset_id=ds.dataset.id,
        strategy_id="sma_crossover",
        window_mode="ROLLING",
        train_bars=20,
        val_bars=10,
        test_bars=8,
        step_bars=15,
        base_params={"fast_period": 2, "slow_period": 5},
        session_factory=factory,
    )
    sum_gt = cast(dict[str, Any], exp_gt.summary_json)
    assert sum_gt["step_vs_test_relationship"] == "GAPPED"
    assert sum_gt["excluded_oos_overlap_bars"] == 0
    assert sum_gt["excluded_oos_gap_bars"] > 0


def test_portfolio_bounded_simplex_exact_bounds_and_fallbacks(
    file_db: tuple[sessionmaker[Session], Session],
) -> None:
    """Verify exact bounds and 1.00000000 sum across 2, 3, 10 sleeves, extreme vols, & fallbacks."""
    # Direct mathematical property tests on bounded-simplex normalizer
    cases: list[tuple[list[float], Decimal, Decimal]] = [
        ([0.001, 0.999], Decimal("0.40"), Decimal("0.60")),
        ([0.00001, 0.02, 0.98], Decimal("0.20"), Decimal("0.50")),
        (
            [1e-6, 1e-6, 100.0, 200.0, 0.5, 0.5, 0.5, 0.5, 0.5, 0.5],
            Decimal("0.05"),
            Decimal("0.20"),
        ),
    ]
    for raw_list, lo, hi in cases:
        labels = [f"S{i}" for i in range(len(raw_list))]
        f_w, dec_map = _normalize_weights_decimal(np.asarray(raw_list, dtype=float), labels, lo, hi)
        assert sum(Decimal(v) for v in dec_map.values()) == Decimal("1.00000000")
        assert abs(float(np.sum(f_w)) - 1.0) < 1e-7
        for val_str in dec_map.values():
            w = Decimal(val_str)
            assert lo <= w <= hi

    # Infeasible decimal bounds fail closed
    with pytest.raises(DomainValidationError, match="Infeasible"):
        _normalize_weights_decimal(
            np.asarray([0.3, 0.3, 0.4]), ["A", "B", "C"], Decimal("0.40"), Decimal("0.80")
        )

    # Full end-to-end 3-sleeve and 10-sleeve tests including SLSQP convergence failure fallback
    _, sess = file_db
    ds_svc = HistoricalDatasetService()
    sleeves_3: list[PortfolioSleeveSpec] = []
    for idx in range(3):
        inst = _register_stock(sess, f"PORT3_{idx}")
        imp = ds_svc.import_csv_dataset(
            sess,
            instrument_id=inst.id,
            timeframe="1d",
            csv_text=_make_synthetic_open_csv(
                sess,
                num_bars=70,
                amplitude=Decimal(str(1 + idx * 6)),
                shift_phase=idx * 2,
            ),
            source="synthetic_phase51_fixture",
            license_note="Synthetic portfolio multi-sleeve fixture.",
        )
        sleeves_3.append(
            PortfolioSleeveSpec(
                label=f"SL_{idx}",
                dataset_id=imp.dataset.id,
                strategy_id="sma_crossover",
                strategy_params={"fast_period": 2, "slow_period": 5},
            )
        )
    sess.commit()

    port_svc = PortfolioResearchService(settings=_settings())
    lo3, hi3 = Decimal("0.22"), Decimal("0.45")
    for method in PORTFOLIO_METHODS:
        _, pr = port_svc.run_portfolio_research(
            sess,
            name=f"Bounded-3-{method}",
            sleeves=sleeves_3,
            optimization_method=method,
            min_weight=lo3,
            max_weight=hi3,
        )
        assert sum(Decimal(v) for v in pr.weights_json.values()) == Decimal("1.00000000")
        for v_str in pr.weights_json.values():
            assert lo3 <= Decimal(v_str) <= hi3

    # Force SLSQP optimizer failure -> fallback MUST still obey strict bounds & sum == 1.00000000
    fake_fail = optimize.OptimizeResult(
        x=np.asarray([0.0, 0.0, 1.0]), success=False, message="forced fail"
    )
    with patch("backend.research.portfolio_research.optimize.minimize", return_value=fake_fail):
        for method in ("MIN_VARIANCE", "RISK_PARITY", "MAX_SHARPE"):
            _, pr_fb = port_svc.run_portfolio_research(
                sess,
                name=f"Fallback-{method}",
                sleeves=sleeves_3,
                optimization_method=method,
                min_weight=lo3,
                max_weight=hi3,
            )
            assert sum(Decimal(v) for v in pr_fb.weights_json.values()) == Decimal("1.00000000")
            for v_str in pr_fb.weights_json.values():
                assert lo3 <= Decimal(v_str) <= hi3
            assert any("did not" in w and "converge" in w for w in pr_fb.warnings_json)


def test_comparison_all_assumption_mismatches_and_missing_oos_handling(
    file_db: tuple[sessionmaker[Session], Session],
) -> None:
    """Verify assumption mismatches reject and missing OOS never boosts rank."""
    _, sess = file_db
    inst = _register_stock(sess, "INFY")
    ds = HistoricalDatasetService().import_csv_dataset(
        sess,
        instrument_id=inst.id,
        timeframe="1d",
        csv_text=_make_synthetic_open_csv(sess, num_bars=60),
        source="synthetic_phase51_fixture",
        license_note="Synthetic comparison fixture.",
    )
    sess.commit()

    bt_engine = BacktestingEngine(settings=_settings())
    base_run = bt_engine.run_backtest(
        sess,
        dataset_id=ds.dataset.id,
        strategy_id="sma_crossover",
        strategy_params={"fast_period": 2, "slow_period": 5},
        initial_capital=Decimal("100000"),
        slippage_bps=Decimal("5"),
        volume_impact_bps=Decimal("0"),
        max_participation_rate=Decimal("0.10"),
        risk_free_rate=Decimal("0"),
        gap_policy="REJECT_INCOMPLETE",
    )
    matched_run = bt_engine.run_backtest(
        sess,
        dataset_id=ds.dataset.id,
        strategy_id="ema_crossover",
        strategy_params={"fast_period": 2, "slow_period": 6},
        initial_capital=Decimal("100000"),
        slippage_bps=Decimal("5"),
        volume_impact_bps=Decimal("0"),
        max_participation_rate=Decimal("0.10"),
        risk_free_rate=Decimal("0"),
        gap_policy="REJECT_INCOMPLETE",
    )
    mismatch_variants = [
        (
            "slippage_bps",
            bt_engine.run_backtest(
                sess,
                dataset_id=ds.dataset.id,
                strategy_id="ema_crossover",
                strategy_params={"fast_period": 2, "slow_period": 6},
                initial_capital=Decimal("100000"),
                slippage_bps=Decimal("15"),
            ),
        ),
        (
            "volume_impact_bps",
            bt_engine.run_backtest(
                sess,
                dataset_id=ds.dataset.id,
                strategy_id="ema_crossover",
                strategy_params={"fast_period": 2, "slow_period": 6},
                initial_capital=Decimal("100000"),
                volume_impact_bps=Decimal("5"),
            ),
        ),
        (
            "max_participation_rate",
            bt_engine.run_backtest(
                sess,
                dataset_id=ds.dataset.id,
                strategy_id="ema_crossover",
                strategy_params={"fast_period": 2, "slow_period": 6},
                initial_capital=Decimal("100000"),
                max_participation_rate=Decimal("0.20"),
            ),
        ),
        (
            "risk_config",
            bt_engine.run_backtest(
                sess,
                dataset_id=ds.dataset.id,
                strategy_id="ema_crossover",
                strategy_params={"fast_period": 2, "slow_period": 6},
                initial_capital=Decimal("100000"),
                risk_config=BacktestRiskConfig(max_position_pct=Decimal("0.50")),
            ),
        ),
        (
            "risk_free_rate",
            bt_engine.run_backtest(
                sess,
                dataset_id=ds.dataset.id,
                strategy_id="ema_crossover",
                strategy_params={"fast_period": 2, "slow_period": 6},
                initial_capital=Decimal("100000"),
                risk_free_rate=Decimal("0.04"),
            ),
        ),
        (
            "corporate_actions",
            bt_engine.run_backtest(
                sess,
                dataset_id=ds.dataset.id,
                strategy_id="ema_crossover",
                strategy_params={"fast_period": 2, "slow_period": 6},
                initial_capital=Decimal("100000"),
                corporate_actions=[
                    CorporateActionSpec(
                        ex_date=date(2026, 2, 2),
                        action_type="SPLIT",
                        ratio=Decimal("2"),
                    )
                ],
            ),
        ),
    ]
    sess.commit()

    comp_svc = MultiCriteriaComparisonService()
    for expected_field, bad_run in mismatch_variants:
        with pytest.raises(DomainValidationError, match=expected_field):
            comp_svc.compare_runs(
                sess,
                name=f"Reject-{expected_field}",
                backtest_run_ids=[base_run.id, bad_run.id],
                require_matching_assumptions=True,
            )

    # Missing OOS return must not outrank valid positive OOS and receives 0 positive OOS points
    exp_comp, comp = comp_svc.compare_runs(
        sess,
        name="Missing-OOS-Fairness",
        backtest_run_ids=[base_run.id, matched_run.id],
        criteria_weights={
            "sharpe_ratio": Decimal("0.50"),
            "oos_return_pct": Decimal("0.50"),
        },
        optional_oos_metrics={
            str(base_run.id): {"oos_return_pct": Decimal("12.0")},
            # matched_run omits oos_return_pct -> Unavailable
        },
    )
    assumptions = cast(dict[str, Any], exp_comp.assumptions_json)
    assert assumptions["assumption_comparison_report"]["assumptions_matched"] is True
    r_by_id = {str(r["backtest_run_id"]): r for r in comp.ranking_json}
    assert r_by_id[str(matched_run.id)]["weight_coverage_pct"] == "50"
    assert r_by_id[str(matched_run.id)]["missing_weighted_criteria"] == ["oos_return_pct"]
    assert r_by_id[str(base_run.id)]["weight_coverage_pct"] == "100"
    # Confirm base_run keeps full weight coverage without suffering from peer's missing OOS
    assert Decimal(str(r_by_id[str(base_run.id)]["composite_score"])) >= Decimal("50.00")


def test_worker_shutdown_drain_and_block_monte_carlo(
    file_db: tuple[sessionmaker[Session], Session],
) -> None:
    """Verify graceful worker drain on shutdown and circular block Monte Carlo resampling."""
    factory, sess = file_db
    inst = _register_stock(sess, "WIPRO")
    ds = HistoricalDatasetService().import_csv_dataset(
        sess,
        instrument_id=inst.id,
        timeframe="1d",
        csv_text=_make_synthetic_open_csv(sess, num_bars=80),
        source="synthetic_phase51_fixture",
        license_note="Synthetic shutdown drain fixture.",
    )
    sess.commit()

    # 1. Block Monte Carlo determinism & validation
    rob = RobustnessAnalysisService(settings=_settings())
    pnls = [Decimal("110"), Decimal("-45"), Decimal("75"), Decimal("-20"), Decimal("60")] * 4
    rets = [Decimal("0.01"), Decimal("-0.006"), Decimal("0.009"), Decimal("0.002")] * 6
    exp_blk, res_blk = rob.run_monte_carlo(
        sess,
        name="MC-Circular-Block-4",
        trade_pnls=pnls,
        bar_returns=rets,
        simulations=80,
        block_size=4,
        random_seed=99,
    )
    assert res_blk.sufficient_sample is True
    assert res_blk.assumptions_json["block_size"] == 4
    assert "block" in str(res_blk.assumptions_json["resampling_method"]).lower()
    with pytest.raises(DomainValidationError, match="block_size"):
        rob.run_monte_carlo(
            sess,
            name="MC-Block-Too-Large",
            trade_pnls=pnls,
            simulations=50,
            block_size=25,
            resample_mode="TRADES",
        )
    sess.commit()

    # 2. Graceful worker shutdown drain cancels active worker & leaves zero orphaned jobs
    engine = BacktestingEngine(settings=_settings())
    opt_svc = StrategyOptimizationService(backtesting_engine=engine, settings=_settings())
    entered = threading.Event()
    orig_sim = engine.simulate_in_memory

    def _slow(*args: Any, **kwargs: Any) -> Any:
        entered.set()
        time_mod.sleep(0.03)
        return orig_sim(*args, **kwargs)

    with patch.object(engine, "simulate_in_memory", side_effect=_slow):
        async_exp, _ = opt_svc.run_optimization(
            sess,
            name="Shutdown-Drain-Job",
            dataset_id=ds.dataset.id,
            strategy_id="sma_crossover",
            axes=[
                ParameterAxisSpec(name="fast_period", min_value=2, max_value=14, step=1),
                ParameterAxisSpec(name="slow_period", values=(16, 20)),
            ],
            search_method="GRID",
            max_trials=30,
            execution_mode="ASYNC",
            session_factory=factory,
        )
        assert entered.wait(timeout=5.0)
        joined = shutdown_research_workers(factory=factory, timeout_seconds=5.0)
        assert joined >= 1

    chk = factory()
    try:
        final_row = chk.get(ResearchExperimentModel, async_exp.id)
        assert final_row is not None
        assert final_row.status in {"CANCELLED", "COMPLETED"}
    finally:
        chk.close()
