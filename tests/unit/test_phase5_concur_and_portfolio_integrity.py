"""Phase 5.2 unit & property tests for DB concurrency admission and portfolio integrity."""

from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
import tempfile
import threading
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from backend.backtesting.engine import BacktestingEngine
from backend.core.config import Settings
from backend.core.domain import AssetClass, MarketRegion
from backend.core.exceptions import ConflictError, DomainValidationError
from backend.execution.fees import FeeScheduleService
from backend.market_data.calendars import MarketCalendarService
from backend.market_data.datasets import HistoricalDatasetService
from backend.market_data.instruments import InstrumentService
from backend.monitoring.audit import AuditService
from backend.research.job_runner import (
    _acquire_db_admission_lock,
    create_or_get_pending_experiment,
    recover_abandoned_experiments,
)
from backend.research.portfolio_research import (
    PORTFOLIO_METHODS,
    PortfolioResearchService,
    PortfolioSleeveSpec,
)
from backend.storage.base import Base
from backend.storage.models.instruments import InstrumentModel
from backend.storage.models.phase5_research import ResearchExperimentModel
from backend.storage.models.research import BacktestEquityPointModel


@pytest.fixture()
def file_db() -> Generator[tuple[sessionmaker[Session], Session], None, None]:
    """Temp file SQLite database supporting multi-threaded independent sessions."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        url = f"sqlite+pysqlite:///{Path(tmp_dir) / 'phase52_integrity.db'}"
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


def _reg_inst(
    session: Session,
    *,
    symbol: str,
    exchange: str = "NSE",
    region: MarketRegion = MarketRegion.INDIA,
    currency: str = "INR",
    calendar_code: str = "NSE_CASH",
) -> InstrumentModel:
    return InstrumentService().register_instrument(
        session,
        symbol=symbol,
        exchange=exchange,
        region=region,
        asset_class=AssetClass.EQUITY,
        currency=currency,
        tick_size=Decimal("0.05") if currency == "INR" else Decimal("0.01"),
        lot_size=Decimal("1"),
        calendar_code=calendar_code,
    )


def _synthetic_open_bars_csv(
    session: Session,
    *,
    calendar_code: str,
    tz_name: str,
    timeframe: str = "1d",
    num_bars: int = 45,
    start_bar_offset: int = 0,
    amplitude: Decimal = Decimal("4"),
    shift_phase: int = 0,
) -> str:
    """Create explicitly labeled synthetic OHLCV bars on open calendar sessions."""
    cal_svc = MarketCalendarService()
    tz = ZoneInfo(tz_name)
    rows = ["timestamp,open,high,low,close,volume"]

    if timeframe == "1d":
        cur_date = datetime(2026, 1, 2, tzinfo=UTC).date()
        open_idx = 0
        added = 0
        while added < num_bars:
            probe_utc = datetime.combine(cur_date, time(10, 30), tzinfo=tz).astimezone(UTC)
            if cal_svc.evaluate_session(session, calendar_code, probe_utc).is_open:
                if open_idx >= start_bar_offset:
                    phase = (added + shift_phase) % 12
                    wave = Decimal(str(phase if phase < 6 else 12 - phase)) * amplitude
                    op = Decimal("100") + wave
                    cl = op + Decimal("1.50")
                    hi = max(op, cl) + Decimal("2")
                    lo = min(op, cl) - Decimal("2")
                    rows.append(f"{cur_date.isoformat()},{op},{hi},{lo},{cl},50000")
                    added += 1
                open_idx += 1
            cur_date += timedelta(days=1)
        return "\n".join(rows)

    # Hourly intraday ("1h") strictly inside open session hours (10:00, 11:00, 12:00, 13:00, 14:00)
    cur_date = datetime(2026, 1, 2, tzinfo=UTC).date()
    added = 0
    open_idx = 0
    session_hours = (10, 11, 12, 13, 14)
    while added < num_bars:
        for hr in session_hours:
            if added >= num_bars:
                break
            ts_local = datetime.combine(cur_date, time(hr, 0), tzinfo=tz)
            ts_utc = ts_local.astimezone(UTC)
            if cal_svc.evaluate_session(session, calendar_code, ts_utc).is_open:
                if open_idx >= start_bar_offset:
                    phase = (added + shift_phase) % 12
                    wave = Decimal(str(phase if phase < 6 else 12 - phase)) * amplitude
                    op = Decimal("100") + wave
                    cl = op + Decimal("1.10")
                    hi = max(op, cl) + Decimal("1.5")
                    lo = min(op, cl) - Decimal("1.5")
                    rows.append(f"{ts_utc.isoformat()},{op},{hi},{lo},{cl},20000")
                    added += 1
                open_idx += 1
        cur_date += timedelta(days=1)
    return "\n".join(rows)


def test_postgresql_advisory_lock_sql_and_concurrent_admission_limits(
    file_db: tuple[sessionmaker[Session], Session],
) -> None:
    """Verify PG advisory lock invocation, concurrent limit enforcement, idempotency & rollback."""
    # 1. Verify PostgreSQL dialect issues pg_advisory_xact_lock BEFORE counting/inserting
    mock_pg_sess = MagicMock(spec=Session)
    mock_pg_bind = MagicMock()
    mock_pg_bind.dialect.name = "postgresql"
    mock_pg_sess.get_bind.return_value = mock_pg_bind
    _acquire_db_admission_lock(mock_pg_sess)
    mock_pg_sess.execute.assert_called_once()
    sql_arg = str(mock_pg_sess.execute.call_args[0][0])
    assert "pg_advisory_xact_lock" in sql_arg

    factory, sess = file_db
    audit = AuditService()

    # 2. Simultaneous burst on EMPTY table with limit=2 -> strictly 2 admitted, 4 rejected
    barrier = threading.Barrier(6)

    def _submit(i: int, idemp: str | None = None, limit: int = 2) -> str:
        barrier.wait(timeout=5.0)
        try:
            exp_id, existed = create_or_get_pending_experiment(
                factory=factory,
                fallback_session=None,
                experiment_type="OPTIMIZATION",
                name=f"Concurrent-{i}",
                strategy_id="sma_crossover",
                strategy_version="1.0.0",
                dataset_id=None,
                dataset_version=None,
                dataset_checksum_sha256=None,
                timeframe="1d",
                random_seed=i,
                config_json={},
                assumptions_json={},
                warnings_json=[],
                progress_total=5,
                max_concurrent_jobs=limit,
                idempotency_key=idemp,
                request_id=f"req-{i}",
                audit_service=audit,
            )
            return f"OK:{exp_id}:{existed}"
        except ConflictError:
            return "CONFLICT"

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(_submit, range(6)))

    accepted = [r for r in results if r.startswith("OK:")]
    rejected = [r for r in results if r == "CONFLICT"]
    assert len(accepted) == 2
    assert len(rejected) == 4

    with factory() as chk:
        active_rows = list(chk.execute(select(ResearchExperimentModel)).scalars().all())
        assert len(active_rows) == 2

    # 3. Limit already reached -> 0 accepted; then recover 1 abandoned job -> 1 more accepted
    with pytest.raises(ConflictError):
        create_or_get_pending_experiment(
            factory=factory,
            fallback_session=None,
            experiment_type="OPTIMIZATION",
            name="Over-Limit",
            strategy_id="sma_crossover",
            strategy_version="1.0.0",
            dataset_id=None,
            dataset_version=None,
            dataset_checksum_sha256=None,
            timeframe="1d",
            random_seed=1,
            config_json={},
            assumptions_json={},
            warnings_json=[],
            progress_total=5,
            max_concurrent_jobs=2,
            idempotency_key=None,
            request_id="req-over",
            audit_service=audit,
        )

    # Mark first active job terminal via recovery and verify slot frees cleanly for limit=2
    with factory() as mod_sess:
        rows = list(mod_sess.execute(select(ResearchExperimentModel)).scalars().all())
        rows[0].status = "FAILED"
        mod_sess.commit()

    # Now 1 active with limit=2 -> simultaneous burst allows strictly 1 more
    barrier2 = threading.Barrier(4)

    def _submit_one_slot(i: int) -> str:
        barrier2.wait(timeout=5.0)
        try:
            exp_id, _ = create_or_get_pending_experiment(
                factory=factory,
                fallback_session=None,
                experiment_type="OPTIMIZATION",
                name=f"Slot2-{i}",
                strategy_id="sma_crossover",
                strategy_version="1.0.0",
                dataset_id=None,
                dataset_version=None,
                dataset_checksum_sha256=None,
                timeframe="1d",
                random_seed=i,
                config_json={},
                assumptions_json={},
                warnings_json=[],
                progress_total=5,
                max_concurrent_jobs=2,
                idempotency_key=None,
                request_id=f"req2-{i}",
                audit_service=audit,
            )
            return f"OK:{exp_id}"
        except ConflictError:
            return "CONFLICT"

    with ThreadPoolExecutor(max_workers=4) as pool:
        slot2_res = list(pool.map(_submit_one_slot, range(4)))
    assert sum(1 for r in slot2_res if r.startswith("OK:")) == 1
    assert sum(1 for r in slot2_res if r == "CONFLICT") == 3

    # 4. Recover all abandoned jobs, then test concurrent duplicate idempotency_key submissions
    recovered = recover_abandoned_experiments(
        factory=factory,
        fallback_session=sess,
        request_id="rec-all",
        audit_service=audit,
    )
    assert len(recovered) == 2

    barrier3 = threading.Barrier(5)

    def _submit_same_idemp(i: int) -> str:
        barrier3.wait(timeout=5.0)
        exp_id, _ = create_or_get_pending_experiment(
            factory=factory,
            fallback_session=None,
            experiment_type="WALK_FORWARD",
            name="Idemp-Concurrent",
            strategy_id="sma_crossover",
            strategy_version="1.0.0",
            dataset_id=None,
            dataset_version=None,
            dataset_checksum_sha256=None,
            timeframe="1d",
            random_seed=7,
            config_json={},
            assumptions_json={},
            warnings_json=[],
            progress_total=3,
            max_concurrent_jobs=2,
            idempotency_key="same-concurrent-key",
            request_id=f"req3-{i}",
            audit_service=audit,
        )
        return str(exp_id)

    with ThreadPoolExecutor(max_workers=5) as pool:
        idemp_ids = list(pool.map(_submit_same_idemp, range(5)))
    assert len(set(idemp_ids)) == 1


def test_portfolio_timeframe_calendar_currency_alignment_and_annualization(
    file_db: tuple[sessionmaker[Session], Session],
) -> None:
    """Verify mixed timeframe/currency/calendar rejection, missing obs handling, & annualization."""
    _, sess = file_db
    ds_svc = HistoricalDatasetService()
    bt_engine = BacktestingEngine(settings=_settings())
    port_svc = PortfolioResearchService(settings=_settings())

    # Register INR (NSE_CASH) and USD (NASDAQ_CASH) instruments
    inr_a = _reg_inst(
        sess,
        symbol="TCS",
        exchange="NSE",
        region=MarketRegion.INDIA,
        currency="INR",
        calendar_code="NSE_CASH",
    )
    inr_b = _reg_inst(
        sess,
        symbol="INFY",
        exchange="NSE",
        region=MarketRegion.INDIA,
        currency="INR",
        calendar_code="NSE_CASH",
    )
    inr_bse = _reg_inst(
        sess,
        symbol="BSE_TCS",
        exchange="NSE",
        region=MarketRegion.INDIA,
        currency="INR",
        calendar_code="BSE_CASH",
    )
    usd_a = _reg_inst(
        sess,
        symbol="AAPL",
        exchange="NASDAQ",
        region=MarketRegion.GLOBAL,
        currency="USD",
        calendar_code="NASDAQ_CASH",
    )

    csv_inr_1d_a = _synthetic_open_bars_csv(
        sess,
        calendar_code="NSE_CASH",
        tz_name="Asia/Kolkata",
        timeframe="1d",
        num_bars=45,
        amplitude=Decimal("4"),
    )
    csv_inr_1d_b = _synthetic_open_bars_csv(
        sess,
        calendar_code="NSE_CASH",
        tz_name="Asia/Kolkata",
        timeframe="1d",
        num_bars=45,
        amplitude=Decimal("6"),
        shift_phase=3,
    )
    csv_inr_1d_b_shifted = _synthetic_open_bars_csv(
        sess,
        calendar_code="NSE_CASH",
        tz_name="Asia/Kolkata",
        timeframe="1d",
        num_bars=40,
        start_bar_offset=5,
        amplitude=Decimal("5"),
        shift_phase=2,
    )
    csv_inr_1h = _synthetic_open_bars_csv(
        sess,
        calendar_code="NSE_CASH",
        tz_name="Asia/Kolkata",
        timeframe="1h",
        num_bars=50,
        amplitude=Decimal("3"),
    )
    csv_inr_1h_b = _synthetic_open_bars_csv(
        sess,
        calendar_code="NSE_CASH",
        tz_name="Asia/Kolkata",
        timeframe="1h",
        num_bars=50,
        amplitude=Decimal("5"),
        shift_phase=2,
    )
    csv_bse_1d = _synthetic_open_bars_csv(
        sess,
        calendar_code="BSE_CASH",
        tz_name="Asia/Kolkata",
        timeframe="1d",
        num_bars=45,
        amplitude=Decimal("4"),
    )
    csv_usd_1d = _synthetic_open_bars_csv(
        sess,
        calendar_code="NASDAQ_CASH",
        tz_name="America/New_York",
        timeframe="1d",
        num_bars=45,
        amplitude=Decimal("4"),
    )

    ds_inr_a = ds_svc.import_csv_dataset(
        sess,
        instrument_id=inr_a.id,
        timeframe="1d",
        csv_text=csv_inr_1d_a,
        source="synthetic_p52",
        license_note="Synthetic p5.2 fixture.",
    )
    ds_inr_b = ds_svc.import_csv_dataset(
        sess,
        instrument_id=inr_b.id,
        timeframe="1d",
        csv_text=csv_inr_1d_b,
        source="synthetic_p52",
        license_note="Synthetic p5.2 fixture.",
    )
    ds_inr_shift = ds_svc.import_csv_dataset(
        sess,
        instrument_id=inr_b.id,
        timeframe="1d",
        csv_text=csv_inr_1d_b_shifted,
        source="synthetic_p52",
        license_note="Synthetic shifted overlap fixture.",
    )
    ds_inr_1h = ds_svc.import_csv_dataset(
        sess,
        instrument_id=inr_a.id,
        timeframe="1h",
        csv_text=csv_inr_1h,
        source="synthetic_p52",
        license_note="Synthetic 1h fixture.",
    )
    ds_inr_1h_b = ds_svc.import_csv_dataset(
        sess,
        instrument_id=inr_b.id,
        timeframe="1h",
        csv_text=csv_inr_1h_b,
        source="synthetic_p52",
        license_note="Synthetic 1h b fixture.",
    )
    ds_bse_1d = ds_svc.import_csv_dataset(
        sess,
        instrument_id=inr_bse.id,
        timeframe="1d",
        csv_text=csv_bse_1d,
        source="synthetic_p52",
        license_note="Synthetic BSE fixture.",
    )
    ds_usd_1d = ds_svc.import_csv_dataset(
        sess,
        instrument_id=usd_a.id,
        timeframe="1d",
        csv_text=csv_usd_1d,
        source="synthetic_p52",
        license_note="Synthetic USD fixture.",
    )
    sess.commit()

    bt_inr_1d_a = bt_engine.run_backtest(
        sess,
        dataset_id=ds_inr_a.dataset.id,
        strategy_id="sma_crossover",
        strategy_params={"fast_period": 2, "slow_period": 5},
        initial_capital=Decimal("100000"),
        gap_policy="REJECT_INCOMPLETE",
    )
    bt_inr_1d_b = bt_engine.run_backtest(
        sess,
        dataset_id=ds_inr_b.dataset.id,
        strategy_id="ema_crossover",
        strategy_params={"fast_period": 2, "slow_period": 6},
        initial_capital=Decimal("100000"),
        gap_policy="REJECT_INCOMPLETE",
    )
    bt_inr_shift = bt_engine.run_backtest(
        sess,
        dataset_id=ds_inr_shift.dataset.id,
        strategy_id="ema_crossover",
        strategy_params={"fast_period": 2, "slow_period": 6},
        initial_capital=Decimal("100000"),
        gap_policy="ALLOW_GAPS_EXPLICIT",
    )
    bt_inr_1h = bt_engine.run_backtest(
        sess,
        dataset_id=ds_inr_1h.dataset.id,
        strategy_id="sma_crossover",
        strategy_params={"fast_period": 2, "slow_period": 5},
        initial_capital=Decimal("100000"),
        gap_policy="ALLOW_GAPS_EXPLICIT",
    )
    bt_inr_1h_b = bt_engine.run_backtest(
        sess,
        dataset_id=ds_inr_1h_b.dataset.id,
        strategy_id="ema_crossover",
        strategy_params={"fast_period": 2, "slow_period": 6},
        initial_capital=Decimal("100000"),
        gap_policy="ALLOW_GAPS_EXPLICIT",
    )
    bt_bse_1d = bt_engine.run_backtest(
        sess,
        dataset_id=ds_bse_1d.dataset.id,
        strategy_id="sma_crossover",
        strategy_params={"fast_period": 2, "slow_period": 5},
        initial_capital=Decimal("100000"),
        gap_policy="REJECT_INCOMPLETE",
    )
    bt_usd_1d = bt_engine.run_backtest(
        sess,
        dataset_id=ds_usd_1d.dataset.id,
        strategy_id="sma_crossover",
        strategy_params={"fast_period": 2, "slow_period": 5},
        initial_capital=Decimal("100000"),
        gap_policy="REJECT_INCOMPLETE",
    )
    sess.commit()

    # 1. Mixed daily/intraday rejection (both backtest_run_ids & direct sleeves)
    with pytest.raises(DomainValidationError, match="Incompatible portfolio sleeve timeframes"):
        port_svc.run_portfolio_research(
            sess, name="Mixed-TF-Runs", backtest_run_ids=[bt_inr_1d_a.id, bt_inr_1h.id]
        )
    with pytest.raises(DomainValidationError, match="Incompatible portfolio sleeve timeframes"):
        port_svc.run_portfolio_research(
            sess,
            name="Mixed-TF-Sleeves",
            sleeves=[
                PortfolioSleeveSpec(
                    label="D",
                    dataset_id=ds_inr_a.dataset.id,
                    strategy_id="sma_crossover",
                    strategy_params={"fast_period": 2, "slow_period": 5},
                ),
                PortfolioSleeveSpec(
                    label="H",
                    dataset_id=ds_inr_1h.dataset.id,
                    strategy_id="sma_crossover",
                    strategy_params={"fast_period": 2, "slow_period": 5},
                    gap_policy="ALLOW_GAPS_EXPLICIT",
                ),
            ],
        )

    # 2. Mixed currency rejection (INR vs USD)
    with pytest.raises(DomainValidationError, match="mixed-currency"):
        port_svc.run_portfolio_research(
            sess, name="Mixed-FX-Runs", backtest_run_ids=[bt_inr_1d_a.id, bt_usd_1d.id]
        )
    with pytest.raises(DomainValidationError, match="mixed-currency"):
        port_svc.run_portfolio_research(
            sess,
            name="Mixed-FX-Sleeves",
            sleeves=[
                PortfolioSleeveSpec(
                    label="IN",
                    dataset_id=ds_inr_a.dataset.id,
                    strategy_id="sma_crossover",
                    strategy_params={"fast_period": 2, "slow_period": 5},
                ),
                PortfolioSleeveSpec(
                    label="US",
                    dataset_id=ds_usd_1d.dataset.id,
                    strategy_id="sma_crossover",
                    strategy_params={"fast_period": 2, "slow_period": 5},
                ),
            ],
        )

    # 3. Calendar mismatch rejection (NSE_CASH vs BSE_CASH)
    with pytest.raises(DomainValidationError, match="exchange calendars"):
        port_svc.run_portfolio_research(
            sess, name="Cal-Mismatch", backtest_run_ids=[bt_inr_1d_a.id, bt_bse_1d.id]
        )

    # 4. Compatible same-currency / same-calendar acceptance + regression across all 5 methods
    for method in PORTFOLIO_METHODS:
        _, pr_ok = port_svc.run_portfolio_research(
            sess,
            name=f"Compat-1d-{method}",
            backtest_run_ids=[bt_inr_1d_a.id, bt_inr_1d_b.id],
            optimization_method=method,
            min_weight=Decimal("0.20"),
            max_weight=Decimal("0.80"),
        )
        assert pr_ok.constraints_json["currency"] == "INR"
        assert pr_ok.constraints_json["timeframe"] == "1d"
        assert pr_ok.constraints_json["calendar_code"] == "NSE_CASH"
        assert pr_ok.constraints_json["periods_per_year"] == 252.0
        assert sum(Decimal(v) for v in pr_ok.weights_json.values()) == Decimal("1.00000000")

    # 5. Intraday common frequency annualization uses 1h NSE periods_per_year (252 * 6.25 = 1575.0)
    _, pr_1h = port_svc.run_portfolio_research(
        sess,
        name="Compat-1h",
        backtest_run_ids=[bt_inr_1h.id, bt_inr_1h_b.id],
        optimization_method="EQUAL_WEIGHT",
    )
    assert pr_1h.constraints_json["timeframe"] == "1h"
    assert pr_1h.constraints_json["periods_per_year"] == 1575.0

    # 6. Missing observation handling: partial overlap excludes non-common dates, never zero-fills
    _, pr_shift = port_svc.run_portfolio_research(
        sess,
        name="Partial-Overlap-Audit",
        backtest_run_ids=[bt_inr_1d_a.id, bt_inr_shift.id],
        optimization_method="EQUAL_WEIGHT",
    )
    assert int(str(pr_shift.constraints_json["excluded_observations_count"])) == 5
    assert int(str(pr_shift.constraints_json["aligned_observations"])) == 39
    assert any("zero-filling" in w for w in pr_shift.warnings_json)

    # 7. Unestablished annualization marks annualized metrics Unavailable instead of defaulting 252
    with patch("backend.research.portfolio_research.compute_periods_per_year", return_value=None):
        _, pr_unann = port_svc.run_portfolio_research(
            sess,
            name="Unreliable-Annualization",
            backtest_run_ids=[bt_inr_1d_a.id, bt_inr_1d_b.id],
            optimization_method="EQUAL_WEIGHT",
        )
        assert pr_unann.constraints_json["periods_per_year"] == "Unavailable"
        assert pr_unann.constraints_json["covariance_scale"] == "PER_BAR_UNANNUALIZED"
        assert pr_unann.in_sample_metrics_json["annualized_return_pct"] == "Unavailable"
        assert pr_unann.in_sample_metrics_json["annualized_volatility_pct"] == "Unavailable"
        assert pr_unann.in_sample_metrics_json["sharpe_ratio"] == "Unavailable"
        assert pr_unann.in_sample_metrics_json["annualization_status"] == "UNAVAILABLE"

        with pytest.raises(DomainValidationError, match="verified annualization"):
            port_svc.run_portfolio_research(
                sess,
                name="MaxSharpe-NoAnn",
                backtest_run_ids=[bt_inr_1d_a.id, bt_inr_1d_b.id],
                optimization_method="MAX_SHARPE",
                risk_free_rate=Decimal("0.05"),
            )

    # 8. Non-finite return / duplicate timestamp rejection
    bad_ts = (
        sess.execute(
            select(BacktestEquityPointModel.bar_timestamp)
            .where(BacktestEquityPointModel.backtest_run_id == bt_inr_1d_b.id)
            .order_by(BacktestEquityPointModel.bar_index.desc())
        )
        .scalars()
        .first()
    )
    assert bad_ts is not None
    bad_pt = BacktestEquityPointModel(
        backtest_run_id=bt_inr_1d_b.id,
        bar_index=999,
        bar_timestamp=bad_ts,  # duplicate timestamp
        position_quantity=Decimal("0"),
        cash_balance=Decimal("100000"),
        market_value=Decimal("0"),
        equity=Decimal("100000"),
        drawdown_amount=Decimal("0"),
        drawdown_pct=Decimal("0"),
        daily_realized_pnl=Decimal("0"),
    )
    sess.add(bad_pt)
    sess.flush()
    with pytest.raises(DomainValidationError, match="duplicate timestamp"):
        port_svc.run_portfolio_research(
            sess,
            name="Dup-TS-Reject",
            backtest_run_ids=[bt_inr_1d_a.id, bt_inr_1d_b.id],
        )


def test_portfolio_persisted_fx_dataset_conversion_and_validation(
    file_db: tuple[sessionmaker[Session], Session],
) -> None:
    """Verify explicit FX base/quote direction validation across all failure & multi-ccy cases."""
    _, sess = file_db
    ds_svc = HistoricalDatasetService()
    bt_engine = BacktestingEngine(settings=_settings())
    port_svc = PortfolioResearchService(settings=_settings())
    inst_svc = InstrumentService()

    # Registration validations for explicit FX metadata
    with pytest.raises(DomainValidationError, match="base_currency and quote_currency"):
        inst_svc.register_instrument(
            sess,
            symbol="BAD_NO_META",
            exchange="NSE",
            region=MarketRegion.INDIA,
            asset_class=AssetClass.FX,
            currency="INR",
            tick_size=Decimal("0.0025"),
            lot_size=Decimal("1"),
            calendar_code="NSE_CASH",
        )
    with pytest.raises(DomainValidationError, match="AssetClass.FX"):
        inst_svc.register_instrument(
            sess,
            symbol="BAD_EQ_META",
            exchange="NSE",
            region=MarketRegion.INDIA,
            asset_class=AssetClass.EQUITY,
            currency="INR",
            tick_size=Decimal("0.05"),
            lot_size=Decimal("1"),
            calendar_code="NSE_CASH",
            base_currency="USD",
            quote_currency="INR",
        )

    inr_inst = _reg_inst(
        sess,
        symbol="ONGC",
        exchange="NSE",
        region=MarketRegion.INDIA,
        currency="INR",
        calendar_code="NSE_CASH",
    )
    usd_inst = _reg_inst(
        sess,
        symbol="USD_GDR",
        exchange="NSE",
        region=MarketRegion.GLOBAL,
        currency="USD",
        calendar_code="NSE_CASH",
    )
    eur_inst = _reg_inst(
        sess,
        symbol="EUR_GDR",
        exchange="NSE",
        region=MarketRegion.GLOBAL,
        currency="EUR",
        calendar_code="NSE_CASH",
    )

    # Valid USD->INR pair & EUR->INR pair
    fx_usdinr = inst_svc.register_instrument(
        sess,
        symbol="USDINR",
        exchange="NSE",
        region=MarketRegion.INDIA,
        asset_class=AssetClass.FX,
        currency="INR",
        base_currency="USD",
        quote_currency="INR",
        tick_size=Decimal("0.0025"),
        lot_size=Decimal("1"),
        calendar_code="NSE_CASH",
    )
    fx_eurinr = inst_svc.register_instrument(
        sess,
        symbol="EURINR",
        exchange="NSE",
        region=MarketRegion.INDIA,
        asset_class=AssetClass.FX,
        currency="INR",
        base_currency="EUR",
        quote_currency="INR",
        tick_size=Decimal("0.0025"),
        lot_size=Decimal("1"),
        calendar_code="NSE_CASH",
    )
    # Reversed INR->USD pair (deceptively named symbol to prove symbol strings are NEVER trusted)
    fx_inrusd_reversed = inst_svc.register_instrument(
        sess,
        symbol="USDINR_MISLEADING",
        exchange="NSE",
        region=MarketRegion.INDIA,
        asset_class=AssetClass.FX,
        currency="USD",
        base_currency="INR",
        quote_currency="USD",
        tick_size=Decimal("0.0001"),
        lot_size=Decimal("1"),
        calendar_code="NSE_CASH",
    )
    # Wrong quote currency pair USD->GBP
    fx_usdgbp = inst_svc.register_instrument(
        sess,
        symbol="USDGBP",
        exchange="NSE",
        region=MarketRegion.GLOBAL,
        asset_class=AssetClass.FX,
        currency="GBP",
        base_currency="USD",
        quote_currency="GBP",
        tick_size=Decimal("0.0001"),
        lot_size=Decimal("1"),
        calendar_code="NSE_CASH",
    )
    # Legacy FX instrument lacking base/quote metadata (insert via ORM to simulate pre-0011 row)
    fx_missing_meta = InstrumentModel(
        symbol="USDINR_LEGACY",
        exchange="NSE",
        region="INDIA",
        asset_class="FX",
        currency="INR",
        base_currency=None,
        quote_currency=None,
        tick_size=Decimal("0.0025"),
        lot_size=Decimal("1"),
        calendar_code="NSE_CASH",
        timezone="Asia/Kolkata",
        segment="CASH",
        is_active=True,
    )
    sess.add(fx_missing_meta)
    sess.flush()

    csv_inr = _synthetic_open_bars_csv(
        sess, calendar_code="NSE_CASH", tz_name="Asia/Kolkata", timeframe="1d", num_bars=45
    )
    csv_usd = _synthetic_open_bars_csv(
        sess,
        calendar_code="NSE_CASH",
        tz_name="Asia/Kolkata",
        timeframe="1d",
        num_bars=45,
        shift_phase=2,
    )
    csv_eur = _synthetic_open_bars_csv(
        sess,
        calendar_code="NSE_CASH",
        tz_name="Asia/Kolkata",
        timeframe="1d",
        num_bars=45,
        amplitude=Decimal("5"),
        shift_phase=4,
    )
    csv_fx_a = _synthetic_open_bars_csv(
        sess,
        calendar_code="NSE_CASH",
        tz_name="Asia/Kolkata",
        timeframe="1d",
        num_bars=45,
        amplitude=Decimal("0.5"),
        shift_phase=1,
    )
    csv_fx_b = _synthetic_open_bars_csv(
        sess,
        calendar_code="NSE_CASH",
        tz_name="Asia/Kolkata",
        timeframe="1d",
        num_bars=45,
        amplitude=Decimal("0.7"),
        shift_phase=3,
    )

    ds_inr = ds_svc.import_csv_dataset(
        sess,
        instrument_id=inr_inst.id,
        timeframe="1d",
        csv_text=csv_inr,
        source="synthetic_fx_test",
        license_note="Synthetic INR equity fixture.",
    )
    ds_usd = ds_svc.import_csv_dataset(
        sess,
        instrument_id=usd_inst.id,
        timeframe="1d",
        csv_text=csv_usd,
        source="synthetic_fx_test",
        license_note="Synthetic USD equity fixture.",
    )
    ds_eur = ds_svc.import_csv_dataset(
        sess,
        instrument_id=eur_inst.id,
        timeframe="1d",
        csv_text=csv_eur,
        source="synthetic_fx_test",
        license_note="Synthetic EUR equity fixture.",
    )
    ds_usdinr = ds_svc.import_csv_dataset(
        sess,
        instrument_id=fx_usdinr.id,
        timeframe="1d",
        csv_text=csv_fx_a,
        source="synthetic_fx_test",
        license_note="Synthetic USDINR FX fixture.",
    )
    ds_eurinr = ds_svc.import_csv_dataset(
        sess,
        instrument_id=fx_eurinr.id,
        timeframe="1d",
        csv_text=csv_fx_b,
        source="synthetic_fx_test",
        license_note="Synthetic EURINR FX fixture.",
    )
    ds_rev = ds_svc.import_csv_dataset(
        sess,
        instrument_id=fx_inrusd_reversed.id,
        timeframe="1d",
        csv_text=csv_fx_a,
        source="synthetic_fx_test",
        license_note="Synthetic reversed FX fixture.",
    )
    ds_usdgbp = ds_svc.import_csv_dataset(
        sess,
        instrument_id=fx_usdgbp.id,
        timeframe="1d",
        csv_text=csv_fx_a,
        source="synthetic_fx_test",
        license_note="Synthetic wrong quote FX fixture.",
    )
    ds_missing = ds_svc.import_csv_dataset(
        sess,
        instrument_id=fx_missing_meta.id,
        timeframe="1d",
        csv_text=csv_fx_a,
        source="synthetic_fx_test",
        license_note="Synthetic missing metadata FX fixture.",
    )
    sess.commit()

    bt_inr = bt_engine.run_backtest(
        sess,
        dataset_id=ds_inr.dataset.id,
        strategy_id="sma_crossover",
        strategy_params={"fast_period": 2, "slow_period": 5},
        initial_capital=Decimal("100000"),
    )
    bt_usd = bt_engine.run_backtest(
        sess,
        dataset_id=ds_usd.dataset.id,
        strategy_id="ema_crossover",
        strategy_params={"fast_period": 2, "slow_period": 6},
        initial_capital=Decimal("100000"),
    )
    from datetime import date as _date

    from backend.storage.models.orders_and_audit import FeeScheduleModel

    sess.add(
        FeeScheduleModel(
            schedule_code="EU_GLOBAL_EQ_EST_2026",
            name="Test EUR Equity Schedule",
            region="GLOBAL",
            exchange="NSE",
            segment="CASH",
            currency="EUR",
            effective_from=_date(2026, 1, 1),
            effective_to=None,
            is_estimate=True,
            commission_bps=Decimal("1"),
            commission_flat=Decimal("0"),
            min_commission=Decimal("1.00"),
            stt_buy_bps=Decimal("0"),
            stt_sell_bps=Decimal("0"),
            exchange_txn_bps=Decimal("0"),
            sebi_turnover_bps=Decimal("0"),
            stamp_duty_buy_bps=Decimal("0"),
            gst_on_charges_bps=Decimal("0"),
            sec_sell_bps=Decimal("0"),
            notes="Test EUR fee schedule",
        )
    )
    sess.flush()

    bt_eur = bt_engine.run_backtest(
        sess,
        dataset_id=ds_eur.dataset.id,
        strategy_id="rsi_threshold",
        strategy_params={"rsi_period": 4, "oversold": "45", "overbought": "55"},
        initial_capital=Decimal("100000"),
    )
    sess.commit()

    # 1. Valid USD->INR conversion
    exp_fx, pr_fx = port_svc.run_portfolio_research(
        sess,
        name="FX-Valid-USD-INR",
        backtest_run_ids=[bt_inr.id, bt_usd.id],
        target_currency="INR",
        fx_dataset_by_currency={"USD": ds_usdinr.dataset.id},
        optimization_method="MIN_VARIANCE",
        min_weight=Decimal("0.20"),
        max_weight=Decimal("0.80"),
    )
    assert pr_fx.constraints_json["currency"] == "INR"
    assert pr_fx.constraints_json["fx_conversion_policy"] == "PERSISTED_FX_DATASETS_TO_INR"
    fx_used = pr_fx.constraints_json["fx_datasets_used"]
    assert len(fx_used) == 1  # type: ignore[arg-type]
    assert fx_used[0]["fx_pair"] == "USD/INR"  # type: ignore[index]
    assert fx_used[0]["conversion_direction"] == "USD->INR"  # type: ignore[index]
    assert exp_fx.assumptions_json["fx_datasets_used"] == fx_used

    # 2. Reversed INR/USD pair MUST fail closed (even with misleading symbol)
    with pytest.raises(DomainValidationError, match="Reversed FX currency pair"):
        port_svc.run_portfolio_research(
            sess,
            name="FX-Reversed-Reject",
            backtest_run_ids=[bt_inr.id, bt_usd.id],
            target_currency="INR",
            fx_dataset_by_currency={"USD": ds_rev.dataset.id},
        )

    # 3. Incorrect base currency (EUR/INR supplied for USD->INR) fails closed
    with pytest.raises(DomainValidationError, match="Incorrect FX base currency"):
        port_svc.run_portfolio_research(
            sess,
            name="FX-WrongBase-Reject",
            backtest_run_ids=[bt_inr.id, bt_usd.id],
            target_currency="INR",
            fx_dataset_by_currency={"USD": ds_eurinr.dataset.id},
        )

    # 4. Incorrect quote currency (USD/GBP supplied for USD->INR) fails closed
    with pytest.raises(DomainValidationError, match="Incorrect FX quote currency"):
        port_svc.run_portfolio_research(
            sess,
            name="FX-WrongQuote-Reject",
            backtest_run_ids=[bt_inr.id, bt_usd.id],
            target_currency="INR",
            fx_dataset_by_currency={"USD": ds_usdgbp.dataset.id},
        )

    # 5. Legacy FX metadata missing base/quote MUST fail closed (never infer from symbol)
    with pytest.raises(DomainValidationError, match="lacks explicit base_currency/quote_currency"):
        port_svc.run_portfolio_research(
            sess,
            name="FX-MissingMeta-Reject",
            backtest_run_ids=[bt_inr.id, bt_usd.id],
            target_currency="INR",
            fx_dataset_by_currency={"USD": ds_missing.dataset.id},
        )

    # 6. Multiple source currencies (INR + USD + EUR -> INR) via separate FX datasets
    _, pr_multi_fx = port_svc.run_portfolio_research(
        sess,
        name="FX-MultiSource-USD-EUR-to-INR",
        backtest_run_ids=[bt_inr.id, bt_usd.id, bt_eur.id],
        target_currency="INR",
        fx_dataset_by_currency={"USD": ds_usdinr.dataset.id, "EUR": ds_eurinr.dataset.id},
        optimization_method="RISK_PARITY",
        min_weight=Decimal("0.15"),
        max_weight=Decimal("0.60"),
    )
    used_multi = pr_multi_fx.constraints_json["fx_datasets_used"]
    assert isinstance(used_multi, list)
    assert {entry["conversion_direction"] for entry in used_multi} == {
        "USD->INR",
        "EUR->INR",
    }
    assert sum(Decimal(v) for v in pr_multi_fx.weights_json.values()) == Decimal("1.00000000")

    # Non-FX instrument also still rejected
    with pytest.raises(DomainValidationError, match="non-FX instrument"):
        port_svc.run_portfolio_research(
            sess,
            name="FX-NonFX-Reject",
            backtest_run_ids=[bt_inr.id, bt_usd.id],
            target_currency="INR",
            fx_dataset_by_currency={"USD": ds_inr.dataset.id},
        )
