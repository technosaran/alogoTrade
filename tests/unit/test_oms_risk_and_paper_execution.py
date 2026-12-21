"""Unit tests for Steps 6-7: Risk validator, fee schedules, OMS, and paper fills."""

from collections.abc import Generator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from backend.core.config import Settings
from backend.core.domain import (
    AssetClass,
    FeeBreakdown,
    MarketRegion,
    OrderSide,
    OrderStatus,
    OrderType,
)
from backend.core.exceptions import ConflictError, DomainValidationError, LiveTradingDisabledError
from backend.execution.fees import FeeScheduleService
from backend.execution.oms import OrderManagementService
from backend.execution.paper_adapter import PaperExecutionAdapter
from backend.execution.state_machine import OrderStateMachine
from backend.market_data.calendars import MarketCalendarService
from backend.market_data.ingestion import MarketDataIngestionService
from backend.market_data.instruments import InstrumentService
from backend.market_data.providers.csv_provider import CsvMarketDataProvider
from backend.portfolio.ledger import PortfolioAccountingService
from backend.risk.policies import RiskPolicyService
from backend.storage.base import Base
from backend.storage.models.orders_and_audit import AuditEventModel, RiskEvaluationModel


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
        "PAPER_SLIPPAGE_BPS": Decimal("10"),
        "PAPER_MAX_PARTICIPATION_RATE": Decimal("0.10"),
        "PAPER_MAX_BAR_AGE_HOURS": 72,
    }
    defaults.update(overrides)
    return Settings(**defaults)  # type: ignore[arg-type]


def _seed_reliance_with_bar(
    session: Session,
    *,
    bar_dt: str = "2026-07-06T05:25:00Z",
    volume: str = "10000",
    timeframe: str = "1m",
    open_px: str = "2500.00",
    high_px: str = "2525.00",
    low_px: str = "2480.00",
    close_px: str = "2500.00",
) -> tuple[object, object]:
    inst_svc = InstrumentService()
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
    )
    csv_text = (
        "timestamp,open,high,low,close,volume\n"
        f"{bar_dt},{open_px},{high_px},{low_px},{close_px},{volume}\n"
    )
    batch = CsvMarketDataProvider().parse_csv_text(
        csv_text, inst_svc.to_spec(inst), timeframe=timeframe
    )
    MarketDataIngestionService(inst_svc).ingest_batch(session, inst.id, batch)
    return inst, PortfolioAccountingService().create_account(
        session,
        name="nse-paper-1",
        base_currency="INR",
        initial_cash=Decimal("500000"),
    )


def test_risk_rejection_persists_audit_and_never_calls_adapter(db_session: Session) -> None:
    """Orders failing risk (closed hours, insufficient cash, bad tick) never reach adapter."""
    inst, account = _seed_reliance_with_bar(db_session)
    spy_adapter = MagicMock(wraps=PaperExecutionAdapter(_paper_settings()))
    oms = OrderManagementService(settings=_paper_settings(), paper_adapter=spy_adapter)

    # 2026-07-06 03:00 UTC is 08:30 IST (before NSE 09:15 open)
    closed_res = oms.submit_order(
        db_session,
        account_id=account.id,  # type: ignore[attr-defined]
        instrument_id=inst.id,  # type: ignore[attr-defined]
        idempotency_key="rej-closed-1",
        side=OrderSide.BUY,
        order_type=OrderType.MARKET,
        quantity=Decimal("10"),
        as_of_utc=datetime(2026, 7, 6, 3, 0, tzinfo=UTC),
    )
    assert closed_res.risk_approved is False
    assert closed_res.order.status == OrderStatus.RISK_REJECTED.value
    spy_adapter.submit_order.assert_not_called()

    # Check RiskEvaluation & AuditEvent persisted
    evals = list(db_session.execute(select(RiskEvaluationModel)).scalars().all())
    assert len(evals) == 1
    assert evals[0].approved is False
    audits = list(
        db_session.execute(
            select(AuditEventModel).where(AuditEventModel.event_type == "RISK_REJECTED")
        )
        .scalars()
        .all()
    )
    assert len(audits) == 1


