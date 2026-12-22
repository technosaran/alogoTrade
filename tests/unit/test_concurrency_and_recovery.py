"""Financial invariant, concurrency serialization, and rollback recovery tests."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
import tempfile
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker

from backend.core.config import Settings
from backend.core.domain import (
    AssetClass,
    FeeBreakdown,
    MarketCalendarOverride,
    MarketRegion,
    OrderSide,
    OrderStatus,
    OrderType,
)
from backend.core.exceptions import ConflictError
from backend.execution.fees import FeeScheduleService
from backend.execution.oms import OrderManagementService
from backend.execution.paper_adapter import PaperExecutionAdapter
from backend.market_data.calendars import MarketCalendarService
from backend.market_data.ingestion import MarketDataIngestionService
from backend.market_data.instruments import InstrumentService
from backend.market_data.providers.csv_provider import CsvMarketDataProvider
from backend.portfolio.ledger import PortfolioAccountingService
from backend.risk.policies import RiskPolicyService
from backend.storage.base import Base
from backend.storage.models.orders_and_audit import OrderModel


def test_concurrent_buy_submissions_cannot_overspend_cash() -> None:
    """Simultaneous orders compete for finite cash; double-entry and cash bounds always hold."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        db_file = Path(tmp_dir) / "concurrent_orders.db"
        engine = create_engine(
            f"sqlite+pysqlite:///{db_file}",
            connect_args={"check_same_thread": False, "timeout": 30},
        )

        @event.listens_for(engine, "connect")
        def set_sqlite_immediate(dbapi_connection: object, _record: object) -> None:
            cursor = dbapi_connection.cursor()  # type: ignore[attr-defined]
            cursor.execute("PRAGMA busy_timeout = 30000")
            cursor.execute("PRAGMA journal_mode = WAL")
            cursor.close()

        try:
            Base.metadata.create_all(engine)
            session_factory = sessionmaker(bind=engine, autocommit=False, autoflush=False)

            with session_factory() as setup_session:
                cal_svc = MarketCalendarService()
                cal_svc.seed_defaults(setup_session)
                cal_svc.import_calendar_schedule(
                    setup_session,
                    calendar_code="NSE_CASH",
                    version="2026.complete",
                    completeness_status="COMPLETE",
                    coverage_start_date=date(2026, 1, 1),
                    coverage_end_date=date(2026, 12, 31),
                    overrides=[
                        MarketCalendarOverride(
                            calendar_code="NSE_CASH",
                            session_date=date(2026, 1, 26),
                            name="Republic Day",
                            is_closed=True,
                            version="2026.complete",
                        )
                    ],
                    verification_source="NSE 2026 Official Holiday Schedule",
                )
                FeeScheduleService().seed_defaults(setup_session)
                policy = RiskPolicyService().seed_default_policy(setup_session)
                policy.max_order_notional = Decimal("50000")
                policy.max_position_pct = Decimal("1.0")
                inst_svc = InstrumentService()
                inst = inst_svc.register_instrument(
                    setup_session,
                    symbol="HDFCBANK",
                    exchange="NSE",
                    region=MarketRegion.INDIA,
                    asset_class=AssetClass.EQUITY,
                    currency="INR",
                    tick_size=Decimal("0.05"),
                    lot_size=Decimal("1"),
                    calendar_code="NSE_CASH",
                )
                csv_text = (
                    "timestamp,open,high,low,close,volume\n"
                    "2026-07-06T05:55:00Z,1000,1010,995,1000,100000\n"
                )
                batch = CsvMarketDataProvider().parse_csv_text(
                    csv_text, inst_svc.to_spec(inst), timeframe="1m"
                )
                MarketDataIngestionService(inst_svc).ingest_batch(setup_session, inst.id, batch)
                # Cash = 100,000; each 40-share order costs ~40,000 -> at most 2 can succeed!
                account = PortfolioAccountingService().create_account(
                    setup_session,
                    name="concurrency-acct",
                    base_currency="INR",
                    initial_cash=Decimal("100000"),
                )
                inst_id = inst.id
                acct_id = account.id
                setup_session.commit()

            settings = Settings(
                _env_file=None,
                TRADING_MODE="paper",
                LIVE_TRADING_ENABLED=False,
                PAPER_SLIPPAGE_BPS=Decimal("0"),
            )

            def submit_worker(idx: int) -> str:
                oms = OrderManagementService(settings=settings)
                with session_factory() as worker_session:
                    worker_session.connection().exec_driver_sql("BEGIN IMMEDIATE")
                    res = oms.submit_order(
                        worker_session,
                        account_id=acct_id,
                        instrument_id=inst_id,
                        idempotency_key=f"concurrent-key-{idx}",
                        side=OrderSide.BUY,
                        order_type=OrderType.MARKET,
                        quantity=Decimal("40"),
                        as_of_utc=datetime(2026, 7, 6, 6, 0, tzinfo=UTC),
                    )
                    worker_session.commit()
                    return res.order.status

            with ThreadPoolExecutor(max_workers=4) as pool:
                statuses = list(pool.map(submit_worker, range(4)))

            assert statuses.count(OrderStatus.FILLED.value) == 2
            assert statuses.count(OrderStatus.RISK_REJECTED.value) == 2

            with session_factory() as verify_session:
                trial = PortfolioAccountingService().verify_trial_balance(verify_session, acct_id)
                assert trial.is_balanced is True
                assert trial.account_cash_balance >= Decimal("0")
                assert trial.account_reserved_cash == Decimal("0")
        finally:
            engine.dispose()


