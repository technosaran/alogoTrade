"""Phase 3 tests: event-driven paper execution, sessions, DAY expiry, recovery, reconciliation."""

from collections.abc import Generator
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
import uuid

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from backend.core.config import Settings
from backend.core.domain import (
    AssetClass,
    MarketCalendarOverride,
    MarketRegion,
    OrderSide,
    OrderStatus,
    OrderType,
    PaperSessionStatus,
    TimeInForce,
)
from backend.core.exceptions import ConflictError, DomainValidationError, LiveTradingDisabledError
from backend.core.money import ZERO
from backend.execution.fees import FeeScheduleService
from backend.execution.oms import OrderManagementService
from backend.execution.paper_engine import PaperTradingEngine
from backend.execution.reconciliation import ExecutionReconciliationService
from backend.execution.state_machine import OrderStateMachine
from backend.market_data.calendars import MarketCalendarService
from backend.market_data.ingestion import MarketDataIngestionService
from backend.market_data.instruments import InstrumentService
from backend.market_data.providers.csv_provider import CsvMarketDataProvider
from backend.portfolio.ledger import PortfolioAccountingService
from backend.risk.policies import RiskPolicyService
from backend.storage.base import Base
from backend.storage.models.market_data import OhlcvBarModel
from backend.storage.models.orders_and_audit import AuditEventModel, OrderFillModel, OrderModel
from backend.storage.models.paper_trading import PaperSessionEventModel
from backend.storage.models.portfolio import PortfolioCorporateActionModel


@pytest.fixture()
def db_session() -> Generator[Session, None, None]:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    session = session_factory()
    try:
        MarketCalendarService().seed_defaults(session)
        FeeScheduleService().seed_defaults(session)
        RiskPolicyService().seed_default_policy(session)
        session.commit()
        yield session
    finally:
        session.close()
        engine.dispose()


def _paper_settings(**overrides: object) -> Settings:
    defaults: dict[str, object] = {
        "_env_file": None,
        "TRADING_MODE": "paper",
        "LIVE_TRADING_ENABLED": False,
        "PAPER_ALLOW_EOD_FILLS": True,
        "PAPER_MAX_BAR_AGE_HOURS": 72,
        "PAPER_SLIPPAGE_BPS": Decimal("0"),
        "PAPER_MAX_PARTICIPATION_RATE": Decimal("0.10"),
    }
    defaults.update(overrides)
    return Settings(**defaults)  # type: ignore[arg-type]


def _setup_paper_fixture(
    db_session: Session,
    *,
    symbol: str = "TCS",
    exchange: str = "NSE",
    region: MarketRegion = MarketRegion.INDIA,
    currency: str = "INR",
    calendar_code: str = "NSE_CASH",
    timezone: str = "Asia/Kolkata",
    initial_cash: Decimal = Decimal("100000"),
    enforce_market_hours: bool = False,
) -> tuple[uuid.UUID, uuid.UUID]:
    MarketCalendarService().seed_defaults(db_session)
    FeeScheduleService().seed_defaults(db_session)
    policy = RiskPolicyService().seed_default_policy(db_session)
    policy.enforce_market_hours = enforce_market_hours
    policy.max_position_pct = Decimal("0.50")

    inst = InstrumentService().register_instrument(
        db_session,
        symbol=symbol,
        exchange=exchange,
        region=region,
        asset_class=AssetClass.EQUITY,
        currency=currency,
        tick_size=Decimal("0.05"),
        lot_size=Decimal("1"),
        calendar_code=calendar_code,
        timezone=timezone,
    )
    account = PortfolioAccountingService().create_account(
        db_session,
        name=f"Paper {symbol}",
        base_currency=currency,
        initial_cash=initial_cash,
        reporting_timezone=timezone,
    )
    db_session.flush()
    db_session.commit()
    return account.id, inst.id


def _ingest_bars(
    db_session: Session,
    *,
    instrument_id: uuid.UUID,
    timeframe: str,
    rows: list[tuple[str, str, str, str, str, str]],
) -> list[OhlcvBarModel]:
    inst = InstrumentService().get_instrument(db_session, instrument_id)
    spec = InstrumentService().to_spec(inst)
    csv_lines = ["timestamp,open,high,low,close,volume"]
    for ts, o, h, low, c, v in rows:
        csv_lines.append(f"{ts},{o},{h},{low},{c},{v}")
    batch = CsvMarketDataProvider().parse_csv_text(
        "\n".join(csv_lines),
        spec,
        timeframe=timeframe,
    )
    MarketDataIngestionService().ingest_batch(db_session, instrument_id, batch)
    db_session.flush()
    db_session.commit()
    return list(
        db_session.execute(
            select(OhlcvBarModel)
            .where(
                OhlcvBarModel.instrument_id == instrument_id,
                OhlcvBarModel.timeframe == timeframe,
            )
            .order_by(OhlcvBarModel.bar_timestamp.asc())
        )
        .scalars()
        .all()
    )


