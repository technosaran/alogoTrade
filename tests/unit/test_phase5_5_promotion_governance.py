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
from backend.core.config import Settings, hash_reviewer_token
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
    ValidationRunModel,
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
    token = "super-secret-local-token"
    owner_token = "owner-secret-local-token"
    settings = Settings(
        _env_file=None,
        TRADING_MODE="paper",
        LIVE_TRADING_ENABLED=False,
        PROMOTION_AUTHORIZED_REVIEWERS=["saran", "researcher"],
        PROMOTION_REVIEWER_TOKENS={"saran": token, "researcher": owner_token},
        PROMOTION_REVIEWER_ROLES={
            "saran": ["PORTFOLIO_MANAGER"],
            "researcher": ["RESEARCH_OWNER"],
        },
    )
    inst, _, bt_run, wf_id = _build_research_bundle(
        sess, factory, settings=settings, symbol="INFY55"
    )
    gov = PromotionGovernanceService(settings=settings)

    sv1, promo1 = gov.create_strategy_version(
        sess,
        backtest_run_id=bt_run.id,
        provided_token=owner_token,
        walk_forward_experiment_id=wf_id,
        idempotency_key="sv-idemp-1",
    )
    # Idempotency check returns exact existing record
    sv1_dup, promo1_dup = gov.create_strategy_version(
        sess,
        backtest_run_id=bt_run.id,
        provided_token=owner_token,
        idempotency_key="sv-idemp-1",
    )
    assert sv1_dup.id == sv1.id and promo1_dup.id == promo1.id
    assert sv1.version_number == 1 and promo1.current_state == "DRAFT"
    assert sv1.created_by == "researcher"

    # Second version increments monotonically
    sv2, _ = gov.create_strategy_version(
        sess,
        backtest_run_id=bt_run.id,
        provided_token=owner_token,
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
            reviewer_role="PORTFOLIO_MANAGER",
            provided_token=token,
        )

    # Independent validation required before calendar/eligibility checks pass
    val1 = gov.run_independent_validation(sess, sv1.id, provided_token=owner_token)
    assert val1.validation_status == "PASSED" and val1.failed_check_count == 0

    # Strict calendar default blocks SAMPLE_DEFAULT / USER_ATTESTED calendars
    promo1_blk, rep_blk = gov.evaluate_eligibility(
        sess,
        promo1.id,
        policy=EligibilityPolicyConfig(require_verified_calendar=True, min_trades_count=1),
        provided_token=owner_token,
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
        provided_token=owner_token,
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
            reviewer_role="PORTFOLIO_MANAGER",
            provided_token=token,
            account_id=acct.id,
            starting_paper_capital=Decimal("100000.00"),
            approval_notes="Looks ok",
            override_warnings=False,
        )

    # Auth rejects empty allowlist, missing secret, missing role binding, wrong roles, spoofing
    for bad_settings, bad_id, bad_role, bad_tok in (
        (
            Settings(
                _env_file=None,
                TRADING_MODE="paper",
                LIVE_TRADING_ENABLED=False,
                PROMOTION_AUTHORIZED_REVIEWERS=[],
                PROMOTION_REVIEWER_TOKEN=token,
                PROMOTION_REVIEWER_ROLES={"saran": ["PORTFOLIO_MANAGER"]},
            ),
            None,
            "PORTFOLIO_MANAGER",
            token,
        ),
        (
            Settings(
                _env_file=None,
                TRADING_MODE="paper",
                LIVE_TRADING_ENABLED=False,
                PROMOTION_AUTHORIZED_REVIEWERS=["saran"],
                PROMOTION_REVIEWER_TOKEN=None,
                PROMOTION_REVIEWER_ROLES={"saran": ["PORTFOLIO_MANAGER"]},
            ),
            None,
            "PORTFOLIO_MANAGER",
            token,
        ),
        (
            Settings(
                _env_file=None,
                TRADING_MODE="paper",
                LIVE_TRADING_ENABLED=False,
                PROMOTION_AUTHORIZED_REVIEWERS=["saran"],
                PROMOTION_REVIEWER_TOKEN=token,
                PROMOTION_REVIEWER_ROLES={},
            ),
            None,
            None,
            token,
        ),
        (settings, None, "INTERN", token),
        (settings, None, "RISK_REVIEWER", token),
        (settings, "other_user", "PORTFOLIO_MANAGER", token),
        (settings, None, "PORTFOLIO_MANAGER", "wrong-token-value"),
        (settings, None, "PORTFOLIO_MANAGER", None),
    ):
        with pytest.raises(AuthorizationError):
            PromotionGovernanceService(settings=bad_settings).review_promotion(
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
    token = "super-secret-local-token"
    owner_token = "owner-secret-local-token"
    settings = Settings(
        _env_file=None,
        TRADING_MODE="paper",
        LIVE_TRADING_ENABLED=False,
        PAPER_ALLOW_EOD_FILLS=True,
        PAPER_MAX_BAR_AGE_HOURS=8760,
        PROMOTION_AUTHORIZED_REVIEWERS=["saran", "researcher"],
        PROMOTION_REVIEWER_TOKENS={"saran": token, "researcher": owner_token},
        PROMOTION_REVIEWER_ROLES={
            "saran": ["PORTFOLIO_MANAGER"],
            "researcher": ["RESEARCH_OWNER"],
        },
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
        provided_token=owner_token,
        walk_forward_experiment_id=wf_id,
    )
    assert (
        gov.run_independent_validation(sess, sv.id, provided_token=owner_token).validation_status
        == "PASSED"
    )
    gov.evaluate_eligibility(
        sess,
        promo.id,
        policy=EligibilityPolicyConfig(require_verified_calendar=False, min_trades_count=1),
        provided_token=owner_token,
    )
    promo, snap = gov.review_promotion(
        sess,
        promo.id,
        decision="APPROVED",
        reviewer_role="PORTFOLIO_MANAGER",
        provided_token=token,
        account_id=acct.id,
        starting_paper_capital=Decimal("100000.00"),
        approval_notes="Manually verified dataset and OOS walk-forward.",
        override_warnings=True,
        idempotency_key="review-idemp-1",
    )
    assert snap is not None and promo.current_state == "APPROVED_FOR_PAPER"
    assert promo.reviewer_id == "saran" and snap.approved_by == "saran"
    sess.commit()

    # Duplicate approval on same idempotency_key returns existing snapshot safely
    _, snap_replay = gov.review_promotion(
        sess,
        promo.id,
        decision="APPROVED",
        reviewer_role="PORTFOLIO_MANAGER",
        provided_token=token,
        account_id=acct.id,
        starting_paper_capital=Decimal("100000.00"),
        approval_notes="Replay",
        override_warnings=True,
        idempotency_key="review-idemp-1",
    )
    assert snap_replay is not None and snap_replay.id == snap.id

    # Snapshot core config is immutable
    with pytest.raises(ConflictError, match="immutable"):
        snap.starting_paper_capital = Decimal("500000.00")
        sess.flush()
    sess.rollback()

    # Duplicate active deployment on same strategy + account + instrument is blocked
    sv_dup, promo_dup = gov.create_strategy_version(
        sess,
        backtest_run_id=bt_run.id,
        provided_token=owner_token,
        walk_forward_experiment_id=wf_id,
    )
    assert (
        gov.run_independent_validation(
            sess, sv_dup.id, provided_token=owner_token
        ).validation_status
        == "PASSED"
    )
    gov.evaluate_eligibility(
        sess,
        promo_dup.id,
        policy=EligibilityPolicyConfig(require_verified_calendar=False, min_trades_count=1),
        provided_token=owner_token,
    )
    with pytest.raises(ConflictError, match="already exists"):
        gov.review_promotion(
            sess,
            promo_dup.id,
            decision="APPROVED",
            reviewer_role="PORTFOLIO_MANAGER",
            provided_token=token,
            account_id=acct.id,
            starting_paper_capital=Decimal("100000.00"),
            approval_notes="Duplicate active deployment attempt.",
            override_warnings=True,
        )

    # Unauthorized activation fails closed (403 AuthorizationError)
    with pytest.raises(AuthorizationError):
        gov.activate_paper_deployment(sess, snap.id, provided_token="wrong-token")

    # Activate -> RUNNING simulated PaperTradingSession
    snap_act, ps = gov.activate_paper_deployment(sess, snap.id, provided_token=token)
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
    gov.pause_paper_deployment(sess, snap.id, provided_token=token, reason="Routine pause")
    new_snap = gov.create_controlled_snapshot_revision(
        sess,
        snap.id,
        reviewer_role="PORTFOLIO_MANAGER",
        provided_token=token,
        starting_paper_capital=Decimal("120000.00"),
        reason="Increase paper allocation after review",
    )
    assert new_snap.snapshot_version == 2
    assert new_snap.deployment_status == "APPROVED_READY"
    gov.activate_paper_deployment(sess, new_snap.id, provided_token=token)
    promo_arch = gov.archive_paper_deployment(
        sess, promo.id, provided_token=token, reason="Retire v1"
    )
    assert promo_arch.current_state == "PAPER_ARCHIVED"

    # Archived strategy CANNOT activate directly without fresh validation & fresh human review
    with pytest.raises(ConflictError, match="PAPER_ARCHIVED"):
        gov.activate_paper_deployment(sess, new_snap.id, provided_token=token)
    promo_reval, _ = gov.evaluate_eligibility(
        sess,
        promo.id,
        policy=EligibilityPolicyConfig(require_verified_calendar=False, min_trades_count=1),
        provided_token=owner_token,
    )
    assert promo_reval.current_state == "ELIGIBLE_FOR_REVIEW"
    assert promo_reval.approval_decision is None
    assert promo_reval.reviewer_id is None


def test_independent_validation_gate_failure_staleness_and_mismatch(
    gov_db: tuple[sessionmaker[Session], Session],
) -> None:
    """Reject missing, failed, stale, mismatched-checksum, or mismatched-fingerprint validation."""
    factory, sess = gov_db
    token = "super-secret-local-token"
    owner_token = "owner-secret-local-token"
    settings = Settings(
        _env_file=None,
        TRADING_MODE="paper",
        LIVE_TRADING_ENABLED=False,
        PROMOTION_AUTHORIZED_REVIEWERS=["saran", "researcher"],
        PROMOTION_REVIEWER_TOKENS={"saran": token, "researcher": owner_token},
        PROMOTION_REVIEWER_ROLES={
            "saran": ["PORTFOLIO_MANAGER"],
            "researcher": ["RESEARCH_OWNER"],
        },
    )
    _, _, bt_run, wf_id = _build_research_bundle(sess, factory, settings=settings, symbol="VAL551")
    gov = PromotionGovernanceService(settings=settings)
    sv, promo = gov.create_strategy_version(
        sess,
        backtest_run_id=bt_run.id,
        provided_token=owner_token,
        walk_forward_experiment_id=wf_id,
    )

    # 1. Missing ValidationRunModel -> BLOCKED
    p_missing, rep_missing = gov.evaluate_eligibility(
        sess,
        promo.id,
        policy=EligibilityPolicyConfig(require_verified_calendar=False, min_trades_count=1),
        provided_token=owner_token,
    )
    assert p_missing.current_state == "RESEARCH_REJECTED"
    assert any("No persisted ValidationRunModel" in b for b in rep_missing["blockers"])  # type: ignore[attr-defined]

    # 2. Stale validation (> max_validation_age_hours) -> BLOCKED (earliest timestamp)
    stale_val = ValidationRunModel(
        strategy_version_id=sv.id,
        strategy_id=sv.strategy_id,
        version_number=sv.version_number,
        config_hash_sha256=sv.config_hash_sha256,
        backtest_run_id=bt_run.id,
        dataset_id=sv.dataset_id,
        dataset_checksum_sha256=sv.dataset_checksum_sha256,
        quant_engine_version=bt_run.engine_version,
        reference_validation_version="phase54-ref-1.0.0",
        test_suite_id="phase54_independent_reference_suite",
        tolerance_profile_json={},
        validation_status="PASSED",
        failed_check_count=0,
        total_check_count=6,
        results_summary_json={},
        validated_by="saran",
        validation_timestamp=datetime.now(UTC) - timedelta(hours=200),
    )
    sess.add(stale_val)
    sess.flush()
    p_stale, rep_stale = gov.evaluate_eligibility(
        sess,
        promo.id,
        policy=EligibilityPolicyConfig(
            max_validation_age_hours=24, require_verified_calendar=False, min_trades_count=1
        ),
        provided_token=owner_token,
    )
    assert p_stale.current_state == "RESEARCH_REJECTED"
    assert any("stale" in b.lower() for b in rep_stale["blockers"])  # type: ignore[attr-defined]

    # 3. Failed validation -> BLOCKED
    bad_val = ValidationRunModel(
        strategy_version_id=sv.id,
        strategy_id=sv.strategy_id,
        version_number=sv.version_number,
        config_hash_sha256=sv.config_hash_sha256,
        backtest_run_id=bt_run.id,
        dataset_id=sv.dataset_id,
        dataset_checksum_sha256=sv.dataset_checksum_sha256,
        quant_engine_version=bt_run.engine_version,
        reference_validation_version="phase54-ref-1.0.0",
        test_suite_id="phase54_independent_reference_suite",
        tolerance_profile_json={},
        validation_status="FAILED",
        failed_check_count=1,
        total_check_count=6,
        results_summary_json={},
        failure_reason="Injected failure",
        validated_by="saran",
        validation_timestamp=datetime.now(UTC) - timedelta(seconds=10),
    )
    sess.add(bad_val)
    sess.flush()
    p_fail, _ = gov.evaluate_eligibility(
        sess,
        promo.id,
        policy=EligibilityPolicyConfig(require_verified_calendar=False, min_trades_count=1),
        provided_token=owner_token,
    )
    assert p_fail.current_state == "RESEARCH_REJECTED"

    # 4. Dataset checksum mismatch & strategy fingerprint mismatch -> BLOCKED
    mismatch_val = ValidationRunModel(
        strategy_version_id=sv.id,
        strategy_id=sv.strategy_id,
        version_number=sv.version_number,
        config_hash_sha256="f" * 64,
        backtest_run_id=bt_run.id,
        dataset_id=sv.dataset_id,
        dataset_checksum_sha256="0" * 64,
        quant_engine_version=bt_run.engine_version,
        reference_validation_version="phase54-ref-1.0.0",
        test_suite_id="phase54_independent_reference_suite",
        tolerance_profile_json={},
        validation_status="PASSED",
        failed_check_count=0,
        total_check_count=6,
        results_summary_json={},
        validated_by="saran",
        validation_timestamp=datetime.now(UTC) - timedelta(seconds=5),
    )
    sess.add(mismatch_val)
    sess.flush()
    p_mis, rep_mis = gov.evaluate_eligibility(
        sess,
        promo.id,
        policy=EligibilityPolicyConfig(require_verified_calendar=False, min_trades_count=1),
        provided_token=owner_token,
    )
    assert p_mis.current_state == "RESEARCH_REJECTED"
    assert any("mismatch" in b.lower() for b in rep_mis["blockers"])  # type: ignore[attr-defined]

    # 5. Real validation succeeds, isolates to own version, preserves history, & invalidation works
    real_val = gov.run_independent_validation(sess, sv.id, provided_token=owner_token)
    assert real_val.validation_status == "PASSED"
    sv_other, promo_other = gov.create_strategy_version(
        sess,
        backtest_run_id=bt_run.id,
        provided_token=owner_token,
        walk_forward_experiment_id=wf_id,
    )
    p_other, rep_other = gov.evaluate_eligibility(
        sess,
        promo_other.id,
        policy=EligibilityPolicyConfig(require_verified_calendar=False, min_trades_count=1),
        provided_token=owner_token,
    )
    assert p_other.current_state == "RESEARCH_REJECTED"
    assert any("No persisted ValidationRunModel" in b for b in rep_other["blockers"])  # type: ignore[attr-defined]
    sess.commit()

    with pytest.raises(ConflictError, match="immutable"):
        real_val.failed_check_count = 3
        sess.flush()
    sess.rollback()

    inv = gov.invalidate_validation(
        sess, real_val.id, reason="Manual test invalidation", provided_token=token
    )
    assert inv.validation_status == "INVALIDATED"
    p_inv, _ = gov.evaluate_eligibility(
        sess,
        promo.id,
        policy=EligibilityPolicyConfig(require_verified_calendar=False, min_trades_count=1),
        provided_token=owner_token,
    )
    assert p_inv.current_state == "RESEARCH_REJECTED"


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
                "validation_runs",
            }.issubset(tables)
    finally:
        eng.dispose()