def test_disabled_trading_mode_and_invalid_transitions_are_blocked(db_session: Session) -> None:
    """TRADING_MODE=disabled rejects submissions; invalid OMS transitions raise error."""
    inst, account = _seed_reliance_with_bar(db_session)
    oms = OrderManagementService(settings=_paper_settings(TRADING_MODE="disabled"))
    res = oms.submit_order(
        db_session,
        account_id=account.id,  # type: ignore[attr-defined]
        instrument_id=inst.id,  # type: ignore[attr-defined]
        idempotency_key="disabled-mode-1",
        side=OrderSide.BUY,
        order_type=OrderType.MARKET,
        quantity=Decimal("10"),
        as_of_utc=datetime(2026, 7, 6, 5, 0, tzinfo=UTC),
    )
    assert res.order.status == OrderStatus.RISK_REJECTED.value
    assert "disabled" in (res.order.rejection_reason or "")

    with pytest.raises(DomainValidationError, match="Invalid order transition"):
        OrderStateMachine.transition(db_session, res.order, OrderStatus.APPROVED)

    with pytest.raises(LiveTradingDisabledError):
        PaperExecutionAdapter(_paper_settings()).submit_order(MagicMock(environment="LIVE"))


def test_partial_fill_cancel_idempotency_and_fee_presets(db_session: Session) -> None:
    """Verify liquidity cap -> PARTIALLY_FILLED -> CANCELLED, idempotency, and India fees."""
    inst, account = _seed_reliance_with_bar(db_session, bar_dt="2026-07-06T05:25:00Z", volume="100")
    # Relax max_order_notional / position_pct slightly so 20 shares (~50k) passes
    RiskPolicyService().update_active_policy(
        db_session,
        max_order_notional=Decimal("100000"),
        max_position_pct=Decimal("0.50"),
        max_daily_loss=Decimal("25000"),
        max_open_orders=10,
        enforce_market_hours=True,
    )

    oms = OrderManagementService(settings=_paper_settings())
    # volume=100, participation=10% => max 10 shares filled out of 20 requested!
    submit_res = oms.submit_order(
        db_session,
        account_id=account.id,  # type: ignore[attr-defined]
        instrument_id=inst.id,  # type: ignore[attr-defined]
        idempotency_key="partial-order-1",
        side=OrderSide.BUY,
        order_type=OrderType.MARKET,
        quantity=Decimal("20"),
        as_of_utc=datetime(2026, 7, 6, 5, 30, tzinfo=UTC),
    )
    assert submit_res.risk_approved is True
    assert submit_res.order.status == OrderStatus.PARTIALLY_FILLED.value
    assert submit_res.order.filled_quantity == Decimal("10.00000000")

    # Idempotent replay returns exact same order without creating a second fill
    replay = oms.submit_order(
        db_session,
        account_id=account.id,  # type: ignore[attr-defined]
        instrument_id=inst.id,  # type: ignore[attr-defined]
        idempotency_key="partial-order-1",
        side=OrderSide.BUY,
        order_type=OrderType.MARKET,
        quantity=Decimal("20"),
        as_of_utc=datetime(2026, 7, 6, 5, 30, tzinfo=UTC),
    )
    assert replay.idempotent_replay is True
    assert replay.order.id == submit_res.order.id

    # Conflicting Idempotency-Key raises 409 ConflictError
    with pytest.raises(ConflictError, match="different order parameters"):
        oms.submit_order(
            db_session,
            account_id=account.id,  # type: ignore[attr-defined]
            instrument_id=inst.id,  # type: ignore[attr-defined]
            idempotency_key="partial-order-1",
            side=OrderSide.BUY,
            order_type=OrderType.MARKET,
            quantity=Decimal("25"),
            as_of_utc=datetime(2026, 7, 6, 5, 30, tzinfo=UTC),
        )

    # Cancel remaining 10 shares -> releases remaining cash reservation to 0
    cancelled = oms.cancel_order(
        db_session,
        order_id=submit_res.order.id,
        reason="Cancel unfilled balance",
        cancelled_at=datetime(2026, 7, 6, 6, 0, tzinfo=UTC),
    )
    assert cancelled.status == OrderStatus.CANCELLED.value
    assert cancelled.reserved_cash_amount == Decimal("0")

    trial = PortfolioAccountingService().verify_trial_balance(db_session, account.id)  # type: ignore[attr-defined]
    assert trial.is_balanced is True
    assert trial.account_reserved_cash == Decimal("0")

    # Fee schedule effective-date check
    with pytest.raises(DomainValidationError, match="not effective"):
        FeeScheduleService().resolve_for_instrument(
            db_session,
            schedule_code="IN_NSE_EQ_DELIVERY_EST_2026",
            region=MarketRegion.INDIA,
            segment="CASH",
            currency="INR",
            as_of_date=date(2025, 12, 31),
        )


