"""End-to-end API flow test for Phase 9 Portfolio Intelligence & Risk Management."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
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


def test_phase9_portfolio_risk_api_end_to_end(tmp_path: Path) -> None:
    db_file = tmp_path / "phase9_e2e.sqlite"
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
        PROMOTION_REVIEWER_TOKENS={"pm-1": "pm-local-strong-token-99"},
        PROMOTION_REVIEWER_ROLES={"pm-1": ["PORTFOLIO_MANAGER"]},
    )
    app = create_app(settings)
    with TestClient(app) as client:
        app.state.db_manager.get_engine = lambda: engine
        app.state.db_manager.get_session_factory = lambda: session_factory

        with session_factory() as setup_sess:
            MarketCalendarService().seed_defaults(setup_sess)
            setup_sess.commit()

        # 1. Register instrument & update sector classification explicitly
        inst_resp = client.post(
            "/api/v1/instruments",
            json={
                "symbol": "RELIANCE",
                "exchange": "NSE",
                "region": MarketRegion.INDIA.value,
                "asset_class": AssetClass.EQUITY.value,
                "currency": "INR",
                "tick_size": "0.05",
                "lot_size": "1",
                "calendar_code": "NSE_CASH",
            },
        )
        assert inst_resp.status_code == 201
        inst_id = inst_resp.json()["data"]["id"]

        cls_resp = client.patch(
            f"/api/v1/instruments/{inst_id}/classification",
            json={"sector": "ENERGY", "industry": "OIL_GAS", "source": "operator-e2e"},
        )
        assert cls_resp.status_code == 200
        assert cls_resp.json()["data"]["sector"] == "ENERGY"

        # 2. Seed 25 daily OHLCV bars cleanly
        start_dt = datetime(2026, 1, 2, 10, 0, tzinfo=UTC)
        with session_factory() as bar_sess:
            inst_svc = InstrumentService()
            ing_svc = MarketDataIngestionService(inst_svc)
            inst_obj = inst_svc.get_instrument(bar_sess, uuid.UUID(inst_id))
            lines = ["timestamp,open,high,low,close,volume"]
            for i in range(25):
                px = 1000.0 + (i * 5.0) - ((i % 4) * 8.0)
                dt = start_dt + timedelta(days=i)
                lines.append(f"{dt.isoformat()},{px},{px + 10},{px - 10},{px},50000")
            batch = CsvMarketDataProvider().parse_csv_text(
                "\n".join(lines), inst_svc.to_spec(inst_obj), timeframe="1d"
            )
            ing_svc.ingest_batch(bar_sess, inst_obj.id, batch, ingest_actor="e2e")
            bar_sess.commit()

        # 3. Create paper account (empty portfolio check first)
        acct_resp = client.post(
            "/api/v1/portfolio/accounts",
            json={
                "name": "Phase9-E2E-Acct",
                "base_currency": "INR",
                "initial_cash": "100000",
                "reporting_timezone": "Asia/Kolkata",
            },
        )
        assert acct_resp.status_code == 201
        acct_id = acct_resp.json()["data"]["account_id"]

        empty_ov = client.get(f"/api/v1/portfolio-risk/accounts/{acct_id}/overview")
        assert empty_ov.status_code == 200
        assert empty_ov.json()["data"]["intelligence"]["is_empty_portfolio"] is True

        # 4. Update limits, evaluate & log breach, capture snapshot, run stress scenarios
        lim_put = client.put(
            f"/api/v1/portfolio-risk/accounts/{acct_id}/limits",
            json={
                "max_single_instrument_pct": "0.20",
                "warn_single_instrument_pct": "0.15",
                "max_sector_pct": "0.35",
                "warn_sector_pct": "0.25",
                "max_portfolio_drawdown_pct": "0.15",
                "warn_portfolio_drawdown_pct": "0.10",
                "max_gross_exposure_pct": "1.00",
                "warn_gross_exposure_pct": "0.90",
                "min_cash_reserve_pct": "0.05",
                "warn_cash_reserve_pct": "0.10",
                "max_correlated_exposure_pct": "0.50",
                "warn_correlated_exposure_pct": "0.40",
                "max_portfolio_volatility_pct": "0.35",
                "warn_portfolio_volatility_pct": "0.25",
                "correlation_threshold": "0.70",
                "lookback_days": 60,
                "confidence_level": "0.95",
                "fail_closed_on_missing_data": True,
            },
        )
        assert lim_put.status_code == 200
        assert lim_put.json()["data"]["version"] == 1

        # API must reject attempts to disable fail_closed_on_missing_data
        lim_bad = client.put(
            f"/api/v1/portfolio-risk/accounts/{acct_id}/limits",
            json={
                "max_single_instrument_pct": "0.20",
                "warn_single_instrument_pct": "0.15",
                "max_sector_pct": "0.35",
                "warn_sector_pct": "0.25",
                "max_portfolio_drawdown_pct": "0.15",
                "warn_portfolio_drawdown_pct": "0.10",
                "max_gross_exposure_pct": "1.00",
                "warn_gross_exposure_pct": "0.90",
                "min_cash_reserve_pct": "0.05",
                "warn_cash_reserve_pct": "0.10",
                "max_correlated_exposure_pct": "0.50",
                "warn_correlated_exposure_pct": "0.40",
                "max_portfolio_volatility_pct": "0.35",
                "warn_portfolio_volatility_pct": "0.25",
                "correlation_threshold": "0.70",
                "lookback_days": 60,
                "confidence_level": "0.95",
                "fail_closed_on_missing_data": False,
            },
        )
        assert lim_bad.status_code == 422

        eval_resp = client.post(
            f"/api/v1/portfolio-risk/accounts/{acct_id}/limits/evaluate",
            json={"persist_breaches": True, "idempotency_key": "e2e-eval-1"},
        )
        assert eval_resp.status_code == 200

        snap_resp = client.post(f"/api/v1/portfolio-risk/accounts/{acct_id}/snapshots", json={})
        assert snap_resp.status_code == 201
        assert len(snap_resp.json()["data"]["snapshot_hash_sha256"]) == 64

        hypo_resp = client.post(
            f"/api/v1/portfolio-risk/accounts/{acct_id}/scenarios/hypothetical",
            json={"scenario_name": "E2E Crash -10%", "market_shock_pct": "-10"},
        )
        assert hypo_resp.status_code == 201
        assert hypo_resp.json()["data"]["is_simulation"] is True

        hist_resp = client.post(
            f"/api/v1/portfolio-risk/accounts/{acct_id}/scenarios/historical",
            json={
                "scenario_name": "E2E Hist",
                "start_date": "2026-01-02",
                "end_date": "2026-01-20",
            },
        )
        assert hist_resp.status_code == 201
        assert hist_resp.json()["data"]["scenario_kind"] == "HISTORICAL"
    engine.dispose()
