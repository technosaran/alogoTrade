"""Phase 5.5.4 adversarial security, integrity, revocation, kill-switch & DB trigger tests."""

from collections.abc import Generator
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
import json
import math
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient
import numpy as np
import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import DatabaseError
from sqlalchemy.orm import Session, sessionmaker

from backend.api.main import create_app
from backend.backtesting.engine import BacktestingEngine
from backend.core.config import Settings
from backend.core.domain import AssetClass, MarketRegion, OrderSide, OrderType, TimeInForce
from backend.core.exceptions import AuthorizationError, ConflictError
from backend.execution.fees import FeeScheduleService
from backend.execution.oms import OrderManagementService
from backend.execution.paper_engine import PaperTradingEngine
from backend.governance.eligibility import EligibilityPolicyConfig
from backend.governance.service import PromotionGovernanceService
from backend.market_data.calendars import MarketCalendarService
from backend.market_data.datasets import HistoricalDatasetService
from backend.market_data.ingestion import MarketDataIngestionService
from backend.market_data.instruments import InstrumentService
from backend.market_data.providers.csv_provider import CsvMarketDataProvider
from backend.portfolio.ledger import PortfolioAccountingService
from backend.risk.policies import RiskPolicyService
from backend.storage.base import Base
from backend.storage.models.governance import (
    PaperDeploymentSnapshotModel,
    PromotionAuditEventModel,
    StrategyPromotionModel,
    StrategyVersionModel,
)
from backend.storage.models.instruments import InstrumentModel
from backend.storage.models.market_data import OhlcvBarModel
from backend.storage.models.orders_and_audit import AuditEventModel, RiskPolicyModel
from backend.storage.models.paper_trading import PaperTradingSessionModel
from backend.storage.models.research import BacktestRunModel


@pytest.fixture()
def adv_db(
    tmp_path: Path,
) -> Generator[tuple[sessionmaker[Session], Session, object], None, None]:
    """Create isolated file-backed SQLite database for Phase 5.5.4 adversarial tests."""
    db_file = tmp_path / "phase5_5_4_adv.db"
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
        yield factory, sess, engine
    finally:
        sess.close()
        engine.dispose()


def _seed_clean_backtest(
    sess: Session,
    settings: Settings,
    *,
    symbol: str = "INFY_ADV",
) -> tuple[InstrumentModel, BacktestRunModel, OhlcvBarModel]:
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
    rng = np.random.default_rng(5540)
    lines = ["timestamp,open,high,low,close,volume"]
    cur = datetime(2026, 1, 2, tzinfo=UTC)
    px = 1500.0
    written = 0
    while written < 85:
        probe_utc = datetime.combine(cur.date(), time(10, 30), tzinfo=ist).astimezone(UTC)
        if cal_svc.evaluate_session(sess, "NSE_CASH", probe_utc).is_open:
            r = 0.0005 + (math.sin(written * 0.35) * 0.02) + float(rng.normal(0.0, 0.005))
            op = max(50.0, px)
            cl = max(50.0, round(op * (1.0 + r), 2))
            hi = round(max(op, cl) * 1.008, 2)
            lo = round(min(op, cl) * 0.992, 2)
            lines.append(f"{cur.date().isoformat()},{op:.2f},{hi:.2f},{lo:.2f},{cl:.2f},50000")
            px = cl
            written += 1
        cur += timedelta(days=1)

    ds_rep = HistoricalDatasetService().import_csv_dataset(
        sess,
        instrument_id=inst.id,
        timeframe="1d",
        csv_text="\n".join(lines),
        source="phase554_adv_fixture",
        license_note="Synthetic Phase 5.5.4 adversarial test fixture only.",
    )
    bt = BacktestingEngine(settings=settings).run_backtest(
        sess,
        dataset_id=ds_rep.dataset.id,
        strategy_id="sma_crossover",
        strategy_params={"fast_period": 2, "slow_period": 5},
        initial_capital=Decimal("100000.00"),
    )

    spec = InstrumentService().to_spec(inst)
    now_bar_ts = datetime.now(UTC).replace(second=0, microsecond=0) - timedelta(minutes=15)
    bar_csv = (
        "timestamp,open,high,low,close,volume\n"
        f"{now_bar_ts.isoformat()},1525.00,1540.00,1515.00,1532.00,25000\n"
    )
    batch = CsvMarketDataProvider().parse_csv_text(bar_csv, spec, timeframe="15m")
    MarketDataIngestionService().ingest_batch(sess, inst.id, batch)
    sess.flush()
    bar_model = (
        sess.execute(
            select(OhlcvBarModel)
            .where(OhlcvBarModel.instrument_id == inst.id, OhlcvBarModel.timeframe == "15m")
            .order_by(OhlcvBarModel.bar_timestamp.desc())
            .limit(1)
        )
        .scalars()
        .one()
    )
    sess.commit()
    return inst, bt, bar_model


