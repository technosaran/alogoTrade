"""Zero-cost local paper-trading operational cycle runner (ingestion, bar replay, reconcile).

Supports one-shot execution (suitable for Windows Task Scheduler or cron) as well as a bounded
local polling loop (`--watch --interval-seconds 60`) operating under least-privilege `quant_app`
with `LIVE_TRADING_ENABLED=false` permanently enforced.
"""

from __future__ import annotations

import argparse
from datetime import UTC, datetime
import json
from pathlib import Path
import sys
import time
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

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
    """Run one deterministic paper-trading cycle: ingest -> process pending bars -> reconcile."""
    if settings.LIVE_TRADING_ENABLED:
        raise RuntimeError("LIVE_TRADING_ENABLED must remain false.")

    MarketCalendarService().seed_defaults(session)
    FeeScheduleService().seed_defaults(session)
    RiskPolicyService().seed_default_policy(session)

    inst_svc = InstrumentService()
    ingestion = MarketDataIngestionService(inst_svc)
    cal_svc = MarketCalendarService()
    csv_provider = CsvMarketDataProvider()
    ext_eod = stooq_provider or StooqEodProvider()

    ingested: list[dict[str, object]] = []
    for inst_ref, timeframe, csv_path in csv_imports or []:
        inst = _resolve_instrument(session, inst_ref)
        spec = inst_svc.to_spec(inst)
        cal = cal_svc.get_calendar(session, inst.calendar_code)
        batch = csv_provider.parse_csv_text(
            csv_path.read_text(encoding="utf-8"),
            spec,
            timeframe=timeframe,
            session_close_local=cal.session_close_local,
        )
        summary = ingestion.ingest_batch(session, inst.id, batch)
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

    for inst_ref, stooq_sym in stooq_imports or []:
        inst = _resolve_instrument(session, inst_ref)
        spec = inst_svc.to_spec(inst)
        cal = cal_svc.get_calendar(session, inst.calendar_code)
        batch = ext_eod.fetch_daily_bars(
            spec, stooq_sym, session_close_local=cal.session_close_local
        )
        summary = ingestion.ingest_batch(session, inst.id, batch)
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

    session_results: list[dict[str, object]] = []
    if process_all_running:
        engine = PaperTradingEngine(settings=settings)
        running_sessions = list(
            session.execute(
                select(PaperTradingSessionModel)
                .where(PaperTradingSessionModel.status == PaperSessionStatus.RUNNING.value)
                .order_by(PaperTradingSessionModel.created_at.asc())
            )
            .scalars()
            .all()
        )
        for ps in running_sessions:
            bar_res = engine.process_pending_bars(
                session,
                paper_session_id=ps.id,
                as_of_utc=as_of_utc,
                request_id=f"cycle-{uuid.uuid4().hex[:10]}",
            )
            session_results.append(
                {
                    "session_id": str(ps.id),
                    "name": ps.name,
                    "bars_evaluated": len(bar_res),
                    "bars_filled": sum(r.orders_filled for r in bar_res),
                    "statuses": [r.status for r in bar_res],
                }
            )

    reconciliations: list[dict[str, object]] = []
    discrepancies_total = 0
    if reconcile_accounts:
        rec_svc = ExecutionReconciliationService(settings=settings)
        account_rows = list(
            session.execute(
                select(PortfolioAccountModel).order_by(PortfolioAccountModel.created_at.asc())
            )
            .scalars()
            .all()
        )
        for acct in account_rows:
            rep = rec_svc.reconcile_account(
                session,
                account_id=acct.id,
                persist=True,
                request_id=f"cycle-rec-{uuid.uuid4().hex[:8]}",
            )
            discrepancies_total += rep.discrepancy_count
            reconciliations.append(
                {
                    "account_id": str(acct.id),
                    "account_name": acct.name,
                    "status": rep.status,
                    "discrepancy_count": rep.discrepancy_count,
                }
            )

    return {
        "timestamp_utc": datetime.now(UTC).isoformat(),
        "live_trading_enabled": False,
        "ingested": ingested,
        "sessions": session_results,
        "reconciliations": reconciliations,
        "discrepancies_total": discrepancies_total,
    }


def _parse_csv_specs(values: list[str]) -> list[tuple[str, str, Path]]:
    parsed: list[tuple[str, str, Path]] = []
    for raw in values:
        # Format: EXCHANGE:SYMBOL@TIMEFRAME=path/to/file.csv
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

    settings = get_settings()
    if settings.LIVE_TRADING_ENABLED:
        print("FAIL: LIVE_TRADING_ENABLED must remain false.", file=sys.stderr)
        return 2
    if not settings.is_database_configured:
        print("FAIL: DATABASE_URL is not configured.", file=sys.stderr)
        return 2

    csv_specs = _parse_csv_specs(args.csv)
    stooq_specs = _parse_stooq_specs(args.stooq)
    mgr = DatabaseManager(settings)
    cycles_done = 0
    exit_code = 0
    try:
        while True:
            cycles_done += 1
            with mgr.get_session_factory()() as session:
                out = execute_paper_cycle(
                    session,
                    settings,
                    csv_imports=csv_specs,
                    stooq_imports=stooq_specs,
                    process_all_running=not args.no_process,
                    reconcile_accounts=not args.no_reconcile,
                )
                session.commit()
            print(json.dumps(out))
            discrepancies = int(str(out.get("discrepancies_total", 0)))
            if discrepancies > 0:
                exit_code = 1
            if not args.watch:
                break
            if args.max_cycles > 0 and cycles_done >= args.max_cycles:
                break
            time.sleep(args.interval_seconds)
    except KeyboardInterrupt:
        print(json.dumps({"status": "STOPPED_BY_OPERATOR", "cycles_completed": cycles_done}))
    finally:
        mgr.dispose()
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
