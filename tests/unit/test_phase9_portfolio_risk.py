"""Comprehensive deterministic tests for Phase 9 Portfolio Intelligence & Risk Management."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
import math
from typing import Any
import uuid
from zoneinfo import ZoneInfo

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
    MarketCalendarOverride,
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
        ist = ZoneInfo("Asia/Kolkata")

        # Generate 25 valid NSE trading days starting 2026-01-05 (skipping weekends & Jan 26).
        # Each session has 26 complete 15m bars from 09:15 IST to 15:30 IST (650 total bars > 500).
        trading_days: list[date] = []
        probe = date(2026, 1, 5)
        while len(trading_days) < 25:
            if probe.weekday() < 5 and probe != date(2026, 1, 26):
                trading_days.append(probe)
            probe += timedelta(days=1)

        def _session_15m_csv(days_slice: list[tuple[int, date]]) -> tuple[str, list[float]]:
            csv_lines = ["timestamp,open,high,low,close,volume"]
            eods: list[float] = []
            for d_idx, d_val in days_slice:
                open_dt = datetime(d_val.year, d_val.month, d_val.day, 9, 15, tzinfo=ist)
                last_px = 0.0
                for step_i in range(26):  # 09:15 .. 15:30 IST inclusive (every 15m)
                    ts_utc = (open_dt + timedelta(minutes=step_i * 15)).astimezone(UTC)
                    px = 100.0 + (d_idx * 0.8) + ((d_idx % 3) - 1) * 1.5 + (step_i * 0.1)
                    last_px = px
                    csv_lines.append(
                        f"{ts_utc.isoformat()},{px:.4f},{px + 1:.4f},{px - 1:.4f},{px:.4f},1000"
                    )
                eods.append(9000.0 + 10.0 * last_px)
            return "\n".join(csv_lines), eods

        # Case 1: First 3 complete NSE trading days (= 78 event points) -> 3 VERIFIED_EOD.
        csv_3d, eod_3d = _session_15m_csv([(i, trading_days[i]) for i in range(3)])
        batch_3d = CsvMarketDataProvider().parse_csv_text(csv_3d, spec, timeframe="15m")
        ing_svc.ingest_batch(session, inst.id, batch_3d, ingest_actor="p9-daily-test")

        buy_ts = datetime(
            trading_days[0].year, trading_days[0].month, trading_days[0].day, 9, 15, tzinfo=ist
        ).astimezone(UTC)
        acct = ledger.create_account(
            session,
            name="Intraday-Burst",
            base_currency="INR",
            initial_cash=Decimal("10000"),
            reporting_timezone="Asia/Kolkata",
            environment=ExecutionEnvironment.PAPER,
            created_at=buy_ts,
        )
        _record_buy_fill(session, ledger, acct.id, inst, Decimal("10"), Decimal("100"), buy_ts)
        eval_3d = datetime(
            trading_days[2].year, trading_days[2].month, trading_days[2].day, 16, 0, tzinfo=ist
        ).astimezone(UTC)

        rep_3d = PaperOperationsReportService(settings=settings).build_account_report(
            session, acct.id, as_of_utc=eval_3d
        )
        assert len(rep_3d.equity_curve) >= 75
        assert len(rep_3d.daily_equity_curve) == 3
        assert all(pt["status"] == "VERIFIED_EOD" for pt in rep_3d.daily_equity_curve)

        metrics_3d = AdvancedRiskMetricsService(settings=settings).evaluate_account_risk_metrics(
            session, acct.id, as_of_utc=eval_3d, min_observations=20
        )
        assert metrics_3d["equity_series_granularity"] == "DAILY_END_OF_SESSION"
        assert metrics_3d["observations_count"] == 2
        assert metrics_3d["verified_eod_observations_count"] == 3
        assert metrics_3d["sharpe_ratio"] is None
        assert metrics_3d["historical_var_pct"] is None

        # Case 2: Add remaining 22 trading days (650 total 15m bars > 500 event cap across 25 days)
        csv_22d, eod_22d = _session_15m_csv([(i, trading_days[i]) for i in range(3, 25)])
        eod_expected = eod_3d + eod_22d
        batch_22d = CsvMarketDataProvider().parse_csv_text(csv_22d, spec, timeframe="15m")
        ing_svc.ingest_batch(session, inst.id, batch_22d, ingest_actor="p9-daily-test-2")
        eval_25d = datetime(
            trading_days[24].year, trading_days[24].month, trading_days[24].day, 16, 0, tzinfo=ist
        ).astimezone(UTC)

        rep_25d = PaperOperationsReportService(settings=settings).build_account_report(
            session, acct.id, as_of_utc=eval_25d
        )
        # Event-level curve remains capped at 500 and separate; daily holds all 25 trading days.
        assert len(rep_25d.equity_curve) == 500
        assert len(rep_25d.daily_equity_curve) == 25
        assert all(pt["status"] == "VERIFIED_EOD" for pt in rep_25d.daily_equity_curve)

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
        assert metrics_25d["verified_eod_observations_count"] == 25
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


def _ingest_15m_session(
    session: Session,
    inst_svc: InstrumentService,
    ing_svc: MarketDataIngestionService,
    inst: Any,
    session_date: date,
    open_t: time,
    close_t: time,
    *,
    tz_name: str = "Asia/Kolkata",
    base_px: float = 100.0,
    skip_mid: bool = False,
    stop_early_mins: int = 0,
    delay_minutes: int = 0,
    reverse_order: bool = False,
    duplicate_identical: bool = False,
) -> list[datetime]:
    tz = ZoneInfo(tz_name)
    start_local = datetime(
        session_date.year,
        session_date.month,
        session_date.day,
        open_t.hour,
        open_t.minute,
        tzinfo=tz,
    )
    end_local = datetime(
        session_date.year,
        session_date.month,
        session_date.day,
        close_t.hour,
        close_t.minute,
        tzinfo=tz,
    ) - timedelta(minutes=stop_early_mins)
    rows: list[tuple[datetime, float]] = []
    cur = start_local
    idx = 0
    while cur <= end_local:
        if skip_mid and idx in {4, 5}:
            cur += timedelta(minutes=15)
            idx += 1
            continue
        rows.append((cur.astimezone(UTC), base_px + idx * 0.2))
        cur += timedelta(minutes=15)
        idx += 1
    if duplicate_identical and rows:
        rows.append(rows[-1])
    if reverse_order:
        rows.reverse()
    csv_lines = ["timestamp,open,high,low,close,volume"]
    for ts_u, px in rows:
        csv_lines.append(f"{ts_u.isoformat()},{px:.4f},{px + 1:.4f},{px - 1:.4f},{px:.4f},1000")
    spec = inst_svc.to_spec(inst)
    batch = CsvMarketDataProvider().parse_csv_text(
        "\n".join(csv_lines),
        spec,
        timeframe="15m",
        is_delayed=delay_minutes > 0,
        delay_minutes=delay_minutes,
    )
    ing_svc.ingest_batch(session, inst.id, batch, ingest_actor="p9-eod-suite")
    return [r[0] for r in rows]


def test_eod_session_validation_complete_missing_final_intermediate_early_holiday() -> None:
    """Cover complete NSE session, missing final/mid bars, early close, & exchange holiday."""
    session, _ = _make_session()
    try:
        settings = Settings(_env_file=None, TRADING_MODE="paper")
        cal_svc = MarketCalendarService()
        cal_svc.seed_defaults(session)
        inst_svc = InstrumentService()
        ing_svc = MarketDataIngestionService(inst_svc)
        ledger = PortfolioAccountingService(ing_svc)
        ist = ZoneInfo("Asia/Kolkata")

        inst = inst_svc.register_instrument(
            session,
            symbol="SBIN",
            exchange="NSE",
            region=MarketRegion.INDIA,
            asset_class=AssetClass.EQUITY,
            currency="INR",
            tick_size=Decimal("0.05"),
            lot_size=Decimal("1"),
            calendar_code="NSE_CASH",
            sector="FINANCIALS",
        )
        # Early closure override on 2026-01-28 (09:15..13:00 IST)
        cal_svc.upsert_override(
            session,
            MarketCalendarOverride(
                calendar_code="NSE_CASH",
                session_date=date(2026, 1, 28),
                name="Budget Early Close",
                is_closed=False,
                open_local=time(9, 15),
                close_local=time(13, 0),
                override_type="EARLY_CLOSE",
            ),
        )

        # Day 1 (Jan 23, Fri): complete NSE session 09:15..15:30 IST -> VERIFIED_EOD
        _ingest_15m_session(
            session,
            inst_svc,
            ing_svc,
            inst,
            date(2026, 1, 23),
            time(9, 15),
            time(15, 30),
            base_px=100.0,
        )
        # Jan 26 (Mon): Republic Day holiday, even with spurious bar -> INVALID_SESSION.
        _ingest_15m_session(
            session,
            inst_svc,
            ing_svc,
            inst,
            date(2026, 1, 26),
            time(9, 15),
            time(15, 30),
            base_px=105.0,
        )
        # Day 2 (Jan 27, Tue): missing final intraday bars (stops 15:00) -> INCOMPLETE_SESSION
        _ingest_15m_session(
            session,
            inst_svc,
            ing_svc,
            inst,
            date(2026, 1, 27),
            time(9, 15),
            time(15, 30),
            base_px=110.0,
            stop_early_mins=30,
        )
        # Day 3 (Jan 28, Wed): complete early-close session 09:15..13:00 -> VERIFIED_EOD
        _ingest_15m_session(
            session,
            inst_svc,
            ing_svc,
            inst,
            date(2026, 1, 28),
            time(9, 15),
            time(13, 0),
            base_px=112.0,
        )
        # Day 4 (Jan 29, Thu): missing intermediate bars -> INCOMPLETE_SESSION
        _ingest_15m_session(
            session,
            inst_svc,
            ing_svc,
            inst,
            date(2026, 1, 29),
            time(9, 15),
            time(15, 30),
            base_px=114.0,
            skip_mid=True,
        )
        # Day 5 (Jan 30, Fri): complete session -> VERIFIED_EOD
        _ingest_15m_session(
            session,
            inst_svc,
            ing_svc,
            inst,
            date(2026, 1, 30),
            time(9, 15),
            time(15, 30),
            base_px=120.0,
        )

        t_buy = datetime(2026, 1, 23, 9, 15, tzinfo=ist).astimezone(UTC)
        acct = ledger.create_account(
            session,
            name="EOD-Validation-1",
            base_currency="INR",
            initial_cash=Decimal("10000"),
            reporting_timezone="Asia/Kolkata",
            environment=ExecutionEnvironment.PAPER,
            created_at=t_buy,
        )
        _record_buy_fill(session, ledger, acct.id, inst, Decimal("10"), Decimal("100"), t_buy)

        eval_utc = datetime(2026, 1, 30, 16, 0, tzinfo=ist).astimezone(UTC)
        rep = PaperOperationsReportService(settings=settings).build_account_report(
            session, acct.id, as_of_utc=eval_utc
        )
        by_date = {row["trading_date"]: row for row in rep.daily_equity_curve}
        assert by_date[date(2026, 1, 23)]["status"] == "VERIFIED_EOD"
        assert by_date[date(2026, 1, 26)]["status"] == "INVALID_SESSION"
        assert by_date[date(2026, 1, 26)]["equity"] is None
        assert by_date[date(2026, 1, 27)]["status"] == "INCOMPLETE_SESSION"
        assert by_date[date(2026, 1, 27)]["equity"] is None
        assert by_date[date(2026, 1, 28)]["status"] == "VERIFIED_EOD"
        assert by_date[date(2026, 1, 29)]["status"] == "INCOMPLETE_SESSION"
        assert by_date[date(2026, 1, 30)]["status"] == "VERIFIED_EOD"

        # Incomplete sessions break return continuity: Jan 23->28 and Jan 28->30 must NOT bridge!
        metrics = AdvancedRiskMetricsService(settings=settings).evaluate_account_risk_metrics(
            session, acct.id, as_of_utc=eval_utc, min_observations=5
        )
        assert metrics["verified_eod_observations_count"] == 3
        assert metrics["observations_count"] == 0  # zero consecutive VERIFIED_EOD pairs!
        assert metrics["sharpe_ratio"] is None
        assert metrics["historical_volatility_pct"] is None
    finally:
        session.close()


def test_eod_validation_delayed_duplicate_out_of_order_stale_and_no_leakage() -> None:
    """Cover delayed bars, duplicate & out-of-order bars, stale gaps, & no future leakage."""
    session, _ = _make_session()
    try:
        settings = Settings(
            _env_file=None,
            TRADING_MODE="paper",
            PAPER_MAX_INTRADAY_DELAY_MINUTES=0,
            PAPER_ALLOW_DELAYED_EXECUTION=False,
        )
        MarketCalendarService().seed_defaults(session)
        inst_svc = InstrumentService()
        ing_svc = MarketDataIngestionService(inst_svc)
        ledger = PortfolioAccountingService(ing_svc)
        ist = ZoneInfo("Asia/Kolkata")

        inst = inst_svc.register_instrument(
            session,
            symbol="LT",
            exchange="NSE",
            region=MarketRegion.INDIA,
            asset_class=AssetClass.EQUITY,
            currency="INR",
            tick_size=Decimal("0.05"),
            lot_size=Decimal("1"),
            calendar_code="NSE_CASH",
            sector="INDUSTRIALS",
        )
        # Day 1 (Jan 5): out-of-order + duplicate identical bars -> VERIFIED_EOD
        _ingest_15m_session(
            session,
            inst_svc,
            ing_svc,
            inst,
            date(2026, 1, 5),
            time(9, 15),
            time(15, 30),
            base_px=100.0,
            reverse_order=True,
            duplicate_identical=True,
        )
        # Day 2 (Jan 6): NO bars at all -> STALE_DATA (never forward-filled from Jan 5!)
        # Day 3 (Jan 7): delayed final bars (delay=15m) -> STALE_DATA when disallowed;
        # when evaluated at 15:35 IST before available_at=15:45 -> INCOMPLETE_SESSION.
        _ingest_15m_session(
            session,
            inst_svc,
            ing_svc,
            inst,
            date(2026, 1, 7),
            time(9, 15),
            time(15, 30),
            base_px=110.0,
            delay_minutes=15,
        )
        # Day 4 (Jan 8): future complete session (must never leak into Jan 7 as-of!)
        _ingest_15m_session(
            session,
            inst_svc,
            ing_svc,
            inst,
            date(2026, 1, 8),
            time(9, 15),
            time(15, 30),
            base_px=120.0,
        )

        t_buy = datetime(2026, 1, 5, 9, 15, tzinfo=ist).astimezone(UTC)
        acct = ledger.create_account(
            session,
            name="EOD-Validation-2",
            base_currency="INR",
            initial_cash=Decimal("10000"),
            reporting_timezone="Asia/Kolkata",
            environment=ExecutionEnvironment.PAPER,
            created_at=t_buy,
        )
        _record_buy_fill(session, ledger, acct.id, inst, Decimal("10"), Decimal("100"), t_buy)

        # Evaluate at 15:35 IST on Jan 7 (before 15:45 IST delayed availability, before Jan 8)
        eval_jan7_early = datetime(2026, 1, 7, 15, 35, tzinfo=ist).astimezone(UTC)
        rep_early = PaperOperationsReportService(settings=settings).build_account_report(
            session, acct.id, as_of_utc=eval_jan7_early
        )
        by_d_early = {row["trading_date"]: row for row in rep_early.daily_equity_curve}
        assert by_d_early[date(2026, 1, 5)]["status"] == "VERIFIED_EOD"
        assert by_d_early[date(2026, 1, 6)]["status"] == "STALE_DATA"
        assert by_d_early[date(2026, 1, 6)]["equity"] is None
        assert by_d_early[date(2026, 1, 7)]["status"] == "INCOMPLETE_SESSION"
        assert date(2026, 1, 8) not in by_d_early  # No future-data leakage!

        # Evaluate after delay arrives (16:00 IST on Jan 7): delayed intraday feed -> STALE_DATA
        eval_jan7_late = datetime(2026, 1, 7, 16, 0, tzinfo=ist).astimezone(UTC)
        rep_late = PaperOperationsReportService(settings=settings).build_account_report(
            session, acct.id, as_of_utc=eval_jan7_late
        )
        by_d_late = {row["trading_date"]: row for row in rep_late.daily_equity_curve}
        assert by_d_late[date(2026, 1, 7)]["status"] == "STALE_DATA"
    finally:
        session.close()


def test_eod_multi_exchange_calendars_and_incomplete_followed_by_complete() -> None:
    """Validate multi-exchange EOD synchronization and unbridged incomplete->complete transition."""
    session, _ = _make_session()
    try:
        settings = Settings(_env_file=None, TRADING_MODE="paper")
        MarketCalendarService().seed_defaults(session)
        inst_svc = InstrumentService()
        ing_svc = MarketDataIngestionService(inst_svc)
        ledger = PortfolioAccountingService(ing_svc)

        # NSE (Asia/Kolkata, 03:45..10:00 UTC) & LSE (Europe/London, 08:00..16:30 UTC)
        nse_inst = inst_svc.register_instrument(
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
        lse_inst = inst_svc.register_instrument(
            session,
            symbol="GLOB",
            exchange="LSE",
            region=MarketRegion.GLOBAL,
            asset_class=AssetClass.EQUITY,
            currency="INR",
            tick_size=Decimal("0.01"),
            lot_size=Decimal("1"),
            calendar_code="LSE_CASH",
            sector="IT",
        )

        # 8 trading days (Jan 19..29; Jan 26 NSE-only holiday; Jan 21 LSE incomplete)
        days = [
            date(2026, 1, 19),
            date(2026, 1, 20),
            date(2026, 1, 21),
            date(2026, 1, 22),
            date(2026, 1, 23),
            date(2026, 1, 27),
            date(2026, 1, 28),
            date(2026, 1, 29),
        ]
        for idx, d_val in enumerate(days):
            _ingest_15m_session(
                session,
                inst_svc,
                ing_svc,
                nse_inst,
                d_val,
                time(9, 15),
                time(15, 30),
                tz_name="Asia/Kolkata",
                base_px=100.0 + idx * 2.0,
            )
            # LSE incomplete on Jan 21, complete otherwise; plus Jan 26 (LSE open, NSE closed)
            _ingest_15m_session(
                session,
                inst_svc,
                ing_svc,
                lse_inst,
                d_val,
                time(8, 0),
                time(16, 30),
                tz_name="Europe/London",
                base_px=200.0 + idx * 3.0,
                stop_early_mins=30 if d_val == date(2026, 1, 21) else 0,
            )
        # LSE open on Jan 26 (while NSE closed for Republic Day)
        _ingest_15m_session(
            session,
            inst_svc,
            ing_svc,
            lse_inst,
            date(2026, 1, 26),
            time(8, 0),
            time(16, 30),
            tz_name="Europe/London",
            base_px=215.0,
        )

        t_buy = datetime(2026, 1, 19, 4, 0, tzinfo=UTC)
        acct = ledger.create_account(
            session,
            name="Multi-Exchange-Port",
            base_currency="INR",
            initial_cash=Decimal("20000"),
            reporting_timezone="UTC",
            environment=ExecutionEnvironment.PAPER,
            created_at=t_buy,
        )
        _record_buy_fill(session, ledger, acct.id, nse_inst, Decimal("10"), Decimal("100"), t_buy)
        _record_buy_fill(
            session,
            ledger,
            acct.id,
            lse_inst,
            Decimal("10"),
            Decimal("200"),
            datetime(2026, 1, 19, 8, 5, tzinfo=UTC),
        )

        # At 12:00 UTC on Jan 29: NSE closed (10:00) but LSE (16:30) still open -> INCOMPLETE
        eval_mid_jan29 = datetime(2026, 1, 29, 12, 0, tzinfo=UTC)
        rep_mid = PaperOperationsReportService(settings=settings).build_account_report(
            session, acct.id, as_of_utc=eval_mid_jan29
        )
        by_d_mid = {row["trading_date"]: row for row in rep_mid.daily_equity_curve}
        assert by_d_mid[date(2026, 1, 29)]["status"] == "INCOMPLETE_SESSION"
        assert (
            by_d_mid[date(2026, 1, 26)]["status"] == "INVALID_SESSION"
        )  # NSE closed while LSE open
        assert by_d_mid[date(2026, 1, 21)]["status"] == "INCOMPLETE_SESSION"  # LSE incomplete

        # At 17:00 UTC on Jan 29: BOTH NSE and LSE have closed -> Jan 29 is VERIFIED_EOD
        eval_eod_jan29 = datetime(2026, 1, 29, 17, 0, tzinfo=UTC)
        rep_eod = PaperOperationsReportService(settings=settings).build_account_report(
            session, acct.id, as_of_utc=eval_eod_jan29
        )
        by_d_eod = {row["trading_date"]: row for row in rep_eod.daily_equity_curve}
        assert by_d_eod[date(2026, 1, 29)]["status"] == "VERIFIED_EOD"

        # Valid consecutive VERIFIED_EOD pairs:
        # Seg 1: Jan 19 -> Jan 20 (1 return)
        # (Jan 21 is INCOMPLETE_SESSION -> breaks continuity!)
        # Seg 2: Jan 22 -> Jan 23 (1 return)
        # (Jan 26 is INVALID_SESSION partial cross-exchange holiday -> breaks continuity!)
        # Seg 3: Jan 27 -> Jan 28 -> Jan 29 (2 returns)
        # Total = 4 unbridged daily returns! Insufficient for min_observations=5 -> UNAVAILABLE!
        metrics = AdvancedRiskMetricsService(settings=settings).evaluate_account_risk_metrics(
            session, acct.id, as_of_utc=eval_eod_jan29, min_observations=5
        )
        assert metrics["verified_eod_observations_count"] == 7
        assert metrics["observations_count"] == 4
        assert metrics["sharpe_ratio"] is None
        assert metrics["historical_var_pct"] is None
        assert metrics["recovery_status"] == "UNAVAILABLE"
    finally:
        session.close()


def test_eod_special_session_missing_coverage_invalid_ohlcv_and_missing_data() -> None:
    """Cover SPECIAL_SESSION, out-of-coverage calendar, invalid OHLCV, & missing first day."""
    from sqlalchemy import select

    from backend.storage.models.calendars import CalendarOverrideModel, TradingCalendarModel
    from backend.storage.models.market_data import OhlcvBarModel

    session, _ = _make_session()
    try:
        settings = Settings(_env_file=None, TRADING_MODE="paper")
        MarketCalendarService().seed_defaults(session)
        inst_svc = InstrumentService()
        ing_svc = MarketDataIngestionService(inst_svc)
        ledger = PortfolioAccountingService(ing_svc)
        ist = ZoneInfo("Asia/Kolkata")

        # Register custom calendar covering only Jan 2..Jan 7, with Saturday Jan 3 SPECIAL_SESSION
        cal = TradingCalendarModel(
            code="NSE_SPEC_TEST",
            exchange="NSE",
            timezone="Asia/Kolkata",
            session_open_local=time(9, 15),
            session_close_local=time(15, 30),
            trading_weekdays=[0, 1, 2, 3, 4],
            version="2026.1",
            coverage_start_date=date(2026, 1, 2),
            coverage_end_date=date(2026, 1, 7),
            verification_status="USER_ATTESTED",
        )
        session.add(cal)
        session.flush()
        session.add(
            CalendarOverrideModel(
                calendar_code=cal.code,
                session_date=date(2026, 1, 3),
                override_type="SPECIAL_SESSION",
                is_closed=False,
                open_local=time(18, 15),
                close_local=time(19, 15),
                name="Special Weekend Test Session",
                version="2026.1",
            )
        )
        session.flush()

        inst = inst_svc.register_instrument(
            session,
            symbol="SPEC",
            exchange="NSE",
            region=MarketRegion.INDIA,
            asset_class=AssetClass.EQUITY,
            currency="INR",
            tick_size=Decimal("0.05"),
            lot_size=Decimal("1"),
            calendar_code="NSE_SPEC_TEST",
            sector="IT",
        )

        # Jan 2 (Fri): NO bars -> MISSING_MARKET_DATA (first day held, no prior bars)
        # Jan 3 (Sat): complete SPECIAL_SESSION 18:15..19:15 IST -> VERIFIED_EOD
        _ingest_15m_session(
            session,
            inst_svc,
            ing_svc,
            inst,
            date(2026, 1, 3),
            time(18, 15),
            time(19, 15),
            base_px=105.0,
        )
        # Jan 5 (Mon): complete regular session -> VERIFIED_EOD
        _ingest_15m_session(
            session,
            inst_svc,
            ing_svc,
            inst,
            date(2026, 1, 5),
            time(9, 15),
            time(15, 30),
            base_px=108.0,
        )
        # Jan 6 (Tue): complete timestamps, corrupted intermediate bar -> UNAVAILABLE
        jan6_ts = _ingest_15m_session(
            session,
            inst_svc,
            ing_svc,
            inst,
            date(2026, 1, 6),
            time(9, 15),
            time(15, 30),
            base_px=110.0,
        )
        bad_bar = session.execute(
            select(OhlcvBarModel).where(
                OhlcvBarModel.instrument_id == inst.id,
                OhlcvBarModel.bar_timestamp == jan6_ts[4],
                OhlcvBarModel.timeframe == "15m",
            )
        ).scalar_one()
        bad_bar.open = bad_bar.high + Decimal("10.00")  # open > high -> invalid OHLCV envelope!
        session.flush()
        # Jan 8 (Thu): outside calendar coverage_end_date (Jan 7) -> INVALID_SESSION
        _ingest_15m_session(
            session,
            inst_svc,
            ing_svc,
            inst,
            date(2026, 1, 8),
            time(9, 15),
            time(15, 30),
            base_px=112.0,
        )

        t_buy = datetime(2026, 1, 2, 9, 15, tzinfo=ist).astimezone(UTC)
        acct = ledger.create_account(
            session,
            name="EOD-Special-Cov",
            base_currency="INR",
            initial_cash=Decimal("10000"),
            reporting_timezone="Asia/Kolkata",
            environment=ExecutionEnvironment.PAPER,
            created_at=t_buy,
        )
        _record_buy_fill(session, ledger, acct.id, inst, Decimal("10"), Decimal("100"), t_buy)

        eval_utc = datetime(2026, 1, 8, 16, 0, tzinfo=ist).astimezone(UTC)
        rep = PaperOperationsReportService(settings=settings).build_account_report(
            session, acct.id, as_of_utc=eval_utc
        )
        by_d = {row["trading_date"]: row for row in rep.daily_equity_curve}
        assert by_d[date(2026, 1, 2)]["status"] == "MISSING_MARKET_DATA"
        assert by_d[date(2026, 1, 3)]["status"] == "VERIFIED_EOD"
        assert date(2026, 1, 4) not in by_d  # Quiet Sunday holiday generates zero observations!
        assert by_d[date(2026, 1, 5)]["status"] == "VERIFIED_EOD"
        assert by_d[date(2026, 1, 6)]["status"] == "UNAVAILABLE"  # Corrupted intermediate bar
        assert by_d[date(2026, 1, 8)]["status"] == "INVALID_SESSION"  # Out of calendar coverage
        assert by_d[date(2026, 1, 8)]["breaks_continuity"] is True
    finally:
        session.close()


def test_phase9_calendar_days_vs_trading_sessions_regression() -> None:
    """25 calendar days (Jan 2-26) only yield 16 NSE sessions (15 returns); 25 sessions yield 24."""
    session, _ = _make_session()
    settings = Settings(_env_file=None, TRADING_MODE="paper")
    try:
        cal_svc = MarketCalendarService()
        cal_svc.seed_defaults(session)
        inst_svc = InstrumentService()
        inst = inst_svc.register_instrument(
            session,
            symbol="NSE24REG",
            exchange="NSE",
            region=MarketRegion.INDIA,
            asset_class=AssetClass.EQUITY,
            currency="INR",
            tick_size=Decimal("0.05"),
            lot_size=Decimal("1"),
            calendar_code="NSE_CASH",
            sector="IT",
        )
        ing_svc = MarketDataIngestionService(inst_svc)

        # Part 1: 25 calendar days starting Jan 2, 2026 contains 8 weekend days + Jan 26 holiday
        cal_lines = ["timestamp,open,high,low,close,volume"]
        for i in range(25):
            dt = datetime(2026, 1, 2, 10, 0, tzinfo=UTC) + timedelta(days=i)
            px = 100.0 + i * 2.0 - (i % 3) * 3.0
            cal_lines.append(f"{dt.isoformat()},{px},{px + 2},{px - 2},{px},10000")
        cal_batch = CsvMarketDataProvider().parse_csv_text(
            "\n".join(cal_lines), inst_svc.to_spec(inst), timeframe="1d"
        )
        ing_svc.ingest_batch(session, inst.id, cal_batch, ingest_actor="p9_cal_reg")

        ledger = PortfolioAccountingService(ing_svc)
        acct = ledger.create_account(
            session,
            name="P9-Cal-vs-Trading",
            base_currency="INR",
            initial_cash=Decimal("10000"),
            environment=ExecutionEnvironment.PAPER,
            created_at=datetime(2026, 1, 2, 10, 0, tzinfo=UTC),
        )
        _record_buy_fill(
            session,
            ledger,
            acct.id,
            inst,
            Decimal("10"),
            Decimal("100"),
            datetime(2026, 1, 2, 10, 0, tzinfo=UTC),
        )

        m_cal = AdvancedRiskMetricsService(settings=settings).evaluate_account_risk_metrics(
            session, acct.id, as_of_utc=datetime(2026, 1, 26, 11, 0, tzinfo=UTC), lookback_bars=60
        )
        assert m_cal["observations_count"] == 15

        # Part 2: 25 consecutive valid NSE trading days yields 24 verified daily returns
        more_lines = ["timestamp,open,high,low,close,volume"]
        trading_days: list[datetime] = []
        cand = date(2026, 1, 2)
        while len(trading_days) < 25:
            sess_chk = cal_svc.evaluate_session(
                session, "NSE_CASH", datetime(cand.year, cand.month, cand.day, 5, 0, tzinfo=UTC)
            )
            if sess_chk.is_open:
                trading_days.append(datetime(cand.year, cand.month, cand.day, 10, 0, tzinfo=UTC))
            cand += timedelta(days=1)
        for i, dt in enumerate(trading_days):
            if dt.date() <= date(2026, 1, 26):
                continue
            px = 120.0 + i * 2.0 - (i % 3) * 3.0
            more_lines.append(f"{dt.isoformat()},{px},{px + 2},{px - 2},{px},10000")
        more_batch = CsvMarketDataProvider().parse_csv_text(
            "\n".join(more_lines), inst_svc.to_spec(inst), timeframe="1d"
        )
        ing_svc.ingest_batch(session, inst.id, more_batch, ingest_actor="p9_cal_reg")
        m_trade = AdvancedRiskMetricsService(settings=settings).evaluate_account_risk_metrics(
            session,
            acct.id,
            as_of_utc=trading_days[-1] + timedelta(hours=1),
            lookback_bars=60,
        )
        assert m_trade["observations_count"] == 24
    finally:
        session.close()
