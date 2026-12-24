"""Phase 5.4 independent reference cross-validation, property invariants, and scale benchmarks."""

from collections.abc import Generator
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
import math
from pathlib import Path
import time as time_mod
import tracemalloc
from typing import cast
import uuid
from zoneinfo import ZoneInfo

import numpy as np
import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session, sessionmaker

from backend.backtesting.engine import BacktestingEngine
from backend.backtesting.metrics import (
    ClosedTradeRecord,
    EquityBarRecord,
    compute_backtest_metrics,
)
from backend.core.config import Settings
from backend.core.domain import AssetClass, MarketRegion
from backend.core.exceptions import DomainValidationError
from backend.core.money import ZERO
from backend.execution.fees import FeeScheduleService
from backend.market_data.calendars import MarketCalendarService
from backend.market_data.datasets import HistoricalDatasetService
from backend.market_data.instruments import InstrumentService
from backend.research.optimizer import ParameterAxisSpec, StrategyOptimizationService
from backend.research.portfolio_research import (
    PortfolioResearchService,
    _portfolio_window_metrics,
    project_onto_bounded_simplex,
)
from backend.research.robustness import (
    RobustnessAnalysisService,
    _compute_cscv_pbo,
    _compute_deflated_sharpe_ratio,
)
from backend.research.walk_forward import WalkForwardService
from backend.storage.base import Base
from backend.storage.models.instruments import InstrumentModel
from backend.storage.models.research import (
    BacktestEquityPointModel,
    BacktestRunModel,
    HistoricalDatasetModel,
)
from tests.reference.quant_reference import (
    RefEquityPoint,
    RefTrade,
    build_reference_datasets,
    reference_backtest_metrics,
    reference_circular_block_resample,
    reference_cscv_pbo,
    reference_deflated_sharpe_ratio,
    reference_effective_num_sleeves,
    reference_max_sharpe_weights,
    reference_min_variance_weights,
    reference_portfolio_analytics,
    reference_risk_parity_weights,
    reference_sensitivity_fragile,
    reference_walk_forward_oos_compounding,
)


@pytest.fixture()
def p54_db(tmp_path: Path) -> Generator[tuple[sessionmaker[Session], Session], None, None]:
    """Create isolated file-backed SQLite DB for Phase 5.4 verification tests."""
    db_file = tmp_path / "phase5_4_verify.db"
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


def _to_prod_records(
    initial: Decimal,
    ref_pts: list[RefEquityPoint],
    ref_trades: list[RefTrade],
) -> tuple[list[EquityBarRecord], list[ClosedTradeRecord]]:
    peak = initial
    prod_pts: list[EquityBarRecord] = []
    for idx, pt in enumerate(ref_pts):
        peak = max(peak, pt.equity)
        dd_amt = max(ZERO, peak - pt.equity)
        dd_pct = ((dd_amt / peak) * Decimal("100")) if peak > ZERO else ZERO
        prod_pts.append(
            EquityBarRecord(
                bar_index=idx,
                bar_timestamp=pt.timestamp,
                position_quantity=ZERO,
                cash_balance=pt.equity,
                market_value=ZERO,
                equity=pt.equity,
                drawdown_amount=dd_amt,
                drawdown_pct=dd_pct,
                daily_realized_pnl=ZERO,
            )
        )

    t0 = ref_pts[0].timestamp
    prod_trades = [
        ClosedTradeRecord(
            entry_bar_index=0,
            exit_bar_index=1,
            entry_timestamp=t0,
            exit_timestamp=t0 + timedelta(days=1),
            quantity=Decimal("10"),
            entry_price=Decimal("100"),
            exit_price=Decimal("110"),
            gross_pnl=tr.net_pnl,
            fees_and_taxes=ZERO,
            slippage_cost=ZERO,
            net_pnl=tr.net_pnl,
            return_pct=ZERO,
            holding_bars=1,
            holding_seconds=86400,
            entry_reason="REF",
            exit_reason="REF",
        )
        for tr in ref_trades
    ]
    return prod_pts, prod_trades


def _assert_metric_parity(
    prod: dict[str, object],
    ref: dict[str, float | int | None],
    *,
    rel_tol: float = 1e-6,
) -> None:
    keys = (
        "total_return_pct",
        "cagr_pct",
        "annualized_return_pct",
        "annualized_volatility_pct",
        "sharpe_ratio",
        "sortino_ratio",
        "calmar_ratio",
        "recovery_factor",
        "max_drawdown_pct",
        "max_drawdown_amount",
        "win_rate_pct",
        "profit_factor",
        "expectancy",
    )
    for k in keys:
        pv = prod.get(k)
        rv = ref.get(k)
        if rv is None:
            assert pv is None, f"Expected None for {k}, got {pv}"
        else:
            assert pv is not None, f"Expected {rv} for {k}, got None"
            assert float(str(pv)) == pytest.approx(float(rv), rel=rel_tol, abs=1e-7), k
    assert prod["max_drawdown_duration_bars"] == ref["max_drawdown_duration_bars"]
    assert float(str(prod["max_drawdown_duration_hours"])) == pytest.approx(
        float(ref["max_drawdown_duration_hours"] or 0.0), abs=1e-5
    )


