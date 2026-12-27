"""Comprehensive deterministic tests for Phase 9 Portfolio Intelligence & Risk Management."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
import math
from typing import Any
import uuid

import numpy as np
import pytest
from scipy import stats
from sqlalchemy import create_engine, event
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
from backend.market_data.calendars import MarketCalendarService
from backend.market_data.ingestion import MarketDataIngestionService
from backend.market_data.instruments import InstrumentService
from backend.market_data.providers.csv_provider import CsvMarketDataProvider
from backend.portfolio.ledger import PortfolioAccountingService
from backend.risk.advanced_metrics import (
    AdvancedRiskMetricsService,
    compute_risk_metrics_from_equity_series,
)
from backend.risk.attribution import RiskAttributionService
from backend.risk.correlation import CorrelationDiversificationService
from backend.risk.integrations import PortfolioRiskIntegrationService
from backend.risk.limits import PortfolioRiskLimitService
from backend.risk.portfolio_intelligence import PortfolioIntelligenceService
from backend.risk.scenarios import StressScenarioService
from backend.storage.base import Base
import backend.storage.models  # noqa: F401
from backend.storage.models.orders_and_audit import OrderFillModel, OrderModel
from backend.storage.models.portfolio import PositionModel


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


def _seed_bars(
    session: Session,
    inst_svc: InstrumentService,
    ing_svc: MarketDataIngestionService,
    inst: Any,
    closes: list[float],
    *,
    start_day: date = date(2026, 1, 2),
) -> list[datetime]:
    lines = ["timestamp,open,high,low,close,volume"]
    timestamps: list[datetime] = []
    for idx, px in enumerate(closes):
        dt = datetime(
            start_day.year, start_day.month, start_day.day, 10, 0, tzinfo=UTC
        ) + timedelta(days=idx)
        timestamps.append(dt)
        lines.append(f"{dt.isoformat()},{px:.4f},{px * 1.01:.4f},{px * 0.99:.4f},{px:.4f},10000")
    batch = CsvMarketDataProvider().parse_csv_text(
        "\n".join(lines),
        inst_svc.to_spec(inst),
        timeframe="1d",
    )
    ing_svc.ingest_batch(session, inst.id, batch, ingest_actor="p9-unit")
    return timestamps


def _record_buy_fill(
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
            request_hash="a" * 64,
            environment="PAPER",
            strategy_id="p9_test",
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


def test_math_risk_metrics_against_independent_reference() -> None:
    """Verify VaR, CVaR, Volatility, Downside Dev, Sharpe, Sortino, Drawdown, & Beta math."""
    rng = np.random.default_rng(42)
    n_rets = 40
    rets = rng.normal(loc=0.001, scale=0.015, size=n_rets)
    bench_rets = 0.8 * rets + rng.normal(loc=0.0, scale=0.004, size=n_rets)
    equities = [100000.0]
    for r in rets:
        equities.append(equities[-1] * (1.0 + float(r)))
    start_ts = datetime(2026, 1, 2, 10, 0, tzinfo=UTC)
    timestamps = [start_ts + timedelta(days=i) for i in range(n_rets + 1)]
    bench_map = {timestamps[i + 1]: float(bench_rets[i]) for i in range(n_rets)}

    res = compute_risk_metrics_from_equity_series(
        timestamps=timestamps,
        equities=equities,
        timeframe="1d",
        confidence_level=Decimal("0.95"),
        risk_free_rate=Decimal("0.04"),
        rolling_window=20,
        min_observations=20,
        benchmark_returns_by_ts=bench_map,
        benchmark_symbol="NSE:NIFTY",
    )

    # Independent NumPy/SciPy verification
    std_ref = float(np.std(rets, ddof=1))
    mean_ref = float(np.mean(rets))
    rf_p = (1.04 ** (1.0 / 252.0)) - 1.0
    sharpe_ref = ((mean_ref - rf_p) / std_ref) * math.sqrt(252.0)
    downside_ref = float(np.sqrt(np.mean(np.minimum(0.0, rets - rf_p) ** 2)))
    sortino_ref = ((mean_ref - rf_p) / downside_ref) * math.sqrt(252.0)
    q_ref = float(np.quantile(rets, 0.05, method="lower"))
    h_var_ref = max(0.0, -q_ref) * 100.0
    cvar_ref = float(-np.mean(rets[rets <= q_ref])) * 100.0
    p_var_ref = max(0.0, -(mean_ref + float(stats.norm.ppf(0.05)) * std_ref)) * 100.0
    beta_ref = float(np.cov(rets, bench_rets, ddof=1)[0, 1] / np.var(bench_rets, ddof=1))

    assert float(str(res["annualized_volatility_pct"])) == pytest.approx(
        std_ref * math.sqrt(252.0) * 100.0, abs=1e-5
    )
    assert float(str(res["sharpe_ratio"])) == pytest.approx(sharpe_ref, abs=1e-5)
    assert float(str(res["sortino_ratio"])) == pytest.approx(sortino_ref, abs=1e-5)
    assert float(str(res["historical_var_pct"])) == pytest.approx(h_var_ref, abs=1e-5)
    assert float(str(res["cvar_pct"])) == pytest.approx(cvar_ref, abs=1e-5)
    assert float(str(res["cvar_pct"])) >= float(str(res["historical_var_pct"]))
    assert res["parametric_var_valid"] is True
    assert float(str(res["parametric_var_pct"])) == pytest.approx(p_var_ref, abs=1e-5)
    bench = res["benchmark"]
    assert isinstance(bench, dict)
    assert bench["status"] == "AVAILABLE"
    assert float(str(bench["beta"])) == pytest.approx(beta_ref, abs=1e-5)
    assert isinstance(res["rolling_metrics"], list) and len(res["rolling_metrics"]) == 21


def test_insufficient_observations_zero_variance_and_empty_portfolio() -> None:
    """Insufficient history and zero-variance paths must fail closed to None, never 0/Inf."""
    session, _ = _make_session()
    try:
        settings = Settings(_env_file=None, TRADING_MODE="paper")
        ledger = PortfolioAccountingService()
        acct = ledger.create_account(
            session, name="Empty", base_currency="INR", initial_cash=Decimal("50000")
        )
        intel = PortfolioIntelligenceService(settings=settings).analyze_portfolio(session, acct.id)
        assert intel["is_empty_portfolio"] is True
        assert intel["total_equity"] == "50000"
        assert intel["cash_exposure_pct"] == "100"

        metrics = AdvancedRiskMetricsService(settings=settings).evaluate_account_risk_metrics(
            session, acct.id
        )
        assert metrics["sharpe_ratio"] is None
        assert metrics["historical_var_pct"] is None
        assert metrics["cvar_pct"] is None

        # Constant positive returns -> zero variance & zero downside -> Sharpe/Sortino/ParamVaR None
        const_ts = [datetime(2026, 1, 1, 10, 0, tzinfo=UTC) + timedelta(days=i) for i in range(25)]
        const_eq = [100.0 * (1.01**i) for i in range(25)]
        z_res = compute_risk_metrics_from_equity_series(timestamps=const_ts, equities=const_eq)
        assert z_res["sharpe_ratio"] is None
        assert z_res["sortino_ratio"] is None
        assert z_res["parametric_var_valid"] is False
    finally:
        session.close()


def test_as_of_point_in_time_and_stale_currency_guards() -> None:
    """Historical as-of snapshots exclude future fills/bars & fail closed on currency mismatch."""
    session, _ = _make_session()
    try:
        settings = Settings(_env_file=None, TRADING_MODE="paper")
        MarketCalendarService().seed_defaults(session)
        inst_svc = InstrumentService()
        ing_svc = MarketDataIngestionService(inst_svc)
        ledger = PortfolioAccountingService(ing_svc)

        tcs = inst_svc.register_instrument(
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
        infy = inst_svc.register_instrument(
            session,
            symbol="INFY",
            exchange="NSE",
            region=MarketRegion.INDIA,
            asset_class=AssetClass.EQUITY,
            currency="INR",
            tick_size=Decimal("0.05"),
            lot_size=Decimal("1"),
            calendar_code="NSE_CASH",
            sector="IT",
        )
        usd_inst = inst_svc.register_instrument(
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

        # Day 1..5 bars
        ts_list = _seed_bars(session, inst_svc, ing_svc, tcs, [100.0, 102.0, 105.0, 110.0, 120.0])
        _seed_bars(session, inst_svc, ing_svc, infy, [200.0, 204.0, 210.0, 216.0, 220.0])

        acct = ledger.create_account(
            session,
            name="PIT-Port",
            base_currency="INR",
            initial_cash=Decimal("10000"),
            reporting_timezone="Asia/Kolkata",
            environment=ExecutionEnvironment.PAPER,
            created_at=ts_list[0],
        )
        # Day 1: buy 10 TCS @ 100
        _record_buy_fill(session, ledger, acct.id, tcs, Decimal("10"), Decimal("100"), ts_list[0])
        # Day 4: buy 5 INFY @ 216 (future relative to Day 2!)
        _record_buy_fill(session, ledger, acct.id, infy, Decimal("5"), Decimal("216"), ts_list[3])

        intel_svc = PortfolioIntelligenceService(settings=settings)
        # Snapshot strictly as of Day 2 (index 1): INFY and Day 5 close=120 must NOT appear
        as_of_day2 = intel_svc.analyze_portfolio(session, acct.id, as_of_utc=ts_list[1])
        assert as_of_day2["valuation_complete"] is True
        assert as_of_day2["cash_balance"] == "9000"
        assert as_of_day2["invested_capital"] == "1020"
        assert as_of_day2["total_equity"] == "10020"
        as_of_pos = as_of_day2["positions"]
        assert isinstance(as_of_pos, list) and len(as_of_pos) == 1

        # Stale-price warning when latest bar exceeds stale_after_hours
        as_of_stale = intel_svc.analyze_portfolio(
            session, acct.id, as_of_utc=ts_list[4] + timedelta(hours=100), stale_after_hours=24
        )
        dq_stale = as_of_stale["data_quality"]
        assert isinstance(dq_stale, dict)
        assert isinstance(dq_stale["stale_symbols"], list) and len(dq_stale["stale_symbols"]) == 2

        # Foreign-currency position without FX conversion fails closed
        usd_acct = ledger.create_account(
            session,
            name="USD-Mixed-Port",
            base_currency="USD",
            initial_cash=Decimal("10000"),
            environment=ExecutionEnvironment.PAPER,
            created_at=ts_list[0],
        )
        session.add(
            PositionModel(
                account_id=usd_acct.id,
                instrument_id=tcs.id,
                quantity=Decimal("5"),
                avg_entry_price=Decimal("100"),
                realized_pnl=Decimal("0"),
                updated_at=ts_list[1],
            )
        )
        session.flush()
        as_of_fx = intel_svc.analyze_portfolio(session, usd_acct.id, as_of_utc=ts_list[2])
        assert as_of_fx["valuation_complete"] is False
        assert as_of_fx["total_equity"] is None
        dq = as_of_fx["data_quality"]
        assert isinstance(dq, dict)
        assert isinstance(dq["currency_mismatch_symbols"], list)
        assert len(dq["currency_mismatch_symbols"]) == 1

        # Missing price bar fails closed on risk limits when fail_closed_on_missing_data=True
        _seed_bars(session, inst_svc, ing_svc, usd_inst, [150.0, 151.0])
        no_bar_inst = inst_svc.register_instrument(
            session,
            symbol="NOBAR",
            exchange="NASDAQ",
            region=MarketRegion.GLOBAL,
            asset_class=AssetClass.EQUITY,
            currency="USD",
            tick_size=Decimal("0.01"),
            lot_size=Decimal("1"),
            calendar_code="NASDAQ_CASH",
        )
        usd_acct2 = ledger.create_account(
            session,
            name="USD-Missing-Bar",
            base_currency="USD",
            initial_cash=Decimal("10000"),
            environment=ExecutionEnvironment.PAPER,
            created_at=ts_list[0],
        )
        _record_buy_fill(
            session, ledger, usd_acct2.id, no_bar_inst, Decimal("1"), Decimal("100"), ts_list[0]
        )
        # Note: ask as_of before any bars exist -> missing price fail-closed
        miss_lim = PortfolioRiskLimitService(settings=settings).evaluate_limits(
            session, usd_acct2.id, as_of_utc=ts_list[1]
        )
        assert miss_lim["overall_status"] == "UNAVAILABLE"
    finally:
        session.close()


def test_correlation_attribution_limits_and_stress_scenarios() -> None:
    """Test hidden correlation concentration, Euler volatility, fail-closed limits, & scenarios."""
    session, _ = _make_session()
    try:
        settings = Settings(_env_file=None, TRADING_MODE="paper")
        MarketCalendarService().seed_defaults(session)
        inst_svc = InstrumentService()
        ing_svc = MarketDataIngestionService(inst_svc)
        ledger = PortfolioAccountingService(ing_svc)

        # 3 same-calendar NSE equities moving closely together -> hidden correlation concentration
        a = inst_svc.register_instrument(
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
        b = inst_svc.register_instrument(
            session,
            symbol="ICICIBANK",
            exchange="NSE",
            region=MarketRegion.INDIA,
            asset_class=AssetClass.EQUITY,
            currency="INR",
            tick_size=Decimal("0.05"),
            lot_size=Decimal("1"),
            calendar_code="NSE_CASH",
            sector="FINANCIALS",
        )
        c = inst_svc.register_instrument(
            session,
            symbol="AXISBANK",
            exchange="NSE",
            region=MarketRegion.INDIA,
            asset_class=AssetClass.EQUITY,
            currency="INR",
            tick_size=Decimal("0.05"),
            lot_size=Decimal("1"),
            calendar_code="NSE_CASH",
            sector="FINANCIALS",
        )

        rng = np.random.default_rng(7)
        common_factor = rng.normal(0.001, 0.02, size=35)
        closes_a, closes_b, closes_c = [100.0], [100.0], [100.0]
        for f in common_factor:
            closes_a.append(closes_a[-1] * (1.0 + float(f) + float(rng.normal(0, 0.001))))
            closes_b.append(closes_b[-1] * (1.0 + float(f) * 1.1 + float(rng.normal(0, 0.001))))
            closes_c.append(closes_c[-1] * (1.0 + float(f) * 0.9 + float(rng.normal(0, 0.001))))

        ts_a = _seed_bars(session, inst_svc, ing_svc, a, closes_a)
        _seed_bars(session, inst_svc, ing_svc, b, closes_b)
        _seed_bars(session, inst_svc, ing_svc, c, closes_c)

        acct = ledger.create_account(
            session,
            name="Corr-Bank-Port",
            base_currency="INR",
            initial_cash=Decimal("100000"),
            environment=ExecutionEnvironment.PAPER,
            created_at=ts_a[0],
        )
        _record_buy_fill(
            session,
            ledger,
            acct.id,
            a,
            Decimal("300"),
            Decimal(str(round(closes_a[0], 2))),
            ts_a[0],
        )
        _record_buy_fill(
            session,
            ledger,
            acct.id,
            b,
            Decimal("300"),
            Decimal(str(round(closes_b[0], 2))),
            ts_a[0],
        )
        _record_buy_fill(
            session,
            ledger,
            acct.id,
            c,
            Decimal("350"),
            Decimal(str(round(closes_c[0], 2))),
            ts_a[0],
        )

        eval_ts = ts_a[-1] + timedelta(hours=1)
        corr = CorrelationDiversificationService(settings=settings).analyze_portfolio_correlations(
            session, acct.id, as_of_utc=eval_ts, lookback_bars=40, min_observations=20
        )
        assert corr["holdings_count"] == 3
        high_corr = corr["high_correlation_pairs"]
        assert isinstance(high_corr, list) and len(high_corr) == 3
        assert corr["hidden_concentration_detected"] is True
        assert Decimal(str(corr["correlated_exposure_pct_equity"])) > Decimal("80")

        # Euler risk attribution: component volatility shares sum cleanly to ~100%
        attr = RiskAttributionService(settings=settings).analyze_attribution(
            session, acct.id, as_of_utc=eval_ts
        )
        vol_attr = attr["volatility_attribution"]
        assert isinstance(vol_attr, list) and len(vol_attr) == 3
        share_sum = sum(float(str(r["volatility_contribution_share_pct"])) for r in vol_attr)
        assert share_sum == pytest.approx(100.0, abs=1e-3)

        # Limits breach: 95%+ in single sector FINANCIALS & high correlated exposure
        lim_svc = PortfolioRiskLimitService(settings=settings)
        eval_res = lim_svc.evaluate_limits(
            session,
            acct.id,
            as_of_utc=eval_ts,
            persist_breaches=True,
            idempotency_key="p9-breach-1",
        )
        assert eval_res["overall_status"] == "BREACH"
        breaches = lim_svc.list_breaches(session, acct.id)
        breach_names = {b["limit_name"] for b in breaches}
        assert "MAX_SECTOR_PCT" in breach_names
        assert "MAX_CORRELATED_EXPOSURE_PCT" in breach_names

        # Stress Testing: hypothetical sector shock -20% + vol mult 1.5x, reject <-100%
        scen_svc = StressScenarioService(settings=settings)
        with pytest.raises(DomainValidationError):
            scen_svc.run_hypothetical_scenario(
                session, acct.id, scenario_name="Impossible", market_shock_pct=Decimal("-120")
            )
        hypo = scen_svc.run_hypothetical_scenario(
            session,
            acct.id,
            scenario_name="Banking Crisis -20%",
            as_of_utc=eval_ts,
            sector_shocks_pct={"FINANCIALS": Decimal("-20")},
            volatility_multiplier=Decimal("1.5"),
        )
        assert hypo["is_simulation"] is True
        assert Decimal(str(hypo["estimated_pnl_impact"])) < Decimal("0")

        hist = scen_svc.run_historical_scenario(
            session,
            acct.id,
            scenario_name="Observed Window",
            start_date=ts_a[0].date(),
            end_date=ts_a[-1].date(),
            as_of_utc=eval_ts,
        )
        assert hist["scenario_kind"] == "HISTORICAL"
        assert hist["estimated_pnl_impact"] is not None

        # Backtest integration check
        integ = PortfolioRiskIntegrationService(settings=settings).build_integrated_overview(
            session, acct.id, as_of_utc=eval_ts
        )
        lim_eval_obj = integ["limit_evaluation"]
        assert isinstance(lim_eval_obj, dict)
        assert lim_eval_obj["overall_status"] == "BREACH"
    finally:
        session.close()
