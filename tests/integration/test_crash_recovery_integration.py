"""Reproducible PostgreSQL + uvicorn process crash/restart recovery integration test.

IMPORTANT SCOPE NOTE:
This test spawns a real `uvicorn` OS process against an isolated temporary PostgreSQL test
database and kills it abruptly (`proc.kill()`, equivalent to `SIGKILL` / `TerminateProcess`)
mid-session with active `PARTIALLY_FILLED` and `DAY` resting orders persisted. It validates
process-crash recovery against a durable PostgreSQL server; it does NOT simulate physical
workstation power-loss hardware failures or non-fsync storage corruption.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
from typing import Any
import urllib.error
import urllib.request
import uuid

from alembic import command
from alembic.config import Config
import pytest

from tests.integration.db_safety import isolated_test_database, resolve_safe_test_database_url

REPO_ROOT = Path(__file__).resolve().parents[2]


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _http(
    base_url: str,
    method: str,
    path: str,
    *,
    body: dict[str, object] | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any]]:
    req_headers = {"Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        req_headers["Content-Type"] = "application/json"
    req = urllib.request.Request(  # noqa: S310
        f"{base_url}{path}", data=data, headers=req_headers, method=method
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:  # noqa: S310
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        return exc.code, json.loads(raw) if raw.strip().startswith("{") else {"raw": raw}


def _spawn_uvicorn(db_url: str, port: int, log_path: Path) -> subprocess.Popen[str]:
    env = os.environ.copy()
    env.update(
        {
            "APP_ENV": "test",
            "LOG_LEVEL": "WARNING",
            "BACKEND_HOST": "127.0.0.1",
            "BACKEND_PORT": str(port),
            "DATABASE_URL": db_url,
            "TRADING_MODE": "paper",
            "LIVE_TRADING_ENABLED": "false",
            "PAPER_MAX_INTRADAY_BAR_AGE_MINUTES": "1440",
            "PAPER_ALLOW_EOD_FILLS": "false",
            "PAPER_SLIPPAGE_BPS": "0",
            "PAPER_MAX_PARTICIPATION_RATE": "0.10",
        }
    )
    with log_path.open("w", encoding="utf-8") as log_fh:
        proc = subprocess.Popen(  # noqa: S603
            [
                sys.executable,
                "-m",
                "uvicorn",
                "backend.api.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
            ],
            cwd=str(REPO_ROOT),
            env=env,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            text=True,
        )
    base_url = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 25.0
    last_status: str | None = None
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            out = log_path.read_text(encoding="utf-8", errors="replace")
            raise RuntimeError(f"uvicorn exited early ({proc.returncode}): {out}")
        try:
            code, payload = _http(base_url, "GET", "/api/v1/ready")
            if code == 200 and payload.get("data", {}).get("status") == "ready":
                return proc
            last_status = f"HTTP {code}: {payload}"
        except Exception as exc:
            last_status = repr(exc)
            if proc.poll() is not None:
                out = log_path.read_text(encoding="utf-8", errors="replace")
                raise RuntimeError(f"uvicorn exited early ({proc.returncode}): {out}") from None
        time.sleep(0.25)
    proc.kill()
    proc.wait(timeout=5)
    out = log_path.read_text(encoding="utf-8", errors="replace")
    raise RuntimeError(
        f"uvicorn failed readiness probe within timeout (last={last_status}); output={out}"
    )


def _wait_order_status(
    base_url: str,
    order_id: str,
    expected_status: str,
    *,
    timeout_s: float = 3.0,
) -> dict[str, Any]:
    """Poll briefly so FastAPI post-response Depends(get_db) commit completes deterministically."""
    deadline = time.monotonic() + timeout_s
    last_payload: dict[str, Any] = {}
    while time.monotonic() < deadline:
        _, last_payload = _http(base_url, "GET", f"/api/v1/orders/{order_id}")
        if last_payload.get("data", {}).get("order", {}).get("status") == expected_status:
            return last_payload
        time.sleep(0.05)
    return last_payload


def test_uvicorn_process_crash_restart_recovery_and_reconciliation(tmp_path: Path) -> None:
    """Abrupt OS kill of uvicorn recovers session/orders, blocks duplicate fills, & reconciles."""
    base_url = resolve_safe_test_database_url()
    if not base_url:
        pytest.skip("PostgreSQL integration check skipped: TEST_DATABASE_URL not set.")

    with isolated_test_database(base_url) as iso_db:
        log_dir = tmp_path
        alembic_cfg = Config("alembic.ini")
        alembic_cfg.set_main_option("sqlalchemy.url", iso_db.url)
        command.upgrade(alembic_cfg, "head")

        port1 = _pick_free_port()
        port2 = _pick_free_port()
        api1 = f"http://127.0.0.1:{port1}"
        api2 = f"http://127.0.0.1:{port2}"

        proc1 = _spawn_uvicorn(iso_db.url, port1, log_dir / "uvicorn1.log")
        proc2: subprocess.Popen[str] | None = None
        try:
            # Explicit paper simulation policy (market-hours off due to no paid calendar oracle)
            assert (
                _http(
                    api1,
                    "PUT",
                    "/api/v1/risk/policy",
                    body={
                        "max_order_notional": "50000.00",
                        "max_position_pct": "0.80",
                        "max_daily_loss": "10000.00",
                        "max_open_orders": 20,
                        "enforce_market_hours": False,
                    },
                )[0]
                == 200
            )

            _, inst_res = _http(
                api1,
                "POST",
                "/api/v1/instruments",
                body={
                    "symbol": f"CR{uuid.uuid4().hex[:5].upper()}",
                    "exchange": "NYSE",
                    "region": "GLOBAL",
                    "asset_class": "EQUITY",
                    "currency": "USD",
                    "tick_size": "0.01",
                    "lot_size": "1",
                    "calendar_code": "NYSE_CASH",
                },
            )
            inst_id = inst_res["data"]["id"]

            _, acct_res = _http(
                api1,
                "POST",
                "/api/v1/portfolio/accounts",
                body={
                    "name": "Crash Recovery Test Account",
                    "base_currency": "USD",
                    "initial_cash": "100000.00",
                    "reporting_timezone": "America/New_York",
                },
            )
            account_id = acct_res["data"]["account_id"]

            # Deterministic 5m window <= now_utc (within 1440m freshness limit on any day)
            now_utc = datetime.now(UTC)
            anchored = (now_utc - timedelta(minutes=25)).replace(second=0, microsecond=0)
            t0 = anchored - timedelta(minutes=anchored.minute % 5)
            t1 = t0 + timedelta(minutes=5)
            t2 = t0 + timedelta(minutes=10)

            _http(
                api1,
                "POST",
                "/api/v1/market-data/ingest",
                body={
                    "instrument_id": inst_id,
                    "provider": "csv",
                    "timeframe": "5m",
                    "csv_text": (
                        "timestamp,open,high,low,close,volume\n"
                        f"{t0.isoformat()},100.00,101.00,99.50,100.00,1000\n"
                        f"{t1.isoformat()},104.00,105.50,103.50,104.50,200\n"
                    ),
                },
            )
            _, bars_res = _http(
                api1, "GET", f"/api/v1/market-data/bars?instrument_id={inst_id}&timeframe=5m"
            )
            bar0 = next(
                b for b in bars_res["data"] if datetime.fromisoformat(b["bar_timestamp"]) == t0
            )
            bar1 = next(
                b for b in bars_res["data"] if datetime.fromisoformat(b["bar_timestamp"]) == t1
            )

            _, sess_res = _http(
                api1,
                "POST",
                "/api/v1/paper-trading/sessions",
                body={
                    "name": "Crash Integration Session",
                    "account_id": account_id,
                    "instrument_id": inst_id,
                    "strategy_id": "manual-paper",
                    "timeframe": "5m",
                    "slippage_bps": "0",
                    "max_participation_rate": "0.10",
                    "gap_policy": "REJECT_INCOMPLETE",
                },
            )
            sess_id = sess_res["data"]["id"]
            assert _http(api1, "POST", f"/api/v1/paper-trading/sessions/{sess_id}/start")[0] == 200
            _http(
                api1,
                "POST",
                f"/api/v1/paper-trading/sessions/{sess_id}/process-bar",
                body={"bar_id": bar0["id"], "as_of_utc": t0.isoformat()},
            )

            _, part_res = _http(
                api1,
                "POST",
                "/api/v1/orders",
                headers={"Idempotency-Key": f"crash-part-{uuid.uuid4()}"},
                body={
                    "account_id": account_id,
                    "instrument_id": inst_id,
                    "paper_session_id": sess_id,
                    "side": "BUY",
                    "order_type": "LIMIT",
                    "time_in_force": "GTC",
                    "quantity": "50",
                    "limit_price": "105.00",
                    "reference_timeframe": "5m",
                    "eligible_after_ts": t0.isoformat(),
                    "simulate_fill": False,
                },
            )
            part_id = part_res["data"]["id"]

            _, day_res = _http(
                api1,
                "POST",
                "/api/v1/orders",
                headers={"Idempotency-Key": f"crash-day-{uuid.uuid4()}"},
                body={
                    "account_id": account_id,
                    "instrument_id": inst_id,
                    "paper_session_id": sess_id,
                    "side": "BUY",
                    "order_type": "LIMIT",
                    "time_in_force": "DAY",
                    "quantity": "10",
                    "limit_price": "95.00",
                    "reference_timeframe": "5m",
                    "eligible_after_ts": t0.isoformat(),
                    "simulate_fill": False,
                },
            )
            day_id = day_res["data"]["id"]

            # Process bar1 -> fills 20/50 (10% of volume=200), keeping PARTIALLY_FILLED + reserve
            _, pb1 = _http(
                api1,
                "POST",
                f"/api/v1/paper-trading/sessions/{sess_id}/process-bar",
                body={"bar_id": bar1["id"], "as_of_utc": t1.isoformat()},
            )
            assert pb1["data"]["orders_filled"] == 1
            pre_kill = _wait_order_status(api1, part_id, "PARTIALLY_FILLED")
            assert pre_kill["data"]["order"]["status"] == "PARTIALLY_FILLED"

            # Abruptly kill uvicorn OS process mid-session
            proc1.kill()
            proc1.wait(timeout=10)

            # Restart a brand-new uvicorn process on port2 backed by the exact same Postgres DB
            proc2 = _spawn_uvicorn(iso_db.url, port2, log_dir / "uvicorn2.log")

            _, sess_post = _http(api2, "GET", f"/api/v1/paper-trading/sessions/{sess_id}")
            assert sess_post["data"]["status"] == "RUNNING"
            _, part_post = _http(api2, "GET", f"/api/v1/orders/{part_id}")
            assert part_post["data"]["order"]["status"] == "PARTIALLY_FILLED"
            assert Decimal(part_post["data"]["order"]["filled_quantity"]) == Decimal("20")
            assert len(part_post["data"]["fills"]) == 1
            _, day_post = _http(api2, "GET", f"/api/v1/orders/{day_id}")
            assert day_post["data"]["order"]["status"] == "ACKNOWLEDGED"

            _, ledger_before = _http(api2, "GET", f"/api/v1/portfolio/accounts/{account_id}/ledger")
            pre_ledger_count = len(ledger_before["data"])

            # Replay already-processed bar1 -> must be idempotent with 0 new fills or postings
            _, pb1_replay = _http(
                api2,
                "POST",
                f"/api/v1/paper-trading/sessions/{sess_id}/process-bar",
                body={"bar_id": bar1["id"], "as_of_utc": t1.isoformat()},
            )
            assert pb1_replay["data"]["idempotent_replay"] is True
            assert pb1_replay["data"]["status"] == "IDEMPOTENT_REPLAY"
            _, part_after_replay = _http(api2, "GET", f"/api/v1/orders/{part_id}")
            assert len(part_after_replay["data"]["fills"]) == 1
            assert Decimal(part_after_replay["data"]["order"]["filled_quantity"]) == Decimal("20")
            _, ledger_after = _http(api2, "GET", f"/api/v1/portfolio/accounts/{account_id}/ledger")
            assert len(ledger_after["data"]) == pre_ledger_count

            # Run execution recovery & complete remaining 30 shares on bar2
            _, rec_cov = _http(
                api2, "POST", f"/api/v1/paper-trading/reconciliation/{account_id}/recover"
            )
            assert rec_cov["data"]["status"] in ("BALANCED", "RECOVERED")

            _http(
                api2,
                "POST",
                "/api/v1/market-data/ingest",
                body={
                    "instrument_id": inst_id,
                    "provider": "csv",
                    "timeframe": "5m",
                    "csv_text": (
                        "timestamp,open,high,low,close,volume\n"
                        f"{t2.isoformat()},104.00,104.50,103.50,104.00,500\n"
                    ),
                },
            )
            _, bars2 = _http(
                api2, "GET", f"/api/v1/market-data/bars?instrument_id={inst_id}&timeframe=5m"
            )
            bar2 = next(
                b for b in bars2["data"] if datetime.fromisoformat(b["bar_timestamp"]) == t2
            )
            _, pb2 = _http(
                api2,
                "POST",
                f"/api/v1/paper-trading/sessions/{sess_id}/process-bar",
                body={"bar_id": bar2["id"], "as_of_utc": t2.isoformat()},
            )
            assert pb2["data"]["orders_filled"] == 1
            part_final = _wait_order_status(api2, part_id, "FILLED")
            assert part_final["data"]["order"]["status"] == "FILLED"

            assert (
                _http(
                    api2,
                    "POST",
                    f"/api/v1/orders/{day_id}/expire",
                    body={"reason": "Crash recovery integration expiry"},
                )[0]
                == 200
            )
            day_final = _wait_order_status(api2, day_id, "EXPIRED")
            assert day_final["data"]["order"]["status"] == "EXPIRED"
            assert (
                _http(api2, "POST", f"/api/v1/paper-trading/sessions/{sess_id}/stop", body={})[0]
                == 200
            )

            _, rec_final = _http(api2, "POST", f"/api/v1/paper-trading/reconciliation/{account_id}")
            assert rec_final["data"]["status"] == "BALANCED"
            assert rec_final["data"]["discrepancy_count"] == 0
            _, tb_final = _http(
                api2, "GET", f"/api/v1/portfolio/accounts/{account_id}/trial-balance"
            )
            assert tb_final["data"]["is_balanced"] is True
        finally:
            if proc1.poll() is None:
                proc1.kill()
                proc1.wait(timeout=5)
            if proc2 is not None and proc2.poll() is None:
                proc2.terminate()
                try:
                    proc2.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc2.kill()