def test_phase5_4_independent_reference_datasets_metrics_parity() -> None:
    """Cross-check production compute_backtest_metrics against isolated reference formulas."""
    datasets = build_reference_datasets()

    for ds_name in (
        "profitable",
        "losing",
        "constant_zero",
        "constant_positive",
        "large_drawdown",
        "irregular",
    ):
        ds = datasets[ds_name]
        init_cap = ds["initial"]
        assert isinstance(init_cap, Decimal)
        ref_pts = cast(list[RefEquityPoint], ds["points"])
        ref_trades = list(cast(tuple[RefTrade, ...] | list[RefTrade], ds["trades"]))
        prod_pts, prod_trades = _to_prod_records(init_cap, ref_pts, ref_trades)

        for tf, sess_mins, rf in (
            ("1d", 390, Decimal("0")),
            ("1d", 375, Decimal("0.06")),
            ("15m", 375, Decimal("0.05")),
        ):
            prod_m = compute_backtest_metrics(
                initial_capital=init_cap,
                timeframe=tf,
                equity_points=prod_pts,
                trades=prod_trades,
                total_transaction_costs=ZERO,
                total_slippage_cost=ZERO,
                risk_rejections_count=0,
                ambiguous_ohlc_count=0,
                partial_fills_count=0,
                daily_realized_pnls=(),
                risk_free_rate=rf,
                session_minutes_per_day=sess_mins,
            )
            ref_m = reference_backtest_metrics(
                initial_capital=init_cap,
                equity_points=ref_pts,
                trades=ref_trades,
                timeframe=tf,
                risk_free_rate=rf,
                session_minutes_per_day=sess_mins,
            )
            _assert_metric_parity(prod_m, ref_m)

            if ds_name == "irregular":
                notes = prod_m["insufficient_data_notes"]
                assert isinstance(notes, list)
                assert any("irregular observation intervals" in str(n).lower() for n in notes)

    # Insufficient observation (< 3 bars) & unsupported timeframe checks
    prof = datasets["profitable"]
    prof_init = cast(Decimal, prof["initial"])
    prof_pts = cast(list[RefEquityPoint], prof["points"])
    pts_two, _ = _to_prod_records(prof_init, prof_pts[:2], [])
    insuff_m = compute_backtest_metrics(
        initial_capital=Decimal("100000"),
        timeframe="1d",
        equity_points=pts_two,
        trades=(),
        total_transaction_costs=ZERO,
        total_slippage_cost=ZERO,
        risk_rejections_count=0,
        ambiguous_ohlc_count=0,
        partial_fills_count=0,
        daily_realized_pnls=(),
    )
    assert insuff_m["sharpe_ratio"] is None
    assert insuff_m["sortino_ratio"] is None
    assert insuff_m["annualized_volatility_pct"] is None

    # Invalid numerical inputs fail safely via DomainValidationError
    with pytest.raises(DomainValidationError, match="initial_capital"):
        compute_backtest_metrics(
            initial_capital=ZERO,
            timeframe="1d",
            equity_points=(),
            trades=(),
            total_transaction_costs=ZERO,
            total_slippage_cost=ZERO,
            risk_rejections_count=0,
            ambiguous_ohlc_count=0,
            partial_fills_count=0,
            daily_realized_pnls=(),
        )
    bad_pts = [
        EquityBarRecord(
            bar_index=0,
            bar_timestamp=datetime(2026, 3, 2, tzinfo=UTC),
            position_quantity=ZERO,
            cash_balance=Decimal("NaN"),
            market_value=ZERO,
            equity=Decimal("NaN"),
            drawdown_amount=ZERO,
            drawdown_pct=ZERO,
            daily_realized_pnl=ZERO,
        )
    ]
    with pytest.raises(DomainValidationError, match="non-finite"):
        compute_backtest_metrics(
            initial_capital=Decimal("100000"),
            timeframe="1d",
            equity_points=bad_pts,
            trades=(),
            total_transaction_costs=ZERO,
            total_slippage_cost=ZERO,
            risk_rejections_count=0,
            ambiguous_ohlc_count=0,
            partial_fills_count=0,
            daily_realized_pnls=(),
        )
    backwards_pts = [
        EquityBarRecord(
            bar_index=0,
            bar_timestamp=datetime(2026, 3, 5, tzinfo=UTC),
            position_quantity=ZERO,
            cash_balance=Decimal("100000"),
            market_value=ZERO,
            equity=Decimal("100000"),
            drawdown_amount=ZERO,
            drawdown_pct=ZERO,
            daily_realized_pnl=ZERO,
        ),
        EquityBarRecord(
            bar_index=1,
            bar_timestamp=datetime(2026, 3, 4, tzinfo=UTC),
            position_quantity=ZERO,
            cash_balance=Decimal("101000"),
            market_value=ZERO,
            equity=Decimal("101000"),
            drawdown_amount=ZERO,
            drawdown_pct=ZERO,
            daily_realized_pnl=ZERO,
        ),
    ]
    with pytest.raises(DomainValidationError, match="strictly increasing"):
        compute_backtest_metrics(
            initial_capital=Decimal("100000"),
            timeframe="1d",
            equity_points=backwards_pts,
            trades=(),
            total_transaction_costs=ZERO,
            total_slippage_cost=ZERO,
            risk_rejections_count=0,
            ambiguous_ohlc_count=0,
            partial_fills_count=0,
            daily_realized_pnls=(),
        )