def test_session_lifecycle_and_bar_idempotency(db_session: Session) -> None:
    """Sessions enforce lifecycle, pause blocks execution, and bars are idempotent."""
    settings = _paper_settings(PAPER_MAX_INTRADAY_BAR_AGE_MINUTES=120)
    account_id, inst_id = _setup_paper_fixture(db_session)
    bar0 = _ingest_bars(
        db_session,
        instrument_id=inst_id,
        timeframe="15m",
        rows=[
            ("2026-12-22T09:15:00+05:30", "100.00", "102.00", "99.50", "101.00", "1000"),
        ],
    )[0]
    engine = PaperTradingEngine(settings=settings)
    oms = OrderManagementService(settings=settings)

    sess = engine.create_session(
        db_session,
        name="NSE Manual Session",
        account_id=account_id,
        instrument_id=inst_id,
        timeframe="15m",
    )
    assert sess.status == PaperSessionStatus.CREATED.value

    # Cannot process bar while CREATED
    with pytest.raises(ConflictError):
        engine.process_market_bar_event(
            db_session,
            paper_session_id=sess.id,
            bar_id=bar0.id,
            as_of_utc=bar0.bar_timestamp,
        )

    engine.start_session(db_session, sess.id)

    # Submit BUY LIMIT @ 98.50 just after bar 0 closes (eligible_after_ts = bar0.ts)
    sub = oms.submit_order(
        db_session,
        account_id=account_id,
        instrument_id=inst_id,
        idempotency_key=f"p3-lim-{uuid.uuid4()}",
        side=OrderSide.BUY,
        order_type=OrderType.LIMIT,
        quantity=Decimal("10"),
        limit_price=Decimal("98.50"),
        time_in_force=TimeInForce.GTC,
        paper_session_id=sess.id,
        simulate_fill=False,
        as_of_utc=bar0.bar_timestamp,
    )
    # Verify explicit CREATED -> VALIDATED -> PENDING_RISK -> APPROVED -> SUBMITTED -> ACKNOWLEDGED
    _, transitions, _, _ = oms.get_order_details(db_session, sub.order.id)
    assert [t.to_status for t in transitions] == [
        OrderStatus.CREATED.value,
        OrderStatus.VALIDATED.value,
        OrderStatus.PENDING_RISK.value,
        OrderStatus.APPROVED.value,
        OrderStatus.SUBMITTED.value,
        OrderStatus.ACKNOWLEDGED.value,
    ]

    # Bar 0 must NOT execute the order because bar_ts <= eligible_after_ts (no lookahead)
    r0 = engine.process_market_bar_event(
        db_session,
        paper_session_id=sess.id,
        bar_id=bar0.id,
        as_of_utc=bar0.bar_timestamp,
    )
    assert r0.orders_filled == 0
    assert r0.order_outcomes[0]["outcome"] == "DEFERRED_NOT_ELIGIBLE"

    # Next bars arrive chronologically
    bars_next = _ingest_bars(
        db_session,
        instrument_id=inst_id,
        timeframe="15m",
        rows=[
            ("2026-12-22T09:30:00+05:30", "101.00", "103.00", "98.00", "99.00", "1000"),
            ("2026-12-22T09:45:00+05:30", "99.00", "101.00", "97.00", "98.50", "1000"),
        ],
    )
    bar1, bar2 = bars_next[1], bars_next[2]

    # Pause session -> refuses bar processing
    engine.pause_session(db_session, sess.id, reason="Operator check")
    with pytest.raises(ConflictError):
        engine.process_market_bar_event(
            db_session,
            paper_session_id=sess.id,
            bar_id=bar1.id,
            as_of_utc=bar1.bar_timestamp,
        )

    engine.resume_session(db_session, sess.id, reason="Resume check")
    # Bar 1 low is 98.00 <= 98.50 -> fills 10 qty @ 98.50
    r1 = engine.process_market_bar_event(
        db_session,
        paper_session_id=sess.id,
        bar_id=bar1.id,
        as_of_utc=bar1.bar_timestamp,
    )
    assert r1.orders_filled == 1
    db_session.refresh(sub.order)
    assert sub.order.status == OrderStatus.FILLED.value

    # Replaying Bar 1 must be idempotent with zero duplicate fills
    r1_replay = engine.process_market_bar_event(
        db_session,
        paper_session_id=sess.id,
        bar_id=bar1.id,
        as_of_utc=bar1.bar_timestamp,
    )
    assert r1_replay.idempotent_replay is True
    assert r1_replay.status == "IDEMPOTENT_REPLAY"

    # Out-of-order new earlier bar rejected; replaying bar0 stays idempotent
    assert (
        engine.process_market_bar_event(
            db_session,
            paper_session_id=sess.id,
            bar_id=bar0.id,
            as_of_utc=bar2.bar_timestamp,
        ).idempotent_replay
        is True
    )
    earlier_bar = _ingest_bars(
        db_session,
        instrument_id=inst_id,
        timeframe="15m",
        rows=[("2026-12-22T09:00:00+05:30", "100.00", "101.00", "99.00", "100.50", "1000")],
    )[0]
    with pytest.raises(ConflictError):
        engine.process_market_bar_event(
            db_session,
            paper_session_id=sess.id,
            bar_id=earlier_bar.id,
            as_of_utc=bar2.bar_timestamp,
        )

    # Stop session -> refuses new orders
    engine.stop_session(db_session, sess.id, cancel_open_orders=True)
    with pytest.raises(ConflictError):
        oms.submit_order(
            db_session,
            account_id=account_id,
            instrument_id=inst_id,
            idempotency_key=f"stopped-ord-{uuid.uuid4()}",
            side=OrderSide.BUY,
            order_type=OrderType.MARKET,
            quantity=Decimal("1"),
            paper_session_id=sess.id,
            simulate_fill=False,
            as_of_utc=bar2.bar_timestamp,
        )

    rep = ExecutionReconciliationService(settings=settings).reconcile_account(
        db_session, account_id=account_id, as_of_utc=bar1.bar_timestamp
    )
    assert rep.status == "BALANCED"
    assert rep.discrepancy_count == 0


def test_stop_limit_multi_bar_persistence_and_partial_fills(db_session: Session) -> None:
    """STOP_LIMIT remembers trigger across bars and settles partial fills accurately."""
    settings = _paper_settings(
        PAPER_MAX_PARTICIPATION_RATE=Decimal("0.10"),  # max 50 qty per 500 volume bar
        PAPER_SLIPPAGE_BPS=Decimal("0"),
    )
    account_id, inst_id = _setup_paper_fixture(db_session, initial_cash=Decimal("200000"))
    bar0 = _ingest_bars(
        db_session,
        instrument_id=inst_id,
        timeframe="1d",
        rows=[("2026-06-15T15:30:00+05:30", "100.00", "103.00", "99.00", "102.00", "500")],
    )[0]
    engine = PaperTradingEngine(settings=settings)
    oms = OrderManagementService(settings=settings)
    sess = engine.create_session(
        db_session,
        name="StopLimit Partial Test",
        account_id=account_id,
        instrument_id=inst_id,
        timeframe="1d",
    )
    engine.start_session(db_session, sess.id)

    # BUY STOP_LIMIT qty=80, stop=105, limit=104 -> GTC
    sub = oms.submit_order(
        db_session,
        account_id=account_id,
        instrument_id=inst_id,
        idempotency_key=f"p3-sl-{uuid.uuid4()}",
        side=OrderSide.BUY,
        order_type=OrderType.STOP_LIMIT,
        quantity=Decimal("80"),
        stop_price=Decimal("105.00"),
        limit_price=Decimal("104.00"),
        time_in_force=TimeInForce.GTC,
        paper_session_id=sess.id,
        simulate_fill=False,
        as_of_utc=bar0.bar_timestamp,
    )
    assert sub.risk_approved is True

    bars_all = _ingest_bars(
        db_session,
        instrument_id=inst_id,
        timeframe="1d",
        rows=[
            ("2026-06-16T15:30:00+05:30", "106.00", "108.00", "104.50", "107.00", "500"),
            ("2026-06-17T15:30:00+05:30", "103.50", "104.00", "102.00", "103.00", "500"),
            ("2026-06-18T15:30:00+05:30", "103.00", "103.80", "102.50", "103.20", "500"),
        ],
    )
    bar1, bar2, bar3 = bars_all[1], bars_all[2], bars_all[3]

    # Bar 1: gaps up >= stop 105, low 104.50 > limit 104 -> triggers stop, stays RESTING
    r1 = engine.process_market_bar_event(
        db_session,
        paper_session_id=sess.id,
        bar_id=bar1.id,
        as_of_utc=bar1.bar_timestamp,
    )
    assert r1.orders_filled == 0
    db_session.refresh(sub.order)
    assert sub.order.stop_triggered is True
    assert sub.order.status == OrderStatus.ACKNOWLEDGED.value

    # Bar 2: high 104 < stop 105, stop ALREADY triggered -> partial 50 @ open 103.50
    r2 = engine.process_market_bar_event(
        db_session,
        paper_session_id=sess.id,
        bar_id=bar2.id,
        as_of_utc=bar2.bar_timestamp,
    )
    assert r2.orders_filled == 1
    db_session.refresh(sub.order)
    assert sub.order.status == OrderStatus.PARTIALLY_FILLED.value
    assert sub.order.filled_quantity == Decimal("50")
    assert sub.order.reserved_cash_amount > ZERO

    # Bar 3: fills remaining 30 @ open 103.00 -> FILLED, reserved cash released to 0!
    r3 = engine.process_market_bar_event(
        db_session,
        paper_session_id=sess.id,
        bar_id=bar3.id,
        as_of_utc=bar3.bar_timestamp,
    )
    assert r3.orders_filled == 1
    db_session.refresh(sub.order)
    assert sub.order.status == OrderStatus.FILLED.value
    assert sub.order.filled_quantity == Decimal("80")
    assert sub.order.reserved_cash_amount == ZERO

    rep = ExecutionReconciliationService(settings=settings).reconcile_account(
        db_session, account_id=account_id, as_of_utc=bar3.bar_timestamp
    )
    assert rep.status == "BALANCED"
    assert rep.fills_inspected == 2


