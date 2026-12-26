"""End-to-end API workflow tests for Phase 8 market data & exchange infrastructure."""

from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from backend.api.main import create_app
from backend.core.config import Settings
from backend.storage.base import Base
import backend.storage.models  # noqa: F401


def _run_with_client(tmp_path: Path, fn: Callable[[TestClient], None]) -> None:
    db_file = tmp_path / "phase8_e2e.sqlite"
    engine = create_engine(
        f"sqlite+pysqlite:///{db_file}",
        connect_args={"check_same_thread": False},
        future=True,
    )

    @event.listens_for(engine, "connect")
    def _enable_fk(dbapi_conn: Any, _conn_record: Any) -> None:
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True)
    test_settings = Settings(
        _env_file=None,
        APP_ENV="test",
        TRADING_MODE="paper",
        LIVE_TRADING_ENABLED=False,
        DATABASE_URL="postgresql+psycopg://quant_user:secret@127.0.0.1:5432/quant_trading",
    )
    app = create_app(test_settings)
    with TestClient(app) as client:
        app.state.db_manager.get_engine = lambda: engine
        app.state.db_manager.get_session_factory = lambda: session_factory
        fn(client)
    engine.dispose()


def test_phase8_market_data_api_end_to_end(tmp_path: Path) -> None:
    def _verify(client: TestClient) -> None:
        # 1. Provider catalog & passive health check
        prov_resp = client.get("/api/v1/market-data/providers")
        assert prov_resp.status_code == 200
        prov_names = {p["provider_name"] for p in prov_resp.json()["data"]}
        assert {"local_csv", "nse_bhavcopy_csv", "stooq_eod"} <= prov_names

        health_resp = client.get("/api/v1/market-data/providers/health")
        assert health_resp.status_code == 200
        assert all(h["is_available"] for h in health_resp.json()["data"])

        # 2. Register NSE instrument + search + provider mapping
        inst_resp = client.post(
            "/api/v1/instruments",
            json={
                "symbol": "INFY",
                "exchange": "NSE",
                "region": "INDIA",
                "asset_class": "EQUITY",
                "currency": "INR",
                "tick_size": "0.05",
                "lot_size": "1",
                "calendar_code": "NSE_CASH",
                "isin": "INE009A01021",
            },
        )
        assert inst_resp.status_code == 201
        inst_id = inst_resp.json()["data"]["id"]

        search_resp = client.get("/api/v1/instruments?query=INFY&active_only=false")
        assert search_resp.status_code == 200
        assert len(search_resp.json()["data"]) == 1

        map_resp = client.post(
            f"/api/v1/instruments/{inst_id}/provider-mappings",
            json={"provider": "stooq_eod", "provider_symbol": "infy.in"},
        )
        assert map_resp.status_code == 201

        res_resp = client.get(
            "/api/v1/instruments/provider-mappings/resolve"
            "?provider=stooq_eod&provider_symbol=infy.in"
        )
        assert res_resp.status_code == 200
        assert res_resp.json()["data"]["instrument"]["symbol"] == "INFY"

        # 3. Calendar overrides endpoint (Diwali Muhurat sample)
        ov_resp = client.get("/api/v1/calendars/NSE_CASH/overrides")
        assert ov_resp.status_code == 200
        assert any(o["override_type"] == "SPECIAL_SESSION" for o in ov_resp.json()["data"])

        # 4. Ingest NSE Bhavcopy CSV + trigger bar conflict detection
        bhav_csv = (
            "SYMBOL,SERIES,OPEN,HIGH,LOW,CLOSE,TOTTRDQTY,TIMESTAMP\n"
            "INFY,EQ,1800,1820,1790,1800,5000,08-JAN-2026\n"
            "INFY,EQ,1800,1810,1780,1800,5100,09-JAN-2026\n"
            "INFY,EQ,900,915,890,900,10200,12-JAN-2026\n"
        )
        ing_resp = client.post(
            "/api/v1/market-data/ingest",
            json={"instrument_id": inst_id, "provider": "nse_bhavcopy_csv", "csv_text": bhav_csv},
        )
        assert ing_resp.status_code == 200
        assert ing_resp.json()["data"]["bars_inserted"] == 3
        assert ing_resp.json()["data"]["raw_payload_checksum_sha256"]

        conflict_csv = (
            "SYMBOL,SERIES,OPEN,HIGH,LOW,CLOSE,TOTTRDQTY,TIMESTAMP\n"
            "INFY,EQ,1800,1850,1790,1844,5000,08-JAN-2026\n"
        )
        ing_conflict = client.post(
            "/api/v1/market-data/ingest",
            json={
                "instrument_id": inst_id,
                "provider": "nse_bhavcopy_csv",
                "csv_text": conflict_csv,
            },
        )
        assert ing_conflict.status_code == 200
        assert ing_conflict.json()["data"]["bars_conflicted"] == 1

        # 5. Corporate action reconcile + record SPLIT + adjusted-bars view
        rec_resp = client.post(
            f"/api/v1/market-data/corporate-actions/reconcile?instrument_id={inst_id}&timeframe=1d"
        )
        assert rec_resp.status_code == 200
        assert any(
            d["discrepancy_type"] == "MISSING_CORPORATE_ACTION" for d in rec_resp.json()["data"]
        )

        ca_resp = client.post(
            "/api/v1/market-data/corporate-actions",
            json={
                "instrument_id": inst_id,
                "action_type": "SPLIT",
                "ex_date": "2026-01-12",
                "ratio": "2",
                "cash_amount": "0",
                "note": "2:1 split",
            },
        )
        assert ca_resp.status_code == 201
        assert ca_resp.json()["data"]["verification_status"] == "UNVERIFIED_MANUAL"

        # Default VERIFIED_ONLY fails closed on manual actions
        adj_strict = client.get(
            f"/api/v1/market-data/adjusted-bars?instrument_id={inst_id}&timeframe=1d"
        )
        assert adj_strict.status_code == 200
        assert adj_strict.json()["data"]["eligibility_policy"] == "VERIFIED_ONLY"
        assert adj_strict.json()["data"]["cutoff_mode"] == "CURRENT_RETROSPECTIVE"
        assert len(adj_strict.json()["data"]["applied_actions"]) == 0
        assert len(adj_strict.json()["data"]["excluded_actions"]) == 1
        assert Decimal(adj_strict.json()["data"]["bars"][0]["adjusted_close"]) == Decimal("1800")

        # Point-in-time cutoff up to 2026-01-09 excludes future 2026-01-12 split even when opted in
        adj_pit = client.get(
            f"/api/v1/market-data/adjusted-bars?instrument_id={inst_id}&timeframe=1d"
            "&end=2026-01-09T23:59:59Z&cutoff_mode=POINT_IN_TIME"
            "&eligibility_policy=INCLUDE_UNVERIFIED&include_unverified=true"
        )
        assert adj_pit.status_code == 200
        assert adj_pit.json()["data"]["is_point_in_time_safe"] is True
        assert len(adj_pit.json()["data"]["applied_actions"]) == 0
        assert Decimal(adj_pit.json()["data"]["bars"][0]["adjusted_close"]) == Decimal("1800")

        # RIGHTS without N/R and without explicit ratio fails closed (422)
        bad_rights = client.post(
            "/api/v1/market-data/corporate-actions",
            json={
                "instrument_id": inst_id,
                "action_type": "RIGHTS",
                "ex_date": "2026-01-14",
                "subscription_price": "750",
            },
        )
        assert bad_rights.status_code in {400, 422}

        # Explicit exploratory opt-in applies manual split with provenance
        adj_resp = client.get(
            f"/api/v1/market-data/adjusted-bars?instrument_id={inst_id}&timeframe=1d"
            "&eligibility_policy=INCLUDE_UNVERIFIED&include_unverified=true"
        )
        assert adj_resp.status_code == 200
        assert adj_resp.json()["data"]["is_verified_adjustment"] is False
        bars_adj = adj_resp.json()["data"]["bars"]
        assert Decimal(bars_adj[0]["raw_close"]) == Decimal("1800")
        assert Decimal(bars_adj[0]["adjusted_close"]) == Decimal("900")

        # 6. Snapshot, runs, events, dashboard
        snap_resp = client.post(
            f"/api/v1/market-data/quality/snapshot?instrument_id={inst_id}&timeframe=1d"
        )
        assert snap_resp.status_code == 200
        assert snap_resp.json()["data"]["conflicted_event_count"] == 1

        dash_resp = client.get("/api/v1/market-data/dashboard?timeframe=1d")
        assert dash_resp.status_code == 200
        assert dash_resp.json()["data"]["instrument_count"] == 1
        assert len(dash_resp.json()["data"]["recent_runs"]) >= 2
        assert len(dash_resp.json()["data"]["recent_quality_events"]) >= 2

        # 7. Lifecycle update (SUSPENDED) updates instrument cleanly
        lc_resp = client.post(
            f"/api/v1/instruments/{inst_id}/lifecycle",
            json={"lifecycle_status": "SUSPENDED", "reason": "Trading halt test"},
        )
        assert lc_resp.status_code == 200
        assert lc_resp.json()["data"]["lifecycle_status"] == "SUSPENDED"
        assert lc_resp.json()["data"]["is_active"] is False

        # 8. Rights TERP via API + research dataset adjustment derivation + adjusted indicators
        rights_resp = client.post(
            "/api/v1/market-data/corporate-actions",
            json={
                "instrument_id": inst_id,
                "action_type": "RIGHTS",
                "ex_date": "2026-01-13",
                "subscription_price": "800",
                "rights_existing_shares": "4",
                "rights_new_shares": "1",
                "note": "1-for-4 rights @ 800",
            },
        )
        assert rights_resp.status_code == 201
        rights_data = rights_resp.json()["data"]
        assert Decimal(rights_data["subscription_price"]) == Decimal("800")

        ds_resp = client.post(
            "/api/v1/research/datasets/import",
            json={
                "instrument_id": inst_id,
                "timeframe": "1d",
                "csv_text": (
                    "timestamp,open,high,low,close,volume\n"
                    "2026-01-08,1800,1810,1790,1800,1000\n"
                    "2026-01-09,1805,1820,1795,1800,1100\n"
                    "2026-01-12,900,910,890,900,1500\n"
                    "2026-01-13,880,890,870,880,1400\n"
                    "2026-01-14,885,895,875,890,1300\n"
                ),
                "source": "local_csv",
            },
        )
        assert ds_resp.status_code == 201
        raw_ds_id = ds_resp.json()["data"]["dataset"]["id"]

        adj_ds_resp = client.post(
            f"/api/v1/research/datasets/{raw_ds_id}/adjust",
            json={
                "eligibility_policy": "INCLUDE_UNVERIFIED",
                "include_unverified": True,
                "include_dividend_adjustments": True,
            },
        )
        assert adj_ds_resp.status_code == 201
        adj_ds = adj_ds_resp.json()["data"]["dataset"]
        assert adj_ds["is_adjusted"] is True
        assert adj_ds["parent_dataset_id"] == raw_ds_id
        assert adj_ds["adjustment_metadata_json"]["is_verified_adjustment"] is False
        assert len(adj_ds["adjustment_metadata_json"]["applied_ca_ids"]) == 2

        ind_resp = client.get(
            f"/api/v1/research/indicators?dataset_id={raw_ds_id}&indicators=sma&sma_period=2"
            "&adjustment_mode=CA_ADJUSTED&eligibility_policy=INCLUDE_UNVERIFIED"
            "&include_unverified_ca=true"
        )
        assert ind_resp.status_code == 200
        ind_prov = ind_resp.json()["data"]["adjustment_provenance"]
        assert ind_prov["is_verified_adjustment"] is False
        assert len(ind_prov["applied_ca_ids"]) == 2

        # 9. Research backtest with RIGHTS requires explicit rights_entitlement_policy
        bt_missing_rpol = client.post(
            "/api/v1/research/backtests",
            json={
                "dataset_id": raw_ds_id,
                "strategy_id": "sma_crossover",
                "strategy_params": {"fast_period": 2, "slow_period": 3},
                "initial_capital": "100000",
                "gap_policy": "ALLOW_GAPS_EXPLICIT",
                "adjustment_mode": "CA_ADJUSTED",
                "ca_eligibility_policy": "INCLUDE_UNVERIFIED",
                "include_unverified_ca": True,
            },
        )
        assert bt_missing_rpol.status_code in {400, 422}

        bt_r_exp = client.post(
            "/api/v1/research/backtests",
            json={
                "dataset_id": raw_ds_id,
                "strategy_id": "sma_crossover",
                "strategy_params": {"fast_period": 2, "slow_period": 3},
                "initial_capital": "100000",
                "gap_policy": "ALLOW_GAPS_EXPLICIT",
                "adjustment_mode": "CA_ADJUSTED",
                "ca_eligibility_policy": "INCLUDE_UNVERIFIED",
                "include_unverified_ca": True,
                "rights_entitlement_policy": "EXPIRE",
            },
        )
        assert bt_r_exp.status_code == 201
        bt_data = bt_r_exp.json()["data"]
        assert bt_data["metrics"]["dividends_received"] == "0"
        assert bt_data["metrics"]["rights_sale_proceeds"] == "0"
        assert bt_data["assumptions"]["rights_entitlement_policy"] == "EXPIRE"

        # 10. Paper Portfolio RIGHTS endpoint respects idempotency and audit reconciliation
        acct_resp = client.post(
            "/api/v1/portfolio/accounts",
            json={
                "name": "p8-rights-e2e-acct",
                "base_currency": "INR",
                "initial_cash": "50000",
                "reporting_timezone": "Asia/Kolkata",
            },
        )
        assert acct_resp.status_code == 201
        acct_id = acct_resp.json()["data"]["account_id"]

        port_r_resp = client.post(
            f"/api/v1/portfolio/accounts/{acct_id}/corporate-actions",
            headers={"Idempotency-Key": "e2e-rights-ignore-1"},
            json={
                "instrument_id": inst_id,
                "action_type": "RIGHTS",
                "ex_date": "2026-01-13",
                "ratio": "0.25",
                "rights_policy": "IGNORE",
                "subscription_price": "800",
            },
        )
        assert port_r_resp.status_code == 201
        assert port_r_resp.json()["data"]["rights_policy"] == "IGNORE"
        assert port_r_resp.json()["data"]["applied_cash_amount"] == "0"

        recon_resp = client.post(f"/api/v1/paper-trading/reconciliation/{acct_id}")
        assert recon_resp.status_code == 200
        assert recon_resp.json()["data"]["discrepancy_count"] == 0

    _run_with_client(tmp_path, _verify)
