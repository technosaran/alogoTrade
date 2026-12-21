"""Unit tests for Step 5 genuine double-entry accounting and P&L invariants."""

from collections.abc import Generator
from datetime import UTC, datetime
from decimal import Decimal
import uuid

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from backend.core.domain import AssetClass, FeeBreakdown, MarketRegion, OrderSide
from backend.core.exceptions import ConflictError, DomainValidationError
from backend.core.money import CurrencyMismatchError
from backend.market_data.calendars import MarketCalendarService
from backend.market_data.ingestion import MarketDataIngestionService
from backend.market_data.instruments import InstrumentService
from backend.market_data.providers.csv_provider import CsvMarketDataProvider
from backend.portfolio.ledger import PortfolioAccountingService
from backend.storage.base import Base
from backend.storage.models.portfolio import JournalEntryModel, LedgerPostingModel


@pytest.fixture()
def db_session() -> Generator[Session, None, None]:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    session = session_factory()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def test_double_entry_buy_partial_sell_and_trial_balance(db_session: Session) -> None:
    """Every cash move, reservation, buy fill, and sell fill balances debits == credits."""
    MarketCalendarService().seed_defaults(db_session)
    inst_svc = InstrumentService()
    inst = inst_svc.register_instrument(
        db_session,
        symbol="INFY",
        exchange="NSE",
        region=MarketRegion.INDIA,
        asset_class=AssetClass.EQUITY,
        currency="INR",
        tick_size=Decimal("0.05"),
        lot_size=Decimal("1"),
        calendar_code="NSE_CASH",
    )

    ledger = PortfolioAccountingService()
    account = ledger.create_account(
        db_session,
        name="india-paper",
        base_currency="INR",
        initial_cash=Decimal("100000"),
    )

    order_id = uuid.uuid4()
    ledger.reserve_cash(db_session, account.id, order_id, Decimal("16000"))

    buy_fees = FeeBreakdown(
        commission=Decimal("20"),
        slippage_cost=Decimal("5"),
        tax_cost=Decimal("15"),
        exchange_fee=Decimal("2"),
        other_charges=Decimal("1"),
        is_estimate=True,
        schedule_id="IN_NSE_EQ_EST_2026",
    )
    delta_buy, reserved_used = ledger.apply_fill_settlement(
        db_session,
        account_id=account.id,
        instrument=inst,
        order_id=order_id,
        fill_id=uuid.uuid4(),
        side=OrderSide.BUY,
        fill_quantity=Decimal("10"),
        fill_price=Decimal("1500"),
        fees=buy_fees,
        order_reserved_remaining=Decimal("16000"),
        occurred_at=datetime(2026, 7, 6, 5, 0, tzinfo=UTC),
    )
    assert delta_buy == Decimal("-15038.00000000")
    assert reserved_used == Decimal("15038.00000000")

    # Release leftover 962 reservation
    released = ledger.release_reserved_cash(
        db_session, account.id, order_id, Decimal("16000") - reserved_used
    )
    assert released == Decimal("962.00000000")

    # Sell 4 shares @ 1600 -> gross gain 400, net of 30 fees -> 370 realized P&L
    sell_fees = FeeBreakdown(
        commission=Decimal("20"),
        slippage_cost=Decimal("0"),
        tax_cost=Decimal("8"),
        exchange_fee=Decimal("2"),
        other_charges=Decimal("0"),
        is_estimate=True,
        schedule_id="IN_NSE_EQ_EST_2026",
    )
    delta_sell, _ = ledger.apply_fill_settlement(
        db_session,
        account_id=account.id,
        instrument=inst,
        order_id=uuid.uuid4(),
        fill_id=uuid.uuid4(),
        side=OrderSide.SELL,
        fill_quantity=Decimal("4"),
        fill_price=Decimal("1600"),
        fees=sell_fees,
        order_reserved_remaining=Decimal("0"),
        occurred_at=datetime(2026, 7, 6, 6, 0, tzinfo=UTC),
    )
    assert delta_sell == Decimal("6370.00000000")

    trial = ledger.verify_trial_balance(db_session, account.id)
    assert trial.is_balanced is True
    assert trial.total_debits == trial.total_credits
    assert trial.account_reserved_cash == Decimal("0")

    # Without stored bars, unrealized_pnl must be None (never fabricated!)
    snap_no_bars = ledger.get_account_snapshot(db_session, account.id)
    assert snap_no_bars.unrealized_pnl is None
    assert snap_no_bars.equity_value is None
    assert snap_no_bars.realized_pnl == Decimal("370.00000000")

    # Ingest a real bar at 1550 -> 6 shares * (1550 - 1500) = 300 unrealized P&L
    batch = CsvMarketDataProvider().parse_csv_text(
        "timestamp,open,high,low,close,volume\n2026-07-06,1500,1610,1495,1550,500000\n",
        inst_svc.to_spec(inst),
    )
    MarketDataIngestionService(inst_svc).ingest_batch(db_session, inst.id, batch)

    snap_with_bar = ledger.get_account_snapshot(db_session, account.id)
    assert snap_with_bar.unrealized_pnl == Decimal("300.00000000")
    assert snap_with_bar.positions[0].quantity == Decimal("6.00000000")