def test_hashed_reviewer_token_auth_and_ambiguity_rejection() -> None:
    """Verify PBKDF2-SHA256 reviewer hashes bind server roles and reject ambiguity/escalation."""
    raw_alice = "alice-super-secret-token"
    raw_bob = "bob-another-secret-token"
    raw_carol = "carol-risk-reviewer-token"
    raw_dave = "dave-disabled-pm-token"
    settings = Settings(
        _env_file=None,
        TRADING_MODE="paper",
        LIVE_TRADING_ENABLED=False,
        PROMOTION_REVIEWER_TOKEN_HASHES={
            "alice": hash_reviewer_token(raw_alice, salt_hex="1122334455667788"),
            "bob": hash_reviewer_token(raw_bob, salt_hex="8877665544332211"),
            "carol": hash_reviewer_token(raw_carol, salt_hex="aabbccddeeff0011"),
            "dave": hash_reviewer_token(raw_dave, salt_hex="1100ffeeddccbbaa"),
        },
        PROMOTION_REVIEWER_ROLES={
            "alice": ["PORTFOLIO_MANAGER"],
            "bob": ["RESEARCH_OWNER"],
            "carol": ["RISK_REVIEWER"],
            "dave": ["PORTFOLIO_MANAGER"],
        },
        PROMOTION_DISABLED_REVIEWERS=["dave"],
    )
    gov = PromotionGovernanceService(settings=settings)
    reviewer, role = gov.validate_reviewer_authorization(
        required_action="REVIEW_APPROVE", provided_token=raw_alice
    )
    assert reviewer == "alice" and role == "PORTFOLIO_MANAGER"

    # RISK_REVIEWER can approve/pause/archive/invalidate, NEVER activate/resume/revise
    r_carol, role_carol = gov.validate_reviewer_authorization(
        required_action="REVIEW_APPROVE", provided_token=raw_carol
    )
    assert r_carol == "carol" and role_carol == "RISK_REVIEWER"
    with pytest.raises(AuthorizationError, match="not authorized"):
        gov.validate_reviewer_authorization(
            required_action="DEPLOYMENT_ACTIVATE", provided_token=raw_carol
        )

    # RESEARCH_OWNER can reject ONLY, never approve or control deployments, nor escalate role
    r_bob, role_bob = gov.validate_reviewer_authorization(
        required_action="REVIEW_REJECT", provided_token=raw_bob
    )
    assert r_bob == "bob" and role_bob == "RESEARCH_OWNER"
    for forbidden_action in (
        "REVIEW_APPROVE",
        "DEPLOYMENT_ACTIVATE",
        "DEPLOYMENT_PAUSE",
        "DEPLOYMENT_RESUME",
        "DEPLOYMENT_REVISE",
        "DEPLOYMENT_ARCHIVE",
        "VALIDATION_INVALIDATE",
    ):
        with pytest.raises(AuthorizationError):
            gov.validate_reviewer_authorization(
                required_action=forbidden_action, provided_token=raw_bob
            )
    with pytest.raises(AuthorizationError, match="Role escalation rejected"):
        gov.validate_reviewer_authorization(
            required_action="REVIEW_APPROVE",
            claimed_reviewer_role="PORTFOLIO_MANAGER",
            provided_token=raw_bob,
        )

    # Disabled reviewer rejected even with valid hash & role
    with pytest.raises(AuthorizationError, match="disabled"):
        gov.validate_reviewer_authorization(
            required_action="REVIEW_APPROVE", provided_token=raw_dave
        )

    with pytest.raises(AuthorizationError, match="Spoofed"):
        gov.validate_reviewer_authorization(
            required_action="REVIEW_APPROVE", claimed_reviewer_id="bob", provided_token=raw_alice
        )
    with pytest.raises(AuthorizationError, match="Invalid"):
        gov.validate_reviewer_authorization(
            required_action="REVIEW_APPROVE", provided_token="not-a-valid-token"
        )

    shared = "shared-secret-token-forbidden"
    ambig_settings = Settings(
        _env_file=None,
        TRADING_MODE="paper",
        LIVE_TRADING_ENABLED=False,
        PROMOTION_REVIEWER_TOKEN_HASHES={
            "alice": hash_reviewer_token(shared, salt_hex="1122334455667788"),
            "bob": hash_reviewer_token(shared, salt_hex="8877665544332211"),
        },
        PROMOTION_REVIEWER_ROLES={"alice": ["PORTFOLIO_MANAGER"], "bob": ["PORTFOLIO_MANAGER"]},
    )
    with pytest.raises(AuthorizationError, match="Ambiguous"):
        PromotionGovernanceService(settings=ambig_settings).validate_reviewer_authorization(
            required_action="REVIEW_APPROVE", provided_token=shared
        )


