"""Zero-cost local paper-trading operational cycle runner (ingestion, bar replay, reconcile).

Supports one-shot execution (suitable for Windows Task Scheduler or cron) as well as a bounded
local polling loop (`--watch --interval-seconds 60`) operating under least-privilege `quant_app`
with `LIVE_TRADING_ENABLED=false` permanently enforced.

Each ingestion, session bar replay, and reconciliation unit runs in its own isolated database
transaction so one failing session or bar never rolls back healthy sessions, blocks account
reconciliation, or is silently skipped.
"""

from __future__ import annotations

import argparse
from datetime import UTC, datetime
import json
from pathlib import Path
import signal
import sys
import threading
import uuid

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from backend.core.config import Settings, get_settings  # noqa: E402
from backend.core.domain import PaperSessionStatus  # noqa: E402
from backend.execution.fees import FeeScheduleService  # noqa: E402
from backend.execution.paper_engine import PaperTradingEngine  # noqa: E402
from backend.execution.reconciliation import ExecutionReconciliationService  # noqa: E402
from backend.market_data.calendars import MarketCalendarService  # noqa: E402
from backend.market_data.ingestion import MarketDataIngestionService  # noqa: E402
from backend.market_data.instruments import InstrumentService  # noqa: E402
from backend.market_data.providers.csv_provider import CsvMarketDataProvider  # noqa: E402
from backend.market_data.providers.external_eod import StooqEodProvider  # noqa: E402
from backend.monitoring.logging import sanitize_sensitive_text  # noqa: E402
from backend.risk.policies import RiskPolicyService  # noqa: E402
from backend.storage.database import DatabaseManager  # noqa: E402
from backend.storage.models.instruments import InstrumentModel  # noqa: E402
from backend.storage.models.paper_trading import PaperTradingSessionModel  # noqa: E402
from backend.storage.models.portfolio import PortfolioAccountModel  # noqa: E402


def _resolve_instrument(session: Session, ref: str) -> InstrumentModel:
    cleaned = ref.strip()
    if ":" in cleaned:
        exchange, symbol = cleaned.split(":", 1)
        row = session.execute(
            select(InstrumentModel).where(
                InstrumentModel.exchange == exchange.strip().upper(),
                InstrumentModel.symbol == symbol.strip().upper(),
            )
        ).scalar_one_or_none()
        if row is not None:
            return row
    try:
        inst_uuid = uuid.UUID(cleaned)
        return InstrumentService().get_instrument(session, inst_uuid)
    except ValueError as exc:
        raise ValueError(f"Instrument '{ref}' not found as EXCHANGE:SYMBOL or UUID.") from exc