def test_day_order_expiry_across_exchange_timezones_and_dst(db_session: Session) -> None:
    """DAY order expiry honors exchange timezone, DST (EDT vs EST), and early-close overrides."""
    settings = _paper_settings(PAPER_MAX_INTRADAY_BAR_AGE_MINUTES=120)
    cal_svc = MarketCalendarService()
    cal_svc.seed_defaults(db_session)

    # NSE: submitted 10:00 IST (04:30 UTC) -> expires 15:30 IST (10:00 UTC)
    nse_submit = datetime(2026, 6, 15, 4, 30, tzinfo=UTC)
    nse_expiry = cal_svc.compute_day_order_expiry_utc(
        db_session, "NSE_CASH", submitted_at_utc=nse_submit
    )
    assert nse_expiry == datetime(2026, 6, 15, 10, 0, tzinfo=UTC)

    # NYSE EDT (summer, UTC-4): submitted 14:00 UTC -> expires 16:00 EDT (20:00 UTC)
    nyse_summer = cal_svc.compute_day_order_expiry_utc(
        db_session, "NYSE_CASH", submitted_at_utc=datetime(2026, 7, 15, 14, 0, tzinfo=UTC)
    )
    assert nyse_summer == datetime(2026, 7, 15, 20, 0, tzinfo=UTC)

    # NYSE EST (winter after DST fallback, UTC-5): 15:00 UTC -> expires 16:00 EST (21:00 UTC)
    nyse_winter = cal_svc.compute_day_order_expiry_utc(
        db_session, "NYSE_CASH", submitted_at_utc=datetime(2026, 12, 15, 15, 0, tzinfo=UTC)
    )
    assert nyse_winter == datetime(2026, 12, 15, 21, 0, tzinfo=UTC)

    # Early close override at 13:00 local -> expires at 13:00 local
    cal_svc.upsert_override(
        db_session,
        MarketCalendarOverride(
            calendar_code="NYSE_CASH",
            session_date=date(2026, 7, 2),
            name="Pre-Holiday Early Close",
            override_type="EARLY_CLOSE",
            is_closed=False,
            open_local=time(9, 30),
            close_local=time(13, 0),
        ),
    )
    nyse_early = cal_svc.compute_day_order_expiry_utc(
        db_session, "NYSE_CASH", submitted_at_utc=datetime(2026, 7, 2, 14, 0, tzinfo=UTC)
    )
    assert nyse_early == datetime(2026, 7, 2, 17, 0, tzinfo=UTC)  # 13:00 EDT = 17:00 UTC

    # Session test: resting DAY order on NSE expires once next-day bar arrives >= 10:00 UTC
    account_id, inst_id = _setup_paper_fixture(db_session)
    bar0 = _ingest_bars(
        db_session,
        instrument_id=inst_id,
        timeframe="15m",
        rows=[("2026-06-15T10:00:00+05:30", "100.00", "101.00", "99.00", "100.50", "1000")],
    )[0]
    engine = PaperTradingEngine(settings=settings)
    oms = OrderManagementService(settings=settings)
    sess = engine.create_session(
        db_session, name="DAY Expiry", account_id=account_id, instrument_id=inst_id, timeframe="15m"
    )
    engine.start_session(db_session, sess.id)
    sub = oms.submit_order(
        db_session,
        account_id=account_id,
        instrument_id=inst_id,
        idempotency_key=f"p3-dayexp-{uuid.uuid4()}",
        side=OrderSide.BUY,
        order_type=OrderType.LIMIT,
        quantity=Decimal("5"),
        limit_price=Decimal("97.00"),
        time_in_force=TimeInForce.DAY,
        paper_session_id=sess.id,
        simulate_fill=False,
        as_of_utc=bar0.bar_timestamp,
    )
    assert sub.order.expires_at_utc == nse_expiry

    # Process bar on June 16 (low 94 <= limit 97, BUT order already expired at June 15 15:30 IST!)
    bar1 = _ingest_bars(
        db_session,
        instrument_id=inst_id,
        timeframe="15m",
        rows=[("2026-06-16T09:15:00+05:30", "95.00", "96.00", "94.00", "95.50", "1000")],
    )[1]
    r_next = engine.process_market_bar_event(
        db_session,
        paper_session_id=sess.id,
        bar_id=bar1.id,
        as_of_utc=bar1.bar_timestamp,
    )
    assert r_next.orders_expired == 1
    assert r_next.orders_filled == 0
    db_session.refresh(sub.order)
    assert sub.order.status == OrderStatus.EXPIRED.value
    assert sub.order.reserved_cash_amount == ZERO


