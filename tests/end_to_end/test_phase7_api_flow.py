"""End-to-end API flow tests for Phase 7 advanced quantitative research workflows."""

from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
import tempfile
import uuid
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from backend.api.main import create_app
from backend.core.config import Settings
from backend.execution.fees import FeeScheduleService
from backend.market_data.calendars import MarketCalendarService
from backend.storage.base import Base
import backend.storage.models  # noqa: F401


def _seed_csv_rows(session: Session, n_bars: int = 120) -> str:
    cal_svc = MarketCalendarService()
    ist = ZoneInfo("Asia/Kolkata")
    cur_date = datetime(2025, 1, 2, tzinfo=UTC).date()
    lines = ["timestamp,open,high,low,close,volume"]
    added = 0
    while added < n_bars:
        probe_utc = datetime.combine(cur_date, time(10, 30), tzinfo=ist).astimezone(UTC)
        if cal_svc.evaluate_session(session, "NSE_CASH", probe_utc).is_open:
            base = 100.0 + added * 0.9 + (4.0 * ((added % 5) - 2))
            close = Decimal(f"{max(20.0, base):.2f}")
            lines.append(
                f"{cur_date.isoformat()},{close - Decimal('0.5')},{close + Decimal('1.2')},"
                f"{close - Decimal('1.2')},{close},25000"
            )
            added += 1
        cur_date += timedelta(days=1)
    return "\n".join(lines)


def test_phase7_research_api_end_to_end_flow() -> None:
    """Verify Phase 7 regime analysis, 2D sensitivity, WF axes, evaluation, and comparison APIs."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        db_url = f"sqlite+pysqlite:///{Path(tmp_dir) / 'phase7_e2e.db'}"
        engine = create_engine(db_url, connect_args={"check_same_thread": False})
        try:
            Base.metadata.create_all(engine)
            factory = sessionmaker(bind=engine, autocommit=False, autoflush=False)
            with factory() as seed_sess:
                MarketCalendarService().seed_defaults(seed_sess)
                FeeScheduleService().seed_defaults(seed_sess)
                seed_sess.commit()
                csv_text = _seed_csv_rows(seed_sess, 120)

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
                app.state.db_manager.get_session_factory = lambda: factory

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

                ds_res = client.post(
                    "/api/v1/research/datasets/import",
                    json={
                        "instrument_id": inst_id,
                        "timeframe": "1d",
                        "csv_text": csv_text,
                        "source": "e2e_phase7_fixture",
                        "license_note": "E2E deterministic test data",
                    },
                )
                assert ds_res.status_code == 201
                dataset_id = ds_res.json()["data"]["dataset"]["id"]

                # 2D parameter sensitivity
                sens_res = client.post(
                    "/api/v1/research/robustness/sensitivity",
                    json={
                        "name": "API 2D Sensitivity",
                        "dataset_id": dataset_id,
                        "strategy_id": "sma_crossover",
                        "base_params": {"fast_period": 5, "slow_period": 14},
                        "parameter_name": "fast_period",
                        "candidate_values": [3, 5, 7],
                        "secondary_parameter_name": "slow_period",
                        "secondary_candidate_values": [12, 14, 18],
                    },
                )
                assert sens_res.status_code == 200
                sens_data = sens_res.json()["data"]
                assert sens_data["results"]["is_2d_grid"] is True
                assert "heatmap" in sens_data["results"]

                # Walk-Forward with axes
                wf_res = client.post(
                    "/api/v1/research/walk-forward",
                    json={
                        "name": "API WF Axes",
                        "dataset_id": dataset_id,
                        "strategy_id": "sma_crossover",
                        "window_mode": "ROLLING",
                        "train_bars": 35,
                        "val_bars": 12,
                        "test_bars": 12,
                        "step_bars": 12,
                        "purge_bars": 2,
                        "embargo_bars": 1,
                        "axes": [
                            {"name": "fast_period", "values": [3, 5]},
                            {"name": "slow_period", "values": [12, 16]},
                        ],
                        "enforce_non_overlapping_oos": True,
                    },
                )
                assert wf_res.status_code == 200
                assert wf_res.json()["data"]["experiment"]["status"] == "COMPLETED"

                # Unified Strategy Evaluation (Run 1 & Run 2)
                eval1 = client.post(
                    "/api/v1/research/evaluations",
                    json={
                        "name": "API Eval Run 1",
                        "dataset_id": dataset_id,
                        "strategy_id": "sma_crossover",
                        "strategy_params": {"fast_period": 4, "slow_period": 14},
                        "wf_train_bars": 35,
                        "wf_val_bars": 12,
                        "wf_test_bars": 12,
                        "wf_step_bars": 12,
                        "mc_simulations": 60,
                        "bootstrap_resamples": 120,
                        "random_seed": 77,
                        "idempotency_key": f"e2e-eval-1-{uuid.uuid4().hex}",
                    },
                )
                assert eval1.status_code == 200
                eval1_data = eval1.json()["data"]
                assert eval1_data["experiment"]["experiment_type"] == "STRATEGY_EVALUATION"
                rep1_id = eval1_data["evaluation"]["id"]

                eval2 = client.post(
                    "/api/v1/research/evaluations",
                    json={
                        "name": "API Eval Run 2",
                        "dataset_id": dataset_id,
                        "strategy_id": "sma_crossover",
                        "strategy_params": {"fast_period": 6, "slow_period": 18},
                        "wf_train_bars": 35,
                        "wf_val_bars": 12,
                        "wf_test_bars": 12,
                        "wf_step_bars": 12,
                        "mc_simulations": 60,
                        "bootstrap_resamples": 120,
                        "random_seed": 77,
                    },
                )
                assert eval2.status_code == 200
                rep2_id = eval2.json()["data"]["evaluation"]["id"]

                # Standalone Regime API + Evaluations list/detail/compare
                reg_res = client.post(
                    "/api/v1/research/regime-analysis",
                    json={
                        "name": "API Regime Attribution",
                        "backtest_run_id": eval1_data["evaluation"]["baseline_backtest_run_id"],
                    },
                )
                assert reg_res.status_code == 200
                assert reg_res.json()["data"]["analysis_type"] == "MARKET_REGIME"

                list_res = client.get("/api/v1/research/evaluations")
                assert list_res.status_code == 200
                assert len(list_res.json()["data"]) >= 2

                det_res = client.get(f"/api/v1/research/evaluations/{rep1_id}")
                assert det_res.status_code == 200
                assert det_res.json()["data"]["evaluation"]["id"] == rep1_id

                cmp_res = client.post(
                    "/api/v1/research/evaluations/compare",
                    json={"evaluation_ids": [rep1_id, rep2_id]},
                )
                assert cmp_res.status_code == 200
                assert len(cmp_res.json()["data"]["evaluations"]) == 2

                # 6. Adversarial negative validation checks (duplicate eval IDs, bad grid axes)
                bad_cmp = client.post(
                    "/api/v1/research/evaluations/compare",
                    json={"evaluation_ids": [rep1_id, rep1_id]},
                )
                assert bad_cmp.status_code == 422

                bad_sens = client.post(
                    "/api/v1/research/robustness/sensitivity",
                    json={
                        "name": "Bad Duplicate Axes",
                        "dataset_id": dataset_id,
                        "strategy_id": "sma_crossover",
                        "base_params": {"fast_period": 5, "slow_period": 14},
                        "parameter_name": "fast_period",
                        "candidate_values": [3, 5],
                        "secondary_parameter_name": "fast_period",
                        "secondary_candidate_values": [7, 9],
                    },
                )
                assert bad_sens.status_code == 422
        finally:
            engine.dispose()
