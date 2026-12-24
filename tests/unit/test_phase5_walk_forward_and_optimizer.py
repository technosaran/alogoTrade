"""Unit tests for Phase 5 chronological walk-forward validation and optimization."""

from collections.abc import Generator
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
import time as time_mod
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from backend.core.config import Settings
from backend.core.domain import AssetClass, MarketRegion
from backend.core.exceptions import ConflictError, DomainValidationError
from backend.execution.fees import FeeScheduleService
from backend.market_data.calendars import MarketCalendarService
from backend.market_data.datasets import HistoricalDatasetService
from backend.market_data.instruments import InstrumentService
from backend.research.context_loader import ResearchConcurrencyGuard
from backend.research.optimizer import (
    ParameterAxisSpec,
    StrategyOptimizationService,
    generate_candidate_trials,
)
from backend.research.walk_forward import WalkForwardService, build_walk_forward_slices
from backend.storage.base import Base
from backend.storage.models.instruments import InstrumentModel
from backend.storage.models.phase5_research import ResearchExperimentModel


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


def _register_nse_infy(session: Session) -> InstrumentModel:
    return InstrumentService().register_instrument(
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


def _make_synthetic_daily_csv(
    session: Session, num_bars: int = 90, shock_tail: Decimal | None = None
) -> str:
    """Create explicitly labeled synthetic NSE open-session bars oscillating around trends."""
    cal_svc = MarketCalendarService()
    ist = ZoneInfo("Asia/Kolkata")
    rows = ["timestamp,open,high,low,close,volume"]
    cur_date = datetime(2026, 1, 2, tzinfo=UTC).date()
    added = 0
    while added < num_bars:
        probe_utc = datetime.combine(cur_date, time(10, 30), tzinfo=ist).astimezone(UTC)
        if cal_svc.evaluate_session(session, "NSE_CASH", probe_utc).is_open:
            phase = added % 20
            base = Decimal("100") + Decimal(
                str((phase - 10) * 2 if phase < 10 else (20 - phase) * 2)
            )
            if shock_tail is not None and added >= num_bars - 15:
                base = base + shock_tail
            close = base + Decimal("1")
            high = max(base, close) + Decimal("2")
            low = min(base, close) - Decimal("2")
            rows.append(f"{cur_date.isoformat()},{base},{high},{low},{close},50000")
            added += 1
        cur_date += timedelta(days=1)
    return "\n".join(rows)


def _settings() -> Settings:
    return Settings(_env_file=None, TRADING_MODE="paper", LIVE_TRADING_ENABLED=False)


def test_walk_forward_slicing_and_leakage_isolation(db_session: Session) -> None:
    """Verify slices never overlap and future OOS changes never affect selection."""
    slices_roll = build_walk_forward_slices(
        total_bars=90,
        window_mode="ROLLING",
        train_bars=25,
        val_bars=12,
        test_bars=12,
        step_bars=15,
        purge_bars=2,
        embargo_bars=2,
    )
    assert len(slices_roll) >= 2
    for sl in slices_roll:
        assert sl.train_end < sl.val_start - 1
        assert sl.val_end < sl.oos_start - 3
        assert sl.val_end - sl.val_start + 1 == 12
        assert sl.oos_end - sl.oos_start + 1 == 12

    slices_exp = build_walk_forward_slices(
        total_bars=90,
        window_mode="EXPANDING",
        train_bars=25,
        val_bars=12,
        test_bars=12,
        step_bars=10,
    )
    assert len(slices_exp) >= 2
    assert slices_exp[0].train_start == 0 and slices_exp[1].train_start == 0
    assert slices_exp[1].train_end > slices_exp[0].train_end

    with pytest.raises(DomainValidationError, match="Insufficient bars"):
        build_walk_forward_slices(
            total_bars=20,
            window_mode="ROLLING",
            train_bars=25,
            val_bars=10,
            test_bars=10,
            step_bars=5,
        )

    # Zero-leakage test: perturb ONLY the last 15 bars (OOS of window 1) and verify
    # selected params and val metrics on earlier windows remain 100% identical.
    inst = _register_nse_infy(db_session)
    ds_svc = HistoricalDatasetService()
    imp1 = ds_svc.import_csv_dataset(
        db_session,
        instrument_id=inst.id,
        timeframe="1d",
        csv_text=_make_synthetic_daily_csv(db_session, 90),
        source="synthetic_unit_test_fixture",
        license_note="Synthetic fixture for unit testing only.",
    )
    imp2 = ds_svc.import_csv_dataset(
        db_session,
        instrument_id=inst.id,
        timeframe="1d",
        csv_text=_make_synthetic_daily_csv(db_session, 90, shock_tail=Decimal("180")),
        source="synthetic_unit_test_fixture",
        license_note="Synthetic fixture with shocked tail for OOS isolation verification.",
    )
    db_session.commit()

    wf_svc = WalkForwardService(settings=_settings())
    cands: list[dict[str, object]] = [
        {"fast_period": 2, "slow_period": 5},
        {"fast_period": 3, "slow_period": 8},
    ]
    exp1, w1 = wf_svc.run_walk_forward(
        db_session,
        name="WF-Leakage-Base",
        dataset_id=imp1.dataset.id,
        strategy_id="sma_crossover",
        window_mode="ROLLING",
        train_bars=25,
        val_bars=15,
        test_bars=15,
        step_bars=20,
        purge_bars=2,
        embargo_bars=1,
        warmup_bars=4,
        candidate_params_list=cands,
        gap_policy="REJECT_INCOMPLETE",
        idempotency_key="wf-base-1",
    )
    exp2, w2 = wf_svc.run_walk_forward(
        db_session,
        name="WF-Leakage-ShockedTail",
        dataset_id=imp2.dataset.id,
        strategy_id="sma_crossover",
        window_mode="ROLLING",
        train_bars=25,
        val_bars=15,
        test_bars=15,
        step_bars=20,
        purge_bars=2,
        embargo_bars=1,
        warmup_bars=4,
        candidate_params_list=cands,
        gap_policy="REJECT_INCOMPLETE",
        idempotency_key="wf-shock-1",
    )
    assert exp1.status == "COMPLETED"
    assert exp2.status == "COMPLETED"
    assert w1[0].selected_params_json == w2[0].selected_params_json
    assert w1[0].val_metrics_json == w2[0].val_metrics_json
    assert exp1.summary_json is not None and exp1.summary_json["selection_used_oos"] is False

    # Idempotency check returns exact existing experiment without re-creating
    exp_dup, w_dup = wf_svc.run_walk_forward(
        db_session,
        name="WF-Leakage-Base",
        dataset_id=imp1.dataset.id,
        strategy_id="sma_crossover",
        window_mode="ROLLING",
        train_bars=25,
        val_bars=15,
        test_bars=15,
        step_bars=20,
        idempotency_key="wf-base-1",
    )
    assert exp_dup.id == exp1.id
    assert len(w_dup) == len(w1)


def test_optimization_grid_random_explosion_guard_and_recovery(db_session: Session) -> None:
    """Verify deterministic random seeds, explosion guards, constraint pruning, and recovery."""
    # Parameter space explosion blocked fast
    with pytest.raises(DomainValidationError, match="exceeds max_trials"):
        generate_candidate_trials(
            strategy_id="sma_crossover",
            axes=[
                ParameterAxisSpec(name="fast_period", min_value=2, max_value=30, step=1),
                ParameterAxisSpec(name="slow_period", min_value=10, max_value=50, step=1),
            ],
            fixed_params=None,
            search_method="GRID",
            max_trials=20,
            system_trials_cap=200,
            random_seed=42,
        )

    # Seeded random search reproducibility + invalid fast>=slow pruning
    cands_a, _, pruned_a = generate_candidate_trials(
        strategy_id="sma_crossover",
        axes=[
            ParameterAxisSpec(name="fast_period", values=(4, 8, 12)),
            ParameterAxisSpec(name="slow_period", values=(5, 10)),
        ],
        fixed_params=None,
        search_method="RANDOM",
        max_trials=4,
        system_trials_cap=200,
        random_seed=123,
    )
    cands_b, _, pruned_b = generate_candidate_trials(
        strategy_id="sma_crossover",
        axes=[
            ParameterAxisSpec(name="fast_period", values=(4, 8, 12)),
            ParameterAxisSpec(name="slow_period", values=(5, 10)),
        ],
        fixed_params=None,
        search_method="RANDOM",
        max_trials=4,
        system_trials_cap=200,
        random_seed=123,
    )
    assert cands_a == cands_b
    assert pruned_a == pruned_b
    for c in cands_a:
        assert int(str(c["fast_period"])) < int(str(c["slow_period"]))

    inst = _register_nse_infy(db_session)
    imp = HistoricalDatasetService().import_csv_dataset(
        db_session,
        instrument_id=inst.id,
        timeframe="1d",
        csv_text=_make_synthetic_daily_csv(db_session, 80),
        source="synthetic_unit_test_fixture",
        license_note="Synthetic fixture for optimization verification.",
    )
    db_session.commit()

    opt_svc = StrategyOptimizationService(settings=_settings())
    t0 = time_mod.perf_counter()
    exp, trials = opt_svc.run_optimization(
        db_session,
        name="OPT-SMA-Seeded",
        dataset_id=imp.dataset.id,
        strategy_id="sma_crossover",
        axes=[
            ParameterAxisSpec(name="fast_period", min_value=2, max_value=6, step=2),
            ParameterAxisSpec(name="slow_period", min_value=8, max_value=14, step=2),
        ],
        search_method="GRID",
        max_trials=20,
        gap_policy="REJECT_INCOMPLETE",
    )
    elapsed = time_mod.perf_counter() - t0
    assert elapsed < 15.0
    assert exp.status == "COMPLETED"
    assert len(trials) == 12
    assert sum(1 for t in trials if t.is_selected) == 1
    assert exp.summary_json is not None and exp.summary_json["selection_used_oos"] is False

    # Interrupted experiment recovery & cancellation flow
    stale_running = ResearchExperimentModel(
        experiment_type="OPTIMIZATION",
        name="Interrupted-Run",
        status="RUNNING",
        cancel_requested=False,
        progress_completed=2,
        progress_total=10,
    )
    stale_cancel = ResearchExperimentModel(
        experiment_type="OPTIMIZATION",
        name="Interrupted-Cancel",
        status="CANCEL_REQUESTED",
        cancel_requested=True,
        progress_completed=3,
        progress_total=10,
    )
    db_session.add_all([stale_running, stale_cancel])
    db_session.flush()

    opt_svc.request_cancellation(db_session, stale_running.id)
    assert stale_running.cancel_requested is True
    recovered = opt_svc.recover_interrupted_experiments(db_session)
    assert len(recovered) == 2
    assert stale_running.status == "CANCELLED"
    assert stale_cancel.status == "CANCELLED"

    # Bounded concurrency guard
    with ResearchConcurrencyGuard(1), pytest.raises(ConflictError, match="Maximum concurrent"):
        with ResearchConcurrencyGuard(1):
            pass