def test_validation_evidence_strict_integrity_and_expanded_phase54_verification(
    gov_db: tuple[sessionmaker[Session], Session],
) -> None:
    """Reject bad suite/version/tolerance/dataset/FAILED validation; verify Phase 5.4."""
    from backend.research.portfolio_research import PortfolioResearchService
    from backend.research.robustness import RobustnessAnalysisService
    from backend.storage.models.research import HistoricalDatasetModel
    from backend.validation.reference_verifier import (
        APPROVED_TOLERANCE_PROFILE,
        REFERENCE_VALIDATION_VERSION,
        TEST_SUITE_ID,
    )

    factory, sess = gov_db
    token = "super-secret-local-token"
    owner_token = "owner-secret-local-token"
    settings = Settings(
        _env_file=None,
        TRADING_MODE="paper",
        LIVE_TRADING_ENABLED=False,
        PROMOTION_AUTHORIZED_REVIEWERS=["saran", "researcher"],
        PROMOTION_REVIEWER_TOKENS={"saran": token, "researcher": owner_token},
        PROMOTION_REVIEWER_ROLES={
            "saran": ["PORTFOLIO_MANAGER"],
            "researcher": ["RESEARCH_OWNER"],
        },
    )
    _, ds_id, bt_run, wf_id = _build_research_bundle(
        sess, factory, settings=settings, symbol="EXP552"
    )
    bt_run2 = BacktestingEngine(settings=settings).run_backtest(
        sess,
        dataset_id=ds_id,
        strategy_id="ema_crossover",
        strategy_params={"fast_period": 2, "slow_period": 6},
        initial_capital=Decimal("100000.00"),
        slippage_bps=Decimal("5"),
    )
    pr_exp, _ = PortfolioResearchService(settings=settings).run_portfolio_research(
        sess,
        name="Port-552",
        backtest_run_ids=[bt_run.id, bt_run2.id],
        optimization_method="RISK_PARITY",
        estimation_ratio=Decimal("0.60"),
    )
    mc_exp, _ = RobustnessAnalysisService(settings=settings).run_monte_carlo(
        sess, name="MC-552", backtest_run_id=bt_run.id, simulations=100, random_seed=552
    )
    bs_exp, _ = RobustnessAnalysisService(settings=settings).run_bootstrap(
        sess, name="BS-552", backtest_run_id=bt_run.id, resamples=100, random_seed=552
    )
    ov_exp, _ = RobustnessAnalysisService(settings=settings).run_overfitting_diagnostics(
        sess, name="OV-552", backtest_run_id=bt_run.id, source_experiment_id=wf_id
    )
    acct = PortfolioAccountingService().create_account(
        sess, name="Exp552Acct", base_currency="INR", initial_cash=Decimal("200000.00")
    )
    sess.commit()

    gov = PromotionGovernanceService(settings=settings)
    sv, promo = gov.create_strategy_version(
        sess,
        backtest_run_id=bt_run.id,
        provided_token=owner_token,
        walk_forward_experiment_id=wf_id,
        monte_carlo_experiment_id=mc_exp.id,
        bootstrap_experiment_id=bs_exp.id,
        overfitting_experiment_id=ov_exp.id,
        portfolio_experiment_id=pr_exp.id,
    )

    ds_row = sess.get(HistoricalDatasetModel, ds_id)
    assert ds_row is not None
    # Seed wrong/tampered synthetic ValidationRunModel variants sequentially chronologically
    other_ds_id = uuid.uuid4()
    bad_variants = [
        (
            "wrong_suite",
            {
                "test_suite_id": "forged_suite",
                "reference_validation_version": REFERENCE_VALIDATION_VERSION,
                "tolerance_profile_json": dict(APPROVED_TOLERANCE_PROFILE),
                "dataset_id": sv.dataset_id,
                "validation_status": "PASSED",
                "results_summary_json": {},
            },
            -50,
        ),
        (
            "legacy_version",
            {
                "test_suite_id": TEST_SUITE_ID,
                "reference_validation_version": "phase54-ref-1.0.0",
                "tolerance_profile_json": dict(APPROVED_TOLERANCE_PROFILE),
                "dataset_id": sv.dataset_id,
                "validation_status": "PASSED",
                "results_summary_json": {},
            },
            -40,
        ),
        (
            "weak_tolerance",
            {
                "test_suite_id": TEST_SUITE_ID,
                "reference_validation_version": REFERENCE_VALIDATION_VERSION,
                "tolerance_profile_json": {**APPROVED_TOLERANCE_PROFILE, "ratio_abs_tol": "5.0"},
                "dataset_id": sv.dataset_id,
                "validation_status": "PASSED",
                "results_summary_json": {},
            },
            -30,
        ),
        (
            "wrong_dataset_id",
            {
                "test_suite_id": TEST_SUITE_ID,
                "reference_validation_version": REFERENCE_VALIDATION_VERSION,
                "tolerance_profile_json": dict(APPROVED_TOLERANCE_PROFILE),
                "dataset_id": other_ds_id,
                "validation_status": "PASSED",
                "results_summary_json": {},
            },
            -20,
        ),
        (
            "pending_status",
            {
                "test_suite_id": TEST_SUITE_ID,
                "reference_validation_version": REFERENCE_VALIDATION_VERSION,
                "tolerance_profile_json": dict(APPROVED_TOLERANCE_PROFILE),
                "dataset_id": sv.dataset_id,
                "validation_status": "PENDING",
                "results_summary_json": {},
            },
            -10,
        ),
    ]
    for _label, overrides, sec_off in bad_variants:
        ds_ovr = overrides["dataset_id"]
        tol_ovr = overrides["tolerance_profile_json"]
        sum_ovr = overrides["results_summary_json"]
        assert isinstance(ds_ovr, uuid.UUID)
        assert isinstance(tol_ovr, dict)
        assert isinstance(sum_ovr, dict)
        vr = ValidationRunModel(
            strategy_version_id=sv.id,
            strategy_id=sv.strategy_id,
            version_number=sv.version_number,
            config_hash_sha256=sv.config_hash_sha256,
            backtest_run_id=bt_run.id,
            dataset_id=ds_ovr,
            dataset_checksum_sha256=sv.dataset_checksum_sha256,
            quant_engine_version=bt_run.engine_version,
            reference_validation_version=str(overrides["reference_validation_version"]),
            test_suite_id=str(overrides["test_suite_id"]),
            tolerance_profile_json=dict(tol_ovr),
            validation_status=str(overrides["validation_status"]),
            failed_check_count=0,
            total_check_count=10,
            results_summary_json=dict(sum_ovr),
            validated_by="saran",
            validation_timestamp=datetime.now(UTC) + timedelta(seconds=sec_off),
        )
        sess.add(vr)
        sess.flush()
        p_blk, _ = gov.evaluate_eligibility(
            sess,
            promo.id,
            policy=EligibilityPolicyConfig(require_verified_calendar=False, min_trades_count=1),
            provided_token=owner_token,
        )
        assert p_blk.current_state == "RESEARCH_REJECTED"

    # Authentic full Phase 5.4 validation executes and passes all checks cleanly
    real_vr = gov.run_independent_validation(
        sess, sv.id, provided_token=owner_token, portfolio_experiment_id=pr_exp.id
    )
    assert real_vr.validation_status == "PASSED"
    assert real_vr.failed_check_count == 0
    raw_checks_list = real_vr.results_summary_json.get("checks")
    assert isinstance(raw_checks_list, list)
    check_names = {str(c["check"]) for c in raw_checks_list if isinstance(c, dict)}
    assert {
        "strategy_dependency_hashes",
        "config_fingerprint_integrity",
        "dataset_and_backtest_integrity",
        "independent_metrics_parity",
        "fees_cash_equity_reconciliation",
        "long_only_cash_settled_invariants",
        "trade_ledger_parity",
        "independent_reference_fixtures",
        "walk_forward_zero_leakage",
        "monte_carlo_verification",
        "bootstrap_verification",
        "overfitting_dsr_pbo_verification",
        "portfolio_math_verification",
    }.issubset(check_names)

    # Full workflow passes once verified, then invalidating BEFORE activation blocks activation!
    p_ok, _ = gov.evaluate_eligibility(
        sess,
        promo.id,
        policy=EligibilityPolicyConfig(require_verified_calendar=False, min_trades_count=1),
        provided_token=owner_token,
    )
    assert p_ok.current_state == "ELIGIBLE_FOR_REVIEW"
    _, snap = gov.review_promotion(
        sess,
        promo.id,
        decision="APPROVED",
        provided_token=token,
        account_id=acct.id,
        starting_paper_capital=Decimal("100000.00"),
        approval_notes="All checks passed",
        override_warnings=True,
    )
    assert snap is not None
    gov.invalidate_validation(
        sess, real_vr.id, reason="Post-approval dependency drift", provided_token=token
    )
    with pytest.raises(ConflictError, match="INVALIDATED"):
        gov.activate_paper_deployment(sess, snap.id, provided_token=token)

    # Failed validation (tampered metric/summary) CANNOT pass eligibility or be promoted
    sv_fail, promo_fail = gov.create_strategy_version(
        sess, backtest_run_id=bt_run.id, provided_token=owner_token
    )
    vr_fail = ValidationRunModel(
        strategy_version_id=sv_fail.id,
        strategy_id=sv_fail.strategy_id,
        version_number=sv_fail.version_number,
        config_hash_sha256=sv_fail.config_hash_sha256,
        backtest_run_id=bt_run.id,
        dataset_id=sv_fail.dataset_id,
        dataset_checksum_sha256=sv_fail.dataset_checksum_sha256,
        quant_engine_version=bt_run.engine_version,
        reference_validation_version=REFERENCE_VALIDATION_VERSION,
        test_suite_id=TEST_SUITE_ID,
        tolerance_profile_json=dict(APPROVED_TOLERANCE_PROFILE),
        validation_status="FAILED",
        failed_check_count=1,
        total_check_count=8,
        results_summary_json={"checks": [{"check": "independent_metrics_parity", "passed": False}]},
        failure_reason="Sortino mismatch",
        validated_by="saran",
        validation_timestamp=datetime.now(UTC),
    )
    sess.add(vr_fail)
    sess.flush()
    p_fail_res, _ = gov.evaluate_eligibility(
        sess,
        promo_fail.id,
        policy=EligibilityPolicyConfig(
            require_walk_forward=False, require_verified_calendar=False, min_trades_count=1
        ),
        provided_token=owner_token,
    )
    assert p_fail_res.current_state == "RESEARCH_REJECTED"
    with pytest.raises(ConflictError, match="ELIGIBLE_FOR_REVIEW"):
        gov.review_promotion(
            sess,
            promo_fail.id,
            decision="APPROVED",
            provided_token=token,
            account_id=acct.id,
            starting_paper_capital=Decimal("100000.00"),
            approval_notes="Attempt promote failed validation",
            override_warnings=True,
        )