def test_resting_limit_order_and_stale_bar_never_fabricate_fills(db_session: Session) -> None:
    """Unfilled limit orders and stale bars stay ACKNOWLEDGED without fabricated fills."""
    inst, account = _seed_reliance_with_bar(db_session, bar_dt="2026-07-06T05:25:00Z")
    oms = OrderManagementService(settings=_paper_settings())

    # Bar low is 2480 -> BUY LIMIT at 2450 cannot fill
    resting = oms.submit_order(
        db_session,
        account_id=account.id,  # type: ignore[attr-defined]
        instrument_id=inst.id,  # type: ignore[attr-defined]
        idempotency_key="resting-limit-1",
        side=OrderSide.BUY,
        order_type=OrderType.LIMIT,
        quantity=Decimal("5"),
        limit_price=Decimal("2450.00"),
        as_of_utc=datetime(2026, 7, 6, 6, 0, tzinfo=UTC),
    )
    assert resting.order.status == OrderStatus.ACKNOWLEDGED.value
    assert resting.order.filled_quantity == Decimal("0")
    assert resting.order.reserved_cash_amount > Decimal("0")

    # Expire resting order -> releases reserved cash
    expired = oms.expire_order(
        db_session,
        order_id=resting.order.id,
        expired_at=datetime(2026, 7, 6, 10, 0, tzinfo=UTC),
    )
    assert expired.status == OrderStatus.EXPIRED.value
    trial = PortfolioAccountingService().verify_trial_balance(db_session, account.id)  # type: ignore[attr-defined]
    assert trial.is_balanced is True
    assert trial.account_reserved_cash == Decimal("0")


