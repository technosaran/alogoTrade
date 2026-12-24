"""End-to-end HTTP API tests for Phase 5 quantitative research and strategy optimization."""

from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
import tempfile
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from backend.api.main import create_app
from backend.core.config import Settings
from backend.execution.fees import FeeScheduleService
from backend.market_data.calendars import MarketCalendarService
from backend.storage.base import Base


def _synthetic_csv(session: Session, num_bars: int = 75) -> str:
    cal_svc = MarketCalendarService()
    ist = ZoneInfo("Asia/Kolkata")
    rows = ["timestamp,open,high,low,close,volume"]
    cur_date = datetime(2026, 1, 2, tzinfo=UTC).date()
    added = 0
    while added < num_bars:
        probe_utc = datetime.combine(cur_date, time(10, 30), tzinfo=ist).astimezone(UTC)
        if cal_svc.evaluate_session(session, "NSE_CASH", probe_utc).is_open:
            phase = added % 14
            base = Decimal("100") + Decimal(str((phase - 7) * 2 if phase < 7 else (14 - phase) * 2))
            close = base + Decimal("1")
            hi = max(base, close) + Decimal("2")
            lo = min(base, close) - Decimal("2")
            rows.append(f"{cur_date.isoformat()},{base},{hi},{lo},{close},40000")
            added += 1
        cur_date += timedelta(days=1)
    return "\n".join(rows)