def execute_isolated_cycle(
    session_factory: sessionmaker[Session],
    settings: Settings,
    *,
    csv_imports: list[tuple[str, str, Path]] | None = None,
    stooq_imports: list[tuple[str, str]] | None = None,
    process_all_running: bool = True,
    reconcile_accounts: bool = True,
    as_of_utc: datetime | None = None,
    stooq_provider: StooqEodProvider | None = None,
) -> dict[str, object]:
    """Execute one cycle with independent transactions per import, session, and account."""
    if settings.LIVE_TRADING_ENABLED:
        raise RuntimeError("LIVE_TRADING_ENABLED must remain false.")

    inst_svc = InstrumentService()
    ingestion = MarketDataIngestionService(inst_svc)
    cal_svc = MarketCalendarService()
    csv_provider = CsvMarketDataProvider()
    ext_eod = stooq_provider or StooqEodProvider()

    ingested: list[dict[str, object]] = []
    session_results: list[dict[str, object]] = []
    reconciliations: list[dict[str, object]] = []
    errors: list[dict[str, str]] = []
    discrepancies_total = 0

    # Ensure reference defaults exist cleanly before independent work units
    with session_factory() as init_sess:
        MarketCalendarService().seed_defaults(init_sess)
        FeeScheduleService().seed_defaults(init_sess)
        RiskPolicyService().seed_default_policy(init_sess)
        init_sess.commit()

    # 1. Independent CSV imports
    for inst_ref, timeframe, csv_path in csv_imports or []:
        with session_factory() as s:
            try:
                inst = _resolve_instrument(s, inst_ref)
                spec = inst_svc.to_spec(inst)
                cal = cal_svc.get_calendar(s, inst.calendar_code)
                batch = csv_provider.parse_csv_text(
                    csv_path.read_text(encoding="utf-8"),
                    spec,
                    timeframe=timeframe,
                    session_close_local=cal.session_close_local,
                )
                summary = ingestion.ingest_batch(s, inst.id, batch)
                s.commit()
                ingested.append(
                    {
                        "instrument": f"{inst.exchange}:{inst.symbol}",
                        "provider": summary.provider,
                        "timeframe": timeframe,
                        "bars_inserted": summary.bars_inserted,
                        "bars_skipped": summary.bars_skipped,
                        "is_delayed": summary.is_delayed,
                    }
                )
            except Exception as exc:
                s.rollback()
                errors.append(
                    {
                        "stage": "csv_ingest",
                        "target": f"{inst_ref}@{timeframe}",
                        "error": sanitize_sensitive_text(str(exc)),
                    }
                )

    # 2. Independent Stooq delayed EOD imports
    for inst_ref, stooq_sym in stooq_imports or []:
        with session_factory() as s:
            try:
                inst = _resolve_instrument(s, inst_ref)
                spec = inst_svc.to_spec(inst)
                cal = cal_svc.get_calendar(s, inst.calendar_code)
                batch = ext_eod.fetch_daily_bars(
                    spec, stooq_sym, session_close_local=cal.session_close_local
                )
                summary = ingestion.ingest_batch(s, inst.id, batch)
                s.commit()
                ingested.append(
                    {
                        "instrument": f"{inst.exchange}:{inst.symbol}",
                        "provider": summary.provider,
                        "timeframe": "1d",
                        "bars_inserted": summary.bars_inserted,
                        "bars_skipped": summary.bars_skipped,
                        "is_delayed": summary.is_delayed,
                        "delay_minutes": summary.delay_minutes,
                    }
                )
            except Exception as exc:
                s.rollback()
                errors.append(
                    {
                        "stage": "stooq_ingest",
                        "target": f"{inst_ref}={stooq_sym}",
                        "error": sanitize_sensitive_text(str(exc)),
                    }
                )

    # 3. Process pending bars per RUNNING session in independent transactions
    if process_all_running:
        with session_factory() as list_sess:
            running_sessions = list(
                list_sess.execute(
                    select(PaperTradingSessionModel.id, PaperTradingSessionModel.name)
                    .where(PaperTradingSessionModel.status == PaperSessionStatus.RUNNING.value)
                    .order_by(PaperTradingSessionModel.created_at.asc())
                ).all()
            )
        engine = PaperTradingEngine(settings=settings)
        for sess_id, sess_name in running_sessions:
            with session_factory() as ps_sess:
                try:
                    bar_res = engine.process_pending_bars(
                        ps_sess,
                        paper_session_id=sess_id,
                        as_of_utc=as_of_utc,
                        request_id=f"cycle-{uuid.uuid4().hex[:10]}",
                    )
                    ps_sess.commit()
                    statuses = [r.status for r in bar_res]
                    blocked_bars = sum(
                        1
                        for r in bar_res
                        if r.status
                        in {"GAP_BLOCKED", "STALE_DATA", "DELAYED_DATA", "EOD_DISALLOWED"}
                    )
                    session_results.append(
                        {
                            "session_id": str(sess_id),
                            "name": sess_name,
                            "status": "OK",
                            "bars_evaluated": len(bar_res),
                            "bars_filled": sum(r.orders_filled for r in bar_res),
                            "blocked_bars": blocked_bars,
                            "statuses": statuses,
                        }
                    )
                except Exception as exc:
                    ps_sess.rollback()
                    err_msg = sanitize_sensitive_text(str(exc))
                    session_results.append(
                        {
                            "session_id": str(sess_id),
                            "name": sess_name,
                            "status": "FAILED",
                            "error": err_msg,
                        }
                    )
                    errors.append(
                        {
                            "stage": "process_session",
                            "target": f"{sess_name} ({sess_id})",
                            "error": err_msg,
                        }
                    )

    # 4. Reconcile every account independently (runs even if an earlier step failed)
    if reconcile_accounts:
        with session_factory() as acct_list_sess:
            accounts = list(
                acct_list_sess.execute(
                    select(PortfolioAccountModel.id, PortfolioAccountModel.name).order_by(
                        PortfolioAccountModel.created_at.asc()
                    )
                ).all()
            )
        rec_svc = ExecutionReconciliationService(settings=settings)
        for acct_id, acct_name in accounts:
            with session_factory() as rec_sess:
                try:
                    rep = rec_svc.reconcile_account(
                        rec_sess,
                        account_id=acct_id,
                        persist=True,
                        request_id=f"cycle-rec-{uuid.uuid4().hex[:8]}",
                    )
                    rec_sess.commit()
                    discrepancies_total += rep.discrepancy_count
                    reconciliations.append(
                        {
                            "account_id": str(acct_id),
                            "account_name": acct_name,
                            "status": rep.status,
                            "discrepancy_count": rep.discrepancy_count,
                        }
                    )
                except Exception as exc:
                    rec_sess.rollback()
                    err_msg = sanitize_sensitive_text(str(exc))
                    reconciliations.append(
                        {
                            "account_id": str(acct_id),
                            "account_name": acct_name,
                            "status": "FAILED",
                            "error": err_msg,
                        }
                    )
                    errors.append(
                        {
                            "stage": "reconcile_account",
                            "target": f"{acct_name} ({acct_id})",
                            "error": err_msg,
                        }
                    )

    return {
        "timestamp_utc": datetime.now(UTC).isoformat(),
        "live_trading_enabled": False,
        "ingested": ingested,
        "sessions": session_results,
        "reconciliations": reconciliations,
        "discrepancies_total": discrepancies_total,
        "errors": errors,
        "errors_total": len(errors),
    }