def _persist_synthetic_backtest_from_returns(
    session: Session,
    inst: InstrumentModel,
    returns: np.ndarray,
    *,
    timestamps: list[datetime] | None = None,
    timeframe: str = "1d",
) -> BacktestRunModel:
    """Persist deterministic BacktestRunModel equity path directly for isolated math validation."""
    n_rets = len(returns)
    ts_list = timestamps or [
        datetime(2026, 1, 2, 9, 15, tzinfo=ZoneInfo(inst.timezone)).astimezone(UTC)
        + timedelta(days=k)
        for k in range(n_rets + 1)
    ]
    next_ver = (
        sess_max := session.execute(
            select(func.max(HistoricalDatasetModel.version)).where(
                HistoricalDatasetModel.instrument_id == inst.id,
                HistoricalDatasetModel.timeframe == timeframe,
            )
        ).scalar_one_or_none()
    )
    ds_version = (int(next_ver) + 1) if next_ver is not None else 1
    _ = sess_max
    ds = HistoricalDatasetModel(
        instrument_id=inst.id,
        exchange=inst.exchange,
        symbol=inst.symbol,
        timeframe=timeframe,
        version=ds_version,
        dataset_tag=f"p54_ref_{inst.symbol}_{uuid.uuid4().hex[:8]}",
        source="synthetic_phase54_reference",
        license_note="Synthetic Phase 5.4 mathematical verification fixture only.",
        is_adjusted=False,
        status="VALID",
        record_count=len(ts_list),
        accepted_count=len(ts_list),
        rejected_count=0,
        missing_bars_count=0,
        start_timestamp=ts_list[0],
        end_timestamp=ts_list[-1],
        source_timezone=inst.timezone,
        normalized_timezone="UTC",
        checksum_sha256=uuid.uuid4().hex * 2,
        validation_report={},
    )
    session.add(ds)
    session.flush()

    eq = 100000.0
    eq_vals = [eq]
    for r in returns:
        eq = eq * (1.0 + float(r))
        eq_vals.append(eq)

    run = BacktestRunModel(
        dataset_id=ds.id,
        dataset_version=ds.version,
        dataset_checksum_sha256=ds.checksum_sha256,
        instrument_id=inst.id,
        strategy_id=f"ref_{inst.symbol.lower()}",
        strategy_version="1.0.0",
        strategy_params={},
        timeframe=timeframe,
        start_timestamp=ts_list[0],
        end_timestamp=ts_list[-1],
        initial_capital=Decimal("100000.00"),
        final_equity=Decimal(f"{eq_vals[-1]:.8f}"),
        fee_schedule_code="IN_NSE_EQ_DELIVERY_EST_2026",
        fee_schedule_snapshot={},
        slippage_bps=ZERO,
        volume_impact_bps=ZERO,
        max_participation_rate=Decimal("0.10"),
        session_minutes_per_day=375,
        risk_config={},
        gap_policy="REJECT_INCOMPLETE",
        execution_model="PHASE5_4_REF",
        risk_free_rate=ZERO,
        metrics={},
        assumptions={},
        engine_version="5.4-ref",
        status="SUCCEEDED",
        created_at=datetime.now(UTC),
    )
    session.add(run)
    session.flush()

    peak = 100000.0
    for idx, (ts, e_val) in enumerate(zip(ts_list, eq_vals, strict=True)):
        peak = max(peak, e_val)
        dd_amt = max(0.0, peak - e_val)
        dd_pct = (dd_amt / peak) * 100.0 if peak > 0 else 0.0
        session.add(
            BacktestEquityPointModel(
                backtest_run_id=run.id,
                bar_index=idx,
                bar_timestamp=ts,
                position_quantity=ZERO,
                cash_balance=Decimal(f"{e_val:.8f}"),
                market_value=ZERO,
                equity=Decimal(f"{e_val:.8f}"),
                drawdown_amount=Decimal(f"{dd_amt:.8f}"),
                drawdown_pct=Decimal(f"{dd_pct:.8f}"),
                daily_realized_pnl=ZERO,
            )
        )
    session.flush()
    return run


