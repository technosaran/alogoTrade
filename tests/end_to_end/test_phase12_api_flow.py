"""End-to-end FastAPI HTTP flow tests for Phase 12 Global Markets Infrastructure."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
import uuid

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from backend.api.main import create_app
from backend.core.config import Settings
from backend.core.domain import AssetClass, ExecutionEnvironment, MarketRegion
from backend.global_markets.service import GlobalMarketService
from backend.market_data.ingestion import MarketDataIngestionService
from backend.market_data.instruments import InstrumentService
from backend.market_data.providers.csv_provider import CsvMarketDataProvider
from backend.portfolio.ledger import PortfolioAccountingService
from backend.storage.base import Base
import backend.storage.models  # noqa: F401
from backend.storage.models.orders_and_audit import OrderFillModel, OrderModel


def test_phase12_global_markets_api_end_to_end(tmp_path: Path) -> None:
    """Exercise /api/v1/global-markets endpoints cleanly via TestClient."""
    db_file = tmp_path / "phase12_e2e.db"
    engine = create_engine(
        f"sqlite+pysqlite:///{db_file}",
        connect_args={"check_same_thread": False},
        future=True,
    )

    @event.listens_for(engine, "connect")
    def _enable_fk(dbapi_conn: Any, _conn_record: Any) -> None:
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    Base.metadata.create_all(engine)
    session_factory = sessionmaker(
        bind=engine, autoflush=False, autocommit=False, expire_on_commit=False
    )

    settings = Settings(
        _env_file=None,
        APP_ENV="test",
        TRADING_MODE="paper",
        LIVE_TRADING_ENABLED=False,
        DATABASE_URL="postgresql+psycopg://quant_user:secret@127.0.0.1:5432/quant_trading",
    )
    app = create_app(settings)

    with session_factory() as sess:
        gm = GlobalMarketService(settings=settings)
        gm.seed_defaults(sess)
        inst_svc = InstrumentService()
        inst_svc.register_instrument(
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
        ing = MarketDataIngestionService(inst_svc)
        t_open = datetime(2026, 1, 15, 21, 0, tzinfo=UTC)
        t_eval = datetime(2026, 1, 16, 21, 5, tzinfo=UTC)
        batch = CsvMarketDataProvider().parse_csv_text(
            "timestamp,open,high,low,close,volume\n"
            "2026-01-15T21:00:00+00:00,100,101,99,100,10000\n"
            "2026-01-16T21:00:00+00:00,108,109,107,108,10000\n",
            inst_svc.to_spec(nyse_tcs),
            timeframe="1d",
        )
        ing.ingest_batch(sess, nyse_tcs.id, batch, ingest_actor="p12_e2e")
        ledger = PortfolioAccountingService(ing)
        acct = ledger.create_account(
            sess,
            name="E2E-Global-Acct",
            base_currency="INR",
            initial_cash=Decimal("100000"),
            environment=ExecutionEnvironment.PAPER,
            created_at=t_open,
        )
        ord_id, fill_id = uuid.uuid4(), uuid.uuid4()
        sess.add(
            OrderModel(
                id=ord_id,
                account_id=acct.id,
                instrument_id=nyse_tcs.id,
                idempotency_key=f"e2e12-{ord_id}",
                client_order_id=f"e2e12c-{ord_id}",
                request_hash="d" * 64,
                environment="PAPER",
                strategy_id="e2e_strat",
                side="BUY",
                order_type="MARKET",
                time_in_force="DAY",
                quantity=Decimal("10"),
                filled_quantity=Decimal("10"),
                status="FILLED",
                fee_schedule_code="ZERO_FEE",
                reserved_cash_amount=Decimal("0"),
                created_at=t_open,
                updated_at=t_open,
            )
        )
        sess.flush()
        sess.add(
            OrderFillModel(
                id=fill_id,
                order_id=ord_id,
                external_fill_id=f"e2e12f-{fill_id}",
                fill_quantity=Decimal("10"),
                fill_price=Decimal("100"),
                reference_price=Decimal("100"),
                fee_schedule_code="ZERO_FEE",
                fees_are_estimate=False,
                net_cash_delta=Decimal("-1000"),
                filled_at=t_open,
            )
        )
        sess.flush()
        sess.commit()
        acct_id = str(acct.id)

    with TestClient(app) as client:
        app.state.db_manager.get_engine = lambda: engine
        app.state.db_manager.get_session_factory = lambda: session_factory

        r_ex = client.get("/api/v1/global-markets/exchanges")
        assert r_ex.status_code == 200
        assert any(e["code"] == "NSE" for e in r_ex.json()["data"])

        r_col = client.get("/api/v1/global-markets/instruments/resolve?query=TCS")
        assert r_col.status_code == 200
        assert r_col.json()["data"]["collision_detected"] is True

        r_val_missing = client.get(
            f"/api/v1/global-markets/accounts/{acct_id}/valuation",
            params={"as_of_utc": t_eval.isoformat()},
        )
        assert r_val_missing.status_code == 200
        assert r_val_missing.json()["data"]["price_complete"] is True
        assert r_val_missing.json()["data"]["fx_complete"] is False
        assert r_val_missing.json()["data"]["valuation_complete"] is False

        r_fx_post = client.post(
            "/api/v1/global-markets/fx/rates",
            json={
                "base_currency": "USD",
                "quote_currency": "INR",
                "rate": "85.00",
                "effective_at": "2026-01-16T20:00:00+00:00",
                "source": "rbi_ref",
            },
        )
        assert r_fx_post.status_code == 201
        assert r_fx_post.json()["data"]["pair"] == "USD/INR"

        r_val = client.get(
            f"/api/v1/global-markets/accounts/{acct_id}/valuation",
            params={"as_of_utc": t_eval.isoformat(), "record_fx_audit": "true"},
        )
        assert r_val.status_code == 200
        assert r_val.json()["data"]["fx_complete"] is True
        assert r_val.json()["data"]["price_complete"] is True
        assert r_val.json()["data"]["valuation_complete"] is True

        r_mat = client.get("/api/v1/global-markets/providers/matrix")
        assert r_mat.status_code == 200
        assert r_mat.json()["data"]["realtime_global_data_available"] is False

        r_ca = client.get("/api/v1/global-markets/corporate-action-rules?exchange_code=NYSE")
        assert r_ca.status_code == 200
        assert len(r_ca.json()["data"]) >= 1
