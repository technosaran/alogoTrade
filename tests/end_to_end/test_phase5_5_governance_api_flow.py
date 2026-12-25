"""End-to-end HTTP API tests for Phase 5.5 research-to-paper promotion governance."""

from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
import tempfile
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from backend.api.main import create_app
from backend.core.config import Settings, hash_reviewer_token
from backend.execution.fees import FeeScheduleService
from backend.market_data.calendars import MarketCalendarService
from backend.storage.base import Base


def _e2e_csv(session: Session, num_bars: int = 75) -> str:
    cal_svc = MarketCalendarService()
    ist = ZoneInfo("Asia/Kolkata")
    rows = ["timestamp,open,high,low,close,volume"]
    cur_date = datetime(2026, 1, 2, tzinfo=UTC).date()
    added = 0
    while added < num_bars:
        probe_utc = datetime.combine(cur_date, time(10, 30), tzinfo=ist).astimezone(UTC)
        if cal_svc.evaluate_session(session, "NSE_CASH", probe_utc).is_open:
            phase = added % 12
            op = Decimal("100") + Decimal(str((phase - 6) * 2 if phase < 6 else (12 - phase) * 2))
            cl = op + Decimal("1.50")
            hi = max(op, cl) + Decimal("2")
            lo = min(op, cl) - Decimal("2")
            rows.append(f"{cur_date.isoformat()},{op},{hi},{lo},{cl},50000")
            added += 1
        cur_date += timedelta(days=1)
    return "\n".join(rows)