def test_phase5_4_independent_portfolio_matrix_and_edge_cases(
    p54_db: tuple[sessionmaker[Session], Session],
) -> None:
    """Cross-verify portfolio covariance, correlation, risk parity, min-var, and gaps."""
    _, sess = p54_db
    inst_svc = InstrumentService()
    assets = [
        inst_svc.register_instrument(
            sess,
            symbol=sym,
            exchange="NSE",
            region=MarketRegion.INDIA,
            asset_class=AssetClass.EQUITY,
            currency="INR",
            tick_size=Decimal("0.05"),
            lot_size=Decimal("1"),
            calendar_code="NSE_CASH",
        )
        for sym in ("AST1", "AST2", "AST3", "USD1")
    ]
    # Reassign last instrument to USD cleanly via separate registration
    usd_inst = inst_svc.register_instrument(
        sess,
        symbol="AAPL_G",
        exchange="GLOBAL",
        region=MarketRegion.GLOBAL,
        asset_class=AssetClass.EQUITY,
        currency="USD",
        tick_size=Decimal("0.01"),
        lot_size=Decimal("1"),
        calendar_code="NSE_CASH",
    )

    datasets = build_reference_datasets()
    mat = datasets["multi_asset_matrix"]["matrix"]
    assert isinstance(mat, np.ndarray)

    bt1 = _persist_synthetic_backtest_from_returns(sess, assets[0], mat[:, 0])
    bt2 = _persist_synthetic_backtest_from_returns(sess, assets[1], mat[:, 1])
    bt3 = _persist_synthetic_backtest_from_returns(sess, assets[2], mat[:, 2])
    sess.commit()

    port_svc = PortfolioResearchService(settings=Settings(_env_file=None))
    rf_rate = Decimal("0.05")
    _, pr_mv = port_svc.run_portfolio_research(
        sess,
        name="P54-MultiAsset-MinVar",
        backtest_run_ids=[bt1.id, bt2.id, bt3.id],
        optimization_method="MIN_VARIANCE",
        estimation_ratio=Decimal("0.60"),
        min_weight=Decimal("0.05"),
        max_weight=Decimal("0.80"),
        risk_free_rate=rf_rate,
    )

    split_idx = max(10, int(mat.shape[0] * 0.60))
    est_mat = mat[:split_idx, :]
    labels = sorted(pr_mv.weights_json.keys(), key=lambda x: int(x.split("#")[1].split("(")[0]))
    w_prod = np.asarray([float(pr_mv.weights_json[lbl]) for lbl in labels], dtype=float)

    # Note backtest equity points quantized to 8 decimals -> match returns read from DB
    actual_est_mat = est_mat
    ref_ann = reference_portfolio_analytics(
        actual_est_mat,
        w_prod,
        periods_per_year=252.0,
        risk_free_rate=float(rf_rate),
    )

    # Check covariance & correlation parity + negative correlation detection (AST1 vs AST2)
    ref_cov = ref_ann["covariance"]
    ref_corr = ref_ann["correlation"]
    assert isinstance(ref_cov, np.ndarray) and isinstance(ref_corr, np.ndarray)
    for i, li in enumerate(labels):
        cov_row = cast(dict[str, object], pr_mv.covariance_matrix_json[li])
        corr_row = cast(dict[str, object], pr_mv.correlation_matrix_json[li])
        for j, lj in enumerate(labels):
            assert float(str(cov_row[lj])) == pytest.approx(float(ref_cov[i, j]), abs=1e-4)
            assert float(str(corr_row[lj])) == pytest.approx(float(ref_corr[i, j]), abs=1e-4)
    first_corr_row = cast(dict[str, object], pr_mv.correlation_matrix_json[labels[0]])
    assert float(str(first_corr_row[labels[1]])) < -0.5

    # Compare Min-Variance weights vs independent reference solver
    ref_w_mv = reference_min_variance_weights(ref_cov, min_w=0.05, max_w=0.80)
    assert np.allclose(w_prod, ref_w_mv, atol=1e-4)

    # Verify Risk-Parity, Max-Sharpe, Equal-Weight, and effective_num_sleeves parity
    _, pr_rp = port_svc.run_portfolio_research(
        sess,
        name="P54-MultiAsset-RiskParity",
        backtest_run_ids=[bt1.id, bt2.id, bt3.id],
        optimization_method="RISK_PARITY",
        estimation_ratio=Decimal("0.60"),
        min_weight=Decimal("0.05"),
        max_weight=Decimal("0.80"),
        risk_free_rate=rf_rate,
    )
    w_rp_prod = np.asarray([float(pr_rp.weights_json[lbl]) for lbl in labels], dtype=float)
    ref_w_rp = reference_risk_parity_weights(ref_cov, min_w=0.05, max_w=0.80)
    assert np.allclose(w_rp_prod, ref_w_rp, atol=1e-3)

    _, pr_ms = port_svc.run_portfolio_research(
        sess,
        name="P54-MultiAsset-MaxSharpe",
        backtest_run_ids=[bt1.id, bt2.id, bt3.id],
        optimization_method="MAX_SHARPE",
        estimation_ratio=Decimal("0.60"),
        min_weight=Decimal("0.05"),
        max_weight=Decimal("0.80"),
        risk_free_rate=rf_rate,
    )
    w_ms_prod = np.asarray([float(pr_ms.weights_json[lbl]) for lbl in labels], dtype=float)
    ref_w_ms = reference_max_sharpe_weights(
        est_mat, ref_cov, min_w=0.05, max_w=0.80, risk_free_rate=float(rf_rate)
    )
    assert np.allclose(w_ms_prod, ref_w_ms, atol=1e-3)

    _, pr_ew = port_svc.run_portfolio_research(
        sess,
        name="P54-MultiAsset-EqualWeight",
        backtest_run_ids=[bt1.id, bt2.id, bt3.id],
        optimization_method="EQUAL_WEIGHT",
        estimation_ratio=Decimal("0.60"),
        min_weight=Decimal("0.05"),
        max_weight=Decimal("0.80"),
    )
    w_ew_prod = np.asarray([float(pr_ew.weights_json[lbl]) for lbl in labels], dtype=float)
    assert np.allclose(w_ew_prod, np.full(3, 1.0 / 3.0), atol=1e-4)
    assert float(str(pr_ew.in_sample_metrics_json["effective_num_sleeves"])) == pytest.approx(
        reference_effective_num_sleeves(w_ew_prod), abs=1e-6
    )

    # Verify diversification ratio, HHI, effective N, Sharpe, and risk contributions parity
    div_r = ref_ann["diversification_ratio"]
    hhi_r = ref_ann["hhi"]
    sh_r = ref_ann["sharpe_ratio"]
    assert isinstance(div_r, float) and isinstance(hhi_r, float) and isinstance(sh_r, float)
    assert float(str(pr_mv.in_sample_metrics_json["diversification_ratio"])) == pytest.approx(
        div_r, abs=1e-4
    )
    assert float(str(pr_mv.in_sample_metrics_json["concentration_hhi"])) == pytest.approx(
        hhi_r, abs=1e-6
    )
    assert float(str(pr_mv.in_sample_metrics_json["effective_num_sleeves"])) == pytest.approx(
        reference_effective_num_sleeves(w_prod), abs=1e-6
    )
    assert float(str(pr_mv.in_sample_metrics_json["sharpe_ratio"])) == pytest.approx(sh_r, abs=1e-3)
    ref_rc = ref_ann["risk_contributions_pct"]
    assert isinstance(ref_rc, np.ndarray)
    prod_rc = np.asarray([float(pr_mv.risk_contributions_json[lbl]) for lbl in labels])
    assert np.allclose(prod_rc, ref_rc, atol=0.05)

    # Perfectly correlated collinear matrix records regularization transformation delta cleanly
    bt1_dup = _persist_synthetic_backtest_from_returns(sess, assets[3], mat[:, 0])
    sess.commit()
    _, pr_col = port_svc.run_portfolio_research(
        sess,
        name="P54-Collinear",
        backtest_run_ids=[bt1.id, bt1_dup.id, bt3.id],
        optimization_method="EQUAL_WEIGHT",
    )
    col_labels = sorted(
        pr_col.weights_json.keys(), key=lambda x: int(x.split("#")[1].split("(")[0])
    )
    col_corr_row = cast(dict[str, object], pr_col.correlation_matrix_json[col_labels[0]])
    assert float(str(col_corr_row[col_labels[1]])) == pytest.approx(1.0, abs=1e-6)
    diag = pr_col.constraints_json["covariance_diagnostics"]
    assert isinstance(diag, dict)
    assert diag["regularization_applied"] is True
    assert float(str(diag["ridge_epsilon_added"])) == pytest.approx(1e-10)
    assert "frobenius_repair_delta" in diag

    # Missing timestamps excluded strictly via inner join without zero-filling
    t_sub = [
        datetime(2026, 1, 2, 9, 15, tzinfo=ZoneInfo("Asia/Kolkata")).astimezone(UTC)
        + timedelta(days=k)
        for k in range(25)
        if k != 10
    ]
    bt_missing = _persist_synthetic_backtest_from_returns(
        sess, assets[3], mat[:-1, 1], timestamps=t_sub
    )
    sess.commit()
    exp_miss, pr_miss = port_svc.run_portfolio_research(
        sess,
        name="P54-MissingGap",
        backtest_run_ids=[bt1.id, bt_missing.id],
        optimization_method="EQUAL_WEIGHT",
    )
    assert int(str(pr_miss.constraints_json["excluded_observations_count"])) >= 1
    assert any("inner join" in w.lower() for w in (exp_miss.warnings_json or []))

    # Mixed currency without FX dataset rejected
    bt_usd = _persist_synthetic_backtest_from_returns(sess, usd_inst, mat[:, 0])
    sess.commit()
    with pytest.raises(DomainValidationError, match="mixed-currency"):
        port_svc.run_portfolio_research(
            sess,
            name="P54-MixedCcy-Reject",
            backtest_run_ids=[bt1.id, bt_usd.id],
        )

    # Zero-volatility sleeve handled cleanly with explicit diagnostic disclosure
    bt_zero_vol = _persist_synthetic_backtest_from_returns(sess, assets[3], np.zeros(24))
    sess.commit()
    _, pr_zv = port_svc.run_portfolio_research(
        sess,
        name="P54-ZeroVolSleeve",
        backtest_run_ids=[bt1.id, bt_zero_vol.id],
        optimization_method="RISK_PARITY",
        min_weight=Decimal("0.05"),
        max_weight=Decimal("0.95"),
    )
    zv_diag = pr_zv.constraints_json["covariance_diagnostics"]
    assert isinstance(zv_diag, dict)
    assert len(cast(list[object], zv_diag["near_zero_variance_sleeves"])) == 1
    assert sum(Decimal(str(v)) for v in pr_zv.weights_json.values()) == Decimal("1.00000000")

    # Incompatible timeframe frequencies (1d vs 1h) fail closed cleanly
    bt_hourly = _persist_synthetic_backtest_from_returns(sess, assets[3], mat[:, 0], timeframe="1h")
    sess.commit()
    with pytest.raises(DomainValidationError, match="timeframe"):
        port_svc.run_portfolio_research(
            sess,
            name="P54-IncompatibleTF-Reject",
            backtest_run_ids=[bt1.id, bt_hourly.id],
        )

    # Compounding overflow guard in _portfolio_window_metrics returns Unavailable safely
    huge_rets = np.asarray([500.0] * 150, dtype=float)
    overflow_m = _portfolio_window_metrics(huge_rets, periods_per_year=252.0)
    assert overflow_m["total_return_pct"] == "Unavailable"