def _make_settings(*, expired_pm: bool = False) -> tuple[Settings, str, str, str]:
    owner_tok = "p554-owner-secret-token"
    pm_tok = "p554-pm-secret-token"
    risk_tok = "p554-risk-secret-token"
    exp_map = (
        {"pm_alice": datetime.now(UTC) - timedelta(seconds=30)}
        if expired_pm
        else {"pm_alice": datetime.now(UTC) + timedelta(hours=1)}
    )
    settings = Settings(
        _env_file=None,
        TRADING_MODE="paper",
        LIVE_TRADING_ENABLED=False,
        DATABASE_URL="postgresql+psycopg://quant:secret@127.0.0.1:5432/quant_trading",
        PAPER_ALLOW_EOD_FILLS=True,
        PAPER_MAX_BAR_AGE_HOURS=72,
        PAPER_MAX_INTRADAY_BAR_AGE_MINUTES=120,
        PROMOTION_AUTHORIZED_REVIEWERS=["owner_bob", "pm_alice", "risk_carol"],
        PROMOTION_REVIEWER_TOKENS={
            "owner_bob": owner_tok,
            "pm_alice": pm_tok,
            "risk_carol": risk_tok,
        },
        PROMOTION_REVIEWER_ROLES={
            "owner_bob": ["RESEARCH_OWNER"],
            "pm_alice": ["PORTFOLIO_MANAGER"],
            "risk_carol": ["RISK_REVIEWER"],
        },
        PROMOTION_REVIEWER_TOKEN_EXPIRES_AT=exp_map,
    )
    return settings, owner_tok, pm_tok, risk_tok


def _prepare_eligible_version(
    sess: Session,
    gov: PromotionGovernanceService,
    *,
    bt: BacktestRunModel,
    owner_tok: str,
) -> tuple[StrategyVersionModel, StrategyPromotionModel]:
    sv, promo = gov.create_strategy_version(sess, backtest_run_id=bt.id, provided_token=owner_tok)
    vr = gov.run_independent_validation(sess, sv.id, provided_token=owner_tok)
    assert vr.validation_status == "PASSED"
    promo, _ = gov.evaluate_eligibility(
        sess,
        promo.id,
        policy=EligibilityPolicyConfig(
            require_walk_forward=False,
            require_verified_calendar=False,
            min_trades_count=1,
            min_sample_bars=50,
        ),
        provided_token=owner_tok,
    )
    assert promo.current_state == "ELIGIBLE_FOR_REVIEW"
    sess.flush()
    return sv, promo