def test_stale_future_missing_gap_and_risk_gate_on_resting_orders(db_session: Session) -> None:
    """Stale bars do not fill, future bars fail, gaps warn, unverified calendar blocks."""
    settings = _paper_settings(PAPER_MAX_INTRADAY_BAR_AGE_MINUTES=30)
    account_id, inst_id = _setup_paper_fixture(db_session, enforce_market_hours=False)
    bar0 = _ingest_bars(
        db_session,
        instrument_id=inst_id,
        timeframe="15m",
        rows=[("2026-12-22T09:15:00+05:30", "100.00", "101.00", "99.00", "100.00", "1000")],
    )[0]
    engine = PaperTradingEngine(settings=settings)
    oms = OrderManagementService(settings=settings)
    sess = engine.create_session(
        db_session,
        name="Stale/Gap/Risk",
        account_id=account_id,
        instrument_id=inst_id,
        timeframe="15m",
        gap_policy="ALLOW_GAPS_EXPLICIT",
    )
    engine.start_session(db_session, sess.id)

    sub = oms.submit_order(
        db_session,
        account_id=account_id,
        instrument_id=inst_id,
        idempotency_key=f"p3-riskgate-{uuid.uuid4()}",
        side=OrderSide.BUY,
        order_type=OrderType.LIMIT,
        quantity=Decimal("5"),
        limit_price=Decimal("99.50"),
        time_in_force=TimeInForce.GTC,
        paper_session_id=sess.id,
        simulate_fill=False,
        as_of_utc=bar0.bar_timestamp,
    )
    assert sub.risk_approved is True

    # Stale bar evaluation does NOT fill order and logs BAR_STALE
    r_stale = engine.process_market_bar_event(
        db_session,
        paper_session_id=sess.id,
        bar_id=bar0.id,
        as_of_utc=bar0.bar_timestamp + timedelta(hours=4),
    )
    assert r_stale.status == "STALE_DATA"
    assert r_stale.orders_filled == 0

    # Process bar 0 legitimately -> last_processed_bar_ts = 09:15 IST
    engine.process_market_bar_event(
        db_session,
        paper_session_id=sess.id,
        bar_id=bar0.id,
        as_of_utc=bar0.bar_timestamp,
    )

    # Gap: 09:30 and 09:45 missing -> next bar is 10:00
    bar1 = _ingest_bars(
        db_session,
        instrument_id=inst_id,
        timeframe="15m",
        rows=[("2026-12-22T10:00:00+05:30", "99.50", "100.50", "98.00", "99.00", "1000")],
    )[1]

    # Future bar timestamp evaluation rejected
    with pytest.raises(DomainValidationError, match="(?i)future"):
        engine.process_market_bar_event(
            db_session,
            paper_session_id=sess.id,
            bar_id=bar1.id,
            as_of_utc=bar1.bar_timestamp - timedelta(minutes=10),
        )

    # Enable enforce_market_hours -> unverified SAMPLE_DEFAULT calendar MUST block resting fill!
    policy = RiskPolicyService().get_active_policy(db_session)
    policy.enforce_market_hours = True
    db_session.flush()
    db_session.commit()

    r_blocked = engine.process_market_bar_event(
        db_session,
        paper_session_id=sess.id,
        bar_id=bar1.id,
        as_of_utc=bar1.bar_timestamp,
    )
    assert r_blocked.gap_detected is True
    assert r_blocked.orders_filled == 0
    assert r_blocked.order_outcomes[0]["outcome"] == "RISK_REJECTED_AT_EXECUTION"

    db_session.refresh(sub.order)
    assert sub.order.status == OrderStatus.FAILED.value
    assert sub.order.reserved_cash_amount == ZERO


def test_strategy_session_zero_lookahead_and_next_bar_fill(db_session: Session) -> None:
    """Strategy running in paper session generates signal after bar t close, fills only on t+1."""
    settings = _paper_settings(PAPER_MAX_BAR_AGE_HOURS=240, PAPER_SLIPPAGE_BPS=Decimal("0"))
    account_id, inst_id = _setup_paper_fixture(db_session, initial_cash=Decimal("100000"))
    engine = PaperTradingEngine(settings=settings)
    sess = engine.create_session(
        db_session,
        name="SMA Auto Paper",
        account_id=account_id,
        instrument_id=inst_id,
        strategy_id="sma_crossover",
        strategy_params={"fast_period": 2, "slow_period": 4, "allocation_pct": "0.20"},
        timeframe="1d",
    )
    engine.start_session(db_session, sess.id)

    # Ingest first 5 bars chronologically so bar[4] risk check never sees bar[5] in DB!
    bars = _ingest_bars(
        db_session,
        instrument_id=inst_id,
        timeframe="1d",
        rows=[
            ("2026-06-08T15:30:00+05:30", "105", "106", "104", "105", "5000"),
            ("2026-06-09T15:30:00+05:30", "104", "105", "101", "102", "5000"),
            ("2026-06-10T15:30:00+05:30", "101", "102", "99", "100", "5000"),
            ("2026-06-11T15:30:00+05:30", "100", "101", "98", "99", "5000"),
            # Fast SMA crosses above slow -> signal BUY
            ("2026-06-12T15:30:00+05:30", "101", "112", "100", "110", "5000"),
        ],
    )
    for b in bars:
        res = engine.process_market_bar_event(
            db_session, paper_session_id=sess.id, bar_id=b.id, as_of_utc=b.bar_timestamp
        )
        # Never fills on the same bar that produced the signal!
        assert res.orders_filled == 0

    orders_mid = list(
        db_session.execute(select(OrderModel).where(OrderModel.paper_session_id == sess.id))
        .scalars()
        .all()
    )
    assert len(orders_mid) == 1
    assert orders_mid[0].status == OrderStatus.ACKNOWLEDGED.value
    assert orders_mid[0].eligible_after_ts == bars[4].bar_timestamp

    # Now bar 5 arrives and fills the resting signal order at Bar 5 open (111)
    bar5 = _ingest_bars(
        db_session,
        instrument_id=inst_id,
        timeframe="1d",
        rows=[("2026-06-15T15:30:00+05:30", "111", "114", "110", "113", "5000")],
    )[5]
    res_final = engine.process_market_bar_event(
        db_session, paper_session_id=sess.id, bar_id=bar5.id, as_of_utc=bar5.bar_timestamp
    )
    assert res_final.orders_filled == 1
    db_session.refresh(orders_mid[0])
    assert orders_mid[0].status == OrderStatus.FILLED.value
    fill = db_session.execute(
        select(OrderFillModel).where(OrderFillModel.order_id == orders_mid[0].id)
    ).scalar_one()
    assert fill.fill_price == Decimal("111")