def test_phase5_4_independent_statistical_robustness_cross_validation(
    p54_db: tuple[sessionmaker[Session], Session],
) -> None:
    """Cross-verify DSR, CSCV PBO, bootstrap, and outlier safety against reference layer."""
    _, sess = p54_db
    rob = RobustnessAnalysisService(settings=Settings(_env_file=None))

    rng = np.random.default_rng(404)
    rets = rng.normal(0.0015, 0.012, size=60)
    prod_dsr = _compute_deflated_sharpe_ratio(rets, num_trials=12, periods_per_year=252.0)
    ref_dsr = reference_deflated_sharpe_ratio(rets.tolist(), num_trials=12)
    assert prod_dsr["status"] == "COMPUTED" and ref_dsr is not None
    assert float(str(prod_dsr["deflated_sharpe_ratio"])) == pytest.approx(ref_dsr, abs=1e-6)

    # Cross-check CSCV PBO with mixed zero-variance trial against independent reference
    wave_a = [0.012 * math.sin(k * 0.45) + 0.003 for k in range(32)]
    wave_b = [-0.015 * math.sin(k * 0.45) + 0.001 for k in range(32)]
    wave_c = [0.008 * math.cos(k * 0.35) + 0.0015 for k in range(32)]
    flat_d = [0.0] * 32
    mat_pbo = np.asarray([wave_a, wave_b, wave_c, flat_d], dtype=float)
    prod_pbo = _compute_cscv_pbo(mat_pbo, num_partitions=4)
    ref_pbo = reference_cscv_pbo(mat_pbo, num_partitions=4)
    assert prod_pbo["status"] == "COMPUTED" and ref_pbo is not None
    assert float(str(prod_pbo["pbo"])) == pytest.approx(ref_pbo, abs=1e-8)

    # Extreme outlier compounding overflow cleanly rejected
    with pytest.raises(DomainValidationError, match="overflowed"):
        rob.run_monte_carlo(
            sess,
            name="P54-MC-Overflow",
            bar_returns=[Decimal("50")] * 200,
            simulations=50,
            resample_mode="RETURNS",
        )

    # Even below MIN_BOOTSTRAP_TRADES sample threshold, NaN input must fail safely
    with pytest.raises(DomainValidationError, match="non-finite"):
        rob.run_bootstrap(
            sess,
            name="P54-Boot-NaN-Small",
            trade_pnls=[Decimal("10"), Decimal("NaN")],
            resamples=100,
        )

    # Circular moving-block bootstrap & MC parity against pure-loop wraparound reference
    blk_rets = [Decimal(f"{x:.6f}") for x in rng.normal(0.001, 0.015, size=36)]
    blk_arr = np.asarray([float(x) for x in blk_rets], dtype=float)
    ref_blk_samp = reference_circular_block_resample(blk_arr, num_draws=200, block_size=5, seed=77)
    ref_paths = 100000.0 * np.cumprod(np.clip(1.0 + ref_blk_samp, 1e-6, None), axis=1)
    ref_term_rets = ((ref_paths[:, -1] - 100000.0) / 100000.0) * 100.0

    _, rob_mc_blk = rob.run_monte_carlo(
        sess,
        name="P54-MC-CircularBlock",
        bar_returns=blk_rets,
        simulations=200,
        block_size=5,
        resample_mode="RETURNS",
        random_seed=77,
    )
    mc_dist = cast(dict[str, object], rob_mc_blk.results_json["return_simulation"])
    mc_pcts = cast(dict[str, object], mc_dist["return_pct_distribution"])
    assert float(str(mc_pcts["p50"])) == pytest.approx(
        float(np.percentile(ref_term_rets, 50.0)), abs=0.05
    )

    _, rob_boot_blk = rob.run_bootstrap(
        sess,
        name="P54-Boot-CircularBlock",
        bar_returns=blk_rets,
        resamples=200,
        block_size=5,
        random_seed=77,
    )
    boot_cis = cast(dict[str, object], rob_boot_blk.results_json["confidence_intervals"])
    sh_ci = cast(dict[str, object], boot_cis["annualized_sharpe"])
    draw_sds = np.std(ref_blk_samp, axis=1, ddof=1)
    draw_sh = (np.mean(ref_blk_samp, axis=1) / draw_sds) * math.sqrt(252.0)
    assert float(str(sh_ci["ci_low"])) == pytest.approx(
        float(np.percentile(draw_sh, 2.5)), abs=1e-4
    )
    assert float(str(sh_ci["ci_high"])) == pytest.approx(
        float(np.percentile(draw_sh, 97.5)), abs=1e-4
    )