def test_phase554_self_approval_expiry_and_idempotency_parity_blocked(
    adv_db: tuple[sessionmaker[Session], Session, object],
) -> None:
    """Block self-approval, expired tokens, spoofed actors, and mismatched idempotency replay."""
    _, sess, _ = adv_db
    settings, owner_tok, pm_tok, _ = _make_settings()
    _, bt, _ = _seed_clean_backtest(sess, settings, symbol="ADV_SELF")
    acct = PortfolioAccountingService().create_account(
        sess, name="AdvSelfAcct", base_currency="INR", initial_cash=Decimal("200000.00")
    )
    sess.commit()

    # Even a PORTFOLIO_MANAGER who created a version MUST NOT approve or revise it themselves
    gov = PromotionGovernanceService(settings=settings)
    sv_pm, promo_pm = gov.create_strategy_version(
        sess, backtest_run_id=bt.id, provided_token=pm_tok
    )
    assert sv_pm.created_by == "pm_alice"
    assert (
        gov.run_independent_validation(sess, sv_pm.id, provided_token=pm_tok).validation_status
        == "PASSED"
    )
    gov.evaluate_eligibility(
        sess,
        promo_pm.id,
        policy=EligibilityPolicyConfig(
            require_walk_forward=False,
            require_verified_calendar=False,
            min_trades_count=1,
            min_sample_bars=50,
        ),
        provided_token=pm_tok,
    )
    with pytest.raises(AuthorizationError, match="Self-approval forbidden"):
        gov.review_promotion(
            sess,
            promo_pm.id,
            decision="APPROVED",
            provided_token=pm_tok,
            account_id=acct.id,
            starting_paper_capital=Decimal("50000.00"),
            approval_notes="Self-approval test",
            override_warnings=True,
        )

    # Spoofed created_by/actor or missing token fails closed
    with pytest.raises(AuthorizationError):
        gov.create_strategy_version(sess, backtest_run_id=bt.id, created_by="pm_alice")
    with pytest.raises(AuthorizationError):
        gov.create_strategy_version(
            sess, backtest_run_id=bt.id, created_by="owner_bob", provided_token=pm_tok
        )

    # Submitter = owner_bob, independent reviewer = pm_alice
    _, promo2 = _prepare_eligible_version(sess, gov, bt=bt, owner_tok=owner_tok)

    # Idempotency replay with mismatched backtest_run_id on create_strategy_version -> ConflictError
    gov.create_strategy_version(
        sess, backtest_run_id=bt.id, provided_token=owner_tok, idempotency_key="sv-idem-1"
    )
    with pytest.raises(ConflictError):
        gov.create_strategy_version(
            sess, backtest_run_id=acct.id, provided_token=owner_tok, idempotency_key="sv-idem-1"
        )

    # Approve promo2 idempotently; mismatched replay parameters MUST raise ConflictError
    _, snap = gov.review_promotion(
        sess,
        promo2.id,
        decision="APPROVED",
        provided_token=pm_tok,
        account_id=acct.id,
        starting_paper_capital=Decimal("50000.00"),
        approval_notes="Independent approval with explicit notes",
        idempotency_key="rev-idem-1",
        override_warnings=True,
    )
    assert snap is not None
    with pytest.raises(ConflictError):
        gov.review_promotion(
            sess,
            promo2.id,
            decision="APPROVED",
            provided_token=pm_tok,
            account_id=acct.id,
            starting_paper_capital=Decimal("90000.00"),
            approval_notes="Independent approval with explicit notes",
            idempotency_key="rev-idem-1",
            override_warnings=True,
        )
    sess.commit()

    # Expired token fails closed cleanly
    exp_settings, _, exp_pm_tok, _ = _make_settings(expired_pm=True)
    gov_exp = PromotionGovernanceService(settings=exp_settings)
    with pytest.raises(AuthorizationError, match="expired"):
        gov_exp.activate_paper_deployment(sess, snap.id, provided_token=exp_pm_tok)


