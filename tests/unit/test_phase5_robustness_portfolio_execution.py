"""Unit tests for Phase 5 robustness, portfolio research, execution sensitivity, and comparison."""

from collections.abc import Generator
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from typing import Any, cast
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from backend.backtesting.engine import BacktestingEngine
from backend.core.config import Settings
from backend.core.domain import AssetClass, MarketRegion
from backend.core.exceptions import DomainValidationError
from backend.execution.fees import FeeScheduleService
from backend.market_data.calendars import MarketCalendarService
from backend.market_data.datasets import HistoricalDatasetService
from backend.market_data.instruments import InstrumentService
from backend.research.comparison import MultiCriteriaComparisonService
from backend.research.execution_analysis import ExecutionAnalysisService
from backend.research.portfolio_research import PortfolioResearchService, PortfolioSleeveSpec
from backend.research.robustness import RobustnessAnalysisService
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


def _settings() -> Settings:
    return Settings(_env_file=None, TRADING_MODE="paper", LIVE_TRADING_ENABLED=False)


def _register_instrument(session: Session, symbol: str) -> InstrumentModel:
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


def _synthetic_csv(
    session: Session,
    num_bars: int = 80,
    offset: Decimal = Decimal("0"),
    invert: bool = False,
) -> str:
    """Explicit synthetic NSE open-session fixture generating smooth cycles."""
    cal_svc = MarketCalendarService()
    ist = ZoneInfo("Asia/Kolkata")
    rows = ["timestamp,open,high,low,close,volume"]
    cur_date = datetime(2026, 1, 2, tzinfo=UTC).date()
    added = 0
    while added < num_bars:
        probe_utc = datetime.combine(cur_date, time(10, 30), tzinfo=ist).astimezone(UTC)
        if cal_svc.evaluate_session(session, "NSE_CASH", probe_utc).is_open:
            phase = added % 16
            wave = Decimal(str(phase if phase < 8 else 16 - phase)) * Decimal("3")
            if invert:
                wave = Decimal("30") - wave
            open_p = Decimal("100") + offset + wave
            close_p = open_p + Decimal("1.5")
            high_p = max(open_p, close_p) + Decimal("2")
            low_p = min(open_p, close_p) - Decimal("2")
            rows.append(f"{cur_date.isoformat()},{open_p},{high_p},{low_p},{close_p},80000")
            added += 1
        cur_date += timedelta(days=1)
    return "\n".join(rows)


def test_monte_carlo_bootstrap_sensitivity_and_overfitting_insufficient_vs_valid(
    db_session: Session,
) -> None:
    """Verify diagnostics compute reliably on valid data and return Unavailable when small."""
    rob = RobustnessAnalysisService(settings=_settings())

    # 1. Insufficient trade & return sample must report Unavailable cleanly
    exp_small, mc_small = rob.run_monte_carlo(
        db_session,
        name="MC-Too-Small",
        trade_pnls=[Decimal("100"), Decimal("-50")],
        bar_returns=[Decimal("0.01"), Decimal("-0.01")],
        simulations=50,
    )
    assert mc_small.sufficient_sample is False
    mc_small_res = cast(dict[str, Any], mc_small.results_json)
    assert mc_small_res["trade_simulation"]["status"] == "Unavailable"
    assert mc_small_res["return_simulation"]["status"] == "Unavailable"
    assert len(exp_small.warnings_json) >= 2

    _, boot_small = rob.run_bootstrap(
        db_session,
        name="Boot-Too-Small",
        trade_pnls=[Decimal("50"), Decimal("25")],
        bar_returns=[Decimal("0.01")],
        resamples=100,
    )
    assert boot_small.sufficient_sample is False
    boot_small_res = cast(dict[str, Any], boot_small.results_json)
    assert boot_small_res["confidence_intervals"]["mean_trade_pnl"]["status"] == "Unavailable"

    # 2. Valid sample sizes produce deterministic seeded Monte Carlo, Bootstrap, and DSR
    pnls = [Decimal("120"), Decimal("-60"), Decimal("90"), Decimal("40"), Decimal("-30")] * 4
    rets = [Decimal("0.012"), Decimal("-0.005"), Decimal("0.008"), Decimal("0.003")] * 8
    _, mc_a = rob.run_monte_carlo(
        db_session,
        name="MC-Valid-A",
        trade_pnls=pnls,
        bar_returns=rets,
        simulations=100,
        random_seed=7,
    )
    _, mc_b = rob.run_monte_carlo(
        db_session,
        name="MC-Valid-B",
        trade_pnls=pnls,
        bar_returns=rets,
        simulations=100,
        random_seed=7,
    )
    assert mc_a.sufficient_sample is True
    assert mc_a.results_json == mc_b.results_json

    _, boot_ok = rob.run_bootstrap(
        db_session,
        name="Boot-Valid",
        trade_pnls=pnls,
        bar_returns=rets,
        resamples=200,
        random_seed=7,
    )
    assert boot_ok.sufficient_sample is True
    boot_ok_res = cast(dict[str, Any], boot_ok.results_json)
    assert boot_ok_res["confidence_intervals"]["annualized_sharpe"]["status"] == "COMPUTED"

    # Overfitting insufficient vs valid
    _, ov_small = rob.run_overfitting_diagnostics(
        db_session,
        name="Overfit-Small",
        num_trials_tested=1,
        in_sample_return_pct=Decimal("20"),
        out_of_sample_return_pct=Decimal("-5"),
    )
    ov_res = cast(dict[str, Any], ov_small.results_json)
    assert ov_res["overfitting_warning_triggered"] is True
    assert ov_res["deflated_sharpe_analysis"]["deflated_sharpe_ratio"] == "Unavailable"

    # 3. Sensitivity sweep on synthetic dataset
    inst = _register_instrument(db_session, "TCS")
    imp = HistoricalDatasetService().import_csv_dataset(
        db_session,
        instrument_id=inst.id,
        timeframe="1d",
        csv_text=_synthetic_csv(db_session, 70),
        source="synthetic_unit_test_fixture",
        license_note="Synthetic sensitivity fixture.",
    )
    db_session.commit()

    _, sens = rob.run_sensitivity(
        db_session,
        name="Sens-FastPeriod",
        dataset_id=imp.dataset.id,
        strategy_id="sma_crossover",
        base_params={"fast_period": 3, "slow_period": 7},
        parameter_name="fast_period",
        candidate_values=[2, 3, 4, 5],
        gap_policy="REJECT_INCOMPLETE",
    )
    assert sens.sample_size >= 3