def test_phase5_full_http_quant_research_pipeline() -> None:
    """Exercise Phase 5 HTTP APIs end-to-end with strict live-trading safety disabled."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        db_url = f"sqlite+pysqlite:///{Path(tmp_dir) / 'phase5_e2e.db'}"
        engine = create_engine(db_url, connect_args={"check_same_thread": False})
        try:
            Base.metadata.create_all(engine)
            session_factory = sessionmaker(bind=engine, autocommit=False, autoflush=False)
            with session_factory() as seed_sess:
                MarketCalendarService().seed_defaults(seed_sess)
                FeeScheduleService().seed_defaults(seed_sess)
                seed_sess.commit()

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

                inst_resp = client.post(
                    "/api/v1/instruments",
                    json={
                        "symbol": "SBIN",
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

                with session_factory() as cal_sess:
                    csv_payload = _synthetic_csv(cal_sess, 75)
                imp_resp = client.post(
                    "/api/v1/research/datasets/import",
                    json={
                        "instrument_id": inst_id,
                        "timeframe": "1d",
                        "csv_text": csv_payload,
                        "source": "synthetic_e2e_fixture",
                        "license_note": "Synthetic E2E fixture for API testing.",
                    },
                )
                assert imp_resp.status_code == 201
                ds_id = imp_resp.json()["data"]["dataset"]["id"]

                # 1. Walk-Forward
                wf_resp = client.post(
                    "/api/v1/research/walk-forward",
                    json={
                        "name": "E2E-WF",
                        "dataset_id": ds_id,
                        "strategy_id": "sma_crossover",
                        "window_mode": "ROLLING",
                        "train_bars": 20,
                        "val_bars": 10,
                        "test_bars": 10,
                        "step_bars": 10,
                        "purge_bars": 1,
                        "embargo_bars": 1,
                        "warmup_bars": 3,
                        "base_params": {"fast_period": 2, "slow_period": 5},
                        "gap_policy": "REJECT_INCOMPLETE",
                    },
                )
                assert wf_resp.status_code == 200, wf_resp.text
                wf_exp_id = wf_resp.json()["data"]["experiment"]["id"]
                assert (
                    wf_resp.json()["data"]["experiment"]["summary"]["selection_used_oos"] is False
                )

                # 2. Optimization
                opt_resp = client.post(
                    "/api/v1/research/optimize",
                    json={
                        "name": "E2E-OPT",
                        "dataset_id": ds_id,
                        "strategy_id": "sma_crossover",
                        "axes": [
                            {"name": "fast_period", "values": [2, 3]},
                            {"name": "slow_period", "values": [5, 7]},
                        ],
                        "search_method": "GRID",
                        "max_trials": 10,
                        "gap_policy": "ALLOW_GAPS_EXPLICIT",
                    },
                )
                assert opt_resp.status_code == 200
                assert len(opt_resp.json()["data"]["trials"]) == 4

                # 3. Two matched backtest runs for robustness, portfolio, & multi-comparison
                bt1 = client.post(
                    "/api/v1/research/backtests",
                    json={
                        "dataset_id": ds_id,
                        "strategy_id": "sma_crossover",
                        "strategy_params": {"fast_period": 2, "slow_period": 5},
                        "initial_capital": "100000",
                        "slippage_bps": "5",
                        "max_participation_rate": "0.10",
                        "gap_policy": "ALLOW_GAPS_EXPLICIT",
                    },
                )
                bt2 = client.post(
                    "/api/v1/research/backtests",
                    json={
                        "dataset_id": ds_id,
                        "strategy_id": "ema_crossover",
                        "strategy_params": {"fast_period": 2, "slow_period": 6},
                        "initial_capital": "100000",
                        "slippage_bps": "5",
                        "max_participation_rate": "0.10",
                        "gap_policy": "ALLOW_GAPS_EXPLICIT",
                    },
                )
                assert bt1.status_code == 201 and bt2.status_code == 201
                bt1_id = bt1.json()["data"]["id"]
                bt2_id = bt2.json()["data"]["id"]

                # 4. Robustness endpoints
                mc_resp = client.post(
                    "/api/v1/research/robustness/monte-carlo",
                    json={"name": "E2E-MC", "backtest_run_id": bt1_id, "simulations": 100},
                )
                assert mc_resp.status_code == 200

                boot_resp = client.post(
                    "/api/v1/research/robustness/bootstrap",
                    json={"name": "E2E-BOOT", "backtest_run_id": bt1_id, "resamples": 150},
                )
                assert boot_resp.status_code == 200

                sens_resp = client.post(
                    "/api/v1/research/robustness/sensitivity",
                    json={
                        "name": "E2E-SENS",
                        "dataset_id": ds_id,
                        "strategy_id": "sma_crossover",
                        "base_params": {"fast_period": 2, "slow_period": 5},
                        "parameter_name": "fast_period",
                        "candidate_values": [2, 3, 4],
                        "gap_policy": "ALLOW_GAPS_EXPLICIT",
                    },
                )
                assert sens_resp.status_code == 200

                ov_resp = client.post(
                    "/api/v1/research/robustness/overfitting",
                    json={
                        "name": "E2E-OVERFIT",
                        "source_experiment_id": wf_exp_id,
                        "backtest_run_id": bt1_id,
                    },
                )
                assert ov_resp.status_code == 200

                # 5. Portfolio & Execution sensitivity & Multi-criteria comparison
                port_resp = client.post(
                    "/api/v1/research/portfolio-analysis",
                    json={
                        "name": "E2E-PORT",
                        "backtest_run_ids": [bt1_id, bt2_id],
                        "optimization_method": "RISK_PARITY",
                    },
                )
                assert port_resp.status_code == 200
                weights = port_resp.json()["data"]["weights"]
                assert sum(Decimal(v) for v in weights.values()) == Decimal("1.00000000")

                exec_resp = client.post(
                    "/api/v1/research/execution-analysis",
                    json={
                        "name": "E2E-EXEC",
                        "dataset_id": ds_id,
                        "strategy_id": "sma_crossover",
                        "strategy_params": {"fast_period": 2, "slow_period": 5},
                        "slippage_bps_grid": ["0", "10"],
                        "fee_multipliers": ["1.0"],
                        "spread_bps_grid": ["0"],
                        "execution_delay_bars_grid": [0],
                        "gap_policy": "ALLOW_GAPS_EXPLICIT",
                    },
                )
                assert exec_resp.status_code == 200

                comp_resp = client.post(
                    "/api/v1/research/compare-multi",
                    json={"name": "E2E-COMP", "backtest_run_ids": [bt1_id, bt2_id]},
                )
                assert comp_resp.status_code == 200
                assert len(comp_resp.json()["data"]["ranking"]) == 2
                assert comp_resp.json()["data"]["assumption_report"]["assumptions_matched"] is True

                # 6. List, detail, and terminal cancel protection (409 on COMPLETED)
                list_resp = client.get("/api/v1/research/experiments")
                assert list_resp.status_code == 200
                assert len(list_resp.json()["data"]) >= 8

                cancel_done = client.post(f"/api/v1/research/experiments/{wf_exp_id}/cancel")
                assert cancel_done.status_code == 409

                # ASYNC Walk-Forward returns 202 Accepted cleanly and completes cleanly
                async_wf = client.post(
                    "/api/v1/research/walk-forward",
                    json={
                        "name": "E2E-ASYNC-WF",
                        "dataset_id": ds_id,
                        "strategy_id": "sma_crossover",
                        "window_mode": "ROLLING",
                        "train_bars": 20,
                        "val_bars": 10,
                        "test_bars": 10,
                        "step_bars": 10,
                        "base_params": {"fast_period": 2, "slow_period": 5},
                        "execution_mode": "ASYNC",
                    },
                )
                assert async_wf.status_code == 202
                async_exp_id = async_wf.json()["data"]["experiment"]["id"]

                import time as _t

                final_state = "PENDING"
                for _ in range(80):
                    poll_resp = client.get(f"/api/v1/research/experiments/{async_exp_id}")
                    assert poll_resp.status_code == 200
                    final_state = str(poll_resp.json()["data"]["experiment"]["status"])
                    if final_state in {"COMPLETED", "FAILED", "CANCELLED"}:
                        break
                    _t.sleep(0.05)
                assert final_state == "COMPLETED", poll_resp.json()["data"]["experiment"]

                det_resp = client.get(f"/api/v1/research/experiments/{wf_exp_id}")
                assert det_resp.status_code == 200
                assert len(det_resp.json()["data"]["windows"]) >= 1

                rec_resp = client.post("/api/v1/research/experiments/recover")
                assert rec_resp.status_code == 200
                assert rec_resp.json()["data"] == []

                # Verify FX instrument API explicit base/quote metadata enforcement
                fx_bad_missing = client.post(
                    "/api/v1/instruments",
                    json={
                        "symbol": "USDINR_BAD",
                        "exchange": "NSE",
                        "region": "INDIA",
                        "asset_class": "FX",
                        "currency": "INR",
                        "tick_size": "0.0025",
                        "lot_size": "1",
                        "calendar_code": "NSE_CASH",
                    },
                )
                assert fx_bad_missing.status_code == 422

                eq_bad_meta = client.post(
                    "/api/v1/instruments",
                    json={
                        "symbol": "EQ_BAD_META",
                        "exchange": "NSE",
                        "region": "INDIA",
                        "asset_class": "EQUITY",
                        "currency": "INR",
                        "base_currency": "USD",
                        "quote_currency": "INR",
                        "tick_size": "0.05",
                        "lot_size": "1",
                        "calendar_code": "NSE_CASH",
                    },
                )
                assert eq_bad_meta.status_code == 422

                fx_ok = client.post(
                    "/api/v1/instruments",
                    json={
                        "symbol": "USDINR",
                        "exchange": "NSE",
                        "region": "INDIA",
                        "asset_class": "FX",
                        "currency": "INR",
                        "base_currency": "USD",
                        "quote_currency": "INR",
                        "tick_size": "0.0025",
                        "lot_size": "1",
                        "calendar_code": "NSE_CASH",
                    },
                )
                assert fx_ok.status_code == 201
                fx_payload = fx_ok.json()["data"]
                assert fx_payload["base_currency"] == "USD"
                assert fx_payload["quote_currency"] == "INR"

                # Verify live trading kill switch remains permanently false
                health_resp = client.get("/api/v1/health")
                assert health_resp.status_code == 200
                assert health_resp.json()["data"]["live_trading_enabled"] is False
        finally:
            engine.dispose()
