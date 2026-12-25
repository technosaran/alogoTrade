"""End-to-end API flow test for Phase 6 paper trading operations, monitoring, and reporting."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
import uuid

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from backend.api.main import create_app
from backend.core.config import Settings
from backend.storage.base import Base
from backend.storage.models.calendars import TradingCalendarModel
from backend.storage.models.orders_and_audit import OrderFillModel, OrderModel
from backend.storage.models.paper_trading import PaperSessionEventModel
from backend.storage.models.portfolio import (
    JournalEntryModel,
    LedgerPostingModel,
    PortfolioAccountModel,
    PositionModel,
)


def test_phase6_paper_operations_end_to_end(tmp_path: object) -> None:
    """Verify HTTP market-data quality, paper execution, risk breach, recovery & ops report."""
    db_file = f"{tmp_path}/phase6_e2e.sqlite"
    settings = Settings(
        _env_file=None,
        APP_ENV="test",
        TRADING_MODE="paper",
        LIVE_TRADING_ENABLED=False,
        PAPER_ALLOW_EOD_FILLS=True,
        PAPER_MAX_BAR_AGE_HOURS=8760,
        PAPER_MAX_INTRADAY_BAR_AGE_MINUTES=1440,
        PAPER_SLIPPAGE_BPS=Decimal("5"),
        PAPER_MAX_PARTICIPATION_RATE=Decimal("0.20"),
        DATABASE_URL="postgresql+psycopg://quant:quant@127.0.0.1:5432/quant_trading",
    )
    app = create_app(settings=settings)
    sqlite_engine = None
    try:
        with TestClient(app) as client:
            sqlite_engine = create_engine(
                f"sqlite+pysqlite:///{db_file}",
                connect_args={"check_same_thread": False},
            )
            Base.metadata.create_all(sqlite_engine)
            app.state.db_manager._engine = sqlite_engine
            app.state.db_manager._session_factory = sessionmaker(
                bind=sqlite_engine, autoflush=False, expire_on_commit=False
            )

            # Disable market hours for offline deterministic bar-replay E2E
            pol_res = client.put(
                "/api/v1/risk/policy",
                json={
                    "max_order_notional": "20000",
                    "max_position_pct": "0.50",
                    "max_daily_loss": "5000",
                    "max_open_orders": 10,
                    "enforce_market_hours": False,
                },
            )
            assert pol_res.status_code == 200

            inst_res = client.post(
                "/api/v1/instruments",
                json={
                    "symbol": "RELIANCE",
                    "exchange": "NSE",
                    "region": "INDIA",
                    "asset_class": "EQUITY",
                    "currency": "INR",
                    "tick_size": "0.05",
                    "lot_size": "1",
                    "calendar_code": "NSE_CASH",
                },
            )
            assert inst_res.status_code == 201
            inst_id = inst_res.json()["data"]["id"]

            acct_res = client.post(
                "/api/v1/portfolio/accounts",
                json={
                    "name": "Phase6 Ops INR",
                    "base_currency": "INR",
                    "initial_cash": "100000.00",
                    "reporting_timezone": "Asia/Kolkata",
                },
            )
            assert acct_res.status_code == 201
            account_id = acct_res.json()["data"]["account_id"]

            # Ingest NSE daily EOD bars with 1 missing weekday session for quality verification
            ing_1d = client.post(
                "/api/v1/market-data/ingest",
                json={
                    "instrument_id": inst_id,
                    "provider": "csv",
                    "timeframe": "1d",
                    "csv_text": (
                        "timestamp,open,high,low,close,volume\n"
                        "2026-06-15T15:30:00+05:30,200.00,205.00,198.00,202.00,1000\n"
                        "2026-06-17T15:30:00+05:30,203.00,208.00,201.00,206.00,1200\n"
                    ),
                },
            )
            assert ing_1d.status_code == 200
            mq_res = client.get(
                f"/api/v1/market-data/quality?instrument_id={inst_id}&timeframe=1d"
                "&as_of_utc=2026-06-17T10:30:00Z"
            )
            assert mq_res.status_code == 200
            mq = mq_res.json()["data"]
            assert mq["bar_count"] == 2
            assert mq["missing_interval_count"] == 1
            assert mq["execution_ready"] is True

            # Ingest current UTC intraday bars for live E2E order execution
            now_utc = datetime.now(UTC).replace(second=0, microsecond=0)
            b1_ts = (now_utc - timedelta(minutes=15)).isoformat()
            b2_ts = (now_utc - timedelta(minutes=5)).isoformat()
            ing_res = client.post(
                "/api/v1/market-data/ingest",
                json={
                    "instrument_id": inst_id,
                    "provider": "csv",
                    "timeframe": "1m",
                    "csv_text": (
                        "timestamp,open,high,low,close,volume\n"
                        f"{b1_ts},200.00,205.00,198.00,202.00,100\n"
                        f"{b2_ts},203.00,208.00,201.00,206.00,100\n"
                    ),
                },
            )
            assert ing_res.status_code == 200
            assert ing_res.json()["data"]["bars_inserted"] == 2

            # Risk-rejected BUY order (> 20000 notional)
            rej_res = client.post(
                "/api/v1/orders",
                headers={"Idempotency-Key": f"p6-e2e-rej-{uuid.uuid4().hex[:6]}"},
                json={
                    "account_id": account_id,
                    "instrument_id": inst_id,
                    "strategy_id": "ema_crossover",
                    "side": "BUY",
                    "order_type": "MARKET",
                    "time_in_force": "DAY",
                    "quantity": "150",
                    "reference_timeframe": "1m",
                    "simulate_fill": True,
                },
            )
            assert rej_res.status_code == 201
            assert rej_res.json()["data"]["status"] == "RISK_REJECTED"

            # Create session with explicit gap tolerance for test bar spacing + partial fill
            sess_res = client.post(
                "/api/v1/paper-trading/sessions",
                json={
                    "name": "Phase6 Ops Session",
                    "account_id": account_id,
                    "instrument_id": inst_id,
                    "strategy_id": "ema_crossover",
                    "timeframe": "1m",
                    "slippage_bps": "5",
                    "max_participation_rate": "0.20",
                    "gap_policy": "ALLOW_GAPS_EXPLICIT",
                },
            )
            assert sess_res.status_code == 201
            sess_id = sess_res.json()["data"]["id"]
            assert client.post(f"/api/v1/paper-trading/sessions/{sess_id}/start").status_code == 200

            # Immediate partial BUY fill on bar 1 (volume 100 * 0.20 = 20 max fill out of 30)
            ord_res = client.post(
                "/api/v1/orders",
                headers={"Idempotency-Key": f"p6-e2e-buy-{uuid.uuid4().hex[:6]}"},
                json={
                    "account_id": account_id,
                    "instrument_id": inst_id,
                    "paper_session_id": sess_id,
                    "strategy_id": "ema_crossover",
                    "side": "BUY",
                    "order_type": "MARKET",
                    "time_in_force": "GTC",
                    "quantity": "30",
                    "reference_timeframe": "1m",
                    "simulate_fill": True,
                },
            )
            assert ord_res.status_code == 201
            assert ord_res.json()["data"]["status"] == "PARTIALLY_FILLED"

            # Replay recovery & reconciliation check
            recov = client.post(f"/api/v1/paper-trading/reconciliation/{account_id}/recover")
            assert recov.status_code == 200
            assert recov.json()["data"]["status"] in {"BALANCED", "RECOVERED"}
            assert recov.json()["data"]["discrepancy_count"] == 0

            # Consolidated Phase 6 operations report check + strict read-only invariance check
            def _snapshot_counts() -> tuple[int, ...]:
                with app.state.db_manager.get_session_factory()() as chk_s:
                    return tuple(
                        int(chk_s.execute(select(func.count()).select_from(mdl)).scalar_one())
                        for mdl in (
                            TradingCalendarModel,
                            PortfolioAccountModel,
                            PositionModel,
                            JournalEntryModel,
                            LedgerPostingModel,
                            OrderModel,
                            OrderFillModel,
                            PaperSessionEventModel,
                        )
                    )

            before_counts = _snapshot_counts()
            ops_res = client.get(f"/api/v1/paper-trading/accounts/{account_id}/operations-report")
            assert ops_res.status_code == 200
            mq_ro_res = client.get(
                f"/api/v1/market-data/quality?instrument_id={inst_id}&timeframe=1m"
            )
            assert mq_ro_res.status_code == 200
            assert _snapshot_counts() == before_counts

            ops = ops_res.json()["data"]
            assert ops["reporting_timezone"] == "Asia/Kolkata"
            assert isinstance(ops["cash_balance"], str)
            assert ops["execution_quality"]["total_orders"] == 2
            assert ops["execution_quality"]["rejected_orders"] == 1
            assert ops["execution_quality"]["partially_filled_orders"] == 1
            assert Decimal(ops["execution_quality"]["total_fees"]) > Decimal("0")
            assert len(ops["risk_breaches"]) == 1
            assert ops["risk_breaches"][0]["breached_rules"] == ["max_order_notional"]
            assert len(ops["daily_summaries"]) >= 1
            assert ops["strategy_performance"][0]["strategy_id"] == "ema_crossover"
            assert ops["latest_reconciliation"]["discrepancy_count"] == 0

            # Request validation checks (bad stooq timeframe & unsafe symbol rejected)
            bad_stooq_tf = client.post(
                "/api/v1/market-data/ingest",
                json={
                    "instrument_id": inst_id,
                    "provider": "stooq_eod",
                    "timeframe": "1m",
                    "stooq_symbol": "reliance.ns",
                },
            )
            assert bad_stooq_tf.status_code == 422
            bad_stooq_sym = client.post(
                "/api/v1/market-data/ingest",
                json={
                    "instrument_id": inst_id,
                    "provider": "stooq_eod",
                    "timeframe": "1d",
                    "stooq_symbol": "bad&inject=1",
                },
            )
            assert bad_stooq_sym.status_code == 422
    finally:
        if sqlite_engine is not None:
            sqlite_engine.dispose()