def test_phase554_revocation_runtime_divergence_kill_switch_and_recovery(
    adv_db: tuple[sessionmaker[Session], Session, object],
) -> None:
    """Verify revocation, snapshot divergence at bar execution, kill-switch & DB recovery."""
    factory, sess, _ = adv_db
    settings, owner_tok, pm_tok, risk_tok = _make_settings()
    inst, bt, bar_model = _seed_clean_backtest(sess, settings, symbol="ADV_RUNTIME")
    acct = PortfolioAccountingService().create_account(
        sess, name="AdvRuntimeAcct", base_currency="INR", initial_cash=Decimal("200000.00")
    )
    sess.commit()

    gov = PromotionGovernanceService(settings=settings)
    _, promo1 = _prepare_eligible_version(sess, gov, bt=bt, owner_tok=owner_tok)
    promo1, snap1 = gov.review_promotion(
        sess,
        promo1.id,
        decision="APPROVED",
        provided_token=pm_tok,
        account_id=acct.id,
        starting_paper_capital=Decimal("75000.00"),
        approval_notes="Approved for runtime test",
        override_warnings=True,
    )
    assert snap1 is not None

    # Activate deployment & execute 1 bar cleanly (reloading via new session simulates restart)
    snap1, paper_sess = gov.activate_paper_deployment(sess, snap1.id, provided_token=pm_tok)
    sess.commit()

    # Ingest a 1d bar matching the strategy's 1d session timeframe and within staleness window
    spec = InstrumentService().to_spec(inst)
    now_eod = datetime.now(UTC).replace(hour=10, minute=0, second=0, microsecond=0)
    bar_1d_csv = (
        "timestamp,open,high,low,close,volume\n"
        f"{now_eod.isoformat()},1525.00,1540.00,1515.00,1532.00,25000\n"
    )
    MarketDataIngestionService().ingest_batch(
        sess, inst.id, CsvMarketDataProvider().parse_csv_text(bar_1d_csv, spec, timeframe="1d")
    )
    sess.flush()
    bar_1d = (
        sess.execute(
            select(OhlcvBarModel)
            .where(OhlcvBarModel.instrument_id == inst.id, OhlcvBarModel.timeframe == "1d")
            .order_by(OhlcvBarModel.bar_timestamp.desc())
            .limit(1)
        )
        .scalars()
        .one()
    )
    sess.commit()
    assert bar_model.timeframe == "15m"

    sess2 = factory()
    try:
        res_bar = PaperTradingEngine(settings=settings).process_market_bar_event(
            sess2,
            paper_session_id=paper_sess.id,
            bar_id=bar_1d.id,
            as_of_utc=bar_1d.bar_timestamp + timedelta(minutes=1),
        )
        assert res_bar.idempotent_replay is False
        sess2.commit()

        # Idempotent bar replay after restart does NOT duplicate execution
        res_replay = PaperTradingEngine(settings=settings).process_market_bar_event(
            sess2,
            paper_session_id=paper_sess.id,
            bar_id=bar_1d.id,
            as_of_utc=bar_1d.bar_timestamp + timedelta(minutes=1),
        )
        assert res_replay.idempotent_replay is True

        # Divergence check: silently changing bound session strategy_params halts bar processing
        ps_row = sess2.get(PaperTradingSessionModel, paper_sess.id)
        assert ps_row is not None
        ps_row.strategy_params = {"fast_period": 99, "slow_period": 200}
        sess2.flush()
        with pytest.raises(ConflictError, match="diverged"):
            PaperTradingEngine(settings=settings).process_market_bar_event(
                sess2,
                paper_session_id=paper_sess.id,
                bar_id=bar_1d.id,
                as_of_utc=bar_1d.bar_timestamp + timedelta(minutes=1),
            )
        sess2.rollback()
    finally:
        sess2.close()

    # Pause deployment then explicitly revoke approval
    gov_pause = PromotionGovernanceService(settings=settings)
    gov_pause.pause_paper_deployment(
        sess, snap1.id, provided_token=pm_tok, reason="Scheduled governance pause"
    )
    revoked_promo = gov_pause.revoke_promotion(
        sess,
        promo1.id,
        reason="Post-review anomaly detected",
        provided_token=risk_tok,
    )
    sess.commit()
    assert revoked_promo.current_state == "PAPER_REJECTED"
    assert revoked_promo.approval_decision == "REVOKED"
    refreshed_snap1 = sess.get(PaperDeploymentSnapshotModel, snap1.id)
    assert refreshed_snap1 is not None and refreshed_snap1.deployment_status == "ARCHIVED"
    with pytest.raises(ConflictError):
        gov_pause.activate_paper_deployment(sess, snap1.id, provided_token=pm_tok)

    # Kill-switch blocks approvals, pre-trade risk, resume, and bar execution
    _, promo2 = _prepare_eligible_version(sess, gov_pause, bt=bt, owner_tok=owner_tok)
    promo2, snap2 = gov_pause.review_promotion(
        sess,
        promo2.id,
        decision="APPROVED",
        provided_token=pm_tok,
        account_id=acct.id,
        starting_paper_capital=Decimal("50000.00"),
        approval_notes="Approved before kill-switch activation",
        override_warnings=True,
    )
    assert snap2 is not None
    snap2, ps2 = gov_pause.activate_paper_deployment(sess, snap2.id, provided_token=pm_tok)
    sess.commit()

    policy = sess.execute(select(RiskPolicyModel).limit(1)).scalar_one()
    policy.kill_switch_enabled = True
    sess.commit()

    with pytest.raises(ConflictError, match="kill switch"):
        PaperTradingEngine(settings=settings).process_market_bar_event(
            sess,
            paper_session_id=ps2.id,
            bar_id=bar_1d.id,
            as_of_utc=bar_1d.bar_timestamp + timedelta(minutes=1),
        )
    gov_pause.pause_paper_deployment(
        sess, snap2.id, provided_token=pm_tok, reason="Pre-resume check"
    )
    with pytest.raises(ConflictError, match="kill switch"):
        gov_pause.resume_paper_deployment(sess, snap2.id, provided_token=pm_tok)

    oms_res = OrderManagementService(settings=settings).submit_order(
        sess,
        account_id=acct.id,
        instrument_id=bt.instrument_id,
        idempotency_key="ks-order-1",
        side=OrderSide.BUY,
        order_type=OrderType.MARKET,
        quantity=Decimal("1"),
        time_in_force=TimeInForce.DAY,
    )
    assert oms_res.risk_approved is False
    assert "kill switch" in (oms_res.order.rejection_reason or "").lower()

    _, promo3 = _prepare_eligible_version(sess, gov_pause, bt=bt, owner_tok=owner_tok)
    with pytest.raises(ConflictError, match="kill switch"):
        gov_pause.review_promotion(
            sess,
            promo3.id,
            decision="APPROVED",
            provided_token=pm_tok,
            account_id=acct.id,
            starting_paper_capital=Decimal("50000.00"),
            approval_notes="Blocked by kill switch",
            override_warnings=True,
        )


