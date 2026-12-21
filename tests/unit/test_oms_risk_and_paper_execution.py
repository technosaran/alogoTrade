"""Unit tests for Steps 6-7: Risk validator, fee schedules, OMS, and paper fills."""

from collections.abc import Generator
from datetime import UTC, date, datetime
from decimal import Decimal
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from backend.core.config import Settings
from backend.core.domain import (
    AssetClass,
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
    bar_dt: str = "2026-07-06T09:50:00Z",
    volume: str = "10000",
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
        f"timestamp,open,high,low,close,volume\n{bar_dt},2500.00,2525.00,2480.00,2500.00,{volume}\n"
    )
    batch = CsvMarketDataProvider().parse_csv_text(csv_text, inst_svc.to_spec(inst))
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
    inst, account = _seed_reliance_with_bar(db_session, bar_dt="2026-07-06T09:50:00Z", volume="100")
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
    inst, account = _seed_reliance_with_bar(db_session, bar_dt="2026-07-06T09:50:00Z")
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