def test_transaction_rollback_leaves_clean_ledger_on_adapter_crash() -> None:
    """Mid-flight execution failure rolls back cleanly without orphaned reservations."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        engine = create_engine(f"sqlite+pysqlite:///{Path(tmp_dir) / 'rollback.db'}")
        try:
            Base.metadata.create_all(engine)
            session_factory = sessionmaker(bind=engine, autocommit=False, autoflush=False)

            with session_factory() as setup_session:
                cal_svc = MarketCalendarService()
                cal_svc.seed_defaults(setup_session)
                cal_svc.import_calendar_schedule(
                    setup_session,
                    calendar_code="NSE_CASH",
                    version="2026.complete",
                    completeness_status="COMPLETE",
                    coverage_start_date=date(2026, 1, 1),
                    coverage_end_date=date(2026, 12, 31),
                    overrides=[
                        MarketCalendarOverride(
                            calendar_code="NSE_CASH",
                            session_date=date(2026, 1, 26),
                            name="Republic Day",
                            is_closed=True,
                            version="2026.complete",
                        )
                    ],
                    verification_source="NSE 2026 Official Holiday Schedule",
                )
                FeeScheduleService().seed_defaults(setup_session)
                RiskPolicyService().seed_default_policy(setup_session)
                inst_svc = InstrumentService()
                inst = inst_svc.register_instrument(
                    setup_session,
                    symbol="SBIN",
                    exchange="NSE",
                    region=MarketRegion.INDIA,
                    asset_class=AssetClass.EQUITY,
                    currency="INR",
                    tick_size=Decimal("0.05"),
                    lot_size=Decimal("1"),
                    calendar_code="NSE_CASH",
                )
                csv_text = (
                    "timestamp,open,high,low,close,volume\n"
                    "2026-07-06T05:55:00Z,800,810,795,800,100000\n"
                )
                batch = CsvMarketDataProvider().parse_csv_text(
                    csv_text, inst_svc.to_spec(inst), timeframe="1m"
                )
                MarketDataIngestionService(inst_svc).ingest_batch(setup_session, inst.id, batch)
                account = PortfolioAccountingService().create_account(
                    setup_session,
                    name="rollback-acct",
                    base_currency="INR",
                    initial_cash=Decimal("100000"),
                )
                inst_id = inst.id
                acct_id = account.id
                setup_session.commit()

            settings = Settings(_env_file=None, TRADING_MODE="paper", LIVE_TRADING_ENABLED=False)
            crashing_adapter = MagicMock(spec=PaperExecutionAdapter)
            crashing_adapter.submit_order.side_effect = RuntimeError("Simulated adapter crash")
            oms = OrderManagementService(settings=settings, paper_adapter=crashing_adapter)

            with session_factory() as tx_session:
                with pytest.raises(RuntimeError, match="Simulated adapter crash"):
                    oms.submit_order(
                        tx_session,
                        account_id=acct_id,
                        instrument_id=inst_id,
                        idempotency_key="crash-1",
                        side=OrderSide.BUY,
                        order_type=OrderType.MARKET,
                        quantity=Decimal("10"),
                        as_of_utc=datetime(2026, 7, 6, 6, 0, tzinfo=UTC),
                    )
                tx_session.rollback()

            with session_factory() as check_session:
                trial = PortfolioAccountingService().verify_trial_balance(check_session, acct_id)
                assert trial.is_balanced is True
                assert trial.account_cash_balance == Decimal("100000.00000000")
                assert trial.account_reserved_cash == Decimal("0")
                assert check_session.execute(select(OrderModel)).scalars().all() == []
        finally:
            engine.dispose()


def test_concurrent_partial_fills_and_every_journal_entry_balances() -> None:
    """Simultaneous partial fills cannot overfill or unbalance per-entry/trial ledgers."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        engine = create_engine(
            f"sqlite+pysqlite:///{Path(tmp_dir) / 'concurrent_fills.db'}",
            connect_args={"check_same_thread": False, "timeout": 30},
        )

        @event.listens_for(engine, "connect")
        def set_sqlite_immediate(dbapi_connection: object, _record: object) -> None:
            cursor = dbapi_connection.cursor()  # type: ignore[attr-defined]
            cursor.execute("PRAGMA busy_timeout = 30000")
            cursor.execute("PRAGMA journal_mode = WAL")
            cursor.close()

        try:
            Base.metadata.create_all(engine)
            session_factory = sessionmaker(bind=engine, autocommit=False, autoflush=False)

            with session_factory() as setup_session:
                cal_svc = MarketCalendarService()
                cal_svc.seed_defaults(setup_session)
                cal_svc.import_calendar_schedule(
                    setup_session,
                    calendar_code="NSE_CASH",
                    version="2026.complete",
                    completeness_status="COMPLETE",
                    coverage_start_date=date(2026, 1, 1),
                    coverage_end_date=date(2026, 12, 31),
                    overrides=[
                        MarketCalendarOverride(
                            calendar_code="NSE_CASH",
                            session_date=date(2026, 1, 26),
                            name="Republic Day",
                            is_closed=True,
                            version="2026.complete",
                        )
                    ],
                    verification_source="NSE 2026 Official Holiday Schedule",
                )
                FeeScheduleService().seed_defaults(setup_session)
                policy = RiskPolicyService().seed_default_policy(setup_session)
                policy.max_order_notional = Decimal("50000")
                policy.max_position_pct = Decimal("1.0")
                inst_svc = InstrumentService()
                inst = inst_svc.register_instrument(
                    setup_session,
                    symbol="ITC",
                    exchange="NSE",
                    region=MarketRegion.INDIA,
                    asset_class=AssetClass.EQUITY,
                    currency="INR",
                    tick_size=Decimal("0.05"),
                    lot_size=Decimal("1"),
                    calendar_code="NSE_CASH",
                )
                csv_text = (
                    "timestamp,open,high,low,close,volume\n"
                    "2026-07-06T05:55:00Z,500,505,495,500,100000\n"
                )
                batch = CsvMarketDataProvider().parse_csv_text(
                    csv_text, inst_svc.to_spec(inst), timeframe="1m"
                )
                MarketDataIngestionService(inst_svc).ingest_batch(setup_session, inst.id, batch)
                acct = PortfolioAccountingService().create_account(
                    setup_session,
                    name="fill-race-acct",
                    base_currency="INR",
                    initial_cash=Decimal("50000"),
                )
                settings = Settings(
                    _env_file=None,
                    TRADING_MODE="paper",
                    LIVE_TRADING_ENABLED=False,
                    PAPER_SLIPPAGE_BPS=Decimal("0"),
                )
                oms = OrderManagementService(settings=settings)
                sub = oms.submit_order(
                    setup_session,
                    account_id=acct.id,
                    instrument_id=inst.id,
                    idempotency_key="fill-race-parent-1",
                    side=OrderSide.BUY,
                    order_type=OrderType.LIMIT,
                    quantity=Decimal("20"),
                    limit_price=Decimal("500.00"),
                    simulate_fill=False,
                    as_of_utc=datetime(2026, 7, 6, 6, 0, tzinfo=UTC),
                )
                order_id = sub.order.id
                acct_id = acct.id
                setup_session.commit()

            zero_fee = FeeBreakdown(
                Decimal("0"), Decimal("0"), Decimal("0"), Decimal("0"), Decimal("0"), True, "Z"
            )

            def fill_worker(idx: int) -> str:
                worker_oms = OrderManagementService(settings=settings)
                with session_factory() as ws:
                    ws.connection().exec_driver_sql("BEGIN IMMEDIATE")
                    try:
                        worker_oms.apply_fill(
                            ws,
                            order_id=order_id,
                            external_fill_id=f"RACE-FILL-{idx}",
                            fill_quantity=Decimal("10"),
                            fill_price=Decimal("500.00"),
                            reference_price=Decimal("500.00"),
                            slippage_bps=Decimal("0"),
                            fees=zero_fee,
                            filled_at=datetime(2026, 7, 6, 6, 1, tzinfo=UTC),
                        )
                        ws.commit()
                        return "APPLIED"
                    except ConflictError:
                        ws.rollback()
                        return "REJECTED_TERMINAL"

            with ThreadPoolExecutor(max_workers=4) as pool:
                outcomes = list(pool.map(fill_worker, range(4)))

            # Exactly 2 fills of 10 complete the 20-share order; remaining 2 fail on terminal status
            assert outcomes.count("APPLIED") == 2
            assert outcomes.count("REJECTED_TERMINAL") == 2

            with session_factory() as check_session:
                from backend.storage.models.portfolio import JournalEntryModel, LedgerPostingModel

                trial = PortfolioAccountingService().verify_trial_balance(check_session, acct_id)
                assert trial.is_balanced is True
                assert trial.account_reserved_cash == Decimal("0")
                assert trial.account_cash_balance == Decimal("40000.00000000")

                for je in (
                    check_session.execute(
                        select(JournalEntryModel).where(JournalEntryModel.account_id == acct_id)
                    )
                    .scalars()
                    .all()
                ):
                    lines = (
                        check_session.execute(
                            select(LedgerPostingModel).where(
                                LedgerPostingModel.journal_entry_id == je.id
                            )
                        )
                        .scalars()
                        .all()
                    )
                    debits = sum((ln.amount for ln in lines if ln.side == "DEBIT"), Decimal("0"))
                    credits = sum((ln.amount for ln in lines if ln.side == "CREDIT"), Decimal("0"))
                    assert debits == credits
        finally:
            engine.dispose()