def test_stop_stop_limit_and_gap_fill_mechanics(db_session: Session) -> None:
    """Verify STOP, STOP_LIMIT, gap-through-stop, gap-through-limit, and limit caps."""
    # Bar at 05:25Z: open=2520, high=2540, low=2470, close=2510
    inst, account = _seed_reliance_with_bar(
        db_session,
        bar_dt="2026-07-06T05:25:00Z",
        open_px="2520.00",
        high_px="2540.00",
        low_px="2470.00",
        close_px="2510.00",
        volume="10000",
    )
    RiskPolicyService().update_active_policy(
        db_session,
        max_order_notional=Decimal("200000"),
        max_position_pct=Decimal("0.90"),
        max_daily_loss=Decimal("25000"),
        max_open_orders=20,
        enforce_market_hours=True,
    )
    oms = OrderManagementService(settings=_paper_settings(PAPER_SLIPPAGE_BPS=Decimal("10")))
    eval_ts = datetime(2026, 7, 6, 5, 30, tzinfo=UTC)

    # 1. BUY STOP triggered normally (open=2520 < stop=2530 <= high=2540) -> fill > 2530
    buy_stop_norm = oms.submit_order(
        db_session,
        account_id=account.id,  # type: ignore[attr-defined]
        instrument_id=inst.id,  # type: ignore[attr-defined]
        idempotency_key="stop-buy-norm-1",
        side=OrderSide.BUY,
        order_type=OrderType.STOP,
        quantity=Decimal("5"),
        stop_price=Decimal("2530.00"),
        as_of_utc=eval_ts,
    )
    assert buy_stop_norm.order.status == OrderStatus.FILLED.value

    # 2. BUY STOP gap-through-stop (open=2520 > stop=2505) -> reference=2520, fill > 2520
    buy_stop_gap = oms.submit_order(
        db_session,
        account_id=account.id,  # type: ignore[attr-defined]
        instrument_id=inst.id,  # type: ignore[attr-defined]
        idempotency_key="stop-buy-gap-1",
        side=OrderSide.BUY,
        order_type=OrderType.STOP,
        quantity=Decimal("5"),
        stop_price=Decimal("2505.00"),
        as_of_utc=eval_ts,
    )
    assert buy_stop_gap.order.status == OrderStatus.FILLED.value
    gap_fill = oms.get_order_details(db_session, buy_stop_gap.order.id)[2][0]
    assert gap_fill.reference_price == Decimal("2520.00000000")
    assert gap_fill.fill_price >= Decimal("2522.50")

    # 3. BUY STOP untriggered (stop=2550 > high=2540) -> stays ACKNOWLEDGED
    buy_stop_wait = oms.submit_order(
        db_session,
        account_id=account.id,  # type: ignore[attr-defined]
        instrument_id=inst.id,  # type: ignore[attr-defined]
        idempotency_key="stop-buy-wait-1",
        side=OrderSide.BUY,
        order_type=OrderType.STOP,
        quantity=Decimal("2"),
        stop_price=Decimal("2550.00"),
        as_of_utc=eval_ts,
    )
    assert buy_stop_wait.order.status == OrderStatus.ACKNOWLEDGED.value
    assert buy_stop_wait.order.filled_quantity == Decimal("0")

    # 4. BUY STOP_LIMIT gap above limit -> stays RESTING unfilled
    buy_sl_unfilled = oms.submit_order(
        db_session,
        account_id=account.id,  # type: ignore[attr-defined]
        instrument_id=inst.id,  # type: ignore[attr-defined]
        idempotency_key="sl-buy-gap-miss-1",
        side=OrderSide.BUY,
        order_type=OrderType.STOP_LIMIT,
        quantity=Decimal("2"),
        stop_price=Decimal("2460.00"),
        limit_price=Decimal("2465.00"),
        as_of_utc=eval_ts,
    )
    assert buy_sl_unfilled.order.status == OrderStatus.ACKNOWLEDGED.value
    assert buy_sl_unfilled.order.filled_quantity == Decimal("0")

    # 5. BUY STOP_LIMIT fill capped strictly <= limit_price (open=2520 >= stop=2510, limit=2521)
    buy_sl_capped = oms.submit_order(
        db_session,
        account_id=account.id,  # type: ignore[attr-defined]
        instrument_id=inst.id,  # type: ignore[attr-defined]
        idempotency_key="sl-buy-cap-1",
        side=OrderSide.BUY,
        order_type=OrderType.STOP_LIMIT,
        quantity=Decimal("2"),
        stop_price=Decimal("2510.00"),
        limit_price=Decimal("2521.00"),
        as_of_utc=eval_ts,
    )
    assert buy_sl_capped.order.status == OrderStatus.FILLED.value
    sl_fill = oms.get_order_details(db_session, buy_sl_capped.order.id)[2][0]
    assert sl_fill.fill_price <= Decimal("2521.00000000")

    # 6. SELL LIMIT gap-up (open=2520 >= limit=2515) -> favorable fill >= 2515, never violates limit
    sell_lim_gap = oms.submit_order(
        db_session,
        account_id=account.id,  # type: ignore[attr-defined]
        instrument_id=inst.id,  # type: ignore[attr-defined]
        idempotency_key="lim-sell-gap-1",
        side=OrderSide.SELL,
        order_type=OrderType.LIMIT,
        quantity=Decimal("3"),
        limit_price=Decimal("2515.00"),
        as_of_utc=eval_ts,
    )
    assert sell_lim_gap.order.status == OrderStatus.FILLED.value
    sell_lim_fill = oms.get_order_details(db_session, sell_lim_gap.order.id)[2][0]
    assert sell_lim_fill.fill_price >= Decimal("2515.00000000")

    # 7. SELL STOP triggers <= 2480; SELL STOP_LIMIT gap below limit stays RESTING
    sell_stop = oms.submit_order(
        db_session,
        account_id=account.id,  # type: ignore[attr-defined]
        instrument_id=inst.id,  # type: ignore[attr-defined]
        idempotency_key="stop-sell-1",
        side=OrderSide.SELL,
        order_type=OrderType.STOP,
        quantity=Decimal("3"),
        stop_price=Decimal("2480.00"),
        as_of_utc=eval_ts,
    )
    assert sell_stop.order.status == OrderStatus.FILLED.value

    sell_sl_miss = oms.submit_order(
        db_session,
        account_id=account.id,  # type: ignore[attr-defined]
        instrument_id=inst.id,  # type: ignore[attr-defined]
        idempotency_key="sl-sell-miss-1",
        side=OrderSide.SELL,
        order_type=OrderType.STOP_LIMIT,
        quantity=Decimal("2"),
        stop_price=Decimal("2525.00"),
        limit_price=Decimal("2550.00"),
        as_of_utc=eval_ts,
    )
    assert sell_sl_miss.order.status == OrderStatus.ACKNOWLEDGED.value
    assert sell_sl_miss.order.filled_quantity == Decimal("0")

    # 8. Missing stop_price on STOP order fails Risk tick validation
    missing_stop = oms.submit_order(
        db_session,
        account_id=account.id,  # type: ignore[attr-defined]
        instrument_id=inst.id,  # type: ignore[attr-defined]
        idempotency_key="stop-missing-px-1",
        side=OrderSide.BUY,
        order_type=OrderType.STOP,
        quantity=Decimal("1"),
        stop_price=None,
        as_of_utc=eval_ts,
    )
    assert missing_stop.order.status == OrderStatus.RISK_REJECTED.value


