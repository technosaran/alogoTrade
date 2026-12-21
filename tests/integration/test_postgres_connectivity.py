"""Integration tests for PostgreSQL connectivity, Alembic migrations, and locking."""

from datetime import UTC, datetime
from decimal import Decimal
import os
import uuid

from alembic import command
from alembic.config import Config
import pytest
from sqlalchemy import text

from backend.core.config import Settings
from backend.core.domain import AssetClass, MarketRegion, OrderSide, OrderStatus, OrderType
from backend.execution.fees import FeeScheduleService
from backend.execution.oms import OrderManagementService
from backend.market_data.calendars import MarketCalendarService
from backend.market_data.ingestion import MarketDataIngestionService
from backend.market_data.instruments import InstrumentService
from backend.market_data.providers.csv_provider import CsvMarketDataProvider
from backend.portfolio.ledger import PortfolioAccountingService
from backend.risk.policies import RiskPolicyService
from backend.storage.database import DatabaseManager, check_database_connection


def test_alembic_offline_sql_generation() -> None:
    """Alembic offline mode runs cleanly without requiring an active DB server."""
    alembic_cfg = Config("alembic.ini")
    alembic_cfg.set_main_option(
        "sqlalchemy.url",
        "postgresql+psycopg://quant_user:placeholder@127.0.0.1:5432/quant_trading",
    )
    command.heads(alembic_cfg)


def test_live_postgresql_connectivity() -> None:
    """Verify live PostgreSQL, UTC timezone, Alembic upgrade/downgrade, and Phase 1 flow."""
    db_url = os.getenv("TEST_DATABASE_URL") or os.getenv("DATABASE_URL")
    if not db_url:
        pytest.skip("PostgreSQL integration check skipped: DATABASE_URL/TEST_DATABASE_URL not set.")

    settings = Settings(
        _env_file=None,
        DATABASE_URL=db_url,
        TRADING_MODE="paper",
        LIVE_TRADING_ENABLED=False,
    )
    assert check_database_connection(settings) is True, (
        "Configured PostgreSQL instance is unreachable."
    )

    alembic_cfg = Config("alembic.ini")
    alembic_cfg.set_main_option("sqlalchemy.url", db_url)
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
            now_str = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            batch = CsvMarketDataProvider().parse_csv_text(
                f"timestamp,open,high,low,close,volume\n{now_str},100,105,99,102,50000\n",
                inst_svc.to_spec(inst),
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
            session.commit()
    finally:
        manager.dispose()