def execute_paper_cycle(
    session: Session,
    settings: Settings,
    *,
    csv_imports: list[tuple[str, str, Path]] | None = None,
    stooq_imports: list[tuple[str, str]] | None = None,
    process_all_running: bool = True,
    reconcile_accounts: bool = True,
    as_of_utc: datetime | None = None,
    stooq_provider: StooqEodProvider | None = None,
) -> dict[str, object]:
    """Single-session helper wrapper delegating to isolated cycle runner cleanly."""
    bind = session.get_bind()
    factory = sessionmaker(bind=bind, autoflush=False, expire_on_commit=False)
    if session.in_transaction():
        session.commit()
    return execute_isolated_cycle(
        factory,
        settings,
        csv_imports=csv_imports,
        stooq_imports=stooq_imports,
        process_all_running=process_all_running,
        reconcile_accounts=reconcile_accounts,
        as_of_utc=as_of_utc,
        stooq_provider=stooq_provider,
    )


def _parse_csv_specs(values: list[str]) -> list[tuple[str, str, Path]]:
    parsed: list[tuple[str, str, Path]] = []
    for raw in values:
        if "=" not in raw or "@" not in raw.split("=", 1)[0]:
            raise ValueError(
                f"Invalid --csv format '{raw}'. Expected EXCHANGE:SYMBOL@TIMEFRAME=path.csv."
            )
        left, path_str = raw.split("=", 1)
        inst_ref, timeframe = left.rsplit("@", 1)
        p = Path(path_str.strip())
        if not p.is_file():
            raise FileNotFoundError(f"CSV file not found: {p}")
        parsed.append((inst_ref.strip(), timeframe.strip(), p))
    return parsed


