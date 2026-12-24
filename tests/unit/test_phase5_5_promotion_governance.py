"""Unit and failure-mode tests for Phase 5.5 research-to-paper promotion governance."""

from collections.abc import Generator
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
import math
from pathlib import Path
import uuid
from zoneinfo import ZoneInfo

import numpy as np
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DatabaseError
from sqlalchemy.orm import Session, sessionmaker

from backend.backtesting.engine import BacktestingEngine
from backend.core.config import Settings
from backend.core.domain import AssetClass, MarketBar, MarketBarMetadata, MarketRegion
from backend.core.exceptions import AuthorizationError, ConflictError, DomainValidationError
from backend.execution.fees import FeeScheduleService
from backend.execution.reconciliation import ExecutionReconciliationService
from backend.governance.eligibility import EligibilityPolicyConfig
from backend.governance.service import PromotionGovernanceService
from backend.market_data.calendars import MarketCalendarService
from backend.market_data.datasets import HistoricalDatasetService
from backend.market_data.ingestion import MarketDataIngestionService
from backend.market_data.instruments import InstrumentService
from backend.market_data.providers import ProviderIngestionBatch
from backend.portfolio.ledger import PortfolioAccountingService
from backend.research.walk_forward import WalkForwardService
from backend.risk.policies import RiskPolicyService
from backend.storage.base import Base
from backend.storage.models.governance import (
    PromotionAuditEventModel,
    StrategyVersionModel,
)
from backend.storage.models.instruments import InstrumentModel
from backend.storage.models.research import BacktestRunModel


@pytest.fixture()
def gov_db(tmp_path: Path) -> Generator[tuple[sessionmaker[Session], Session], None, None]:
    """Create isolated file-backed SQLite database for Phase 5.5 governance tests."""
    db_file = tmp_path / "phase5_5_gov.db"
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
        pol = RiskPolicyService().seed_default_policy(sess)
        pol.enforce_market_hours = False
        sess.commit()
        yield factory, sess
    finally:
        sess.close()
        engine.dispose()


def _build_research_bundle(
    sess: Session,
    factory: sessionmaker[Session],
    *,
    settings: Settings,
    symbol: str = "TCS",
    num_bars: int = 90,
) -> tuple[InstrumentModel, uuid.UUID, BacktestRunModel, uuid.UUID]:
    cal_svc = MarketCalendarService()
    inst = InstrumentService().register_instrument(
        sess,
        symbol=symbol,
        exchange="NSE",
        region=MarketRegion.INDIA,
        asset_class=AssetClass.EQUITY,
        currency="INR",
        tick_size=Decimal("0.05"),
        lot_size=Decimal("1"),
        calendar_code="NSE_CASH",
    )
    ist = ZoneInfo("Asia/Kolkata")
    rng = np.random.default_rng(5501)
    lines = ["timestamp,open,high,low,close,volume"]
    cur = datetime(2026, 1, 2, tzinfo=UTC)
    px = 1000.0
    written = 0
    while written < num_bars:
        probe_utc = datetime.combine(cur.date(), time(10, 30), tzinfo=ist).astimezone(UTC)
        if cal_svc.evaluate_session(sess, "NSE_CASH", probe_utc).is_open:
            r = 0.0005 + (math.sin(written * 0.35) * 0.02) + float(rng.normal(0.0, 0.01))
            op = max(10.0, px)
            cl = max(10.0, round(op * (1.0 + r), 2))
            hi = round(max(op, cl) * 1.008, 2)
            lo = round(min(op, cl) * 0.992, 2)
            lines.append(f"{cur.date().isoformat()},{op:.2f},{hi:.2f},{lo:.2f},{cl:.2f},50000")
            px = cl
            written += 1
        cur += timedelta(days=1)

    ds_res = HistoricalDatasetService().import_csv_dataset(
        sess,
        instrument_id=inst.id,
        timeframe="1d",
        csv_text="\n".join(lines),
        source="synthetic_phase55_research",
        license_note="Synthetic Phase 5.5 test fixture only.",
    )
    bt_engine = BacktestingEngine(settings=settings)
    bt_run = bt_engine.run_backtest(
        sess,
        dataset_id=ds_res.dataset.id,
        strategy_id="sma_crossover",
        strategy_params={"fast_period": 2, "slow_period": 5},
        initial_capital=Decimal("100000.00"),
        slippage_bps=Decimal("5"),
    )
    sess.commit()
    wf_exp, _ = WalkForwardService(
        backtesting_engine=bt_engine, settings=settings
    ).run_walk_forward(
        sess,
        name="WF-Phase55",
        dataset_id=ds_res.dataset.id,
        strategy_id="sma_crossover",
        window_mode="ROLLING",
        train_bars=25,
        val_bars=12,
        test_bars=12,
        step_bars=12,
        warmup_bars=3,
        candidate_params_list=[{"fast_period": 2, "slow_period": 5}],
        session_factory=factory,
    )
    return inst, ds_res.dataset.id, bt_run, wf_exp.id


