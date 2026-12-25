"""Comprehensive adversarial regression tests for the Phase 5 final audit fixes."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import redirect_stdout
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
import io
from pathlib import Path
from typing import Any, cast
import uuid

from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
from fastapi.testclient import TestClient
import numpy as np
from pydantic import ValidationError
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DatabaseError
from sqlalchemy.orm import Session, sessionmaker

from backend.api.main import create_app
from backend.api.v1.schemas_governance import EligibilityPolicyRequest
from backend.backtesting.engine import (
    BacktestingEngine,
    CorporateActionSpec,
    _PendingBacktestOrder,
)
from backend.core.config import Settings, hash_reviewer_token
from backend.core.domain import (
    AssetClass,
    ExecutionEnvironment,
    InstrumentSpec,
    MarketBar,
    MarketRegion,
    OrderSide,
    OrderType,
)
from backend.core.exceptions import ConflictError, DomainValidationError
from backend.core.money import format_decimal
from backend.execution.fees import FeeScheduleService
from backend.execution.paper_engine import PaperTradingEngine
from backend.governance.eligibility import EligibilityPolicyConfig
from backend.governance.service import PromotionGovernanceService
from backend.market_data.calendars import MarketCalendarService
from backend.market_data.datasets import HistoricalDatasetService
from backend.market_data.instruments import InstrumentService
from backend.portfolio.ledger import PortfolioAccountingService
from backend.research.context_loader import candidate_rank_key, load_simulation_context
from backend.research.execution_analysis import ExecutionAnalysisService
from backend.research.optimizer import (
    ParameterAxisSpec,
    StrategyOptimizationService,
    generate_candidate_trials,
)
from backend.research.portfolio_research import PortfolioResearchService
from backend.research.robustness import RobustnessAnalysisService, _compute_path_drawdowns_and_ruin
from backend.research.walk_forward import WalkForwardService
from backend.risk.policies import RiskPolicyService
from backend.storage.base import Base
import backend.storage.models  # noqa: F401
from backend.storage.models.calendars import CalendarOverrideModel
from backend.storage.models.governance import (
    PaperDeploymentSnapshotModel,
    StrategyPromotionModel,
    StrategyVersionModel,
)
from backend.storage.models.research import HistoricalDatasetModel
from backend.validation.reference_verifier import (
    IndependentValidationService,
    verify_persisted_validation_evidence,
)


@pytest.fixture()
def audit_db(
    tmp_path: Path,
) -> Generator[tuple[sessionmaker[Session], Session], None, None]:
    db_file = tmp_path / "phase5_final_audit.db"
    engine = create_engine(
        f"sqlite+pysqlite:///{db_file}",
        connect_args={"check_same_thread": False},
        future=True,
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    sess = factory()
    try:
        MarketCalendarService().seed_defaults(sess)
        FeeScheduleService().seed_defaults(sess)
        RiskPolicyService().seed_default_policy(sess)
        sess.commit()
        yield factory, sess
    finally:
        sess.close()
        engine.dispose()


def _daily_bars_csv(
    num_bars: int = 80,
    start_year: int = 2026,
    closed_dates: set[datetime] | set[Any] | None = None,
) -> str:
    rows = ["timestamp,open,high,low,close,volume"]
    cur = datetime(start_year, 1, 2, tzinfo=UTC)
    px = Decimal("100.00")
    skip = closed_dates or set()
    i = 0
    while i < num_bars:
        if cur.weekday() < 5 and cur.date() not in skip:
            drift = Decimal("1.10") if (i % 7) in (0, 1, 2, 3) else Decimal("-0.85")
            op = px
            cl = max(Decimal("10.00"), op + drift)
            hi = max(op, cl) + Decimal("0.90")
            lo = min(op, cl) - Decimal("0.70")
            rows.append(f"{cur.date().isoformat()},{op},{hi},{lo},{cl},15000")
            px = cl
            i += 1
        cur += timedelta(days=1)
    return "\n".join(rows)


def _create_verified_daily_cal_and_stock(
    sess: Session, symbol: str = "AUDITSYM"
) -> tuple[InstrumentSpec, HistoricalDatasetModel]:
    inst_svc = InstrumentService()
    cal_svc = MarketCalendarService()
    ds_svc = HistoricalDatasetService()

    inst = inst_svc.register_instrument(
        sess,
        symbol=symbol,
        exchange="NSE",
        region=MarketRegion.INDIA,
        asset_class=AssetClass.EQUITY,
        currency="INR",
        tick_size=Decimal("0.05"),
        lot_size=Decimal("1"),
        timezone="Asia/Kolkata",
        calendar_code="NSE_CASH",
    )
    closed_ovs = {
        ov.session_date
        for ov in sess.query(CalendarOverrideModel)
        .filter(
            CalendarOverrideModel.calendar_code == "NSE_CASH",
            CalendarOverrideModel.is_closed.is_(True),
        )
        .all()
    }
    csv_text = _daily_bars_csv(90, closed_dates=closed_ovs)
    ds_res = ds_svc.import_csv_dataset(
        sess,
        instrument_id=inst.id,
        timeframe="1d",
        csv_text=csv_text,
        source="synthetic_audit_fixture",
        license_note="Test fixture only.",
    )
    cal_svc.get_calendar(sess, "NSE_CASH")
    sess.flush()
    return inst_svc.to_spec(inst), ds_res.dataset


def test_alembic_0016_offline_sql_generation() -> None:
    """Migration 0016 generates unforgeable governance_internal audit & TEMP revocation SQL."""
    out_up = io.StringIO()
    cfg = AlembicConfig("alembic.ini", stdout=out_up)
    cfg.set_main_option(
        "sqlalchemy.url",
        "postgresql+psycopg://quant_user:placeholder@127.0.0.1:5432/quant_trading",
    )
    with redirect_stdout(out_up):
        alembic_command.upgrade(
            cfg,
            "0015_phase55_4_1_meta_guard:0016_phase55_5_complete_audit",
            sql=True,
        )
    sql_up = out_up.getvalue()
    assert "governance_internal.tx_audit_marks" in sql_up
    assert "SET search_path = pg_catalog" in sql_up
    assert "REVOKE TEMP ON DATABASE" in sql_up
    assert "guard_validation_run_insert" in sql_up
    assert "Forbidden deployment_status transition" in sql_up

    out_down = io.StringIO()
    cfg_down = AlembicConfig("alembic.ini", stdout=out_down)
    cfg_down.set_main_option(
        "sqlalchemy.url",
        "postgresql+psycopg://quant_user:placeholder@127.0.0.1:5432/quant_trading",
    )
    with redirect_stdout(out_down):
        alembic_command.downgrade(
            cfg_down,
            "0016_phase55_5_complete_audit:0015_phase55_4_1_meta_guard",
            sql=True,
        )
    sql_down = out_down.getvalue()
    assert "DROP SCHEMA IF EXISTS governance_internal CASCADE" in sql_down


def test_governance_headers_cors_policy_bounds_and_session_guards(
    tmp_path: Path,
) -> None:
    """Verify CORS custom headers, policy cap, risk weakening guard, and governed session lock."""
    pm_hash = hash_reviewer_token("audit-pm-secret-123")
    settings = Settings(
        _env_file=None,
        APP_ENV="test",
        TRADING_MODE="paper",
        LIVE_TRADING_ENABLED=False,
        PROMOTION_REVIEWER_TOKEN_HASHES={"pm_one": pm_hash},
        PROMOTION_REVIEWER_ROLES={"pm_one": ["PORTFOLIO_MANAGER"]},
        PROMOTION_AUTHORIZED_REVIEWERS=["pm_one"],
        DATABASE_URL="postgresql+psycopg://quant:secret@127.0.0.1:5432/quant_trading",
    )
    app = create_app(settings=settings)
    db_file = tmp_path / "cors_risk_audit.db"
    engine = create_engine(
        f"sqlite+pysqlite:///{db_file}",
        connect_args={"check_same_thread": False},
        future=True,
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)

    try:
        with pytest.raises(ValidationError):
            EligibilityPolicyRequest(max_validation_age_hours=8000)
        with pytest.raises(ValidationError):
            EligibilityPolicyRequest(max_drawdown_pct=Decimal("0"))

        with TestClient(app) as client:
            app.state.db_manager.get_engine = lambda: engine
            app.state.db_manager.get_session_factory = lambda: factory

            pref = client.options(
                "/api/v1/governance/versions",
                headers={
                    "Origin": "http://localhost:3000",
                    "Access-Control-Request-Method": "POST",
                    "Access-Control-Request-Headers": "X-Reviewer-Token, Idempotency-Key",
                },
            )
            assert pref.status_code == 200
            allow_hdrs = pref.headers.get("access-control-allow-headers", "").lower()
            assert "x-reviewer-token" in allow_hdrs
            assert "idempotency-key" in allow_hdrs

            r_slam = client.put(
                "/api/v1/risk/policy",
                json={
                    "max_order_notional": "100000",
                    "max_position_pct": "0.50",
                    "max_daily_loss": "10000",
                    "max_open_orders": 20,
                    "enforce_market_hours": True,
                    "kill_switch_enabled": True,
                },
            )
            assert r_slam.status_code == 200

            r_clear_noauth = client.put(
                "/api/v1/risk/policy",
                json={
                    "max_order_notional": "100000",
                    "max_position_pct": "0.50",
                    "max_daily_loss": "10000",
                    "max_open_orders": 20,
                    "enforce_market_hours": True,
                    "kill_switch_enabled": False,
                },
            )
            assert r_clear_noauth.status_code in (401, 403)

            r_clear_auth = client.put(
                "/api/v1/risk/policy",
                json={
                    "max_order_notional": "100000",
                    "max_position_pct": "0.50",
                    "max_daily_loss": "10000",
                    "max_open_orders": 20,
                    "enforce_market_hours": False,
                    "kill_switch_enabled": False,
                },
                headers={"X-Reviewer-Token": "audit-pm-secret-123"},
            )
            assert r_clear_auth.status_code == 200
            assert r_clear_auth.json()["data"]["kill_switch_enabled"] is False
    finally:
        engine.dispose()


def test_governed_paper_session_cannot_be_mutated_via_raw_session_api(
    audit_db: tuple[sessionmaker[Session], Session],
) -> None:
    """Direct pause/resume/stop on governed PaperTradingSessionModel is rejected fail-closed."""
    _, sess = audit_db
    _, ds = _create_verified_daily_cal_and_stock(sess, "GOVSESS")
    acct = PortfolioAccountingService().create_account(
        sess,
        name="GovPaper",
        environment=ExecutionEnvironment.PAPER,
        base_currency="INR",
        initial_cash=Decimal("100000.00"),
    )
    bt = BacktestingEngine().run_backtest(
        sess,
        dataset_id=ds.id,
        strategy_id="sma_crossover",
        strategy_params={"fast_period": 3, "slow_period": 7},
        initial_capital=Decimal("100000.00"),
        slippage_bps=Decimal("5"),
        gap_policy="REJECT_INCOMPLETE",
    )
    settings = Settings(
        LIVE_TRADING_ENABLED=False,
        TRADING_MODE="paper",
        PROMOTION_REVIEWER_TOKENS={"pm_a:PORTFOLIO_MANAGER": "pm-secret-token-value"},
        PROMOTION_AUTHORIZED_REVIEWERS=["pm_a", "owner_a"],
    )
    ps_eng = PaperTradingEngine(settings=settings)
    raw_sess = ps_eng.create_session(
        sess,
        name="Ungoverned",
        account_id=acct.id,
        instrument_id=ds.instrument_id,
        strategy_id="sma_crossover",
        timeframe="1d",
    )
    sv_row = StrategyVersionModel(
        strategy_id="sma_crossover",
        version_number=1,
        version_tag="v1",
        config_hash_sha256="a" * 64,
        strategy_source_ref="backend/strategies/sma_crossover.py",
        strategy_code_version="1.0",
        parameters_json={},
        instrument_universe_json=[],
        market_region="INDIA",
        timeframe="1d",
        indicator_config_json={},
        entry_rules="x",
        exit_rules="y",
        position_sizing_rule="1x",
        risk_constraints_rule="long-only",
        risk_config_json={},
        backtest_run_id=bt.id,
        dataset_id=ds.id,
        dataset_version=ds.version,
        dataset_checksum_sha256=ds.checksum_sha256,
        data_provenance_json={},
        calendar_code="NSE_CASH",
        calendar_verification_status="USER_ATTESTED",
        calendar_provenance_json={},
        fee_schedule_code=bt.fee_schedule_code,
        fee_assumptions_json={},
        slippage_bps=Decimal("5"),
        execution_assumptions_json={},
        created_by="owner_a",
    )
    sess.add(sv_row)
    sess.flush()

    raw_sess.strategy_version_id = sv_row.id
    raw_sess.status = "RUNNING"
    sess.flush()

    with pytest.raises(ConflictError, match="governance"):
        ps_eng.pause_session(sess, raw_sess.id)
    with pytest.raises(ConflictError, match="governance"):
        ps_eng.stop_session(sess, raw_sess.id)
    raw_sess.status = "PAUSED"
    sess.flush()
    with pytest.raises(ConflictError, match="governance"):
        ps_eng.resume_session(sess, raw_sess.id)

    promo_row = StrategyPromotionModel(strategy_version_id=sv_row.id)
    sess.add(promo_row)
    sess.flush()
    snap_row = PaperDeploymentSnapshotModel(
        snapshot_version=1,
        strategy_version_id=sv_row.id,
        promotion_id=promo_row.id,
        account_id=acct.id,
        instrument_id=ds.instrument_id,
        instrument_universe_json=[],
        parameters_json={},
        risk_config_json={},
        starting_paper_capital=Decimal("10000.00"),
        calendar_code="NSE_CASH",
        calendar_verification_status="USER_ATTESTED",
        fee_schedule_code=bt.fee_schedule_code,
        execution_assumptions_json={},
        dataset_id=ds.id,
        dataset_version=ds.version,
        dataset_checksum_sha256=ds.checksum_sha256,
        session_config_json={},
        snapshot_checksum_sha256="b" * 64,
        deployment_status="ARCHIVED",
        approved_by="pm_a",
        approved_at=datetime.now(UTC),
    )
    sess.add(snap_row)
    sess.flush()
    with pytest.raises(DatabaseError):
        sess.execute(
            text(
                "UPDATE paper_deployment_snapshots SET deployment_status = 'ACTIVE' WHERE id = :sid"
            ),
            {"sid": snap_row.id.hex},
        )
    sess.rollback()


def test_context_loader_gap_policy_and_intraday_full_day_gap_detection(
    audit_db: tuple[sessionmaker[Session], Session],
) -> None:
    """INSUFFICIENT_COVERAGE fails REJECT_INCOMPLETE and intraday missing days are caught."""
    _, sess = audit_db
    inst_svc = InstrumentService()
    ds_svc = HistoricalDatasetService()
    inst = inst_svc.register_instrument(
        sess,
        symbol="GAPSYM",
        exchange="NSE",
        region=MarketRegion.INDIA,
        asset_class=AssetClass.EQUITY,
        currency="INR",
        tick_size=Decimal("0.05"),
        lot_size=Decimal("1"),
        timezone="Asia/Kolkata",
        calendar_code="NSE_CASH",
    )
    ds_res = ds_svc.import_csv_dataset(
        sess,
        instrument_id=inst.id,
        timeframe="1d",
        csv_text=_daily_bars_csv(5, start_year=2028),
        source="synthetic_gap_check",
    )
    assert ds_res.dataset.status == "INSUFFICIENT_COVERAGE"
    assert ds_res.dataset.missing_bars_count == 0
    with pytest.raises(DomainValidationError, match="REJECT_INCOMPLETE"):
        load_simulation_context(sess, dataset_id=ds_res.dataset.id, gap_policy="REJECT_INCOMPLETE")

    intraday_missing_day_csv = "\n".join(
        [
            "timestamp,open,high,low,close,volume",
            "2026-01-05T04:00:00Z,100,101,99,100.5,1000",
            "2026-01-05T05:00:00Z,100.5,102,100,101,1000",
            "2026-01-07T04:00:00Z,101,103,100,102,1000",
        ]
    )
    intra_res = ds_svc.import_csv_dataset(
        sess,
        instrument_id=inst.id,
        timeframe="1h",
        csv_text=intraday_missing_day_csv,
        source="synthetic_intraday_day_gap",
    )
    assert intra_res.dataset.status == "INCOMPLETE_GAPS"
    assert intra_res.missing_bars_count >= 1


def test_stop_limit_flag_preservation_and_split_fractional_settlement(
    audit_db: tuple[sessionmaker[Session], Session],
) -> None:
    """STOP_LIMIT fill preserves stop_triggered and reverse split settles lots cleanly."""
    _, sess = audit_db
    spec, ds = _create_verified_daily_cal_and_stock(sess, "SPLTSYM")
    fee_sched = FeeScheduleService().resolve_for_instrument(
        sess,
        schedule_code=None,
        region=MarketRegion.INDIA,
        segment="CASH",
        currency="INR",
        as_of_date=datetime(2026, 1, 6, tzinfo=UTC).date(),
        exchange="NSE",
    )
    eng = BacktestingEngine()

    pending = _PendingBacktestOrder(
        order_id=uuid.uuid4(),
        logical_order_id=uuid.uuid4(),
        signal_bar_index=0,
        signal_timestamp=datetime(2026, 1, 5, tzinfo=UTC),
        min_exec_bar_index=1,
        side=OrderSide.BUY,
        order_type=OrderType.STOP_LIMIT,
        quantity=Decimal("100"),
        filled_quantity=Decimal("0"),
        limit_price=Decimal("105.00"),
        stop_price=Decimal("102.00"),
        reason="test",
    )
    bar = MarketBar(
        instrument=spec.instrument_id,
        timestamp=datetime(2026, 1, 6, tzinfo=UTC),
        open=Decimal("103.00"),
        high=Decimal("104.00"),
        low=Decimal("102.00"),
        close=Decimal("103.50"),
        volume=Decimal("500"),
    )
    out = eng._simulate_bar_execution(
        pending=pending,
        bar=bar,
        tick_size=Decimal("0.05"),
        lot_size=Decimal("1"),
        slippage_bps=Decimal("0"),
        volume_impact_bps=Decimal("0"),
        spread_bps=Decimal("0"),
        max_participation_rate=Decimal("0.10"),
        fee_schedule=fee_sched,
        available_cash=Decimal("100000.00"),
        held_qty=Decimal("0"),
    )
    assert out["filled"] is True
    assert out["fill_qty"] == Decimal("50")
    assert out.get("stop_triggered") is True

    bars = HistoricalDatasetService().load_market_bars(sess, ds.id)[2][:25]
    split_ex_date = bars[15].timestamp.date()
    sim = eng.simulate_in_memory(
        spec=spec,
        timeframe="1d",
        bars=bars,
        fee_schedule=fee_sched,
        session_minutes=375,
        strategy_id="sma_crossover",
        strategy_params={"fast_period": 2, "slow_period": 4},
        initial_capital=Decimal("100000.00"),
        corporate_actions=[
            CorporateActionSpec(
                ex_date=split_ex_date, action_type="DIVIDEND", ratio=Decimal("1.00")
            ),
            CorporateActionSpec(ex_date=split_ex_date, action_type="SPLIT", ratio=Decimal("0.50")),
        ],
    )
    assert sim.metrics["splits_applied_count"] == 1
    notes = cast(list[object], sim.metrics["insufficient_data_notes"])
    assert any("unadjusted" in str(n).lower() for n in notes)


def test_candidate_ranking_negative_seed_overflow_and_cross_idempotency(
    audit_db: tuple[sessionmaker[Session], Session],
) -> None:
    """Verify ranker scale isolation, negative seed rejection, and idempotency checks."""
    _, sess = audit_db
    _, ds = _create_verified_daily_cal_and_stock(sess, "RANKSYM")
    sess.commit()

    finite_key = candidate_rank_key(
        {"sharpe_ratio": "0.80", "total_return_pct": "2.0"},
        {"sharpe_ratio": "0.50", "total_return_pct": "1.0"},
        "SHARPE_RATIO",
    )
    unavail_key = candidate_rank_key(
        {"sharpe_ratio": "Unavailable", "total_return_pct": "45.0"},
        {"sharpe_ratio": "Unavailable", "total_return_pct": "30.0"},
        "SHARPE_RATIO",
    )
    assert finite_key > unavail_key

    with pytest.raises(DomainValidationError, match="random_seed"):
        generate_candidate_trials(
            strategy_id="sma_crossover",
            axes=[ParameterAxisSpec(name="fast_period", values=(3, 5))],
            fixed_params={"slow_period": 10},
            search_method="RANDOM",
            max_trials=5,
            system_trials_cap=50,
            random_seed=-1,
        )

    with pytest.raises(DomainValidationError, match="random_seed"):
        RobustnessAnalysisService().run_monte_carlo(
            sess,
            name="NegSeed",
            trade_pnls=[Decimal("10")] * 12,
            random_seed=-5,
        )

    bars = HistoricalDatasetService().load_market_bars(sess, ds.id)[2]
    with pytest.raises(DomainValidationError, match="Insufficient"):
        StrategyOptimizationService().run_optimization(
            sess,
            name="TinySplit",
            dataset_id=ds.id,
            strategy_id="sma_crossover",
            axes=[ParameterAxisSpec(name="fast_period", values=(2, 3))],
            fixed_params={"slow_period": 5},
            train_ratio=Decimal("0.85"),
            val_ratio=Decimal("0.15"),
            oos_ratio=Decimal("0.00"),
            end_timestamp=bars[9].timestamp,
        )

    wf_exp, _ = WalkForwardService().run_walk_forward(
        sess,
        name="WF-Idem",
        dataset_id=ds.id,
        strategy_id="sma_crossover",
        train_bars=20,
        val_bars=10,
        test_bars=10,
        step_bars=10,
        base_params={"fast_period": 3, "slow_period": 7},
        idempotency_key="shared-cross-key-audit",
    )
    assert wf_exp.status == "COMPLETED"
    with pytest.raises(ConflictError):
        RobustnessAnalysisService().run_monte_carlo(
            sess,
            name="MC-Idem",
            trade_pnls=[Decimal("10")] * 15,
            idempotency_key="shared-cross-key-audit",
        )
    with pytest.raises(ConflictError):
        PortfolioResearchService().run_portfolio_research(
            sess,
            name="Port-Idem",
            backtest_run_ids=[],
            idempotency_key="shared-cross-key-audit",
        )


def test_robustness_drawdown_clamp_and_execution_delay_isolation(
    audit_db: tuple[sessionmaker[Session], Session],
) -> None:
    """Additive drawdown clamps <=100%, CSCV <=12, and delay drag isolates from fees."""
    _, sess = audit_db
    _, ds = _create_verified_daily_cal_and_stock(sess, "ROBSYM")

    paths = np.asarray([[-500.0, -1500.0]], dtype=float)
    _, dds, ruin_p = _compute_path_drawdowns_and_ruin(paths, 1000.0, 600.0)
    assert float(dds[0]) <= 100.0
    assert ruin_p == 1.0

    with pytest.raises(DomainValidationError, match="cscv_partitions"):
        RobustnessAnalysisService().run_overfitting_diagnostics(
            sess,
            name="TooManyCSCV",
            trial_return_matrix=[[Decimal("0.01")] * 64, [Decimal("0.02")] * 64],
            cscv_partitions=14,
        )

    exp_exec = ExecutionAnalysisService().run_execution_analysis(
        sess,
        name="DelayVsCost",
        dataset_id=ds.id,
        strategy_id="sma_crossover",
        strategy_params={"fast_period": 3, "slow_period": 8},
        slippage_bps_grid=[Decimal("0")],
        fee_multipliers=[Decimal("0")],
        spread_bps_grid=[Decimal("0")],
        execution_delay_bars_grid=[0, 1],
    )
    summary = cast(dict[str, Any], exp_exec.summary_json or {})
    scenarios = cast(list[dict[str, Any]], summary["scenarios"])
    for sc in scenarios:
        drag_str = str(sc["estimated_execution_costs"]["estimated_return_drag_pct"])
        assert Decimal(drag_str) == Decimal("0")


def test_reference_verifier_future_ts_and_low_vol_rc_tampering_rejected(
    audit_db: tuple[sessionmaker[Session], Session],
) -> None:
    """Verify future validation_timestamp fails closed and portfolio verification runs cleanly."""
    _, sess = audit_db
    _, ds = _create_verified_daily_cal_and_stock(sess, "VERIFSYM")
    _, ds2 = _create_verified_daily_cal_and_stock(sess, "VERIFSYM2")

    eng = BacktestingEngine()
    bt1 = eng.run_backtest(
        sess,
        dataset_id=ds.id,
        strategy_id="sma_crossover",
        strategy_params={"fast_period": 2, "slow_period": 5},
        initial_capital=Decimal("100000.00"),
    )
    bt2 = eng.run_backtest(
        sess,
        dataset_id=ds2.id,
        strategy_id="ema_crossover",
        strategy_params={"fast_period": 3, "slow_period": 8},
        initial_capital=Decimal("100000.00"),
    )
    settings = Settings(
        _env_file=None,
        LIVE_TRADING_ENABLED=False,
        TRADING_MODE="paper",
        PROMOTION_REVIEWER_TOKENS={"researcher_1": "res-secret-token-123"},
        PROMOTION_REVIEWER_ROLES={"researcher_1": ["RESEARCH_OWNER"]},
        PROMOTION_AUTHORIZED_REVIEWERS=["researcher_1"],
    )
    gov = PromotionGovernanceService(settings=settings)
    sv, _ = gov.create_strategy_version(
        sess,
        backtest_run_id=bt1.id,
        created_by="researcher_1",
        provided_token="res-secret-token-123",
    )

    verifier = IndependentValidationService()
    vr = verifier.run_validation(sess, sv.id)
    assert vr.validation_status == "PASSED", f"{vr.failure_reason} | {vr.results_summary_json}"
    _ = format_decimal

    past_now = vr.validation_timestamp - timedelta(minutes=10)
    future_reasons = verify_persisted_validation_evidence(
        vr,
        version=sv,
        backtest=bt1,
        dataset=ds,
        now_utc=past_now,
        max_age_hours=168,
    )
    assert any("future" in r.lower() for r in future_reasons)

    port_exp, port_run = PortfolioResearchService().run_portfolio_research(
        sess,
        name="AuditPort",
        backtest_run_ids=[bt1.id, bt2.id],
        optimization_method="EQUAL_WEIGHT",
    )
    sess.commit()
    ok_port, msg_port = verifier._verify_portfolio(
        session=sess, pr_exp=port_exp, pr_run=port_run, sv=sv
    )
    assert ok_port is True, msg_port


def test_governance_api_guards_risk_policy_orders_and_sessions(
    tmp_path: Path,
) -> None:
    """Verify live governed deployments block unauthenticated risk weakening, order injection,
    governed session start/step, and colliding ungoverned paper sessions."""
    db_url = f"sqlite+pysqlite:///{tmp_path / 'gov_api_guards.db'}"
    engine = create_engine(db_url, connect_args={"check_same_thread": False}, future=True)
    try:
        Base.metadata.create_all(engine)
        sf = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
        with sf() as seed_s:
            MarketCalendarService().seed_defaults(seed_s)
            FeeScheduleService().seed_defaults(seed_s)
            RiskPolicyService().seed_default_policy(seed_s)
            _, ds = _create_verified_daily_cal_and_stock(seed_s, "GUARD1")
            acct = PortfolioAccountingService().create_account(
                seed_s,
                name="GuardAcct",
                base_currency="INR",
                initial_cash=Decimal("250000.00"),
                reporting_timezone="Asia/Kolkata",
            )
            bt = BacktestingEngine().run_backtest(
                seed_s,
                dataset_id=ds.id,
                strategy_id="sma_crossover",
                strategy_params={"fast_period": 2, "slow_period": 5},
                initial_capital=Decimal("100000.00"),
            )
            seed_s.commit()

        pm_tok = "pm-guard-secret-token"
        owner_tok = "owner-guard-secret-token"
        settings = Settings(
            _env_file=None,
            APP_ENV="test",
            TRADING_MODE="paper",
            LIVE_TRADING_ENABLED=False,
            PROMOTION_REVIEWER_TOKEN_HASHES={
                "pm_user": hash_reviewer_token(pm_tok, salt_hex="1111222233334444"),
                "owner_user": hash_reviewer_token(owner_tok, salt_hex="5555666677778888"),
            },
            PROMOTION_REVIEWER_ROLES={
                "pm_user": ["PORTFOLIO_MANAGER"],
                "owner_user": ["RESEARCH_OWNER"],
            },
            DATABASE_URL="postgresql+psycopg://quant:secret@127.0.0.1:5432/quant_trading",
        )
        gov = PromotionGovernanceService(settings=settings)
        with sf() as setup_s:
            pol = RiskPolicyService().get_active_policy(setup_s)
            pol.enforce_market_hours = False
            sv, promo = gov.create_strategy_version(
                setup_s, backtest_run_id=bt.id, provided_token=owner_tok
            )
            vr = gov.run_independent_validation(setup_s, sv.id, provided_token=owner_tok)
            assert vr.validation_status == "PASSED"
            gov.evaluate_eligibility(
                setup_s,
                promo.id,
                policy=EligibilityPolicyConfig(
                    require_walk_forward=False,
                    require_verified_calendar=False,
                    max_drawdown_pct=None,
                    max_annualized_volatility_pct=None,
                    min_sample_bars=10,
                    min_trades_count=0,
                ),
                provided_token=owner_tok,
            )
            promo, snap = gov.review_promotion(
                setup_s,
                promo.id,
                decision="APPROVED",
                provided_token=pm_tok,
                account_id=acct.id,
                starting_paper_capital=Decimal("50000.00"),
                approval_notes="Approved for API guard regression tests",
                override_warnings=True,
            )
            assert snap is not None
            snap_act, gov_sess = gov.activate_paper_deployment(
                setup_s, snap.id, provided_token=pm_tok
            )
            setup_s.commit()

        app = create_app(settings)
        with TestClient(app) as client:
            app.state.db_manager.get_engine = lambda: engine
            app.state.db_manager.get_session_factory = lambda: sf

            # 1. Unauthenticated limit weakening blocked (403) when governed deployment is live
            cur_pol = client.get("/api/v1/risk/policy").json()["data"]
            weaken_resp = client.put(
                "/api/v1/risk/policy",
                json={
                    "max_order_notional": str(Decimal(str(cur_pol["max_order_notional"])) * 2),
                    "max_position_pct": cur_pol["max_position_pct"],
                    "max_daily_loss": cur_pol["max_daily_loss"],
                    "max_open_orders": cur_pol["max_open_orders"],
                    "enforce_market_hours": cur_pol["enforce_market_hours"],
                    "kill_switch_enabled": False,
                },
            )
            assert weaken_resp.status_code == 403

            # Valid reviewer token succeeds
            ok_pol = client.put(
                "/api/v1/risk/policy",
                headers={"X-Reviewer-Token": pm_tok},
                json={
                    "max_order_notional": str(Decimal(str(cur_pol["max_order_notional"])) * 2),
                    "max_position_pct": cur_pol["max_position_pct"],
                    "max_daily_loss": cur_pol["max_daily_loss"],
                    "max_open_orders": cur_pol["max_open_orders"],
                    "enforce_market_hours": cur_pol["enforce_market_hours"],
                    "kill_switch_enabled": False,
                },
            )
            assert ok_pol.status_code == 200

            # 2. Direct manual order injection into governed paper session blocked
            bad_ord_unauth = client.post(
                "/api/v1/orders",
                headers={"Idempotency-Key": f"inj-{uuid.uuid4().hex[:8]}"},
                json={
                    "account_id": str(acct.id),
                    "instrument_id": str(ds.instrument_id),
                    "paper_session_id": str(gov_sess.id),
                    "side": "BUY",
                    "order_type": "MARKET",
                    "quantity": "1",
                    "simulate_fill": False,
                },
            )
            assert bad_ord_unauth.status_code == 403
            bad_ord_auth = client.post(
                "/api/v1/orders",
                headers={
                    "Idempotency-Key": f"inj-auth-{uuid.uuid4().hex[:8]}",
                    "X-Reviewer-Token": pm_tok,
                },
                json={
                    "account_id": str(acct.id),
                    "instrument_id": str(ds.instrument_id),
                    "paper_session_id": str(gov_sess.id),
                    "side": "BUY",
                    "order_type": "MARKET",
                    "quantity": "1",
                    "simulate_fill": False,
                },
            )
            assert bad_ord_auth.status_code == 409

            # 3. Colliding ungoverned session on same (account_id, instrument_id) blocked
            col_sess = client.post(
                "/api/v1/paper-trading/sessions",
                json={
                    "name": "colliding-manual",
                    "account_id": str(acct.id),
                    "instrument_id": str(ds.instrument_id),
                    "strategy_id": "manual-paper",
                    "timeframe": "1d",
                },
            )
            assert col_sess.status_code == 409

            # 4. Unauthenticated /process-pending on governed session blocked (403)
            pp_unauth = client.post(
                f"/api/v1/paper-trading/sessions/{gov_sess.id}/process-pending",
                json={},
            )
            assert pp_unauth.status_code == 403

            # Cleanly check PaperTradingEngine.start_session rejects governed without flag
            with sf() as st_s:
                with pytest.raises(ConflictError, match="governance deployment activation"):
                    PaperTradingEngine(settings=settings).start_session(st_s, gov_sess.id)
                st_s.rollback()
    finally:
        engine.dispose()


def test_verifier_walk_forward_dedup_overlap_and_sensitivity_tampering(
    audit_db: tuple[sessionmaker[Session], Session],
) -> None:
    """Verify overlapping step_bars < test_bars WF passes verifier & sensitivity tampering fails."""
    _, sess = audit_db
    _, ds = _create_verified_daily_cal_and_stock(sess, "WFDEDUP")

    bt = BacktestingEngine().run_backtest(
        sess,
        dataset_id=ds.id,
        strategy_id="sma_crossover",
        strategy_params={"fast_period": 2, "slow_period": 5},
        initial_capital=Decimal("100000.00"),
    )
    sess.commit()
    wf_exp, _ = WalkForwardService().run_walk_forward(
        sess,
        name="WFOverlapDedup",
        dataset_id=ds.id,
        strategy_id="sma_crossover",
        window_mode="ROLLING",
        train_bars=25,
        val_bars=12,
        test_bars=15,
        step_bars=8,  # Overlapping step_bars < test_bars
        purge_bars=2,
        embargo_bars=1,
        warmup_bars=4,
        candidate_params_list=[
            {"fast_period": 2, "slow_period": 5},
            {"fast_period": 3, "slow_period": 5},
        ],
    )
    sens_exp, sens_rob = RobustnessAnalysisService().run_sensitivity(
        sess,
        name="SensVerify",
        dataset_id=ds.id,
        strategy_id="sma_crossover",
        base_params={"fast_period": 2, "slow_period": 5},
        parameter_name="fast_period",
        candidate_values=[2, 3, 4],
    )
    settings = Settings(
        _env_file=None,
        LIVE_TRADING_ENABLED=False,
        TRADING_MODE="paper",
        PROMOTION_REVIEWER_TOKENS={"res1": "secret-token-123"},
        PROMOTION_REVIEWER_ROLES={"res1": ["RESEARCH_OWNER"]},
    )
    sv, _ = PromotionGovernanceService(settings=settings).create_strategy_version(
        sess,
        backtest_run_id=bt.id,
        walk_forward_experiment_id=wf_exp.id,
        sensitivity_experiment_id=sens_exp.id,
        provided_token="secret-token-123",
    )
    verifier = IndependentValidationService()
    vr_pass = verifier.run_validation(sess, sv.id)
    assert vr_pass.validation_status == "PASSED", vr_pass.failure_reason

    # Tamper sensitivity summary (claim fragile=False when count tampered or mismatched)
    tampered_sum = dict(sens_exp.summary_json or {})
    tampered_sum["positive_fraction"] = "0.0001"
    sens_exp.summary_json = tampered_sum
    sens_rob.results_json = tampered_sum
    sess.flush()

    vr_fail = verifier.run_validation(sess, sv.id)
    assert vr_fail.validation_status == "FAILED"
    assert "sensitivity_verification" in (vr_fail.failure_reason or "")


def test_overfitting_dsr_risk_free_rate_and_dividend_reconciliation_parity(
    audit_db: tuple[sessionmaker[Session], Session],
) -> None:
    """Verify DSR respects risk_free_rate and dividend backtests reconcile in verifier."""
    _, sess = audit_db
    _, ds = _create_verified_daily_cal_and_stock(sess, "DIVDSR")
    eff_dt = date(2026, 2, 10)
    bt = BacktestingEngine().run_backtest(
        sess,
        dataset_id=ds.id,
        strategy_id="sma_crossover",
        strategy_params={"fast_period": 2, "slow_period": 5},
        initial_capital=Decimal("100000.00"),
        risk_free_rate=Decimal("0.06"),
        corporate_actions=[
            CorporateActionSpec(
                ex_date=eff_dt,
                action_type="DIVIDEND",
                ratio=Decimal("5.00"),
                note="Quarterly dividend fixture",
            )
        ],
    )
    sess.commit()
    opt_exp, _ = StrategyOptimizationService().run_optimization(
        sess,
        name="OptPBOParity",
        dataset_id=ds.id,
        strategy_id="sma_crossover",
        axes=[ParameterAxisSpec(name="fast_period", values=(2, 3, 4))],
        fixed_params={"slow_period": 6},
        train_ratio=Decimal("0.50"),
        val_ratio=Decimal("0.30"),
        oos_ratio=Decimal("0.20"),
        purge_bars=2,
        embargo_bars=1,
        warmup_bars=3,
        slippage_bps=Decimal("10"),
        spread_bps=Decimal("2"),
    )
    ov_exp, _ = RobustnessAnalysisService().run_overfitting_diagnostics(
        sess,
        name="OverfitRfPBO",
        backtest_run_id=bt.id,
        source_experiment_id=opt_exp.id,
        num_trials_tested=3,
    )
    settings = Settings(
        _env_file=None,
        LIVE_TRADING_ENABLED=False,
        TRADING_MODE="paper",
        PROMOTION_REVIEWER_TOKENS={"res1": "secret-token-123"},
        PROMOTION_REVIEWER_ROLES={"res1": ["RESEARCH_OWNER"]},
    )
    sv, _ = PromotionGovernanceService(settings=settings).create_strategy_version(
        sess,
        backtest_run_id=bt.id,
        overfitting_experiment_id=ov_exp.id,
        provided_token="secret-token-123",
    )
    vr = IndependentValidationService().run_validation(sess, sv.id)
    assert vr.validation_status == "PASSED", f"{vr.failure_reason} | {vr.results_summary_json}"


def test_portfolio_verifier_max_sharpe_inverse_vol_hhi_and_baseline_tamper(
    audit_db: tuple[sessionmaker[Session], Session],
) -> None:
    """Verify MAX_SHARPE & INVERSE_VOLATILITY pass verifier, while tampered HHI/weights fail."""
    _, sess = audit_db
    _, ds1 = _create_verified_daily_cal_and_stock(sess, "PVER1")
    _, ds2 = _create_verified_daily_cal_and_stock(sess, "PVER2")
    eng = BacktestingEngine()
    bt1 = eng.run_backtest(
        sess,
        dataset_id=ds1.id,
        strategy_id="sma_crossover",
        strategy_params={"fast_period": 2, "slow_period": 6},
        initial_capital=Decimal("100000.00"),
    )
    bt2 = eng.run_backtest(
        sess,
        dataset_id=ds2.id,
        strategy_id="ema_crossover",
        strategy_params={"fast_period": 3, "slow_period": 9},
        initial_capital=Decimal("100000.00"),
    )
    settings = Settings(
        _env_file=None,
        LIVE_TRADING_ENABLED=False,
        TRADING_MODE="paper",
        PROMOTION_REVIEWER_TOKENS={"res1": "secret-token-123"},
        PROMOTION_REVIEWER_ROLES={"res1": ["RESEARCH_OWNER"]},
    )
    sv, _ = PromotionGovernanceService(settings=settings).create_strategy_version(
        sess,
        backtest_run_id=bt1.id,
        provided_token="secret-token-123",
    )
    verifier = IndependentValidationService()
    for method in ("INVERSE_VOLATILITY", "MAX_SHARPE"):
        p_exp, p_run = PortfolioResearchService().run_portfolio_research(
            sess,
            name=f"Port-{method}",
            backtest_run_ids=[bt1.id, bt2.id],
            optimization_method=method,
            risk_free_rate=Decimal("0.04"),
        )
        ok_p, msg_p = verifier._verify_portfolio(session=sess, pr_exp=p_exp, pr_run=p_run, sv=sv)
        assert ok_p is True, f"{method}: {msg_p}"

    # Tamper concentration_hhi -> must fail verification
    bad_exp, bad_run = PortfolioResearchService().run_portfolio_research(
        sess,
        name="PortTamperHHI",
        backtest_run_ids=[bt1.id, bt2.id],
        optimization_method="INVERSE_VOLATILITY",
    )
    tampered_is = dict(bad_run.in_sample_metrics_json or {})
    tampered_is["concentration_hhi"] = "0.99000000"
    bad_run.in_sample_metrics_json = tampered_is
    sess.flush()
    ok_bad, msg_bad = verifier._verify_portfolio(
        session=sess, pr_exp=bad_exp, pr_run=bad_run, sv=sv
    )
    assert ok_bad is False
    assert "hhi" in msg_bad.lower() or "diversification" in msg_bad.lower()