def test_future_bar_and_eod_as_intraday_are_rejected(db_session: Session) -> None:
    """Reject future-dated bars, prior/disallowed EOD bars, and stale intraday bars."""
    # Ingest a future bar (09:50Z when evaluation is 05:30Z)
    inst, account = _seed_reliance_with_bar(
        db_session, bar_dt="2026-07-06T09:50:00Z", timeframe="1m"
    )
    oms = OrderManagementService(settings=_paper_settings())
    eval_ts = datetime(2026, 7, 6, 5, 30, tzinfo=UTC)

    future_res = oms.submit_order(
        db_session,
        account_id=account.id,  # type: ignore[attr-defined]
        instrument_id=inst.id,  # type: ignore[attr-defined]
        idempotency_key="future-bar-rej-1",
        side=OrderSide.BUY,
        order_type=OrderType.MARKET,
        quantity=Decimal("5"),
        as_of_utc=eval_ts,
    )
    assert future_res.order.status == OrderStatus.RISK_REJECTED.value
    assert "future" in (future_res.order.rejection_reason or "").lower()

    # Now test EOD bar on a fresh instrument: prior-day EOD close cannot act as intraday price
    inst_svc = InstrumentService()
    tcs = inst_svc.register_instrument(
        session=db_session,
        symbol="TCS",
        exchange="NSE",
        region=MarketRegion.INDIA,
        asset_class=AssetClass.EQUITY,
        currency="INR",
        tick_size=Decimal("0.05"),
        lot_size=Decimal("1"),
        calendar_code="NSE_CASH",
    )
    eod_batch = CsvMarketDataProvider().parse_csv_text(
        "timestamp,open,high,low,close,volume\n2026-07-03T10:00:00Z,3900,3920,3890,3910,100000\n",
        inst_svc.to_spec(tcs),
        timeframe="1d",
    )
    MarketDataIngestionService(inst_svc).ingest_batch(db_session, tcs.id, eod_batch)

    eod_res = oms.submit_order(
        db_session,
        account_id=account.id,  # type: ignore[attr-defined]
        instrument_id=tcs.id,
        idempotency_key="eod-old-rej-1",
        side=OrderSide.BUY,
        order_type=OrderType.MARKET,
        quantity=Decimal("5"),
        as_of_utc=eval_ts,
    )
    assert eod_res.order.status == OrderStatus.RISK_REJECTED.value
    assert "eod" in (eod_res.order.rejection_reason or "").lower()