def _ingest_p54_ohlcv_dataset(
    session: Session,
    inst: InstrumentModel,
    num_bars: int,
    *,
    seed: int = 5401,
) -> uuid.UUID:
    """Create deterministic synthetic OHLCV dataset on valid 2026 open NSE days."""
    cal_svc = MarketCalendarService()
    ist = ZoneInfo("Asia/Kolkata")
    r_gen = np.random.default_rng(seed)
    lines = ["timestamp,open,high,low,close,volume"]
    cur = datetime(2026, 1, 2, tzinfo=UTC)
    px = 1000.0
    written = 0
    while written < num_bars:
        probe_utc = datetime.combine(cur.date(), time(10, 30), tzinfo=ist).astimezone(UTC)
        if cal_svc.evaluate_session(session, "NSE_CASH", probe_utc).is_open:
            ret = 0.0005 + (math.sin(written * 0.30) * 0.015) + float(r_gen.normal(0.0, 0.014))
            op = max(10.0, px)
            cl = max(10.0, round(op * (1.0 + ret), 2))
            hi = round(max(op, cl) * 1.008, 2)
            lo = round(min(op, cl) * 0.992, 2)
            lines.append(f"{cur.date().isoformat()},{op:.2f},{hi:.2f},{lo:.2f},{cl:.2f},50000")
            px = cl
            written += 1
        cur += timedelta(days=1)
    ds_res = HistoricalDatasetService().import_csv_dataset(
        session,
        instrument_id=inst.id,
        timeframe="1d",
        csv_text="\n".join(lines),
        source="synthetic_phase54_ohlcv",
        license_note="Synthetic Phase 5.4 walk-forward/sensitivity/PBO fixture only.",
    )
    session.commit()
    return ds_res.dataset.id