def test_reconciliation_detects_discrepancies_and_recovery_repairs_safely(
    db_session: Session,
) -> None:
    """Reconciliation spots ledger/fill/stuck/overdue anomalies; recovery restores safe states."""
    settings = _paper_settings(PAPER_MAX_INTRADAY_BAR_AGE_MINUTES=120)
    account_id, inst_id = _setup_paper_fixture(db_session)
    bars = _ingest_bars(
        db_session,
        instrument_id=inst_id,
        timeframe="1d",
        rows=[("2026-06-15T15:30:00+05:30", "100", "102", "99", "101", "1000")],
    )
    oms = OrderManagementService(settings=settings)
    portfolio = PortfolioAccountingService()
    rec = ExecutionReconciliationService(settings=settings)

    # 1. Simulate interrupted PRE_RISK order stuck in PENDING_RISK
    stuck_pre = OrderModel(
        account_id=account_id,
        instrument_id=inst_id,
        idempotency_key=f"stuck-pre-{uuid.uuid4()}",
        client_order_id=f"CLI-{uuid.uuid4().hex[:12]}",
        request_hash="a" * 64,
        environment="PAPER",
        strategy_id="manual-paper",
        side=OrderSide.BUY.value,
        order_type=OrderType.LIMIT.value,
        time_in_force=TimeInForce.DAY.value,
        quantity=Decimal("2"),
        filled_quantity=ZERO,
        limit_price=Decimal("100"),
        status=OrderStatus.PENDING_RISK.value,
        reserved_cash_amount=ZERO,
        expires_at_utc=datetime(2026, 6, 15, 10, 0, tzinfo=UTC),
    )
    db_session.add(stuck_pre)
    db_session.flush()
    db_session.commit()
    OrderStateMachine.record_initial(db_session, stuck_pre, occurred_at=bars[0].bar_timestamp)

    # 2. Simulate interrupted CANCEL_REQUESTED order with cash reserved
    stuck_cancel = OrderModel(
        account_id=account_id,
        instrument_id=inst_id,
        idempotency_key=f"stuck-can-{uuid.uuid4()}",
        client_order_id=f"CLI-{uuid.uuid4().hex[:12]}",
        request_hash="b" * 64,
        environment="PAPER",
        strategy_id="manual-paper",
        side=OrderSide.BUY.value,
        order_type=OrderType.LIMIT.value,
        time_in_force=TimeInForce.GTC.value,
        quantity=Decimal("3"),
        filled_quantity=ZERO,
        limit_price=Decimal("100"),
        status=OrderStatus.ACKNOWLEDGED.value,
        reserved_cash_amount=ZERO,
    )
    db_session.add(stuck_cancel)
    db_session.flush()
    db_session.commit()
    OrderStateMachine.record_initial(db_session, stuck_cancel, occurred_at=bars[0].bar_timestamp)
    res_amt = portfolio.reserve_cash(db_session, account_id, stuck_cancel.id, Decimal("300"))
    stuck_cancel.reserved_cash_amount = res_amt
    OrderStateMachine.transition(
        db_session, stuck_cancel, OrderStatus.CANCEL_REQUESTED, reason="Crash mid-cancel"
    )

    # 3. Overdue DAY order
    sub_day = oms.submit_order(
        db_session,
        account_id=account_id,
        instrument_id=inst_id,
        idempotency_key=f"overdue-day-{uuid.uuid4()}",
        side=OrderSide.BUY,
        order_type=OrderType.LIMIT,
        quantity=Decimal("4"),
        limit_price=Decimal("99.00"),
        time_in_force=TimeInForce.DAY,
        simulate_fill=False,
        as_of_utc=bars[0].bar_timestamp,
    )

    # Audit before recovery -> DISCREPANCIES_FOUND
    later_utc = datetime(2026, 6, 16, 12, 0, tzinfo=UTC)
    report_before = rec.reconcile_account(db_session, account_id=account_id, as_of_utc=later_utc)
    assert report_before.status == "DISCREPANCIES_FOUND"
    codes = {d["code"] for d in report_before.discrepancies}
    assert "STUCK_INTERMEDIATE_ORDER" in codes
    assert "OVERDUE_DAY_ORDER" in codes

    # Run restart recovery -> recovers all three cleanly with balanced ledger
    report_after = rec.recover_interrupted_state(
        db_session, account_id=account_id, as_of_utc=later_utc
    )
    assert report_after.status == "RECOVERED"
    assert report_after.discrepancy_count == 0
    assert report_after.reserved_cash == ZERO

    db_session.refresh(stuck_pre)
    db_session.refresh(stuck_cancel)
    db_session.refresh(sub_day.order)
    assert stuck_pre.status == OrderStatus.FAILED.value
    assert stuck_cancel.status == OrderStatus.CANCELLED.value
    assert sub_day.order.status == OrderStatus.EXPIRED.value

    trial = portfolio.verify_trial_balance(db_session, account_id)
    assert trial.is_balanced is True

    # Safety assertions: PaperSessionEventModel is immutable & LIVE_TRADING_ENABLED raises
    evts = db_session.execute(select(PaperSessionEventModel)).scalars().all()
    assert len(evts) == 0
    live_settings = Settings(_env_file=None, TRADING_MODE="paper")
    object.__setattr__(live_settings, "LIVE_TRADING_ENABLED", True)
    with pytest.raises(LiveTradingDisabledError):
        PaperTradingEngine(settings=live_settings).create_session(
            db_session, name="Blocked Live", account_id=account_id, instrument_id=inst_id
        )