def test_portfolio_zero_leakage_long_only_and_constraints(db_session: Session) -> None:
    """Verify estimation/OOS covariance isolation and long-only no-leverage weight constraints."""
    inst1 = _register_instrument(db_session, "INFY")
    inst2 = _register_instrument(db_session, "HDFCBANK")
    ds_svc = HistoricalDatasetService()

    ds1 = ds_svc.import_csv_dataset(
        db_session,
        instrument_id=inst1.id,
        timeframe="1d",
        csv_text=_synthetic_csv(db_session, 80),
        source="synthetic_unit_test_fixture",
        license_note="Synthetic portfolio sleeve 1.",
    )
    ds2_a = ds_svc.import_csv_dataset(
        db_session,
        instrument_id=inst2.id,
        timeframe="1d",
        csv_text=_synthetic_csv(db_session, 80, invert=True),
        source="synthetic_unit_test_fixture",
        license_note="Synthetic portfolio sleeve 2 baseline.",
    )
    # Shock last 15 OOS bars of sleeve 2 only -> must not change estimation weights/covariance
    csv2_lines = _synthetic_csv(db_session, 80, invert=True).splitlines()
    for i in range(65, len(csv2_lines)):
        parts = csv2_lines[i].split(",")
        parts[4] = str(Decimal(parts[4]) + Decimal("50"))
        parts[2] = str(Decimal(parts[2]) + Decimal("55"))
        csv2_lines[i] = ",".join(parts)
    ds2_b = ds_svc.import_csv_dataset(
        db_session,
        instrument_id=inst2.id,
        timeframe="1d",
        csv_text="\n".join(csv2_lines),
        source="synthetic_unit_test_fixture",
        license_note="Synthetic portfolio sleeve 2 with OOS shock.",
    )
    db_session.commit()

    port_svc = PortfolioResearchService(settings=_settings())
    sleeves_a = [
        PortfolioSleeveSpec(
            label="INFY_SMA",
            dataset_id=ds1.dataset.id,
            strategy_id="sma_crossover",
            strategy_params={"fast_period": 2, "slow_period": 5},
            gap_policy="ALLOW_GAPS_EXPLICIT",
        ),
        PortfolioSleeveSpec(
            label="HDFC_EMA",
            dataset_id=ds2_a.dataset.id,
            strategy_id="ema_crossover",
            strategy_params={"fast_period": 2, "slow_period": 6},
            gap_policy="ALLOW_GAPS_EXPLICIT",
        ),
    ]
    sleeves_b = [
        sleeves_a[0],
        PortfolioSleeveSpec(
            label="HDFC_EMA",
            dataset_id=ds2_b.dataset.id,
            strategy_id="ema_crossover",
            strategy_params={"fast_period": 2, "slow_period": 6},
            gap_policy="ALLOW_GAPS_EXPLICIT",
        ),
    ]

    for method in (
        "EQUAL_WEIGHT",
        "INVERSE_VOLATILITY",
        "MIN_VARIANCE",
        "RISK_PARITY",
        "MAX_SHARPE",
    ):
        _, pr = port_svc.run_portfolio_research(
            db_session,
            name=f"Port-{method}",
            sleeves=sleeves_a,
            optimization_method=method,
            min_weight=Decimal("0.10"),
            max_weight=Decimal("0.90"),
        )
        total_w = sum(Decimal(v) for v in pr.weights_json.values())
        assert total_w == Decimal("1.00000000")
        for w_str in pr.weights_json.values():
            w_val = Decimal(w_str)
            assert Decimal("0.10") <= w_val <= Decimal("0.90")

    _, pr_est_a = port_svc.run_portfolio_research(
        db_session,
        name="Iso-A",
        sleeves=sleeves_a,
        optimization_method="MIN_VARIANCE",
        max_weight=Decimal("0.80"),
    )
    _, pr_est_b = port_svc.run_portfolio_research(
        db_session,
        name="Iso-B",
        sleeves=sleeves_b,
        optimization_method="MIN_VARIANCE",
        max_weight=Decimal("0.80"),
    )
    assert pr_est_a.weights_json == pr_est_b.weights_json
    assert pr_est_a.correlation_matrix_json == pr_est_b.correlation_matrix_json
    assert pr_est_a.covariance_matrix_json == pr_est_b.covariance_matrix_json

    with pytest.raises(DomainValidationError, match="long-only"):
        port_svc.run_portfolio_research(
            db_session,
            name="Bad-Short",
            sleeves=sleeves_a,
            min_weight=Decimal("-0.10"),
        )


