"""End-to-end FastAPI HTTP flow tests for Phase 11 Paper Portfolio Lifecycle & Orchestration."""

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

_REV_TOKEN = "e2e-phase11-reviewer-secret-token"


def test_phase11_portfolio_lifecycle_api_end_to_end(tmp_path: Path) -> None:
    """Walk full HTTP lifecycle: draft -> review -> approve -> activate -> rebalance -> recon."""
    db_file = tmp_path / "phase11_e2e.db"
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
        PROMOTION_AUTHORIZED_REVIEWERS=["operator_alice"],
        PROMOTION_REVIEWER_TOKEN=_REV_TOKEN,
        PROMOTION_REVIEWER_ROLES={
            "operator_alice": ["PORTFOLIO_MANAGER", "RISK_REVIEWER", "RESEARCH_OWNER"]
        },
    )
    app = create_app(settings)
    headers = {"X-Reviewer-Token": _REV_TOKEN}

    with TestClient(app) as client:
        app.state.db_manager.get_engine = lambda: engine
        app.state.db_manager.get_session_factory = lambda: session_factory

        with session_factory() as setup_sess:
            MarketCalendarService().seed_defaults(setup_sess)
            setup_sess.commit()

        # 1. Register two NSE instruments with sectors & seed 35 daily market bars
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
            assert resp.status_code == 201, resp.text
            iid = resp.json()["data"]["id"]
            inst_ids.append(iid)
            cls_r = client.patch(
                f"/api/v1/instruments/{iid}/classification",
                json={"sector": sec, "industry": sec, "source": "e2e-p11"},
            )
            assert cls_r.status_code == 200

        today = datetime.now(UTC).date()
        dates_rev: list[date] = []
        probe = today
        while len(dates_rev) < 35:
            if probe.weekday() < 5 and probe != date(2026, 1, 26):
                dates_rev.append(probe)
            probe -= timedelta(days=1)
        trading_dates = list(reversed(dates_rev))

        with session_factory() as bar_sess:
            inst_svc = InstrumentService()
            ing_svc = MarketDataIngestionService(inst_svc)
            for idx_i, iid_str in enumerate(inst_ids):
                inst_obj = inst_svc.get_instrument(bar_sess, uuid.UUID(iid_str))
                px = 100.0 + idx_i * 50.0
                lines = ["timestamp,open,high,low,close,volume"]
                for d_i, d_val in enumerate(trading_dates):
                    px = px * (1.0 + 0.002 * ((d_i % 5) - 1.5 + idx_i * 0.3))
                    dt = datetime(d_val.year, d_val.month, d_val.day, 10, 0, tzinfo=UTC)
                    lines.append(
                        f"{dt.isoformat()},{px:.4f},{px + 4:.4f},{px - 4:.4f},{px:.4f},50000"
                    )
                batch = CsvMarketDataProvider().parse_csv_text(
                    "\n".join(lines), inst_svc.to_spec(inst_obj), timeframe="1d"
                )
                ing_svc.ingest_batch(bar_sess, inst_obj.id, batch, ingest_actor="e2e-p11")
                fresh_ts = (datetime.now(UTC) - timedelta(minutes=5)).replace(
                    second=0, microsecond=0
                )
                intra = CsvMarketDataProvider().parse_csv_text(
                    f"timestamp,open,high,low,close,volume\n"
                    f"{fresh_ts.isoformat()},{px:.4f},{px + 2:.4f},{px - 2:.4f},{px:.4f},50000",
                    inst_svc.to_spec(inst_obj),
                    timeframe="15m",
                )
                ing_svc.ingest_batch(bar_sess, inst_obj.id, intra, ingest_actor="e2e-p11-15m")
            bar_sess.commit()

        # 2. Configure paper risk policy for 24/7 test execution & create paper account
        rp_resp = client.put(
            "/api/v1/risk/policy",
            json={
                "max_order_notional": "100000",
                "max_position_pct": "0.60",
                "max_daily_loss": "10000",
                "max_open_orders": 20,
                "enforce_market_hours": False,
                "allow_short_selling": False,
                "kill_switch_enabled": False,
                "reason": "Phase 11 E2E test policy",
            },
        )
        assert rp_resp.status_code == 200, rp_resp.text

        acct_resp = client.post(
            "/api/v1/portfolio/accounts",
            json={
                "name": "Phase11-E2E-Acct",
                "base_currency": "INR",
                "initial_cash": "100000",
                "reporting_timezone": "Asia/Kolkata",
            },
        )
        assert acct_resp.status_code == 201
        acct_id = acct_resp.json()["data"]["account_id"]

        # 3. Run Phase 10 construction first
        p10_run = client.post(
            f"/api/v1/portfolio-construction/accounts/{acct_id}/runs",
            json={
                "run_name": "E2E Alloc Source",
                "constituents": [
                    {"instrument_id": inst_ids[0], "strategy_id": "strat_it"},
                    {"instrument_id": inst_ids[1], "strategy_id": "strat_energy"},
                ],
                "optimization_method": "EQUAL_WEIGHT",
                "cash_reserve_pct": "0.20",
                "max_position_pct": "0.60",
                "max_sector_pct": "0.70",
                "lookback_days": 40,
                "min_observations": 15,
            },
        )
        assert p10_run.status_code == 201, p10_run.text
        constr_id = p10_run.json()["data"]["run_id"]

        # 4. Missing X-Reviewer-Token fails closed (403)
        unauth_resp = client.post(
            f"/api/v1/portfolio-lifecycle/accounts/{acct_id}/allocations/draft",
            json={"version_label": "NoToken", "construction_run_id": constr_id},
        )
        assert unauth_resp.status_code in {401, 403}

        # 5. Create DRAFT -> submit-review -> approve -> activate
        draft_resp = client.post(
            f"/api/v1/portfolio-lifecycle/accounts/{acct_id}/allocations/draft",
            headers=headers,
            json={
                "version_label": "E2E Approved Portfolio",
                "construction_run_id": constr_id,
                "cash_reserve_pct": "0.10",
                "reason": "Promote Phase 10 allocation to paper review",
            },
        )
        assert draft_resp.status_code == 201, draft_resp.text
        ver_id = draft_resp.json()["data"]["id"]

        sub_resp = client.post(
            f"/api/v1/portfolio-lifecycle/allocations/{ver_id}/submit-review",
            headers=headers,
            json={"reason": "Ready for operator review"},
        )
        assert sub_resp.status_code == 200
        assert sub_resp.json()["data"]["lifecycle_status"] == "UNDER_REVIEW"

        app_resp = client.post(
            f"/api/v1/portfolio-lifecycle/allocations/{ver_id}/approve",
            headers=headers,
            json={"reason": "Risk and backtest evidence verified"},
        )
        assert app_resp.status_code == 200
        assert app_resp.json()["data"]["is_locked"] is True

        act_resp = client.post(
            f"/api/v1/portfolio-lifecycle/allocations/{ver_id}/activate",
            headers=headers,
            json={"reason": "Activate approved paper allocation"},
        )
        assert act_resp.status_code == 200
        assert act_resp.json()["data"]["lifecycle_status"] == "ACTIVE_PAPER"

        # 6. Create rebalance proposal -> approve -> execute via Paper OMS
        prop_resp = client.post(
            f"/api/v1/portfolio-lifecycle/accounts/{acct_id}/proposals",
            headers=headers,
            json={
                "allocation_version_id": ver_id,
                "proposal_name": "E2E Initial Deploy",
                "max_position_pct": "0.60",
                "max_sector_pct": "0.70",
            },
        )
        assert prop_resp.status_code == 201, prop_resp.text
        prop_data = prop_resp.json()["data"]
        prop_id = prop_data["id"]
        assert prop_data["risk_check_summary"]["orders_submitted"] == 0
        assert len(prop_data["proposed_orders"]) == 2

        prop_app = client.post(
            f"/api/v1/portfolio-lifecycle/proposals/{prop_id}/approve",
            headers=headers,
            json={"reason": "Operator verified order intents and fees"},
        )
        assert prop_app.status_code == 200
        assert prop_app.json()["data"]["status"] == "APPROVED"

        prop_exec = client.post(
            f"/api/v1/portfolio-lifecycle/proposals/{prop_id}/execute",
            headers=headers,
            json={"simulate_fill": True, "reference_timeframe": "15m"},
        )
        assert prop_exec.status_code == 200, prop_exec.text
        assert prop_exec.json()["data"]["status"] == "EXECUTED", prop_exec.json()
        assert prop_exec.json()["data"]["execution_summary"]["filled_orders"] == 2

        # 7. Exposure, health check, attribution, reconciliation, and audit log
        exp_resp = client.get(f"/api/v1/portfolio-lifecycle/accounts/{acct_id}/exposure")
        assert exp_resp.status_code == 200
        assert Decimal(str(exp_resp.json()["data"]["gross_exposure_pct"])) > Decimal("0")

        hc_resp = client.post(
            f"/api/v1/portfolio-lifecycle/accounts/{acct_id}/health/evaluate",
            json={},
        )
        assert hc_resp.status_code == 201

        attr_resp = client.get(f"/api/v1/portfolio-lifecycle/accounts/{acct_id}/attribution")
        assert attr_resp.status_code == 200
        assert attr_resp.json()["data"]["ledger_reconciled"] is True

        rec_resp = client.post(
            f"/api/v1/portfolio-lifecycle/accounts/{acct_id}/reconcile",
            headers=headers,
        )
        assert rec_resp.status_code == 200
        assert rec_resp.json()["data"]["status"] == "BALANCED"

        aud_resp = client.get(f"/api/v1/portfolio-lifecycle/accounts/{acct_id}/audit-events")
        assert aud_resp.status_code == 200
        assert len(aud_resp.json()["data"]) >= 6
    engine.dispose()