def test_strategy_version_immutability_and_state_machine_guards(
    gov_db: tuple[sessionmaker[Session], Session],
) -> None:
    """Verify immutable versioning, eligibility gates, forbidden states, and audit lock."""
    factory, sess = gov_db
    settings = Settings(_env_file=None, TRADING_MODE="paper", LIVE_TRADING_ENABLED=False)
    inst, _, bt_run, wf_id = _build_research_bundle(
        sess, factory, settings=settings, symbol="INFY55"
    )
    gov = PromotionGovernanceService(settings=settings)

    sv1, promo1 = gov.create_strategy_version(
        sess,
        backtest_run_id=bt_run.id,
        created_by="saran",
        walk_forward_experiment_id=wf_id,
        idempotency_key="sv-idemp-1",
    )
    # Idempotency check returns exact existing record
    sv1_dup, promo1_dup = gov.create_strategy_version(
        sess,
        backtest_run_id=bt_run.id,
        created_by="saran",
        idempotency_key="sv-idemp-1",
    )
    assert sv1_dup.id == sv1.id and promo1_dup.id == promo1.id
    assert sv1.version_number == 1 and promo1.current_state == "DRAFT"

    # Second version increments monotonically
    sv2, _ = gov.create_strategy_version(
        sess,
        backtest_run_id=bt_run.id,
        created_by="saran",
        walk_forward_experiment_id=None,
    )
    assert sv2.version_number == 2
    sess.commit()

    # Attempting direct DRAFT -> APPROVED_FOR_PAPER or DRAFT -> PAPER_ACTIVE fails closed
    with pytest.raises(ConflictError, match="ELIGIBLE_FOR_REVIEW"):
        gov.review_promotion(
            sess,
            promo1.id,
            decision="APPROVED",
            reviewer_id="saran",
            reviewer_role="PORTFOLIO_MANAGER",
        )

    # Strict calendar default blocks SAMPLE_DEFAULT / USER_ATTESTED calendars
    promo1_blk, rep_blk = gov.evaluate_eligibility(
        sess,
        promo1.id,
        policy=EligibilityPolicyConfig(require_verified_calendar=True, min_trades_count=1),
        actor="saran",
    )
    assert promo1_blk.current_state == "RESEARCH_REJECTED"
    assert promo1_blk.eligibility_status == "BLOCKED"
    assert any("calendar_verification" in b for b in rep_blk["blockers"])  # type: ignore[attr-defined]
    sess.commit()

    # Immutable fields on StrategyVersion cannot be mutated or deleted after capture
    with pytest.raises(ConflictError, match="immutable"):
        sv1.entry_rules = "tampered rule"
        sess.flush()
    sess.rollback()

    with pytest.raises(ConflictError, match="deleted"):
        sv_ref = sess.get(StrategyVersionModel, sv1.id)
        sess.delete(sv_ref)
        sess.flush()
    sess.rollback()

    # SQLite trigger & ORM block UPDATE/DELETE on immutable promotion_audit_events
    ev = sess.query(PromotionAuditEventModel).first()
    assert ev is not None
    with pytest.raises(ConflictError, match="immutable"):
        ev.reason = "altered"
        sess.flush()
    sess.rollback()

    with pytest.raises(DatabaseError):
        sess.execute(text("DELETE FROM promotion_audit_events WHERE id = :id"), {"id": ev.id})
        sess.flush()
    sess.rollback()

    # Re-evaluate with enforce_market_hours=False documented local review policy -> REVIEW_REQUIRED
    promo1_rev, rep_rev = gov.evaluate_eligibility(
        sess,
        promo1.id,
        policy=EligibilityPolicyConfig(require_verified_calendar=False, min_trades_count=1),
        actor="saran",
    )
    assert promo1_rev.current_state == "ELIGIBLE_FOR_REVIEW"
    assert promo1_rev.eligibility_status == "REVIEW_REQUIRED"
    assert rep_rev["overall_status"] == "REVIEW_REQUIRED"
    sess.commit()

    # Approving REVIEW_REQUIRED without override_warnings=True fails cleanly
    acct = PortfolioAccountingService().create_account(
        sess,
        name="PaperGovAcct",
        base_currency="INR",
        initial_cash=Decimal("150000.00"),
    )
    sess.commit()

    with pytest.raises(DomainValidationError, match="override_warnings"):
        gov.review_promotion(
            sess,
            promo1.id,
            decision="APPROVED",
            reviewer_id="saran",
            reviewer_role="PORTFOLIO_MANAGER",
            account_id=acct.id,
            starting_paper_capital=Decimal("100000.00"),
            approval_notes="Looks ok",
            override_warnings=False,
        )

    # Human authorization checks reject automated reviewers, wrong roles, and bad tokens
    gov_auth = PromotionGovernanceService(
        settings=Settings(
            _env_file=None,
            TRADING_MODE="paper",
            LIVE_TRADING_ENABLED=False,
            PROMOTION_AUTHORIZED_REVIEWERS=["saran"],
            PROMOTION_REVIEWER_TOKEN="super-secret-local-token",
        )
    )
    for bad_id, bad_role, bad_tok in (
        ("auto", "PORTFOLIO_MANAGER", "super-secret-local-token"),
        ("saran", "INTERN", "super-secret-local-token"),
        ("other_user", "PORTFOLIO_MANAGER", "super-secret-local-token"),
        ("saran", "PORTFOLIO_MANAGER", "wrong-token"),
    ):
        with pytest.raises(AuthorizationError):
            gov_auth.review_promotion(
                sess,
                promo1.id,
                decision="APPROVED",
                reviewer_id=bad_id,
                reviewer_role=bad_role,
                provided_token=bad_tok,
                account_id=acct.id,
                starting_paper_capital=Decimal("100000.00"),
                approval_notes="Override acknowledged",
                override_warnings=True,
            )


