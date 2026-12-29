"""Deterministic unit tests for Phase 11 Paper Portfolio Lifecycle & Orchestration."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
import uuid

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session, sessionmaker

from backend.core.config import Settings
from backend.core.domain import AssetClass, ExecutionEnvironment, MarketRegion
from backend.core.exceptions import (
    AuthorizationError,
    ConflictError,
    DomainValidationError,
    LiveTradingDisabledError,
)
from backend.market_data.calendars import MarketCalendarService
from backend.market_data.ingestion import MarketDataIngestionService
from backend.market_data.instruments import InstrumentService
from backend.market_data.providers.csv_provider import CsvMarketDataProvider
from backend.portfolio.ledger import PortfolioAccountingService
from backend.portfolio_construction.service import PortfolioConstructionService
from backend.portfolio_lifecycle.rebalancer import PortfolioOrchestrationService
from backend.portfolio_lifecycle.service import PortfolioLifecycleService
from backend.risk.limits import PortfolioRiskLimitService
from backend.storage.base import Base
import backend.storage.models  # noqa: F401
from backend.storage.models.orders_and_audit import OrderModel
from backend.storage.models.phase5_research import StrategyEvaluationReportModel
from backend.storage.models.portfolio_lifecycle import (
    PortfolioAllocationAuditEventModel,
    PortfolioAllocationVersionModel,
    PortfolioHealthCheckModel,
    PortfolioRebalanceOrderLinkModel,
)
from backend.storage.models.research import HistoricalDatasetModel

_REV_TOKEN = "super-secret-phase11-reviewer-token"


def _make_settings(*, trading_mode: str = "paper", live: bool = False) -> Settings:
    return Settings(
        _env_file=None,
        TRADING_MODE=trading_mode,
        LIVE_TRADING_ENABLED=live,
        PROMOTION_AUTHORIZED_REVIEWERS=["operator_alice"],
        PROMOTION_REVIEWER_TOKEN=_REV_TOKEN,
        PROMOTION_REVIEWER_ROLES={
            "operator_alice": ["PORTFOLIO_MANAGER", "RISK_REVIEWER", "RESEARCH_OWNER"]
        },
    )


def _make_session() -> Session:
    engine = create_engine("sqlite+pysqlite:///:memory:", future=True)

    @event.listens_for(engine, "connect")
    def _enable_fk(dbapi_conn: Any, _conn_record: Any) -> None:
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    return factory()


def _seed_market_bars(
    session: Session,
    inst_svc: InstrumentService,
    ing_svc: MarketDataIngestionService,
    inst: Any,
    *,
    num_days: int = 35,
    base_px: float = 100.0,
) -> list[date]:
    today = datetime.now(UTC).date()
    dates_rev: list[date] = []
    probe = today
    while len(dates_rev) < num_days:
        if probe.weekday() < 5 and probe != date(2026, 1, 26):
            dates_rev.append(probe)
        probe -= timedelta(days=1)
    dates = list(reversed(dates_rev))

    lines = ["timestamp,open,high,low,close,volume"]
    px = base_px
    for i, d_val in enumerate(dates):
        px = px * (1.0 + 0.002 * ((i % 4) - 1.2))
        dt = datetime(d_val.year, d_val.month, d_val.day, 10, 0, tzinfo=UTC)
        lines.append(f"{dt.isoformat()},{px:.4f},{px + 3:.4f},{px - 3:.4f},{px:.4f},50000")
    batch = CsvMarketDataProvider().parse_csv_text(
        "\n".join(lines), inst_svc.to_spec(inst), timeframe="1d"
    )
    ing_svc.ingest_batch(session, inst.id, batch, ingest_actor="p11-seed")
    return dates


def test_phase11_lifecycle_transitions_immutability_and_auth_fail_closed() -> None:
    """Verify full lifecycle transitions, locked allocation immutability, & auth guards."""
    session = _make_session()
    try:
        settings = _make_settings()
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
        dates_tcs = _seed_market_bars(session, inst_svc, ing_svc, tcs, base_px=100.0)
        _seed_market_bars(session, inst_svc, ing_svc, infy, base_px=200.0)

        acct = ledger.create_account(
            session,
            name="P11-Lifecycle-Unit",
            base_currency="INR",
            initial_cash=Decimal("100000"),
            environment=ExecutionEnvironment.PAPER,
            created_at=datetime.now(UTC) - timedelta(days=5),
        )

        # Seed a completed Phase 7 evaluation report + Phase 10 construction run
        ds = HistoricalDatasetModel(
            instrument_id=tcs.id,
            exchange="NSE",
            symbol="TCS",
            timeframe="1d",
            version=1,
            dataset_tag="p11-unit-ds",
            source="unit-test",
            license_note="unit-test-only",
            is_adjusted=False,
            status="VALID",
            record_count=len(dates_tcs),
            accepted_count=len(dates_tcs),
            rejected_count=0,
            missing_bars_count=0,
            start_timestamp=datetime(
                dates_tcs[0].year, dates_tcs[0].month, dates_tcs[0].day, tzinfo=UTC
            ),
            end_timestamp=datetime(
                dates_tcs[-1].year, dates_tcs[-1].month, dates_tcs[-1].day, tzinfo=UTC
            ),
            checksum_sha256="a" * 64,
            validation_report={},
        )
        session.add(ds)
        session.flush()
        from backend.storage.models.phase5_research import ResearchExperimentModel
        from backend.storage.models.research import BacktestRunModel

        bt = BacktestRunModel(
            dataset_id=ds.id,
            dataset_version=1,
            dataset_checksum_sha256="a" * 64,
            instrument_id=tcs.id,
            timeframe="1d",
            strategy_id="sma_crossover",
            strategy_version="1.0.0",
            strategy_params={},
            initial_capital=Decimal("100000"),
            final_equity=Decimal("112000"),
            fee_schedule_code="ZERO_FEE",
            fee_schedule_snapshot={},
            slippage_bps=Decimal("0"),
            max_participation_rate=Decimal("0.10"),
            risk_config={},
            assumptions={},
            metrics={},
            engine_version="2.0",
            status="SUCCEEDED",
            start_timestamp=datetime(
                dates_tcs[0].year, dates_tcs[0].month, dates_tcs[0].day, tzinfo=UTC
            ),
            end_timestamp=datetime(
                dates_tcs[-1].year, dates_tcs[-1].month, dates_tcs[-1].day, tzinfo=UTC
            ),
        )
        session.add(bt)
        session.flush()
        exp = ResearchExperimentModel(
            name="Phase7 Eval Exp",
            experiment_type="STRATEGY_EVALUATION",
            strategy_id="sma_crossover",
            dataset_id=ds.id,
            status="COMPLETED",
            config_json={},
            summary_json={},
        )
        session.add(exp)
        session.flush()
        ev = StrategyEvaluationReportModel(
            experiment_id=exp.id,
            baseline_backtest_run_id=bt.id,
            strategy_id="sma_crossover",
            strategy_version="1.0.0",
            dataset_id=ds.id,
            dataset_version=1,
            dataset_checksum_sha256="a" * 64,
            timeframe="1d",
            random_seed=42,
            start_timestamp=datetime(
                dates_tcs[0].year, dates_tcs[0].month, dates_tcs[0].day, tzinfo=UTC
            ),
            end_timestamp=datetime(
                dates_tcs[-1].year, dates_tcs[-1].month, dates_tcs[-1].day, tzinfo=UTC
            ),
            robustness_classification="ROBUST_EVIDENCE",
            reproducibility_hash_sha256="b" * 64,
            report_json={"note": "oos verified"},
            assumptions_json={},
            warnings_json=[],
        )
        session.add(ev)
        session.flush()

        pcr = PortfolioConstructionService(settings=settings).run_construction(
            session,
            acct.id,
            run_name="P10 Equal",
            constituents_raw=[
                {"instrument_id": str(tcs.id), "strategy_id": "sma_crossover"},
                {"instrument_id": str(infy.id), "strategy_id": "mean_reversion"},
            ],
            optimization_method="EQUAL_WEIGHT",
            cash_reserve_pct=Decimal("0.10"),
            max_position_pct=Decimal("0.50"),
            max_sector_pct=Decimal("0.95"),
            lookback_days=40,
            min_observations=15,
        )

        lc = PortfolioLifecycleService(settings=settings)

        # Reject missing token & forbidden bot actor
        with pytest.raises(AuthorizationError):
            lc.create_allocation_draft(
                session,
                acct.id,
                version_label="Unauth",
                construction_run_id=uuid.UUID(str(pcr["run_id"])),
                provided_token=None,
            )
        with pytest.raises(AuthorizationError):
            lc.create_allocation_draft(
                session,
                acct.id,
                version_label="BotActor",
                construction_run_id=uuid.UUID(str(pcr["run_id"])),
                created_by="auto",
                provided_token=_REV_TOKEN,
            )

        # Reject shorting / leverage (> 1x)
        with pytest.raises(DomainValidationError, match="Short selling"):
            lc.create_allocation_draft(
                session,
                acct.id,
                version_label="ShortBad",
                target_allocations=[{"instrument_id": str(tcs.id), "target_weight": "-0.10"}],
                provided_token=_REV_TOKEN,
            )
        with pytest.raises(DomainValidationError, match="Leverage"):
            lc.create_allocation_draft(
                session,
                acct.id,
                version_label="LevBad",
                target_allocations=[{"instrument_id": str(tcs.id), "target_weight": "1.20"}],
                provided_token=_REV_TOKEN,
            )

        # Create valid DRAFT connected to Phase 7 evaluation + Phase 10 construction run
        draft = lc.create_allocation_draft(
            session,
            acct.id,
            version_label="Q1 Paper Strategy Portfolio",
            strategy_evaluation_id=ev.id,
            construction_run_id=uuid.UUID(str(pcr["run_id"])),
            cash_reserve_pct=Decimal("0.10"),
            provided_token=_REV_TOKEN,
            idempotency_key="p11-draft-1",
        )
        ver_id = uuid.UUID(str(draft["id"]))
        assert draft["lifecycle_status"] == "DRAFT"
        assert draft["is_locked"] is False
        assert draft["is_live_deployment"] is False
        src_summary = draft["source_summary"]
        assert isinstance(src_summary, dict)
        assert "phase7_evaluation" in src_summary
        assert "phase10_construction" in src_summary

        # Unapproved DRAFT cannot become ACTIVE_PAPER
        with pytest.raises(ConflictError, match="Forbidden allocation lifecycle transition"):
            lc.activate_allocation(session, ver_id, provided_token=_REV_TOKEN)

        # Submit -> Approve -> Activate -> Pause -> Reactivate
        ur = lc.submit_for_review(session, ver_id, provided_token=_REV_TOKEN)
        assert ur["lifecycle_status"] == "UNDER_REVIEW"

        app_v = lc.approve_allocation(
            session,
            ver_id,
            reason="Reviewed OOS + construction + limits",
            provided_token=_REV_TOKEN,
        )
        assert app_v["lifecycle_status"] == "APPROVED"
        assert app_v["is_locked"] is True

        # Commit approved v1 before testing lock enforcement
        session.commit()
        orm_v = session.get(PortfolioAllocationVersionModel, ver_id)
        assert orm_v is not None
        orm_v.cash_reserve_pct = Decimal("0.25")
        with pytest.raises(ConflictError, match="cannot modify"):
            session.flush()
        session.rollback()

        orm_v = session.get(PortfolioAllocationVersionModel, ver_id)
        assert orm_v is not None
        act_v = lc.activate_allocation(session, ver_id, provided_token=_REV_TOKEN)
        assert act_v["lifecycle_status"] == "ACTIVE_PAPER"

        # Cannot activate a second version simultaneously
        draft2 = lc.create_allocation_draft(
            session,
            acct.id,
            version_label="v2",
            construction_run_id=uuid.UUID(str(pcr["run_id"])),
            cash_reserve_pct=Decimal("0.10"),
            provided_token=_REV_TOKEN,
            idempotency_key="p11-draft-2",
        )
        ver2_id = uuid.UUID(str(draft2["id"]))
        lc.submit_for_review(session, ver2_id, provided_token=_REV_TOKEN)
        lc.approve_allocation(session, ver2_id, reason="Approved v2", provided_token=_REV_TOKEN)
        with pytest.raises(ConflictError, match="already ACTIVE_PAPER"):
            lc.activate_allocation(session, ver2_id, provided_token=_REV_TOKEN)

        # Pause v1, then audit events must be strictly immutable
        session.commit()
        paused = lc.pause_allocation(
            session, ver_id, reason="Operator pause", provided_token=_REV_TOKEN
        )
        assert paused["lifecycle_status"] == "PAUSED"
        session.commit()
        aud_row = session.execute(select(PortfolioAllocationAuditEventModel)).scalars().first()
        assert aud_row is not None
        aud_row.reason = "tamper"
        with pytest.raises(ConflictError, match="immutable"):
            session.flush()
        session.rollback()

        # Live trading permanently disabled
        live_settings = settings.model_copy(update={"LIVE_TRADING_ENABLED": True})
        with pytest.raises(LiveTradingDisabledError):
            PortfolioLifecycleService(settings=live_settings).create_allocation_draft(
                session,
                acct.id,
                version_label="LiveFail",
                target_allocations=[{"instrument_id": str(tcs.id), "target_weight": "0.50"}],
                provided_token=_REV_TOKEN,
            )
    finally:
        session.close()


def test_phase11_rebalance_approval_oms_execution_health_gate_attribution_and_recon() -> None:
    """Test rebalance preview -> approve -> OMS execute, recovery, health block, & attribution."""
    session = _make_session()
    try:
        settings = _make_settings()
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
        hdfc = inst_svc.register_instrument(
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
        _seed_market_bars(session, inst_svc, ing_svc, tcs, base_px=100.0)
        _seed_market_bars(session, inst_svc, ing_svc, hdfc, base_px=200.0)
        # Also ingest a fresh current 15m intraday bar for genuine OMS paper fills
        fresh_ts = (datetime.now(UTC) - timedelta(minutes=5)).replace(second=0, microsecond=0)
        for inst_i, px_i in ((tcs, 100.0), (hdfc, 200.0)):
            b15 = CsvMarketDataProvider().parse_csv_text(
                f"timestamp,open,high,low,close,volume\n"
                f"{fresh_ts.isoformat()},{px_i},{px_i + 2},{px_i - 2},{px_i},50000",
                inst_svc.to_spec(inst_i),
                timeframe="15m",
            )
            ing_svc.ingest_batch(session, inst_i.id, b15, ingest_actor="p11-live-15m")

        from backend.risk.policies import RiskPolicyService

        rp_svc = RiskPolicyService()
        rp_svc.seed_default_policy(session)
        rp_svc.update_active_policy(
            session,
            max_order_notional=Decimal("100000"),
            max_position_pct=Decimal("0.60"),
            max_daily_loss=Decimal("10000"),
            max_open_orders=20,
            enforce_market_hours=False,
            kill_switch_enabled=False,
        )

        acct = ledger.create_account(
            session,
            name="P11-Rebal-Unit",
            base_currency="INR",
            initial_cash=Decimal("100000"),
            environment=ExecutionEnvironment.PAPER,
            created_at=datetime.now(UTC) - timedelta(days=5),
        )
        PortfolioRiskLimitService(settings=settings).update_limits(
            session,
            acct.id,
            max_single_instrument_pct=Decimal("0.80"),
            warn_single_instrument_pct=Decimal("0.60"),
            max_sector_pct=Decimal("0.85"),
            warn_sector_pct=Decimal("0.70"),
            max_portfolio_drawdown_pct=Decimal("0.30"),
            warn_portfolio_drawdown_pct=Decimal("0.20"),
            max_gross_exposure_pct=Decimal("1.00"),
            warn_gross_exposure_pct=Decimal("0.95"),
            min_cash_reserve_pct=Decimal("0.05"),
            warn_cash_reserve_pct=Decimal("0.08"),
            max_correlated_exposure_pct=Decimal("0.95"),
            warn_correlated_exposure_pct=Decimal("0.85"),
            max_portfolio_volatility_pct=Decimal("0.60"),
            warn_portfolio_volatility_pct=Decimal("0.45"),
            correlation_threshold=Decimal("0.90"),
            lookback_days=60,
            confidence_level=Decimal("0.95"),
            updated_by="unit",
        )

        lc = PortfolioLifecycleService(settings=settings)
        orch = PortfolioOrchestrationService(settings=settings)

        draft = lc.create_allocation_draft(
            session,
            acct.id,
            version_label="Balanced Dual-Sector",
            target_allocations=[
                {"instrument_id": str(tcs.id), "strategy_id": "strat_it", "target_weight": "0.40"},
                {
                    "instrument_id": str(hdfc.id),
                    "strategy_id": "strat_fin",
                    "target_weight": "0.40",
                },
            ],
            cash_reserve_pct=Decimal("0.10"),
            provided_token=_REV_TOKEN,
            idempotency_key="p11-unit-rebal-alloc",
        )
        ver_id = uuid.UUID(str(draft["id"]))

        # Cannot create proposal while still DRAFT
        with pytest.raises(DomainValidationError, match="explicit approval"):
            orch.create_rebalance_proposal(
                session,
                acct.id,
                allocation_version_id=ver_id,
                proposal_name="Premature",
                provided_token=_REV_TOKEN,
            )

        lc.submit_for_review(session, ver_id, provided_token=_REV_TOKEN)
        lc.approve_allocation(
            session, ver_id, reason="Approve for paper", provided_token=_REV_TOKEN
        )
        lc.activate_allocation(session, ver_id, provided_token=_REV_TOKEN)

        # Create proposal -> must NOT submit any OMS orders yet!
        prop = orch.create_rebalance_proposal(
            session,
            acct.id,
            allocation_version_id=ver_id,
            proposal_name="Initial Allocation",
            max_position_pct=Decimal("0.55"),
            max_sector_pct=Decimal("0.60"),
            provided_token=_REV_TOKEN,
            idempotency_key="p11-unit-prop-1",
        )
        prop_id = uuid.UUID(str(prop["id"]))
        assert prop["status"] == "PROPOSED"
        prop_risk = prop["risk_check_summary"]
        assert isinstance(prop_risk, dict)
        assert prop_risk["orders_submitted"] == 0
        prop_orders = prop["proposed_orders"]
        assert isinstance(prop_orders, list)
        assert prop_orders, f"rejected={prop['rejected_orders']}, risk={prop_risk}"
        assert len(prop_orders) == 2
        assert session.execute(select(OrderModel)).scalars().all() == []

        # Cannot execute before explicit proposal approval
        with pytest.raises(DomainValidationError, match="APPROVED before execution"):
            orch.execute_rebalance_proposal(session, prop_id, provided_token=_REV_TOKEN)

        # Approve (and verify idempotent second approval does not duplicate)
        app_prop = orch.approve_rebalance_proposal(
            session, prop_id, reason="Verified cash & fees", provided_token=_REV_TOKEN
        )
        assert app_prop["status"] == "APPROVED"
        app_prop2 = orch.approve_rebalance_proposal(
            session, prop_id, reason="Idempotent retry", provided_token=_REV_TOKEN
        )
        assert app_prop2["status"] == "APPROVED"

        # Execute via OMS (simulated paper fill on 15m bar) -> updates ledger holdings & links
        ex_prop = orch.execute_rebalance_proposal(
            session,
            prop_id,
            simulate_fill=True,
            reference_timeframe="15m",
            provided_token=_REV_TOKEN,
        )
        assert ex_prop["status"] == "EXECUTED"
        ex_sum = ex_prop["execution_summary"]
        assert isinstance(ex_sum, dict)
        assert ex_sum["filled_orders"] == 2
        links = session.execute(select(PortfolioRebalanceOrderLinkModel)).scalars().all()
        assert len(links) == 2

        # Duplicate execution replay recovers without submitting extra OMS orders
        ex_replay = orch.execute_rebalance_proposal(
            session,
            prop_id,
            simulate_fill=True,
            reference_timeframe="15m",
            provided_token=_REV_TOKEN,
        )
        rep_sum = ex_replay["execution_summary"]
        assert isinstance(rep_sum, dict)
        assert rep_sum["submitted_new"] == 2  # same persisted summary
        assert len(session.execute(select(OrderModel)).scalars().all()) == 2

        # Health check should be HEALTHY with live positions balanced & configurable thresholds
        hc = orch.evaluate_portfolio_health(
            session, acct.id, concentration_warn_pct=Decimal("45.0")
        )
        assert hc["overall_status"] == "HEALTHY"
        assert hc["blocks_new_orders"] is False
        hc_rec = hc["reconciliation_summary"]
        assert isinstance(hc_rec, dict)
        assert hc_rec["status"] == "BALANCED"

        # Verify attribution reconciles strictly with ledger
        attr = orch.compute_portfolio_attribution(session, acct.id)
        assert attr["ledger_reconciled"] is True
        assert Decimal(str(attr["total_fees_and_taxes"])) >= Decimal("0")
        by_inst = attr["by_instrument"]
        by_sec = attr["by_sector"]
        assert isinstance(by_inst, list) and len(by_inst) == 2
        assert isinstance(by_sec, list) and len(by_sec) == 2

        # Lifecycle reconciliation verifies OMS links & ledger balance
        recon = orch.run_lifecycle_reconciliation(session, acct.id, provided_token=_REV_TOKEN)
        assert recon["status"] == "BALANCED"
        assert recon["links_verified"] == 2

        # Trigger critical risk breach via tight concentration limit -> blocks new BUY proposal
        PortfolioRiskLimitService(settings=settings).update_limits(
            session,
            acct.id,
            max_single_instrument_pct=Decimal("0.10"),  # ~45% held breaches 10%!
            warn_single_instrument_pct=Decimal("0.05"),
            max_sector_pct=Decimal("0.85"),
            warn_sector_pct=Decimal("0.70"),
            max_portfolio_drawdown_pct=Decimal("0.30"),
            warn_portfolio_drawdown_pct=Decimal("0.20"),
            max_gross_exposure_pct=Decimal("1.00"),
            warn_gross_exposure_pct=Decimal("0.95"),
            min_cash_reserve_pct=Decimal("0.05"),
            warn_cash_reserve_pct=Decimal("0.08"),
            max_correlated_exposure_pct=Decimal("0.95"),
            warn_correlated_exposure_pct=Decimal("0.85"),
            max_portfolio_volatility_pct=Decimal("0.60"),
            warn_portfolio_volatility_pct=Decimal("0.45"),
            correlation_threshold=Decimal("0.90"),
            lookback_days=60,
            confidence_level=Decimal("0.95"),
            updated_by="unit",
        )
        hc_breach = orch.evaluate_portfolio_health(session, acct.id)
        assert hc_breach["overall_status"] == "CRITICAL_BREACH"
        assert hc_breach["blocks_new_orders"] is True

        # Immutable health check guard
        session.commit()
        hc_row = session.get(PortfolioHealthCheckModel, uuid.UUID(str(hc_breach["id"])))
        assert hc_row is not None
        hc_row.blocks_new_orders = False
        with pytest.raises(ConflictError, match="immutable"):
            session.flush()
        session.rollback()

        # Re-seed draft allocation increasing TCS weight -> blocked BUY proposal must fail execution
        draft_up = lc.create_allocation_draft(
            session,
            acct.id,
            version_label="Increase Weight",
            target_allocations=[
                {"instrument_id": str(tcs.id), "strategy_id": "strat_it", "target_weight": "0.60"},
                {
                    "instrument_id": str(hdfc.id),
                    "strategy_id": "strat_fin",
                    "target_weight": "0.30",
                },
            ],
            cash_reserve_pct=Decimal("0.10"),
            provided_token=_REV_TOKEN,
            idempotency_key="p11-unit-prop-breach-ver",
        )
        v_up = uuid.UUID(str(draft_up["id"]))
        lc.submit_for_review(session, v_up, provided_token=_REV_TOKEN)
        lc.approve_allocation(session, v_up, reason="Test breach block", provided_token=_REV_TOKEN)

        prop_blk = orch.create_rebalance_proposal(
            session,
            acct.id,
            allocation_version_id=v_up,
            proposal_name="Blocked Cycle",
            max_position_pct=Decimal("0.70"),
            max_sector_pct=Decimal("0.80"),
            provided_token=_REV_TOKEN,
            idempotency_key="p11-unit-prop-blk",
        )
        blk_risk = prop_blk["risk_check_summary"]
        assert isinstance(blk_risk, dict)
        assert blk_risk["blocked_by_critical_breach"] is True
        blk_rej = prop_blk["rejected_orders"]
        assert isinstance(blk_rej, list)
        assert any(isinstance(r, dict) and "CRITICAL" in str(r.get("reason", "")) for r in blk_rej)
    finally:
        session.close()


def test_phase11_reconciliation_refreshes_stale_identity_map_across_sessions(tmp_path: Any) -> None:
    """Reconciliation under expire_on_commit=False reads committed cash & positions, not cache."""
    db_file = tmp_path / "p11_recon_cache.db"
    engine = create_engine(
        f"sqlite+pysqlite:///{db_file}",
        connect_args={"check_same_thread": False},
        future=True,
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    settings = _make_settings()

    with factory() as sess1:
        MarketCalendarService().seed_defaults(sess1)
        from backend.execution.fees import FeeScheduleService
        from backend.risk.policies import RiskPolicyService

        FeeScheduleService().seed_defaults(sess1)
        RiskPolicyService().seed_default_policy(sess1)
        RiskPolicyService().update_active_policy(
            sess1,
            max_order_notional=Decimal("100000"),
            max_position_pct=Decimal("0.60"),
            max_daily_loss=Decimal("10000"),
            max_open_orders=20,
            enforce_market_hours=False,
            kill_switch_enabled=False,
        )
        inst_svc = InstrumentService()
        ing_svc = MarketDataIngestionService(inst_svc)
        tcs = inst_svc.register_instrument(
            sess1,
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
        fresh_ts = (datetime.now(UTC) - timedelta(minutes=10)).replace(second=0, microsecond=0)
        b15 = CsvMarketDataProvider().parse_csv_text(
            f"timestamp,open,high,low,close,volume\n{fresh_ts.isoformat()},100,101,99,100,50000\n",
            inst_svc.to_spec(tcs),
            timeframe="15m",
        )
        ing_svc.ingest_batch(sess1, tcs.id, b15, ingest_actor="p11-cache")
        acct = PortfolioAccountingService(ing_svc).create_account(
            sess1,
            name="P11-Cache-Acct",
            base_currency="INR",
            initial_cash=Decimal("100000"),
            environment=ExecutionEnvironment.PAPER,
            created_at=fresh_ts - timedelta(minutes=5),
        )
        lc = PortfolioLifecycleService(settings=settings)
        orch = PortfolioOrchestrationService(settings=settings)
        d1 = lc.create_allocation_draft(
            sess1,
            acct.id,
            version_label="v1",
            target_allocations=[
                {"instrument_id": str(tcs.id), "strategy_id": "S1", "target_weight": "0.30"}
            ],
            cash_reserve_pct=Decimal("0.05"),
            provided_token=_REV_TOKEN,
        )
        v1 = uuid.UUID(str(d1["id"]))
        lc.submit_for_review(sess1, v1, provided_token=_REV_TOKEN)
        lc.approve_allocation(sess1, v1, reason="ok", provided_token=_REV_TOKEN)
        lc.activate_allocation(sess1, v1, reason="ok", provided_token=_REV_TOKEN)
        prop = orch.create_rebalance_proposal(
            sess1,
            acct.id,
            allocation_version_id=v1,
            proposal_name="p1",
            provided_token=_REV_TOKEN,
        )
        p_id = uuid.UUID(str(prop["id"]))
        orch.approve_rebalance_proposal(sess1, p_id, reason="ok", provided_token=_REV_TOKEN)
        sess1.commit()

        # Worker 2 executes the proposal in a separate committed session while sess1 keeps acct
        with factory() as sess2:
            ex = PortfolioOrchestrationService(settings=settings).execute_rebalance_proposal(
                sess2, p_id, reference_timeframe="15m", provided_token=_REV_TOKEN
            )
            assert ex["status"] == "EXECUTED"
            sess2.commit()

        recon = orch.run_lifecycle_reconciliation(sess1, acct.id, provided_token=_REV_TOKEN)
        assert recon["status"] == "BALANCED", recon["issues"]
    engine.dispose()
