"""End-to-end HTTP API tests for Phase 2 research, indicators, backtesting, and comparison."""

from pathlib import Path
import tempfile

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.api.main import create_app
from backend.core.config import Settings
from backend.storage.base import Base


def test_phase2_full_http_research_and_backtest_comparison_flow() -> None:
    """Exercise full Phase 2 HTTP flow with string Decimals and Phase 1 isolation."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        db_url = f"sqlite+pysqlite:///{Path(tmp_dir) / 'phase2_e2e.db'}"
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
                app.state.db_manager.get_engine = lambda: engine
                app.state.db_manager.get_session_factory = lambda: session_factory

                # 1. Register instrument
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
                    },
                )
                assert inst_resp.status_code == 201
                inst_id = inst_resp.json()["data"]["id"]

                # 2. Import historical dataset CSV
                csv_rows = [
                    "timestamp,open,high,low,close,volume",
                    "2026-01-02,100,102,99,100,20000",
                    "2026-01-05,99,100,97,98,20000",
                    "2026-01-06,97,98,95,96,20000",
                    "2026-01-07,96,97,94,95,20000",
                    "2026-01-08,95,112,94,110,20000",
                    "2026-01-09,112,122,111,120,20000",
                    "2026-01-12,120,121,117,118,20000",
                    "2026-01-13,115,116,79,80,20000",
                    "2026-01-14,82,85,80,83,20000",
                ]
                imp_resp = client.post(
                    "/api/v1/research/datasets/import",
                    json={
                        "instrument_id": inst_id,
                        "timeframe": "1d",
                        "csv_text": "\n".join(csv_rows),
                    },
                )
                assert imp_resp.status_code == 201
                ds_id = imp_resp.json()["data"]["dataset"]["id"]
                assert imp_resp.json()["data"]["dataset"]["version"] == 1
                assert imp_resp.json()["data"]["dataset"]["status"] == "VALID"
                assert imp_resp.json()["data"]["dataset"]["source_timezone"] == "Asia/Kolkata"
                assert imp_resp.json()["data"]["dataset"]["normalized_timezone"] == "UTC"

                # Duplicate identical CSV import is rejected with 409 Conflict
                dup_resp = client.post(
                    "/api/v1/research/datasets/import",
                    json={
                        "instrument_id": inst_id,
                        "timeframe": "1d",
                        "csv_text": "\n".join(csv_rows),
                    },
                )
                assert dup_resp.status_code == 409

                # Gapped CSV -> INCOMPLETE_GAPS, blocked by default unless explicitly allowed
                gap_csv = "\n".join(csv_rows[:4] + csv_rows[5:])
                gap_resp = client.post(
                    "/api/v1/research/datasets/import",
                    json={
                        "instrument_id": inst_id,
                        "timeframe": "1d",
                        "csv_text": gap_csv,
                    },
                )
                assert gap_resp.status_code == 201
                gap_ds_id = gap_resp.json()["data"]["dataset"]["id"]
                assert gap_resp.json()["data"]["dataset"]["status"] == "INCOMPLETE_GAPS"

                gap_blocked = client.post(
                    "/api/v1/research/backtests",
                    json={
                        "dataset_id": gap_ds_id,
                        "strategy_id": "sma_crossover",
                        "strategy_params": {"fast_period": 2, "slow_period": 4},
                        "initial_capital": "100000",
                    },
                )
                assert gap_blocked.status_code == 422

                gap_allowed = client.post(
                    "/api/v1/research/backtests",
                    json={
                        "dataset_id": gap_ds_id,
                        "strategy_id": "sma_crossover",
                        "strategy_params": {"fast_period": 2, "slow_period": 4},
                        "initial_capital": "100000",
                        "gap_policy": "ALLOW_GAPS_EXPLICIT",
                    },
                )
                assert gap_allowed.status_code == 201
                assert gap_allowed.json()["data"]["gap_policy"] == "ALLOW_GAPS_EXPLICIT"

                # Listing, detail, and report endpoints
                assert client.get("/api/v1/research/datasets").status_code == 200
                assert client.get(f"/api/v1/research/datasets/{ds_id}").status_code == 200
                rep_resp = client.get(f"/api/v1/research/datasets/{ds_id}/report")
                assert rep_resp.status_code == 200
                assert len(rep_resp.json()["data"]["bars_preview"]) == 9

                # 3. Indicators endpoint (no NaN, null warm-up)
                ind_resp = client.get(
                    f"/api/v1/research/indicators?dataset_id={ds_id}&indicators=sma,ema,rsi&sma_period=3&ema_period=3&rsi_period=3"
                )
                assert ind_resp.status_code == 200
                assert ind_resp.json()["data"]["series"]["sma_3"][:2] == [None, None]
                assert ind_resp.json()["data"]["series"]["sma_3"][2] is not None

                # 4. Strategy list & validation
                strat_resp = client.get("/api/v1/research/strategies")
                assert strat_resp.status_code == 200
                assert len(strat_resp.json()["data"]) == 5

                val_ok = client.post(
                    "/api/v1/research/strategies/validate",
                    json={
                        "strategy_id": "sma_crossover",
                        "parameters": {"fast_period": 2, "slow_period": 4},
                        "instrument_id": inst_id,
                        "timeframe": "1d",
                    },
                )
                assert val_ok.status_code == 200

                val_bad = client.post(
                    "/api/v1/research/strategies/validate",
                    json={
                        "strategy_id": "sma_crossover",
                        "parameters": {"fast_period": 20, "slow_period": 5},
                    },
                )
                assert val_bad.status_code == 422

                # 5. Run SMA and EMA backtests with identical capital & costs
                bt1 = client.post(
                    "/api/v1/research/backtests",
                    json={
                        "dataset_id": ds_id,
                        "strategy_id": "sma_crossover",
                        "strategy_params": {
                            "fast_period": 2,
                            "slow_period": 4,
                            "allocation_pct": "0.80",
                        },
                        "initial_capital": "100000",
                        "slippage_bps": "5",
                        "max_participation_rate": "0.50",
                    },
                )
                assert bt1.status_code == 201
                run1_id = bt1.json()["data"]["id"]
                assert isinstance(bt1.json()["data"]["final_equity"], str)

                bt2 = client.post(
                    "/api/v1/research/backtests",
                    json={
                        "dataset_id": ds_id,
                        "strategy_id": "ema_crossover",
                        "strategy_params": {
                            "fast_period": 2,
                            "slow_period": 4,
                            "allocation_pct": "0.80",
                        },
                        "initial_capital": "100000",
                        "slippage_bps": "5",
                        "max_participation_rate": "0.50",
                    },
                )
                assert bt2.status_code == 201
                run2_id = bt2.json()["data"]["id"]

                # Inspect run detail, metrics, trades, orders, equity curve, and reproduce
                assert client.get("/api/v1/research/backtests").status_code == 200
                assert client.get(f"/api/v1/research/backtests/{run1_id}").status_code == 200
                assert (
                    client.get(f"/api/v1/research/backtests/{run1_id}/metrics").status_code == 200
                )
                tr_resp = client.get(f"/api/v1/research/backtests/{run1_id}/trades")
                assert tr_resp.status_code == 200
                assert len(tr_resp.json()["data"]) >= 1
                ord_resp = client.get(f"/api/v1/research/backtests/{run1_id}/orders")
                assert ord_resp.status_code == 200
                assert all(o["logical_order_id"] is not None for o in ord_resp.json()["data"])
                assert bt1.json()["data"]["metrics"]["reconciliation_diff"] == "0"
                assert bt1.json()["data"]["gap_policy"] == "REJECT_INCOMPLETE"
                assert bt1.json()["data"]["risk_free_rate"] == "0"
                eq_resp = client.get(f"/api/v1/research/backtests/{run1_id}/equity-curve")
                assert eq_resp.status_code == 200
                assert len(eq_resp.json()["data"]) == 9

                rep_bt = client.post(f"/api/v1/research/backtests/{run1_id}/reproduce")
                assert rep_bt.status_code == 201
                assert rep_bt.json()["data"]["final_equity"] == bt1.json()["data"]["final_equity"]

                # 6. Compare compatible runs -> 200
                cmp_ok = client.post(
                    "/api/v1/research/backtests/compare",
                    json={"run_ids": [run1_id, run2_id]},
                )
                assert cmp_ok.status_code == 200
                assert len(cmp_ok.json()["data"]["runs"]) == 2

                # 7. Compare incompatible capital -> 422
                bt_diff = client.post(
                    "/api/v1/research/backtests",
                    json={
                        "dataset_id": ds_id,
                        "strategy_id": "sma_crossover",
                        "strategy_params": {"fast_period": 2, "slow_period": 4},
                        "initial_capital": "250000",
                        "slippage_bps": "5",
                        "max_participation_rate": "0.50",
                    },
                )
                assert bt_diff.status_code == 201
                cmp_bad = client.post(
                    "/api/v1/research/backtests/compare",
                    json={"run_ids": [run1_id, bt_diff.json()["data"]["id"]]},
                )
                assert cmp_bad.status_code == 422

                # Different risk_free_rate -> 422 comparison rejection
                bt_diff_rf = client.post(
                    "/api/v1/research/backtests",
                    json={
                        "dataset_id": ds_id,
                        "strategy_id": "sma_crossover",
                        "strategy_params": {"fast_period": 2, "slow_period": 4},
                        "initial_capital": "100000",
                        "slippage_bps": "5",
                        "max_participation_rate": "0.50",
                        "risk_free_rate": "0.05",
                    },
                )
                assert bt_diff_rf.status_code == 201
                cmp_rf = client.post(
                    "/api/v1/research/backtests/compare",
                    json={"run_ids": [run1_id, bt_diff_rf.json()["data"]["id"]]},
                )
                assert cmp_rf.status_code == 422

                # Phase 1 paper orders & accounts remain empty/isolated
                assert client.get("/api/v1/orders").json()["data"] == []
                assert client.get("/api/v1/portfolio/accounts").json()["data"] == []

                # Empty, unverified, or self-declared VERIFIED/COMPLETE imports fail (422)
                bad_cal_empty = client.post(
                    "/api/v1/calendars/NSE_CASH/import",
                    json={
                        "format": "json",
                        "payload_text": "[]",
                        "version": "2027.1",
                        "coverage_start_date": "2027-01-01",
                        "coverage_end_date": "2027-12-31",
                        "source_name": "NSE Circular",
                    },
                )
                assert bad_cal_empty.status_code == 422

                bad_cal_unverified = client.post(
                    "/api/v1/calendars/NSE_CASH/import",
                    json={
                        "format": "json",
                        "payload_text": '[{"session_date":"2027-01-26","name":"Republic Day"}]',
                        "version": "2027.1",
                        "coverage_start_date": "2027-01-01",
                        "coverage_end_date": "2027-12-31",
                    },
                )
                assert bad_cal_unverified.status_code == 422

                for bypass_field, bypass_val in [
                    ("verification_status", "VERIFIED"),
                    ("completeness_status", "COMPLETE"),
                ]:
                    bypass_resp = client.post(
                        "/api/v1/calendars/NSE_CASH/import",
                        json={
                            "format": "json",
                            "payload_text": '[{"session_date":"2027-01-26","name":"Republic Day"}]',
                            "version": "2027.1",
                            bypass_field: bypass_val,
                            "coverage_start_date": "2027-01-01",
                            "coverage_end_date": "2027-12-31",
                            "source_name": "NSE Circular",
                            "source_url": "https://www.nseindia.com/holidays",
                        },
                    )
                    assert bypass_resp.status_code == 422

                # Corporate actions cannot bypass manual flag (is_manual_override=false -> 422)
                bad_ca_resp = client.post(
                    "/api/v1/research/backtests",
                    json={
                        "dataset_id": ds_id,
                        "strategy_id": "sma_crossover",
                        "strategy_params": {"fast_period": 2, "slow_period": 4},
                        "initial_capital": "100000",
                        "corporate_actions": [
                            {
                                "ex_date": "2026-01-08",
                                "action_type": "SPLIT",
                                "ratio": "2",
                                "source": "claimed_feed",
                                "is_manual_override": False,
                            }
                        ],
                    },
                )
                assert bad_ca_resp.status_code == 422
        finally:
            engine.dispose()