def test_gap_policy_fail_closed_weekends_unknown_calendar_and_explicit_mode(
    db_session: Session,
) -> None:
    """Missing bars fail closed under REJECT_INCOMPLETE; weekends/holidays pass."""
    settings = _paper_settings(PAPER_MAX_INTRADAY_BAR_AGE_MINUTES=120, PAPER_MAX_BAR_AGE_HOURS=240)
    account_id, inst_id = _setup_paper_fixture(db_session, initial_cash=Decimal("100000"))
    engine = PaperTradingEngine(settings=settings)
    oms = OrderManagementService(settings=settings)

    # 1. Default session uses REJECT_INCOMPLETE
    sess = engine.create_session(
        db_session,
        name="FailClosed Gap Session",
        account_id=account_id,
        instrument_id=inst_id,
        strategy_id="sma_crossover",
        strategy_params={"fast_period": 2, "slow_period": 3, "allocation_pct": "0.20"},
        timeframe="15m",
    )
    assert sess.gap_policy == "REJECT_INCOMPLETE"
    engine.start_session(db_session, sess.id)

    b_open = _ingest_bars(
        db_session,
        instrument_id=inst_id,
        timeframe="15m",
        rows=[("2026-06-12T09:15:00+05:30", "100", "101", "99", "100", "1000")],
    )[0]
    engine.process_market_bar_event(
        db_session, paper_session_id=sess.id, bar_id=b_open.id, as_of_utc=b_open.bar_timestamp
    )

    sub_resting = oms.submit_order(
        db_session,
        account_id=account_id,
        instrument_id=inst_id,
        idempotency_key=f"gap-preserve-{uuid.uuid4()}",
        side=OrderSide.BUY,
        order_type=OrderType.LIMIT,
        quantity=Decimal("5"),
        limit_price=Decimal("98.00"),
        time_in_force=TimeInForce.GTC,
        paper_session_id=sess.id,
        simulate_fill=False,
        as_of_utc=b_open.bar_timestamp,
    )

    # Bar at 10:00 leaves 09:30 & 09:45 missing -> MUST fail closed (GAP_BLOCKED)
    b_skip = _ingest_bars(
        db_session,
        instrument_id=inst_id,
        timeframe="15m",
        rows=[("2026-06-12T10:00:00+05:30", "97.00", "98.00", "96.00", "97.50", "1000")],
    )[-1]
    res_block = engine.process_market_bar_event(
        db_session, paper_session_id=sess.id, bar_id=b_skip.id, as_of_utc=b_skip.bar_timestamp
    )
    assert res_block.status == "GAP_BLOCKED"
    assert res_block.gap_detected is True
    assert res_block.gap_policy == "REJECT_INCOMPLETE"
    assert res_block.execution_decision == "BLOCKED"
    assert res_block.orders_filled == 0
    assert res_block.strategy_orders_submitted == 0
    assert res_block.order_outcomes[0]["outcome"] == "DEFERRED_GAP_BLOCKED"

    # Pending order safely preserved, session clock not corrupted
    db_session.refresh(sub_resting.order)
    db_session.refresh(sess)
    assert sub_resting.order.status == OrderStatus.ACKNOWLEDGED.value
    assert sess.last_processed_bar_ts is not None
    gap_events = [
        e
        for e in engine.list_session_events(db_session, sess.id)
        if e.event_type == "BAR_GAP_BLOCKED"
    ]
    assert len(gap_events) == 1
    assert gap_events[0].details_json["execution_decision"] == "BLOCKED"
    assert gap_events[0].details_json["gap_policy"] == "REJECT_INCOMPLETE"

    # 2. Normal weekend + exchange holiday closures are NOT treated as gaps under REJECT_INCOMPLETE
    MarketCalendarService().upsert_override(
        db_session,
        MarketCalendarOverride(
            calendar_code="NSE_CASH",
            session_date=date(2026, 6, 15),  # Monday holiday
            name="Test NSE Closure",
            override_type="HOLIDAY",
            is_closed=True,
        ),
    )
    sess_daily = engine.create_session(
        db_session,
        name="Weekend Holiday Safe Session",
        account_id=account_id,
        instrument_id=inst_id,
        timeframe="1d",
        gap_policy="REJECT_INCOMPLETE",
    )
    engine.start_session(db_session, sess_daily.id)
    daily_bars = _ingest_bars(
        db_session,
        instrument_id=inst_id,
        timeframe="1d",
        rows=[
            ("2026-06-12T15:30:00+05:30", "100", "101", "99", "100", "1000"),  # Friday
            # Sat 13, Sun 14 (weekend) + Mon 15 (holiday) skipped cleanly -> Tue 16 arrives!
            ("2026-06-16T15:30:00+05:30", "100", "102", "99", "101", "1000"),  # Tuesday
        ],
    )
    r_fri = engine.process_market_bar_event(
        db_session,
        paper_session_id=sess_daily.id,
        bar_id=daily_bars[0].id,
        as_of_utc=daily_bars[0].bar_timestamp,
    )
    r_tue = engine.process_market_bar_event(
        db_session,
        paper_session_id=sess_daily.id,
        bar_id=daily_bars[1].id,
        as_of_utc=daily_bars[1].bar_timestamp,
    )
    assert r_fri.status == "PROCESSED"
    assert r_tue.status == "PROCESSED"
    assert r_tue.gap_detected is False

    # 3. Unknown calendar year (2027, outside 2026 declared coverage) MUST fail closed!
    bar_2027 = _ingest_bars(
        db_session,
        instrument_id=inst_id,
        timeframe="1d",
        rows=[("2027-01-04T15:30:00+05:30", "101", "103", "100", "102", "1000")],
    )[-1]
    r_2027 = engine.process_market_bar_event(
        db_session,
        paper_session_id=sess_daily.id,
        bar_id=bar_2027.id,
        as_of_utc=bar_2027.bar_timestamp,
    )
    assert r_2027.status == "GAP_BLOCKED"
    assert r_2027.gap_detected is True

    # 4. Explicit ALLOW_GAPS_EXPLICIT session permits execution with recorded evidence
    sess_explicit = engine.create_session(
        db_session,
        name="Explicit Gap Allowed Session",
        account_id=account_id,
        instrument_id=inst_id,
        timeframe="15m",
        gap_policy="ALLOW_GAPS_EXPLICIT",
    )
    engine.start_session(db_session, sess_explicit.id)
    engine.process_market_bar_event(
        db_session,
        paper_session_id=sess_explicit.id,
        bar_id=b_skip.id,
        as_of_utc=b_skip.bar_timestamp,
    )
    sub_exp = oms.submit_order(
        db_session,
        account_id=account_id,
        instrument_id=inst_id,
        idempotency_key=f"gap-allow-{uuid.uuid4()}",
        side=OrderSide.BUY,
        order_type=OrderType.LIMIT,
        quantity=Decimal("5"),
        limit_price=Decimal("98.00"),
        time_in_force=TimeInForce.GTC,
        paper_session_id=sess_explicit.id,
        simulate_fill=False,
        as_of_utc=b_skip.bar_timestamp,
    )
    assert sub_exp.risk_approved is True
    b_skip2 = _ingest_bars(
        db_session,
        instrument_id=inst_id,
        timeframe="15m",
        rows=[("2026-06-12T11:00:00+05:30", "100", "101", "96", "97", "1000")],
    )[-1]
    r_allow = engine.process_market_bar_event(
        db_session,
        paper_session_id=sess_explicit.id,
        bar_id=b_skip2.id,
        as_of_utc=b_skip2.bar_timestamp,
    )
    assert r_allow.status == "PROCESSED"
    assert r_allow.gap_detected is True
    assert r_allow.gap_policy == "ALLOW_GAPS_EXPLICIT"
    assert r_allow.execution_decision == "ALLOWED_EXPLICIT_GAP"
    assert r_allow.orders_filled == 1
    db_session.refresh(sub_exp.order)
    assert sub_exp.order.status == OrderStatus.FILLED.value