def test_short_selling_and_cross_currency_settlement_are_rejected(db_session: Session) -> None:
    """Long-only Phase 1 rejects selling unheld shares and cross-currency settlements."""
    MarketCalendarService().seed_defaults(db_session)
    inst_svc = InstrumentService()
    us_inst = inst_svc.register_instrument(
        db_session,
        symbol="MSFT",
        exchange="NASDAQ",
        region=MarketRegion.GLOBAL,
        asset_class=AssetClass.EQUITY,
        currency="USD",
        tick_size=Decimal("0.01"),
        lot_size=Decimal("1"),
        calendar_code="NASDAQ_CASH",
    )
    ledger = PortfolioAccountingService()
    inr_account = ledger.create_account(
        db_session,
        name="inr-only",
        base_currency="INR",
        initial_cash=Decimal("50000"),
    )
    usd_account = ledger.create_account(
        db_session,
        name="usd-only",
        base_currency="USD",
        initial_cash=Decimal("5000"),
    )
    zero_fees = FeeBreakdown(
        commission=Decimal("0"),
        slippage_cost=Decimal("0"),
        tax_cost=Decimal("0"),
        exchange_fee=Decimal("0"),
        other_charges=Decimal("0"),
        is_estimate=True,
        schedule_id="ZERO",
    )

    with pytest.raises(CurrencyMismatchError, match="Currency mismatch"):
        ledger.apply_fill_settlement(
            db_session,
            account_id=inr_account.id,
            instrument=us_inst,
            order_id=uuid.uuid4(),
            fill_id=uuid.uuid4(),
            side=OrderSide.BUY,
            fill_quantity=Decimal("1"),
            fill_price=Decimal("400"),
            fees=zero_fees,
            order_reserved_remaining=Decimal("0"),
            occurred_at=datetime.now(UTC),
        )

    with pytest.raises(DomainValidationError, match="Cannot sell"):
        ledger.apply_fill_settlement(
            db_session,
            account_id=usd_account.id,
            instrument=us_inst,
            order_id=uuid.uuid4(),
            fill_id=uuid.uuid4(),
            side=OrderSide.SELL,
            fill_quantity=Decimal("1"),
            fill_price=Decimal("400"),
            fees=zero_fees,
            order_reserved_remaining=Decimal("0"),
            occurred_at=datetime.now(UTC),
        )


def test_posted_ledger_records_are_immutable_and_rollback_cleanly(
    db_session: Session,
) -> None:
    """Posted JournalEntry/LedgerPosting records block UPDATE/DELETE and roll back failures."""
    ledger = PortfolioAccountingService()
    account = ledger.create_account(
        db_session,
        name="immut-acct",
        base_currency="INR",
        initial_cash=Decimal("25000"),
    )
    db_session.commit()

    entry = db_session.execute(
        select(JournalEntryModel).where(JournalEntryModel.account_id == account.id)
    ).scalar_one()
    posting = (
        db_session.execute(
            select(LedgerPostingModel).where(LedgerPostingModel.journal_entry_id == entry.id)
        )
        .scalars()
        .first()
    )
    assert posting is not None

    with pytest.raises(ConflictError, match="immutable"):
        entry.memo = "tampered"
        db_session.flush()
    db_session.rollback()

    with pytest.raises(ConflictError, match="immutable"):
        db_session.delete(posting)
        db_session.flush()
    db_session.rollback()

    # Trial balance remains clean after rolled-back deposit failure
    with pytest.raises(ValueError, match="simulated mid-posting crash"):
        with db_session.begin_nested():
            ledger.deposit_cash(db_session, account.id, Decimal("5000"))
            raise ValueError("simulated mid-posting crash")

    trial = ledger.verify_trial_balance(db_session, account.id)
    assert trial.is_balanced is True
    assert trial.account_cash_balance == Decimal("25000.00000000")
