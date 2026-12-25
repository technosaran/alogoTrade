"""Phase 7 unit tests: causality, tail risk, 2D sensitivity, overfitting, regimes, evaluation."""

from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
import uuid
from zoneinfo import ZoneInfo

import numpy as np
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from backend.core.config import Settings
from backend.core.domain import AssetClass, InstrumentId, MarketBar, MarketRegion
from backend.core.exceptions import DomainValidationError
from backend.execution.fees import FeeScheduleService
from backend.market_data.calendars import MarketCalendarService
from backend.market_data.datasets import HistoricalDatasetService
from backend.market_data.instruments import InstrumentService
from backend.research.evaluation import StrategyEvaluationService
from backend.research.optimizer import ParameterAxisSpec
from backend.research.regime import MarketRegimeService, classify_market_regimes
from backend.research.robustness import (
    RobustnessAnalysisService,
    _compute_multiple_testing_diagnostics,
    _compute_profit_concentration,
    _compute_sample_size_diagnostics,
)
from backend.research.walk_forward import WalkForwardService
from backend.storage.base import Base
import backend.storage.models  # noqa: F401


def _make_memory_session() -> Session:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    return factory()


def _seed_trend_then_sideways_dataset(
    session: Session,
    *,
    num_bars: int = 160,
    symbol: str = "RELIANCE",
) -> tuple[uuid.UUID, uuid.UUID]:
    MarketCalendarService().seed_defaults(session)
    FeeScheduleService().seed_defaults(session)
    inst = InstrumentService().register_instrument(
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
    cal_svc = MarketCalendarService()
    ist = ZoneInfo("Asia/Kolkata")
    cur_date = datetime(2025, 1, 2, tzinfo=UTC).date()
    csv_lines = ["timestamp,open,high,low,close,volume"]
    added = 0
    while added < num_bars:
        probe_utc = datetime.combine(cur_date, time(10, 30), tzinfo=ist).astimezone(UTC)
        if cal_svc.evaluate_session(session, "NSE_CASH", probe_utc).is_open:
            if added < 45:
                px = 100.0 + added * 1.4 + (3.0 * ((added % 6) - 2))
            elif added < 95:
                px = 158.0 + 4.0 * ((-1) ** added)
            else:
                px = 158.0 + (added - 95) * 1.6 + (6.0 * (((added % 7) - 3) / 3.0))
            close_d = Decimal(f"{max(20.0, px):.2f}")
            csv_lines.append(
                f"{cur_date.isoformat()},{close_d - Decimal('0.60')},"
                f"{close_d + Decimal('1.80')},{close_d - Decimal('1.80')},{close_d},50000"
            )
            added += 1
        cur_date += timedelta(days=1)

    imp = HistoricalDatasetService().import_csv_dataset(
        session,
        instrument_id=inst.id,
        timeframe="1d",
        csv_text="\n".join(csv_lines),
        source="phase7_synthetic_fixture",
        license_note="Phase 7 deterministic synthetic dataset for testing.",
        is_adjusted=False,
    )
    session.flush()
    return inst.id, imp.dataset.id


def _make_bars_sequence(closes: list[float]) -> list[MarketBar]:
    inst = InstrumentId(
        symbol="SYNTH",
        exchange="NSE",
        region=MarketRegion.INDIA,
        asset_class=AssetClass.EQUITY,
        currency="INR",
    )
    t0 = datetime(2025, 1, 1, 9, 15, tzinfo=UTC)
    out: list[MarketBar] = []
    for i, c in enumerate(closes):
        cd = Decimal(f"{c:.4f}")
        out.append(
            MarketBar(
                instrument=inst,
                timestamp=t0 + timedelta(days=i),
                open=cd - Decimal("0.5"),
                high=cd + Decimal("1.5"),
                low=cd - Decimal("1.5"),
                close=cd,
                volume=Decimal("10000"),
            )
        )
    return out


def test_causal_market_regime_classification_zero_lookahead() -> None:
    """Appending future volatility spikes must NEVER change earlier bar regime labels."""
    base_closes = [100.0 + i * 0.8 + (0.4 if i % 2 == 0 else -0.3) for i in range(65)]
    short_bars = _make_bars_sequence(base_closes)
    extended_closes = base_closes + [150.0 + (35.0 if i % 2 == 0 else -30.0) for i in range(30)]
    long_bars = _make_bars_sequence(extended_closes)

    lbl_short = classify_market_regimes(short_bars, trend_window=10, vol_window=10, vol_lookback=40)
    lbl_long = classify_market_regimes(long_bars, trend_window=10, vol_window=10, vol_lookback=40)

    for s, l_item in zip(lbl_short, lbl_long[: len(short_bars)], strict=True):
        assert s.trend_regime == l_item.trend_regime
        assert s.volatility_regime == l_item.volatility_regime
        assert s.composite_regime == l_item.composite_regime

    assert lbl_short[-1].trend_bucket == "TRENDING"
    assert lbl_short[-1].trend_regime == "TRENDING_UP"
    assert any(x.volatility_regime == "HIGH_VOLATILITY" for x in lbl_long[65:])


def test_profit_concentration_multiple_testing_and_sample_size_diagnostics() -> None:
    """Verify profit concentration, N_eff correlation shrinkage, and sample-size tiers."""
    conc_fragile = _compute_profit_concentration([12000.0, -500.0, -400.0, 200.0])
    assert conc_fragile["status"] == "COMPUTED"
    assert conc_fragile["strategy_turns_unprofitable_without_top_1"] is True
    assert conc_fragile["profit_concentration_warning"] is True

    conc_too_few = _compute_profit_concentration([500.0, -100.0])
    assert conc_too_few["status"] == "Unavailable"

    rng = np.random.default_rng(7)
    base_rets = rng.normal(0.002, 0.01, size=60)
    corr_matrix = np.vstack([base_rets + rng.normal(0.0, 0.0005, size=60) for _ in range(8)])
    mt = _compute_multiple_testing_diagnostics(
        base_rets,
        num_trials=8,
        periods_per_year=252.0,
        trial_matrix=corr_matrix,
    )
    assert mt["status"] == "COMPUTED"
    assert int(str(mt["effective_independent_trials"])) < 8

    tier_insuff = _compute_sample_size_diagnostics(
        bars_count=20, trades_count=8, free_params_count=2, effective_trials=4
    )
    assert tier_insuff["sample_sufficiency_tier"] == "INSUFFICIENT"
    tier_ok = _compute_sample_size_diagnostics(
        bars_count=200, trades_count=45, free_params_count=2, effective_trials=4
    )
    assert tier_ok["sample_sufficiency_tier"] == "ADEQUATE"


def test_monte_carlo_tail_risk_es95_and_sensitivity_2d_peak_detection() -> None:
    """Verify MC ES95/VaR/drawdown breach metrics, reproducibility, and 2D sensitivity heatmap."""
    session = _make_memory_session()
    _, ds_id = _seed_trend_then_sideways_dataset(session, num_bars=90, symbol="TCS")

    rob = RobustnessAnalysisService()
    trade_pnls = [
        Decimal(str(x)) for x in [1200, -400, 900, 1500, -700, 600, -300, 800, 1100, -250, 750, 400]
    ]
    bar_rets = [Decimal("0.01") if i % 3 != 0 else Decimal("-0.008") for i in range(40)]

    exp1, res1 = rob.run_monte_carlo(
        session,
        name="MC Tail Risk 1",
        trade_pnls=trade_pnls,
        bar_returns=bar_rets,
        initial_capital=Decimal("100000.00"),
        simulations=100,
        random_seed=99,
        drawdown_limit_pct=Decimal("10"),
        ruin_drawdown_threshold_pct=Decimal("40"),
    )
    exp2, res2 = rob.run_monte_carlo(
        session,
        name="MC Tail Risk 2",
        trade_pnls=trade_pnls,
        bar_returns=bar_rets,
        initial_capital=Decimal("100000.00"),
        simulations=100,
        random_seed=99,
        drawdown_limit_pct=Decimal("10"),
        ruin_drawdown_threshold_pct=Decimal("40"),
    )
    assert res1.results_json == res2.results_json
    raw_tr = res1.results_json["trade_simulation"]
    assert isinstance(raw_tr, dict)
    raw_tail = raw_tr["tail_risk"]
    assert isinstance(raw_tail, dict)
    assert Decimal(str(raw_tail["expected_shortfall_95_return_pct"])) <= Decimal(
        str(raw_tail["var_95_return_pct"])
    )
    raw_fan = raw_tr["equity_fan_series"]
    assert isinstance(raw_fan, list) and len(raw_fan) >= 2
    assert exp1.id != exp2.id

    _, sens_rob = rob.run_sensitivity(
        session,
        name="SMA 2D Sensitivity",
        dataset_id=ds_id,
        strategy_id="sma_crossover",
        base_params={"fast_period": 5, "slow_period": 15},
        parameter_name="fast_period",
        candidate_values=[3, 5, 7],
        secondary_parameter_name="slow_period",
        secondary_candidate_values=[12, 15, 20],
        objective="NET_RETURN_PCT",
        evaluation_scope="TRAIN_VAL_ONLY",
        train_val_ratio=Decimal("0.75"),
    )
    sr = dict(sens_rob.results_json)
    assert sr["is_2d_grid"] is True
    assert sr["plateau_classification"] in {
        "BROAD_PLATEAU",
        "MODERATE_REGION",
        "FRAGILE_SLOPE",
        "ISOLATED_PEAK",
    }
    raw_hm = sr["heatmap"]
    assert isinstance(raw_hm, dict)
    assert raw_hm["x_param"] == "fast_period"
    assert raw_hm["y_param"] == "slow_period"
    raw_mat = raw_hm["score_matrix"]
    assert isinstance(raw_mat, list) and len(raw_mat) == 3

    with pytest.raises(DomainValidationError, match="differ from parameter_name"):
        rob.run_sensitivity(
            session,
            name="Bad Sensitivity",
            dataset_id=ds_id,
            strategy_id="sma_crossover",
            base_params={"fast_period": 5, "slow_period": 15},
            parameter_name="fast_period",
            candidate_values=[3, 5],
            secondary_parameter_name="fast_period",
            secondary_candidate_values=[7, 9],
        )


def test_walk_forward_axes_and_unified_strategy_evaluation_workflow() -> None:
    """Verify WF axis expansion, unified evaluation reproducibility hash, and comparison."""
    session = _make_memory_session()
    _, ds_id = _seed_trend_then_sideways_dataset(session, num_bars=150, symbol="INFY")

    wf_svc = WalkForwardService()
    wf_exp, wf_wins = wf_svc.run_walk_forward(
        session,
        name="WF Axis Test",
        dataset_id=ds_id,
        strategy_id="sma_crossover",
        window_mode="EXPANDING",
        train_bars=40,
        val_bars=15,
        test_bars=15,
        step_bars=15,
        purge_bars=2,
        embargo_bars=1,
        warmup_bars=5,
        axes=[
            ParameterAxisSpec(name="fast_period", values=(3, 5)),
            ParameterAxisSpec(name="slow_period", values=(10, 15)),
        ],
        enforce_non_overlapping_oos=True,
    )
    assert wf_exp.status == "COMPLETED"
    assert len(wf_wins) >= 2
    assert "train_vs_oos_return_decay_pct" in dict(wf_exp.summary_json or {})
    assert isinstance((wf_exp.summary_json or {}).get("oos_stitched_bar_returns"), list)

    eval_svc = StrategyEvaluationService(settings=Settings(_env_file=None))
    exp_a, rep_a = eval_svc.run_evaluation(
        session,
        name="Unified Eval Run A",
        dataset_id=ds_id,
        strategy_id="sma_crossover",
        strategy_params={"fast_period": 4, "slow_period": 14},
        wf_window_mode="ROLLING",
        wf_train_bars=40,
        wf_val_bars=15,
        wf_test_bars=15,
        wf_step_bars=15,
        mc_simulations=60,
        bootstrap_resamples=120,
        sensitivity_param="fast_period",
        sensitivity_values=[3, 4, 5, 6],
        random_seed=101,
    )
    exp_b, rep_b = eval_svc.run_evaluation(
        session,
        name="Unified Eval Run B",
        dataset_id=ds_id,
        strategy_id="sma_crossover",
        strategy_params={"fast_period": 6, "slow_period": 18},
        wf_window_mode="ROLLING",
        wf_train_bars=40,
        wf_val_bars=15,
        wf_test_bars=15,
        wf_step_bars=15,
        mc_simulations=60,
        bootstrap_resamples=120,
        sensitivity_param="fast_period",
        sensitivity_values=[4, 6, 8, 10],
        random_seed=101,
    )
    assert exp_a.status == "COMPLETED" and rep_a is not None
    assert exp_b.status == "COMPLETED" and rep_b is not None
    assert rep_a.reproducibility_hash_sha256 != rep_b.reproducibility_hash_sha256
    assert rep_a.assumptions_json["research_only"] is True
    assert rep_a.assumptions_json["auto_promotion_permitted"] is False
    assert rep_a.assumptions_json["live_trading_enabled"] is False
    raw_criteria = rep_a.report_json["assessment_criteria"]
    assert isinstance(raw_criteria, list) and len(raw_criteria) == 8

    _, ds_short = _seed_trend_then_sideways_dataset(session, num_bars=45, symbol="SHORTSTK")
    _, rep_short = eval_svc.run_evaluation(
        session,
        name="Short Sample High Return Trap",
        dataset_id=ds_short,
        strategy_id="sma_crossover",
        strategy_params={"fast_period": 2, "slow_period": 5},
        mc_simulations=60,
        bootstrap_resamples=120,
    )
    assert rep_short is not None
    assert rep_short.robustness_classification != "ROBUST_EVIDENCE"

    cmp_out = eval_svc.compare_evaluations(session, evaluation_ids=[rep_a.id, rep_b.id])
    assert cmp_out["assumptions_matched"] is True
    raw_cmp_evals = cmp_out["evaluations"]
    assert isinstance(raw_cmp_evals, list) and len(raw_cmp_evals) == 2

    reg_exp, reg_rob = MarketRegimeService().analyze_regimes(
        session,
        name="Standalone Regime Check",
        backtest_run_id=rep_a.baseline_backtest_run_id,
    )
    assert reg_exp.experiment_type == "MARKET_REGIME"
    assert reg_rob.analysis_type == "MARKET_REGIME"
    assert reg_rob.results_json["timestamp_safe_causal"] is True