def test_phase5_4_walk_forward_sensitivity_and_high_trial_pbo(
    p54_db: tuple[sessionmaker[Session], Session],
) -> None:
    """Cross-verify sensitivity fragility, walk-forward compounding, and >25 trial CSCV PBO."""
    factory, sess = p54_db
    inst = InstrumentService().register_instrument(
        sess,
        symbol="P54EQ",
        exchange="NSE",
        region=MarketRegion.INDIA,
        asset_class=AssetClass.EQUITY,
        currency="INR",
        tick_size=Decimal("0.05"),
        lot_size=Decimal("1"),
        calendar_code="NSE_CASH",
    )
    ds_id = _ingest_p54_ohlcv_dataset(sess, inst, num_bars=120, seed=5409)
    settings = Settings(_env_file=None)
    engine = BacktestingEngine(settings=settings)

    # 1. Parameter sensitivity fragility parity against independent reference rule
    rob = RobustnessAnalysisService(backtesting_engine=engine, settings=settings)
    _, rob_sens = rob.run_sensitivity(
        sess,
        name="P54-Sensitivity",
        dataset_id=ds_id,
        strategy_id="sma_crossover",
        base_params={"fast_period": 5, "slow_period": 15},
        parameter_name="fast_period",
        candidate_values=[3, 5, 7, 9, 12],
        objective="NET_RETURN_PCT",
    )
    sens_sum = rob_sens.results_json
    pts_list = cast(list[dict[str, object]], sens_sum["points"])
    valid_scores = [
        float(str(p["score"]))
        for p in pts_list
        if p.get("status") == "COMPLETED" and str(p.get("score")) != "Unavailable"
    ]
    base_pt = next(p for p in pts_list if p.get("is_baseline") is True)
    base_sc = float(str(base_pt["score"])) if str(base_pt["score"]) != "Unavailable" else None
    assert sens_sum["fragile"] is reference_sensitivity_fragile(
        baseline_score=base_sc, valid_scores=valid_scores
    )
    sess.commit()

    # 2. Walk-forward chronological split bounds and aggregate OOS compounding parity
    wf_svc = WalkForwardService(backtesting_engine=engine, settings=settings)
    wf_exp, wf_wins = wf_svc.run_walk_forward(
        sess,
        name="P54-WalkForward",
        dataset_id=ds_id,
        strategy_id="sma_crossover",
        window_mode="ROLLING",
        train_bars=30,
        val_bars=15,
        test_bars=15,
        step_bars=15,
        warmup_bars=5,
        candidate_params_list=[
            {"fast_period": 3, "slow_period": 10},
            {"fast_period": 5, "slow_period": 15},
        ],
        session_factory=factory,
    )
    assert len(wf_wins) >= 2
    for idx, win in enumerate(wf_wins):
        assert win.train_end < win.val_start <= win.val_end < win.oos_start <= win.oos_end
        if idx > 0:
            assert wf_wins[idx - 1].oos_end < win.oos_start
    wf_sum = cast(dict[str, object], wf_exp.summary_json)
    inc_periods = cast(list[dict[str, object]], wf_sum["included_oos_periods"])
    seg_rets = [Decimal(str(p["segment_return_pct"])) for p in inc_periods]
    ref_wf_ret = reference_walk_forward_oos_compounding(
        seg_rets, initial_capital=Decimal("100000.00")
    )
    assert Decimal(str(wf_sum["oos_compounded_return_pct"])) == ref_wf_ret

    # 3. Automatic CSCV PBO reconstruction for > 25 trials (30 completed trials)
    opt_svc = StrategyOptimizationService(backtesting_engine=engine, settings=settings)
    opt_exp, _ = opt_svc.run_optimization(
        sess,
        name="P54-Opt-30Trials",
        dataset_id=ds_id,
        strategy_id="sma_crossover",
        axes=[
            ParameterAxisSpec(name="fast_period", values=(2, 3, 4, 5, 6)),
            ParameterAxisSpec(name="slow_period", values=(8, 10, 12, 15, 18, 20)),
        ],
        train_ratio=Decimal("0.50"),
        val_ratio=Decimal("0.30"),
        oos_ratio=Decimal("0.20"),
        session_factory=factory,
    )
    _, rob_pbo_30 = rob.run_overfitting_diagnostics(
        sess,
        name="P54-Overfit-30Trials",
        source_experiment_id=opt_exp.id,
        cscv_partitions=4,
    )
    pbo_30 = cast(dict[str, object], rob_pbo_30.results_json["pbo_analysis"])
    assert pbo_30["status"] == "COMPUTED"
    assert pbo_30["trials_count"] == 30