def test_phase5_5_full_governance_api_workflow() -> None:
    """Verify full HTTP workflow: version -> gate -> auth 403 -> approve -> activate -> monitor."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        db_url = f"sqlite+pysqlite:///{Path(tmp_dir) / 'phase55_e2e.db'}"
        engine = create_engine(db_url, connect_args={"check_same_thread": False})
        try:
            Base.metadata.create_all(engine)
            session_factory = sessionmaker(bind=engine, autocommit=False, autoflush=False)
            with session_factory() as seed_sess:
                MarketCalendarService().seed_defaults(seed_sess)
                FeeScheduleService().seed_defaults(seed_sess)
                seed_sess.commit()

            pm_token = "local-pm-secret-token"
            owner_token = "local-owner-secret-token"
            disabled_token = "local-disabled-secret-token"
            settings = Settings(
                _env_file=None,
                APP_ENV="test",
                TRADING_MODE="paper",
                LIVE_TRADING_ENABLED=False,
                PROMOTION_REVIEWER_TOKEN_HASHES={
                    "saran": hash_reviewer_token(pm_token, salt_hex="1111222233334444"),
                    "owner": hash_reviewer_token(owner_token, salt_hex="5555666677778888"),
                    "disabled_op": hash_reviewer_token(disabled_token, salt_hex="9999aaaabbbbcccc"),
                },
                PROMOTION_REVIEWER_ROLES={
                    "saran": ["PORTFOLIO_MANAGER"],
                    "owner": ["RESEARCH_OWNER"],
                    "disabled_op": ["PORTFOLIO_MANAGER"],
                },
                PROMOTION_DISABLED_REVIEWERS=["disabled_op"],
                DATABASE_URL="postgresql+psycopg://quant:secret@127.0.0.1:5432/quant_trading",
            )
            app = create_app(settings)

            with TestClient(app) as client:
                app.state.db_manager.get_engine = lambda: engine
                app.state.db_manager.get_session_factory = lambda: session_factory

                # Disable strict market hours for deterministic local bar/calendar API fixture
                assert (
                    client.put(
                        "/api/v1/risk/policy",
                        json={
                            "max_order_notional": "100000",
                            "max_position_pct": "0.50",
                            "max_daily_loss": "10000",
                            "max_open_orders": 20,
                            "enforce_market_hours": False,
                        },
                    ).status_code
                    == 200
                )

                inst_res = client.post(
                    "/api/v1/instruments",
                    json={
                        "symbol": "LTGOV",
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

                with session_factory() as cal_sess:
                    csv_txt = _e2e_csv(cal_sess, 75)
                ds_res = client.post(
                    "/api/v1/research/datasets/import",
                    json={
                        "instrument_id": inst_id,
                        "timeframe": "1d",
                        "csv_text": csv_txt,
                        "source": "synthetic_p55_e2e",
                        "license_note": "Synthetic E2E fixture.",
                    },
                )
                assert ds_res.status_code == 201
                ds_id = ds_res.json()["data"]["dataset"]["id"]

                bt_res = client.post(
                    "/api/v1/research/backtests",
                    json={
                        "dataset_id": ds_id,
                        "strategy_id": "sma_crossover",
                        "strategy_params": {"fast_period": 2, "slow_period": 5},
                        "initial_capital": "100000.00",
                        "slippage_bps": "5",
                    },
                )
                assert bt_res.status_code == 201
                bt_id = bt_res.json()["data"]["id"]

                wf_res = client.post(
                    "/api/v1/research/walk-forward",
                    json={
                        "name": "WF-Gov-E2E",
                        "dataset_id": ds_id,
                        "strategy_id": "sma_crossover",
                        "window_mode": "ROLLING",
                        "train_bars": 20,
                        "val_bars": 10,
                        "test_bars": 10,
                        "step_bars": 10,
                        "warmup_bars": 2,
                        "candidate_params_list": [{"fast_period": 2, "slow_period": 5}],
                    },
                )
                assert wf_res.status_code == 200
                wf_id = wf_res.json()["data"]["experiment"]["id"]

                acct_res = client.post(
                    "/api/v1/portfolio/accounts",
                    json={
                        "name": "GovE2EPaper",
                        "base_currency": "INR",
                        "initial_cash": "150000.00",
                    },
                )
                assert acct_res.status_code == 201
                acct_id = acct_res.json()["data"]["account_id"]

                # 1. Unauthenticated governance submission, validation, & evaluation fail (403)
                assert (
                    client.post(
                        "/api/v1/governance/versions",
                        json={"backtest_run_id": bt_id, "walk_forward_experiment_id": wf_id},
                    ).status_code
                    == 403
                )
                sv_res = client.post(
                    "/api/v1/governance/versions",
                    headers={"X-Reviewer-Token": owner_token},
                    json={"backtest_run_id": bt_id, "walk_forward_experiment_id": wf_id},
                )
                assert sv_res.status_code == 201
                sv_id = sv_res.json()["data"]["version"]["id"]
                promo_id = sv_res.json()["data"]["promotion"]["id"]
                assert sv_res.json()["data"]["version"]["created_by"] == "owner"
                assert sv_res.json()["data"]["promotion"]["current_state"] == "DRAFT"

                # 1b. Machine independent quant verification requires valid token
                assert (
                    client.post(
                        f"/api/v1/governance/versions/{sv_id}/validate",
                        json={},
                    ).status_code
                    == 403
                )
                val_res = client.post(
                    f"/api/v1/governance/versions/{sv_id}/validate",
                    headers={"X-Reviewer-Token": owner_token},
                    json={},
                )
                assert val_res.status_code == 201
                val_data = val_res.json()["data"]
                assert val_data["validation_status"] == "PASSED"
                assert val_data["failed_check_count"] == 0
                assert val_data["validated_by"] == "system:independent_verifier"
                assert (
                    val_data["results_summary"]["execution_context"]["trigger_authenticated"]
                    is True
                )
                assert (
                    val_data["results_summary"]["execution_context"][
                        "authenticated_trigger_identity"
                    ]
                    == "owner"
                )

                # 2. Evaluate research eligibility requires valid token
                assert (
                    client.post(
                        f"/api/v1/governance/promotions/{promo_id}/evaluate",
                        json={
                            "policy": {
                                "max_validation_age_hours": 168,
                                "require_walk_forward": True,
                                "min_oos_windows": 2,
                                "require_valid_dataset": True,
                                "require_verified_calendar": False,
                                "min_sample_bars": 60,
                                "min_trades_count": 1,
                            },
                        },
                    ).status_code
                    == 403
                )
                ev_res = client.post(
                    f"/api/v1/governance/promotions/{promo_id}/evaluate",
                    headers={"X-Reviewer-Token": owner_token},
                    json={
                        "policy": {
                            "max_validation_age_hours": 168,
                            "require_walk_forward": True,
                            "min_oos_windows": 2,
                            "require_valid_dataset": True,
                            "require_verified_calendar": False,
                            "min_sample_bars": 60,
                            "min_trades_count": 1,
                        },
                    },
                )
                assert ev_res.status_code == 200
                assert ev_res.json()["data"]["current_state"] == "ELIGIBLE_FOR_REVIEW"

                # 3. Missing, disabled, wrong-role, & escalated requests fail closed (403)
                bad_rev = client.post(
                    f"/api/v1/governance/promotions/{promo_id}/review",
                    json={
                        "decision": "APPROVED",
                        "approval_notes": "Approved",
                        "account_id": acct_id,
                        "starting_paper_capital": "100000.00",
                        "override_warnings": True,
                    },
                )
                assert bad_rev.status_code == 403

                # Disabled reviewer token rejected
                dis_rev = client.post(
                    f"/api/v1/governance/promotions/{promo_id}/review",
                    headers={"X-Reviewer-Token": disabled_token},
                    json={
                        "decision": "APPROVED",
                        "approval_notes": "Disabled attempt",
                        "account_id": acct_id,
                        "starting_paper_capital": "100000.00",
                        "override_warnings": True,
                    },
                )
                assert dis_rev.status_code == 403

                # Valid RESEARCH_OWNER token cannot approve OR escalate to PORTFOLIO_MANAGER
                unauth_role_rev = client.post(
                    f"/api/v1/governance/promotions/{promo_id}/review",
                    headers={"X-Reviewer-Token": owner_token},
                    json={
                        "decision": "APPROVED",
                        "approval_notes": "Unauthorized role attempt",
                        "account_id": acct_id,
                        "starting_paper_capital": "100000.00",
                        "override_warnings": True,
                    },
                )
                assert unauth_role_rev.status_code == 403

                escalate_rev = client.post(
                    f"/api/v1/governance/promotions/{promo_id}/review",
                    headers={"X-Reviewer-Token": owner_token},
                    json={
                        "decision": "APPROVED",
                        "reviewer_role": "PORTFOLIO_MANAGER",
                        "approval_notes": "Privilege escalation attempt",
                        "account_id": acct_id,
                        "starting_paper_capital": "100000.00",
                        "override_warnings": True,
                    },
                )
                assert escalate_rev.status_code == 403

                # 3b. Spoofed reviewer_id claiming wrong user fails with HTTP 403
                spoof_rev = client.post(
                    f"/api/v1/governance/promotions/{promo_id}/review",
                    headers={"X-Reviewer-Token": pm_token},
                    json={
                        "decision": "APPROVED",
                        "reviewer_id": "attacker_spoof",
                        "approval_notes": "Spoof attempt",
                        "account_id": acct_id,
                        "starting_paper_capital": "100000.00",
                        "override_warnings": True,
                    },
                )
                assert spoof_rev.status_code == 403

                # 4. Approval without client reviewer_role binds ID & role server-side
                ok_rev = client.post(
                    f"/api/v1/governance/promotions/{promo_id}/review",
                    headers={"X-Reviewer-Token": pm_token},
                    json={
                        "decision": "APPROVED",
                        "approval_notes": "Approved for simulated paper trading.",
                        "account_id": acct_id,
                        "starting_paper_capital": "100000.00",
                        "override_warnings": True,
                    },
                )
                assert ok_rev.status_code == 200
                assert ok_rev.json()["data"]["promotion"]["reviewer_id"] == "saran"
                assert ok_rev.json()["data"]["promotion"]["reviewer_role"] == "PORTFOLIO_MANAGER"
                snap_id = ok_rev.json()["data"]["snapshot"]["id"]
                assert ok_rev.json()["data"]["promotion"]["current_state"] == "APPROVED_FOR_PAPER"

                # 5. Unauthorized / wrong-role lifecycle ops blocked (403); PM succeeds + revise
                assert (
                    client.post(
                        f"/api/v1/governance/deployments/{snap_id}/activate",
                        json={"reason": "Unauthorized activation attempt"},
                    ).status_code
                    == 403
                )
                assert (
                    client.post(
                        f"/api/v1/governance/deployments/{snap_id}/activate",
                        headers={"X-Reviewer-Token": owner_token},
                        json={"reason": "RESEARCH_OWNER cannot activate"},
                    ).status_code
                    == 403
                )

                act_res = client.post(
                    f"/api/v1/governance/deployments/{snap_id}/activate",
                    headers={"X-Reviewer-Token": pm_token},
                    json={"reason": "Start simulated run"},
                )
                assert act_res.status_code == 200
                assert act_res.json()["data"]["paper_session_status"] == "RUNNING"

                mon_res = client.get(f"/api/v1/governance/deployments/{snap_id}/monitoring")
                assert mon_res.status_code == 200
                mon_data = mon_res.json()["data"]
                assert mon_data["simulated_only"] is True
                assert "paper_performance" in mon_data and "backtest_performance" in mon_data

                assert (
                    client.post(
                        f"/api/v1/governance/deployments/{snap_id}/pause",
                        headers={"X-Reviewer-Token": owner_token},
                        json={"reason": "Unauthorized pause"},
                    ).status_code
                    == 403
                )
                assert (
                    client.post(
                        f"/api/v1/governance/deployments/{snap_id}/pause",
                        headers={"X-Reviewer-Token": pm_token},
                        json={"reason": "Pause check"},
                    ).status_code
                    == 200
                )
                assert (
                    client.post(
                        f"/api/v1/governance/deployments/{snap_id}/revise",
                        headers={"X-Reviewer-Token": owner_token},
                        json={
                            "starting_paper_capital": "110000.00",
                            "reason": "Unauthorized revision",
                        },
                    ).status_code
                    == 403
                )
                revise_res = client.post(
                    f"/api/v1/governance/deployments/{snap_id}/revise",
                    headers={"X-Reviewer-Token": pm_token},
                    json={
                        "starting_paper_capital": "110000.00",
                        "reason": "Controlled capital adjustment",
                    },
                )
                assert revise_res.status_code == 201
                revised_snap_id = revise_res.json()["data"]["id"]
                assert (
                    client.post(
                        f"/api/v1/governance/deployments/{revised_snap_id}/activate",
                        headers={"X-Reviewer-Token": pm_token},
                        json={"reason": "Activate revised snapshot"},
                    ).status_code
                    == 200
                )
                assert (
                    client.post(
                        f"/api/v1/governance/deployments/{revised_snap_id}/pause",
                        headers={"X-Reviewer-Token": pm_token},
                        json={"reason": "Pause revised"},
                    ).status_code
                    == 200
                )
                assert (
                    client.post(
                        f"/api/v1/governance/deployments/{revised_snap_id}/resume",
                        headers={"X-Reviewer-Token": owner_token},
                        json={"reason": "Unauthorized resume"},
                    ).status_code
                    == 403
                )
                assert (
                    client.post(
                        f"/api/v1/governance/deployments/{revised_snap_id}/resume",
                        headers={"X-Reviewer-Token": pm_token},
                        json={"reason": "Resume revised"},
                    ).status_code
                    == 200
                )
                assert (
                    client.post(
                        f"/api/v1/governance/promotions/{promo_id}/archive",
                        headers={"X-Reviewer-Token": owner_token},
                        json={"reason": "Unauthorized archive"},
                    ).status_code
                    == 403
                )
                assert (
                    client.post(
                        f"/api/v1/governance/promotions/{promo_id}/archive",
                        headers={"X-Reviewer-Token": pm_token},
                        json={"reason": "Close out E2E"},
                    ).status_code
                    == 200
                )

                # Test human REJECTED flow (RESEARCH_OWNER CAN reject, never approve)
                sv2_res = client.post(
                    "/api/v1/governance/versions",
                    headers={"X-Reviewer-Token": owner_token},
                    json={"backtest_run_id": bt_id},
                )
                assert sv2_res.status_code == 201
                sv2_id = sv2_res.json()["data"]["version"]["id"]
                p2_id = sv2_res.json()["data"]["promotion"]["id"]
                assert (
                    client.post(
                        f"/api/v1/governance/versions/{sv2_id}/validate",
                        headers={"X-Reviewer-Token": owner_token},
                        json={},
                    ).status_code
                    == 201
                )
                assert (
                    client.post(
                        f"/api/v1/governance/promotions/{p2_id}/evaluate",
                        headers={"X-Reviewer-Token": owner_token},
                        json={
                            "policy": {
                                "require_walk_forward": False,
                                "require_verified_calendar": False,
                                "min_sample_bars": 60,
                                "min_trades_count": 1,
                            },
                        },
                    ).status_code
                    == 200
                )
                rej_res = client.post(
                    f"/api/v1/governance/promotions/{p2_id}/review",
                    headers={"X-Reviewer-Token": owner_token},
                    json={
                        "decision": "REJECTED",
                        "rejection_reason": "RESEARCH_OWNER vetoed paper promotion.",
                    },
                )
                assert rej_res.status_code == 200
                assert rej_res.json()["data"]["promotion"]["reviewer_id"] == "owner"
                assert rej_res.json()["data"]["promotion"]["reviewer_role"] == "RESEARCH_OWNER"
                assert rej_res.json()["data"]["promotion"]["current_state"] == "PAPER_REJECTED"

                aud_res = client.get(f"/api/v1/governance/audit-events?promotion_id={promo_id}")
                assert aud_res.status_code == 200
                actions = [item["action"] for item in aud_res.json()["data"]]
                assert "VERSION_CREATED" in actions
                assert "HUMAN_APPROVED" in actions
                assert "PAPER_ACTIVATED" in actions
                assert "SNAPSHOT_REVISED" in actions
                assert "PAPER_RESUMED" in actions
                assert "ARCHIVED" in actions
        finally:
            engine.dispose()