def test_day_expiry_exact_boundary_microseconds_and_partial_fill_reserve_release(
    db_session: Session,
) -> None:
    """Verify strict [submitted, expires_at_utc) boundary and partial-fill cash release."""
    settings = _paper_settings(
        PAPER_MAX_INTRADAY_BAR_AGE_MINUTES=120,
        PAPER_MAX_PARTICIPATION_RATE=Decimal("0.10"),  # max 4 qty on vol=40
        PAPER_SLIPPAGE_BPS=Decimal("0"),
    )
    account_id, inst_id = _setup_paper_fixture(db_session, initial_cash=Decimal("100000"))
    engine = PaperTradingEngine(settings=settings)
    oms = OrderManagementService(settings=settings)
    portfolio = PortfolioAccountingService()
    rec = ExecutionReconciliationService(settings=settings)

    t0 = datetime(2026, 6, 15, 4, 30, tzinfo=UTC)  # 10:00 IST -> expires 15:30 IST = 10:00:00Z
    bar_init = _ingest_bars(
        db_session,
        instrument_id=inst_id,
        timeframe="15m",
        rows=[("2026-06-15T10:00:00+05:30", "100.00", "101.00", "99.00", "100.00", "1000")],
    )[0]
    sess = engine.create_session(
        db_session,
        name="Boundary Expiry",
        account_id=account_id,
        instrument_id=inst_id,
        timeframe="15m",
        gap_policy="ALLOW_GAPS_EXPLICIT",
    )
    engine.start_session(db_session, sess.id)
    engine.process_market_bar_event(
        db_session, paper_session_id=sess.id, bar_id=bar_init.id, as_of_utc=bar_init.bar_timestamp
    )

    sub = oms.submit_order(
        db_session,
        account_id=account_id,
        instrument_id=inst_id,
        idempotency_key=f"day-boundary-{uuid.uuid4()}",
        side=OrderSide.BUY,
        order_type=OrderType.LIMIT,
        quantity=Decimal("10"),
        limit_price=Decimal("98.00"),
        time_in_force=TimeInForce.DAY,
        paper_session_id=sess.id,
        simulate_fill=False,
        as_of_utc=t0,
    )
    exp_utc = sub.order.expires_at_utc
    assert exp_utc == datetime(2026, 6, 15, 10, 0, tzinfo=UTC)

    # 1. One microsecond BEFORE expiry: bar executes partial fill (qty=4 on vol=40)!
    one_us_before = exp_utc - timedelta(microseconds=1)
    bar_before = _ingest_bars(
        db_session,
        instrument_id=inst_id,
        timeframe="15m",
        rows=[(one_us_before.isoformat(), "98.00", "99.00", "97.00", "98.00", "40")],
    )[-1]
    res_before = engine.process_market_bar_event(
        db_session, paper_session_id=sess.id, bar_id=bar_before.id, as_of_utc=one_us_before
    )
    assert res_before.orders_filled == 1
    db_session.refresh(sub.order)
    assert sub.order.status == OrderStatus.PARTIALLY_FILLED.value
    assert sub.order.filled_quantity == Decimal("4")
    remaining_reserve_after_partial = sub.order.reserved_cash_amount
    assert remaining_reserve_after_partial > ZERO

    # Reconciliation 1us before expiry sees NO overdue DAY order and BALANCED cash/reserves!
    rep_before = rec.reconcile_account(db_session, account_id=account_id, as_of_utc=one_us_before)
    assert rep_before.status == "BALANCED"

    # Reconciliation at exact equality (expires_at_utc) detects OVERDUE_DAY_ORDER!
    rep_at_eq = rec.reconcile_account(db_session, account_id=account_id, as_of_utc=exp_utc)
    assert any(d["code"] == "OVERDUE_DAY_ORDER" for d in rep_at_eq.discrepancies)

    # 2. Exact equality in bar execution expires without fill and releases remaining reserve
    bar_eq = _ingest_bars(
        db_session,
        instrument_id=inst_id,
        timeframe="15m",
        rows=[(exp_utc.isoformat(), "97.00", "98.00", "96.00", "97.00", "1000")],
    )[-1]
    res_eq = engine.process_market_bar_event(
        db_session, paper_session_id=sess.id, bar_id=bar_eq.id, as_of_utc=exp_utc
    )
    assert res_eq.orders_expired == 1
    assert res_eq.orders_filled == 0
    db_session.refresh(sub.order)
    assert sub.order.status == OrderStatus.EXPIRED.value
    assert sub.order.filled_quantity == Decimal("4")
    assert sub.order.reserved_cash_amount == ZERO
    snap = portfolio.get_account_snapshot(db_session, account_id)
    assert snap.reserved_cash == ZERO
    assert snap.positions[0].quantity == Decimal("4")
    assert (
        rec.reconcile_account(
            db_session, account_id=account_id, as_of_utc=exp_utc + timedelta(microseconds=1)
        ).status
        == "BALANCED"
    )


def test_corporate_action_aware_reconciliation_splits_dividends_and_anomalies(
    db_session: Session,
) -> None:
    """Reconciliation tracks fills + chronological splits/dividends and flags anomalies."""
    settings = _paper_settings(PAPER_MAX_BAR_AGE_HOURS=240, PAPER_SLIPPAGE_BPS=Decimal("0"))
    account_id, inst_id = _setup_paper_fixture(db_session, initial_cash=Decimal("100000"))
    portfolio = PortfolioAccountingService()
    oms = OrderManagementService(settings=settings)
    rec = ExecutionReconciliationService(settings=settings)
    _ingest_bars(
        db_session,
        instrument_id=inst_id,
        timeframe="1d",
        rows=[("2026-06-15T15:30:00+05:30", "100", "105", "95", "100", "50000")],
    )

    # Fill 1 (t1): BUY 10 @ 100
    t1 = datetime(2026, 6, 15, 10, 0, tzinfo=UTC)
    oms.submit_order(
        db_session,
        account_id=account_id,
        instrument_id=inst_id,
        idempotency_key=f"ca-buy1-{uuid.uuid4()}",
        side=OrderSide.BUY,
        order_type=OrderType.MARKET,
        quantity=Decimal("10"),
        simulate_fill=True,
        as_of_utc=t1,
    )

    # Corporate Action 1 (t2): 2:1 SPLIT -> 10->20 shares, avg 100->50 (cost 1000 invariant)
    t2 = datetime(2026, 6, 20, 4, 0, tzinfo=UTC)
    ca_split1 = portfolio.apply_corporate_action(
        db_session,
        account_id=account_id,
        instrument_id=inst_id,
        action_type="SPLIT",
        ex_date=date(2026, 6, 20),
        effective_at=t2,
        ratio=Decimal("2"),
        rounding_mode="ROUND_DOWN",
        idempotency_key=f"ca-split1-{uuid.uuid4()}",
        source="manual_nse_corporate_action_csv",
        note="2:1 split",
    )
    assert ca_split1.verification_status == "UNVERIFIED_MANUAL"
    assert ca_split1.is_manual_override is True
    assert ca_split1.post_action_quantity == Decimal("20")

    # Fill 2 (t3, AFTER first split): BUY 5 @ 55 (new bar at 55) -> 25 shares, book cost 1275
    _ingest_bars(
        db_session,
        instrument_id=inst_id,
        timeframe="1d",
        rows=[("2026-06-22T15:30:00+05:30", "55", "56", "54", "55", "50000")],
    )
    t3 = datetime(2026, 6, 22, 10, 0, tzinfo=UTC)
    oms.submit_order(
        db_session,
        account_id=account_id,
        instrument_id=inst_id,
        idempotency_key=f"ca-buy2-{uuid.uuid4()}",
        side=OrderSide.BUY,
        order_type=OrderType.MARKET,
        quantity=Decimal("5"),
        simulate_fill=True,
        as_of_utc=t3,
    )

    # Corporate Action 2 (t4): Cash DIVIDEND @ 2.50/share on 25 shares -> INCOME:DIVIDEND
    t4 = datetime(2026, 6, 25, 4, 0, tzinfo=UTC)
    ca_div = portfolio.apply_corporate_action(
        db_session,
        account_id=account_id,
        instrument_id=inst_id,
        action_type="DIVIDEND",
        ex_date=date(2026, 6, 25),
        effective_at=t4,
        ratio=Decimal("2.50"),
        idempotency_key=f"ca-div-{uuid.uuid4()}",
        source="manual_dividend_notice",
    )
    assert ca_div.applied_cash_amount == Decimal("62.50")

    # Corporate Action 3 (t5): Fractional 3:2 SPLIT (25*1.5=37.5 -> ROUND_DOWN -> 37 shares)
    t5 = datetime(2026, 6, 28, 4, 0, tzinfo=UTC)
    ca_split2 = portfolio.apply_corporate_action(
        db_session,
        account_id=account_id,
        instrument_id=inst_id,
        action_type="SPLIT",
        ex_date=date(2026, 6, 28),
        effective_at=t5,
        ratio=Decimal("1.5"),
        rounding_mode="ROUND_DOWN",
        idempotency_key=f"ca-split2-{uuid.uuid4()}",
        source="manual_bonus_issue",
    )
    assert ca_split2.post_action_quantity == Decimal("37")

    rep_ok = rec.reconcile_account(db_session, account_id=account_id, as_of_utc=t5)
    assert rep_ok.status == "BALANCED"
    assert rep_ok.discrepancy_count == 0

    # Inject unapplied/missing corporate action record -> MUST flag UNAPPLIED_CORPORATE_ACTION
    missing_ca = PortfolioCorporateActionModel(
        account_id=account_id,
        instrument_id=inst_id,
        idempotency_key=f"ca-unapplied-{uuid.uuid4()}",
        action_type="SPLIT",
        ex_date=date(2026, 7, 1),
        effective_at=datetime(2026, 7, 1, 4, 0, tzinfo=UTC),
        ratio=Decimal("2"),
        rounding_mode="ROUND_DOWN",
        pre_action_quantity=Decimal("37"),
        post_action_quantity=Decimal("74"),
        applied_cash_amount=ZERO,
        applied_to_position=False,
        source="manual_pending_split",
        note="",
        is_manual_override=True,
        verification_status="UNVERIFIED_MANUAL",
    )
    db_session.add(missing_ca)
    db_session.flush()
    db_session.commit()

    rep_bad = rec.reconcile_account(
        db_session, account_id=account_id, as_of_utc=datetime(2026, 7, 2, 0, 0, tzinfo=UTC)
    )
    assert rep_bad.status == "DISCREPANCIES_FOUND"
    assert any(d["code"] == "UNAPPLIED_CORPORATE_ACTION" for d in rep_bad.discrepancies)