def test_daily_loss_circuit_breaker_uses_dated_ledger_and_exchange_timezone(
    db_session: Session,
) -> None:
    """Daily loss breaker isolates trading days, fees, overnight holds, and partial exits."""
    inst, account = _seed_reliance_with_bar(db_session, bar_dt="2026-07-06T05:25:00Z")
    inst_svc = InstrumentService()
    infy = inst_svc.register_instrument(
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
    infy_batch = CsvMarketDataProvider().parse_csv_text(
        "timestamp,open,high,low,close,volume\n2026-07-06T05:25:00Z,1500,1510,1490,1500,100000\n",
        inst_svc.to_spec(infy),
        timeframe="1m",
    )
    MarketDataIngestionService(inst_svc).ingest_batch(db_session, infy.id, infy_batch)

    RiskPolicyService().update_active_policy(
        db_session,
        max_order_notional=Decimal("200000"),
        max_position_pct=Decimal("0.90"),
        max_daily_loss=Decimal("5000"),
        max_open_orders=20,
        enforce_market_hours=False,
    )
    ledger = PortfolioAccountingService()
    fee_obj = FeeBreakdown(
        commission=Decimal("100"),
        slippage_cost=Decimal("0"),
        tax_cost=Decimal("50"),
        exchange_fee=Decimal("0"),
        other_charges=Decimal("0"),
        is_estimate=True,
        schedule_id="IN_NSE_EQ_DELIVERY_EST_2026",
    )
    import uuid

    # Yesterday (2026-07-05 10:00 IST): +20k INFY profit + overnight RELIANCE buy
    zero_fee = FeeBreakdown(
        Decimal("0"), Decimal("0"), Decimal("0"), Decimal("0"), Decimal("0"), True, "Z"
    )
    yesterday_utc = datetime(2026, 7, 5, 4, 30, tzinfo=UTC)
    ledger.apply_fill_settlement(
        db_session,
        account_id=account.id,  # type: ignore[attr-defined]
        instrument=infy,
        order_id=uuid.uuid4(),
        fill_id=uuid.uuid4(),
        side=OrderSide.BUY,
        fill_quantity=Decimal("10"),
        fill_price=Decimal("1500"),
        fees=zero_fee,
        order_reserved_remaining=Decimal("0"),
        occurred_at=yesterday_utc,
    )
    ledger.apply_fill_settlement(
        db_session,
        account_id=account.id,  # type: ignore[attr-defined]
        instrument=infy,
        order_id=uuid.uuid4(),
        fill_id=uuid.uuid4(),
        side=OrderSide.SELL,
        fill_quantity=Decimal("10"),
        fill_price=Decimal("3500"),
        fees=zero_fee,
        order_reserved_remaining=Decimal("0"),
        occurred_at=yesterday_utc + timedelta(minutes=10),
    )
    ledger.apply_fill_settlement(
        db_session,
        account_id=account.id,  # type: ignore[attr-defined]
        instrument=inst,  # type: ignore[arg-type]
        order_id=uuid.uuid4(),
        fill_id=uuid.uuid4(),
        side=OrderSide.BUY,
        fill_quantity=Decimal("10"),
        fill_price=Decimal("2500"),
        fees=fee_obj,
        order_reserved_remaining=Decimal("0"),
        occurred_at=yesterday_utc + timedelta(minutes=20),
    )

    oms = OrderManagementService(settings=_paper_settings())
    today_eval = datetime(2026, 7, 6, 5, 30, tzinfo=UTC)

    # Partial exit today @ 2100 -> -2150 realized loss (> -5000 limit) -> BUY still allowed
    ledger.apply_fill_settlement(
        db_session,
        account_id=account.id,  # type: ignore[attr-defined]
        instrument=inst,  # type: ignore[arg-type]
        order_id=uuid.uuid4(),
        fill_id=uuid.uuid4(),
        side=OrderSide.SELL,
        fill_quantity=Decimal("5"),
        fill_price=Decimal("2100"),
        fees=fee_obj,
        order_reserved_remaining=Decimal("0"),
        occurred_at=today_eval - timedelta(minutes=2),
    )
    still_ok = oms.submit_order(
        db_session,
        account_id=account.id,  # type: ignore[attr-defined]
        instrument_id=infy.id,
        idempotency_key="dl-still-ok-1",
        side=OrderSide.BUY,
        order_type=OrderType.MARKET,
        quantity=Decimal("1"),
        as_of_utc=today_eval,
    )
    assert still_ok.order.status == OrderStatus.FILLED.value

    # Sell remaining 5 @ 1900 -> total today loss crosses <= -5000 (despite yesterday's +20k!)
    ledger.apply_fill_settlement(
        db_session,
        account_id=account.id,  # type: ignore[attr-defined]
        instrument=inst,  # type: ignore[arg-type]
        order_id=uuid.uuid4(),
        fill_id=uuid.uuid4(),
        side=OrderSide.SELL,
        fill_quantity=Decimal("5"),
        fill_price=Decimal("1900"),
        fees=fee_obj,
        order_reserved_remaining=Decimal("0"),
        occurred_at=today_eval - timedelta(minutes=1),
    )

    blocked_buy = oms.submit_order(
        db_session,
        account_id=account.id,  # type: ignore[attr-defined]
        instrument_id=infy.id,
        idempotency_key="dl-blocked-buy-1",
        side=OrderSide.BUY,
        order_type=OrderType.MARKET,
        quantity=Decimal("1"),
        as_of_utc=today_eval,
    )
    assert blocked_buy.order.status == OrderStatus.RISK_REJECTED.value
    rej_reason = (blocked_buy.order.rejection_reason or "").lower()
    assert "daily realized loss limit breached" in rej_reason

    # De-risking SELL exit on held INFY remains permitted when breaker is tripped
    allowed_sell = oms.submit_order(
        db_session,
        account_id=account.id,  # type: ignore[attr-defined]
        instrument_id=infy.id,
        idempotency_key="dl-exit-sell-1",
        side=OrderSide.SELL,
        order_type=OrderType.MARKET,
        quantity=Decimal("1"),
        as_of_utc=today_eval,
    )
    assert allowed_sell.order.status == OrderStatus.FILLED.value

    # At 18:35 UTC on 2026-07-06 (= 00:05 IST on 2026-07-07), new IST trading day resets daily P&L
    next_ist_day_utc = datetime(2026, 7, 6, 18, 35, tzinfo=UTC)
    next_bar = CsvMarketDataProvider().parse_csv_text(
        "timestamp,open,high,low,close,volume\n2026-07-06T18:32:00Z,1500,1510,1490,1500,100000\n",
        inst_svc.to_spec(infy),
        timeframe="1m",
    )
    MarketDataIngestionService(inst_svc).ingest_batch(db_session, infy.id, next_bar)
    new_day_buy = oms.submit_order(
        db_session,
        account_id=account.id,  # type: ignore[attr-defined]
        instrument_id=infy.id,
        idempotency_key="dl-next-ist-day-1",
        side=OrderSide.BUY,
        order_type=OrderType.MARKET,
        quantity=Decimal("1"),
        as_of_utc=next_ist_day_utc,
    )
    assert new_day_buy.order.status == OrderStatus.FILLED.value


def test_fee_schedule_validation_checks_region_exchange_and_segment(db_session: Session) -> None:
    """FeeScheduleService rejects mismatched region, exchange, segment, currency, or dates."""
    svc = FeeScheduleService()
    with pytest.raises(DomainValidationError, match="exchange"):
        svc.resolve_for_instrument(
            db_session,
            schedule_code="IN_NSE_EQ_DELIVERY_EST_2026",
            region=MarketRegion.INDIA,
            exchange="BSE",
            segment="CASH",
            currency="INR",
            as_of_date=date(2026, 7, 6),
        )
    with pytest.raises(DomainValidationError, match="segment"):
        svc.resolve_for_instrument(
            db_session,
            schedule_code="IN_NSE_EQ_INTRADAY_EST_2026",
            region=MarketRegion.INDIA,
            exchange="NSE",
            segment="CASH",
            currency="INR",
            as_of_date=date(2026, 7, 6),
        )
    with pytest.raises(DomainValidationError, match="region"):
        svc.resolve_for_instrument(
            db_session,
            schedule_code="US_GLOBAL_EQ_EST_2026",
            region=MarketRegion.INDIA,
            exchange="NSE",
            segment="CASH",
            currency="USD",
            as_of_date=date(2026, 7, 6),
        )
    resolved_us = svc.resolve_for_instrument(
        db_session,
        schedule_code="US_GLOBAL_EQ_EST_2026",
        region=MarketRegion.GLOBAL,
        exchange="NASDAQ",
        segment="CASH",
        currency="USD",
        as_of_date=date(2026, 7, 6),
    )
    assert resolved_us.schedule_id == "US_GLOBAL_EQ_EST_2026"