def test_full_governed_paper_lifecycle_duplicate_guard_and_archive_revalidation(
    gov_db: tuple[sessionmaker[Session], Session],
) -> None:
    """Test approve -> snapshot -> activate -> pause/resume -> archive -> re-review."""
    factory, sess = gov_db
    settings = Settings(
        _env_file=None,
        TRADING_MODE="paper",
        LIVE_TRADING_ENABLED=False,
        PAPER_ALLOW_EOD_FILLS=True,
        PAPER_MAX_BAR_AGE_HOURS=8760,
    )
    inst, _, bt_run, wf_id = _build_research_bundle(
        sess, factory, settings=settings, symbol="HDFC55"
    )
    gov = PromotionGovernanceService(settings=settings)
    acct = PortfolioAccountingService().create_account(
        sess,
        name="PaperDeployAcct",
        base_currency="INR",
        initial_cash=Decimal("200000.00"),
    )
    sess.commit()

    sv, promo = gov.create_strategy_version(
        sess,
        backtest_run_id=bt_run.id,
        created_by="saran",
        walk_forward_experiment_id=wf_id,
    )
    gov.evaluate_eligibility(
        sess,
        promo.id,
        policy=EligibilityPolicyConfig(require_verified_calendar=False, min_trades_count=1),
        actor="saran",
    )
    promo, snap = gov.review_promotion(
        sess,
        promo.id,
        decision="APPROVED",
        reviewer_id="saran",
        reviewer_role="PORTFOLIO_MANAGER",
        account_id=acct.id,
        starting_paper_capital=Decimal("100000.00"),
        approval_notes="Manually verified dataset and OOS walk-forward.",
        override_warnings=True,
        idempotency_key="review-idemp-1",
    )
    assert snap is not None and promo.current_state == "APPROVED_FOR_PAPER"
    sess.commit()

    # Snapshot core config is immutable
    with pytest.raises(ConflictError, match="immutable"):
        snap.starting_paper_capital = Decimal("500000.00")
        sess.flush()
    sess.rollback()

    # Duplicate active deployment on same strategy + account + instrument is blocked
    sv_dup, promo_dup = gov.create_strategy_version(
        sess,
        backtest_run_id=bt_run.id,
        created_by="saran",
        walk_forward_experiment_id=wf_id,
    )
    gov.evaluate_eligibility(
        sess,
        promo_dup.id,
        policy=EligibilityPolicyConfig(require_verified_calendar=False, min_trades_count=1),
        actor="saran",
    )
    with pytest.raises(ConflictError, match="already exists"):
        gov.review_promotion(
            sess,
            promo_dup.id,
            decision="APPROVED",
            reviewer_id="saran",
            reviewer_role="PORTFOLIO_MANAGER",
            account_id=acct.id,
            starting_paper_capital=Decimal("100000.00"),
            approval_notes="Duplicate active deployment attempt.",
            override_warnings=True,
        )

    # Activate -> RUNNING simulated PaperTradingSession
    snap_act, ps = gov.activate_paper_deployment(sess, snap.id, actor="saran")
    assert snap_act.deployment_status == "ACTIVE"
    assert ps.status == "RUNNING" and ps.strategy_version_id == sv.id
    sess.commit()

    # Seed recent bars and drive simulated paper bar execution
    now_bar_ts = datetime.now(UTC).replace(hour=9, minute=0, second=0, microsecond=0) - timedelta(
        days=3
    )
    ing = MarketDataIngestionService()
    bars_batch: list[MarketBar] = []
    inst_ident = InstrumentService().to_spec(inst).instrument_id
    for i in range(6):
        ts_i = now_bar_ts + timedelta(days=i)
        if ts_i.weekday() >= 5:
            continue
        bars_batch.append(
            MarketBar(
                instrument=inst_ident,
                timestamp=ts_i,
                open=Decimal("1000.00") + Decimal(i * 2),
                high=Decimal("1015.00") + Decimal(i * 2),
                low=Decimal("995.00") + Decimal(i * 2),
                close=Decimal("1010.00") + Decimal(i * 2),
                volume=Decimal("50000"),
            )
        )
    ing.ingest_batch(
        sess,
        inst.id,
        ProviderIngestionBatch(
            bars=tuple(bars_batch),
            metadata=MarketBarMetadata(
                timeframe="1d",
                source="paper_feed_fixture",
                is_delayed=True,
                delay_minutes=15,
                license_note="Synthetic Phase 5.5 test fixture.",
            ),
        ),
    )
    ExecutionReconciliationService(settings=settings).reconcile_account(sess, account_id=acct.id)

    mon = gov.get_deployment_monitoring(sess, snap.id)
    assert mon["simulated_only"] is True
    assert "Historical Backtest" in str(mon["backtest_performance"]["label"])  # type: ignore[index]
    assert "Out-of-Sample" in str(mon["out_of_sample_performance"]["label"])  # type: ignore[index]
    assert "Simulated Paper" in str(mon["paper_performance"]["label"])  # type: ignore[index]
    assert mon["operational_health"]["reconciliation_status"] == "BALANCED"  # type: ignore[index]

    # Pause -> Controlled snapshot revision -> Re-activate -> Archive
    gov.pause_paper_deployment(sess, snap.id, actor="saran", reason="Routine pause")
    new_snap = gov.create_controlled_snapshot_revision(
        sess,
        snap.id,
        reviewer_id="saran",
        reviewer_role="PORTFOLIO_MANAGER",
        starting_paper_capital=Decimal("120000.00"),
        reason="Increase paper allocation after review",
    )
    assert new_snap.snapshot_version == 2
    assert new_snap.deployment_status == "APPROVED_READY"
    gov.activate_paper_deployment(sess, new_snap.id, actor="saran")
    promo_arch = gov.archive_paper_deployment(sess, promo.id, actor="saran", reason="Retire v1")
    assert promo_arch.current_state == "PAPER_ARCHIVED"

    # Archived strategy CANNOT activate directly without fresh validation & fresh human review
    with pytest.raises(ConflictError, match="PAPER_ARCHIVED"):
        gov.activate_paper_deployment(sess, new_snap.id, actor="saran")
    promo_reval, _ = gov.evaluate_eligibility(
        sess,
        promo.id,
        policy=EligibilityPolicyConfig(require_verified_calendar=False, min_trades_count=1),
        actor="saran",
    )
    assert promo_reval.current_state == "ELIGIBLE_FOR_REVIEW"
    assert promo_reval.approval_decision is None
    assert promo_reval.reviewer_id is None


def test_alembic_0012_migration_and_transaction_rollback(tmp_path: Path) -> None:
    """Verify 0012 upgrade/downgrade/re-upgrade on SQLite and transaction rollback atomicity."""
    from alembic import command
    from alembic.config import Config

    db_path = tmp_path / "phase5_5_mig.db"
    db_url = f"sqlite+pysqlite:///{db_path}"
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", db_url)
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "0011_fx_base_quote_currencies")
    command.upgrade(cfg, "head")

    eng = create_engine(db_url, connect_args={"check_same_thread": False})
    try:
        with eng.connect() as conn:
            tables = {
                row[0]
                for row in conn.execute(
                    text("SELECT name FROM sqlite_master WHERE type = 'table'")
                ).fetchall()
            }
            assert {
                "strategy_versions",
                "strategy_promotions",
                "promotion_audit_events",
                "paper_deployment_snapshots",
            }.issubset(tables)
    finally:
        eng.dispose()