def test_database_level_audit_immutability_in_sqlite(db_session: Session) -> None:
    """Direct SQL UPDATE and DELETE on immutable audit tables fail at SQLite DB level."""
    account_id, inst_id = _setup_paper_fixture(db_session)
    engine = PaperTradingEngine(settings=_paper_settings())
    sess = engine.create_session(
        db_session, name="Immutability Check", account_id=account_id, instrument_id=inst_id
    )
    ExecutionReconciliationService(settings=_paper_settings()).reconcile_account(
        db_session, account_id=account_id
    )
    db_session.add(
        AuditEventModel(
            request_id="req-imm",
            event_type="TEST_EVT",
            entity_type="paper_session",
            entity_id=str(sess.id),
            actor="test",
            payload={},
        )
    )
    db_session.flush()
    db_session.commit()

    for tbl, stmt in [
        ("paper_session_events", "UPDATE paper_session_events SET summary = 'TAMPERED'"),
        ("paper_session_events", "DELETE FROM paper_session_events"),
        (
            "execution_reconciliation_runs",
            "UPDATE execution_reconciliation_runs SET status = 'FAILED'",
        ),
        ("execution_reconciliation_runs", "DELETE FROM execution_reconciliation_runs"),
        ("audit_events", "UPDATE audit_events SET actor = 'attacker'"),
        ("audit_events", "DELETE FROM audit_events"),
    ]:
        with pytest.raises(IntegrityError, match=tbl):
            db_session.execute(text(stmt))
        db_session.rollback()


def test_intraday_position_valuation_and_out_of_order_corporate_action_guard(
    db_session: Session,
) -> None:
    """Snapshot valuation must mark open positions to latest intraday bar & block backdated CAs."""
    account_id, inst_id = _setup_paper_fixture(db_session)
    settings = _paper_settings(PAPER_MAX_INTRADAY_BAR_AGE_MINUTES=120)
    oms = OrderManagementService(settings=settings)
    portfolio = PortfolioAccountingService(MarketDataIngestionService(InstrumentService()))

    # 1. Ingest strictly 15m intraday bars (no 1d bars present)
    t1 = datetime(2026, 6, 12, 4, 0, tzinfo=UTC)  # 09:30 IST
    t2 = datetime(2026, 6, 12, 4, 15, tzinfo=UTC)  # 09:45 IST
    _ingest_bars(
        db_session,
        instrument_id=inst_id,
        timeframe="15m",
        rows=[("2026-06-12T09:30:00+05:30", "100", "101", "99", "100", "50000")],
    )
    oms.submit_order(
        db_session,
        account_id=account_id,
        instrument_id=inst_id,
        idempotency_key=f"intra-val-{uuid.uuid4()}",
        side=OrderSide.BUY,
        order_type=OrderType.MARKET,
        quantity=Decimal("10"),
        reference_timeframe="15m",
        simulate_fill=True,
        as_of_utc=t1,
    )
    _ingest_bars(
        db_session,
        instrument_id=inst_id,
        timeframe="15m",
        rows=[("2026-06-12T09:45:00+05:30", "101", "106", "100", "105", "50000")],
    )

    snap = portfolio.get_account_snapshot(db_session, account_id)
    assert snap.positions[0].latest_close == Decimal("105.00")
    assert snap.positions[0].market_value == Decimal("1050.00")
    assert snap.unrealized_pnl is not None and snap.equity_value is not None

    # 2. Attempting to backdate a corporate action prior to settled fill t1 must fail closed
    with pytest.raises(ConflictError) as exc_info:
        portfolio.apply_corporate_action(
            db_session,
            account_id=account_id,
            instrument_id=inst_id,
            action_type="SPLIT",
            ex_date=date(2026, 6, 11),
            effective_at=t1 - timedelta(hours=1),
            ratio=Decimal("2"),
            idempotency_key=f"ca-backdate-{uuid.uuid4()}",
            source="manual_backdated",
        )
    assert exc_info.value.code == "OUT_OF_ORDER_CORPORATE_ACTION"

    # Non-backdated corporate action after t1 (using t2) succeeds cleanly
    ca_ok = portfolio.apply_corporate_action(
        db_session,
        account_id=account_id,
        instrument_id=inst_id,
        action_type="SPLIT",
        ex_date=date(2026, 6, 12),
        effective_at=t2,
        ratio=Decimal("2"),
        idempotency_key=f"ca-forward-{uuid.uuid4()}",
        source="manual_valid",
    )
    assert ca_ok.post_action_quantity == Decimal("20")