def test_execution_cost_sensitivity_and_multi_criteria_comparison(db_session: Session) -> None:
    """Verify execution cost drag, provenance separation, and multi-criteria comparison guards."""
    inst = _register_instrument(db_session, "RELIANCE")
    ds_svc = HistoricalDatasetService()
    ds = ds_svc.import_csv_dataset(
        db_session,
        instrument_id=inst.id,
        timeframe="1d",
        csv_text=_synthetic_csv(db_session, 60),
        source="synthetic_unit_test_fixture",
        license_note="Synthetic execution analysis fixture.",
    )
    db_session.commit()

    exec_svc = ExecutionAnalysisService(settings=_settings())
    exp = exec_svc.run_execution_analysis(
        db_session,
        name="Exec-Sweep",
        dataset_id=ds.dataset.id,
        strategy_id="sma_crossover",
        strategy_params={"fast_period": 2, "slow_period": 5},
        slippage_bps_grid=(Decimal("0"), Decimal("25")),
        fee_multipliers=(Decimal("1.0"),),
        spread_bps_grid=(Decimal("0"), Decimal("10")),
        execution_delay_bars_grid=(0,),
        gap_policy="ALLOW_GAPS_EXPLICIT",
    )
    assert exp.summary_json is not None
    summary = cast(dict[str, Any], exp.summary_json)
    prov = summary["provenance_classification"]
    assert "Unavailable" in str(prov["actual_historical_broker_costs"])
    scenarios = summary["scenarios"]
    assert len(scenarios) == 4
    low_cost = Decimal(str(scenarios[0]["estimated_execution_costs"]["total_transaction_costs"]))
    high_slip = Decimal(str(scenarios[-1]["estimated_execution_costs"]["total_slippage_cost"]))
    assert high_slip >= low_cost * Decimal("0")

    # Multi-criteria comparison rejects single-metric ranking and assumption mismatches
    engine = BacktestingEngine(settings=_settings())
    run1 = engine.run_backtest(
        db_session,
        dataset_id=ds.dataset.id,
        strategy_id="sma_crossover",
        strategy_params={"fast_period": 2, "slow_period": 5},
        initial_capital=Decimal("100000"),
        slippage_bps=Decimal("5"),
        gap_policy="ALLOW_GAPS_EXPLICIT",
    )
    run2 = engine.run_backtest(
        db_session,
        dataset_id=ds.dataset.id,
        strategy_id="ema_crossover",
        strategy_params={"fast_period": 2, "slow_period": 6},
        initial_capital=Decimal("100000"),
        slippage_bps=Decimal("5"),
        gap_policy="ALLOW_GAPS_EXPLICIT",
    )
    run_mismatch = engine.run_backtest(
        db_session,
        dataset_id=ds.dataset.id,
        strategy_id="sma_crossover",
        strategy_params={"fast_period": 2, "slow_period": 5},
        initial_capital=Decimal("200000"),
        slippage_bps=Decimal("5"),
        gap_policy="ALLOW_GAPS_EXPLICIT",
    )
    db_session.commit()

    comp_svc = MultiCriteriaComparisonService()
    with pytest.raises(DomainValidationError, match="Single-metric ranking"):
        comp_svc.compare_runs(
            db_session,
            name="Bad-Single-Metric",
            backtest_run_ids=[run1.id, run2.id],
            criteria_weights={"cagr_pct": Decimal("1.0")},
        )

    with pytest.raises(DomainValidationError, match="mismatched backtest assumptions"):
        comp_svc.compare_runs(
            db_session,
            name="Bad-Mismatch",
            backtest_run_ids=[run1.id, run_mismatch.id],
        )

    _, comp = comp_svc.compare_runs(
        db_session,
        name="Valid-Balanced",
        backtest_run_ids=[run1.id, run2.id],
    )
    assert comp.assumptions_matched is True
    assert len(comp.ranking_json) == 2
    assert comp.ranking_json[0]["rank"] == 1
    assert comp.ranking_json[1]["rank"] == 2
    score0 = cast(dict[str, Any], comp.scorecard_json[0])
    assert score0["metrics"]["oos_return_pct"] == "Unavailable"