def _parse_stooq_specs(values: list[str]) -> list[tuple[str, str]]:
    parsed: list[tuple[str, str]] = []
    for raw in values:
        if "=" not in raw:
            raise ValueError(
                f"Invalid --stooq format '{raw}'. Expected EXCHANGE:SYMBOL=stooq_symbol."
            )
        inst_ref, stooq_sym = raw.split("=", 1)
        parsed.append((inst_ref.strip(), stooq_sym.strip()))
    return parsed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Run local Phase 6 paper-trading ingestion, execution, and reconciliation cycles."
        )
    )
    parser.add_argument(
        "--csv",
        action="append",
        default=[],
        help="Optional CSV import in format EXCHANGE:SYMBOL@TIMEFRAME=path/to/file.csv",
    )
    parser.add_argument(
        "--stooq",
        action="append",
        default=[],
        help="Optional free Stooq EOD feed in format EXCHANGE:SYMBOL=stooq_symbol",
    )
    parser.add_argument(
        "--no-process",
        action="store_true",
        help="Skip processing pending bars on RUNNING sessions.",
    )
    parser.add_argument(
        "--no-reconcile",
        action="store_true",
        help="Skip portfolio accounting reconciliation.",
    )
    parser.add_argument(
        "--watch",
        action="store_true",
        help="Poll continuously in a local loop instead of exiting after one cycle.",
    )
    parser.add_argument(
        "--interval-seconds",
        type=int,
        default=60,
        help="Polling interval when --watch is enabled (minimum 5).",
    )
    parser.add_argument(
        "--max-cycles",
        type=int,
        default=0,
        help="Optional max iterations when --watch is set (0 = run until Ctrl+C).",
    )
    args = parser.parse_args(argv)

    if args.interval_seconds < 5:
        print("FAIL: --interval-seconds must be >= 5.", file=sys.stderr)
        return 2

    try:
        settings = get_settings()
    except ValidationError as exc:
        print(f"FAIL: Invalid configuration: {sanitize_sensitive_text(str(exc))}", file=sys.stderr)
        return 2
    if settings.LIVE_TRADING_ENABLED:
        print("FAIL: LIVE_TRADING_ENABLED must remain false.", file=sys.stderr)
        return 2
    if not settings.is_database_configured:
        print("FAIL: DATABASE_URL is not configured.", file=sys.stderr)
        return 2

    try:
        csv_specs = _parse_csv_specs(args.csv)
        stooq_specs = _parse_stooq_specs(args.stooq)
    except (ValueError, FileNotFoundError) as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 2

    stop_event = threading.Event()

    def _request_stop(_signum: int, _frame: object) -> None:
        stop_event.set()

    signal.signal(signal.SIGINT, _request_stop)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _request_stop)
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, _request_stop)

    mgr = DatabaseManager(settings)
    cycles_done = 0
    exit_code = 0
    try:
        factory = mgr.get_session_factory()
        while not stop_event.is_set():
            cycles_done += 1
            try:
                out = execute_isolated_cycle(
                    factory,
                    settings,
                    csv_imports=csv_specs,
                    stooq_imports=stooq_specs,
                    process_all_running=not args.no_process,
                    reconcile_accounts=not args.no_reconcile,
                )
                print(json.dumps(out))
                discrepancies = int(str(out.get("discrepancies_total", 0)))
                err_cnt = int(str(out.get("errors_total", 0)))
                if discrepancies > 0 or err_cnt > 0:
                    exit_code = 1
            except Exception as exc:
                exit_code = 1
                print(
                    json.dumps(
                        {
                            "timestamp_utc": datetime.now(UTC).isoformat(),
                            "cycle": cycles_done,
                            "live_trading_enabled": False,
                            "status": "CYCLE_DB_OR_RUNTIME_ERROR",
                            "error": sanitize_sensitive_text(str(exc)),
                        }
                    )
                )
            if not args.watch:
                break
            if args.max_cycles > 0 and cycles_done >= args.max_cycles:
                break
            stop_event.wait(timeout=args.interval_seconds)
        if stop_event.is_set():
            print(json.dumps({"status": "STOPPED_BY_OPERATOR", "cycles_completed": cycles_done}))
    except KeyboardInterrupt:
        print(json.dumps({"status": "STOPPED_BY_OPERATOR", "cycles_completed": cycles_done}))
    finally:
        mgr.dispose()
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