def test_phase554_db_triggers_and_api_no_secret_leak(
    adv_db: tuple[sessionmaker[Session], Session, object],
) -> None:
    """Verify DB triggers block mutation/delete/illegal jumps and tokens never leak."""
    factory, sess, engine = adv_db
    settings, owner_tok, pm_tok, risk_tok = _make_settings()
    _, bt, _ = _seed_clean_backtest(sess, settings, symbol="ADV_DB_API")
    acct = PortfolioAccountingService().create_account(
        sess, name="AdvApiAcct", base_currency="INR", initial_cash=Decimal("200000.00")
    )
    sess.commit()

    app = create_app(settings=settings)
    with TestClient(app) as client:
        app.state.db_manager.get_engine = lambda: engine
        app.state.db_manager.get_session_factory = lambda: factory

        # Unauthenticated version creation / validation / evaluation rejected with 403
        unauth_sv = client.post("/api/v1/governance/versions", json={"backtest_run_id": str(bt.id)})
        assert unauth_sv.status_code == 403

        # End-to-end HTTP flow using separate owner + PM tokens, then RISK_REVIEWER revocation
        r_sv = client.post(
            "/api/v1/governance/versions",
            json={"backtest_run_id": str(bt.id)},
            headers={"X-Reviewer-Token": owner_tok},
        )
        assert r_sv.status_code == 201, r_sv.text
        sv_id = r_sv.json()["data"]["version"]["id"]
        promo_id = r_sv.json()["data"]["promotion"]["id"]

        r_val = client.post(
            f"/api/v1/governance/versions/{sv_id}/validate",
            json={},
            headers={"X-Reviewer-Token": owner_tok},
        )
        assert r_val.status_code == 201, r_val.text
        r_eval = client.post(
            f"/api/v1/governance/promotions/{promo_id}/evaluate",
            json={
                "policy": {
                    "require_walk_forward": False,
                    "require_verified_calendar": False,
                    "min_sample_bars": 50,
                    "min_trades_count": 1,
                }
            },
            headers={"X-Reviewer-Token": owner_tok},
        )
        assert r_eval.status_code == 200, r_eval.text

        # Owner cannot self-approve over HTTP
        r_self = client.post(
            f"/api/v1/governance/promotions/{promo_id}/review",
            json={
                "decision": "APPROVED",
                "account_id": str(acct.id),
                "starting_paper_capital": "50000.00",
                "approval_notes": "HTTP self-approval attempt",
                "override_warnings": True,
            },
            headers={"X-Reviewer-Token": owner_tok},
        )
        assert r_self.status_code == 403

        # PM approves, then Risk Reviewer revokes via HTTP /revoke
        r_app = client.post(
            f"/api/v1/governance/promotions/{promo_id}/review",
            json={
                "decision": "APPROVED",
                "account_id": str(acct.id),
                "starting_paper_capital": "50000.00",
                "approval_notes": "HTTP independent approval",
                "override_warnings": True,
            },
            headers={"X-Reviewer-Token": pm_tok},
        )
        assert r_app.status_code == 200, r_app.text
        snap_id = r_app.json()["data"]["snapshot"]["id"]

        r_rev = client.post(
            f"/api/v1/governance/promotions/{promo_id}/revoke",
            json={"reason": "Risk committee emergency halt"},
            headers={"X-Reviewer-Token": risk_tok},
        )
        assert r_rev.status_code == 200, r_rev.text
        assert r_rev.json()["data"]["current_state"] == "PAPER_REJECTED"
        assert r_rev.json()["data"]["approval_decision"] == "REVOKED"

        r_act_after_rev = client.post(
            f"/api/v1/governance/deployments/{snap_id}/activate",
            json={},
            headers={"X-Reviewer-Token": pm_tok},
        )
        assert r_act_after_rev.status_code == 409

        # Toggle persistent kill switch via PUT /api/v1/risk/policy
        r_ks = client.put(
            "/api/v1/risk/policy",
            json={
                "max_order_notional": "100000",
                "max_position_pct": "0.50",
                "max_daily_loss": "10000",
                "max_open_orders": 20,
                "enforce_market_hours": False,
                "kill_switch_enabled": True,
            },
        )
        assert r_ks.status_code == 200 and r_ks.json()["data"]["kill_switch_enabled"] is True

        # Verify DB-level triggers prevent DELETE / tamper / illegal SQL state transitions
        with pytest.raises(DatabaseError):
            sess.execute(
                text("UPDATE strategy_versions SET strategy_id = 'tampered' WHERE id = :id"),
                {"id": sv_id.replace("-", "")},
            )
        sess.rollback()
        with pytest.raises(DatabaseError):
            sess.execute(text("DELETE FROM paper_deployment_snapshots"))
        sess.rollback()
        with pytest.raises(DatabaseError):
            sess.execute(
                text(
                    "UPDATE strategy_promotions SET current_state = 'PAPER_ACTIVE' WHERE id = :id"
                ),
                {"id": promo_id.replace("-", "")},
            )
        sess.rollback()

        # Verify none of the raw tokens leaked into audit records or HTTP responses
        audits = sess.execute(select(PromotionAuditEventModel)).scalars().all()
        sys_audits = sess.execute(select(AuditEventModel)).scalars().all()
        dump = json.dumps(
            [{"e": a.evidence_json, "m": a.reason} for a in audits]
            + [{"p": s.payload, "a": s.actor} for s in sys_audits],
            default=str,
        )
        for tok in (owner_tok, pm_tok, risk_tok):
            assert tok not in dump
            assert tok not in r_self.text
            assert tok not in r_rev.text


