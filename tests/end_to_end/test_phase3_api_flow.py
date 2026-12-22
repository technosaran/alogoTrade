"""End-to-end API flow test for Phase 3 paper trading sessions, execution, and reconciliation."""

from decimal import Decimal
import uuid

from fastapi.testclient import TestClient

from backend.api.main import create_app
from backend.core.config import Settings
from backend.storage.base import Base


def test_phase3_paper_trading_api_end_to_end(tmp_path: object) -> None:
    """Verify full API lifecycle: session -> resting order -> bar event -> cancel/reconcile."""
    db_file = f"{tmp_path}/phase3_e2e.sqlite"
    settings = Settings(
        _env_file=None,
        APP_ENV="test",
        TRADING_MODE="paper",
        LIVE_TRADING_ENABLED=False,
        PAPER_ALLOW_EOD_FILLS=True,
        PAPER_MAX_BAR_AGE_HOURS=8760,
        PAPER_SLIPPAGE_BPS=Decimal("0"),
        PAPER_MAX_PARTICIPATION_RATE=Decimal("0.10"),
        DATABASE_URL="postgresql+psycopg://quant:quant@127.0.0.1:5432/quant_trading",
    )
    app = create_app(settings=settings)
    sqlite_engine = None
    try:
        with TestClient(app) as client:
            from sqlalchemy import create_engine
            from sqlalchemy.orm import sessionmaker

            sqlite_engine = create_engine(
                f"sqlite+pysqlite:///{db_file}",
                connect_args={"check_same_thread": False},
            )
            Base.metadata.create_all(sqlite_engine)
            app.state.db_manager._engine = sqlite_engine
            app.state.db_manager._session_factory = sessionmaker(
                bind=sqlite_engine, autoflush=False, expire_on_commit=False
            )

            # Configure risk policy with market hours off so SAMPLE_DEFAULT allows bar-replay test
            pol_res = client.put(
                "/api/v1/risk/policy",
                json={
                    "max_order_notional": "100000",
                    "max_position_pct": "0.50",
                    "max_daily_loss": "10000",
                    "max_open_orders": 20,
                    "enforce_market_hours": False,
                },
            )
            assert pol_res.status_code == 200

            # 1. Register instrument + create paper account
            inst_res = client.post(
                "/api/v1/instruments",
                json={
                    "symbol": "HDFCBANK",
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
                    "name": "Phase3 E2E Paper",
                    "base_currency": "INR",
                    "initial_cash": "100000.00",
                    "reporting_timezone": "Asia/Kolkata",
                },
            )
            assert acct_res.status_code == 201
            account_id = acct_res.json()["data"]["account_id"]

            # 2. Ingest bar 0 chronologically
            ing_res = client.post(
                "/api/v1/market-data/ingest",
                json={
                    "instrument_id": inst_id,
                    "provider": "csv",
                    "timeframe": "1d",
                    "csv_text": (
                        "timestamp,open,high,low,close,volume\n"
                        "2026-06-15T15:30:00+05:30,1500.00,1520.00,1490.00,1510.00,5000\n"
                    ),
                },
            )
            assert ing_res.status_code == 200
            assert ing_res.json()["data"]["bars_inserted"] == 1

            bars_res = client.get(f"/api/v1/market-data/bars?instrument_id={inst_id}&timeframe=1d")
            assert bars_res.status_code == 200
            bars = sorted(bars_res.json()["data"], key=lambda b: b["bar_timestamp"])
            assert len(bars) == 1

            # 3. Create & start paper trading session
            sess_res = client.post(
                "/api/v1/paper-trading/sessions",
                json={
                    "name": "E2E HDFC Paper",
                    "account_id": account_id,
                    "instrument_id": inst_id,
                    "strategy_id": "manual-paper",
                    "timeframe": "1d",
                    "slippage_bps": "0",
                    "max_participation_rate": "0.10",
                },
            )
            assert sess_res.status_code == 201
            sess_id = sess_res.json()["data"]["id"]

            start_res = client.post(f"/api/v1/paper-trading/sessions/{sess_id}/start")
            assert start_res.status_code == 200
            assert start_res.json()["data"]["status"] == "RUNNING"

            # 4. Process bar 0 so session clock stands at 2026-06-15
            pb0 = client.post(
                f"/api/v1/paper-trading/sessions/{sess_id}/process-bar",
                json={"bar_id": bars[0]["id"], "as_of_utc": bars[0]["bar_timestamp"]},
            )
            assert pb0.status_code == 200
            assert pb0.json()["data"]["status"] == "PROCESSED"

            # 5. Submit resting BUY LIMIT @ 1480.00 attached to session (no immediate fill)
            ord_res = client.post(
                "/api/v1/orders",
                headers={"Idempotency-Key": f"p3-e2e-{uuid.uuid4()}"},
                json={
                    "account_id": account_id,
                    "instrument_id": inst_id,
                    "paper_session_id": sess_id,
                    "side": "BUY",
                    "order_type": "LIMIT",
                    "time_in_force": "GTC",
                    "quantity": "10",
                    "limit_price": "1480.00",
                    "reference_timeframe": "1d",
                    "eligible_after_ts": bars[0]["bar_timestamp"],
                    "simulate_fill": False,
                },
            )
            assert ord_res.status_code == 201
            ord_data = ord_res.json()["data"]
            assert ord_data["status"] == "ACKNOWLEDGED"
            order_id = ord_data["id"]

            # 6. Ingest bar 1 and process pending bars (low 1475 <= limit 1480 -> fills @ 1480!)
            ing2_res = client.post(
                "/api/v1/market-data/ingest",
                json={
                    "instrument_id": inst_id,
                    "provider": "csv",
                    "timeframe": "1d",
                    "csv_text": (
                        "timestamp,open,high,low,close,volume\n"
                        "2026-06-16T15:30:00+05:30,1505.00,1510.00,1475.00,1485.00,5000\n"
                    ),
                },
            )
            assert ing2_res.status_code == 200
            assert ing2_res.json()["data"]["bars_inserted"] == 1

            bars2_res = client.get(f"/api/v1/market-data/bars?instrument_id={inst_id}&timeframe=1d")
            bars2 = sorted(bars2_res.json()["data"], key=lambda b: b["bar_timestamp"])

            pp_res = client.post(
                f"/api/v1/paper-trading/sessions/{sess_id}/process-pending",
                json={"as_of_utc": bars2[-1]["bar_timestamp"]},
            )
            assert pp_res.status_code == 200
            assert len(pp_res.json()["data"]) == 1
            assert pp_res.json()["data"][0]["orders_filled"] == 1

            detail_res = client.get(f"/api/v1/orders/{order_id}")
            assert detail_res.status_code == 200
            assert detail_res.json()["data"]["order"]["status"] == "FILLED"
            assert len(detail_res.json()["data"]["fills"]) == 1

            # 7. Pause -> Resume -> Stop session
            assert (
                client.post(
                    f"/api/v1/paper-trading/sessions/{sess_id}/pause",
                    json={"reason": "E2E pause"},
                ).json()["data"]["status"]
                == "PAUSED"
            )
            assert (
                client.post(
                    f"/api/v1/paper-trading/sessions/{sess_id}/resume",
                    json={"reason": "E2E resume"},
                ).json()["data"]["status"]
                == "RUNNING"
            )
            assert (
                client.post(
                    f"/api/v1/paper-trading/sessions/{sess_id}/stop",
                    json={"reason": "E2E done", "cancel_open_orders": True},
                ).json()["data"]["status"]
                == "STOPPED"
            )

            # 8. Events log and Reconciliation verify clean balanced ledger
            evts_res = client.get(f"/api/v1/paper-trading/sessions/{sess_id}/events")
            assert evts_res.status_code == 200
            assert len(evts_res.json()["data"]) >= 5

            rec_res = client.post(f"/api/v1/paper-trading/reconciliation/{account_id}")
            assert rec_res.status_code == 200
            assert rec_res.json()["data"]["status"] == "BALANCED"
            assert rec_res.json()["data"]["discrepancy_count"] == 0
            assert rec_res.json()["data"]["reserved_cash"] == "0"
    finally:
        if sqlite_engine is not None:
            sqlite_engine.dispose()
