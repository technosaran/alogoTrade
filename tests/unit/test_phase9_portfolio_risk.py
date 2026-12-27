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
from backend.execution.operations_report import PaperOperationsReportService
from backend.market_data.calendars import MarketCalendarService
from backend.market_data.corporate_actions import CorporateActionRegistryService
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
from backend.storage.models.market_data import InstrumentCorporateActionModel
from backend.storage.models.orders_and_audit import OrderFillModel, OrderModel
from backend.storage.models.portfolio import PositionModel
from backend.storage.models.portfolio_risk import PortfolioRiskLimitModel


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


def test_canonical_daily_equity_series_excludes_intraday_events_and_500_cap() -> None:
    """Risk metrics consume uncapped canonical daily EOD equity, never raw intraday event points."""
    session, _ = _make_session()
    try:
        settings = Settings(_env_file=None, TRADING_MODE="paper")
        MarketCalendarService().seed_defaults(session)
        inst_svc = InstrumentService()
        ing_svc = MarketDataIngestionService(inst_svc)
        ledger = PortfolioAccountingService(ing_svc)

        inst = inst_svc.register_instrument(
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
        spec = inst_svc.to_spec(inst)

        # Case 1: 3 trading days with 10 intraday 1m bars each (= 30+ event points).
        # Must yield ONLY 3 daily points (2 daily returns) under min_observations=20.
        lines = ["timestamp,open,high,low,close,volume"]
        day0 = datetime(2026, 1, 5, 4, 0, tzinfo=UTC)  # 09:30 IST
        for d in range(3):
            for m in range(10):
                dt = day0 + timedelta(days=d, minutes=m * 5)
                px = 100.0 + d * 2.0 + (m * 0.25)
                lines.append(f"{dt.isoformat()},{px:.4f},{px + 1:.4f},{px - 1:.4f},{px:.4f},1000")
        batch = CsvMarketDataProvider().parse_csv_text("\n".join(lines), spec, timeframe="1m")
        ing_svc.ingest_batch(session, inst.id, batch, ingest_actor="p9-daily-test")

        acct = ledger.create_account(
            session,
            name="Intraday-Burst",
            base_currency="INR",
            initial_cash=Decimal("10000"),
            reporting_timezone="Asia/Kolkata",
            environment=ExecutionEnvironment.PAPER,
            created_at=day0,
        )
        _record_buy_fill(session, ledger, acct.id, inst, Decimal("10"), Decimal("100"), day0)
        eval_3d = day0 + timedelta(days=2, hours=2)

        rep_3d = PaperOperationsReportService(settings=settings).build_account_report(
            session, acct.id, as_of_utc=eval_3d
        )
        assert len(rep_3d.equity_curve) >= 30
        assert len(rep_3d.daily_equity_curve) == 3

        metrics_3d = AdvancedRiskMetricsService(settings=settings).evaluate_account_risk_metrics(
            session, acct.id, as_of_utc=eval_3d, min_observations=20
        )
        assert metrics_3d["equity_series_granularity"] == "DAILY_END_OF_SESSION"
        assert metrics_3d["observations_count"] == 2
        assert metrics_3d["sharpe_ratio"] is None
        assert metrics_3d["historical_var_pct"] is None

        # Case 2: Add days 3..24 with 25 intraday 1m bars/day (> 500 events across 25 days)
        lines2 = ["timestamp,open,high,low,close,volume"]
        eod_expected: list[float] = []
        # Collect EOD equity for days 0..2 first
        for d in range(3):
            last_px = 100.0 + d * 2.0 + (9 * 0.25)
            eod_expected.append(9000.0 + 10.0 * last_px)
        for d in range(3, 25):
            last_px = 0.0
            for m in range(25):
                dt = day0 + timedelta(days=d, minutes=m * 5)
                px = 105.0 + (d * 0.8) + ((d % 3) - 1) * 1.5 + (m * 0.1)
                last_px = px
                lines2.append(f"{dt.isoformat()},{px:.4f},{px + 1:.4f},{px - 1:.4f},{px:.4f},1000")
            eod_expected.append(9000.0 + 10.0 * last_px)
        batch2 = CsvMarketDataProvider().parse_csv_text("\n".join(lines2), spec, timeframe="1m")
        ing_svc.ingest_batch(session, inst.id, batch2, ingest_actor="p9-daily-test-2")
        eval_25d = day0 + timedelta(days=24, hours=4)

        rep_25d = PaperOperationsReportService(settings=settings).build_account_report(
            session, acct.id, as_of_utc=eval_25d
        )
        # Event-level curve remains capped at 500 and separate; daily holds all 25 days.
        assert len(rep_25d.equity_curve) == 500
        assert len(rep_25d.daily_equity_curve) == 25

        intel_25d = PortfolioIntelligenceService(settings=settings).analyze_portfolio(
            session, acct.id, as_of_utc=eval_25d
        )
        assert isinstance(intel_25d["daily_equity_curve"], list)
        assert len(intel_25d["daily_equity_curve"]) == 25
        assert isinstance(intel_25d["daily_returns"], list)
        assert len(intel_25d["daily_returns"]) == 25

        metrics_25d = AdvancedRiskMetricsService(settings=settings).evaluate_account_risk_metrics(
            session, acct.id, as_of_utc=eval_25d, min_observations=20
        )
        assert metrics_25d["observations_count"] == 24
        assert metrics_25d["sharpe_ratio"] is not None
        ref_rets = np.diff(np.asarray(eod_expected, dtype=float)) / np.asarray(
            eod_expected[:-1], dtype=float
        )
        ref_ann_vol = float(np.std(ref_rets, ddof=1)) * math.sqrt(252.0) * 100.0
        assert float(str(metrics_25d["annualized_volatility_pct"])) == pytest.approx(
            ref_ann_vol, abs=1e-4
        )
    finally:
        session.close()


def test_historical_stress_uses_verified_pit_ca_adjusted_returns_and_rejects_unverified() -> None:
    """Historical stress adjusts verified CAs, respects PIT, & fails closed otherwise."""
    session, _ = _make_session()
    try:
        settings = Settings(_env_file=None, TRADING_MODE="paper")
        MarketCalendarService().seed_defaults(session)
        inst_svc = InstrumentService()
        ing_svc = MarketDataIngestionService(inst_svc)
        ledger = PortfolioAccountingService(ing_svc)
        scen_svc = StressScenarioService(settings=settings)

        split_inst = inst_svc.register_instrument(
            session,
            symbol="SPLITCO",
            exchange="NSE",
            region=MarketRegion.INDIA,
            asset_class=AssetClass.EQUITY,
            currency="INR",
            tick_size=Decimal("0.05"),
            lot_size=Decimal("1"),
            calendar_code="NSE_CASH",
            sector="IT",
        )
        div_inst = inst_svc.register_instrument(
            session,
            symbol="DIVCO",
            exchange="NSE",
            region=MarketRegion.INDIA,
            asset_class=AssetClass.EQUITY,
            currency="INR",
            tick_size=Decimal("0.05"),
            lot_size=Decimal("1"),
            calendar_code="NSE_CASH",
            sector="FMCG",
        )
        unver_inst = inst_svc.register_instrument(
            session,
            symbol="UNVERCO",
            exchange="NSE",
            region=MarketRegion.INDIA,
            asset_class=AssetClass.EQUITY,
            currency="INR",
            tick_size=Decimal("0.05"),
            lot_size=Decimal("1"),
            calendar_code="NSE_CASH",
            sector="AUTO",
        )

        # Window 2026-01-02..2026-01-06:
        # SPLITCO: 2:1 VERIFIED split on 2026-01-04 (raw 100->50, economically 0% return),
        # plus a future VERIFIED split on 2026-01-10 that must NOT leak via PIT cutoff.
        ts_split = _seed_bars(
            session,
            inst_svc,
            ing_svc,
            split_inst,
            [100.0, 100.0, 50.0, 50.0, 50.0, 50.0, 50.0, 50.0, 25.0, 25.0],
            start_day=date(2026, 1, 2),
        )
        session.add(
            InstrumentCorporateActionModel(
                instrument_id=split_inst.id,
                action_type="SPLIT",
                ex_date=date(2026, 1, 4),
                ratio=Decimal("2"),
                cash_amount=Decimal("0"),
                source="verified_exchange_feed",
                verification_status="VERIFIED",
                is_manual_override=False,
                idempotency_key=f"ver-split-1-{split_inst.id}",
            )
        )
        session.add(
            InstrumentCorporateActionModel(
                instrument_id=split_inst.id,
                action_type="SPLIT",
                ex_date=date(2026, 1, 10),
                ratio=Decimal("2"),
                cash_amount=Decimal("0"),
                source="verified_exchange_feed",
                verification_status="VERIFIED",
                is_manual_override=False,
                idempotency_key=f"ver-split-fut-{split_inst.id}",
            )
        )

        # DIVCO: VERIFIED dividend of 5 on 2026-01-04 (raw 100->95, total return 0%)
        _seed_bars(
            session,
            inst_svc,
            ing_svc,
            div_inst,
            [100.0, 100.0, 95.0, 95.0, 95.0, 95.0, 95.0, 95.0, 95.0, 95.0],
            start_day=date(2026, 1, 2),
        )
        session.add(
            InstrumentCorporateActionModel(
                instrument_id=div_inst.id,
                action_type="DIVIDEND",
                ex_date=date(2026, 1, 4),
                ratio=Decimal("1"),
                cash_amount=Decimal("5"),
                source="verified_exchange_feed",
                verification_status="VERIFIED",
                is_manual_override=False,
                idempotency_key=f"ver-div-{div_inst.id}",
            )
        )

        # UNVERCO: raw 100->50 with UNVERIFIED_MANUAL 2:1 split on 2026-01-04 -> must fail closed!
        _seed_bars(
            session,
            inst_svc,
            ing_svc,
            unver_inst,
            [100.0, 100.0, 50.0, 50.0, 50.0],
            start_day=date(2026, 1, 2),
        )
        CorporateActionRegistryService(inst_svc).record_action(
            session,
            instrument_id=unver_inst.id,
            action_type="SPLIT",
            ex_date=date(2026, 1, 4),
            ratio=Decimal("2"),
            verification_status="UNVERIFIED_MANUAL",
        )
        session.flush()

        eval_ts = ts_split[-1] + timedelta(hours=1)
        acct_ok = ledger.create_account(
            session,
            name="CA-Verified-Port",
            base_currency="INR",
            initial_cash=Decimal("100000"),
            environment=ExecutionEnvironment.PAPER,
            created_at=ts_split[0],
        )
        _record_buy_fill(
            session, ledger, acct_ok.id, split_inst, Decimal("100"), Decimal("25"), ts_split[-1]
        )
        _record_buy_fill(
            session, ledger, acct_ok.id, div_inst, Decimal("50"), Decimal("95"), ts_split[-1]
        )

        res_ok = scen_svc.run_historical_scenario(
            session,
            acct_ok.id,
            scenario_name="Split + Dividend Replay",
            start_date=date(2026, 1, 2),
            end_date=date(2026, 1, 6),
            as_of_utc=eval_ts,
        )
        assert Decimal(str(res_ok["estimated_pnl_impact"])) == Decimal("0")
        contribs = res_ok["instrument_contributions"]
        assert isinstance(contribs, list) and len(contribs) == 2
        for c_row in contribs:
            assert c_row["data_status"] == "OBSERVED"
            assert Decimal(str(c_row["applied_shock_pct"])) == Decimal("0")
            assert c_row["corporate_actions_applied_count"] == 1

        # Account holding UNVERCO must fail closed rather than report a -50% split loss
        acct_unver = ledger.create_account(
            session,
            name="CA-Unverified-Port",
            base_currency="INR",
            initial_cash=Decimal("100000"),
            environment=ExecutionEnvironment.PAPER,
            created_at=ts_split[0],
        )
        _record_buy_fill(
            session, ledger, acct_unver.id, unver_inst, Decimal("100"), Decimal("50"), ts_split[4]
        )
        res_unver = scen_svc.run_historical_scenario(
            session,
            acct_unver.id,
            scenario_name="Unverified Split Replay",
            start_date=date(2026, 1, 2),
            end_date=date(2026, 1, 6),
            as_of_utc=ts_split[4] + timedelta(hours=1),
        )
        assert res_unver["estimated_pnl_impact"] is None
        assert res_unver["portfolio_equity_after"] is None
        u_contribs = res_unver["instrument_contributions"]
        assert isinstance(u_contribs, list) and u_contribs[0]["data_status"] == "UNAVAILABLE"
        assert u_contribs[0]["shock_source"] == "CORPORATE_ACTION_ADJUSTMENT_UNAVAILABLE"
    finally:
        session.close()


def test_fail_closed_cannot_be_disabled_via_service_or_persisted_row() -> None:
    """Missing or unreliable risk data must remain UNAVAILABLE regardless of settings."""
    session, _ = _make_session()
    try:
        settings = Settings(_env_file=None, TRADING_MODE="paper")
        MarketCalendarService().seed_defaults(session)
        inst_svc = InstrumentService()
        ledger = PortfolioAccountingService()

        no_bar_inst = inst_svc.register_instrument(
            session,
            symbol="MISSINGPX",
            exchange="NSE",
            region=MarketRegion.INDIA,
            asset_class=AssetClass.EQUITY,
            currency="INR",
            tick_size=Decimal("0.05"),
            lot_size=Decimal("1"),
            calendar_code="NSE_CASH",
        )
        t0 = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)
        acct = ledger.create_account(
            session,
            name="FailClosed-Enforced",
            base_currency="INR",
            initial_cash=Decimal("50000"),
            environment=ExecutionEnvironment.PAPER,
            created_at=t0,
        )
        _record_buy_fill(session, ledger, acct.id, no_bar_inst, Decimal("10"), Decimal("100"), t0)

        lim_svc = PortfolioRiskLimitService(settings=settings)
        with pytest.raises(DomainValidationError, match="fail_closed_on_missing_data"):
            lim_svc.update_limits(
                session,
                acct.id,
                max_single_instrument_pct=Decimal("0.25"),
                warn_single_instrument_pct=Decimal("0.20"),
                max_sector_pct=Decimal("0.40"),
                warn_sector_pct=Decimal("0.32"),
                max_portfolio_drawdown_pct=Decimal("0.20"),
                warn_portfolio_drawdown_pct=Decimal("0.15"),
                max_gross_exposure_pct=Decimal("1.00"),
                warn_gross_exposure_pct=Decimal("0.90"),
                min_cash_reserve_pct=Decimal("0.05"),
                warn_cash_reserve_pct=Decimal("0.10"),
                max_correlated_exposure_pct=Decimal("0.50"),
                warn_correlated_exposure_pct=Decimal("0.40"),
                max_portfolio_volatility_pct=Decimal("0.35"),
                warn_portfolio_volatility_pct=Decimal("0.28"),
                correlation_threshold=Decimal("0.70"),
                lookback_days=60,
                confidence_level=Decimal("0.95"),
                fail_closed_on_missing_data=False,
            )

        # Even if a legacy DB row has fail_closed_on_missing_data=False, evaluate_limits still
        # reports UNAVAILABLE (never silently converting unknown risk to OK).
        session.add(
            PortfolioRiskLimitModel(
                account_id=acct.id,
                version=1,
                max_single_instrument_pct=Decimal("0.25"),
                warn_single_instrument_pct=Decimal("0.20"),
                max_sector_pct=Decimal("0.40"),
                warn_sector_pct=Decimal("0.32"),
                max_portfolio_drawdown_pct=Decimal("0.20"),
                warn_portfolio_drawdown_pct=Decimal("0.15"),
                max_gross_exposure_pct=Decimal("1.00"),
                warn_gross_exposure_pct=Decimal("0.90"),
                min_cash_reserve_pct=Decimal("0.05"),
                warn_cash_reserve_pct=Decimal("0.10"),
                max_correlated_exposure_pct=Decimal("0.50"),
                warn_correlated_exposure_pct=Decimal("0.40"),
                max_portfolio_volatility_pct=Decimal("0.35"),
                warn_portfolio_volatility_pct=Decimal("0.28"),
                correlation_threshold=Decimal("0.70"),
                lookback_days=60,
                confidence_level=Decimal("0.95"),
                fail_closed_on_missing_data=False,
                updated_by="legacy_seed",
                updated_at=t0,
            )
        )
        session.flush()

        ev = lim_svc.evaluate_limits(session, acct.id, as_of_utc=t0 + timedelta(hours=1))
        assert ev["fail_closed_on_missing_data"] is True
        assert ev["overall_status"] == "UNAVAILABLE"
        checks = ev["checks"]
        assert isinstance(checks, list)
        assert all(c["status"] == "UNAVAILABLE" for c in checks)
    finally:
        session.close()
