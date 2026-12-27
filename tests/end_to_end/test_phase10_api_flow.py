"""End-to-end HTTP API flow tests for Phase 10 Portfolio Construction & Rebalancing."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
import uuid

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from backend.api.main import create_app
from backend.core.config import Settings
from backend.core.domain import AssetClass, MarketRegion
from backend.market_data.calendars import MarketCalendarService
from backend.market_data.ingestion import MarketDataIngestionService
from backend.market_data.instruments import InstrumentService
from backend.market_data.providers.csv_provider import CsvMarketDataProvider
from backend.storage.base import Base
import backend.storage.models  # noqa: F401


def test_phase10_portfolio_construction_api_end_to_end(tmp_path: Path) -> None:
    db_file = tmp_path / "phase10_e2e.sqlite"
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

        with session_factory() as setup_sess:
            MarketCalendarService().seed_defaults(setup_sess)
            setup_sess.commit()

        # 1. Register two NSE instruments with sectors
        inst_ids: list[str] = []
        for sym, sec in (("TCS", "IT"), ("RELIANCE", "ENERGY")):
            resp = client.post(
                "/api/v1/instruments",
                json={
                    "symbol": sym,
                    "exchange": "NSE",
                    "region": MarketRegion.INDIA.value,
                    "asset_class": AssetClass.EQUITY.value,
                    "currency": "INR",
                    "tick_size": "0.05",
                    "lot_size": "1",
                    "calendar_code": "NSE_CASH",
                },
            )
            assert resp.status_code == 201
            iid = resp.json()["data"]["id"]
            inst_ids.append(iid)
            cls_r = client.patch(
                f"/api/v1/instruments/{iid}/classification",
                json={"sector": sec, "industry": sec, "source": "e2e-p10"},
            )
            assert cls_r.status_code == 200

        # 2. Seed 45 NSE trading days at 10:00 UTC (15:30 IST)
        trading_dates: list[date] = []
        probe = date(2026, 1, 2)
        while len(trading_dates) < 45:
            if probe.weekday() < 5 and probe != date(2026, 1, 26):
                trading_dates.append(probe)
            probe += timedelta(days=1)

        with session_factory() as bar_sess:
            inst_svc = InstrumentService()
            ing_svc = MarketDataIngestionService(inst_svc)
            for idx_i, iid_str in enumerate(inst_ids):
                inst_obj = inst_svc.get_instrument(bar_sess, uuid.UUID(iid_str))
                lines = ["timestamp,open,high,low,close,volume"]
                px = 1000.0 + idx_i * 500.0
                for d_i, d_val in enumerate(trading_dates):
                    px = px * (1.0 + 0.002 * ((d_i % 5) - 1.5 + idx_i * 0.4))
                    dt = datetime(d_val.year, d_val.month, d_val.day, 10, 0, tzinfo=UTC)
                    lines.append(
                        f"{dt.isoformat()},{px:.4f},{px + 5:.4f},{px - 5:.4f},{px:.4f},50000"
                    )
                batch = CsvMarketDataProvider().parse_csv_text(
                    "\n".join(lines), inst_svc.to_spec(inst_obj), timeframe="1d"
                )
                ing_svc.ingest_batch(bar_sess, inst_obj.id, batch, ingest_actor="e2e-p10")
            bar_sess.commit()

        # 3. Create paper account
        acct_resp = client.post(
            "/api/v1/portfolio/accounts",
            json={
                "name": "Phase10-E2E-Acct",
                "base_currency": "INR",
                "initial_cash": "100000",
                "reporting_timezone": "Asia/Kolkata",
            },
        )
        assert acct_resp.status_code == 201
        acct_id = acct_resp.json()["data"]["account_id"]

        # 4. Save versioned config
        cfg_put = client.put(
            f"/api/v1/portfolio-construction/accounts/{acct_id}/configs",
            json={"name": "E2E-Config", "cash_reserve_pct": "0.10"},
        )
        assert cfg_put.status_code == 200
        assert cfg_put.json()["data"]["version"] == 1

        # 5. Execute reproducible construction run (idempotent)
        eval_ts = datetime(
            trading_dates[-1].year,
            trading_dates[-1].month,
            trading_dates[-1].day,
            11,
            0,
            tzinfo=UTC,
        )
        run_payload = {
            "run_name": "E2E RP",
            "constituents": [
                {"instrument_id": inst_ids[0], "strategy_id": "strat_a"},
                {"instrument_id": inst_ids[1], "strategy_id": "strat_b"},
            ],
            "optimization_method": "RISK_PARITY",
            "cash_reserve_pct": "0.10",
            "max_position_pct": "0.60",
            "max_sector_pct": "0.70",
            "as_of_utc": eval_ts.isoformat(),
            "idempotency_key": "e2e-p10-run-1",
        }
        run_resp = client.post(
            f"/api/v1/portfolio-construction/accounts/{acct_id}/runs", json=run_payload
        )
        assert run_resp.status_code == 201
        run_data = run_resp.json()["data"]
        assert run_data["solver_status"] == "CONVERGED"
        assert Decimal(str(run_data["cash_weight_pct"])) == Decimal("10")

        # 6. Compare all optimizers
        comp_resp = client.post(
            f"/api/v1/portfolio-construction/accounts/{acct_id}/compare",
            json={
                "constituents": [
                    {"instrument_id": inst_ids[0]},
                    {"instrument_id": inst_ids[1]},
                ],
                "cash_reserve_pct": "0.10",
                "max_position_pct": "0.60",
                "max_sector_pct": "0.70",
                "as_of_utc": eval_ts.isoformat(),
            },
        )
        assert comp_resp.status_code == 200
        assert len(comp_resp.json()["data"]["portfolios"]) >= 5

        # 7. Research-only rebalance preview (0 orders submitted!)
        # Omit as_of_utc so evaluation occurs after account creation deposit timestamp.
        targets = {a["instrument_id"]: a["target_weight"] for a in run_data["allocations"]}
        prev_resp = client.post(
            f"/api/v1/portfolio-construction/accounts/{acct_id}/rebalance/preview",
            json={
                "simulation_name": "E2E Preview",
                "target_weights_by_instrument": targets,
                "cash_reserve_pct": "0.10",
                "max_position_pct": "0.60",
                "max_sector_pct": "0.70",
            },
        )
        assert prev_resp.status_code == 201, prev_resp.text
        assert prev_resp.json()["data"]["orders_submitted"] == 0
        assert prev_resp.json()["data"]["holdings_mutated"] is False

        # 8. Historical rebalancing backtest
        bt_resp = client.post(
            f"/api/v1/portfolio-construction/accounts/{acct_id}/rebalance/backtest",
            json={
                "simulation_name": "E2E Rebal Backtest",
                "instrument_ids": inst_ids,
                "start_date": trading_dates[0].isoformat(),
                "end_date": trading_dates[-1].isoformat(),
                "optimization_method": "MINIMUM_VARIANCE",
                "rebalance_frequency": "MONTHLY",
                "lookback_days": 20,
                "max_position_pct": "0.70",
                "max_sector_pct": "0.80",
                "as_of_utc": eval_ts.isoformat(),
            },
        )
        assert bt_resp.status_code == 201
        assert bt_resp.json()["data"]["is_simulation"] is True
        assert bt_resp.json()["data"]["rebalance_count"] >= 1

        # 9. Risk budget endpoint & simulations list
        rb_resp = client.get(
            f"/api/v1/portfolio-construction/accounts/{acct_id}/risk-budget",
            params={"as_of_utc": eval_ts.isoformat()},
        )
        assert rb_resp.status_code == 200
        sims_resp = client.get(f"/api/v1/portfolio-construction/accounts/{acct_id}/simulations")
        assert sims_resp.status_code == 200
        assert len(sims_resp.json()["data"]) == 2
    engine.dispose()
