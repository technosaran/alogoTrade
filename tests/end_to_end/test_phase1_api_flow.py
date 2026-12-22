"""End-to-end HTTP API tests for Phase 1 core trading engine endpoints."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
import tempfile
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.api.main import create_app
from backend.core.config import Settings
from backend.storage.base import Base


def test_phase1_full_http_flow_uses_string_decimals_and_balances_ledger() -> None:
    """Exercise full Phase 1 API flow: instrument -> CSV -> account -> order -> trial balance."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        db_url = f"sqlite+pysqlite:///{Path(tmp_dir) / 'api_e2e.db'}"
        engine = create_engine(db_url, connect_args={"check_same_thread": False})
        try:
            Base.metadata.create_all(engine)
            session_factory = sessionmaker(bind=engine, autocommit=False, autoflush=False)

            settings = Settings(
                _env_file=None,
                APP_ENV="test",
                TRADING_MODE="paper",
                LIVE_TRADING_ENABLED=False,
                DATABASE_URL="postgresql+psycopg://quant_user:secret@127.0.0.1:5432/quant_trading",
            )
            app = create_app(settings)

            with TestClient(app) as client:
                # Bind test SQLAlchemy session factory to app.state.db_manager
                app.state.db_manager.get_engine = lambda: engine
                app.state.db_manager.get_session_factory = lambda: session_factory

                # 1. Float inputs must be rejected (422)
                bad_inst = client.post(
                    "/api/v1/instruments",
                    json={
                        "symbol": "TCS",
                        "exchange": "NSE",
                        "region": "INDIA",
                        "asset_class": "EQUITY",
                        "currency": "INR",
                        "tick_size": 0.05,
                        "lot_size": "1",
                        "calendar_code": "NSE_CASH",
                    },
                )
                assert bad_inst.status_code == 422

                # 2. Register instrument with string-encoded Decimal
                inst_resp = client.post(
                    "/api/v1/instruments",
                    json={
                        "symbol": "TCS",
                        "exchange": "NSE",
                        "region": "INDIA",
                        "asset_class": "EQUITY",
                        "currency": "INR",
                        "tick_size": "0.05",
                        "lot_size": "1",
                        "calendar_code": "NSE_CASH",
                    },
                )
                assert inst_resp.status_code == 201
                inst_data = inst_resp.json()["data"]
                assert inst_data["tick_size"] == "0.05"
                inst_id = inst_data["id"]

                # 3. Ingest fresh intraday 1m CSV market bar on today's IST date
                now_ist = datetime.now(ZoneInfo("Asia/Kolkata"))
                midnight_ist = now_ist.replace(hour=0, minute=0, second=0, microsecond=0)
                recent_dt = max(now_ist - timedelta(minutes=5), midnight_ist).astimezone(UTC)
                recent_ts = recent_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
                csv_body = (
                    "timestamp,open,high,low,close,volume\n"
                    f"{recent_ts},3900.00,3950.00,3880.00,3920.00,50000\n"
                )
                ingest_1 = client.post(
                    "/api/v1/market-data/ingest",
                    json={
                        "instrument_id": inst_id,
                        "provider": "csv",
                        "timeframe": "1m",
                        "csv_text": csv_body,
                    },
                )
                assert ingest_1.status_code == 200
                assert ingest_1.json()["data"]["bars_inserted"] == 1

                # Duplicate ingestion skips existing timestamp
                ingest_2 = client.post(
                    "/api/v1/market-data/ingest",
                    json={
                        "instrument_id": inst_id,
                        "provider": "csv",
                        "timeframe": "1m",
                        "csv_text": csv_body,
                    },
                )
                assert ingest_2.status_code == 200
                assert ingest_2.json()["data"]["bars_inserted"] == 0
                assert ingest_2.json()["data"]["bars_skipped"] == 1

                # 4. Create account & update risk policy (disable market-hours lock for 24/7 test)
                acct_resp = client.post(
                    "/api/v1/portfolio/accounts",
                    json={"name": "paper-main", "base_currency": "INR", "initial_cash": "250000"},
                )
                assert acct_resp.status_code == 201
                acct_data = acct_resp.json()["data"]
                assert acct_data["cash_balance"] == "250000"
                acct_id = acct_data["account_id"]

                policy_resp = client.put(
                    "/api/v1/risk/policy",
                    json={
                        "max_order_notional": "100000",
                        "max_position_pct": "0.5",
                        "max_daily_loss": "25000",
                        "max_open_orders": 10,
                        "enforce_market_hours": False,
                    },
                )
                assert policy_resp.status_code == 200

                # 5. Live environment must be forbidden (403)
                live_attempt = client.post(
                    "/api/v1/orders",
                    headers={"Idempotency-Key": "live-nope-1"},
                    json={
                        "account_id": acct_id,
                        "instrument_id": inst_id,
                        "side": "BUY",
                        "order_type": "MARKET",
                        "quantity": "10",
                        "environment": "LIVE",
                    },
                )
                assert live_attempt.status_code == 403
                assert live_attempt.json()["error"]["code"] == "LIVE_TRADING_DISABLED"

                # 6. Submit valid BUY MARKET order -> FILLED + double-entry balanced
                order_payload = {
                    "account_id": acct_id,
                    "instrument_id": inst_id,
                    "side": "BUY",
                    "order_type": "MARKET",
                    "quantity": "10",
                    "environment": "PAPER",
                }
                order_resp = client.post(
                    "/api/v1/orders",
                    headers={"Idempotency-Key": "buy-tcs-1"},
                    json=order_payload,
                )
                assert order_resp.status_code == 201
                order_data = order_resp.json()["data"]
                assert order_data["status"] == "FILLED"
                assert isinstance(order_data["filled_quantity"], str)
                assert order_data["filled_quantity"] == "10"

                # Idempotent replay returns 200
                replay_resp = client.post(
                    "/api/v1/orders",
                    headers={"Idempotency-Key": "buy-tcs-1"},
                    json=order_payload,
                )
                assert replay_resp.status_code == 200
                assert replay_resp.json()["data"]["idempotent_replay"] is True

                # Inspect order detail, trial balance, ledger, fee schedules, and audit events
                detail_resp = client.get(f"/api/v1/orders/{order_data['id']}")
                assert detail_resp.status_code == 200
                detail = detail_resp.json()["data"]
                assert len(detail["transitions"]) >= 4
                assert len(detail["fills"]) == 1
                assert detail["fills"][0]["fees_are_estimate"] is True

                trial_resp = client.get(f"/api/v1/portfolio/accounts/{acct_id}/trial-balance")
                assert trial_resp.status_code == 200
                assert trial_resp.json()["data"]["is_balanced"] is True

                ledger_resp = client.get(f"/api/v1/portfolio/accounts/{acct_id}/ledger")
                assert ledger_resp.status_code == 200
                assert len(ledger_resp.json()["data"]) >= 3

                fees_resp = client.get("/api/v1/fee-schedules")
                assert fees_resp.status_code == 200
                assert len(fees_resp.json()["data"]) == 3

                audit_resp = client.get("/api/v1/audit-events")
                assert audit_resp.status_code == 200
                assert len(audit_resp.json()["data"]) >= 4

                # 2027 calendar status fails closed; manual import produces USER_ATTESTED only
                cal_list = client.get("/api/v1/calendars")
                assert cal_list.status_code == 200
                assert any(
                    c["verification_status"] == "SAMPLE_DEFAULT" for c in cal_list.json()["data"]
                )

                cal_2027_before = client.get(
                    "/api/v1/calendars/NSE_CASH/status?at=2027-01-04T04:00:00Z"
                )
                assert cal_2027_before.status_code == 200
                assert cal_2027_before.json()["data"]["is_open"] is False
                assert cal_2027_before.json()["data"]["coverage_known"] is False

                digest = "e" * 64
                imp_resp = client.post(
                    "/api/v1/calendars/NSE_CASH/import",
                    json={
                        "format": "json",
                        "payload_text": (
                            '[{"session_date":"2027-01-26","name":"Republic Day",'
                            '"override_type":"HOLIDAY"}]'
                        ),
                        "version": "2027.1",
                        "coverage_start_date": "2027-01-01",
                        "coverage_end_date": "2027-12-31",
                        "source_name": "NSE Official Holiday Circular 2027",
                        "source_url": "https://www.nseindia.com/holidays",
                        "document_reference": "NSE/2027/01",
                        "source_document_checksum": digest,
                        "actor": "e2e-operator",
                    },
                )
                assert imp_resp.status_code == 200
                assert imp_resp.json()["data"]["verification_status"] == "USER_ATTESTED"
                assert imp_resp.json()["data"]["is_verified"] is False

                # USER_ATTESTED must STILL fail closed when require_verified=true
                cal_2027_attested = client.get(
                    "/api/v1/calendars/NSE_CASH/status?at=2027-01-04T04:00:00Z&require_verified=true"
                )
                assert cal_2027_attested.status_code == 200
                assert cal_2027_attested.json()["data"]["is_open"] is False
                assert cal_2027_attested.json()["data"]["verified_for_market_hours"] is False

                # Explicitly supported verification workflow grants VERIFIED
                ver_resp = client.post(
                    "/api/v1/calendars/NSE_CASH/verify",
                    json={
                        "expected_version": "2027.1",
                        "coverage_start_date": "2027-01-01",
                        "coverage_end_date": "2027-12-31",
                        "verification_method": "OFFICIAL_DOCUMENT_CHECKSUM",
                        "source_name": "NSE Official Holiday Circular 2027",
                        "source_url": "https://www.nseindia.com/holidays",
                        "document_reference": "NSE/2027/01",
                        "source_document_checksum": digest,
                        "verified_by": "e2e-reviewer",
                        "reason": "Verified SHA-256 of official NSE 2027 holiday circular",
                    },
                )
                assert ver_resp.status_code == 200
                assert ver_resp.json()["data"]["verification_status"] == "VERIFIED"

                cal_2027_after = client.get(
                    "/api/v1/calendars/NSE_CASH/status?at=2027-01-04T04:00:00Z&require_verified=true"
                )
                assert cal_2027_after.status_code == 200
                assert cal_2027_after.json()["data"]["is_open"] is True
                assert cal_2027_after.json()["data"]["verified_for_market_hours"] is True

                hist_resp = client.get("/api/v1/calendars/NSE_CASH/history")
                assert hist_resp.status_code == 200
                assert [h["new_status"] for h in hist_resp.json()["data"][:2]] == [
                    "VERIFIED",
                    "USER_ATTESTED",
                ]
        finally:
            engine.dispose()