def test_phase554_1_metadata_triggers_audit_rollback_and_all_auth_endpoints(
    adv_db: tuple[sessionmaker[Session], Session, object],
) -> None:
    """Verify metadata triggers, revoked-restore lock, audit rollback, & full HTTP auth."""
    from contextlib import redirect_stdout
    from io import StringIO

    from alembic import command as alembic_cmd
    from alembic.config import Config as AlembicConfig

    factory, sess, engine = adv_db
    settings, owner_tok, pm_tok, _ = _make_settings()
    _, bt, _ = _seed_clean_backtest(sess, settings, symbol="ADV_5541")
    acct = PortfolioAccountingService().create_account(
        sess, name="Adv5541Acct", base_currency="INR", initial_cash=Decimal("200000.00")
    )
    sess.commit()

    gov = PromotionGovernanceService(settings=settings)
    _, promo = _prepare_eligible_version(sess, gov, bt=bt, owner_tok=owner_tok)
    promo, snap = gov.review_promotion(
        sess,
        promo.id,
        decision="APPROVED",
        provided_token=pm_tok,
        account_id=acct.id,
        starting_paper_capital=Decimal("40000.00"),
        approval_notes="Baseline approval for 554.1 SQLite trigger test",
        override_warnings=True,
    )
    assert snap is not None
    sess.commit()

    pid_hex = promo.id.hex
    for stmt_sql in (
        "UPDATE strategy_promotions SET reviewer_id = 'forged' WHERE id = :pid",
        "UPDATE strategy_promotions SET reviewer_role = 'RESEARCH_OWNER' WHERE id = :pid",
        "UPDATE strategy_promotions SET approval_decision = 'REJECTED' WHERE id = :pid",
        "UPDATE strategy_promotions SET approval_timestamp = '2026-01-01T00:00:00+00:00' "
        "WHERE id = :pid",
        "UPDATE strategy_promotions SET approval_notes = 'tampered' WHERE id = :pid",
        "UPDATE strategy_promotions SET rejection_reason = 'injected' WHERE id = :pid",
        "UPDATE strategy_promotions SET validation_evidence_json = '{}' WHERE id = :pid",
        "UPDATE strategy_promotions SET approved_risk_config_json = '{}' WHERE id = :pid",
    ):
        with pytest.raises(DatabaseError):
            sess.execute(text(stmt_sql), {"pid": pid_hex})
        sess.rollback()

    # Revoke, archive, and verify restoration / history edits / re-evaluation stay blocked
    gov.revoke_promotion(sess, promo.id, reason="Revoke 5541", provided_token=pm_tok)
    gov.archive_paper_deployment(sess, promo.id, provided_token=pm_tok, reason="Archive revoked")
    sess.commit()

    with pytest.raises(ConflictError):
        gov.evaluate_eligibility(
            sess,
            promo.id,
            policy=EligibilityPolicyConfig(
                require_walk_forward=False,
                require_verified_calendar=False,
                min_sample_bars=50,
                min_trades_count=1,
            ),
            provided_token=owner_tok,
        )
    sess.rollback()

    with pytest.raises(DatabaseError):
        sess.execute(
            text(
                "UPDATE strategy_promotions SET current_state = 'APPROVED_FOR_PAPER', "
                "approval_decision = 'APPROVED' WHERE id = :pid"
            ),
            {"pid": pid_hex},
        )
    sess.rollback()

    # Audit insertion failure rolls back promotion state & snapshot cleanly
    _, promo_rb = _prepare_eligible_version(sess, gov, bt=bt, owner_tok=owner_tok)
    sess.commit()
    rb_id = promo_rb.id

    from unittest.mock import patch

    with (
        patch.object(
            gov._audit,
            "record",
            side_effect=RuntimeError("Simulated audit write failure"),
        ),
        pytest.raises(RuntimeError),
    ):
        gov.review_promotion(
            sess,
            rb_id,
            decision="APPROVED",
            provided_token=pm_tok,
            account_id=acct.id,
            starting_paper_capital=Decimal("30000.00"),
            approval_notes="Should rollback",
            override_warnings=True,
        )
    sess.rollback()
    reloaded = sess.get(StrategyPromotionModel, rb_id)
    assert reloaded is not None and reloaded.current_state == "ELIGIBLE_FOR_REVIEW"
    assert (
        sess.execute(
            select(PaperDeploymentSnapshotModel).where(
                PaperDeploymentSnapshotModel.promotion_id == rb_id
            )
        ).scalar_one_or_none()
        is None
    )

    # Every state-changing governance endpoint rejects missing X-Reviewer-Token with 403
    app = create_app(settings=settings)
    with TestClient(app) as client:
        app.state.db_manager.get_engine = lambda: engine
        app.state.db_manager.get_session_factory = lambda: factory
        dummy_id = str(rb_id)
        for path, payload in (
            ("/api/v1/governance/versions", {"backtest_run_id": str(bt.id)}),
            (f"/api/v1/governance/promotions/{dummy_id}/evaluate", {}),
            (
                f"/api/v1/governance/promotions/{dummy_id}/review",
                {"decision": "REJECTED", "rejection_reason": "no auth"},
            ),
            (f"/api/v1/governance/versions/{dummy_id}/validate", {}),
            (f"/api/v1/governance/validations/{dummy_id}/invalidate", {"reason": "no auth"}),
            (f"/api/v1/governance/promotions/{dummy_id}/revoke", {"reason": "no auth"}),
            (f"/api/v1/governance/promotions/{dummy_id}/archive", {"reason": "no auth"}),
            (f"/api/v1/governance/deployments/{dummy_id}/activate", {}),
            (f"/api/v1/governance/deployments/{dummy_id}/pause", {"reason": "no auth"}),
            (f"/api/v1/governance/deployments/{dummy_id}/resume", {"reason": "no auth"}),
            (
                f"/api/v1/governance/deployments/{dummy_id}/revise",
                {"starting_paper_capital": "10000.00", "reason": "no auth"},
            ),
        ):
            assert client.post(path, json=payload).status_code == 403, f"Unauthenticated {path}"

    # Verify offline Alembic upgrade & downgrade SQL includes Phase 5.5.4.1 PG triggers
    sql_buf = StringIO()
    cfg = AlembicConfig("alembic.ini", stdout=sql_buf)
    cfg.set_main_option(
        "sqlalchemy.url",
        "postgresql+psycopg://quant_user:placeholder@127.0.0.1:5432/quant_trading",
    )
    with redirect_stdout(sql_buf):
        alembic_cmd.upgrade(
            cfg, "0014_phase55_4_db_hardening:0015_phase55_4_1_meta_guard", sql=True
        )
    up_sql = sql_buf.getvalue()
    assert "trg_strategy_promotions_commit_coherence" in up_sql
    assert "verify_strategy_promotion_commit_coherence" in up_sql
    assert "guard_promotion_audit_event_insert" in up_sql
    assert "grant_quant_runtime_privileges" in up_sql

    down_buf = StringIO()
    cfg_down = AlembicConfig("alembic.ini", stdout=down_buf)
    cfg_down.set_main_option(
        "sqlalchemy.url",
        "postgresql+psycopg://quant_user:placeholder@127.0.0.1:5432/quant_trading",
    )
    with redirect_stdout(down_buf):
        alembic_cmd.downgrade(
            cfg_down, "0015_phase55_4_1_meta_guard:0014_phase55_4_db_hardening", sql=True
        )
    assert (
        "DROP FUNCTION IF EXISTS verify_strategy_promotion_commit_coherence()"
        in down_buf.getvalue()
    )

    # Verify least-privilege role helpers and check_db.py --require-least-privilege gate
    import scripts.check_db as check_db_script
    from scripts.provision_app_role import validate_role_name

    from backend.storage.database import DatabasePrivilegeStatus

    assert validate_role_name("quant_app") == "quant_app"
    for bad_role in ("postgres", "public", "Bad-Role", "a", "quant_app; DROP TABLE x"):
        with pytest.raises(ValueError):
            validate_role_name(bad_role)

    with (
        patch.object(check_db_script, "get_settings", return_value=settings),
        patch.object(check_db_script, "check_database_connection", return_value=True),
        patch.object(
            check_db_script,
            "check_database_privileges",
            return_value=DatabasePrivilegeStatus(
                current_user="quant_user",
                is_superuser=True,
                owns_governance_tables=True,
                governance_table_exists=True,
                least_privilege_compliant=False,
            ),
        ),
    ):
        assert check_db_script.main(["--require-least-privilege"]) == 1
        assert check_db_script.main([]) == 0

    with (
        patch.object(check_db_script, "get_settings", return_value=settings),
        patch.object(check_db_script, "check_database_connection", return_value=True),
        patch.object(
            check_db_script,
            "check_database_privileges",
            return_value=DatabasePrivilegeStatus(
                current_user="quant_app",
                is_superuser=False,
                owns_governance_tables=False,
                governance_table_exists=True,
                least_privilege_compliant=True,
            ),
        ),
    ):
        assert check_db_script.main(["--require-least-privilege"]) == 0
