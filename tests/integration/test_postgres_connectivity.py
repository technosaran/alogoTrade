"""Integration tests for PostgreSQL connectivity, Alembic migrations, and locking."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from urllib.parse import urlparse
import uuid
from zoneinfo import ZoneInfo

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, InternalError, ProgrammingError

from backend.core.config import Settings
from backend.core.domain import AssetClass, MarketRegion, OrderSide, OrderStatus, OrderType
from backend.execution.fees import FeeScheduleService
from backend.execution.oms import OrderManagementService
from backend.execution.paper_engine import PaperTradingEngine
from backend.execution.reconciliation import ExecutionReconciliationService
from backend.market_data.calendars import MarketCalendarService
from backend.market_data.ingestion import MarketDataIngestionService
from backend.market_data.instruments import InstrumentService
from backend.market_data.providers.csv_provider import CsvMarketDataProvider
from backend.monitoring.audit import AuditService
from backend.portfolio.ledger import PortfolioAccountingService
from backend.research.job_runner import (
    create_or_get_pending_experiment,
    recover_abandoned_experiments,
    request_experiment_cancellation,
)
from backend.risk.policies import RiskPolicyService
from backend.storage.database import DatabaseManager, check_database_connection
import tests.integration.db_safety as db_safety
from tests.integration.db_safety import (
    UnsafeTestDatabaseError,
    isolated_test_database,
    resolve_safe_test_database_url,
)


def test_alembic_offline_sql_generation() -> None:
    """Alembic offline upgrade & 0019/0018/0017/0016 downgrade SQL runs without an active DB."""
    alembic_cfg = Config("alembic.ini")
    alembic_cfg.set_main_option(
        "sqlalchemy.url",
        "postgresql+psycopg://quant_user:placeholder@127.0.0.1:5432/quant_trading",
    )
    command.heads(alembic_cfg)
    scripts = ScriptDirectory.from_config(alembic_cfg)
    oversized = [rev.revision for rev in scripts.walk_revisions() if len(rev.revision) > 32]
    assert not oversized, f"Alembic revision IDs exceed varchar(32): {oversized}"
    command.upgrade(
        alembic_cfg,
        "0023_phase11_paper_lifecycle:0024_phase12_global_markets",
        sql=True,
    )
    command.downgrade(
        alembic_cfg,
        "0024_phase12_global_markets:0023_phase11_paper_lifecycle",
        sql=True,
    )
    command.upgrade(
        alembic_cfg,
        "0022_phase10_portfolio:0023_phase11_paper_lifecycle",
        sql=True,
    )
    command.downgrade(
        alembic_cfg,
        "0023_phase11_paper_lifecycle:0022_phase10_portfolio",
        sql=True,
    )
    command.upgrade(
        alembic_cfg,
        "0021_phase9_portfolio_risk:0022_phase10_portfolio",
        sql=True,
    )
    command.downgrade(
        alembic_cfg,
        "0022_phase10_portfolio:0021_phase9_portfolio_risk",
        sql=True,
    )
    command.upgrade(
        alembic_cfg,
        "0020_phase8_rights_accounting:0021_phase9_portfolio_risk",
        sql=True,
    )
    command.downgrade(
        alembic_cfg,
        "0021_phase9_portfolio_risk:0020_phase8_rights_accounting",
        sql=True,
    )
    command.upgrade(
        alembic_cfg,
        "0019_phase8_ca_remediation:0020_phase8_rights_accounting",
        sql=True,
    )
    command.downgrade(
        alembic_cfg,
        "0020_phase8_rights_accounting:0019_phase8_ca_remediation",
        sql=True,
    )
    command.upgrade(
        alembic_cfg,
        "0018_phase8_market_data_infra:0019_phase8_ca_remediation",
        sql=True,
    )
    command.downgrade(
        alembic_cfg,
        "0019_phase8_ca_remediation:0018_phase8_market_data_infra",
        sql=True,
    )
    command.upgrade(
        alembic_cfg,
        "0017_phase7_research_engine:0018_phase8_market_data_infra",
        sql=True,
    )
    command.downgrade(
        alembic_cfg,
        "0018_phase8_market_data_infra:0017_phase7_research_engine",
        sql=True,
    )
    command.upgrade(
        alembic_cfg,
        "0016_phase55_5_complete_audit:0017_phase7_research_engine",
        sql=True,
    )
    command.downgrade(
        alembic_cfg,
        "0017_phase7_research_engine:0016_phase55_5_complete_audit",
        sql=True,
    )
    command.downgrade(
        alembic_cfg,
        "0016_phase55_5_complete_audit:0015_phase55_4_1_meta_guard",
        sql=True,
    )


def test_live_postgresql_connectivity() -> None:
    """Verify PostgreSQL UTC, migrations, triggers, constraints, locking, and backup/restore."""
    base_url = resolve_safe_test_database_url()
    if not base_url:
        pytest.skip("PostgreSQL integration check skipped: TEST_DATABASE_URL not set.")

    with isolated_test_database(base_url) as iso_db:
        _run_live_postgresql_suite(iso_db.url)


def _run_live_postgresql_suite(db_url: str) -> None:
    """Execute destructive migration & integration suite strictly on an isolated test DB."""
    settings = Settings(
        _env_file=None,
        DATABASE_URL=db_url,
        TRADING_MODE="paper",
        LIVE_TRADING_ENABLED=False,
        PROMOTION_REVIEWER_TOKENS={
            "pg-pm": "pg-local-secret-token",
            "pg-research": "pg-research-secret-token",
        },
        PROMOTION_REVIEWER_ROLES={
            "pg-pm": ["PORTFOLIO_MANAGER"],
            "pg-research": ["RESEARCH_OWNER"],
        },
    )
    assert check_database_connection(settings) is True, (
        "Configured PostgreSQL instance is unreachable."
    )

    alembic_cfg = Config("alembic.ini")
    alembic_cfg.set_main_option("sqlalchemy.url", db_url)
    command.upgrade(alembic_cfg, "head")
    command.downgrade(alembic_cfg, "0015_phase55_4_1_meta_guard")
    command.upgrade(alembic_cfg, "head")
    command.downgrade(alembic_cfg, "base")
    command.upgrade(alembic_cfg, "head")

    manager = DatabaseManager(settings)
    try:
        with manager.get_engine().connect() as connection:
            tz = connection.execute(text("SHOW TIMEZONE")).scalar_one()
        assert str(tz).upper() == "UTC"

        with manager.get_session_factory()() as session:
            MarketCalendarService().seed_defaults(session)
            FeeScheduleService().seed_defaults(session)
            policy = RiskPolicyService().seed_default_policy(session)
            policy.enforce_market_hours = False
            inst_svc = InstrumentService()
            sym = f"PG{uuid.uuid4().hex[:6].upper()}"
            inst = inst_svc.register_instrument(
                session,
                symbol=sym,
                exchange="NSE",
                region=MarketRegion.INDIA,
                asset_class=AssetClass.EQUITY,
                currency="INR",
                tick_size=Decimal("0.05"),
                lot_size=Decimal("1"),
                calendar_code="NSE_CASH",
            )
            now_ist = datetime.now(ZoneInfo("Asia/Kolkata"))
            midnight_ist = now_ist.replace(hour=0, minute=0, second=0, microsecond=0)
            bar_utc = max(now_ist - timedelta(minutes=5), midnight_ist).astimezone(UTC)
            now_str = bar_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
            batch = CsvMarketDataProvider().parse_csv_text(
                f"timestamp,open,high,low,close,volume\n{now_str},100,105,99,102,50000\n",
                inst_svc.to_spec(inst),
                timeframe="1m",
            )
            ingestion = MarketDataIngestionService(inst_svc)
            first = ingestion.ingest_batch(session, inst.id, batch)
            second = ingestion.ingest_batch(session, inst.id, batch)
            assert first.bars_inserted == 1
            assert second.bars_skipped == 1

            ledger = PortfolioAccountingService(ingestion)
            acct = ledger.create_account(
                session,
                name=f"pg-acct-{uuid.uuid4().hex[:8]}",
                base_currency="INR",
                initial_cash=Decimal("100000"),
            )
            oms = OrderManagementService(settings=settings)
            res = oms.submit_order(
                session,
                account_id=acct.id,
                instrument_id=inst.id,
                idempotency_key=f"pg-order-{uuid.uuid4().hex[:8]}",
                side=OrderSide.BUY,
                order_type=OrderType.MARKET,
                quantity=Decimal("10"),
            )
            assert res.order.status == OrderStatus.FILLED.value
            assert ledger.verify_trial_balance(session, acct.id).is_balanced is True
            acct_id = acct.id
            inst_id = inst.id
            session.commit()

        # Verify PostgreSQL triggers block raw SQL UPDATE/DELETE on posted ledger tables
        with manager.get_engine().connect() as conn:
            with pytest.raises((IntegrityError, InternalError, ProgrammingError)):
                conn.execute(text("UPDATE journal_entries SET memo = 'tampered'"))
                conn.commit()
            conn.rollback()

            with pytest.raises((IntegrityError, InternalError, ProgrammingError)):
                conn.execute(text("DELETE FROM ledger_postings"))
                conn.commit()
            conn.rollback()

            # Verify PostgreSQL CHECK constraint blocks invalid calendar verification_status
            with pytest.raises(IntegrityError):
                conn.execute(
                    text(
                        "UPDATE trading_calendars SET verification_status = 'INVALID' "
                        "WHERE code = 'NSE_CASH'"
                    )
                )
                conn.commit()
            conn.rollback()

            # Verify PostgreSQL CHECK constraint blocks inverted coverage date ranges
            with pytest.raises(IntegrityError):
                conn.execute(
                    text(
                        "UPDATE trading_calendars "
                        "SET coverage_start_date = '2027-12-31', coverage_end_date = '2027-01-01' "
                        "WHERE code = 'NSE_CASH'"
                    )
                )
                conn.commit()
            conn.rollback()

            # Verify PostgreSQL trigger blocks UPDATE/DELETE on calendar_verification_history
            with pytest.raises((IntegrityError, InternalError, ProgrammingError)):
                conn.execute(text("UPDATE calendar_verification_history SET reason = 'tampered'"))
                conn.commit()
            conn.rollback()

            with pytest.raises((IntegrityError, InternalError, ProgrammingError)):
                conn.execute(text("DELETE FROM calendar_verification_history"))
                conn.commit()
            conn.rollback()

            with pytest.raises(IntegrityError):
                conn.execute(
                    text(
                        "UPDATE risk_policies SET daily_loss_scope = 'EXCHANGE' "
                        "WHERE is_active = true"
                    )
                )
                conn.commit()
            conn.rollback()

        # Incremental migration 0003 -> 0002 -> 0001 -> head preserves existing account/ledger data
        command.downgrade(alembic_cfg, "0001_phase1_core_engine")
        command.upgrade(alembic_cfg, "head")
        with manager.get_session_factory()() as verify_session:
            preserved = PortfolioAccountingService().verify_trial_balance(verify_session, acct_id)
            assert preserved.is_balanced is True

        # Verify real PostgreSQL SELECT ... FOR UPDATE row locking across concurrent BUY orders
        with manager.get_session_factory()() as prep_session:
            RiskPolicyService().update_active_policy(
                prep_session,
                max_order_notional=Decimal("50000"),
                max_position_pct=Decimal("1.0"),
                max_daily_loss=Decimal("25000"),
                max_open_orders=20,
                enforce_market_hours=False,
            )
            race_acct = PortfolioAccountingService().create_account(
                prep_session,
                name=f"pg-race-{uuid.uuid4().hex[:8]}",
                base_currency="INR",
                initial_cash=Decimal("1000"),
                reporting_timezone="Asia/Kolkata",
            )
            assert race_acct.reporting_timezone == "Asia/Kolkata"
            race_acct_id = race_acct.id
            prep_session.commit()

        def submit_pg_worker(idx: int) -> str:
            with manager.get_session_factory()() as worker_session:
                worker_oms = OrderManagementService(settings=settings)
                outcome = worker_oms.submit_order(
                    worker_session,
                    account_id=race_acct_id,
                    instrument_id=inst_id,
                    idempotency_key=f"pg-race-{race_acct_id}-{idx}",
                    side=OrderSide.BUY,
                    order_type=OrderType.MARKET,
                    quantity=Decimal("4"),
                )
                worker_session.commit()
                return outcome.order.status

        with ThreadPoolExecutor(max_workers=4) as pool:
            race_statuses = list(pool.map(submit_pg_worker, range(4)))
        # 1000 INR / ~409 INR per 4-share BUY -> at most 2 filled, 2 risk rejected!
        assert race_statuses.count(OrderStatus.FILLED.value) == 2
        assert race_statuses.count(OrderStatus.RISK_REJECTED.value) == 2

        # Phase 2 PostgreSQL verification: dataset import, backtest, reproduce, and immutability
        from backend.backtesting.engine import BacktestingEngine
        from backend.market_data.datasets import HistoricalDatasetService

        with manager.get_session_factory()() as p2_session:
            p2_csv = "\n".join(
                [
                    "timestamp,open,high,low,close,volume",
                    "2026-01-02,100,102,99,100,10000",
                    "2026-01-05,99,100,97,98,10000",
                    "2026-01-06,97,98,95,96,10000",
                    "2026-01-07,96,97,94,95,10000",
                    "2026-01-08,95,112,94,110,10000",
                    "2026-01-09,112,122,111,120,10000",
                    "2026-01-12,120,121,117,118,10000",
                    "2026-01-13,115,116,79,80,10000",
                    "2026-01-14,82,85,80,83,10000",
                ]
            )
            ds_res = HistoricalDatasetService().import_csv_dataset(
                p2_session, instrument_id=inst_id, timeframe="1d", csv_text=p2_csv
            )
            bt_engine = BacktestingEngine(settings=settings)
            bt_run = bt_engine.run_backtest(
                p2_session,
                dataset_id=ds_res.dataset.id,
                strategy_id="sma_crossover",
                strategy_params={"fast_period": 2, "slow_period": 4},
                initial_capital=Decimal("50000"),
                slippage_bps=Decimal("5"),
                max_participation_rate=Decimal("0.20"),
            )
            p2_session.commit()
            bt_repro = bt_engine.reproduce_backtest(p2_session, bt_run.id)
            assert bt_repro.final_equity == bt_run.final_equity
            p2_session.commit()

        # Concurrent PostgreSQL dataset imports (distinct CSVs -> unique v2/v3 without collision)
        def import_pg_worker(offset: int) -> int:
            with manager.get_session_factory()() as w_sess:
                worker_csv = "\n".join(
                    [
                        "timestamp,open,high,low,close,volume",
                        f"2026-01-02,{100 + offset},103,99,{101 + offset},10000",
                        f"2026-01-05,{101 + offset},104,100,{102 + offset},10000",
                    ]
                )
                res = HistoricalDatasetService().import_csv_dataset(
                    w_sess, instrument_id=inst_id, timeframe="1d", csv_text=worker_csv
                )
                w_sess.commit()
                return res.dataset.version

        with ThreadPoolExecutor(max_workers=2) as pool:
            pg_versions = sorted(pool.map(import_pg_worker, [1, 2]))
        assert pg_versions == [2, 3]

        # Concurrent PostgreSQL backtests on the same dataset
        def backtest_pg_worker(fast_p: int) -> Decimal:
            with manager.get_session_factory()() as b_sess:
                run = BacktestingEngine(settings=settings).run_backtest(
                    b_sess,
                    dataset_id=ds_res.dataset.id,
                    strategy_id="sma_crossover",
                    strategy_params={"fast_period": fast_p, "slow_period": 4},
                    initial_capital=Decimal("50000"),
                )
                b_sess.commit()
                return run.final_equity

        with ThreadPoolExecutor(max_workers=2) as pool:
            bt_equities = list(pool.map(backtest_pg_worker, [2, 3]))
        assert len(bt_equities) == 2

        with manager.get_engine().connect() as conn2:
            with pytest.raises((IntegrityError, InternalError, ProgrammingError)):
                conn2.execute(text("UPDATE backtest_runs SET status = 'FAILED'"))
                conn2.commit()
            conn2.rollback()
            with pytest.raises(IntegrityError):
                conn2.execute(text("UPDATE historical_datasets SET status = 'BAD'"))
                conn2.commit()
            conn2.rollback()
            with pytest.raises(IntegrityError):
                conn2.execute(
                    text("UPDATE backtest_runs SET gap_policy = 'BAD_POLICY' WHERE id IS NOT NULL")
                )
                conn2.commit()
            conn2.rollback()

            # Phase 5.5 + 5.5.1 PostgreSQL verification: validation, audit immutability, & race lock
            import threading as _gov_th

            from backend.core.exceptions import AuthorizationError as _GovAuthError
            from backend.core.exceptions import ConflictError as _GovConflict
            from backend.governance.eligibility import EligibilityPolicyConfig
            from backend.governance.service import PromotionGovernanceService

            with manager.get_session_factory()() as pg_gov_sess:
                gov_svc = PromotionGovernanceService(settings=settings)
                pg_sv, pg_promo = gov_svc.create_strategy_version(
                    pg_gov_sess,
                    backtest_run_id=bt_run.id,
                    provided_token="pg-research-secret-token",
                )
                pg_val = gov_svc.run_independent_validation(
                    pg_gov_sess,
                    pg_sv.id,
                    provided_token="pg-research-secret-token",
                )
                assert pg_val.validation_status == "PASSED"
                assert pg_val.validated_by == "system:independent_verifier"
                val_ctx = (pg_val.results_summary_json or {}).get("execution_context")
                assert isinstance(val_ctx, dict)
                assert val_ctx.get("trigger_authenticated") is True
                assert val_ctx.get("authenticated_trigger_identity") == "pg-research"
                pg_sv_unlinked, pg_promo_unlinked = gov_svc.create_strategy_version(
                    pg_gov_sess,
                    backtest_run_id=bt_run.id,
                    provided_token="pg-research-secret-token",
                )
                assert pg_promo_unlinked.current_state == "DRAFT"
                assert pg_promo_unlinked.eligibility_status == "NOT_EVALUATED"
                assert (
                    gov_svc.run_independent_validation(
                        pg_gov_sess,
                        pg_sv_unlinked.id,
                        provided_token="pg-research-secret-token",
                    ).validation_status
                    == "PASSED"
                )
                pg_promo_blocked, pg_blocked_rep = gov_svc.evaluate_eligibility(
                    pg_gov_sess,
                    pg_promo_unlinked.id,
                    policy=EligibilityPolicyConfig(
                        require_walk_forward=False,
                        require_verified_calendar=False,
                        require_portfolio_research=True,
                        max_drawdown_pct=None,
                        max_annualized_volatility_pct=None,
                        min_sample_bars=5,
                        min_trades_count=0,
                    ),
                    provided_token="pg-research-secret-token",
                )
                assert pg_promo_blocked.current_state == "RESEARCH_REJECTED"
                assert pg_promo_blocked.eligibility_status == "BLOCKED"
                blocked_list = pg_blocked_rep.get("blockers", [])
                assert isinstance(blocked_list, list)
                assert any("portfolio" in str(b).lower() for b in blocked_list)
                with pytest.raises(_GovConflict):
                    gov_svc.review_promotion(
                        pg_gov_sess,
                        pg_promo_blocked.id,
                        decision="APPROVED",
                        reviewer_role="PORTFOLIO_MANAGER",
                        provided_token="pg-local-secret-token",
                        account_id=acct_id,
                        starting_paper_capital=Decimal("50000.00"),
                    )
                pg_promo_eval, pg_rep = gov_svc.evaluate_eligibility(
                    pg_gov_sess,
                    pg_promo.id,
                    policy=EligibilityPolicyConfig(
                        require_walk_forward=False,
                        require_verified_calendar=False,
                        max_drawdown_pct=None,
                        max_annualized_volatility_pct=None,
                        min_sample_bars=5,
                        min_trades_count=0,
                    ),
                    provided_token="pg-research-secret-token",
                )
                assert pg_promo_eval.current_state == "ELIGIBLE_FOR_REVIEW", pg_rep.get("blockers")
                assert pg_promo_eval.eligibility_status in {"ELIGIBLE", "REVIEW_REQUIRED"}

                # Prepare a second competing StrategyVersion targeting same strategy/account/inst
                pg_sv_race, pg_promo_race = gov_svc.create_strategy_version(
                    pg_gov_sess,
                    backtest_run_id=bt_run.id,
                    provided_token="pg-research-secret-token",
                )
                assert (
                    gov_svc.run_independent_validation(
                        pg_gov_sess,
                        pg_sv_race.id,
                        provided_token="pg-research-secret-token",
                    ).validation_status
                    == "PASSED"
                )
                pg_promo_race_eval, _ = gov_svc.evaluate_eligibility(
                    pg_gov_sess,
                    pg_promo_race.id,
                    policy=EligibilityPolicyConfig(
                        require_walk_forward=False,
                        require_verified_calendar=False,
                        max_drawdown_pct=None,
                        max_annualized_volatility_pct=None,
                        min_sample_bars=5,
                        min_trades_count=0,
                    ),
                    provided_token="pg-research-secret-token",
                )
                assert pg_promo_race_eval.current_state == "ELIGIBLE_FOR_REVIEW"
                pg_gov_sess.commit()
                p1_id, p2_id = pg_promo.id, pg_promo_race.id

            gov_barrier = _gov_th.Barrier(2)

            def _race_approve(pid: uuid.UUID) -> tuple[str, str | None]:
                gov_barrier.wait(timeout=10.0)
                with manager.get_session_factory()() as race_sess:
                    try:
                        _, snap = PromotionGovernanceService(settings=settings).review_promotion(
                            race_sess,
                            pid,
                            decision="APPROVED",
                            reviewer_role="PORTFOLIO_MANAGER",
                            provided_token="pg-local-secret-token",
                            account_id=acct_id,
                            starting_paper_capital=Decimal("50000.00"),
                            approval_notes="Concurrent PG governance race.",
                            override_warnings=True,
                        )
                        race_sess.commit()
                        return "APPROVED", str(snap.id) if snap else None
                    except _GovConflict:
                        race_sess.rollback()
                        return "CONFLICT", None

            with ThreadPoolExecutor(max_workers=2) as pool:
                gov_race_res = list(pool.map(_race_approve, [p1_id, p2_id]))
            approved_snaps = [sid for st, sid in gov_race_res if st == "APPROVED" and sid]
            assert len(approved_snaps) == 1
            assert sum(1 for st, _ in gov_race_res if st == "CONFLICT") == 1
            winning_snap_id = uuid.UUID(approved_snaps[0])

            # Concurrent approval vs validation invalidation in separate PG sessions
            with manager.get_session_factory()() as pg_inv_setup:
                gov_inv = PromotionGovernanceService(settings=settings)
                pg_sv_inv, pg_promo_inv = gov_inv.create_strategy_version(
                    pg_inv_setup,
                    backtest_run_id=bt_run.id,
                    provided_token="pg-research-secret-token",
                )
                pg_val_inv = gov_inv.run_independent_validation(
                    pg_inv_setup,
                    pg_sv_inv.id,
                    provided_token="pg-research-secret-token",
                )
                gov_inv.evaluate_eligibility(
                    pg_inv_setup,
                    pg_promo_inv.id,
                    policy=EligibilityPolicyConfig(
                        require_walk_forward=False,
                        require_verified_calendar=False,
                        max_drawdown_pct=None,
                        max_annualized_volatility_pct=None,
                        min_sample_bars=5,
                        min_trades_count=0,
                    ),
                    provided_token="pg-research-secret-token",
                )
                pg_inv_setup.commit()
                inv_val_id, inv_promo_id = pg_val_inv.id, pg_promo_inv.id

            with manager.get_session_factory()() as pg_inv_exec:
                PromotionGovernanceService(settings=settings).invalidate_validation(
                    pg_inv_exec,
                    inv_val_id,
                    reason="PG evidence changed before approval",
                    provided_token="pg-local-secret-token",
                )
                pg_inv_exec.commit()

            with manager.get_session_factory()() as pg_block_sess:
                with pytest.raises(_GovAuthError, match="Role escalation|authorized"):
                    PromotionGovernanceService(settings=settings).review_promotion(
                        pg_block_sess,
                        inv_promo_id,
                        decision="APPROVED",
                        reviewer_role="PORTFOLIO_MANAGER",
                        provided_token="pg-research-secret-token",
                        account_id=acct_id,
                        starting_paper_capital=Decimal("50000.00"),
                        approval_notes="Escalation attempt",
                        override_warnings=True,
                    )
                with pytest.raises(_GovConflict, match="INVALIDATED"):
                    PromotionGovernanceService(settings=settings).review_promotion(
                        pg_block_sess,
                        inv_promo_id,
                        decision="APPROVED",
                        provided_token="pg-local-secret-token",
                        account_id=acct_id,
                        starting_paper_capital=Decimal("50000.00"),
                        approval_notes="Should block invalidated evidence",
                        override_warnings=True,
                    )
                pg_block_sess.rollback()

            with manager.get_session_factory()() as pg_act_sess:
                with pytest.raises(_GovAuthError):
                    PromotionGovernanceService(settings=settings).activate_paper_deployment(
                        pg_act_sess,
                        winning_snap_id,
                        provided_token="pg-research-secret-token",
                    )
                pg_snap_act, pg_ps = PromotionGovernanceService(
                    settings=settings
                ).activate_paper_deployment(
                    pg_act_sess,
                    winning_snap_id,
                    provided_token="pg-local-secret-token",
                )
                assert pg_ps.status == "RUNNING" and pg_snap_act.deployment_status == "ACTIVE"
                pg_act_sess.commit()

            with pytest.raises((IntegrityError, InternalError, ProgrammingError)):
                conn2.execute(text("UPDATE promotion_audit_events SET reason = 'tampered'"))
                conn2.commit()
            conn2.rollback()
            with pytest.raises((IntegrityError, InternalError, ProgrammingError)):
                conn2.execute(text("DELETE FROM promotion_audit_events"))
                conn2.commit()
            conn2.rollback()

            # Phase 5.5.4 real PostgreSQL DB trigger + concurrent approve/reject race verification
            with pytest.raises((IntegrityError, InternalError, ProgrammingError)):
                conn2.execute(text("UPDATE strategy_versions SET entry_rules = 'db-tamper'"))
                conn2.commit()
            conn2.rollback()
            with pytest.raises((IntegrityError, InternalError, ProgrammingError)):
                conn2.execute(text("DELETE FROM strategy_versions"))
                conn2.commit()
            conn2.rollback()
            with pytest.raises((IntegrityError, InternalError, ProgrammingError)):
                conn2.execute(
                    text(
                        "UPDATE validation_runs SET failed_check_count = 9 "
                        "WHERE failed_check_count = 0"
                    )
                )
                conn2.commit()
            conn2.rollback()
            with pytest.raises((IntegrityError, InternalError, ProgrammingError)):
                conn2.execute(text("DELETE FROM validation_runs"))
                conn2.commit()
            conn2.rollback()
            with pytest.raises((IntegrityError, InternalError, ProgrammingError)):
                conn2.execute(
                    text("UPDATE paper_deployment_snapshots SET starting_paper_capital = 999999")
                )
                conn2.commit()
            conn2.rollback()
            with pytest.raises((IntegrityError, InternalError, ProgrammingError)):
                conn2.execute(text("DELETE FROM paper_deployment_snapshots"))
                conn2.commit()
            conn2.rollback()
            with pytest.raises((IntegrityError, InternalError, ProgrammingError)):
                conn2.execute(
                    text(
                        "UPDATE strategy_promotions SET current_state = 'PAPER_ACTIVE' "
                        "WHERE current_state = 'RESEARCH_REJECTED'"
                    )
                )
                conn2.commit()
            conn2.rollback()
            with pytest.raises((IntegrityError, InternalError, ProgrammingError)):
                conn2.execute(text("DELETE FROM strategy_promotions"))
                conn2.commit()
            conn2.rollback()
            for trunc_tbl in (
                "promotion_audit_events",
                "paper_deployment_snapshots",
                "validation_runs",
                "strategy_versions",
                "strategy_promotions",
            ):
                with pytest.raises((IntegrityError, InternalError, ProgrammingError)):
                    conn2.execute(text(f"TRUNCATE TABLE {trunc_tbl} CASCADE"))
                    conn2.commit()
                conn2.rollback()

            # Concurrent APPROVE vs REJECT race on the SAME promotion in PostgreSQL
            with manager.get_session_factory()() as race_prep:
                race_gov = PromotionGovernanceService(settings=settings)
                r_sv, r_promo = race_gov.create_strategy_version(
                    race_prep,
                    backtest_run_id=bt_run.id,
                    provided_token="pg-research-secret-token",
                )
                assert (
                    race_gov.run_independent_validation(
                        race_prep, r_sv.id, provided_token="pg-research-secret-token"
                    ).validation_status
                    == "PASSED"
                )
                r_p_ev, _ = race_gov.evaluate_eligibility(
                    race_prep,
                    r_promo.id,
                    policy=EligibilityPolicyConfig(
                        require_walk_forward=False,
                        require_verified_calendar=False,
                        max_drawdown_pct=None,
                        max_annualized_volatility_pct=None,
                        min_sample_bars=5,
                        min_trades_count=0,
                    ),
                    provided_token="pg-research-secret-token",
                )
                assert r_p_ev.current_state == "ELIGIBLE_FOR_REVIEW"
                race_prep.commit()
                same_promo_id = r_promo.id

            ar_barrier = _gov_th.Barrier(2)

            def _approve_or_reject(action_dec: str) -> str:
                ar_barrier.wait(timeout=10.0)
                with manager.get_session_factory()() as race_s:
                    try:
                        PromotionGovernanceService(settings=settings).review_promotion(
                            race_s,
                            same_promo_id,
                            decision=action_dec,
                            provided_token="pg-local-secret-token",
                            account_id=acct_id if action_dec == "APPROVED" else None,
                            starting_paper_capital=(
                                Decimal("10000.00") if action_dec == "APPROVED" else None
                            ),
                            approval_notes="Concurrent race test",
                            rejection_reason="Concurrent reject race"
                            if action_dec == "REJECTED"
                            else None,
                            override_warnings=True,
                        )
                        race_s.commit()
                        return f"{action_dec}_WIN"
                    except _GovConflict:
                        race_s.rollback()
                        return f"{action_dec}_CONFLICT"

            with ThreadPoolExecutor(max_workers=2) as pool:
                ar_results = list(pool.map(_approve_or_reject, ["APPROVED", "REJECTED"]))
            assert sum(1 for r in ar_results if r.endswith("_WIN")) == 1
            assert sum(1 for r in ar_results if r.endswith("_CONFLICT")) == 1

            _verify_phase554_1_postgres_governance_integrity(
                manager=manager,
                settings=settings,
                backtest_run_id=bt_run.id,
            )

        # Verify transaction rollback leaves calendar/history untouched on failed import
        with manager.get_session_factory()() as rb_sess:
            before_cal = MarketCalendarService().get_calendar(rb_sess, "NSE_CASH")
            before_status = before_cal.verification_status
            before_hist_cnt = len(
                MarketCalendarService().list_verification_history(rb_sess, "NSE_CASH", limit=200)
            )
            try:
                MarketCalendarService().import_overrides_from_payload(
                    rb_sess,
                    calendar_code="NSE_CASH",
                    fmt="json",
                    payload_text=(
                        '[{"session_date":"2027-01-26","name":"Republic Day"},'
                        '{"session_date":"2027-01-26","name":"Dup"}]'
                    ),
                    version="2027.fail",
                    coverage_start_date=date(2027, 1, 1),
                    coverage_end_date=date(2027, 12, 31),
                    source_name="NSE Official Circular",
                )
            except Exception:
                rb_sess.rollback()

            after_cal = MarketCalendarService().get_calendar(rb_sess, "NSE_CASH")
            assert after_cal.verification_status == before_status
            after_hist_cnt = len(
                MarketCalendarService().list_verification_history(rb_sess, "NSE_CASH", limit=200)
            )
            assert after_hist_cnt == before_hist_cnt

        # Phase 3 PostgreSQL tests: paper session, resting fill, concurrent cancel-vs-fill,
        # immutability triggers on paper_session_events & execution_reconciliation_runs
        p3_settings = Settings(
            _env_file=None,
            DATABASE_URL=db_url,
            TRADING_MODE="paper",
            LIVE_TRADING_ENABLED=False,
            PAPER_ALLOW_EOD_FILLS=True,
            PAPER_MAX_BAR_AGE_HOURS=8760,
            PAPER_SLIPPAGE_BPS=Decimal("0"),
            PAPER_MAX_PARTICIPATION_RATE=Decimal("0.10"),
        )
        with manager.get_session_factory()() as p3_sess:
            p3_acct = PortfolioAccountingService().create_account(
                p3_sess,
                name="PG Phase 3 Acct",
                base_currency="INR",
                initial_cash=Decimal("100000.00"),
                reporting_timezone="Asia/Kolkata",
            )
            p3_acct_id = p3_acct.id
            p3_engine = PaperTradingEngine(settings=p3_settings)
            p3_oms = OrderManagementService(settings=p3_settings)
            p3_bar_ts = datetime(2026, 6, 15, 10, 0, tzinfo=UTC)
            p3_bar_ts2 = datetime(2026, 6, 16, 10, 0, tzinfo=UTC)
            inst_obj = InstrumentService().get_instrument(p3_sess, inst_id)
            inst_spec = InstrumentService().to_spec(inst_obj)
            p3_batch1 = CsvMarketDataProvider().parse_csv_text(
                (
                    "timestamp,open,high,low,close,volume\n"
                    f"{p3_bar_ts.isoformat()},100,102,99,101,5000\n"
                ),
                inst_spec,
                timeframe="1d",
            )
            MarketDataIngestionService().ingest_batch(p3_sess, inst_id, p3_batch1)
            p3_sess.flush()

            ps = p3_engine.create_session(
                p3_sess,
                name="PG Phase 3 Session",
                account_id=p3_acct_id,
                instrument_id=inst_id,
                timeframe="1d",
            )
            p3_engine.start_session(p3_sess, ps.id)
            p3_ord = p3_oms.submit_order(
                p3_sess,
                account_id=p3_acct_id,
                instrument_id=inst_id,
                idempotency_key=f"pg-p3-rest-{uuid.uuid4()}",
                side=OrderSide.BUY,
                order_type=OrderType.LIMIT,
                quantity=Decimal("2"),
                limit_price=Decimal("97.00"),
                paper_session_id=ps.id,
                simulate_fill=False,
                as_of_utc=p3_bar_ts,
                eligible_after_ts=p3_bar_ts,
            )
            p3_batch2 = CsvMarketDataProvider().parse_csv_text(
                (
                    "timestamp,open,high,low,close,volume\n"
                    f"{p3_bar_ts2.isoformat()},100,102,95,98,5000\n"
                ),
                inst_spec,
                timeframe="1d",
            )
            MarketDataIngestionService().ingest_batch(p3_sess, inst_id, p3_batch2)
            p3_sess.flush()
            p3_bars = MarketDataIngestionService().query_bars(
                p3_sess, inst_id, timeframe="1d", limit=10
            )
            p3_bar1 = sorted(p3_bars, key=lambda b: b.bar_timestamp)[-1]
            p3_sess.commit()

            # Concurrent bar processing & order cancellation on the same order
            ps_id = ps.id
            ord_id = p3_ord.order.id
            bar1_id = p3_bar1.id

            def race_process_bar() -> str:
                with manager.get_session_factory()() as r_sess:
                    try:
                        res = PaperTradingEngine(settings=p3_settings).process_market_bar_event(
                            r_sess,
                            paper_session_id=ps_id,
                            bar_id=bar1_id,
                            as_of_utc=p3_bar_ts2,
                        )
                        r_sess.commit()
                        return f"BAR:{res.orders_filled}"
                    except Exception as exc:
                        r_sess.rollback()
                        return f"BAR_ERR:{type(exc).__name__}"

            def race_cancel_order() -> str:
                with manager.get_session_factory()() as r_sess:
                    try:
                        cancelled = OrderManagementService(settings=p3_settings).cancel_order(
                            r_sess, order_id=ord_id, reason="PG race cancel"
                        )
                        r_sess.commit()
                        return f"CANCEL:{cancelled.status}"
                    except Exception as exc:
                        r_sess.rollback()
                        return f"CANCEL_ERR:{type(exc).__name__}"

            with ThreadPoolExecutor(max_workers=2) as pool:
                f_bar = pool.submit(race_process_bar)
                f_can = pool.submit(race_cancel_order)
                bar_outcome = f_bar.result()
                can_outcome = f_can.result()

            assert bar_outcome.startswith("BAR:") or can_outcome.startswith("CANCEL:")

        with manager.get_session_factory()() as p3_rec_sess:
            rep = ExecutionReconciliationService(settings=p3_settings).reconcile_account(
                p3_rec_sess, account_id=p3_acct_id, as_of_utc=p3_bar_ts2
            )
            p3_rec_sess.commit()
            assert rep.status == "BALANCED"

        with manager.get_engine().connect() as p3_conn:
            for mut_sql in (
                "UPDATE paper_session_events SET summary = 'TAMPERED'",
                "DELETE FROM paper_session_events",
                "TRUNCATE TABLE paper_session_events",
                "UPDATE execution_reconciliation_runs SET status = 'FAILED'",
                "DELETE FROM execution_reconciliation_runs",
                "TRUNCATE TABLE execution_reconciliation_runs",
                "UPDATE audit_events SET actor = 'tampered'",
                "DELETE FROM audit_events",
                "TRUNCATE TABLE audit_events",
                "UPDATE order_state_transitions SET reason = 'tampered'",
                "DELETE FROM order_state_transitions",
                "TRUNCATE TABLE order_state_transitions",
            ):
                with pytest.raises((IntegrityError, InternalError, ProgrammingError)):
                    p3_conn.execute(text(mut_sql))
                    p3_conn.commit()
                p3_conn.rollback()

        # Verify Phase 5 database-level concurrency control & job lifecycle on real PostgreSQL
        p5_factory = manager.get_session_factory()
        p5_audit = AuditService()

        # Clean up any prior rows so concurrency tests start from an empty active-job table
        with p5_factory() as clean_sess:
            clean_sess.execute(text("DELETE FROM research_experiments;"))
            clean_sess.commit()

        # A. Empty active table + 6 simultaneous PostgreSQL transactions with limit=2 -> strictly 2
        from concurrent.futures import ThreadPoolExecutor as _PgPool
        import threading as _pg_th

        from backend.core.exceptions import ConflictError as _PgConflict

        pg_barrier_empty = _pg_th.Barrier(6)

        def _pg_submit(idx: int, idemp: str | None = None) -> str:
            pg_barrier_empty.wait(timeout=10.0)
            try:
                eid, _ = create_or_get_pending_experiment(
                    factory=p5_factory,
                    fallback_session=None,
                    experiment_type="OPTIMIZATION",
                    name=f"PG-Burst-{idx}",
                    strategy_id="sma_crossover",
                    strategy_version="1.0.0",
                    dataset_id=None,
                    dataset_version=None,
                    dataset_checksum_sha256=None,
                    timeframe="1d",
                    random_seed=idx,
                    config_json={},
                    assumptions_json={},
                    warnings_json=[],
                    progress_total=5,
                    max_concurrent_jobs=2,
                    idempotency_key=idemp,
                    request_id=f"pg-burst-{idx}",
                    audit_service=p5_audit,
                )
                return f"OK:{eid}"
            except _PgConflict:
                return "CONFLICT"

        with _PgPool(max_workers=6) as pg_pool:
            burst_empty = list(pg_pool.map(_pg_submit, range(6)))
        assert sum(1 for r in burst_empty if r.startswith("OK:")) == 2
        assert sum(1 for r in burst_empty if r == "CONFLICT") == 4

        # B. Limit already reached -> failed admission rolls back & releases advisory lock cleanly
        with pytest.raises(_PgConflict):
            create_or_get_pending_experiment(
                factory=p5_factory,
                fallback_session=None,
                experiment_type="OPTIMIZATION",
                name="PG-OverLimit",
                strategy_id="sma_crossover",
                strategy_version="1.0.0",
                dataset_id=None,
                dataset_version=None,
                dataset_checksum_sha256=None,
                timeframe="1d",
                random_seed=99,
                config_json={},
                assumptions_json={},
                warnings_json=[],
                progress_total=5,
                max_concurrent_jobs=2,
                idempotency_key=None,
                request_id="pg-over",
                audit_service=p5_audit,
            )

        # C. Recover 1 abandoned job (leaving 1 active with limit=2) -> simultaneous burst admits 1
        with p5_factory() as p5_mod:
            first_id = uuid.UUID(
                next(r.split(":", 1)[1] for r in burst_empty if r.startswith("OK:"))
            )
            cancel_pg = request_experiment_cancellation(
                factory=p5_factory,
                fallback_session=p5_mod,
                experiment_id=first_id,
                request_id="pg-p52-cancel",
                audit_service=p5_audit,
            )
            assert cancel_pg.status == "CANCEL_REQUESTED"
            # Cancel stays active until recovered/completed; mark FAILED directly to leave 1 active
            row0 = p5_mod.get(
                __import__(
                    "backend.storage.models.phase5_research", fromlist=["ResearchExperimentModel"]
                ).ResearchExperimentModel,
                first_id,
            )
            assert row0 is not None
            row0.status = "CANCELLED"
            p5_mod.commit()

        pg_barrier_one = _pg_th.Barrier(4)

        def _pg_submit_one(idx: int) -> str:
            pg_barrier_one.wait(timeout=10.0)
            try:
                eid, _ = create_or_get_pending_experiment(
                    factory=p5_factory,
                    fallback_session=None,
                    experiment_type="OPTIMIZATION",
                    name=f"PG-Slot2-{idx}",
                    strategy_id="sma_crossover",
                    strategy_version="1.0.0",
                    dataset_id=None,
                    dataset_version=None,
                    dataset_checksum_sha256=None,
                    timeframe="1d",
                    random_seed=idx,
                    config_json={},
                    assumptions_json={},
                    warnings_json=[],
                    progress_total=5,
                    max_concurrent_jobs=2,
                    idempotency_key=None,
                    request_id=f"pg-slot2-{idx}",
                    audit_service=p5_audit,
                )
                return f"OK:{eid}"
            except _PgConflict:
                return "CONFLICT"

        with _PgPool(max_workers=4) as pg_pool:
            burst_one = list(pg_pool.map(_pg_submit_one, range(4)))
        assert sum(1 for r in burst_one if r.startswith("OK:")) == 1
        assert sum(1 for r in burst_one if r == "CONFLICT") == 3

        # D. Recover remaining abandoned jobs -> frees all capacity for concurrent idempotency test
        with p5_factory() as p5_rec_sess:
            rec_pg = recover_abandoned_experiments(
                factory=p5_factory,
                fallback_session=p5_rec_sess,
                request_id="pg-p52-rec",
                audit_service=p5_audit,
            )
            assert len(rec_pg) == 2

        pg_barrier_idemp = _pg_th.Barrier(5)

        def _pg_idemp(idx: int) -> str:
            pg_barrier_idemp.wait(timeout=10.0)
            eid, _ = create_or_get_pending_experiment(
                factory=p5_factory,
                fallback_session=None,
                experiment_type="WALK_FORWARD",
                name="PG-Idemp-Burst",
                strategy_id="sma_crossover",
                strategy_version="1.0.0",
                dataset_id=None,
                dataset_version=None,
                dataset_checksum_sha256=None,
                timeframe="1d",
                random_seed=idx,
                config_json={},
                assumptions_json={},
                warnings_json=[],
                progress_total=3,
                max_concurrent_jobs=2,
                idempotency_key="pg-concurrent-idemp-key",
                request_id=f"pg-idemp-{idx}",
                audit_service=p5_audit,
            )
            return str(eid)

        with _PgPool(max_workers=5) as pg_pool:
            pg_idemp_ids = list(pg_pool.map(_pg_idemp, range(5)))
        assert len(set(pg_idemp_ids)) == 1
        with p5_factory() as clean_sess2:
            recover_abandoned_experiments(
                factory=p5_factory,
                fallback_session=clean_sess2,
                request_id="pg-p52-rec2",
                audit_service=p5_audit,
            )

        # Verify 0011 -> 0010 -> 0009 -> 0008 -> 0007 -> 0006 -> ... downgrade & re-upgrade
        command.downgrade(alembic_cfg, "0010_phase5_quant_research")
        command.upgrade(alembic_cfg, "head")
        command.downgrade(alembic_cfg, "0009_phase3_remediation")
        command.upgrade(alembic_cfg, "head")
        command.downgrade(alembic_cfg, "0008_phase3_paper_trading")
        command.upgrade(alembic_cfg, "head")
        command.downgrade(alembic_cfg, "0007_calendar_verification")
        command.upgrade(alembic_cfg, "head")
        command.downgrade(alembic_cfg, "0006_phase2_precision")
        with manager.get_engine().begin() as leg_conn:
            leg_conn.execute(
                text(
                    "UPDATE trading_calendars SET completeness_status = 'COMPLETE' "
                    "WHERE code = 'BSE_CASH'"
                )
            )
        command.upgrade(alembic_cfg, "head")
        with manager.get_engine().connect() as post_conn:
            bse_status = post_conn.execute(
                text("SELECT verification_status FROM trading_calendars WHERE code = 'BSE_CASH'")
            ).scalar_one()
            assert bse_status == "USER_ATTESTED"

        command.downgrade(alembic_cfg, "0005_phase2_remediation")
        command.downgrade(alembic_cfg, "0004_phase2_research_engine")
        command.downgrade(alembic_cfg, "0003_phase1_final_safety")
        command.upgrade(alembic_cfg, "head")
        with manager.get_session_factory()() as p1_check:
            assert PortfolioAccountingService().verify_trial_balance(p1_check, acct_id).is_balanced

        # Verify least-privilege app role, default privileges for future migrations, & immutability
        with manager.get_engine().connect() as role_conn:
            owner_name = str(role_conn.execute(text("SELECT current_user;")).scalar_one())
            role_conn.execute(
                text(
                    "DO $$ BEGIN "
                    "IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'quant_p41_app') THEN "
                    "CREATE ROLE quant_p41_app WITH LOGIN PASSWORD 'p41_app_pw' "
                    "NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS; "
                    "END IF; "
                    "END $$;"
                )
            )
            role_flags = role_conn.execute(
                text(
                    "SELECT rolsuper, rolcreatedb, rolcreaterole, rolbypassrls "
                    "FROM pg_roles WHERE rolname = 'quant_p41_app';"
                )
            ).one()
            assert tuple(role_flags) == (False, False, False, False)

            role_conn.execute(text("GRANT USAGE ON SCHEMA public TO quant_p41_app;"))
            role_conn.execute(
                text(
                    "GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public "
                    "TO quant_p41_app;"
                )
            )
            role_conn.execute(
                text(
                    "REVOKE UPDATE, DELETE, TRUNCATE ON "
                    "journal_entries, ledger_postings, paper_session_events, "
                    "execution_reconciliation_runs, audit_events, order_state_transitions, "
                    "corporate_actions FROM quant_p41_app;"
                )
            )
            role_conn.execute(
                text("GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO quant_p41_app;")
            )
            role_conn.execute(
                text(
                    f"ALTER DEFAULT PRIVILEGES FOR ROLE {owner_name} IN SCHEMA public "
                    "GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO quant_p41_app;"
                )
            )
            role_conn.execute(
                text(
                    f"ALTER DEFAULT PRIVILEGES FOR ROLE {owner_name} IN SCHEMA public "
                    "GRANT USAGE, SELECT ON SEQUENCES TO quant_p41_app;"
                )
            )
            role_conn.execute(text("CREATE TABLE IF NOT EXISTS _p41_future_tbl (id integer);"))
            role_conn.commit()

        parsed_url = urlparse(db_url)
        app_url = (
            f"postgresql+psycopg://quant_p41_app:p41_app_pw@"
            f"{parsed_url.hostname or '127.0.0.1'}:{parsed_url.port or 5432}{parsed_url.path}"
        )
        # Verify real PostgreSQL duplicate database (SQLSTATE 42P04) fails closed without fallback
        orig_builder = db_safety._build_ephemeral_db_name
        existing_db_name = parsed_url.path.lstrip("/")

        def _existing_db_name(base_db: str) -> str:
            return existing_db_name

        db_safety._build_ephemeral_db_name = _existing_db_name
        try:
            with pytest.raises(ProgrammingError) as dup_exc:
                with isolated_test_database(db_url, allow_dedicated_fallback=True):
                    pass
            assert getattr(dup_exc.value.orig, "sqlstate", None) == "42P04"
        finally:
            db_safety._build_ephemeral_db_name = orig_builder

        # Verify isolated_test_database handles real PostgreSQL SQLSTATE 42501 denial
        # by falling back strictly to the already-validated dedicated TEST_DATABASE_URL.
        with isolated_test_database(app_url, allow_dedicated_fallback=True) as denied_db:
            assert denied_db.created_ephemeral is False
            assert denied_db.url == app_url
        with pytest.raises(UnsafeTestDatabaseError, match="dedicated test-DB fallback is disabled"):
            with isolated_test_database(app_url, allow_dedicated_fallback=False):
                pass
        app_mgr = DatabaseManager(
            Settings(_env_file=None, DATABASE_URL=app_url, TRADING_MODE="paper")
        )
        try:
            with app_mgr.get_engine().connect() as app_conn:
                # Default privileges must grant access on newly created future migration table
                assert (
                    app_conn.execute(text("SELECT count(*) FROM _p41_future_tbl;")).scalar_one()
                    == 0
                )
                for mut_sql in (
                    "UPDATE audit_events SET actor = 'tamper'",
                    "DELETE FROM audit_events",
                    "TRUNCATE TABLE audit_events",
                    "UPDATE paper_session_events SET summary = 'tamper'",
                    "DELETE FROM execution_reconciliation_runs",
                    "TRUNCATE TABLE order_state_transitions",
                    "DELETE FROM journal_entries",
                    "UPDATE ledger_postings SET amount = 0",
                ):
                    with pytest.raises((IntegrityError, InternalError, ProgrammingError)):
                        app_conn.execute(text(mut_sql))
                        app_conn.commit()
                    app_conn.rollback()
        finally:
            app_mgr.dispose()
            with manager.get_engine().begin() as drop_conn:
                drop_conn.execute(text("DROP TABLE IF EXISTS _p41_future_tbl;"))

        # When native pg_dump/pg_restore/psql/createdb & bash exist (e.g., Ubuntu CI),
        # run live backup_postgres.sh & restore_postgres.sh against a separate scratch DB
        bash_exe = shutil.which("bash")
        if (
            os.name != "nt"
            and bash_exe is not None
            and all(shutil.which(cmd) for cmd in ("pg_dump", "pg_restore", "psql", "createdb"))
            and parsed_url.username
            and parsed_url.password
        ):
            repo_root = Path(__file__).resolve().parents[2]
            src_db = parsed_url.path.lstrip("/")
            scratch_db = f"{src_db}_p41_restore_ci"
            restore_url = (
                f"postgresql+psycopg://{parsed_url.username}:{parsed_url.password}@"
                f"{parsed_url.hostname or '127.0.0.1'}:{parsed_url.port or 5432}/{scratch_db}"
            )
            with tempfile.TemporaryDirectory() as tmpdir:
                env_sh = os.environ.copy()
                env_sh["BACKUP_DIR"] = tmpdir
                env_sh["POSTGRES_HOST"] = parsed_url.hostname or "127.0.0.1"
                env_sh["POSTGRES_PORT"] = str(parsed_url.port or 5432)
                env_sh["POSTGRES_DB"] = src_db
                env_sh["POSTGRES_USER"] = parsed_url.username
                env_sh["POSTGRES_PASSWORD"] = parsed_url.password

                subprocess.run(  # noqa: S603
                    [bash_exe, str(repo_root / "scripts" / "backup_postgres.sh")],
                    env=env_sh,
                    check=True,
                )
                dumps = list(Path(tmpdir).glob(f"{src_db}_*.dump"))
                assert len(dumps) == 1 and dumps[0].stat().st_size > 0
                subprocess.run(  # noqa: S603
                    [
                        bash_exe,
                        str(repo_root / "scripts" / "restore_postgres.sh"),
                        "--backup-file",
                        str(dumps[0]),
                        "--target-db",
                        scratch_db,
                    ],
                    env=env_sh,
                    check=True,
                )
                restored_mgr = DatabaseManager(
                    Settings(_env_file=None, DATABASE_URL=restore_url, TRADING_MODE="paper")
                )
                try:
                    with restored_mgr.get_session_factory()() as r_sess:
                        tz = str(r_sess.execute(text("SHOW TIMEZONE;")).scalar_one()).strip()
                        assert tz == "UTC"
                        rep_restored = ExecutionReconciliationService(
                            settings=p3_settings
                        ).reconcile_account(r_sess, account_id=acct_id, as_of_utc=p3_bar_ts2)
                        assert rep_restored.status == "BALANCED"
                        assert rep_restored.discrepancy_count == 0
                        assert (
                            PortfolioAccountingService()
                            .verify_trial_balance(r_sess, acct_id)
                            .is_balanced
                        )
                finally:
                    restored_mgr.dispose()
                    with (
                        manager.get_engine()
                        .connect()
                        .execution_options(isolation_level="AUTOCOMMIT") as admin_conn
                    ):
                        admin_conn.execute(
                            text(f'DROP DATABASE IF EXISTS "{scratch_db}" WITH (FORCE);')
                        )
    finally:
        manager.dispose()


def test_postgres_real_advisory_lock_concurrent_job_admission() -> None:
    """Prove real PostgreSQL advisory-lock concurrency using separate sessions & ephemeral DB."""
    explicit_test_url = resolve_safe_test_database_url()
    if explicit_test_url is None:
        if os.environ.get("REQUIRE_POSTGRES_TESTS") == "1":
            pytest.fail("TEST_DATABASE_URL is not configured but REQUIRE_POSTGRES_TESTS=1")
        pytest.skip("Set explicit TEST_DATABASE_URL to run PostgreSQL concurrency tests.")

    alembic_cfg = Config("alembic.ini")
    with isolated_test_database(explicit_test_url) as iso_db:
        safe_url = iso_db.url
        alembic_cfg.set_main_option("sqlalchemy.url", safe_url)
        command.upgrade(alembic_cfg, "head")

        settings = Settings(_env_file=None, DATABASE_URL=safe_url, TRADING_MODE="paper")
        manager = DatabaseManager(settings)
        try:
            factory = manager.get_session_factory()
            audit = AuditService()

            from concurrent.futures import ThreadPoolExecutor as _Pool
            import threading as _th

            from backend.core.exceptions import ConflictError as _Conflict
            from backend.research.job_runner import _RESEARCH_ADMISSION_LOCK_KEY
            from backend.storage.models.phase5_research import ResearchExperimentModel

            # 1. Verify empty table simultaneous barrier (limit=2, 6 threads -> strictly 2 succeed)
            barrier_empty = _th.Barrier(6)

            def _submit(idx: int, idemp: str | None = None, limit: int = 2) -> str:
                barrier_empty.wait(timeout=10.0)
                try:
                    eid, _ = create_or_get_pending_experiment(
                        factory=factory,
                        fallback_session=None,
                        experiment_type="OPTIMIZATION",
                        name=f"PG-Real-Burst-{idx}",
                        strategy_id="sma_crossover",
                        strategy_version="1.0.0",
                        dataset_id=None,
                        dataset_version=None,
                        dataset_checksum_sha256=None,
                        timeframe="1d",
                        random_seed=idx,
                        config_json={},
                        assumptions_json={},
                        warnings_json=[],
                        progress_total=4,
                        max_concurrent_jobs=limit,
                        idempotency_key=idemp,
                        request_id=f"pg-real-{idx}",
                        audit_service=audit,
                    )
                    return f"OK:{eid}"
                except _Conflict:
                    return "CONFLICT"

            with _Pool(max_workers=6) as pool:
                empty_res = list(pool.map(_submit, range(6)))
            assert sum(1 for r in empty_res if r.startswith("OK:")) == 2
            assert sum(1 for r in empty_res if r == "CONFLICT") == 4

            with factory() as chk_sess:
                active_cnt = chk_sess.execute(
                    text(
                        "SELECT COUNT(*) FROM research_experiments "
                        "WHERE status IN ('PENDING', 'RUNNING', 'CANCEL_REQUESTED')"
                    )
                ).scalar_one()
                assert active_cnt == 2

            # 2. Limit already reached -> rollback releases advisory lock immediately
            with pytest.raises(_Conflict):
                create_or_get_pending_experiment(
                    factory=factory,
                    fallback_session=None,
                    experiment_type="OPTIMIZATION",
                    name="PG-Limit-Reached",
                    strategy_id="sma_crossover",
                    strategy_version="1.0.0",
                    dataset_id=None,
                    dataset_version=None,
                    dataset_checksum_sha256=None,
                    timeframe="1d",
                    random_seed=1,
                    config_json={},
                    assumptions_json={},
                    warnings_json=[],
                    progress_total=4,
                    max_concurrent_jobs=2,
                    idempotency_key=None,
                    request_id="pg-reached",
                    audit_service=audit,
                )

            # Free 1 slot -> verify exactly 1 slot remains under concurrent barrier
            with factory() as upd_sess:
                first_row = upd_sess.query(ResearchExperimentModel).first()
                assert first_row is not None
                first_row.status = "COMPLETED"
                upd_sess.commit()

            barrier_one = _th.Barrier(4)

            def _submit_one(idx: int) -> str:
                barrier_one.wait(timeout=10.0)
                try:
                    eid, _ = create_or_get_pending_experiment(
                        factory=factory,
                        fallback_session=None,
                        experiment_type="OPTIMIZATION",
                        name=f"PG-OneSlot-{idx}",
                        strategy_id="sma_crossover",
                        strategy_version="1.0.0",
                        dataset_id=None,
                        dataset_version=None,
                        dataset_checksum_sha256=None,
                        timeframe="1d",
                        random_seed=idx,
                        config_json={},
                        assumptions_json={},
                        warnings_json=[],
                        progress_total=4,
                        max_concurrent_jobs=2,
                        idempotency_key=None,
                        request_id=f"pg-oneslot-{idx}",
                        audit_service=audit,
                    )
                    return f"OK:{eid}"
                except _Conflict:
                    return "CONFLICT"

            with _Pool(max_workers=4) as pool:
                one_res = list(pool.map(_submit_one, range(4)))
            assert sum(1 for r in one_res if r.startswith("OK:")) == 1
            assert sum(1 for r in one_res if r == "CONFLICT") == 3

            # 3. Verify explicit advisory lock serialization & rollback release across 2 connections
            with factory() as locker_sess, factory() as other_sess:
                locker_sess.execute(
                    text("SELECT pg_advisory_xact_lock(:k)"),
                    {"k": _RESEARCH_ADMISSION_LOCK_KEY},
                )
                lock_row_cnt = locker_sess.execute(
                    text(
                        "SELECT COUNT(*) FROM pg_locks "
                        "WHERE locktype = 'advisory' AND objid = :k AND granted = true"
                    ),
                    {"k": _RESEARCH_ADMISSION_LOCK_KEY},
                ).scalar_one()
                assert lock_row_cnt >= 1
                acquired_while_held = other_sess.execute(
                    text("SELECT pg_try_advisory_xact_lock(:k)"),
                    {"k": _RESEARCH_ADMISSION_LOCK_KEY},
                ).scalar_one()
                assert acquired_while_held is False
                other_sess.rollback()
                locker_sess.rollback()
                acquired_after_rollback = other_sess.execute(
                    text("SELECT pg_try_advisory_xact_lock(:k)"),
                    {"k": _RESEARCH_ADMISSION_LOCK_KEY},
                ).scalar_one()
                assert acquired_after_rollback is True
                other_sess.rollback()

            # 4. Recover all active jobs, then verify simultaneous identical idempotency keys
            recover_abandoned_experiments(
                factory=factory,
                fallback_session=None,
                request_id="pg-recover-all",
                audit_service=audit,
            )

            barrier_idemp = _th.Barrier(5)

            def _submit_idemp(idx: int) -> str:
                barrier_idemp.wait(timeout=10.0)
                eid, _ = create_or_get_pending_experiment(
                    factory=factory,
                    fallback_session=None,
                    experiment_type="WALK_FORWARD",
                    name="PG-Concurrent-Idemp",
                    strategy_id="sma_crossover",
                    strategy_version="1.0.0",
                    dataset_id=None,
                    dataset_version=None,
                    dataset_checksum_sha256=None,
                    timeframe="1d",
                    random_seed=idx,
                    config_json={},
                    assumptions_json={},
                    warnings_json=[],
                    progress_total=3,
                    max_concurrent_jobs=2,
                    idempotency_key="pg-isolated-idemp-key",
                    request_id=f"pg-idemp-isolated-{idx}",
                    audit_service=audit,
                )
                return str(eid)

            with _Pool(max_workers=5) as pool:
                idemp_ids = list(pool.map(_submit_idemp, range(5)))
            assert len(set(idemp_ids)) == 1
        finally:
            manager.dispose()


def _verify_phase554_1_postgres_governance_integrity(
    *,
    manager: DatabaseManager,
    settings: Settings,
    backtest_run_id: uuid.UUID,
) -> None:
    """Run all 17 Phase 5.5.4.1 PostgreSQL metadata & audit integrity adversarial tests."""
    import json as _json
    import threading as _th

    from sqlalchemy import select as _pg_sel

    from backend.core.exceptions import ConflictError as _PgConflict
    from backend.governance.eligibility import EligibilityPolicyConfig as _PgPol
    from backend.governance.service import PromotionGovernanceService as _PgGov
    from backend.storage.models.governance import PaperDeploymentSnapshotModel as _PgSnap
    from backend.storage.models.governance import PromotionAuditEventModel as _PgPae
    from backend.storage.models.governance import StrategyPromotionModel as _PgPromo

    def _new_acct(label: str) -> uuid.UUID:
        with manager.get_session_factory()() as acct_s:
            acct = PortfolioAccountingService().create_account(
                acct_s,
                name=f"{label}-{uuid.uuid4().hex[:6]}",
                base_currency="INR",
                initial_cash=Decimal("100000.00"),
                reporting_timezone="Asia/Kolkata",
            )
            acct_s.commit()
            return acct.id

    pol = _PgPol(
        require_walk_forward=False,
        require_verified_calendar=False,
        max_drawdown_pct=None,
        max_annualized_volatility_pct=None,
        min_sample_bars=5,
        min_trades_count=0,
    )

    def _new_eligible_promo() -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
        with manager.get_session_factory()() as ps:
            svc = _PgGov(settings=settings)
            sv, promo = svc.create_strategy_version(
                ps,
                backtest_run_id=backtest_run_id,
                provided_token="pg-research-secret-token",
            )
            vr = svc.run_independent_validation(
                ps, sv.id, provided_token="pg-research-secret-token"
            )
            assert vr.validation_status == "PASSED"
            promo_ev, _ = svc.evaluate_eligibility(
                ps, promo.id, policy=pol, provided_token="pg-research-secret-token"
            )
            assert promo_ev.current_state == "ELIGIBLE_FOR_REVIEW"
            ps.commit()
            return sv.id, promo.id, vr.id

    # 13. Valid application approval succeeds cleanly
    app_acct_id = _new_acct("PG5541App")
    sv_app_id, promo_app_id, vr_app_id = _new_eligible_promo()
    with manager.get_session_factory()() as app_s:
        promo_app, snap_app = _PgGov(settings=settings).review_promotion(
            app_s,
            promo_app_id,
            decision="APPROVED",
            provided_token="pg-local-secret-token",
            account_id=app_acct_id,
            starting_paper_capital=Decimal("10000.00"),
            approval_notes="Valid PG approval baseline",
            override_warnings=True,
        )
        assert snap_app is not None
        assert promo_app.current_state == "APPROVED_FOR_PAPER"
        assert promo_app.approval_decision == "APPROVED"
        app_s.commit()

    # 1-8. Direct SQL tampering with each protected approval metadata column fails closed
    field_attacks: list[tuple[str, dict[str, object]]] = [
        ("UPDATE strategy_promotions SET reviewer_id = 'pg-forged' WHERE id = :pid", {}),
        ("UPDATE strategy_promotions SET reviewer_role = 'RESEARCH_OWNER' WHERE id = :pid", {}),
        ("UPDATE strategy_promotions SET approval_decision = 'REJECTED' WHERE id = :pid", {}),
        ("UPDATE strategy_promotions SET approval_timestamp = NOW() WHERE id = :pid", {}),
        ("UPDATE strategy_promotions SET approval_notes = 'Rewritten notes' WHERE id = :pid", {}),
        (
            "UPDATE strategy_promotions SET rejection_reason = 'Injected reason' WHERE id = :pid",
            {},
        ),
        (
            "UPDATE strategy_promotions SET validation_evidence_json = CAST(:ve AS jsonb) "
            "WHERE id = :pid",
            {"ve": _json.dumps({"fake": True})},
        ),
        (
            "UPDATE strategy_promotions SET approved_risk_config_json = CAST(:rc AS jsonb) "
            "WHERE id = :pid",
            {"rc": _json.dumps({"allow_short_selling": True, "leverage": "5.0"})},
        ),
    ]
    with manager.get_engine().connect() as raw_conn:
        for sql_stmt, extra in field_attacks:
            params = {"pid": promo_app_id, **extra}
            with pytest.raises((IntegrityError, InternalError, ProgrammingError)):
                raw_conn.execute(text(sql_stmt), params)
                raw_conn.commit()
            raw_conn.rollback()

        # Cannot insert forged strategy_promotions directly in APPROVED_FOR_PAPER
        with pytest.raises((IntegrityError, InternalError, ProgrammingError)):
            raw_conn.execute(
                text(
                    "INSERT INTO strategy_promotions "
                    "(id, strategy_version_id, current_state, eligibility_status, "
                    "eligibility_policy_json, approval_decision, reviewer_id, "
                    "created_at, updated_at) "
                    "VALUES (:id, :svid, 'APPROVED_FOR_PAPER', 'ELIGIBLE', '{}'::jsonb, "
                    "'APPROVED', 'pg-pm', NOW(), NOW())"
                ),
                {"id": uuid.uuid4(), "svid": sv_app_id},
            )
            raw_conn.commit()
        raw_conn.rollback()

        # Audit events & system audit events reject UPDATE, DELETE, and bad INSERT actions
        with pytest.raises((IntegrityError, InternalError, ProgrammingError)):
            raw_conn.execute(
                text(
                    "UPDATE audit_events SET event_type = 'TAMPERED' "
                    "WHERE entity_type = 'strategy_promotion'"
                )
            )
            raw_conn.commit()
        raw_conn.rollback()
        with pytest.raises((IntegrityError, InternalError, ProgrammingError)):
            raw_conn.execute(
                text("DELETE FROM audit_events WHERE entity_type = 'strategy_promotion'")
            )
            raw_conn.commit()
        raw_conn.rollback()
        with pytest.raises((IntegrityError, InternalError, ProgrammingError)):
            raw_conn.execute(
                text(
                    "INSERT INTO promotion_audit_events "
                    "(promotion_id, strategy_version_id, from_state, to_state, "
                    "action, actor, request_id, reason, evidence_json, occurred_at) "
                    "VALUES (:pid, :svid, 'DRAFT', 'APPROVED_FOR_PAPER', "
                    "'FORGED_ACTION', 'hacker', 'req-1', 'bad', '{}'::jsonb, NOW())"
                ),
                {"pid": promo_app_id, "svid": sv_app_id},
            )
            raw_conn.commit()
        raw_conn.rollback()

    # 9 & 10. Direct SQL transition without metadata AND full forged state+metadata UPDATE fail
    _, promo_f_id, vr_f_id = _new_eligible_promo()
    with manager.get_engine().connect() as raw_conn:
        # 9. State jump without metadata -> immediate BEFORE UPDATE check_violation
        with pytest.raises((IntegrityError, InternalError, ProgrammingError)):
            raw_conn.execute(
                text(
                    "UPDATE strategy_promotions SET current_state = 'APPROVED_FOR_PAPER' "
                    "WHERE id = :pid"
                ),
                {"pid": promo_f_id},
            )
            raw_conn.commit()
        raw_conn.rollback()

        # 9b. Self-approval forgery in SQL (reviewer_id = 'pg-research' = created_by) -> blocked
        with pytest.raises((IntegrityError, InternalError, ProgrammingError)):
            raw_conn.execute(
                text(
                    "UPDATE strategy_promotions SET current_state = 'APPROVED_FOR_PAPER', "
                    "approval_decision = 'APPROVED', reviewer_id = 'pg-research', "
                    "reviewer_role = 'PORTFOLIO_MANAGER', approval_timestamp = NOW(), "
                    "approval_notes = 'self forged', "
                    "validation_evidence_json = CAST(:ve AS jsonb), "
                    "approved_risk_config_json = CAST(:rc AS jsonb) "
                    "WHERE id = :pid"
                ),
                {
                    "pid": promo_f_id,
                    "ve": _json.dumps({"validation_run_id": str(vr_f_id)}),
                    "rc": _json.dumps({"allow_short_selling": False, "leverage": "1.0"}),
                },
            )
            raw_conn.commit()
        raw_conn.rollback()

        # 10. Plausible full SQL forgery (valid non-creator reviewer, valid role/vr/risk)
        # MUST fail at COMMIT because atomic transaction audit events & snapshot are missing
        with pytest.raises((IntegrityError, InternalError, ProgrammingError)):
            raw_conn.execute(
                text(
                    "UPDATE strategy_promotions SET current_state = 'APPROVED_FOR_PAPER', "
                    "approval_decision = 'APPROVED', reviewer_id = 'pg-pm', "
                    "reviewer_role = 'PORTFOLIO_MANAGER', approval_timestamp = NOW(), "
                    "approval_notes = 'forged SQL state and metadata together', "
                    "rejection_reason = NULL, "
                    "validation_evidence_json = CAST(:ve AS jsonb), "
                    "approved_risk_config_json = CAST(:rc AS jsonb) "
                    "WHERE id = :pid"
                ),
                {
                    "pid": promo_f_id,
                    "ve": _json.dumps({"validation_run_id": str(vr_f_id)}),
                    "rc": _json.dumps({"allow_short_selling": False, "leverage": "1.0"}),
                },
            )
            raw_conn.commit()
        raw_conn.rollback()

        # Confirm promotion remained untouched in ELIGIBLE_FOR_REVIEW
        row_after = raw_conn.execute(
            text(
                "SELECT current_state, approval_decision, reviewer_id "
                "FROM strategy_promotions WHERE id = :pid"
            ),
            {"pid": promo_f_id},
        ).one()
        assert row_after[0] == "ELIGIBLE_FOR_REVIEW"
        assert row_after[1] is None and row_after[2] is None
        raw_conn.rollback()

    # 14. Valid application rejection succeeds cleanly (distinct REJECTED decision)
    _, promo_rej_id, _ = _new_eligible_promo()
    with manager.get_session_factory()() as rej_s:
        promo_rej, snap_rej = _PgGov(settings=settings).review_promotion(
            rej_s,
            promo_rej_id,
            decision="REJECTED",
            provided_token="pg-local-secret-token",
            rejection_reason="Valid PG human rejection",
        )
        assert snap_rej is None
        assert promo_rej.current_state == "PAPER_REJECTED"
        assert promo_rej.approval_decision == "REJECTED"
        rej_s.commit()

    # 15, 11, 12. Valid revocation succeeds; restoring or rewriting history fails closed
    with manager.get_session_factory()() as rev_s:
        rev_promo = _PgGov(settings=settings).revoke_promotion(
            rev_s,
            promo_app_id,
            reason="Post-approval audit revocation",
            provided_token="pg-local-secret-token",
        )
        assert rev_promo.current_state == "PAPER_REJECTED"
        assert rev_promo.approval_decision == "REVOKED"
        rev_s.commit()

    with manager.get_session_factory()() as post_rev_s:
        with pytest.raises(_PgConflict):
            _PgGov(settings=settings).evaluate_eligibility(
                post_rev_s, promo_app_id, policy=pol, provided_token="pg-research-secret-token"
            )
        post_rev_s.rollback()

    with manager.get_engine().connect() as raw_conn:
        # 11. Attempt to restore a revoked approval directly in SQL
        for restore_sql in (
            "UPDATE strategy_promotions SET current_state = 'APPROVED_FOR_PAPER', "
            "approval_decision = 'APPROVED' WHERE id = :pid",
            "UPDATE strategy_promotions SET current_state = 'PAPER_ACTIVE', "
            "approval_decision = 'APPROVED' WHERE id = :pid",
            "UPDATE strategy_promotions SET current_state = 'RESEARCH_VALIDATION_PENDING', "
            "approval_decision = NULL WHERE id = :pid",
        ):
            with pytest.raises((IntegrityError, InternalError, ProgrammingError)):
                raw_conn.execute(text(restore_sql), {"pid": promo_app_id})
                raw_conn.commit()
            raw_conn.rollback()

        # Even after archiving a revoked promotion, re-evaluating back to pending MUST fail
        raw_conn.rollback()

    with manager.get_session_factory()() as arch_rev_s:
        arch_rev = _PgGov(settings=settings).archive_paper_deployment(
            arch_rev_s,
            promo_app_id,
            provided_token="pg-local-secret-token",
            reason="Archive revoked",
        )
        assert arch_rev.current_state == "PAPER_ARCHIVED"
        assert arch_rev.approval_decision == "REVOKED"
        arch_rev_s.commit()

    with manager.get_engine().connect() as raw_conn:
        with pytest.raises((IntegrityError, InternalError, ProgrammingError)):
            raw_conn.execute(
                text(
                    "UPDATE strategy_promotions SET current_state = 'RESEARCH_VALIDATION_PENDING' "
                    "WHERE id = :pid"
                ),
                {"pid": promo_app_id},
            )
            raw_conn.commit()
        raw_conn.rollback()

        # 12. Attempt to modify approval history after revocation
        for hist_sql in (
            "UPDATE strategy_promotions SET approval_notes = 'erased history' WHERE id = :pid",
            "UPDATE strategy_promotions SET rejection_reason = 'clean reason' WHERE id = :pid",
            "UPDATE strategy_promotions SET reviewer_id = 'someone-else' WHERE id = :pid",
            "UPDATE strategy_promotions SET approval_timestamp = NULL WHERE id = :pid",
            "UPDATE strategy_promotions SET approved_risk_config_json = '{}'::jsonb "
            "WHERE id = :pid",
        ):
            with pytest.raises((IntegrityError, InternalError, ProgrammingError)):
                raw_conn.execute(text(hist_sql), {"pid": promo_app_id})
                raw_conn.commit()
            raw_conn.rollback()

    from unittest.mock import patch as _pg_patch

    # 16. Transaction rollback when audit-event insertion fails leaves zero partial changes
    rb_acct_id = _new_acct("PG5541Rb")
    _, promo_rb_id, _ = _new_eligible_promo()
    with manager.get_session_factory()() as rb_s:
        gov_rb = _PgGov(settings=settings)
        with _pg_patch.object(
            gov_rb._audit,
            "record",
            side_effect=RuntimeError("Injected audit persistence failure"),
        ):
            try:
                gov_rb.review_promotion(
                    rb_s,
                    promo_rb_id,
                    decision="APPROVED",
                    provided_token="pg-local-secret-token",
                    account_id=rb_acct_id,
                    starting_paper_capital=Decimal("10000.00"),
                    approval_notes="Should roll back completely",
                    override_warnings=True,
                )
                pytest.fail("Expected audit failure exception")
            except RuntimeError:
                rb_s.rollback()

    with manager.get_session_factory()() as chk_s:
        rb_row = chk_s.get(_PgPromo, promo_rb_id)
        assert rb_row is not None
        assert rb_row.current_state == "ELIGIBLE_FOR_REVIEW"
        assert rb_row.approval_decision is None
        assert (
            chk_s.execute(
                _pg_sel(_PgSnap).where(_PgSnap.promotion_id == promo_rb_id)
            ).scalar_one_or_none()
            is None
        )

    # 17. Concurrent activation vs revocation race preserves coherent final state and audit log
    race_acct_id = _new_acct("PG5541Race")
    _, promo_race_id, _ = _new_eligible_promo()
    with manager.get_session_factory()() as prep_race_s:
        _, race_snap = _PgGov(settings=settings).review_promotion(
            prep_race_s,
            promo_race_id,
            decision="APPROVED",
            provided_token="pg-local-secret-token",
            account_id=race_acct_id,
            starting_paper_capital=Decimal("10000.00"),
            approval_notes="Prepare concurrent activate vs revoke race",
            override_warnings=True,
        )
        assert race_snap is not None
        race_snap_id = race_snap.id
        prep_race_s.commit()

    race_barrier = _th.Barrier(2)

    def _activate_or_revoke(op_name: str) -> str:
        race_barrier.wait(timeout=10.0)
        with manager.get_session_factory()() as t_s:
            try:
                t_gov = _PgGov(settings=settings)
                if op_name == "ACTIVATE":
                    t_gov.activate_paper_deployment(
                        t_s, race_snap_id, provided_token="pg-local-secret-token"
                    )
                else:
                    t_gov.revoke_promotion(
                        t_s,
                        promo_race_id,
                        reason="Concurrent emergency revocation",
                        provided_token="pg-local-secret-token",
                    )
                t_s.commit()
                return f"{op_name}_WIN"
            except _PgConflict:
                t_s.rollback()
                return f"{op_name}_CONFLICT"

    with ThreadPoolExecutor(max_workers=2) as pool:
        race_res = list(pool.map(_activate_or_revoke, ["ACTIVATE", "REVOKE"]))
    assert sum(1 for r in race_res if r.endswith("_WIN")) == 1
    assert sum(1 for r in race_res if r.endswith("_CONFLICT")) == 1

    with manager.get_session_factory()() as verify_s:
        final_p = verify_s.get(_PgPromo, promo_race_id)
        final_sn = verify_s.get(_PgSnap, race_snap_id)
        pae_rows = list(
            verify_s.execute(_pg_sel(_PgPae).where(_PgPae.promotion_id == promo_race_id))
            .scalars()
            .all()
        )
        assert final_p is not None and final_sn is not None
        if "REVOKE_WIN" in race_res:
            assert final_p.current_state == "PAPER_REJECTED"
            assert final_p.approval_decision == "REVOKED"
            assert final_sn.deployment_status == "ARCHIVED"
            assert any(e.action == "HUMAN_REVOKED" for e in pae_rows)
        else:
            assert final_p.current_state == "PAPER_ACTIVE"
            assert final_p.approval_decision == "APPROVED"
            assert final_sn.deployment_status == "ACTIVE"
            assert any(e.action == "PAPER_ACTIVATED" for e in pae_rows)

    lp_acct_id = _new_acct("PG5541Lp")
    _verify_least_privilege_runtime_role_postgres(
        manager=manager,
        settings=settings,
        backtest_run_id=backtest_run_id,
        account_id=lp_acct_id,
    )


def _verify_least_privilege_runtime_role_postgres(
    *,
    manager: DatabaseManager,
    settings: Settings,
    backtest_run_id: uuid.UUID,
    account_id: uuid.UUID,
) -> None:
    """Verify NOSUPERUSER non-owner runtime role can run workflows but cannot bypass triggers."""
    from urllib.parse import urlsplit, urlunsplit

    from backend.governance.eligibility import EligibilityPolicyConfig as _LpPol
    from backend.governance.service import PromotionGovernanceService as _LpGov
    from backend.storage.database import DatabaseManager as _LpMgr
    from backend.storage.database import check_database_privileges as _chk_priv

    assert settings.DATABASE_URL is not None
    admin_priv = _chk_priv(settings)
    assert admin_priv is not None
    assert admin_priv.least_privilege_compliant is False

    lp_role = f"pqts_app_{uuid.uuid4().hex[:10]}"
    lp_pwd = f"Lp!{uuid.uuid4().hex}"
    with manager.get_engine().connect().execution_options(isolation_level="AUTOCOMMIT") as adm:
        adm.execute(text("SELECT set_config('alogotrade.lp_role', :r, false)"), {"r": lp_role})
        adm.execute(text("SELECT set_config('alogotrade.lp_pwd', :p, false)"), {"p": lp_pwd})
        try:
            adm.execute(
                text(
                    "DO $$ DECLARE r text := current_setting('alogotrade.lp_role'); "
                    "p text := current_setting('alogotrade.lp_pwd'); "
                    "BEGIN EXECUTE format("
                    "'CREATE ROLE %I WITH LOGIN PASSWORD %L "
                    "NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS', "
                    "r, p); END $$;"
                )
            )
        finally:
            adm.execute(text("SELECT set_config('alogotrade.lp_pwd', '', false)"))
            adm.execute(text("SELECT set_config('alogotrade.lp_role', '', false)"))
        adm.execute(text("SELECT public.grant_quant_runtime_privileges(:r)"), {"r": lp_role})

    from pydantic import SecretStr as _LpSecret

    parsed = urlsplit(settings.DATABASE_URL.get_secret_value())
    host_part = parsed.hostname or "127.0.0.1"
    port_part = f":{parsed.port}" if parsed.port else ""
    lp_url = urlunsplit(
        (parsed.scheme, f"{lp_role}:{lp_pwd}@{host_part}{port_part}", parsed.path, parsed.query, "")
    )
    lp_settings = settings.model_copy(update={"DATABASE_URL": _LpSecret(lp_url)})
    lp_mgr = _LpMgr(lp_settings)
    try:
        lp_priv = _chk_priv(lp_settings)
        assert lp_priv is not None
        assert lp_priv.current_user == lp_role
        assert lp_priv.is_superuser is False
        assert lp_priv.owns_governance_tables is False
        assert lp_priv.least_privilege_compliant is True

        # Legitimate full governance workflow succeeds under least-privilege runtime role
        with lp_mgr.get_session_factory()() as lp_s:
            gov = _LpGov(settings=lp_settings)
            sv_lp, p_lp = gov.create_strategy_version(
                lp_s,
                backtest_run_id=backtest_run_id,
                provided_token="pg-research-secret-token",
            )
            assert (
                gov.run_independent_validation(
                    lp_s, sv_lp.id, provided_token="pg-research-secret-token"
                ).validation_status
                == "PASSED"
            )
            gov.evaluate_eligibility(
                lp_s,
                p_lp.id,
                policy=_LpPol(
                    require_walk_forward=False,
                    require_verified_calendar=False,
                    max_drawdown_pct=None,
                    max_annualized_volatility_pct=None,
                    min_sample_bars=5,
                    min_trades_count=0,
                ),
                provided_token="pg-research-secret-token",
            )
            p_lp, snap_lp = gov.review_promotion(
                lp_s,
                p_lp.id,
                decision="APPROVED",
                provided_token="pg-local-secret-token",
                account_id=account_id,
                starting_paper_capital=Decimal("10000.00"),
                approval_notes="Least-privilege approval workflow verified",
                override_warnings=True,
            )
            assert snap_lp is not None
            gov.revoke_promotion(
                lp_s,
                p_lp.id,
                reason="Least-privilege revocation check",
                provided_token="pg-local-secret-token",
            )
            lp_s.commit()

        # Runtime role CANNOT disable triggers, drop triggers, replace functions, or alter ACLs
        with lp_mgr.get_engine().connect() as lp_conn:
            for privileged_sql in (
                "ALTER TABLE strategy_promotions DISABLE TRIGGER ALL",
                "DROP TRIGGER trg_strategy_promotions_commit_coherence ON strategy_promotions",
                "CREATE OR REPLACE FUNCTION guard_strategy_promotion_state_transition() "
                "RETURNS trigger AS $$ BEGIN RETURN NEW; END; $$ LANGUAGE plpgsql",
                "SELECT grant_quant_runtime_privileges(current_user)",
                "SELECT public.grant_quant_runtime_privileges(current_user)",
                "UPDATE strategy_versions SET parameters_json = '{}'::jsonb",
                "DELETE FROM promotion_audit_events",
                "DELETE FROM strategy_promotions",
                "TRUNCATE TABLE audit_events CASCADE",
                "CREATE TEMP TABLE validation_runs (id uuid)",
                "SELECT count(*) FROM governance_internal.tx_audit_marks",
                "INSERT INTO governance_internal.tx_audit_marks (actor) VALUES ('forged')",
                "UPDATE paper_deployment_snapshots SET deployment_status = 'ACTIVE' "
                "WHERE deployment_status = 'ARCHIVED'",
                "UPDATE strategy_versions SET is_locked = false",
                "CREATE TEMP TABLE strategy_promotions (id uuid)",
                "CREATE TABLE public.evil_unpriv (id int)",
                "ALTER ROLE CURRENT_USER WITH SUPERUSER",
                "SELECT public.grant_quant_runtime_privileges('postgres')",
                "UPDATE journal_entries SET description = 'tampered'",
                "DELETE FROM journal_entries",
                "UPDATE ledger_postings SET amount = 0",
                "DELETE FROM ledger_postings",
                "UPDATE paper_session_events SET summary = 'tampered'",
                "DELETE FROM paper_session_events",
                "DELETE FROM execution_reconciliation_runs",
                "UPDATE order_state_transitions SET reason = 'tampered'",
                "DELETE FROM order_state_transitions",
                "UPDATE corporate_actions SET ratio_or_amount = 0",
                "DELETE FROM corporate_actions",
                "DELETE FROM order_fills",
                "DELETE FROM risk_evaluations",
                "DELETE FROM historical_datasets",
                "DELETE FROM historical_dataset_bars",
                "DELETE FROM backtest_runs",
                "DELETE FROM backtest_orders",
                "DELETE FROM backtest_trades",
                "DELETE FROM backtest_equity_points",
                "DELETE FROM research_experiments",
                "DELETE FROM walk_forward_windows",
                "DELETE FROM optimization_trials",
                "DELETE FROM robustness_results",
                "DELETE FROM portfolio_research_runs",
                "DELETE FROM strategy_comparison_runs",
                "DELETE FROM strategy_versions",
                "DELETE FROM validation_runs",
                "DELETE FROM paper_deployment_snapshots",
                "DELETE FROM data_quality_events",
                "UPDATE data_quality_events SET summary = 'tamper'",
                "DELETE FROM instrument_symbol_history",
                "UPDATE instrument_symbol_history SET change_reason = 'tamper'",
                "DELETE FROM instrument_corporate_actions",
                "DELETE FROM instrument_provider_mappings",
            ):
                with pytest.raises((IntegrityError, InternalError, ProgrammingError)):
                    lp_conn.execute(text(privileged_sql))
                    lp_conn.commit()
                lp_conn.rollback()

            # Unpaired promotion_audit_events / audit_events INSERT attacks without real transition
            with pytest.raises((IntegrityError, InternalError, ProgrammingError)):
                lp_conn.execute(
                    text(
                        "INSERT INTO promotion_audit_events ("
                        "promotion_id, strategy_version_id, from_state, to_state, "
                        "action, actor, request_id, reason, evidence_json, occurred_at"
                        ") SELECT id, strategy_version_id, 'ELIGIBLE_FOR_REVIEW', "
                        "'APPROVED_FOR_PAPER', 'HUMAN_APPROVED', 'pg-pm', 'req-forge', "
                        "'forged unpaired pae', '{}'::jsonb, NOW() "
                        "FROM strategy_promotions WHERE id = :pid"
                    ),
                    {"pid": str(p_lp.id)},
                )
                lp_conn.commit()
            lp_conn.rollback()

            with pytest.raises((IntegrityError, InternalError, ProgrammingError)):
                lp_conn.execute(
                    text(
                        "INSERT INTO audit_events ("
                        "request_id, event_type, entity_type, entity_id, actor, "
                        "payload, occurred_at"
                        ") VALUES ('req-forge', 'PROMOTION_HUMAN_APPROVED', "
                        "'strategy_promotion', :pid, 'pg-pm', "
                        "CAST(:pl AS jsonb), NOW())"
                    ),
                    {
                        "pid": str(p_lp.id),
                        "pl": (
                            f'{{"promotion_id":"{p_lp.id}",'
                            '"from_state":"ELIGIBLE_FOR_REVIEW",'
                            '"to_state":"APPROVED_FOR_PAPER"}'
                        ),
                    },
                )
                lp_conn.commit()
            lp_conn.rollback()

            # Direct INSERT PENDING -> UPDATE PASSED validation_runs forgery must fail
            forged_vr_id = str(uuid.uuid4())
            with pytest.raises((IntegrityError, InternalError, ProgrammingError)):
                lp_conn.execute(
                    text(
                        "INSERT INTO validation_runs ("
                        "id, strategy_version_id, strategy_id, version_number, "
                        "config_hash_sha256, backtest_run_id, dataset_id, "
                        "dataset_checksum_sha256, quant_engine_version, "
                        "reference_validation_version, test_suite_id, "
                        "tolerance_profile_json, validation_status, failed_check_count, "
                        "total_check_count, results_summary_json, validated_by, "
                        "validation_timestamp, created_at"
                        ") SELECT "
                        ":vid, id, strategy_id, version_number, config_hash_sha256, "
                        "backtest_run_id, dataset_id, dataset_checksum_sha256, "
                        "'p2', 'v2', 'suite', '{}'::jsonb, 'PENDING', 0, 0, "
                        "'{}'::jsonb, 'system:independent_verifier', now(), now() "
                        "FROM strategy_versions WHERE id = :svid"
                    ),
                    {"vid": forged_vr_id, "svid": str(sv_lp.id)},
                )
                lp_conn.execute(
                    text(
                        "UPDATE validation_runs SET validation_status = 'PASSED', "
                        "total_check_count = 1, results_summary_json = CAST(:sum_json AS jsonb) "
                        "WHERE id = :vid"
                    ),
                    {"vid": forged_vr_id, "sum_json": '{"checks":[]}'},
                )
                lp_conn.commit()
            lp_conn.rollback()

            # Tampered PaperDeploymentSnapshot INSERT under lp_role must fail
            with pytest.raises((IntegrityError, InternalError, ProgrammingError)):
                lp_conn.execute(
                    text(
                        "INSERT INTO paper_deployment_snapshots ("
                        "id, snapshot_version, strategy_version_id, promotion_id, "
                        "account_id, instrument_id, instrument_universe_json, parameters_json, "
                        "risk_config_json, starting_paper_capital, calendar_code, "
                        "calendar_verification_status, fee_schedule_code, "
                        "execution_assumptions_json, dataset_id, dataset_version, "
                        "dataset_checksum_sha256, session_config_json, "
                        "snapshot_checksum_sha256, deployment_status, approved_by, "
                        "approved_at, created_at, updated_at"
                        ") SELECT :sid, 99, :svid, :pid, account_id, instrument_id, "
                        "instrument_universe_json, parameters_json, "
                        "CAST(:rc_json AS jsonb), "
                        "starting_paper_capital, calendar_code, calendar_verification_status, "
                        "fee_schedule_code, execution_assumptions_json, dataset_id, "
                        "dataset_version, dataset_checksum_sha256, session_config_json, "
                        "snapshot_checksum_sha256, 'ACTIVE', 'pg-pm', now(), now(), now() "
                        "FROM paper_deployment_snapshots WHERE promotion_id = :pid LIMIT 1"
                    ),
                    {
                        "sid": str(uuid.uuid4()),
                        "svid": str(sv_lp.id),
                        "pid": str(p_lp.id),
                        "rc_json": '{"allow_short_selling":true,"leverage":"1.0"}',
                    },
                )
                lp_conn.commit()
            lp_conn.rollback()

            # All 6 reviewer fields & post-revocation restore blocked under lp_role
            for rev_sql in (
                "UPDATE strategy_promotions SET current_state = 'APPROVED_FOR_PAPER', "
                "approval_decision = 'APPROVED' WHERE id = :pid",
                "UPDATE strategy_promotions SET reviewer_id = 'forged-pm' WHERE id = :pid",
                "UPDATE strategy_promotions SET reviewer_role = NULL WHERE id = :pid",
                "UPDATE strategy_promotions SET approval_timestamp = NOW() WHERE id = :pid",
                "UPDATE strategy_promotions SET approval_notes = 'forged' WHERE id = :pid",
                "UPDATE strategy_promotions SET rejection_reason = 'clean' WHERE id = :pid",
                "UPDATE strategy_promotions SET approved_risk_config_json = '{}'::jsonb "
                "WHERE id = :pid",
            ):
                with pytest.raises((IntegrityError, InternalError, ProgrammingError)):
                    lp_conn.execute(text(rev_sql), {"pid": str(p_lp.id)})
                    lp_conn.commit()
                lp_conn.rollback()

            # SAVEPOINT/ROLLBACK TO SAVEPOINT leaves outer tx clean and forged row rejected
            with lp_conn.begin():
                with pytest.raises((IntegrityError, InternalError, ProgrammingError)):
                    with lp_conn.begin_nested():
                        lp_conn.execute(
                            text(
                                "UPDATE strategy_promotions SET reviewer_id = 'sp-forger' "
                                "WHERE id = :pid"
                            ),
                            {"pid": str(p_lp.id)},
                        )

            # Direct INSERT of PASSED into validation_runs must fail BEFORE INSERT guard
            with pytest.raises((IntegrityError, InternalError, ProgrammingError)):
                lp_conn.execute(
                    text(
                        "INSERT INTO validation_runs ("
                        "id, strategy_version_id, strategy_id, version_number, "
                        "config_hash_sha256, backtest_run_id, dataset_id, "
                        "dataset_checksum_sha256, quant_engine_version, "
                        "reference_validation_version, test_suite_id, "
                        "tolerance_profile_json, validation_status, failed_check_count, "
                        "total_check_count, results_summary_json, validated_by, "
                        "validation_timestamp, created_at"
                        ") SELECT "
                        ":vid, id, strategy_id, version_number, config_hash_sha256, "
                        "backtest_run_id, dataset_id, dataset_checksum_sha256, "
                        "'p2', 'v2', 'suite', '{}'::jsonb, 'PASSED', 0, 1, "
                        "'{}'::jsonb, 'attacker', now(), now() "
                        "FROM strategy_versions LIMIT 1"
                    ),
                    {"vid": str(uuid.uuid4())},
                )
                lp_conn.commit()
            lp_conn.rollback()

            # Verify Phase 6 operations report & reconciliation run cleanly as quant_app
            from backend.core.domain import MarketBar, MarketBarMetadata
            from backend.execution.operations_report import PaperOperationsReportService
            from backend.market_data.ingestion import validate_execution_bar
            from backend.market_data.providers import ProviderIngestionBatch

            with lp_mgr.get_session_factory()() as lp_ro_sess:
                lp_rec = ExecutionReconciliationService(settings=lp_settings).reconcile_account(
                    lp_ro_sess, account_id=account_id, persist=True, request_id="lp-p6-rec"
                )
                assert lp_rec.status == "BALANCED"
                ops_pg = PaperOperationsReportService(settings=lp_settings).build_account_report(
                    lp_ro_sess, account_id=account_id
                )
                assert ops_pg.account_id == account_id
                assert len(ops_pg.daily_summaries) >= 1
                assert ops_pg.latest_reconciliation["status"] == "BALANCED"

                # Verify delayed intraday & delayed EOD policy fail closed on real PostgreSQL rows
                inst_pg = InstrumentService().register_instrument(
                    lp_ro_sess,
                    symbol=f"DL{uuid.uuid4().hex[:5].upper()}",
                    exchange="NSE",
                    region=MarketRegion.INDIA,
                    asset_class=AssetClass.EQUITY,
                    currency="INR",
                    tick_size=Decimal("0.05"),
                    lot_size=Decimal("1"),
                    calendar_code="NSE_CASH",
                )
                spec_pg = InstrumentService().to_spec(inst_pg)
                now_pg = datetime.now(UTC)
                MarketDataIngestionService().ingest_batch(
                    lp_ro_sess,
                    inst_pg.id,
                    ProviderIngestionBatch(
                        bars=(
                            MarketBar(
                                instrument=spec_pg.instrument_id,
                                timestamp=now_pg,
                                open=Decimal("100"),
                                high=Decimal("102"),
                                low=Decimal("99"),
                                close=Decimal("101"),
                                volume=Decimal("1000"),
                            ),
                        ),
                        metadata=MarketBarMetadata(
                            timeframe="1m",
                            source="delayed_vendor_pg",
                            is_delayed=True,
                            delay_minutes=15,
                            license_note="PG delayed feed guard test",
                        ),
                    ),
                )
                bar_pg = MarketDataIngestionService().get_latest_bar(
                    lp_ro_sess, inst_pg.id, timeframe="1m"
                )
                ok_del, code_del, _ = validate_execution_bar(
                    bar_pg,
                    instrument_timezone=inst_pg.timezone,
                    as_of_utc=now_pg,
                    settings=lp_settings,
                    expected_timeframe="1m",
                )
                assert ok_del is False and code_del == "DELAYED_DATA"
                lp_ro_sess.commit()

            # GUC spoofing attack: setting alogotrade.tx_pae_events manually must NOT authorize
            # promotion transition without real SECURITY DEFINER governance_internal marks.
            with pytest.raises((IntegrityError, InternalError, ProgrammingError)):
                lp_conn.execute(
                    text("SELECT set_config('alogotrade.tx_pae_events', :payload, true)"),
                    {
                        "payload": (
                            f'[{{"promotion_id":"{p_lp.id}","from_state":"PAPER_REJECTED",'
                            f'"to_state":"PAPER_ARCHIVED","action":"ARCHIVED"}}]'
                        )
                    },
                )
                lp_conn.execute(
                    text(
                        "UPDATE strategy_promotions SET current_state = 'PAPER_ARCHIVED' "
                        "WHERE id = :pid"
                    ),
                    {"pid": str(p_lp.id)},
                )
                lp_conn.commit()
            lp_conn.rollback()

            # Phase 8 PostgreSQL runtime check: pg_insert OHLCV conflict, CAs, mappings & ACLs
            from backend.market_data.corporate_actions import CorporateActionRegistryService
            from backend.market_data.providers.csv_provider import NseBhavcopyCsvAdapter

            with lp_mgr.get_session_factory()() as p8_sess:
                p8_inst_svc = InstrumentService()
                p8_inst = p8_inst_svc.register_instrument(
                    p8_sess,
                    symbol="PGP8INFY",
                    exchange="NSE",
                    region=MarketRegion.INDIA,
                    asset_class=AssetClass.EQUITY,
                    currency="INR",
                    tick_size=Decimal("0.05"),
                    lot_size=Decimal("1"),
                    calendar_code="NSE_CASH",
                )
                p8_inst_svc.add_provider_mapping(
                    p8_sess,
                    instrument_id=p8_inst.id,
                    provider="stooq_eod",
                    provider_symbol="pg8infy.in",
                )
                p8_spec = p8_inst_svc.to_spec(p8_inst)
                p8_ing_svc = MarketDataIngestionService(p8_inst_svc)
                bhav1 = NseBhavcopyCsvAdapter().parse_bhavcopy_csv(
                    "SYMBOL,SERIES,OPEN,HIGH,LOW,CLOSE,TOTTRDQTY,TIMESTAMP\n"
                    "PGP8INFY,EQ,1800,1820,1790,1800,5000,09-JAN-2026\n"
                    "PGP8INFY,EQ,900,915,890,900,10000,12-JAN-2026\n",
                    p8_spec,
                )
                sum_pg1 = p8_ing_svc.ingest_batch(p8_sess, p8_inst.id, bhav1, ingest_actor="pg16")
                assert sum_pg1.bars_inserted == 2
                bhav_conflict = NseBhavcopyCsvAdapter().parse_bhavcopy_csv(
                    "SYMBOL,SERIES,OPEN,HIGH,LOW,CLOSE,TOTTRDQTY,TIMESTAMP\n"
                    "PGP8INFY,EQ,1800,1850,1790,1840,5000,09-JAN-2026\n",
                    p8_spec,
                )
                sum_pg2 = p8_ing_svc.ingest_batch(
                    p8_sess, p8_inst.id, bhav_conflict, ingest_actor="pg16"
                )
                assert sum_pg2.bars_conflicted == 1
                assert p8_ing_svc.query_bars(p8_sess, p8_inst.id, timeframe="1d")[
                    0
                ].close == Decimal("1800")
                from backend.market_data.datasets import HistoricalDatasetService

                bhav3 = NseBhavcopyCsvAdapter().parse_bhavcopy_csv(
                    "SYMBOL,SERIES,OPEN,HIGH,LOW,CLOSE,TOTTRDQTY,TIMESTAMP\n"
                    "PGP8INFY,EQ,860,870,855,864,12000,13-JAN-2026\n",
                    p8_spec,
                )
                sum_pg3 = p8_ing_svc.ingest_batch(p8_sess, p8_inst.id, bhav3, ingest_actor="pg16")
                assert sum_pg3.bars_inserted == 1

                ca_svc = CorporateActionRegistryService(p8_inst_svc)
                ca_svc.record_action(
                    p8_sess,
                    instrument_id=p8_inst.id,
                    action_type="SPLIT",
                    ex_date=date(2026, 1, 12),
                    ratio=Decimal("2"),
                )
                ca_svc.record_action(
                    p8_sess,
                    instrument_id=p8_inst.id,
                    action_type="RIGHTS",
                    ex_date=date(2026, 1, 13),
                    subscription_price=Decimal("720"),
                    rights_existing_shares=Decimal("4"),
                    rights_new_shares=Decimal("1"),
                )
                adj_strict = ca_svc.compute_adjusted_series(p8_sess, p8_inst.id, timeframe="1d")
                assert len(adj_strict.applied_actions) == 0
                assert len(adj_strict.excluded_actions) == 2
                adj_res = ca_svc.compute_adjusted_series(
                    p8_sess, p8_inst.id, timeframe="1d", include_unverified=True
                )
                assert adj_res.is_verified_adjustment is False
                # Split factor 0.5 * Rights TERP factor ((900*4+720)/5/900 = 0.96) = 0.48
                assert adj_res.bars[0].adjusted_close == Decimal("864.00000000")
                assert adj_res.bars[1].adjusted_close == Decimal("864.00000000")

                p8_ds_svc = HistoricalDatasetService(p8_inst_svc)
                p8_raw_ds = p8_ds_svc.import_csv_dataset(
                    p8_sess,
                    instrument_id=p8_inst.id,
                    timeframe="1d",
                    csv_text=(
                        "timestamp,open,high,low,close,volume\n"
                        "2026-01-09,1800,1820,1790,1800,5000\n"
                        "2026-01-12,900,915,890,900,10000\n"
                        "2026-01-13,860,870,855,864,12000\n"
                    ),
                )
                p8_adj_ds = p8_ds_svc.derive_adjusted_dataset(
                    p8_sess,
                    raw_dataset_id=p8_raw_ds.dataset.id,
                    eligibility_policy="INCLUDE_UNVERIFIED",
                    include_unverified=True,
                )
                assert p8_adj_ds.parent_dataset_id == p8_raw_ds.dataset.id
                assert p8_adj_ds.adjustment_metadata_json is not None
                p8_applied = p8_adj_ds.adjustment_metadata_json["applied_ca_ids"]
                assert isinstance(p8_applied, list) and len(p8_applied) == 2
                p8_sess.commit()

            # Real PostgreSQL ACL, sequence, function, default-ACL & future-object restore parity
            pg_container = os.environ.get("PQTS_PG_CONTAINER", "").strip()
            bash_exe_acl = shutil.which("bash")
            ps_exe_acl = shutil.which("powershell.exe") or shutil.which("pwsh")
            has_native_pg_tools = all(
                shutil.which(cmd) for cmd in ("pg_dump", "pg_restore", "psql", "createdb")
            )
            run_sh_acl = os.name != "nt" and bash_exe_acl is not None and has_native_pg_tools
            run_ps_acl = (
                os.name == "nt"
                and ps_exe_acl is not None
                and (bool(pg_container) or has_native_pg_tools)
            )
            if (run_sh_acl or run_ps_acl) and parsed.username and parsed.password:
                repo_root = Path(__file__).resolve().parents[2]
                src_db_acl = parsed.path.lstrip("/")
                restore_db_acl = f"{src_db_acl}_acl_restore"[:63]
                host_acl = parsed.hostname or "127.0.0.1"
                port_acl = parsed.port or 5432
                restore_admin_url = (
                    f"postgresql+psycopg://{parsed.username}:{parsed.password}@"
                    f"{host_acl}:{port_acl}/{restore_db_acl}"
                )
                restore_lp_url = f"postgresql+psycopg://{lp_role}:{lp_pwd}@{host_acl}:{port_acl}/{restore_db_acl}"

                def _snapshot_catalog(conn_obj: object, role_name: str) -> dict[str, object]:
                    from sqlalchemy import Connection

                    assert isinstance(conn_obj, Connection)
                    tables = conn_obj.execute(
                        text(
                            "SELECT c.relname, pg_get_userbyid(c.relowner), "
                            "has_table_privilege(:r, format('public.%I', c.relname), 'SELECT'), "
                            "has_table_privilege(:r, format('public.%I', c.relname), 'INSERT'), "
                            "has_table_privilege(:r, format('public.%I', c.relname), 'UPDATE'), "
                            "has_table_privilege(:r, format('public.%I', c.relname), 'DELETE'), "
                            "has_table_privilege(:r, format('public.%I', c.relname), "
                            "'TRUNCATE'), "
                            "has_table_privilege(:r, format('public.%I', c.relname), 'TRIGGER'), "
                            "has_table_privilege('public', format('public.%I', c.relname), "
                            "'SELECT'), "
                            "has_table_privilege('public', format('public.%I', c.relname), "
                            "'INSERT'), "
                            "has_table_privilege('public', format('public.%I', c.relname), "
                            "'UPDATE'), "
                            "has_table_privilege('public', format('public.%I', c.relname), "
                            "'DELETE') "
                            "FROM pg_class c "
                            "JOIN pg_namespace n ON n.oid = c.relnamespace "
                            "WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p') "
                            "ORDER BY c.relname"
                        ),
                        {"r": role_name},
                    ).fetchall()
                    col_privs = conn_obj.execute(
                        text(
                            "SELECT table_name, column_name, privilege_type "
                            "FROM information_schema.column_privileges "
                            "WHERE table_schema = 'public' AND grantee = :r "
                            "ORDER BY table_name, column_name, privilege_type"
                        ),
                        {"r": role_name},
                    ).fetchall()
                    sequences = conn_obj.execute(
                        text(
                            "SELECT c.relname, pg_get_userbyid(c.relowner), "
                            "has_sequence_privilege(:r, format('public.%I', c.relname), "
                            "'USAGE'), "
                            "has_sequence_privilege(:r, format('public.%I', c.relname), "
                            "'SELECT'), "
                            "has_sequence_privilege(:r, format('public.%I', c.relname), "
                            "'UPDATE'), "
                            "has_sequence_privilege('public', format('public.%I', c.relname), "
                            "'USAGE') "
                            "FROM pg_class c "
                            "JOIN pg_namespace n ON n.oid = c.relnamespace "
                            "WHERE n.nspname = 'public' AND c.relkind = 'S' "
                            "ORDER BY c.relname"
                        ),
                        {"r": role_name},
                    ).fetchall()
                    functions = conn_obj.execute(
                        text(
                            "SELECT p.proname, p.oid::regprocedure::text, "
                            "has_function_privilege(:r, p.oid, 'EXECUTE'), "
                            "has_function_privilege('public', p.oid, 'EXECUTE') "
                            "FROM pg_proc p "
                            "JOIN pg_namespace n ON n.oid = p.pronamespace "
                            "WHERE n.nspname = 'public' "
                            "ORDER BY p.oid::regprocedure::text"
                        ),
                        {"r": role_name},
                    ).fetchall()
                    default_acls = conn_obj.execute(
                        text(
                            "SELECT pg_get_userbyid(d.defaclrole), n.nspname, d.defaclobjtype, "
                            "COALESCE(array_to_string(d.defaclacl, ','), '') "
                            "FROM pg_default_acl d "
                            "LEFT JOIN pg_namespace n ON n.oid = d.defaclnamespace "
                            "ORDER BY 1, 2, 3, 4"
                        )
                    ).fetchall()
                    role_info = conn_obj.execute(
                        text(
                            "SELECT rolcanlogin, rolsuper, rolcreatedb, rolcreaterole, "
                            "rolinherit, rolbypassrls, "
                            "EXISTS(SELECT 1 FROM pg_auth_members m "
                            "JOIN pg_roles g ON g.oid = m.roleid "
                            "JOIN pg_roles u ON u.oid = m.member "
                            "WHERE g.rolname = 'quant_app_role' AND u.rolname = :r) "
                            "FROM pg_roles WHERE rolname = :r"
                        ),
                        {"r": role_name},
                    ).fetchone()
                    schema_sec = {
                        "pub_usage_lp": conn_obj.execute(
                            text("SELECT has_schema_privilege(:r, 'public', 'USAGE')"),
                            {"r": role_name},
                        ).scalar_one(),
                        "pub_create_lp": conn_obj.execute(
                            text("SELECT has_schema_privilege(:r, 'public', 'CREATE')"),
                            {"r": role_name},
                        ).scalar_one(),
                        "pub_create_public": conn_obj.execute(
                            text("SELECT has_schema_privilege('public', 'public', 'CREATE')")
                        ).scalar_one(),
                        "gov_usage_lp": conn_obj.execute(
                            text("SELECT has_schema_privilege(:r, 'governance_internal', 'USAGE')"),
                            {"r": role_name},
                        ).scalar_one(),
                        "gov_usage_public": conn_obj.execute(
                            text(
                                "SELECT has_schema_privilege("
                                "'public', 'governance_internal', 'USAGE')"
                            )
                        ).scalar_one(),
                        "db_temp_lp": conn_obj.execute(
                            text("SELECT has_database_privilege(:r, current_database(), 'TEMP')"),
                            {"r": role_name},
                        ).scalar_one(),
                        "db_temp_public": conn_obj.execute(
                            text(
                                "SELECT has_database_privilege("
                                "'public', current_database(), 'TEMP')"
                            )
                        ).scalar_one(),
                        "tz": str(conn_obj.execute(text("SHOW TIMEZONE;")).scalar_one()).strip(),
                    }
                    return {
                        "tables": [tuple(r) for r in tables],
                        "col_privs": [tuple(r) for r in col_privs],
                        "sequences": [tuple(r) for r in sequences],
                        "functions": [tuple(r) for r in functions],
                        "default_acls": [tuple(r) for r in default_acls],
                        "role_info": tuple(role_info) if role_info is not None else None,
                        "schema_sec": schema_sec,
                    }

                with manager.get_engine().connect() as src_cat_conn:
                    src_cat = _snapshot_catalog(src_cat_conn, lp_role)

                with tempfile.TemporaryDirectory() as tmpdir_acl:
                    env_acl = os.environ.copy()
                    for acl_k in (
                        "APP_DB_PASSWORD",
                        "BACKEND_DB_PASSWORD",
                        "APP_DB_USER",
                        "BACKEND_DB_USER",
                        "CONTAINER_NAME",
                    ):
                        env_acl.pop(acl_k, None)
                    env_acl["PQTS_SKIP_DOTENV"] = "1"
                    env_acl["BACKUP_DIR"] = tmpdir_acl
                    env_acl["POSTGRES_HOST"] = parsed.hostname or "127.0.0.1"
                    env_acl["POSTGRES_PORT"] = str(parsed.port or 5432)
                    env_acl["POSTGRES_DB"] = src_db_acl
                    env_acl["POSTGRES_USER"] = parsed.username
                    env_acl["POSTGRES_PASSWORD"] = parsed.password

                    if run_ps_acl and ps_exe_acl is not None:
                        b_args = [
                            ps_exe_acl,
                            "-NoProfile",
                            "-ExecutionPolicy",
                            "Bypass",
                            "-File",
                            str(repo_root / "scripts" / "backup_postgres.ps1"),
                            "-BackupDir",
                            tmpdir_acl,
                        ]
                        if pg_container:
                            b_args.extend(["-ContainerName", pg_container])
                        subprocess.run(b_args, env=env_acl, check=True)  # noqa: S603
                    else:
                        assert bash_exe_acl is not None
                        subprocess.run(  # noqa: S603
                            [bash_exe_acl, str(repo_root / "scripts" / "backup_postgres.sh")],
                            env=env_acl,
                            check=True,
                        )

                    dumps_acl = list(Path(tmpdir_acl).glob(f"{src_db_acl}_*.dump"))
                    assert len(dumps_acl) == 1

                    # Ensure restore works cleanly even if lp_role is pre-created from a clean state
                    # (existing lp_role password preserved while membership & ACLs are restored)
                    if run_ps_acl and ps_exe_acl is not None:
                        r_args = [
                            ps_exe_acl,
                            "-NoProfile",
                            "-ExecutionPolicy",
                            "Bypass",
                            "-File",
                            str(repo_root / "scripts" / "restore_postgres.ps1"),
                            "-BackupFile",
                            str(dumps_acl[0]),
                            "-TargetDatabase",
                            restore_db_acl,
                        ]
                        if pg_container:
                            r_args.extend(["-ContainerName", pg_container])
                        subprocess.run(r_args, env=env_acl, check=True)  # noqa: S603
                    else:
                        assert bash_exe_acl is not None
                        subprocess.run(  # noqa: S603
                            [
                                bash_exe_acl,
                                str(repo_root / "scripts" / "restore_postgres.sh"),
                                "--backup-file",
                                str(dumps_acl[0]),
                                "--target-db",
                                restore_db_acl,
                            ],
                            env=env_acl,
                            check=True,
                        )

                rest_admin_mgr = DatabaseManager(
                    Settings(_env_file=None, DATABASE_URL=restore_admin_url, TRADING_MODE="paper")
                )
                rest_lp_mgr = DatabaseManager(
                    Settings(_env_file=None, DATABASE_URL=restore_lp_url, TRADING_MODE="paper")
                )
                try:
                    with rest_admin_mgr.get_engine().connect() as rest_cat_conn:
                        rest_cat = _snapshot_catalog(rest_cat_conn, lp_role)

                    assert rest_cat == src_cat
                    rest_tables = rest_cat["tables"]
                    assert isinstance(rest_tables, list) and len(rest_tables) >= 44
                    # Least-privilege runtime role cannot delete Phase 7/8 protected tables
                    with rest_lp_mgr.get_engine().connect() as p7_lp_conn:
                        for p78_blocked_sql in (
                            "DELETE FROM strategy_evaluation_reports",
                            "DELETE FROM data_quality_events",
                            "UPDATE data_quality_events SET summary = 'tamper'",
                            "DELETE FROM instrument_symbol_history",
                            "DELETE FROM instrument_corporate_actions",
                            "DELETE FROM instrument_provider_mappings",
                        ):
                            with pytest.raises((IntegrityError, InternalError, ProgrammingError)):
                                p7_lp_conn.execute(text(p78_blocked_sql))
                                p7_lp_conn.commit()
                            p7_lp_conn.rollback()
                    rest_sec = rest_cat["schema_sec"]
                    assert isinstance(rest_sec, dict)
                    assert rest_sec["tz"] == "UTC"
                    assert rest_sec["db_temp_lp"] is False
                    assert rest_sec["db_temp_public"] is False
                    assert rest_sec["pub_create_public"] is False
                    assert rest_sec["gov_usage_lp"] is False

                    # Verify future table + sequence created on restored DB inherit default ACLs
                    with rest_admin_mgr.get_engine().begin() as fut_conn:
                        fut_conn.execute(
                            text(
                                "CREATE TABLE public._acl_restore_future_tbl ("
                                "id SERIAL PRIMARY KEY, val text NOT NULL);"
                            )
                        )
                    with rest_admin_mgr.get_engine().connect() as fut_chk:
                        assert fut_chk.execute(
                            text(
                                "SELECT "
                                "has_table_privilege(:r, 'public._acl_restore_future_tbl', "
                                "'SELECT'), "
                                "has_table_privilege(:r, 'public._acl_restore_future_tbl', "
                                "'INSERT'), "
                                "has_table_privilege(:r, 'public._acl_restore_future_tbl', "
                                "'UPDATE'), "
                                "has_table_privilege(:r, 'public._acl_restore_future_tbl', "
                                "'DELETE'), "
                                "has_table_privilege('public', "
                                "'public._acl_restore_future_tbl', 'SELECT'), "
                                "has_sequence_privilege(:r, "
                                "'public._acl_restore_future_tbl_id_seq', 'USAGE')"
                            ),
                            {"r": lp_role},
                        ).fetchone() == (True, True, True, False, False, True)
                    with rest_admin_mgr.get_engine().begin() as fut_drop:
                        fut_drop.execute(
                            text("DROP TABLE IF EXISTS public._acl_restore_future_tbl;")
                        )

                    # Restored DB must enforce function, schema, and immutable audit blocks
                    with rest_lp_mgr.get_engine().connect() as r_lp_conn:
                        for blocked_sql in (
                            "SELECT public.grant_quant_runtime_privileges(current_user)",
                            "SELECT * FROM governance_internal.tx_audit_marks",
                            "DELETE FROM audit_events",
                            "UPDATE journal_entries SET memo = 'tamper'",
                        ):
                            with pytest.raises((IntegrityError, InternalError, ProgrammingError)):
                                r_lp_conn.execute(text(blocked_sql))
                                r_lp_conn.commit()
                            r_lp_conn.rollback()

                    with rest_lp_mgr.get_session_factory()() as r_lp_sess:
                        rep_rest_lp = ExecutionReconciliationService(
                            settings=lp_settings
                        ).reconcile_account(r_lp_sess, account_id=account_id)
                        assert rep_rest_lp.status == "BALANCED"
                        assert rep_rest_lp.discrepancy_count == 0
                finally:
                    rest_lp_mgr.dispose()
                    rest_admin_mgr.dispose()
                    with (
                        manager.get_engine()
                        .connect()
                        .execution_options(isolation_level="AUTOCOMMIT") as drop_acl
                    ):
                        drop_acl.execute(
                            text(f'DROP DATABASE IF EXISTS "{restore_db_acl}" WITH (FORCE);')
                        )
    finally:
        lp_mgr.dispose()
        with (
            manager.get_engine()
            .connect()
            .execution_options(isolation_level="AUTOCOMMIT") as adm_clean
        ):
            adm_clean.execute(
                text("SELECT set_config('alogotrade.lp_role', :r, false)"), {"r": lp_role}
            )
            try:
                adm_clean.execute(
                    text(
                        "DO $$ DECLARE r text := current_setting('alogotrade.lp_role'); BEGIN "
                        "IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN "
                        "  EXECUTE format("
                        "    'ALTER DEFAULT PRIVILEGES IN SCHEMA public "
                        "REVOKE ALL ON TABLES FROM %I', r); "
                        "  EXECUTE format("
                        "    'ALTER DEFAULT PRIVILEGES IN SCHEMA public "
                        "REVOKE ALL ON SEQUENCES FROM %I', r); "
                        "  EXECUTE format("
                        "    'REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA public FROM %I', r); "
                        "  EXECUTE format("
                        "    'REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public FROM %I', "
                        "    r); "
                        "  EXECUTE format('REVOKE ALL PRIVILEGES ON SCHEMA public FROM %I', r); "
                        "  EXECUTE format("
                        "    'REVOKE ALL PRIVILEGES ON SCHEMA governance_internal FROM %I', r); "
                        "  EXECUTE format('DROP ROLE %I', r); "
                        "END IF; END $$;"
                    )
                )
            finally:
                adm_clean.execute(text("SELECT set_config('alogotrade.lp_role', '', false)"))


def test_postgres_live_rights_accounting_and_quant_app_acls() -> None:
    """Verify 0020 rights accounting on live PG16 under least-privilege ACLs & downgrade guard."""
    explicit_test_url = resolve_safe_test_database_url()
    if explicit_test_url is None:
        if os.environ.get("REQUIRE_POSTGRES_TESTS") == "1":
            pytest.fail("TEST_DATABASE_URL is not configured but REQUIRE_POSTGRES_TESTS=1")
        pytest.skip("Set explicit TEST_DATABASE_URL to run PostgreSQL rights accounting tests.")

    from urllib.parse import urlsplit, urlunsplit

    from pydantic import SecretStr

    from backend.core.domain import ExecutionEnvironment, FeeBreakdown
    from backend.core.exceptions import DomainValidationError
    from backend.storage.database import check_database_privileges

    alembic_cfg = Config("alembic.ini")
    with isolated_test_database(explicit_test_url) as iso_db:
        safe_url = iso_db.url
        alembic_cfg.set_main_option("sqlalchemy.url", safe_url)
        command.upgrade(alembic_cfg, "0021_phase9_portfolio_risk")
        command.upgrade(alembic_cfg, "0022_phase10_portfolio")
        command.upgrade(alembic_cfg, "0023_phase11_paper_lifecycle")
        command.upgrade(alembic_cfg, "head")
        # Exercise safe Phase 12 & Phase 11 downgrades & re-upgrades on PostgreSQL
        command.downgrade(alembic_cfg, "0023_phase11_paper_lifecycle")
        command.downgrade(alembic_cfg, "0022_phase10_portfolio")
        command.upgrade(alembic_cfg, "head")
        pg_rev_token = f"Pg11Rev-{uuid.uuid4().hex}"
        admin_settings = Settings(
            _env_file=None,
            DATABASE_URL=safe_url,
            TRADING_MODE="paper",
            PROMOTION_AUTHORIZED_REVIEWERS=["operator_pg"],
            PROMOTION_REVIEWER_TOKEN=SecretStr(pg_rev_token),
            PROMOTION_REVIEWER_ROLES={
                "operator_pg": ["PORTFOLIO_MANAGER", "RISK_REVIEWER", "RESEARCH_OWNER"]
            },
        )
        admin_mgr = DatabaseManager(admin_settings)
        with admin_mgr.get_session_factory()() as seed_sess:
            MarketCalendarService().seed_defaults(seed_sess)
            FeeScheduleService().seed_defaults(seed_sess)
            seed_sess.commit()
        lp_role = f"pqts_rights_{uuid.uuid4().hex[:10]}"
        lp_pwd = f"Lp!{uuid.uuid4().hex}"
        try:
            with (
                admin_mgr.get_engine()
                .connect()
                .execution_options(isolation_level="AUTOCOMMIT") as adm
            ):
                ver = str(
                    adm.execute(text("SELECT version_num FROM alembic_version;")).scalar_one()
                )
                assert ver == "0024_phase12_global_markets"
                adm.execute(
                    text("SELECT set_config('alogotrade.lp_role', :r, false)"), {"r": lp_role}
                )
                adm.execute(
                    text("SELECT set_config('alogotrade.lp_pwd', :p, false)"), {"p": lp_pwd}
                )
                try:
                    adm.execute(
                        text(
                            "DO $$ DECLARE r text := current_setting('alogotrade.lp_role'); "
                            "p text := current_setting('alogotrade.lp_pwd'); "
                            "BEGIN EXECUTE format("
                            "'CREATE ROLE %I WITH LOGIN PASSWORD %L "
                            "NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT "
                            "NOREPLICATION NOBYPASSRLS', r, p); END $$;"
                        )
                    )
                finally:
                    adm.execute(text("SELECT set_config('alogotrade.lp_pwd', '', false)"))
                    adm.execute(text("SELECT set_config('alogotrade.lp_role', '', false)"))
                adm.execute(
                    text("SELECT public.grant_quant_runtime_privileges(:r)"), {"r": lp_role}
                )

            parsed = urlsplit(safe_url)
            host_part = parsed.hostname or "127.0.0.1"
            port_part = f":{parsed.port}" if parsed.port else ""
            lp_url = urlunsplit(
                (
                    parsed.scheme,
                    f"{lp_role}:{lp_pwd}@{host_part}{port_part}",
                    parsed.path,
                    parsed.query,
                    "",
                )
            )
            lp_settings = admin_settings.model_copy(update={"DATABASE_URL": SecretStr(lp_url)})
            lp_priv = check_database_privileges(lp_settings)
            assert lp_priv is not None and lp_priv.least_privilege_compliant is True
            lp_mgr = DatabaseManager(lp_settings)
            try:
                with lp_mgr.get_session_factory()() as sess:
                    inst_svc = InstrumentService()
                    inst = inst_svc.register_instrument(
                        sess,
                        symbol="PGRIGHTS",
                        exchange="NSE",
                        region=MarketRegion.INDIA,
                        asset_class=AssetClass.EQUITY,
                        currency="INR",
                        tick_size=Decimal("0.05"),
                        lot_size=Decimal("1"),
                        calendar_code="NSE_CASH",
                    )
                    ing_svc = MarketDataIngestionService(inst_svc)
                    batch = CsvMarketDataProvider().parse_csv_text(
                        "timestamp,open,high,low,close,volume\n"
                        "2026-02-09T10:00:00Z,100,105,98,100,5000\n"
                        "2026-02-10T10:00:00Z,95,97,94,96,5000\n",
                        inst_svc.to_spec(inst),
                        timeframe="1d",
                    )
                    ing_svc.ingest_batch(sess, inst.id, batch, ingest_actor="pg-rights")

                    ledger = PortfolioAccountingService(ing_svc)
                    acct = ledger.create_account(
                        sess,
                        name="pg16-rights-acct",
                        base_currency="INR",
                        initial_cash=Decimal("10000"),
                        reporting_timezone="Asia/Kolkata",
                        environment=ExecutionEnvironment.PAPER,
                    )
                    from sqlalchemy import func as sa_func
                    from sqlalchemy import select as sa_select

                    from backend.storage.models.orders_and_audit import OrderFillModel, OrderModel
                    from backend.storage.models.portfolio import (
                        JournalEntryModel,
                        LedgerPostingModel,
                    )

                    def _counts() -> tuple[int, int]:
                        je_n = int(
                            sess.execute(
                                sa_select(sa_func.count(JournalEntryModel.id)).where(
                                    JournalEntryModel.account_id == acct.id
                                )
                            ).scalar_one()
                        )
                        lp_n = int(
                            sess.execute(
                                sa_select(sa_func.count(LedgerPostingModel.id)).where(
                                    LedgerPostingModel.account_id == acct.id
                                )
                            ).scalar_one()
                        )
                        return je_n, lp_n

                    fill_time = datetime(2026, 2, 9, 10, 0, tzinfo=UTC)
                    ord_id = uuid.uuid4()
                    fill_id = uuid.uuid4()
                    sess.add(
                        OrderModel(
                            id=ord_id,
                            account_id=acct.id,
                            instrument_id=inst.id,
                            paper_session_id=None,
                            idempotency_key=f"ord-{ord_id}",
                            client_order_id=f"cli-{ord_id}",
                            request_hash="a" * 64,
                            environment="PAPER",
                            strategy_id="pg_rights_test",
                            side="BUY",
                            order_type="MARKET",
                            time_in_force="DAY",
                            quantity=Decimal("80"),
                            filled_quantity=Decimal("80"),
                            status="FILLED",
                            fee_schedule_code="ZERO_FEE",
                            reserved_cash_amount=Decimal("0"),
                            created_at=fill_time,
                            updated_at=fill_time,
                        )
                    )
                    sess.flush()
                    sess.add(
                        OrderFillModel(
                            id=fill_id,
                            order_id=ord_id,
                            external_fill_id=f"ext-{fill_id}",
                            fill_quantity=Decimal("80"),
                            fill_price=Decimal("100"),
                            reference_price=Decimal("100"),
                            slippage_bps=Decimal("0"),
                            slippage_cost=Decimal("0"),
                            commission=Decimal("0"),
                            tax_cost=Decimal("0"),
                            exchange_fee=Decimal("0"),
                            other_charges=Decimal("0"),
                            fee_schedule_code="ZERO_FEE",
                            fees_are_estimate=False,
                            net_cash_delta=Decimal("-8000"),
                            filled_at=fill_time,
                        )
                    )
                    sess.flush()
                    ledger.apply_fill_settlement(
                        sess,
                        account_id=acct.id,
                        instrument=inst,
                        order_id=ord_id,
                        fill_id=fill_id,
                        side=OrderSide.BUY,
                        fill_quantity=Decimal("80"),
                        fill_price=Decimal("100"),
                        fees=FeeBreakdown(
                            commission=Decimal("0"),
                            slippage_cost=Decimal("0"),
                            tax_cost=Decimal("0"),
                            exchange_fee=Decimal("0"),
                            other_charges=Decimal("0"),
                            is_estimate=False,
                            schedule_id="ZERO_FEE",
                        ),
                        order_reserved_remaining=Decimal("0"),
                        occurred_at=fill_time,
                    )
                    assert _counts() == (2, 4)

                    # Insufficient cash fails closed without creating journal entries or postings
                    with pytest.raises(DomainValidationError, match="Insufficient unreserved cash"):
                        ledger.apply_corporate_action(
                            sess,
                            account_id=acct.id,
                            instrument_id=inst.id,
                            action_type="RIGHTS",
                            ex_date=date(2026, 2, 10),
                            ratio=Decimal("0.25"),
                            rights_policy="SUBSCRIBE",
                            subscription_price=Decimal("150"),
                            idempotency_key="pg-rights-fail",
                        )
                    assert _counts() == (2, 4)

                    # allow_partial_subscription=True subscribes affordable lots (13 * 150)
                    ca_sub = ledger.apply_corporate_action(
                        sess,
                        account_id=acct.id,
                        instrument_id=inst.id,
                        action_type="RIGHTS",
                        ex_date=date(2026, 2, 10),
                        ratio=Decimal("0.25"),
                        rights_policy="SUBSCRIBE",
                        subscription_price=Decimal("150"),
                        allow_partial_subscription=True,
                        idempotency_key="pg-rights-sub-partial",
                        effective_at=datetime(2026, 2, 10, 4, 0, tzinfo=UTC),
                    )
                    assert ca_sub.subscribed_quantity == Decimal("13")
                    assert ca_sub.cash_delta_amount == Decimal("-1950.00")
                    assert acct.cash_balance == Decimal("50.00")
                    assert _counts() == (3, 6)

                    # Replay idempotency must not duplicate journal entries or postings
                    ca_replay = ledger.apply_corporate_action(
                        sess,
                        account_id=acct.id,
                        instrument_id=inst.id,
                        action_type="RIGHTS",
                        ex_date=date(2026, 2, 10),
                        ratio=Decimal("0.25"),
                        rights_policy="SUBSCRIBE",
                        subscription_price=Decimal("150"),
                        allow_partial_subscription=True,
                        idempotency_key="pg-rights-sub-partial",
                        effective_at=datetime(2026, 2, 10, 4, 0, tzinfo=UTC),
                    )
                    assert ca_replay.id == ca_sub.id
                    assert acct.cash_balance == Decimal("50.00")
                    assert _counts() == (3, 6)

                    # Explicit SELL_ENTITLEMENT
                    ca_sale = ledger.apply_corporate_action(
                        sess,
                        account_id=acct.id,
                        instrument_id=inst.id,
                        action_type="RIGHTS",
                        ex_date=date(2026, 2, 20),
                        ratio=Decimal("0.25"),
                        rights_policy="SELL_ENTITLEMENT",
                        entitlement_sale_price=Decimal("10"),
                        idempotency_key="pg-rights-sell-1",
                        effective_at=datetime(2026, 2, 20, 4, 0, tzinfo=UTC),
                    )
                    assert ca_sale.entitled_quantity == Decimal("23")
                    assert ca_sale.applied_cash_amount == Decimal("230.00")
                    assert acct.cash_balance == Decimal("280.00")
                    assert _counts() == (4, 8)

                    # Explicit EXPIRE
                    ca_exp = ledger.apply_corporate_action(
                        sess,
                        account_id=acct.id,
                        instrument_id=inst.id,
                        action_type="RIGHTS",
                        ex_date=date(2026, 2, 25),
                        ratio=Decimal("0.25"),
                        rights_policy="EXPIRE",
                        idempotency_key="pg-rights-exp-1",
                        effective_at=datetime(2026, 2, 25, 4, 0, tzinfo=UTC),
                    )
                    assert ca_exp.post_action_quantity == Decimal("93")
                    assert acct.cash_balance == Decimal("280.00")
                    assert _counts() == (4, 8)

                    # Explicit IGNORE
                    ca_ign = ledger.apply_corporate_action(
                        sess,
                        account_id=acct.id,
                        instrument_id=inst.id,
                        action_type="RIGHTS",
                        ex_date=date(2026, 2, 27),
                        ratio=Decimal("0.25"),
                        rights_policy="IGNORE",
                        idempotency_key="pg-rights-ign-1",
                        effective_at=datetime(2026, 2, 27, 4, 0, tzinfo=UTC),
                    )
                    assert ca_ign.post_action_quantity == Decimal("93")
                    assert ca_ign.applied_cash_amount == Decimal("0")
                    assert acct.cash_balance == Decimal("280.00")
                    assert _counts() == (4, 8)

                    # Full sufficient-cash SUBSCRIBE (allow_partial_subscription=False: 4 * 50)
                    ca_full = ledger.apply_corporate_action(
                        sess,
                        account_id=acct.id,
                        instrument_id=inst.id,
                        action_type="RIGHTS",
                        ex_date=date(2026, 3, 2),
                        ratio=Decimal("0.05"),
                        rights_policy="SUBSCRIBE",
                        subscription_price=Decimal("50"),
                        allow_partial_subscription=False,
                        idempotency_key="pg-rights-sub-full",
                        effective_at=datetime(2026, 3, 2, 4, 0, tzinfo=UTC),
                    )
                    assert ca_full.entitled_quantity == Decimal("4")
                    assert ca_full.subscribed_quantity == Decimal("4")
                    assert ca_full.cash_delta_amount == Decimal("-200.00")
                    assert acct.cash_balance == Decimal("80.00")
                    assert _counts() == (5, 10)

                    tb = ledger.verify_trial_balance(sess, acct.id)
                    assert tb.is_balanced is True
                    rep = ExecutionReconciliationService(settings=lp_settings).reconcile_account(
                        sess, account_id=acct.id, persist=False
                    )
                    assert rep.discrepancy_count == 0, rep.discrepancies
                    assert rep.status == "BALANCED"
                    assert rep.ledger_balance == rep.cash_balance == Decimal("80.00")
                    sess.commit()
            finally:
                lp_mgr.dispose()

            # Downgrading past 0020 while immutable RIGHTS rows exist must fail closed
            with pytest.raises(IntegrityError):
                command.downgrade(alembic_cfg, "0019_phase8_ca_remediation")
        finally:
            with (
                admin_mgr.get_engine()
                .connect()
                .execution_options(isolation_level="AUTOCOMMIT") as adm_clean
            ):
                adm_clean.execute(
                    text("SELECT set_config('alogotrade.lp_role', :r, false)"), {"r": lp_role}
                )
                try:
                    adm_clean.execute(
                        text(
                            "DO $$ DECLARE r text := current_setting('alogotrade.lp_role'); "
                            "BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN "
                            "  EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA public "
                            "REVOKE ALL ON TABLES FROM %I', r); "
                            "  EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA public "
                            "REVOKE ALL ON SEQUENCES FROM %I', r); "
                            "  EXECUTE format('REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA "
                            "public FROM %I', r); "
                            "  EXECUTE format('REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA "
                            "public FROM %I', r); "
                            "  EXECUTE format('REVOKE ALL PRIVILEGES ON SCHEMA public FROM %I', "
                            "r); "
                            "  EXECUTE format('REVOKE ALL PRIVILEGES ON SCHEMA "
                            "governance_internal FROM %I', r); "
                            "  EXECUTE format('DROP ROLE %I', r); "
                            "END IF; END $$;"
                        )
                    )
                finally:
                    adm_clean.execute(text("SELECT set_config('alogotrade.lp_role', '', false)"))
            admin_mgr.dispose()


def test_postgres_live_phase9_portfolio_risk_and_acls() -> None:
    """Verify Phase 9 migration 0021, analytics, limits, scenarios, & immutable ACLs on PG16."""
    explicit_test_url = resolve_safe_test_database_url()
    if explicit_test_url is None:
        if os.environ.get("REQUIRE_POSTGRES_TESTS") == "1":
            pytest.fail("TEST_DATABASE_URL is not configured but REQUIRE_POSTGRES_TESTS=1")
        pytest.skip("Set explicit TEST_DATABASE_URL to run PostgreSQL Phase 9 risk tests.")

    from urllib.parse import urlsplit, urlunsplit

    from pydantic import SecretStr

    from backend.core.domain import ExecutionEnvironment, FeeBreakdown
    from backend.risk.integrations import PortfolioRiskIntegrationService
    from backend.risk.limits import PortfolioRiskLimitService
    from backend.risk.scenarios import StressScenarioService
    from backend.storage.database import check_database_privileges
    from backend.storage.models.orders_and_audit import OrderFillModel, OrderModel

    alembic_cfg = Config("alembic.ini")
    with isolated_test_database(explicit_test_url) as iso_db:
        safe_url = iso_db.url
        alembic_cfg.set_main_option("sqlalchemy.url", safe_url)
        command.upgrade(alembic_cfg, "0021_phase9_portfolio_risk")
        command.upgrade(alembic_cfg, "0022_phase10_portfolio")
        command.upgrade(alembic_cfg, "0023_phase11_paper_lifecycle")
        command.upgrade(alembic_cfg, "head")
        # Exercise safe Phase 12 & Phase 11 downgrades & re-upgrades on PostgreSQL
        command.downgrade(alembic_cfg, "0023_phase11_paper_lifecycle")
        command.downgrade(alembic_cfg, "0022_phase10_portfolio")
        command.upgrade(alembic_cfg, "head")
        pg_rev_token = f"Pg11Rev-{uuid.uuid4().hex}"
        admin_settings = Settings(
            _env_file=None,
            DATABASE_URL=safe_url,
            TRADING_MODE="paper",
            PROMOTION_AUTHORIZED_REVIEWERS=["operator_pg"],
            PROMOTION_REVIEWER_TOKEN=SecretStr(pg_rev_token),
            PROMOTION_REVIEWER_ROLES={
                "operator_pg": ["PORTFOLIO_MANAGER", "RISK_REVIEWER", "RESEARCH_OWNER"]
            },
        )
        admin_mgr = DatabaseManager(admin_settings)
        with admin_mgr.get_session_factory()() as seed_sess:
            MarketCalendarService().seed_defaults(seed_sess)
            FeeScheduleService().seed_defaults(seed_sess)
            seed_sess.commit()

        lp_role = f"pqts_p9_{uuid.uuid4().hex[:10]}"
        lp_pwd = f"Lp!{uuid.uuid4().hex}"
        try:
            with (
                admin_mgr.get_engine()
                .connect()
                .execution_options(isolation_level="AUTOCOMMIT") as adm
            ):
                ver = str(
                    adm.execute(text("SELECT version_num FROM alembic_version;")).scalar_one()
                )
                assert ver == "0024_phase12_global_markets"
                adm.execute(
                    text("SELECT set_config('alogotrade.lp_role', :r, false)"), {"r": lp_role}
                )
                adm.execute(
                    text("SELECT set_config('alogotrade.lp_pwd', :p, false)"), {"p": lp_pwd}
                )
                try:
                    adm.execute(
                        text(
                            "DO $$ DECLARE r text := current_setting('alogotrade.lp_role'); "
                            "p text := current_setting('alogotrade.lp_pwd'); "
                            "BEGIN EXECUTE format("
                            "'CREATE ROLE %I WITH LOGIN PASSWORD %L "
                            "NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT "
                            "NOREPLICATION NOBYPASSRLS', r, p); END $$;"
                        )
                    )
                finally:
                    adm.execute(text("SELECT set_config('alogotrade.lp_pwd', '', false)"))
                    adm.execute(text("SELECT set_config('alogotrade.lp_role', '', false)"))
                adm.execute(
                    text("SELECT public.grant_quant_runtime_privileges(:r)"), {"r": lp_role}
                )

            parsed = urlsplit(safe_url)
            host_part = parsed.hostname or "127.0.0.1"
            port_part = f":{parsed.port}" if parsed.port else ""
            lp_url = urlunsplit(
                (
                    parsed.scheme,
                    f"{lp_role}:{lp_pwd}@{host_part}{port_part}",
                    parsed.path,
                    parsed.query,
                    "",
                )
            )
            lp_settings = admin_settings.model_copy(update={"DATABASE_URL": SecretStr(lp_url)})
            lp_priv = check_database_privileges(lp_settings)
            assert lp_priv is not None and lp_priv.least_privilege_compliant is True
            lp_mgr = DatabaseManager(lp_settings)
            try:
                with lp_mgr.get_session_factory()() as sess:
                    inst_svc = InstrumentService()
                    inst = inst_svc.register_instrument(
                        sess,
                        symbol="PG9TCS",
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
                    cal_svc = MarketCalendarService()
                    lines = ["timestamp,open,high,low,close,volume"]
                    trading_dts: list[datetime] = []
                    cand_day = date(2026, 1, 2)
                    while len(trading_dts) < 25:
                        sess_chk = cal_svc.evaluate_session(
                            sess,
                            "NSE_CASH",
                            datetime(cand_day.year, cand_day.month, cand_day.day, 5, 0, tzinfo=UTC),
                        )
                        if sess_chk.is_open:
                            trading_dts.append(
                                datetime(
                                    cand_day.year, cand_day.month, cand_day.day, 10, 0, tzinfo=UTC
                                )
                            )
                        cand_day += timedelta(days=1)
                    start_dt = trading_dts[0]
                    for i, dt in enumerate(trading_dts):
                        px = 100.0 + i * 2.0 - (i % 3) * 3.0
                        lines.append(f"{dt.isoformat()},{px},{px + 2},{px - 2},{px},10000")
                    batch = CsvMarketDataProvider().parse_csv_text(
                        "\n".join(lines), inst_svc.to_spec(inst), timeframe="1d"
                    )
                    ing_svc.ingest_batch(sess, inst.id, batch, ingest_actor="pg9")

                    ledger = PortfolioAccountingService(ing_svc)
                    acct = ledger.create_account(
                        sess,
                        name="pg9-risk-acct",
                        base_currency="INR",
                        initial_cash=Decimal("10000"),
                        environment=ExecutionEnvironment.PAPER,
                        created_at=start_dt,
                    )
                    ord_id, fill_id = uuid.uuid4(), uuid.uuid4()
                    sess.add(
                        OrderModel(
                            id=ord_id,
                            account_id=acct.id,
                            instrument_id=inst.id,
                            idempotency_key=f"ord-{ord_id}",
                            client_order_id=f"cli-{ord_id}",
                            request_hash="a" * 64,
                            environment="PAPER",
                            strategy_id="pg9_strat",
                            side="BUY",
                            order_type="MARKET",
                            time_in_force="DAY",
                            quantity=Decimal("50"),
                            filled_quantity=Decimal("50"),
                            status="FILLED",
                            fee_schedule_code="ZERO_FEE",
                            reserved_cash_amount=Decimal("0"),
                            created_at=start_dt,
                            updated_at=start_dt,
                        )
                    )
                    sess.flush()
                    sess.add(
                        OrderFillModel(
                            id=fill_id,
                            order_id=ord_id,
                            external_fill_id=f"ext-{fill_id}",
                            fill_quantity=Decimal("50"),
                            fill_price=Decimal("100"),
                            reference_price=Decimal("100"),
                            fee_schedule_code="ZERO_FEE",
                            fees_are_estimate=False,
                            net_cash_delta=Decimal("-5000"),
                            filled_at=start_dt,
                        )
                    )
                    sess.flush()
                    ledger.apply_fill_settlement(
                        sess,
                        account_id=acct.id,
                        instrument=inst,
                        order_id=ord_id,
                        fill_id=fill_id,
                        side=OrderSide.BUY,
                        fill_quantity=Decimal("50"),
                        fill_price=Decimal("100"),
                        fees=FeeBreakdown(
                            Decimal("0"),
                            Decimal("0"),
                            Decimal("0"),
                            Decimal("0"),
                            Decimal("0"),
                            False,
                            "ZERO_FEE",
                        ),
                        order_reserved_remaining=Decimal("0"),
                        occurred_at=start_dt,
                    )

                    eval_ts = trading_dts[-1] + timedelta(hours=1)
                    lim_svc = PortfolioRiskLimitService(settings=lp_settings)
                    lim_svc.update_limits(
                        sess,
                        acct.id,
                        max_single_instrument_pct=Decimal("0.40"),
                        warn_single_instrument_pct=Decimal("0.30"),
                        max_sector_pct=Decimal("0.50"),
                        warn_sector_pct=Decimal("0.40"),
                        max_portfolio_drawdown_pct=Decimal("0.20"),
                        warn_portfolio_drawdown_pct=Decimal("0.15"),
                        max_gross_exposure_pct=Decimal("1.00"),
                        warn_gross_exposure_pct=Decimal("0.90"),
                        min_cash_reserve_pct=Decimal("0.05"),
                        warn_cash_reserve_pct=Decimal("0.10"),
                        max_correlated_exposure_pct=Decimal("0.50"),
                        warn_correlated_exposure_pct=Decimal("0.40"),
                        max_portfolio_volatility_pct=Decimal("0.45"),
                        warn_portfolio_volatility_pct=Decimal("0.35"),
                        correlation_threshold=Decimal("0.70"),
                        lookback_days=60,
                        confidence_level=Decimal("0.95"),
                        updated_by=lp_role,
                    )
                    snap = lim_svc.capture_risk_snapshot(sess, acct.id, as_of_utc=eval_ts)
                    assert snap["overall_risk_status"] == "BREACH"
                    scen = StressScenarioService(settings=lp_settings).run_hypothetical_scenario(
                        sess,
                        acct.id,
                        scenario_name="PG9 Shock",
                        as_of_utc=eval_ts,
                        market_shock_pct=Decimal("-10"),
                    )
                    assert scen["is_simulation"] is True
                    ov = PortfolioRiskIntegrationService(
                        settings=lp_settings
                    ).build_integrated_overview(sess, acct.id, as_of_utc=eval_ts)
                    ov_rm = ov["risk_metrics"]
                    assert isinstance(ov_rm, dict)
                    assert ov_rm["observations_count"] == 24
                    # Mid-session before next trading day's close is excluded as INCOMPLETE_SESSION
                    next_td = trading_dts[-1].date() + timedelta(days=1)
                    while not cal_svc.evaluate_session(
                        sess,
                        "NSE_CASH",
                        datetime(next_td.year, next_td.month, next_td.day, 5, 0, tzinfo=UTC),
                    ).is_open:
                        next_td += timedelta(days=1)
                    mid_day_utc = datetime(
                        next_td.year,
                        next_td.month,
                        next_td.day,
                        11,
                        0,
                        tzinfo=ZoneInfo("Asia/Kolkata"),
                    ).astimezone(UTC)
                    ov_mid = PortfolioRiskIntegrationService(
                        settings=lp_settings
                    ).build_integrated_overview(sess, acct.id, as_of_utc=mid_day_utc)
                    ov_mid_rm = ov_mid["risk_metrics"]
                    assert isinstance(ov_mid_rm, dict)
                    assert ov_mid_rm["observations_count"] == 24
                    ov_mid_intel = ov_mid["intelligence"]
                    assert isinstance(ov_mid_intel, dict)
                    ov_mid_curve = ov_mid_intel["daily_equity_curve"]
                    assert isinstance(ov_mid_curve, list)
                    assert ov_mid_curve[-1]["status"] == "INCOMPLETE_SESSION"

                    # Phase 10 PostgreSQL runtime check: construction config, run, & rebalance sim
                    from backend.portfolio_construction.rebalancer import (
                        RebalancingSimulationService,
                    )
                    from backend.portfolio_construction.service import (
                        PortfolioConstructionService,
                    )

                    pc_svc = PortfolioConstructionService(settings=lp_settings)
                    cfg_p10 = pc_svc.upsert_config(sess, acct.id, name="PG10-Cfg")
                    assert cfg_p10["version"] == 1
                    inst2 = inst_svc.register_instrument(
                        sess,
                        symbol="PG10INFY",
                        exchange="NSE",
                        region=MarketRegion.INDIA,
                        asset_class=AssetClass.EQUITY,
                        currency="INR",
                        tick_size=Decimal("0.05"),
                        lot_size=Decimal("1"),
                        calendar_code="NSE_CASH",
                        sector="FINANCE",
                    )
                    lines2 = ["timestamp,open,high,low,close,volume"]
                    for i, dt in enumerate(trading_dts):
                        px2 = 120.0 + i * 1.4 + ((i + 1) % 4) * 2.5
                        lines2.append(f"{dt.isoformat()},{px2},{px2 + 2},{px2 - 2},{px2},12000")
                    batch2 = CsvMarketDataProvider().parse_csv_text(
                        "\n".join(lines2), inst_svc.to_spec(inst2), timeframe="1d"
                    )
                    ing_svc.ingest_batch(sess, inst2.id, batch2, ingest_actor="pg10")

                    run_p10 = pc_svc.run_construction(
                        sess,
                        acct.id,
                        run_name="PG10-Run-EW",
                        constituents_raw=[
                            {"instrument_id": str(inst.id), "strategy_id": "S1"},
                            {"instrument_id": str(inst2.id), "strategy_id": "S2"},
                        ],
                        optimization_method="EQUAL_WEIGHT",
                        max_position_pct=Decimal("0.60"),
                        max_sector_pct=Decimal("0.80"),
                        lookback_days=25,
                        min_observations=15,
                        as_of_utc=eval_ts,
                    )
                    assert run_p10["solver_status"] == "ANALYTICAL"
                    for p10_method in (
                        "MINIMUM_VARIANCE",
                        "MEAN_VARIANCE",
                        "RISK_PARITY",
                        "MAXIMUM_DIVERSIFICATION",
                    ):
                        r_m = pc_svc.run_construction(
                            sess,
                            acct.id,
                            run_name=f"PG10-{p10_method}",
                            constituents_raw=[
                                {"instrument_id": str(inst.id), "strategy_id": "S1"},
                                {"instrument_id": str(inst2.id), "strategy_id": "S2"},
                            ],
                            optimization_method=p10_method,
                            expected_return_method=(
                                "JAMES_STEIN_SHRINKAGE" if p10_method == "MEAN_VARIANCE" else "NONE"
                            ),
                            max_position_pct=Decimal("0.60"),
                            max_sector_pct=Decimal("0.80"),
                            lookback_days=25,
                            min_observations=15,
                            as_of_utc=eval_ts,
                        )
                        assert r_m["solver_status"] in {"ANALYTICAL", "CONVERGED"}
                        rb_m = r_m["risk_budget"]
                        assert isinstance(rb_m, dict)
                        insts_rb = rb_m.get("instruments", [])
                        assert isinstance(insts_rb, list)
                        assert len(insts_rb) == 2
                        assert insts_rb == rb_m.get("instrument_risk_contributions")

                    reb_p10 = RebalancingSimulationService(settings=lp_settings).preview_rebalance(
                        sess,
                        acct.id,
                        simulation_name="PG10-Reb",
                        target_weights_by_instrument={
                            inst.id: Decimal("0.45"),
                            inst2.id: Decimal("0.45"),
                        },
                        max_position_pct=Decimal("0.60"),
                        max_sector_pct=Decimal("0.80"),
                        fee_schedule_code="IN_NSE_EQ_DELIVERY_EST_2026",
                        slippage_bps=Decimal("5"),
                        as_of_utc=eval_ts,
                    )
                    assert reb_p10["orders_submitted"] == 0
                    assert Decimal(str(reb_p10["estimated_total_fees"])) > Decimal("0")

                    # Phase 11 PostgreSQL runtime check: lifecycle, rebalance, health & recon
                    from backend.portfolio_lifecycle.rebalancer import (
                        PortfolioOrchestrationService,
                    )
                    from backend.portfolio_lifecycle.service import PortfolioLifecycleService

                    p11_lc = PortfolioLifecycleService(settings=lp_settings)
                    p11_orch = PortfolioOrchestrationService(settings=lp_settings)
                    draft11 = p11_lc.create_allocation_draft(
                        sess,
                        acct.id,
                        version_label="PG11-Alloc",
                        construction_run_id=uuid.UUID(str(run_p10["run_id"])),
                        provided_token=pg_rev_token,
                        idempotency_key=f"pg11-draft-{acct.id}",
                    )
                    v11_id = uuid.UUID(str(draft11["id"]))
                    p11_lc.submit_for_review(sess, v11_id, provided_token=pg_rev_token)
                    p11_lc.approve_allocation(
                        sess,
                        v11_id,
                        reason="PG11 ACL verify",
                        provided_token=pg_rev_token,
                    )
                    prop11 = p11_orch.create_rebalance_proposal(
                        sess,
                        acct.id,
                        allocation_version_id=v11_id,
                        proposal_name="PG11-Prop",
                        max_position_pct=Decimal("0.95"),
                        max_sector_pct=Decimal("0.95"),
                        as_of_utc=eval_ts,
                        provided_token=pg_rev_token,
                        idempotency_key=f"pg11-prop-{acct.id}",
                    )
                    assert prop11["status"] == "PROPOSED"
                    recon11 = p11_orch.run_lifecycle_reconciliation(
                        sess, acct.id, provided_token=pg_rev_token
                    )
                    assert recon11["status"] == "BALANCED"
                    sess.commit()

                # Append-only Phase 9, Phase 10, & Phase 11 tables must block mutation for quant_app
                with lp_mgr.get_engine().connect() as lp_conn:
                    for blocked in (
                        "UPDATE portfolio_risk_breaches SET status = 'WARNING'",
                        "DELETE FROM portfolio_risk_breaches",
                        "TRUNCATE TABLE portfolio_risk_breaches",
                        "UPDATE portfolio_risk_snapshots SET overall_risk_status = 'OK'",
                        "DELETE FROM portfolio_risk_snapshots",
                        "UPDATE stress_scenario_runs SET scenario_name = 'tamper'",
                        "DELETE FROM stress_scenario_runs",
                        "UPDATE portfolio_construction_runs SET solver_status = 'CONVERGED'",
                        "DELETE FROM portfolio_construction_runs",
                        "TRUNCATE TABLE portfolio_construction_runs",
                        "UPDATE portfolio_rebalance_simulations SET simulation_name = 'tamper'",
                        "DELETE FROM portfolio_rebalance_simulations",
                        "TRUNCATE TABLE portfolio_rebalance_simulations",
                        "DELETE FROM portfolio_construction_configs",
                        "UPDATE portfolio_allocation_versions SET cash_reserve_pct = 0.5",
                        "DELETE FROM portfolio_allocation_versions",
                        "TRUNCATE TABLE portfolio_allocation_versions",
                        "UPDATE portfolio_allocation_audit_events SET reason = 'tamper'",
                        "DELETE FROM portfolio_allocation_audit_events",
                        "TRUNCATE TABLE portfolio_allocation_audit_events",
                        "UPDATE portfolio_health_checks SET blocks_new_orders = false",
                        "DELETE FROM portfolio_health_checks",
                        "TRUNCATE TABLE portfolio_health_checks",
                        "DELETE FROM portfolio_rebalance_proposals",
                        "TRUNCATE TABLE portfolio_rebalance_proposals",
                        "UPDATE portfolio_rebalance_order_links SET side = 'SELL'",
                        "DELETE FROM portfolio_rebalance_order_links",
                        "UPDATE fx_rates SET rate = 99.0",
                        "DELETE FROM fx_rates",
                        "TRUNCATE TABLE fx_rates",
                        "UPDATE fx_conversion_audit_events SET context = 'tamper'",
                        "DELETE FROM fx_conversion_audit_events",
                        "TRUNCATE TABLE fx_conversion_audit_events",
                        "DELETE FROM exchange_registries",
                        "DELETE FROM exchange_corporate_action_rules",
                    ):
                        with pytest.raises((IntegrityError, InternalError, ProgrammingError)):
                            lp_conn.execute(text(blocked))
                            lp_conn.commit()
                        lp_conn.rollback()
            finally:
                lp_mgr.dispose()
        finally:
            with (
                admin_mgr.get_engine()
                .connect()
                .execution_options(isolation_level="AUTOCOMMIT") as adm_clean
            ):
                adm_clean.execute(
                    text("SELECT set_config('alogotrade.lp_role', :r, false)"), {"r": lp_role}
                )
                try:
                    adm_clean.execute(
                        text(
                            "DO $$ DECLARE r text := current_setting('alogotrade.lp_role'); "
                            "BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN "
                            "  EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA public "
                            "REVOKE ALL ON TABLES FROM %I', r); "
                            "  EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA public "
                            "REVOKE ALL ON SEQUENCES FROM %I', r); "
                            "  EXECUTE format('REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA "
                            "public FROM %I', r); "
                            "  EXECUTE format('REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA "
                            "public FROM %I', r); "
                            "  EXECUTE format('REVOKE ALL PRIVILEGES ON SCHEMA public FROM %I', "
                            "r); "
                            "  EXECUTE format('REVOKE ALL PRIVILEGES ON SCHEMA "
                            "governance_internal FROM %I', r); "
                            "  EXECUTE format('DROP ROLE %I', r); "
                            "END IF; END $$;"
                        )
                    )
                finally:
                    adm_clean.execute(text("SELECT set_config('alogotrade.lp_role', '', false)"))
            admin_mgr.dispose()


def test_postgres_live_phase11_portfolio_lifecycle_and_acls() -> None:
    """Verify full Phase 11 lifecycle, approval gate, OMS execution, health block, & ACLs on PG."""
    explicit_test_url = resolve_safe_test_database_url()
    if explicit_test_url is None:
        if os.environ.get("REQUIRE_POSTGRES_TESTS") == "1":
            pytest.fail("TEST_DATABASE_URL is not configured but REQUIRE_POSTGRES_TESTS=1")
        pytest.skip("Set explicit TEST_DATABASE_URL to run PostgreSQL Phase 11 tests.")

    from urllib.parse import urlsplit, urlunsplit

    from pydantic import SecretStr

    from backend.core.domain import ExecutionEnvironment
    from backend.core.exceptions import AuthorizationError, ConflictError, DomainValidationError
    from backend.portfolio_lifecycle.rebalancer import PortfolioOrchestrationService
    from backend.portfolio_lifecycle.service import PortfolioLifecycleService
    from backend.risk.limits import PortfolioRiskLimitService
    from backend.storage.models.orders_and_audit import OrderModel

    alembic_cfg = Config("alembic.ini")
    with isolated_test_database(explicit_test_url) as iso_db:
        safe_url = iso_db.url
        alembic_cfg.set_main_option("sqlalchemy.url", safe_url)
        command.upgrade(alembic_cfg, "head")

        pg_rev_token = f"Pg11Full-{uuid.uuid4().hex}"
        admin_settings = Settings(
            _env_file=None,
            DATABASE_URL=safe_url,
            TRADING_MODE="paper",
            PROMOTION_AUTHORIZED_REVIEWERS=["operator_pg11"],
            PROMOTION_REVIEWER_TOKEN=SecretStr(pg_rev_token),
            PROMOTION_REVIEWER_ROLES={
                "operator_pg11": ["PORTFOLIO_MANAGER", "RISK_REVIEWER", "RESEARCH_OWNER"]
            },
        )
        admin_mgr = DatabaseManager(admin_settings)
        with admin_mgr.get_session_factory()() as seed_sess:
            MarketCalendarService().seed_defaults(seed_sess)
            FeeScheduleService().seed_defaults(seed_sess)
            RiskPolicyService().seed_default_policy(seed_sess)
            seed_sess.commit()

        lp_role = f"pqts_p11_{uuid.uuid4().hex[:10]}"
        lp_pwd = f"Lp!{uuid.uuid4().hex}"
        try:
            with (
                admin_mgr.get_engine()
                .connect()
                .execution_options(isolation_level="AUTOCOMMIT") as adm
            ):
                adm.execute(
                    text("SELECT set_config('alogotrade.lp_role', :r, false)"), {"r": lp_role}
                )
                adm.execute(
                    text("SELECT set_config('alogotrade.lp_pwd', :p, false)"), {"p": lp_pwd}
                )
                try:
                    adm.execute(
                        text(
                            "DO $$ DECLARE r text := current_setting('alogotrade.lp_role'); "
                            "p text := current_setting('alogotrade.lp_pwd'); "
                            "BEGIN EXECUTE format('CREATE ROLE %I LOGIN PASSWORD %L', r, p); "
                            "EXECUTE format('GRANT USAGE ON SCHEMA public TO %I', r); "
                            "EXECUTE format('SELECT grant_quant_runtime_privileges(%L)', r); "
                            "END $$;"
                        )
                    )
                finally:
                    adm.execute(text("SELECT set_config('alogotrade.lp_role', '', false)"))
                    adm.execute(text("SELECT set_config('alogotrade.lp_pwd', '', false)"))

            parsed = urlsplit(safe_url)
            lp_url = urlunsplit(
                (
                    parsed.scheme,
                    f"{lp_role}:{lp_pwd}@{parsed.hostname}:{parsed.port or 5432}",
                    parsed.path,
                    parsed.query,
                    parsed.fragment,
                )
            )
            lp_settings = Settings(
                _env_file=None,
                DATABASE_URL=lp_url,
                TRADING_MODE="paper",
                PROMOTION_AUTHORIZED_REVIEWERS=["operator_pg11"],
                PROMOTION_REVIEWER_TOKEN=SecretStr(pg_rev_token),
                PROMOTION_REVIEWER_ROLES={
                    "operator_pg11": ["PORTFOLIO_MANAGER", "RISK_REVIEWER", "RESEARCH_OWNER"]
                },
            )
            lp_mgr = DatabaseManager(lp_settings)
            try:
                with lp_mgr.get_session_factory()() as sess:
                    inst_svc = InstrumentService()
                    inst = inst_svc.register_instrument(
                        sess,
                        symbol="PG11INFY",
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
                    # Fresh intraday bar within PAPER_MAX_BAR_AGE_HOURS so paper OMS fill succeeds
                    now_utc = datetime.now(UTC)
                    bar_ts = (now_utc - timedelta(minutes=30)).replace(second=0, microsecond=0)
                    csv_15m = (
                        "timestamp,open,high,low,close,volume\n"
                        f"{bar_ts.isoformat()},100,101,99,100,50000\n"
                    )
                    batch15 = CsvMarketDataProvider().parse_csv_text(
                        csv_15m, inst_svc.to_spec(inst), timeframe="15m"
                    )
                    ing_svc.ingest_batch(sess, inst.id, batch15, ingest_actor="pg11")

                    ledger = PortfolioAccountingService(ing_svc)
                    acct = ledger.create_account(
                        sess,
                        name="pg11-lifecycle-acct",
                        base_currency="INR",
                        initial_cash=Decimal("100000"),
                        environment=ExecutionEnvironment.PAPER,
                        created_at=bar_ts - timedelta(minutes=5),
                    )
                    PortfolioRiskLimitService(settings=lp_settings).update_limits(
                        sess,
                        acct.id,
                        max_single_instrument_pct=Decimal("0.60"),
                        warn_single_instrument_pct=Decimal("0.50"),
                        max_sector_pct=Decimal("0.80"),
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
                        updated_by=lp_role,
                    )
                    lc_svc = PortfolioLifecycleService(settings=lp_settings)
                    orch = PortfolioOrchestrationService(settings=lp_settings)

                    # 1 & 3. Authorization guard + versioned draft creation
                    with pytest.raises(AuthorizationError):
                        lc_svc.create_allocation_draft(
                            sess,
                            acct.id,
                            version_label="bad-auth",
                            target_allocations=[
                                {
                                    "instrument_id": str(inst.id),
                                    "strategy_id": "MOM_PG11",
                                    "target_weight": "0.35",
                                }
                            ],
                            provided_token="wrong-token",
                        )

                    d1 = lc_svc.create_allocation_draft(
                        sess,
                        acct.id,
                        version_label="PG11-v1",
                        target_allocations=[
                            {
                                "instrument_id": str(inst.id),
                                "strategy_id": "MOM_PG11",
                                "target_weight": "0.35",
                            }
                        ],
                        cash_reserve_pct=Decimal("0.05"),
                        provided_token=pg_rev_token,
                        idempotency_key=f"pg11-v1-{acct.id}",
                    )
                    v1_id = uuid.UUID(str(d1["id"]))
                    # Cannot skip DRAFT -> ACTIVE_PAPER
                    with pytest.raises(ConflictError):
                        lc_svc.activate_allocation(sess, v1_id, provided_token=pg_rev_token)

                    lc_svc.submit_for_review(sess, v1_id, provided_token=pg_rev_token)
                    lc_svc.approve_allocation(
                        sess, v1_id, reason="Operator PG11 approval", provided_token=pg_rev_token
                    )
                    act1 = lc_svc.activate_allocation(
                        sess, v1_id, reason="Activate v1", provided_token=pg_rev_token
                    )
                    assert act1["lifecycle_status"] == "ACTIVE_PAPER"
                    assert act1["is_locked"] is True

                    # 7-10. Rebalance proposal -> unapproved block -> reject/approve -> OMS execute
                    prop_bad = orch.create_rebalance_proposal(
                        sess,
                        acct.id,
                        allocation_version_id=v1_id,
                        proposal_name="PG11-Rej-Prop",
                        max_position_pct=Decimal("0.50"),
                        max_sector_pct=Decimal("0.80"),
                        as_of_utc=now_utc,
                        provided_token=pg_rev_token,
                        idempotency_key=f"pg11-prop-rej-{acct.id}",
                    )
                    prop_bad_id = uuid.UUID(str(prop_bad["id"]))
                    with pytest.raises(DomainValidationError):
                        orch.execute_rebalance_proposal(
                            sess,
                            prop_bad_id,
                            reference_timeframe="15m",
                            provided_token=pg_rev_token,
                        )
                    orch.reject_rebalance_proposal(
                        sess, prop_bad_id, reason="Reject test", provided_token=pg_rev_token
                    )

                    prop_strict = orch.create_rebalance_proposal(
                        sess,
                        acct.id,
                        allocation_version_id=v1_id,
                        proposal_name="PG11-Strict-Policy-Reject",
                        max_position_pct=Decimal("0.50"),
                        max_sector_pct=Decimal("0.80"),
                        as_of_utc=now_utc,
                        provided_token=pg_rev_token,
                        idempotency_key=f"pg11-prop-strict-{acct.id}",
                    )
                    prop_strict_id = uuid.UUID(str(prop_strict["id"]))
                    orch.approve_rebalance_proposal(
                        sess,
                        prop_strict_id,
                        reason="Verify OMS fail-closed under SAMPLE_DEFAULT + enforce_market_hours",
                        provided_token=pg_rev_token,
                    )
                    strict_res = orch.execute_rebalance_proposal(
                        sess,
                        prop_strict_id,
                        reference_timeframe="15m",
                        provided_token=pg_rev_token,
                    )
                    assert strict_res["status"] == "FAILED"
                    strict_sum = strict_res["execution_summary"]
                    assert isinstance(strict_sum, dict)
                    assert strict_sum["risk_rejected_orders"] == 1

                    # Configure 24/7 research paper policy (matching E2E test) for fill verification
                    RiskPolicyService().update_active_policy(
                        sess,
                        max_order_notional=Decimal("100000"),
                        max_position_pct=Decimal("0.60"),
                        max_daily_loss=Decimal("10000"),
                        max_open_orders=20,
                        enforce_market_hours=False,
                        kill_switch_enabled=False,
                    )

                    prop_ok = orch.create_rebalance_proposal(
                        sess,
                        acct.id,
                        allocation_version_id=v1_id,
                        proposal_name="PG11-Exec-Prop",
                        max_position_pct=Decimal("0.50"),
                        max_sector_pct=Decimal("0.80"),
                        as_of_utc=now_utc,
                        provided_token=pg_rev_token,
                        idempotency_key=f"pg11-prop-ok-{acct.id}",
                    )
                    prop_ok_id = uuid.UUID(str(prop_ok["id"]))
                    orch.approve_rebalance_proposal(
                        sess, prop_ok_id, reason="Approve execute", provided_token=pg_rev_token
                    )
                    exec_1 = orch.execute_rebalance_proposal(
                        sess,
                        prop_ok_id,
                        reference_timeframe="15m",
                        provided_token=pg_rev_token,
                    )
                    assert exec_1["status"] == "EXECUTED"
                    # Idempotent duplicate retry creates zero extra OMS orders
                    exec_2 = orch.execute_rebalance_proposal(
                        sess,
                        prop_ok_id,
                        reference_timeframe="15m",
                        provided_token=pg_rev_token,
                    )
                    assert exec_2["status"] == "EXECUTED"
                    oms_orders = list(
                        sess.execute(
                            text("SELECT count(*) FROM orders WHERE account_id = :aid"),
                            {"aid": acct.id},
                        )
                    )
                    assert int(oms_orders[0][0]) == 2  # 1 strict RISK_REJECTED + 1 FILLED

                    # 11 & 12. Exposure, attribution & reconciliation
                    after_fill_ts = datetime.now(UTC)
                    exp = lc_svc.get_exposure_overview(sess, acct.id, as_of_utc=after_fill_ts)
                    assert Decimal(str(exp["gross_exposure_pct"])) > Decimal("0")
                    attr = orch.compute_portfolio_attribution(
                        sess, acct.id, as_of_utc=after_fill_ts
                    )
                    assert attr["ledger_reconciled"] is True
                    recon = orch.run_lifecycle_reconciliation(
                        sess, acct.id, provided_token=pg_rev_token
                    )
                    assert recon["status"] == "BALANCED"

                    # Multi-leg SELL-before-BUY rebalance cycle (PG11INFY 35% -> 10% + PG11TCS 30%)
                    inst_tcs = inst_svc.register_instrument(
                        sess,
                        symbol="PG11TCS",
                        exchange="NSE",
                        region=MarketRegion.INDIA,
                        asset_class=AssetClass.EQUITY,
                        currency="INR",
                        tick_size=Decimal("0.05"),
                        lot_size=Decimal("1"),
                        calendar_code="NSE_CASH",
                        sector="FINANCE",
                    )
                    b15_tcs = CsvMarketDataProvider().parse_csv_text(
                        "timestamp,open,high,low,close,volume\n"
                        f"{bar_ts.isoformat()},200,202,198,200,50000\n",
                        inst_svc.to_spec(inst_tcs),
                        timeframe="15m",
                    )
                    ing_svc.ingest_batch(sess, inst_tcs.id, b15_tcs, ingest_actor="pg11")
                    d2 = lc_svc.create_allocation_draft(
                        sess,
                        acct.id,
                        version_label="PG11-v2",
                        target_allocations=[
                            {
                                "instrument_id": str(inst.id),
                                "strategy_id": "MOM_PG11",
                                "target_weight": "0.10",
                            },
                            {
                                "instrument_id": str(inst_tcs.id),
                                "strategy_id": "VAL_PG11",
                                "target_weight": "0.30",
                            },
                        ],
                        cash_reserve_pct=Decimal("0.05"),
                        provided_token=pg_rev_token,
                        idempotency_key=f"pg11-v2-{acct.id}",
                    )
                    v2_id = uuid.UUID(str(d2["id"]))
                    lc_svc.submit_for_review(sess, v2_id, provided_token=pg_rev_token)
                    lc_svc.approve_allocation(
                        sess, v2_id, reason="Approve v2 rebalance", provided_token=pg_rev_token
                    )
                    lc_svc.pause_allocation(
                        sess, v1_id, reason="Swap to v2", provided_token=pg_rev_token
                    )
                    lc_svc.activate_allocation(
                        sess, v2_id, reason="Activate v2", provided_token=pg_rev_token
                    )
                    prop_v2 = orch.create_rebalance_proposal(
                        sess,
                        acct.id,
                        allocation_version_id=v2_id,
                        proposal_name="PG11-SellBeforeBuy",
                        max_position_pct=Decimal("0.50"),
                        max_sector_pct=Decimal("0.80"),
                        as_of_utc=datetime.now(UTC),
                        provided_token=pg_rev_token,
                        idempotency_key=f"pg11-prop-v2-{acct.id}",
                    )
                    prop_v2_orders = prop_v2["proposed_orders"]
                    assert isinstance(prop_v2_orders, list) and len(prop_v2_orders) == 2
                    assert prop_v2_orders[0]["side"] == "SELL"
                    assert prop_v2_orders[1]["side"] == "BUY"
                    prop_v2_id = uuid.UUID(str(prop_v2["id"]))
                    orch.approve_rebalance_proposal(
                        sess, prop_v2_id, reason="Approve SELL+BUY", provided_token=pg_rev_token
                    )
                    sess.commit()

                    # Concurrent approval & execution idempotency on PostgreSQL 16
                    def _exec_worker() -> str:
                        with lp_mgr.get_session_factory()() as w_sess:
                            res_w = PortfolioOrchestrationService(
                                settings=lp_settings
                            ).execute_rebalance_proposal(
                                w_sess,
                                prop_v2_id,
                                reference_timeframe="15m",
                                provided_token=pg_rev_token,
                            )
                            w_sess.commit()
                            return str(res_w["status"])

                    with ThreadPoolExecutor(max_workers=2) as pool:
                        fut_a = pool.submit(_exec_worker)
                        fut_b = pool.submit(_exec_worker)
                        statuses = {fut_a.result(), fut_b.result()}
                    assert statuses == {"EXECUTED"}
                    oms_orders_v2 = list(
                        sess.execute(
                            text("SELECT count(*) FROM orders WHERE account_id = :aid"),
                            {"aid": acct.id},
                        )
                    )
                    assert int(oms_orders_v2[0][0]) == 4  # 2 prior + 1 SELL + 1 BUY (no dupes)

                    recon2 = orch.run_lifecycle_reconciliation(
                        sess, acct.id, provided_token=pg_rev_token
                    )
                    assert recon2["status"] == "BALANCED"

                    # 13. Critical health breach blocks new orders
                    hc_crit = orch.evaluate_portfolio_health(
                        sess,
                        acct.id,
                        allocation_version_id=v2_id,
                        concentration_breach_pct=Decimal("10.0"),
                        as_of_utc=datetime.now(UTC),
                    )
                    assert hc_crit["blocks_new_orders"] is True

                    # 5. Pause -> Retire lifecycle transition
                    paused = lc_svc.pause_allocation(
                        sess, v2_id, reason="Pause check", provided_token=pg_rev_token
                    )
                    assert paused["lifecycle_status"] == "PAUSED"
                    retired = lc_svc.retire_allocation(
                        sess, v2_id, reason="Retire check", provided_token=pg_rev_token
                    )
                    assert retired["lifecycle_status"] == "RETIRED"
                    sess.commit()

                # 14. PostgreSQL immutability trigger on locked version & audit events
                with lp_mgr.get_engine().connect() as lp_conn:
                    for blocked in (
                        "UPDATE portfolio_allocation_versions SET version_label = 'tamper'",
                        "DELETE FROM portfolio_allocation_audit_events",
                        "UPDATE portfolio_allocation_audit_events SET reason = 'tamper'",
                    ):
                        with pytest.raises((IntegrityError, InternalError, ProgrammingError)):
                            lp_conn.execute(text(blocked))
                            lp_conn.commit()
                        lp_conn.rollback()
            finally:
                lp_mgr.dispose()
                _ = OrderModel
        finally:
            with (
                admin_mgr.get_engine()
                .connect()
                .execution_options(isolation_level="AUTOCOMMIT") as adm_clean
            ):
                adm_clean.execute(
                    text("SELECT set_config('alogotrade.lp_role', :r, false)"), {"r": lp_role}
                )
                try:
                    adm_clean.execute(
                        text(
                            "DO $$ DECLARE r text := current_setting('alogotrade.lp_role'); "
                            "BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN "
                            "  EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA public "
                            "REVOKE ALL ON TABLES FROM %I', r); "
                            "  EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA public "
                            "REVOKE ALL ON SEQUENCES FROM %I', r); "
                            "  EXECUTE format('REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA "
                            "public FROM %I', r); "
                            "  EXECUTE format('REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA "
                            "public FROM %I', r); "
                            "  EXECUTE format('REVOKE ALL PRIVILEGES ON SCHEMA public FROM %I', "
                            "r); "
                            "  EXECUTE format('REVOKE ALL PRIVILEGES ON SCHEMA "
                            "governance_internal FROM %I', r); "
                            "  EXECUTE format('DROP ROLE %I', r); "
                            "END IF; END $$;"
                        )
                    )
                finally:
                    adm_clean.execute(text("SELECT set_config('alogotrade.lp_role', '', false)"))
            admin_mgr.dispose()


def test_postgres_live_phase12_global_markets_and_acls() -> None:
    """Verify Phase 12 exchange registry, cross-exchange resolution, FX & ACLs on PG."""
    explicit_test_url = resolve_safe_test_database_url()
    if explicit_test_url is None:
        if os.environ.get("REQUIRE_POSTGRES_TESTS") == "1":
            pytest.fail("TEST_DATABASE_URL is not configured but REQUIRE_POSTGRES_TESTS=1")
        pytest.skip("Set explicit TEST_DATABASE_URL to run PostgreSQL Phase 12 tests.")

    from urllib.parse import urlsplit, urlunsplit

    from backend.core.domain import ExecutionEnvironment
    from backend.global_markets.service import GlobalMarketService
    from backend.storage.models.orders_and_audit import OrderFillModel, OrderModel

    alembic_cfg = Config("alembic.ini")
    with isolated_test_database(explicit_test_url) as iso_db:
        safe_url = iso_db.url
        alembic_cfg.set_main_option("sqlalchemy.url", safe_url)
        command.upgrade(alembic_cfg, "head")

        admin_mgr = DatabaseManager(Settings(_env_file=None, DATABASE_URL=safe_url))
        gm_admin = GlobalMarketService(settings=Settings(_env_file=None, DATABASE_URL=safe_url))
        with admin_mgr.get_session_factory()() as seed_sess:
            gm_admin.seed_defaults(seed_sess)
            FeeScheduleService().seed_defaults(seed_sess)
            seed_sess.commit()

        lp_role = f"pqts_p12_{uuid.uuid4().hex[:10]}"
        lp_pwd = f"Lp!{uuid.uuid4().hex}"
        try:
            with (
                admin_mgr.get_engine()
                .connect()
                .execution_options(isolation_level="AUTOCOMMIT") as adm
            ):
                ver = str(
                    adm.execute(text("SELECT version_num FROM alembic_version;")).scalar_one()
                )
                assert ver == "0024_phase12_global_markets"
                adm.execute(
                    text("SELECT set_config('alogotrade.lp_role', :r, false)"), {"r": lp_role}
                )
                adm.execute(
                    text("SELECT set_config('alogotrade.lp_pwd', :p, false)"), {"p": lp_pwd}
                )
                try:
                    adm.execute(
                        text(
                            "DO $$ DECLARE r text := current_setting('alogotrade.lp_role'); "
                            "p text := current_setting('alogotrade.lp_pwd'); "
                            "BEGIN EXECUTE format('CREATE ROLE %I LOGIN PASSWORD %L', r, p); "
                            "EXECUTE format('GRANT USAGE ON SCHEMA public TO %I', r); "
                            "EXECUTE format('SELECT grant_quant_runtime_privileges(%L)', r); "
                            "END $$;"
                        )
                    )
                finally:
                    adm.execute(text("SELECT set_config('alogotrade.lp_role', '', false)"))
                    adm.execute(text("SELECT set_config('alogotrade.lp_pwd', '', false)"))

            parsed = urlsplit(safe_url)
            lp_url = urlunsplit(
                (
                    parsed.scheme,
                    f"{lp_role}:{lp_pwd}@{parsed.hostname}:{parsed.port or 5432}",
                    parsed.path,
                    parsed.query,
                    parsed.fragment,
                )
            )
            lp_settings = Settings(_env_file=None, DATABASE_URL=lp_url, TRADING_MODE="paper")
            lp_mgr = DatabaseManager(lp_settings)
            try:
                with lp_mgr.get_session_factory()() as sess:
                    gm = GlobalMarketService(settings=lp_settings)
                    exchanges = gm.list_exchanges(sess)
                    by_code = {str(e["code"]): e for e in exchanges}
                    assert by_code["NSE"]["support_tier"] == "PRIMARY_SUPPORTED"
                    assert by_code["NYSE"]["support_tier"] == "RESEARCH_IMPORT_ONLY"

                    inst_svc = InstrumentService()
                    nse_tcs = inst_svc.register_instrument(
                        sess,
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
                    nyse_tcs = inst_svc.register_instrument(
                        sess,
                        symbol="TCS",
                        exchange="NYSE",
                        region=MarketRegion.GLOBAL,
                        asset_class=AssetClass.EQUITY,
                        currency="USD",
                        tick_size=Decimal("0.01"),
                        lot_size=Decimal("1"),
                        calendar_code="NYSE_CASH",
                        sector="TECH",
                    )
                    resolved = gm.resolve_instruments(sess, query="TCS")
                    assert resolved["collision_detected"] is True
                    resolved_nyse = gm.resolve_instruments(sess, query="NYSE:TCS")
                    assert resolved_nyse["collision_detected"] is False
                    raw_nyse = resolved_nyse["matches"]
                    assert isinstance(raw_nyse, list)
                    assert len(raw_nyse) == 1

                    ing_svc = MarketDataIngestionService(inst_svc)
                    eval_ts = datetime(2026, 1, 16, 21, 5, tzinfo=UTC)
                    batch_us = CsvMarketDataProvider().parse_csv_text(
                        "timestamp,open,high,low,close,volume\n"
                        "2026-01-15T21:00:00+00:00,100,101,99,100,10000\n"
                        "2026-01-16T21:00:00+00:00,110,111,109,110,10000\n",
                        inst_svc.to_spec(nyse_tcs),
                        timeframe="1d",
                    )
                    ing_svc.ingest_batch(sess, nyse_tcs.id, batch_us, ingest_actor="pg12")

                    ledger = PortfolioAccountingService(ing_svc)
                    acct = ledger.create_account(
                        sess,
                        name="pg12-global-acct",
                        base_currency="INR",
                        initial_cash=Decimal("100000"),
                        environment=ExecutionEnvironment.PAPER,
                        created_at=datetime(2026, 1, 15, 20, 0, tzinfo=UTC),
                    )
                    ord_id, fill_id = uuid.uuid4(), uuid.uuid4()
                    sess.add(
                        OrderModel(
                            id=ord_id,
                            account_id=acct.id,
                            instrument_id=nyse_tcs.id,
                            idempotency_key=f"pg12-{ord_id}",
                            client_order_id=f"pg12c-{ord_id}",
                            request_hash="b" * 64,
                            environment="PAPER",
                            strategy_id="pg12_strat",
                            side="BUY",
                            order_type="MARKET",
                            time_in_force="DAY",
                            quantity=Decimal("10"),
                            filled_quantity=Decimal("10"),
                            status="FILLED",
                            fee_schedule_code="ZERO_FEE",
                            reserved_cash_amount=Decimal("0"),
                            created_at=datetime(2026, 1, 15, 21, 0, tzinfo=UTC),
                            updated_at=datetime(2026, 1, 15, 21, 0, tzinfo=UTC),
                        )
                    )
                    sess.flush()
                    sess.add(
                        OrderFillModel(
                            id=fill_id,
                            order_id=ord_id,
                            external_fill_id=f"pg12f-{fill_id}",
                            fill_quantity=Decimal("10"),
                            fill_price=Decimal("100"),
                            reference_price=Decimal("100"),
                            fee_schedule_code="ZERO_FEE",
                            fees_are_estimate=False,
                            net_cash_delta=Decimal("-1000"),
                            filled_at=datetime(2026, 1, 15, 21, 0, tzinfo=UTC),
                        )
                    )
                    sess.flush()
                    # Without FX -> price_complete=True, fx_complete=False, valuation_complete=False
                    val_missing = gm.evaluate_global_portfolio_valuation(
                        sess, acct.id, as_of_utc=eval_ts
                    )
                    assert val_missing["price_complete"] is True
                    assert val_missing["fx_complete"] is False
                    assert val_missing["valuation_complete"] is False

                    # Cross-currency position/fill tracked without automatic cash-ledger FX swap
                    gm.record_fx_rate(
                        sess,
                        base_currency="USD",
                        quote_currency="INR",
                        rate=Decimal("85.00"),
                        effective_at=datetime(2026, 1, 16, 20, 0, tzinfo=UTC),
                        source="ecb_sample",
                        verification_status="VERIFIED",
                    )
                    val = gm.evaluate_global_portfolio_valuation(
                        sess, acct.id, as_of_utc=eval_ts, record_fx_audit=True
                    )
                    assert val["fx_complete"] is True
                    assert val["price_complete"] is True
                    assert val["valuation_complete"] is True
                    _ = nse_tcs
                    sess.commit()

                with lp_mgr.get_engine().connect() as lp_conn:
                    for blocked in (
                        "UPDATE fx_rates SET rate = 90.0",
                        "DELETE FROM fx_rates",
                        "UPDATE fx_conversion_audit_events SET fx_status = 'MISSING'",
                        "DELETE FROM fx_conversion_audit_events",
                    ):
                        with pytest.raises((IntegrityError, InternalError, ProgrammingError)):
                            lp_conn.execute(text(blocked))
                            lp_conn.commit()
                        lp_conn.rollback()
            finally:
                lp_mgr.dispose()
        finally:
            with (
                admin_mgr.get_engine()
                .connect()
                .execution_options(isolation_level="AUTOCOMMIT") as adm_clean
            ):
                adm_clean.execute(
                    text("SELECT set_config('alogotrade.lp_role', :r, false)"), {"r": lp_role}
                )
                try:
                    adm_clean.execute(
                        text(
                            "DO $$ DECLARE r text := current_setting('alogotrade.lp_role'); "
                            "BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN "
                            "  EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA public "
                            "REVOKE ALL ON TABLES FROM %I', r); "
                            "  EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA public "
                            "REVOKE ALL ON SEQUENCES FROM %I', r); "
                            "  EXECUTE format('REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA "
                            "public FROM %I', r); "
                            "  EXECUTE format('REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA "
                            "public FROM %I', r); "
                            "  EXECUTE format('REVOKE ALL PRIVILEGES ON SCHEMA public FROM %I', "
                            "r); "
                            "  EXECUTE format('REVOKE ALL PRIVILEGES ON SCHEMA "
                            "governance_internal FROM %I', r); "
                            "  EXECUTE format('DROP ROLE %I', r); "
                            "END IF; END $$;"
                        )
                    )
                finally:
                    adm_clean.execute(text("SELECT set_config('alogotrade.lp_role', '', false)"))
            admin_mgr.dispose()