def test_phase5_4_mathematical_property_invariants() -> None:
    """Property-based multi-seed mathematical invariant verification."""
    t0 = datetime(2026, 3, 2, 9, 15, tzinfo=UTC)
    rng = np.random.default_rng(5400)

    for _seed_idx in range(25):
        n_assets = int(rng.integers(2, 9))
        min_w = round(float(rng.uniform(0.0, 0.5 / n_assets)), 4)
        max_w = round(float(rng.uniform(max(min_w + 0.05, 1.1 / n_assets), 1.0)), 4)
        raw_w = rng.normal(0.0, 2.5, size=n_assets)
        proj = project_onto_bounded_simplex(raw_w, min_w, max_w)
        assert math.isclose(float(np.sum(proj)), 1.0, abs_tol=1e-7)
        assert np.all(proj >= min_w - 1e-7)
        assert np.all(proj <= max_w + 1e-7)

        # Identical assets with non-zero variance -> correlation strictly 1.0 and port vol >= 0
        obs = rng.normal(0.001, 0.02, size=30)
        dup_mat = np.column_stack([obs, obs])
        ref_dup = reference_portfolio_analytics(dup_mat, np.asarray([0.5, 0.5]))
        corr_dup = ref_dup["correlation"]
        assert isinstance(corr_dup, np.ndarray)
        assert corr_dup[0, 1] == pytest.approx(1.0, abs=1e-9)
        assert float(ref_dup["portfolio_volatility_ann"]) >= 0.0  # type: ignore[arg-type]

        # Zero returns imply 0 total return and 0 drawdown
        n_bars = int(rng.integers(3, 15))
        zero_pts = [
            EquityBarRecord(
                bar_index=k,
                bar_timestamp=t0 + timedelta(days=k),
                position_quantity=ZERO,
                cash_balance=Decimal("100000"),
                market_value=ZERO,
                equity=Decimal("100000"),
                drawdown_amount=ZERO,
                drawdown_pct=ZERO,
                daily_realized_pnl=ZERO,
            )
            for k in range(n_bars)
        ]
        m_zero = compute_backtest_metrics(
            initial_capital=Decimal("100000"),
            timeframe="1d",
            equity_points=zero_pts,
            trades=(),
            total_transaction_costs=ZERO,
            total_slippage_cost=ZERO,
            risk_rejections_count=0,
            ambiguous_ohlc_count=0,
            partial_fills_count=0,
            daily_realized_pnls=(),
        )
        assert m_zero["total_return_pct"] == "0"
        assert m_zero["max_drawdown_pct"] == "0"


def test_phase5_4_scalability_matrix_and_bootstrap_benchmarks(
    p54_db: tuple[sessionmaker[Session], Session],
) -> None:
    """Measure local runtime and peak memory on 10x1500 portfolio and 10k MC/Bootstrap."""
    _, sess = p54_db
    inst_svc = InstrumentService()
    rng = np.random.default_rng(5454)
    n_obs = 1500
    bt_ids: list[uuid.UUID] = []
    for k in range(10):
        inst = inst_svc.register_instrument(
            sess,
            symbol=f"SC{k}",
            exchange="NSE",
            region=MarketRegion.INDIA,
            asset_class=AssetClass.EQUITY,
            currency="INR",
            tick_size=Decimal("0.05"),
            lot_size=Decimal("1"),
            calendar_code="NSE_CASH",
        )
        rets = rng.normal(0.0004, 0.012 + (k * 0.001), size=n_obs)
        bt = _persist_synthetic_backtest_from_returns(sess, inst, rets)
        bt_ids.append(bt.id)
    sess.commit()

    port_svc = PortfolioResearchService(settings=Settings(_env_file=None))
    rob = RobustnessAnalysisService(settings=Settings(_env_file=None))
    sample_rets = [Decimal(f"{x:.6f}") for x in rng.normal(0.0005, 0.012, size=2000)]

    tracemalloc.start()
    t0 = time_mod.perf_counter()
    _, pr_large = port_svc.run_portfolio_research(
        sess,
        name="P54-10x1500-RiskParity",
        backtest_run_ids=bt_ids,
        optimization_method="RISK_PARITY",
        min_weight=Decimal("0.02"),
        max_weight=Decimal("0.35"),
    )
    port_sec = time_mod.perf_counter() - t0

    t1 = time_mod.perf_counter()
    _, mc_10k = rob.run_monte_carlo(
        sess,
        name="P54-MC-10k",
        bar_returns=sample_rets,
        simulations=10_000,
        block_size=10,
        resample_mode="RETURNS",
        random_seed=42,
    )
    mc_sec = time_mod.perf_counter() - t1

    t2 = time_mod.perf_counter()
    _, boot_10k = rob.run_bootstrap(
        sess,
        name="P54-Boot-10k",
        bar_returns=sample_rets,
        resamples=10_000,
        block_size=10,
        random_seed=42,
    )
    boot_sec = time_mod.perf_counter() - t2
    _, peak_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    peak_mib = peak_bytes / (1024 * 1024)

    print(
        f"\n[Phase 5.4 Scale] 10x1500 RiskParity={port_sec:.3f}s, "
        f"10k MC(2k,blk10)={mc_sec:.3f}s, 10k Boot(2k,blk10)={boot_sec:.3f}s, "
        f"peak_mem={peak_mib:.1f} MiB"
    )
    assert sum(Decimal(str(v)) for v in pr_large.weights_json.values()) == Decimal("1.00000000")
    ret_sim = mc_10k.results_json["return_simulation"]
    assert isinstance(ret_sim, dict) and ret_sim["status"] == "COMPUTED"
    cis = boot_10k.results_json["confidence_intervals"]
    assert isinstance(cis, dict) and isinstance(cis["annualized_sharpe"], dict)
    assert cis["annualized_sharpe"]["status"] == "COMPUTED"
    assert port_sec < 10.0
    assert mc_sec < 10.0
    assert boot_sec < 10.0
    assert peak_mib < 512.0
