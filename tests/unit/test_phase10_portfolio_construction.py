"""Deterministic unit & mathematical verification tests for Phase 10 Portfolio Construction."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
import math
from typing import Any
import uuid
from zoneinfo import ZoneInfo

import numpy as np
import pytest
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import Session, sessionmaker

from backend.core.config import Settings
from backend.core.domain import (
    AssetClass,
    ExecutionEnvironment,
    FeeBreakdown,
    MarketRegion,
    OrderSide,
)
from backend.core.exceptions import DomainValidationError
from backend.execution.fees import FeeScheduleService
from backend.market_data.calendars import MarketCalendarService
from backend.market_data.corporate_actions import CorporateActionRegistryService
from backend.market_data.ingestion import MarketDataIngestionService
from backend.market_data.instruments import InstrumentService
from backend.market_data.providers.csv_provider import CsvMarketDataProvider
from backend.portfolio.ledger import PortfolioAccountingService
from backend.portfolio_construction.models_and_math import (
    ConstituentSpec,
    compute_risk_budget_decomposition,
    estimate_covariance_matrix,
    estimate_expected_returns,
    solve_portfolio_weights,
)
from backend.portfolio_construction.rebalancer import RebalancingSimulationService
from backend.portfolio_construction.service import PortfolioConstructionService
from backend.storage.base import Base
import backend.storage.models  # noqa: F401
from backend.storage.models.market_data import InstrumentCorporateActionModel
from backend.storage.models.orders_and_audit import OrderFillModel, OrderModel


def _make_session() -> tuple[Session, sessionmaker[Session]]:
    engine = create_engine("sqlite+pysqlite:///:memory:", future=True)

    @event.listens_for(engine, "connect")
    def _enable_fk(dbapi_conn: Any, _conn_record: Any) -> None:
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    return factory(), factory


def _seed_trading_bars(
    session: Session,
    inst_svc: InstrumentService,
    ing_svc: MarketDataIngestionService,
    inst: Any,
    returns: list[float],
    *,
    start_price: float = 100.0,
    start_day: date = date(2026, 1, 2),
) -> list[datetime]:
    """Seed NSE trading-day 1d bars at 10:00 UTC (15:30 IST), skipping weekends & Jan 26."""
    closes = [start_price]
    for r in returns:
        closes.append(closes[-1] * (1.0 + r))
    dates_list: list[date] = []
    probe = start_day
    while len(dates_list) < len(closes):
        if probe.weekday() < 5 and probe != date(2026, 1, 26):
            dates_list.append(probe)
        probe += timedelta(days=1)

    lines = ["timestamp,open,high,low,close,volume"]
    timestamps: list[datetime] = []
    for d_val, px in zip(dates_list, closes, strict=True):
        dt = datetime(d_val.year, d_val.month, d_val.day, 10, 0, tzinfo=UTC)
        timestamps.append(dt)
        lines.append(f"{dt.isoformat()},{px:.4f},{px * 1.01:.4f},{px * 0.99:.4f},{px:.4f},50000")
    batch = CsvMarketDataProvider().parse_csv_text(
        "\n".join(lines), inst_svc.to_spec(inst), timeframe="1d"
    )
    ing_svc.ingest_batch(session, inst.id, batch, ingest_actor="p10-unit")
    return timestamps


def _record_buy(
    session: Session,
    ledger: PortfolioAccountingService,
    account_id: uuid.UUID,
    inst: Any,
    qty: Decimal,
    price: Decimal,
    filled_at: datetime,
) -> None:
    ord_id = uuid.uuid4()
    fill_id = uuid.uuid4()
    notional = qty * price
    session.add(
        OrderModel(
            id=ord_id,
            account_id=account_id,
            instrument_id=inst.id,
            paper_session_id=None,
            idempotency_key=f"ord-{ord_id}",
            client_order_id=f"cli-{ord_id}",
            request_hash="b" * 64,
            environment="PAPER",
            strategy_id="p10_test",
            side="BUY",
            order_type="MARKET",
            time_in_force="DAY",
            quantity=qty,
            filled_quantity=qty,
            status="FILLED",
            fee_schedule_code="ZERO_FEE",
            reserved_cash_amount=Decimal("0"),
            created_at=filled_at,
            updated_at=filled_at,
        )
    )
    session.flush()
    session.add(
        OrderFillModel(
            id=fill_id,
            order_id=ord_id,
            external_fill_id=f"ext-{fill_id}",
            fill_quantity=qty,
            fill_price=price,
            reference_price=price,
            slippage_bps=Decimal("0"),
            slippage_cost=Decimal("0"),
            commission=Decimal("0"),
            tax_cost=Decimal("0"),
            exchange_fee=Decimal("0"),
            other_charges=Decimal("0"),
            fee_schedule_code="ZERO_FEE",
            fees_are_estimate=False,
            net_cash_delta=-notional,
            filled_at=filled_at,
        )
    )
    session.flush()
    ledger.apply_fill_settlement(
        session,
        account_id=account_id,
        instrument=inst,
        order_id=ord_id,
        fill_id=fill_id,
        side=OrderSide.BUY,
        fill_quantity=qty,
        fill_price=price,
        fees=FeeBreakdown(
            Decimal("0"), Decimal("0"), Decimal("0"), Decimal("0"), Decimal("0"), False, "ZERO_FEE"
        ),
        order_reserved_remaining=Decimal("0"),
        occurred_at=filled_at,
    )


def test_math_all_five_optimizers_constraints_singular_cov_and_sensitivity() -> None:
    """Verify all 5 optimizers, bounds, sector caps, cash reserve, singular cov & failure."""
    rng = np.random.default_rng(101)
    f1 = rng.normal(0.0008, 0.012, size=80)
    f2 = rng.normal(0.0005, 0.020, size=80)
    r_a = f1 + rng.normal(0.0, 0.002, size=80)
    r_b = 0.3 * f1 + 0.9 * f2 + rng.normal(0.0, 0.008, size=80)
    r_c = -0.2 * f1 + 0.4 * f2 + rng.normal(0.0, 0.006, size=80)
    r_d = f2 + rng.normal(0.0, 0.015, size=80)
    est_mat = np.column_stack([r_a, r_b, r_c, r_d])

    constituents = [
        ConstituentSpec(
            key="s1:a",
            label="S1 @ NSE:A",
            instrument_id=uuid.uuid4(),
            symbol="A",
            exchange="NSE",
            sector="IT",
            strategy_id="S1",
            expected_return_override=Decimal("0.18"),
        ),
        ConstituentSpec(
            key="s1:b",
            label="S1 @ NSE:B",
            instrument_id=uuid.uuid4(),
            symbol="B",
            exchange="NSE",
            sector="IT",
            strategy_id="S1",
            expected_return_override=Decimal("0.14"),
        ),
        ConstituentSpec(
            key="s2:c",
            label="S2 @ NSE:C",
            instrument_id=uuid.uuid4(),
            symbol="C",
            exchange="NSE",
            sector="ENERGY",
            strategy_id="S2",
            expected_return_override=Decimal("0.11"),
        ),
        ConstituentSpec(
            key="s2:d",
            label="S2 @ NSE:D",
            instrument_id=uuid.uuid4(),
            symbol="D",
            exchange="NSE",
            sector="FINANCIALS",
            strategy_id="S2",
            expected_return_override=Decimal("0.10"),
        ),
    ]

    cov_lw = estimate_covariance_matrix(est_mat, method="LEDOIT_WOLF_SHRINKAGE")
    assert 0.0 <= cov_lw.shrinkage_intensity <= 1.0
    exp_js = estimate_expected_returns(est_mat, cov_lw.cov_ann, method="JAMES_STEIN_SHRINKAGE")
    assert exp_js.mu_ann is not None and exp_js.se_ann is not None

    cash_res = Decimal("0.10")
    max_pos = Decimal("0.40")
    max_sec = Decimal("0.55")

    results = {}
    for method in (
        "EQUAL_WEIGHT",
        "MINIMUM_VARIANCE",
        "MEAN_VARIANCE",
        "RISK_PARITY",
        "MAXIMUM_DIVERSIFICATION",
    ):
        res = solve_portfolio_weights(
            method=method,
            cov_ann=cov_lw.cov_ann,
            mu_ann=exp_js.mu_ann if method == "MEAN_VARIANCE" else None,
            se_ann=exp_js.se_ann if method == "MEAN_VARIANCE" else None,
            constituents=constituents,
            cash_reserve_pct=cash_res,
            max_position_pct=max_pos,
            max_sector_pct=max_sec,
            risk_free_rate=Decimal("0.04"),
        )
        assert res.solver_status in {"ANALYTICAL", "CONVERGED"}
        assert res.weights is not None and res.decimal_weights is not None
        dec_vals = [Decimal(v) for v in res.decimal_weights.values()]
        # Long-only, exact cash reserve, <= 1x gross exposure, position & sector caps
        assert all(Decimal("0") <= w <= max_pos for w in dec_vals)
        assert sum(dec_vals, Decimal("0")) == Decimal("0.90000000")
        assert dec_vals[0] + dec_vals[1] <= max_sec + Decimal("0.00000002")
        results[method] = res

    # Mathematical optimality checks
    w_eq = results["EQUAL_WEIGHT"].weights
    w_mv = results["MINIMUM_VARIANCE"].weights
    w_rp = results["RISK_PARITY"].weights
    w_md = results["MAXIMUM_DIVERSIFICATION"].weights
    assert w_eq is not None and w_mv is not None and w_rp is not None and w_md is not None

    vol_eq = math.sqrt(float(w_eq @ cov_lw.cov_ann @ w_eq))
    vol_mv = math.sqrt(float(w_mv @ cov_lw.cov_ann @ w_mv))
    assert vol_mv <= vol_eq + 1e-9

    dr_eq = results["EQUAL_WEIGHT"].diversification_ratio
    dr_md = results["MAXIMUM_DIVERSIFICATION"].diversification_ratio
    assert dr_eq is not None and dr_md is not None
    assert dr_md >= dr_eq - 1e-6

    # Risk Parity equalizes risk contributions & Strategy Risk Budget sums properly
    rb_rp = compute_risk_budget_decomposition(
        weights=w_rp, cov_ann=cov_lw.cov_ann, constituents=constituents
    )
    inst_rcs = rb_rp["instrument_risk_contributions"]
    assert isinstance(inst_rcs, list) and len(inst_rcs) == 4
    shares = [float(str(r["actual_risk_share_pct"])) for r in inst_rcs]
    assert max(shares) - min(shares) < 0.5
    strat_rcs = rb_rp["strategy_risk_contributions"]
    assert isinstance(strat_rcs, list) and len(strat_rcs) == 2
    assert sum(float(str(s["actual_risk_share_pct"])) for s in strat_rcs) == pytest.approx(
        100.0, abs=1e-3
    )

    # Mean-Variance reports expected-return sensitivity (+/- 1 SE)
    mv_sens = results["MEAN_VARIANCE"].expected_return_sensitivity
    assert isinstance(mv_sens, list) and len(mv_sens) == 2

    # Singular covariance (collinear duplicate asset) -> conditioned & regularized safely
    sing_mat = np.column_stack([r_a, r_a, r_b])
    cov_sing = estimate_covariance_matrix(sing_mat, method="SAMPLE")
    assert cov_sing.regularized is True
    assert cov_sing.condition_number is not None

    # Infeasible sector/position bounds -> INFEASIBLE (never silently returns success)
    inf_res = solve_portfolio_weights(
        method="MINIMUM_VARIANCE",
        cov_ann=cov_lw.cov_ann,
        mu_ann=None,
        se_ann=None,
        constituents=constituents,
        cash_reserve_pct=Decimal("0.05"),
        max_position_pct=Decimal("0.20"),  # 4 * 0.20 = 0.80 < 0.95 risky budget!
    )
    assert inf_res.solver_status == "INFEASIBLE"
    assert inf_res.weights is None


def test_rebalancing_simulation_is_research_only_and_backtest_is_pit_safe() -> None:
    """Rebalance preview never mutates holdings/orders; backtest uses PIT CAs & OOS windows."""
    session, _ = _make_session()
    try:
        settings = Settings(_env_file=None, TRADING_MODE="paper")
        MarketCalendarService().seed_defaults(session)
        FeeScheduleService().seed_defaults(session)
        inst_svc = InstrumentService()
        ing_svc = MarketDataIngestionService(inst_svc)
        ledger = PortfolioAccountingService(ing_svc)
        pc_svc = PortfolioConstructionService(settings=settings)
        reb_svc = RebalancingSimulationService(settings=settings)

        a = inst_svc.register_instrument(
            session,
            symbol="TCS",
            exchange="NSE",
            region=MarketRegion.INDIA,
            asset_class=AssetClass.EQUITY,
            currency="INR",
            tick_size=Decimal("0.05"),
            lot_size=Decimal("1"),
            calendar_code="NSE_CASH",
            sector="IT",
        )
        b = inst_svc.register_instrument(
            session,
            symbol="RELIANCE",
            exchange="NSE",
            region=MarketRegion.INDIA,
            asset_class=AssetClass.EQUITY,
            currency="INR",
            tick_size=Decimal("0.05"),
            lot_size=Decimal("1"),
            calendar_code="NSE_CASH",
            sector="ENERGY",
        )
        c = inst_svc.register_instrument(
            session,
            symbol="HDFCBANK",
            exchange="NSE",
            region=MarketRegion.INDIA,
            asset_class=AssetClass.EQUITY,
            currency="INR",
            tick_size=Decimal("0.05"),
            lot_size=Decimal("1"),
            calendar_code="NSE_CASH",
            sector="FINANCIALS",
        )

        rng = np.random.default_rng(77)
        rets_a = list(rng.normal(0.001, 0.015, size=50))
        rets_b = list(rng.normal(0.0007, 0.018, size=50))
        rets_c = list(rng.normal(0.0005, 0.012, size=50))
        ts_a = _seed_trading_bars(session, inst_svc, ing_svc, a, rets_a, start_price=1000.0)
        _seed_trading_bars(session, inst_svc, ing_svc, b, rets_b, start_price=1500.0)
        _seed_trading_bars(session, inst_svc, ing_svc, c, rets_c, start_price=800.0)

        acct = ledger.create_account(
            session,
            name="P10-Rebal-Acct",
            base_currency="INR",
            initial_cash=Decimal("100000"),
            reporting_timezone="Asia/Kolkata",
            environment=ExecutionEnvironment.PAPER,
            created_at=ts_a[0],
        )
        # Empty portfolio -> Phase 9 risk budget verified (0 asset risk)
        rb_empty = pc_svc.evaluate_account_risk_budget(session, acct.id, as_of_utc=ts_a[0])
        assert rb_empty["risk_data_status"] == "VERIFIED"

        # Buy 50 TCS @ 1000 -> concentrated in TCS (100% IT)
        _record_buy(session, ledger, acct.id, a, Decimal("50"), Decimal("1000"), ts_a[0])
        eval_ts = ts_a[-1] + timedelta(hours=1)

        # Config versioning
        cfg1 = pc_svc.upsert_config(session, acct.id, name="Core")
        cfg2 = pc_svc.upsert_config(session, acct.id, name="Core", cash_reserve_pct=Decimal("0.10"))
        assert cfg1["version"] == 1 and cfg2["version"] == 2

        # Run construction + full comparison across all 5 + user-defined + existing
        const_raw: list[dict[str, object]] = [
            {"instrument_id": str(a.id), "strategy_id": "mom"},
            {"instrument_id": str(b.id), "strategy_id": "mom"},
            {"instrument_id": str(c.id), "strategy_id": "val"},
        ]
        run_res = pc_svc.run_construction(
            session,
            acct.id,
            run_name="P10-RP",
            constituents_raw=const_raw,
            optimization_method="RISK_PARITY",
            cash_reserve_pct=Decimal("0.10"),
            max_position_pct=Decimal("0.50"),
            max_sector_pct=Decimal("0.60"),
            as_of_utc=eval_ts,
            idempotency_key="p10-run-1",
        )
        assert run_res["solver_status"] == "CONVERGED"
        assert Decimal(str(run_res["cash_weight_pct"])) == Decimal("10")

        comp = pc_svc.compare_portfolios(
            session,
            acct.id,
            constituents_raw=const_raw,
            user_weights={
                "mom:" + str(a.id): Decimal("0.30"),
                "mom:" + str(b.id): Decimal("0.30"),
                "val:" + str(c.id): Decimal("0.35"),
            },
            as_of_utc=eval_ts,
        )
        comp_ports = comp["portfolios"]
        assert isinstance(comp_ports, list)
        names = {row["portfolio_name"] for row in comp_ports if isinstance(row, dict)}
        assert {
            "EQUAL_WEIGHT",
            "MINIMUM_VARIANCE",
            "MEAN_VARIANCE",
            "RISK_PARITY",
            "MAXIMUM_DIVERSIFICATION",
            "USER_DEFINED",
            "EXISTING_PORTFOLIO",
        }.issubset(names)

        # Research-only Rebalance Preview: verify 0 orders created & cash/holdings untouched
        orders_before = session.execute(select(func.count(OrderModel.id))).scalar_one()
        snap_before = ledger.get_account_snapshot(session, acct.id)

        raw_allocs = run_res["allocations"]
        assert isinstance(raw_allocs, list)
        targets = {
            uuid.UUID(str(row["instrument_id"])): Decimal(str(row["target_weight"]))
            for row in raw_allocs
            if isinstance(row, dict)
        }
        prev = reb_svc.preview_rebalance(
            session,
            acct.id,
            simulation_name="Preview RP",
            target_weights_by_instrument=targets,
            cash_reserve_pct=Decimal("0.10"),
            max_position_pct=Decimal("0.50"),
            max_sector_pct=Decimal("0.60"),
            as_of_utc=eval_ts,
            idempotency_key="p10-prev-1",
        )
        assert prev["is_simulation"] is True
        assert prev["orders_submitted"] == 0
        assert prev["holdings_mutated"] is False
        assert Decimal(str(prev["estimated_turnover_pct"])) > Decimal("0")
        assert Decimal(str(prev["estimated_total_fees"])) > Decimal("0")
        assert Decimal(str(prev["estimated_slippage_cost"])) > Decimal("0")
        assert Decimal(str(prev["projected_cash_after"])) >= Decimal(
            str(prev["cash_reserve_target"])
        )

        orders_after = session.execute(select(func.count(OrderModel.id))).scalar_one()
        snap_after = ledger.get_account_snapshot(session, acct.id)
        assert orders_before == orders_after
        assert snap_before.cash_balance == snap_after.cash_balance

        # Historical Rebalancing Backtest (MONTHLY + THRESHOLD) with benchmark & verified CA
        bt_m = reb_svc.run_rebalancing_backtest(
            session,
            acct.id,
            simulation_name="Monthly RP Backtest",
            instrument_ids=[a.id, b.id, c.id],
            start_date=ts_a[0].date(),
            end_date=ts_a[-1].date(),
            optimization_method="RISK_PARITY",
            rebalance_frequency="MONTHLY",
            lookback_days=20,
            benchmark_instrument_id=a.id,
            as_of_utc=eval_ts,
        )
        assert bt_m["is_simulation"] is True
        assert isinstance(bt_m["rebalance_count"], int) and bt_m["rebalance_count"] >= 2
        assert Decimal(str(bt_m["estimated_total_fees"])) > Decimal("0")
        bm_obj = bt_m["benchmark"]
        perf_obj = bt_m["performance"]
        assert isinstance(bm_obj, dict) and bm_obj["status"] == "AVAILABLE"
        assert isinstance(perf_obj, dict) and perf_obj["cagr_pct"] is not None

        # Corporate action fail-closed check: add unverified split -> backtest & construction reject
        CorporateActionRegistryService(inst_svc).record_action(
            session,
            instrument_id=a.id,
            action_type="SPLIT",
            ex_date=ts_a[25].date(),
            ratio=Decimal("2"),
            verification_status="UNVERIFIED_MANUAL",
        )
        with pytest.raises(DomainValidationError, match="Verified corporate-action"):
            reb_svc.run_rebalancing_backtest(
                session,
                acct.id,
                simulation_name="Blocked Unverified CA",
                instrument_ids=[a.id, b.id],
                start_date=ts_a[0].date(),
                end_date=ts_a[-1].date(),
                lookback_days=20,
                as_of_utc=eval_ts,
            )

        # Verified CA works cleanly
        unver_row = session.execute(
            select(InstrumentCorporateActionModel).where(
                InstrumentCorporateActionModel.instrument_id == a.id
            )
        ).scalar_one()
        unver_row.verification_status = "VERIFIED"
        session.flush()
        bt_ca_ok = reb_svc.run_rebalancing_backtest(
            session,
            acct.id,
            simulation_name="Verified CA OK",
            instrument_ids=[a.id, b.id],
            start_date=ts_a[0].date(),
            end_date=ts_a[-1].date(),
            lookback_days=20,
            as_of_utc=eval_ts,
        )
        assert isinstance(bt_ca_ok["rebalance_count"], int) and bt_ca_ok["rebalance_count"] >= 2
    finally:
        session.close()


def test_phase10_risk_budget_gates_incomplete_phase9_data_and_rejects_short_history() -> None:
    """Risk budgeting fails closed if Phase 9 data is incomplete/unverified or history is short."""
    session, _ = _make_session()
    try:
        settings = Settings(_env_file=None, TRADING_MODE="paper")
        MarketCalendarService().seed_defaults(session)
        inst_svc = InstrumentService()
        ing_svc = MarketDataIngestionService(inst_svc)
        ledger = PortfolioAccountingService(ing_svc)
        pc_svc = PortfolioConstructionService(settings=settings)

        a = inst_svc.register_instrument(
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
        b = inst_svc.register_instrument(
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
        ts_a = _seed_trading_bars(session, inst_svc, ing_svc, a, [0.01, -0.005, 0.008])
        _seed_trading_bars(session, inst_svc, ing_svc, b, [0.005, 0.002, -0.004])

        acct = ledger.create_account(
            session,
            name="P10-Short-Hist",
            base_currency="INR",
            initial_cash=Decimal("50000"),
            reporting_timezone="Asia/Kolkata",
            environment=ExecutionEnvironment.PAPER,
            created_at=ts_a[0],
        )
        _record_buy(session, ledger, acct.id, a, Decimal("10"), Decimal("100"), ts_a[0])

        # Insufficient observations for optimizer -> DomainValidationError
        with pytest.raises(DomainValidationError, match="Insufficient synchronized"):
            pc_svc.run_construction(
                session,
                acct.id,
                run_name="TooShort",
                constituents_raw=[{"instrument_id": str(a.id)}, {"instrument_id": str(b.id)}],
                min_observations=20,
                as_of_utc=ts_a[-1] + timedelta(hours=1),
            )

        # Incomplete trading session (before 15:30 IST close) -> Phase 9 risk budget UNAVAILABLE
        mid_session = datetime(2026, 1, 5, 11, 0, tzinfo=ZoneInfo("Asia/Kolkata")).astimezone(UTC)
        rb_inc = pc_svc.evaluate_account_risk_budget(session, acct.id, as_of_utc=mid_session)
        assert rb_inc["risk_data_status"] == "UNAVAILABLE"
    finally:
        session.close()


def test_phase10_risk_budget_preserves_instruments_key_and_zero_weight_constituents() -> None:
    """Valid constituents stay in risk_budget['instruments'] even at zero weight or zero var."""
    from backend.portfolio_construction.models_and_math import (
        ConstituentSpec,
        compute_risk_budget_decomposition,
    )

    c1 = ConstituentSpec(
        key="s1:a",
        label="NSE:AAA",
        instrument_id=uuid.uuid4(),
        symbol="AAA",
        exchange="NSE",
        sector="IT",
        strategy_id="S1",
    )
    c2 = ConstituentSpec(
        key="s2:b",
        label="NSE:BBB",
        instrument_id=uuid.uuid4(),
        symbol="BBB",
        exchange="NSE",
        sector="IT",
        strategy_id="S2",
    )
    cov = np.array([[0.04, 0.01], [0.01, 0.09]], dtype=float)
    # 1. Corner allocation with 0% weight on BBB
    rb_zero_w = compute_risk_budget_decomposition(
        weights=np.array([0.90, 0.0]), cov_ann=cov, constituents=[c1, c2]
    )
    assert rb_zero_w["instruments"] == rb_zero_w["instrument_risk_contributions"]
    insts = rb_zero_w["instruments"]
    assert isinstance(insts, list) and len(insts) == 2
    by_sym = {str(r["symbol"]): r for r in insts if isinstance(r, dict)}
    assert Decimal(str(by_sym["NSE:BBB"]["weight_pct"])) == Decimal("0")
    assert Decimal(str(by_sym["NSE:BBB"]["actual_risk_share_pct"])) == Decimal("0")

    # 2. Zero-variance covariance matrix still preserves valid constituents without faking risk
    rb_zv = compute_risk_budget_decomposition(
        weights=np.array([0.45, 0.45]),
        cov_ann=np.zeros((2, 2)),
        constituents=[c1, c2],
    )
    assert rb_zv["status"] == "ZERO_VARIANCE"
    assert isinstance(rb_zv["instruments"], list) and len(rb_zv["instruments"]) == 2
    assert rb_zv["instruments"][0]["actual_risk_share_pct"] is None

    # 3. 100% cash allocation still lists constituents honestly with zero weights
    rb_cash = compute_risk_budget_decomposition(
        weights=np.zeros(2), cov_ann=cov, constituents=[c1, c2]
    )
    assert rb_cash["status"] == "EMPTY_OR_ALL_CASH"
    assert isinstance(rb_cash["instruments"], list) and len(rb_cash["instruments"]) == 2
