"""Phase 6 read-only paper trading monitoring, equity curve, risk headroom, and reporting."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_DOWN, Decimal
import uuid
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.core.config import Settings
from backend.core.domain import (
    TERMINAL_ORDER_STATUSES,
    EntrySide,
    OrderSide,
    OrderStatus,
    PaperSessionStatus,
)
from backend.core.exceptions import ResourceNotFoundError
from backend.core.money import ZERO, quantize_to_step, round_money
from backend.market_data.calendars import (
    _BAR_TIMEFRAME_DELTAS,
    DEFAULT_CALENDAR_OVERRIDES,
    DEFAULT_CALENDARS,
    validate_timezone_name,
)
from backend.market_data.ingestion import INTRADAY_BAR_TIMEFRAMES, MarketDataIngestionService
from backend.portfolio.ledger import PortfolioAccountingService, compute_split_quantity
from backend.storage.models.calendars import CalendarOverrideModel, TradingCalendarModel
from backend.storage.models.instruments import InstrumentModel
from backend.storage.models.market_data import DataQualityEventModel, OhlcvBarModel
from backend.storage.models.orders_and_audit import (
    OrderFillModel,
    OrderModel,
    OrderStateTransitionModel,
    RiskEvaluationModel,
    RiskPolicyModel,
)
from backend.storage.models.paper_trading import (
    ExecutionReconciliationRunModel,
    PaperSessionEventModel,
    PaperTradingSessionModel,
)
from backend.storage.models.portfolio import (
    JournalEntryModel,
    LedgerPostingModel,
    PortfolioAccountModel,
    PortfolioCorporateActionModel,
    PositionModel,
)

_CASH_CODES: frozenset[str] = frozenset({"ASSET:CASH", "ASSET:RESERVED_CASH"})
_PCT_HUNDRED = Decimal("100")
_BPS_SCALE = Decimal("10000")
_TIMEFRAME_PRIORITY: dict[str, int] = {"1m": 0, "5m": 1, "15m": 2, "1h": 3, "1d": 4}

# Canonical daily EOD observation statuses (fail closed on anything != VERIFIED_EOD).
EOD_STATUS_VERIFIED = "VERIFIED_EOD"
EOD_STATUS_INCOMPLETE_SESSION = "INCOMPLETE_SESSION"
EOD_STATUS_MISSING_MARKET_DATA = "MISSING_MARKET_DATA"
EOD_STATUS_STALE_DATA = "STALE_DATA"
EOD_STATUS_INVALID_SESSION = "INVALID_SESSION"
EOD_STATUS_UNAVAILABLE = "UNAVAILABLE"


@dataclass(frozen=True, slots=True)
class _InstrumentSessionClose:
    status: str
    close_price: Decimal | None
    close_ts: datetime | None
    session_open_utc: datetime | None
    session_close_utc: datetime | None
    is_trading_session: bool
    coverage_known: bool
    reason: str


def _resolve_session_bounds_for_date(
    cal: TradingCalendarModel | None,
    overrides_by_date: dict[date, CalendarOverrideModel],
    session_date: date,
) -> tuple[bool, bool, datetime | None, datetime | None, str]:
    """Return (is_open_session, coverage_known, open_utc, close_utc, reason) for local date."""
    if cal is None:
        return False, False, None, None, "Missing exchange trading calendar."
    if (
        cal.coverage_start_date is None
        or cal.coverage_end_date is None
        or session_date < cal.coverage_start_date
        or session_date > cal.coverage_end_date
    ):
        return (
            False,
            False,
            None,
            None,
            (
                f"Date {session_date.isoformat()} outside calendar '{cal.code}' coverage "
                f"({cal.coverage_start_date}..{cal.coverage_end_date})."
            ),
        )

    tz = validate_timezone_name(cal.timezone)
    ov = overrides_by_date.get(session_date)
    if ov is not None:
        if ov.is_closed:
            return False, True, None, None, f"Closed ({ov.override_type}): {ov.name}."
        open_t = ov.open_local or cal.session_open_local
        close_t = ov.close_local or cal.session_close_local
        reason = f"{ov.override_type} ({ov.name})"
    else:
        if session_date.weekday() not in set(cal.trading_weekdays):
            return False, True, None, None, "Closed on non-trading weekday/weekend."
        open_t = cal.session_open_local
        close_t = cal.session_close_local
        reason = "Regular trading session"

    open_utc = datetime(
        session_date.year,
        session_date.month,
        session_date.day,
        open_t.hour,
        open_t.minute,
        open_t.second,
        tzinfo=tz,
    ).astimezone(UTC)
    close_utc = datetime(
        session_date.year,
        session_date.month,
        session_date.day,
        close_t.hour,
        close_t.minute,
        close_t.second,
        tzinfo=tz,
    ).astimezone(UTC)
    if close_utc <= open_utc:
        return False, True, None, None, f"Invalid session window {open_t}..{close_t}."
    return True, True, open_utc, close_utc, reason


def _is_valid_ohlcv_bar(bar: OhlcvBarModel) -> bool:
    return (
        bar.delay_minutes >= 0
        and bar.open > ZERO
        and bar.close > ZERO
        and bar.low > ZERO
        and bar.high >= bar.low
        and bar.volume >= ZERO
        and bar.high >= max(bar.open, bar.close)
        and bar.low <= min(bar.open, bar.close)
    )


def _validate_instrument_session_close(
    *,
    inst: InstrumentModel,
    cal: TradingCalendarModel | None,
    overrides_by_date: dict[date, CalendarOverrideModel],
    bars_on_date_by_tf: dict[str, list[OhlcvBarModel]],
    has_prior_bars: bool,
    conflict_timestamps: set[datetime],
    session_date: date,
    eval_now: datetime,
    settings: Settings,
) -> _InstrumentSessionClose:
    """Strictly validate an instrument's end-of-session close on exchange-local session_date."""
    is_open, cov_known, open_utc, close_utc, sess_reason = _resolve_session_bounds_for_date(
        cal, overrides_by_date, session_date
    )
    if not cov_known or not is_open or open_utc is None or close_utc is None:
        return _InstrumentSessionClose(
            status=EOD_STATUS_INVALID_SESSION,
            close_price=None,
            close_ts=None,
            session_open_utc=None,
            session_close_utc=None,
            is_trading_session=False,
            coverage_known=cov_known,
            reason=sess_reason,
        )

    if eval_now < close_utc:
        return _InstrumentSessionClose(
            status=EOD_STATUS_INCOMPLETE_SESSION,
            close_price=None,
            close_ts=None,
            session_open_utc=open_utc,
            session_close_utc=close_utc,
            is_trading_session=True,
            coverage_known=True,
            reason=(
                f"{inst.exchange}:{inst.symbol} session on {session_date.isoformat()} "
                f"closes at {close_utc.isoformat()}, after evaluation time {eval_now.isoformat()}."
            ),
        )

    # 1. Prefer validated 1d daily session bar for session_date when available.
    daily_raw = bars_on_date_by_tf.get("1d", [])
    if daily_raw:
        daily_sorted = sorted(daily_raw, key=lambda b: (_ensure_utc(b.bar_timestamp), b.id))
        dedup_daily: dict[datetime, OhlcvBarModel] = {}
        for br in daily_sorted:
            b_ts = _ensure_utc(br.bar_timestamp)
            if b_ts in dedup_daily and dedup_daily[b_ts].close != br.close:
                return _InstrumentSessionClose(
                    status=EOD_STATUS_UNAVAILABLE,
                    close_price=None,
                    close_ts=None,
                    session_open_utc=open_utc,
                    session_close_utc=close_utc,
                    is_trading_session=True,
                    coverage_known=True,
                    reason=(
                        f"{inst.exchange}:{inst.symbol} has conflicting duplicate 1d bars at "
                        f"{b_ts.isoformat()}."
                    ),
                )
            dedup_daily[b_ts] = br

        d_bar = dedup_daily[max(dedup_daily.keys())]
        d_ts = _ensure_utc(d_bar.bar_timestamp)
        if d_ts in conflict_timestamps or not _is_valid_ohlcv_bar(d_bar):
            return _InstrumentSessionClose(
                status=EOD_STATUS_UNAVAILABLE,
                close_price=None,
                close_ts=None,
                session_open_utc=open_utc,
                session_close_utc=close_utc,
                is_trading_session=True,
                coverage_known=True,
                reason=(
                    f"{inst.exchange}:{inst.symbol} 1d bar at {d_ts.isoformat()} failed "
                    "OHLCV integrity or conflict check."
                ),
            )
        avail_at = d_ts + timedelta(minutes=d_bar.delay_minutes)
        if avail_at > eval_now:
            return _InstrumentSessionClose(
                status=EOD_STATUS_INCOMPLETE_SESSION,
                close_price=None,
                close_ts=None,
                session_open_utc=open_utc,
                session_close_utc=close_utc,
                is_trading_session=True,
                coverage_known=True,
                reason=(
                    f"{inst.exchange}:{inst.symbol} 1d closing bar delayed until "
                    f"{avail_at.isoformat()} > {eval_now.isoformat()}."
                ),
            )
        return _InstrumentSessionClose(
            status=EOD_STATUS_VERIFIED,
            close_price=d_bar.close,
            close_ts=d_ts,
            session_open_utc=open_utc,
            session_close_utc=close_utc,
            is_trading_session=True,
            coverage_known=True,
            reason=f"Verified 1d EOD close ({sess_reason}).",
        )

    # 2. Otherwise require a complete intraday bar sequence covering [session_open, session_close].
    intraday_failure: _InstrumentSessionClose | None = None
    for tf in INTRADAY_BAR_TIMEFRAMES:
        tf_bars = bars_on_date_by_tf.get(tf, [])
        if not tf_bars:
            continue
        step = _BAR_TIMEFRAME_DELTAS[tf]
        sorted_bars = sorted(tf_bars, key=lambda b: (_ensure_utc(b.bar_timestamp), b.id))
        dedup_intra: dict[datetime, OhlcvBarModel] = {}
        has_conflict = False
        has_invalid_ohlcv = False
        for br in sorted_bars:
            b_ts = _ensure_utc(br.bar_timestamp)
            if b_ts < open_utc or b_ts > close_utc:
                continue
            if not _is_valid_ohlcv_bar(br):
                has_invalid_ohlcv = True
                break
            if b_ts in dedup_intra and dedup_intra[b_ts].close != br.close:
                has_conflict = True
                break
            if b_ts in conflict_timestamps:
                has_conflict = True
                break
            dedup_intra[b_ts] = br

        if has_conflict or has_invalid_ohlcv:
            return _InstrumentSessionClose(
                status=EOD_STATUS_UNAVAILABLE,
                close_price=None,
                close_ts=None,
                session_open_utc=open_utc,
                session_close_utc=close_utc,
                is_trading_session=True,
                coverage_known=True,
                reason=(
                    f"{inst.exchange}:{inst.symbol} {tf} bars contain conflicting records."
                    if has_conflict
                    else f"{inst.exchange}:{inst.symbol} {tf} bars contain invalid OHLCV values."
                ),
            )

        if not dedup_intra:
            intraday_failure = _InstrumentSessionClose(
                status=EOD_STATUS_INCOMPLETE_SESSION,
                close_price=None,
                close_ts=None,
                session_open_utc=open_utc,
                session_close_utc=close_utc,
                is_trading_session=True,
                coverage_known=True,
                reason=(
                    f"{inst.exchange}:{inst.symbol} has no {tf} bars within session "
                    f"[{open_utc.isoformat()}..{close_utc.isoformat()}]."
                ),
            )
            continue

        ordered_ts = sorted(dedup_intra.keys())
        first_ts = ordered_ts[0]
        last_ts = ordered_ts[-1]
        if (first_ts - open_utc) > step:
            intraday_failure = _InstrumentSessionClose(
                status=EOD_STATUS_INCOMPLETE_SESSION,
                close_price=None,
                close_ts=None,
                session_open_utc=open_utc,
                session_close_utc=close_utc,
                is_trading_session=True,
                coverage_known=True,
                reason=(
                    f"{inst.exchange}:{inst.symbol} {tf} stream missing opening bar(s) "
                    f"(first={first_ts.isoformat()}, open={open_utc.isoformat()})."
                ),
            )
            continue

        missing_mid = False
        for k in range(1, len(ordered_ts)):
            if (ordered_ts[k] - ordered_ts[k - 1]) > step:
                intraday_failure = _InstrumentSessionClose(
                    status=EOD_STATUS_INCOMPLETE_SESSION,
                    close_price=None,
                    close_ts=None,
                    session_open_utc=open_utc,
                    session_close_utc=close_utc,
                    is_trading_session=True,
                    coverage_known=True,
                    reason=(
                        f"{inst.exchange}:{inst.symbol} {tf} stream missing intermediate bar(s) "
                        f"between {ordered_ts[k - 1].isoformat()} and {ordered_ts[k].isoformat()}."
                    ),
                )
                missing_mid = True
                break
        if missing_mid:
            continue

        if (close_utc - last_ts) > step:
            intraday_failure = _InstrumentSessionClose(
                status=EOD_STATUS_INCOMPLETE_SESSION,
                close_price=None,
                close_ts=None,
                session_open_utc=open_utc,
                session_close_utc=close_utc,
                is_trading_session=True,
                coverage_known=True,
                reason=(
                    f"{inst.exchange}:{inst.symbol} {tf} stream missing closing bar(s) "
                    f"(last={last_ts.isoformat()}, close={close_utc.isoformat()})."
                ),
            )
            continue

        last_bar = dedup_intra[last_ts]
        if not _is_valid_ohlcv_bar(last_bar):
            return _InstrumentSessionClose(
                status=EOD_STATUS_UNAVAILABLE,
                close_price=None,
                close_ts=None,
                session_open_utc=open_utc,
                session_close_utc=close_utc,
                is_trading_session=True,
                coverage_known=True,
                reason=f"{inst.exchange}:{inst.symbol} final {tf} bar failed OHLCV validation.",
            )

        avail_at = last_ts + timedelta(minutes=last_bar.delay_minutes)
        if avail_at > eval_now:
            intraday_failure = _InstrumentSessionClose(
                status=EOD_STATUS_INCOMPLETE_SESSION,
                close_price=None,
                close_ts=None,
                session_open_utc=open_utc,
                session_close_utc=close_utc,
                is_trading_session=True,
                coverage_known=True,
                reason=(
                    f"{inst.exchange}:{inst.symbol} final {tf} bar delayed until "
                    f"{avail_at.isoformat()} > {eval_now.isoformat()}."
                ),
            )
            continue

        if (
            last_bar.is_delayed
            and last_bar.delay_minutes > settings.PAPER_MAX_INTRADAY_DELAY_MINUTES
            and not settings.PAPER_ALLOW_DELAYED_EXECUTION
        ):
            intraday_failure = _InstrumentSessionClose(
                status=EOD_STATUS_STALE_DATA,
                close_price=None,
                close_ts=None,
                session_open_utc=open_utc,
                session_close_utc=close_utc,
                is_trading_session=True,
                coverage_known=True,
                reason=(
                    f"{inst.exchange}:{inst.symbol} final {tf} bar delay "
                    f"({last_bar.delay_minutes}m) exceeds allowed intraday delay "
                    f"({settings.PAPER_MAX_INTRADAY_DELAY_MINUTES}m)."
                ),
            )
            continue

        return _InstrumentSessionClose(
            status=EOD_STATUS_VERIFIED,
            close_price=last_bar.close,
            close_ts=last_ts,
            session_open_utc=open_utc,
            session_close_utc=close_utc,
            is_trading_session=True,
            coverage_known=True,
            reason=f"Verified final {tf} session close ({sess_reason}).",
        )

    if intraday_failure is not None:
        return intraday_failure

    # 3. No bars on session_date at all -> never forward-fill stale prior closes.
    if has_prior_bars:
        return _InstrumentSessionClose(
            status=EOD_STATUS_STALE_DATA,
            close_price=None,
            close_ts=None,
            session_open_utc=open_utc,
            session_close_utc=close_utc,
            is_trading_session=True,
            coverage_known=True,
            reason=(
                f"No market bar for {inst.exchange}:{inst.symbol} on {session_date.isoformat()}; "
                "refusing to forward-fill prior-session price as EOD."
            ),
        )
    return _InstrumentSessionClose(
        status=EOD_STATUS_MISSING_MARKET_DATA,
        close_price=None,
        close_ts=None,
        session_open_utc=open_utc,
        session_close_utc=close_utc,
        is_trading_session=True,
        coverage_known=True,
        reason=(
            f"No market bars available for {inst.exchange}:{inst.symbol} on or before "
            f"{session_date.isoformat()}."
        ),
    )


def _build_canonical_daily_equity_curve(
    *,
    account: PortfolioAccountModel,
    tz: ZoneInfo,
    eval_now: datetime,
    instruments: dict[uuid.UUID, InstrumentModel],
    calendars: dict[str, TradingCalendarModel],
    overrides_by_cal: dict[str, dict[date, CalendarOverrideModel]],
    journal_entries: list[JournalEntryModel],
    postings_by_entry: dict[uuid.UUID, list[LedgerPostingModel]],
    corp_actions: list[PortfolioCorporateActionModel],
    fills: list[OrderFillModel],
    order_by_id: dict[uuid.UUID, OrderModel],
    bars_by_inst: dict[uuid.UUID, list[OhlcvBarModel]],
    conflict_ts_by_inst: dict[uuid.UUID, set[datetime]],
    seeded_positions: list[PositionModel],
    settings: Settings,
) -> list[dict[str, object]]:
    """Build canonical daily EOD equity series with explicit per-session quality statuses."""
    non_bar_events: list[tuple[datetime, int, int, str, object]] = []
    for je in journal_entries:
        non_bar_events.append((_ensure_utc(je.occurred_at), 0, 0, str(je.id), je))
    for ca in corp_actions:
        if ca.action_type == "SPLIT" or (
            ca.action_type == "RIGHTS"
            and ca.rights_policy == "SUBSCRIBE"
            and (ca.subscribed_quantity or ZERO) > ZERO
        ):
            non_bar_events.append((_ensure_utc(ca.effective_at), 1, 0, str(ca.id), ca))
    for fl in fills:
        side_rank = 0 if order_by_id[fl.order_id].side == OrderSide.BUY.value else 1
        non_bar_events.append((_ensure_utc(fl.filled_at), 2, side_rank, str(fl.id), fl))
    for pos in seeded_positions:
        non_bar_events.append((_ensure_utc(pos.updated_at), 3, 0, str(pos.id), pos))
    non_bar_events.sort(key=lambda item: (item[0], item[1], item[2], item[3]))

    if not non_bar_events:
        return []

    inst_tz_map: dict[uuid.UUID, ZoneInfo] = {}
    inst_bars_by_date_tf: dict[uuid.UUID, dict[date, dict[str, list[OhlcvBarModel]]]] = defaultdict(
        lambda: defaultdict(lambda: defaultdict(list))
    )
    inst_earliest_bar_date: dict[uuid.UUID, date] = {}
    for iid, b_list in bars_by_inst.items():
        inst_obj = instruments.get(iid)
        i_tz = (
            validate_timezone_name(inst_obj.timezone) if inst_obj is not None else ZoneInfo("UTC")
        )
        inst_tz_map[iid] = i_tz
        for br in b_list:
            b_dt = _ensure_utc(br.bar_timestamp).astimezone(i_tz).date()
            inst_bars_by_date_tf[iid][b_dt][br.timeframe].append(br)
        if inst_bars_by_date_tf[iid]:
            inst_earliest_bar_date[iid] = min(inst_bars_by_date_tf[iid].keys())

    first_date = _ensure_utc(non_bar_events[0][0]).astimezone(tz).date()
    for ev_ts, ev_kind, _, _, ev_obj in non_bar_events:
        if ev_kind == 2:
            fl_ev: OrderFillModel = ev_obj  # type: ignore[assignment]
            iid = order_by_id[fl_ev.order_id].instrument_id
            inst_obj = instruments.get(iid)
            if inst_obj is not None:
                i_tz = inst_tz_map.setdefault(iid, validate_timezone_name(inst_obj.timezone))
                first_date = min(first_date, ev_ts.astimezone(i_tz).date())

    last_date = eval_now.astimezone(tz).date()
    for i_tz in inst_tz_map.values():
        last_date = max(last_date, eval_now.astimezone(i_tz).date())

    d_cash = ZERO
    d_qty: dict[uuid.UUID, Decimal] = defaultdict(lambda: ZERO)
    ledger_currency_mismatch = False
    ev_idx = 0
    total_evs = len(non_bar_events)

    def _apply_non_bar_event(ev_item: tuple[datetime, int, int, str, object]) -> None:
        nonlocal d_cash, ledger_currency_mismatch
        _, kind, _, _, payload = ev_item
        if kind == 0:
            je_row: JournalEntryModel = payload  # type: ignore[assignment]
            for line in postings_by_entry.get(je_row.id, []):
                if line.currency.upper() != account.base_currency.upper():
                    ledger_currency_mismatch = True
                    continue
                amt = Decimal(line.amount)
                signed_amt = amt if line.side == EntrySide.DEBIT.value else -amt
                if line.account_code in _CASH_CODES:
                    d_cash += signed_amt
            d_cash = round_money(d_cash)
        elif kind == 1:
            ca_split: PortfolioCorporateActionModel = payload  # type: ignore[assignment]
            inst_meta = instruments.get(ca_split.instrument_id)
            lot_sz = inst_meta.lot_size if inst_meta is not None else Decimal("1")
            if ca_split.action_type == "RIGHTS":
                sub_q = ca_split.subscribed_quantity or ZERO
                d_qty[ca_split.instrument_id] = round_money(d_qty[ca_split.instrument_id] + sub_q)
            else:
                d_qty[ca_split.instrument_id] = compute_split_quantity(
                    d_qty[ca_split.instrument_id],
                    ca_split.ratio,
                    lot_size=lot_sz,
                    rounding_mode=ca_split.rounding_mode,
                )
        elif kind == 2:
            fill_ev: OrderFillModel = payload  # type: ignore[assignment]
            ord_ev = order_by_id[fill_ev.order_id]
            if ord_ev.side == OrderSide.BUY.value:
                d_qty[ord_ev.instrument_id] += fill_ev.fill_quantity
            else:
                d_qty[ord_ev.instrument_id] = max(
                    ZERO, d_qty[ord_ev.instrument_id] - fill_ev.fill_quantity
                )
        else:
            pos_ev: PositionModel = payload  # type: ignore[assignment]
            d_qty[pos_ev.instrument_id] = pos_ev.quantity

    result: list[dict[str, object]] = []
    daily_peak_equity = ZERO
    cur_date = first_date
    while cur_date <= last_date:
        next_mid_tz = datetime(cur_date.year, cur_date.month, cur_date.day, tzinfo=tz) + timedelta(
            days=1
        )
        day_end_tz_utc = min(eval_now, next_mid_tz.astimezone(UTC) - timedelta(microseconds=1))
        had_account_event = False
        day_fill_insts: set[uuid.UUID] = set()
        last_ev_ts: datetime | None = None

        while ev_idx < total_evs and non_bar_events[ev_idx][0] <= day_end_tz_utc:
            ev_item = non_bar_events[ev_idx]
            _apply_non_bar_event(ev_item)
            had_account_event = True
            last_ev_ts = ev_item[0]
            if ev_item[1] == 2:
                fl_x: OrderFillModel = ev_item[4]  # type: ignore[assignment]
                day_fill_insts.add(order_by_id[fl_x.order_id].instrument_id)
            ev_idx += 1

        # Extend cutoff through the close of any held or same-date traded instrument whose
        # exchange session on cur_date ends after day_end_tz_utc (e.g., US market vs IST midnight).
        candidate_ids = {iid for iid, q in d_qty.items() if q > ZERO} | day_fill_insts
        max_close_utc: datetime | None = None
        for iid in candidate_ids:
            inst_obj = instruments.get(iid)
            if inst_obj is None:
                continue
            cal_obj = calendars.get(inst_obj.calendar_code)
            is_open, _, _, close_utc, _ = _resolve_session_bounds_for_date(
                cal_obj, overrides_by_cal.get(inst_obj.calendar_code, {}), cur_date
            )
            if is_open and close_utc is not None:
                if max_close_utc is None or close_utc > max_close_utc:
                    max_close_utc = close_utc

        if max_close_utc is not None and max_close_utc > day_end_tz_utc:
            ext_cutoff = min(eval_now, max_close_utc)
            while ev_idx < total_evs and non_bar_events[ev_idx][0] <= ext_cutoff:
                ev_item = non_bar_events[ev_idx]
                # Only pull in events belonging to cur_date in that instrument's timezone
                pull_in = True
                if ev_item[1] == 2:
                    fl_y: OrderFillModel = ev_item[4]  # type: ignore[assignment]
                    y_iid = order_by_id[fl_y.order_id].instrument_id
                    y_inst = instruments.get(y_iid)
                    if y_inst is not None:
                        y_tz = inst_tz_map.setdefault(
                            y_iid, validate_timezone_name(y_inst.timezone)
                        )
                        if ev_item[0].astimezone(y_tz).date() != cur_date:
                            pull_in = False
                if not pull_in:
                    break
                _apply_non_bar_event(ev_item)
                had_account_event = True
                last_ev_ts = ev_item[0]
                if ev_item[1] == 2:
                    fl_z: OrderFillModel = ev_item[4]  # type: ignore[assignment]
                    day_fill_insts.add(order_by_id[fl_z.order_id].instrument_id)
                ev_idx += 1

        held_ids = sorted((iid for iid, q in d_qty.items() if q > ZERO), key=str)
        has_bar_on_date = any(
            cur_date in inst_bars_by_date_tf.get(iid, {})
            for iid in set(held_ids) | set(bars_by_inst)
        )
        has_activity_on_date = had_account_event or has_bar_on_date

        if not held_ids:
            if had_account_event:
                if ledger_currency_mismatch:
                    result.append(
                        {
                            "trading_date": cur_date,
                            "timestamp": last_ev_ts,
                            "cash_balance": None,
                            "market_value": None,
                            "equity": None,
                            "peak_equity": None,
                            "drawdown_amount": None,
                            "drawdown_pct": None,
                            "status": EOD_STATUS_UNAVAILABLE,
                            "status_reason": "Ledger postings contain non-base currency entries.",
                            "is_trading_session": True,
                            "breaks_continuity": True,
                            "session_open_utc": None,
                            "session_close_utc": None,
                        }
                    )
                else:
                    # Cash-only day with an explicit account event (e.g. deposit or liquidation)
                    cash_status = EOD_STATUS_VERIFIED
                    cash_reason = "Cash-only account balance verified from ledger."
                    cash_trading_sess = True
                    cash_breaks = False
                    sess_open_out: datetime | None = None
                    sess_close_out: datetime | None = None
                    if day_fill_insts:
                        # Liquidation to cash on cur_date: verify traded exchange session closed
                        for f_iid in sorted(day_fill_insts, key=str):
                            f_inst = instruments.get(f_iid)
                            f_cal = calendars.get(f_inst.calendar_code) if f_inst else None
                            f_open, f_cov, f_open_utc, f_close_utc, f_reason = (
                                _resolve_session_bounds_for_date(
                                    f_cal,
                                    overrides_by_cal.get(f_inst.calendar_code, {})
                                    if f_inst
                                    else {},
                                    cur_date,
                                )
                            )
                            if not f_cov or not f_open or f_close_utc is None:
                                cash_status = EOD_STATUS_INVALID_SESSION
                                cash_reason = f_reason
                                cash_trading_sess = False
                                cash_breaks = not f_cov
                                break
                            sess_open_out = f_open_utc
                            sess_close_out = f_close_utc
                            if eval_now < f_close_utc:
                                cash_status = EOD_STATUS_INCOMPLETE_SESSION
                                cash_reason = (
                                    f"Session on {cur_date.isoformat()} closes at "
                                    f"{f_close_utc.isoformat()}, after {eval_now.isoformat()}."
                                )
                                cash_breaks = True
                                break
                    if cash_status == EOD_STATUS_VERIFIED:
                        if d_cash > daily_peak_equity:
                            daily_peak_equity = d_cash
                        d_dd_amt = (
                            round_money(daily_peak_equity - d_cash)
                            if daily_peak_equity > d_cash
                            else ZERO
                        )
                        d_dd_pct = (
                            round_money((d_dd_amt / daily_peak_equity) * _PCT_HUNDRED)
                            if daily_peak_equity > ZERO
                            else ZERO
                        )
                        result.append(
                            {
                                "trading_date": cur_date,
                                "timestamp": last_ev_ts or day_end_tz_utc,
                                "cash_balance": d_cash,
                                "market_value": ZERO,
                                "equity": d_cash,
                                "peak_equity": daily_peak_equity,
                                "drawdown_amount": d_dd_amt,
                                "drawdown_pct": d_dd_pct,
                                "status": cash_status,
                                "status_reason": cash_reason,
                                "is_trading_session": cash_trading_sess,
                                "breaks_continuity": False,
                                "session_open_utc": sess_open_out,
                                "session_close_utc": sess_close_out,
                            }
                        )
                    else:
                        result.append(
                            {
                                "trading_date": cur_date,
                                "timestamp": None,
                                "cash_balance": d_cash,
                                "market_value": None,
                                "equity": None,
                                "peak_equity": None,
                                "drawdown_amount": None,
                                "drawdown_pct": None,
                                "status": cash_status,
                                "status_reason": cash_reason,
                                "is_trading_session": cash_trading_sess,
                                "breaks_continuity": cash_breaks,
                                "session_open_utc": sess_open_out,
                                "session_close_utc": sess_close_out,
                            }
                        )
            cur_date += timedelta(days=1)
            continue

        # Held positions exist on cur_date: validate every held instrument's session close.
        if ledger_currency_mismatch:
            result.append(
                {
                    "trading_date": cur_date,
                    "timestamp": None,
                    "cash_balance": None,
                    "market_value": None,
                    "equity": None,
                    "peak_equity": None,
                    "drawdown_amount": None,
                    "drawdown_pct": None,
                    "status": EOD_STATUS_UNAVAILABLE,
                    "status_reason": "Ledger postings contain non-base currency entries.",
                    "is_trading_session": True,
                    "breaks_continuity": True,
                    "session_open_utc": None,
                    "session_close_utc": None,
                }
            )
            cur_date += timedelta(days=1)
            continue

        per_inst_close: dict[uuid.UUID, _InstrumentSessionClose] = {}
        for iid in held_ids:
            inst_obj = instruments.get(iid)
            if inst_obj is None:
                per_inst_close[iid] = _InstrumentSessionClose(
                    status=EOD_STATUS_UNAVAILABLE,
                    close_price=None,
                    close_ts=None,
                    session_open_utc=None,
                    session_close_utc=None,
                    is_trading_session=True,
                    coverage_known=False,
                    reason=f"Instrument '{iid}' metadata missing.",
                )
                continue
            if inst_obj.currency.upper() != account.base_currency.upper():
                per_inst_close[iid] = _InstrumentSessionClose(
                    status=EOD_STATUS_UNAVAILABLE,
                    close_price=None,
                    close_ts=None,
                    session_open_utc=None,
                    session_close_utc=None,
                    is_trading_session=True,
                    coverage_known=True,
                    reason=(
                        f"Currency mismatch: {inst_obj.exchange}:{inst_obj.symbol} "
                        f"({inst_obj.currency}) != account {account.base_currency}."
                    ),
                )
                continue
            cal_obj = calendars.get(inst_obj.calendar_code)
            earliest_b = inst_earliest_bar_date.get(iid)
            has_prior = earliest_b is not None and earliest_b < cur_date
            per_inst_close[iid] = _validate_instrument_session_close(
                inst=inst_obj,
                cal=cal_obj,
                overrides_by_date=overrides_by_cal.get(inst_obj.calendar_code, {}),
                bars_on_date_by_tf=inst_bars_by_date_tf.get(iid, {}).get(cur_date, {}),
                has_prior_bars=has_prior,
                conflict_timestamps=conflict_ts_by_inst.get(iid, set()),
                session_date=cur_date,
                eval_now=eval_now,
                settings=settings,
            )

        outcomes = list(per_inst_close.values())
        open_times = [o.session_open_utc for o in outcomes if o.session_open_utc is not None]
        close_times = [o.session_close_utc for o in outcomes if o.session_close_utc is not None]
        min_open_utc = min(open_times) if open_times else None
        max_close_utc_res = max(close_times) if close_times else None

        # Unstarted session (e.g., tomorrow in another timezone before open): skip cleanly.
        if min_open_utc is not None and eval_now < min_open_utc and not has_activity_on_date:
            cur_date += timedelta(days=1)
            continue

        all_confirmed_closed = all(
            o.status == EOD_STATUS_INVALID_SESSION and not o.is_trading_session and o.coverage_known
            for o in outcomes
        )
        if all_confirmed_closed:
            if has_activity_on_date:
                result.append(
                    {
                        "trading_date": cur_date,
                        "timestamp": None,
                        "cash_balance": d_cash,
                        "market_value": None,
                        "equity": None,
                        "peak_equity": None,
                        "drawdown_amount": None,
                        "drawdown_pct": None,
                        "status": EOD_STATUS_INVALID_SESSION,
                        "status_reason": "; ".join(o.reason for o in outcomes),
                        "is_trading_session": False,
                        "breaks_continuity": False,
                        "session_open_utc": None,
                        "session_close_utc": None,
                    }
                )
            cur_date += timedelta(days=1)
            continue

        # Priority: UNAVAILABLE -> INVALID_SESSION -> INCOMPLETE_SESSION -> STALE -> MISSING
        day_status: str | None = None
        for candidate_st in (
            EOD_STATUS_UNAVAILABLE,
            EOD_STATUS_INVALID_SESSION,
            EOD_STATUS_INCOMPLETE_SESSION,
            EOD_STATUS_STALE_DATA,
            EOD_STATUS_MISSING_MARKET_DATA,
        ):
            matching = [o for o in outcomes if o.status == candidate_st]
            if matching:
                day_status = candidate_st
                day_reason = "; ".join(o.reason for o in matching)
                break

        if day_status is not None:
            is_sess = day_status != EOD_STATUS_INVALID_SESSION
            result.append(
                {
                    "trading_date": cur_date,
                    "timestamp": None,
                    "cash_balance": d_cash,
                    "market_value": None,
                    "equity": None,
                    "peak_equity": None,
                    "drawdown_amount": None,
                    "drawdown_pct": None,
                    "status": day_status,
                    "status_reason": day_reason,
                    "is_trading_session": is_sess,
                    "breaks_continuity": True,
                    "session_open_utc": min_open_utc,
                    "session_close_utc": max_close_utc_res,
                }
            )
            cur_date += timedelta(days=1)
            continue

        # Every held instrument is VERIFIED_EOD on cur_date.
        mtm_val = round_money(
            sum(
                (d_qty[iid] * (per_inst_close[iid].close_price or ZERO) for iid in held_ids),
                start=ZERO,
            )
        )
        d_eq = round_money(d_cash + mtm_val)
        if d_eq > daily_peak_equity:
            daily_peak_equity = d_eq
        d_dd_amt = round_money(daily_peak_equity - d_eq) if daily_peak_equity > d_eq else ZERO
        d_dd_pct = (
            round_money((d_dd_amt / daily_peak_equity) * _PCT_HUNDRED)
            if daily_peak_equity > ZERO
            else ZERO
        )
        close_timestamps = [o.close_ts for o in outcomes if o.close_ts is not None]
        obs_ts = (
            max(close_timestamps) if close_timestamps else (max_close_utc_res or day_end_tz_utc)
        )
        if last_ev_ts is not None and last_ev_ts > obs_ts:
            obs_ts = last_ev_ts
        result.append(
            {
                "trading_date": cur_date,
                "timestamp": obs_ts,
                "cash_balance": d_cash,
                "market_value": mtm_val,
                "equity": d_eq,
                "peak_equity": daily_peak_equity,
                "drawdown_amount": d_dd_amt,
                "drawdown_pct": d_dd_pct,
                "status": EOD_STATUS_VERIFIED,
                "status_reason": "; ".join(o.reason for o in outcomes),
                "is_trading_session": True,
                "breaks_continuity": False,
                "session_open_utc": min_open_utc,
                "session_close_utc": max_close_utc_res,
            }
        )
        cur_date += timedelta(days=1)

    return result


def _ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _safe_bps_pct(num: Decimal, denom: Decimal) -> Decimal | None:
    if denom <= ZERO:
        return None
    return round_money((num / denom) * _PCT_HUNDRED)


@dataclass(slots=True)
class _StrategyAccumulator:
    strategy_id: str
    sessions_count: int = 0
    running_sessions_count: int = 0
    bars_processed: int = 0
    orders_submitted: int = 0
    orders_filled: int = 0
    orders_rejected: int = 0
    orders_cancelled: int = 0
    orders_expired: int = 0
    fills_count: int = 0
    traded_notional: Decimal = ZERO
    realized_pnl: Decimal = ZERO
    total_fees: Decimal = ZERO
    total_slippage_cost: Decimal = ZERO
    winning_sell_fills: int = 0
    losing_sell_fills: int = 0

    def to_dict(self) -> dict[str, object]:
        return {
            "strategy_id": self.strategy_id,
            "sessions_count": self.sessions_count,
            "running_sessions_count": self.running_sessions_count,
            "bars_processed": self.bars_processed,
            "orders_submitted": self.orders_submitted,
            "orders_filled": self.orders_filled,
            "orders_rejected": self.orders_rejected,
            "orders_cancelled": self.orders_cancelled,
            "orders_expired": self.orders_expired,
            "fills_count": self.fills_count,
            "traded_notional": self.traded_notional,
            "realized_pnl": self.realized_pnl,
            "total_fees": self.total_fees,
            "total_slippage_cost": self.total_slippage_cost,
            "winning_sell_fills": self.winning_sell_fills,
            "losing_sell_fills": self.losing_sell_fills,
        }


@dataclass(frozen=True, slots=True)
class PaperOperationsReport:
    """Consolidated read-only Phase 6 paper operations monitoring and reporting snapshot."""

    account_id: uuid.UUID
    account_name: str
    base_currency: str
    reporting_timezone: str
    as_of_utc: datetime
    cash_balance: Decimal
    reserved_cash: Decimal
    available_cash: Decimal
    realized_pnl: Decimal
    unrealized_pnl: Decimal | None
    equity_value: Decimal | None
    max_drawdown_amount: Decimal | None
    max_drawdown_pct: Decimal | None
    current_drawdown_pct: Decimal | None
    risk_status: dict[str, object]
    execution_quality: dict[str, object]
    equity_curve: list[dict[str, object]]
    daily_equity_curve: list[dict[str, object]]
    daily_summaries: list[dict[str, object]]
    strategy_performance: list[dict[str, object]]
    risk_breaches: list[dict[str, object]]
    data_quality_warnings: list[dict[str, object]]
    latest_reconciliation: dict[str, object]


class PaperOperationsReportService:
    """Read-only Phase 6 reporting over immutable ledger, OMS, session, and market-data tables."""

    def __init__(
        self,
        *,
        settings: Settings,
        portfolio: PortfolioAccountingService | None = None,
        ingestion: MarketDataIngestionService | None = None,
    ) -> None:
        self._settings = settings
        self._ingestion = ingestion or MarketDataIngestionService()
        self._portfolio = portfolio or PortfolioAccountingService(self._ingestion)

    def build_account_report(
        self,
        session: Session,
        account_id: uuid.UUID,
        *,
        as_of_utc: datetime | None = None,
    ) -> PaperOperationsReport:
        """Compute full paper operations report for an account without mutating persisted state."""
        eval_now = _ensure_utc(as_of_utc) if as_of_utc is not None else datetime.now(UTC)
        account = session.get(PortfolioAccountModel, account_id)
        if account is None:
            raise ResourceNotFoundError(f"Portfolio account '{account_id}' not found.")

        tz_name = getattr(account, "reporting_timezone", "UTC")
        tz = validate_timezone_name(tz_name)

        policy = session.execute(
            select(RiskPolicyModel)
            .where(RiskPolicyModel.is_active.is_(True))
            .order_by(RiskPolicyModel.updated_at.desc())
            .limit(1)
        ).scalar_one_or_none()

        instruments = {
            row.id: row for row in session.execute(select(InstrumentModel)).scalars().all()
        }
        calendars = {
            row.code: row for row in session.execute(select(TradingCalendarModel)).scalars().all()
        }

        # Load calendar overrides & conflict events for strict daily EOD session validation.
        relevant_cal_codes = {
            inst.calendar_code for inst in instruments.values() if inst.calendar_code
        }
        overrides_by_cal: dict[str, dict[date, CalendarOverrideModel]] = defaultdict(dict)
        if relevant_cal_codes:
            ov_rows = list(
                session.execute(
                    select(CalendarOverrideModel).where(
                        CalendarOverrideModel.calendar_code.in_(sorted(relevant_cal_codes))
                    )
                )
                .scalars()
                .all()
            )
            for ov in ov_rows:
                overrides_by_cal[ov.calendar_code][ov.session_date] = ov
        for cal_code in relevant_cal_codes:
            cal_obj = calendars.get(cal_code)
            if cal_obj is None:
                default_cal = next((c for c in DEFAULT_CALENDARS if c.code == cal_code), None)
                if default_cal is not None:
                    cal_obj = TradingCalendarModel(
                        code=default_cal.code,
                        exchange=default_cal.exchange,
                        timezone=default_cal.timezone,
                        session_open_local=default_cal.session_open_local,
                        session_close_local=default_cal.session_close_local,
                        trading_weekdays=list(default_cal.trading_weekdays),
                        version=default_cal.version,
                        coverage_start_date=default_cal.coverage_start_date,
                        coverage_end_date=default_cal.coverage_end_date,
                        verification_status=default_cal.verification_status,
                    )
                    calendars[cal_code] = cal_obj
            if cal_obj is not None and cal_obj.verification_status == "SAMPLE_DEFAULT":
                for def_ov in DEFAULT_CALENDAR_OVERRIDES:
                    if (
                        def_ov.calendar_code == cal_code
                        and def_ov.session_date not in overrides_by_cal[cal_code]
                    ):
                        ov_type = def_ov.override_type or (
                            "HOLIDAY" if def_ov.is_closed else "SPECIAL_SESSION"
                        )
                        overrides_by_cal[cal_code][def_ov.session_date] = CalendarOverrideModel(
                            calendar_code=def_ov.calendar_code,
                            session_date=def_ov.session_date,
                            name=def_ov.name,
                            override_type=ov_type,
                            is_closed=def_ov.is_closed,
                            open_local=def_ov.open_local,
                            close_local=def_ov.close_local,
                            version=def_ov.version,
                        )

        sessions = list(
            session.execute(
                select(PaperTradingSessionModel)
                .where(
                    PaperTradingSessionModel.account_id == account_id,
                    PaperTradingSessionModel.created_at <= eval_now,
                )
                .order_by(PaperTradingSessionModel.created_at.asc())
            )
            .scalars()
            .all()
        )
        session_ids = [s.id for s in sessions]
        session_events: list[PaperSessionEventModel] = []
        session_events_by_id: dict[uuid.UUID, list[PaperSessionEventModel]] = defaultdict(list)
        if session_ids:
            session_events = list(
                session.execute(
                    select(PaperSessionEventModel)
                    .where(
                        PaperSessionEventModel.paper_session_id.in_(session_ids),
                        PaperSessionEventModel.occurred_at <= eval_now,
                    )
                    .order_by(PaperSessionEventModel.occurred_at.asc(), PaperSessionEventModel.id)
                )
                .scalars()
                .all()
            )
            for se_row in session_events:
                session_events_by_id[se_row.paper_session_id].append(se_row)

        all_acct_order_ids = list(
            session.execute(
                select(OrderModel.id).where(OrderModel.account_id == account_id)
            ).scalars()
        )
        future_fills_exist = bool(
            all_acct_order_ids
            and session.execute(
                select(OrderFillModel.id)
                .where(
                    OrderFillModel.order_id.in_(all_acct_order_ids),
                    OrderFillModel.filled_at > eval_now,
                )
                .limit(1)
            ).first()
            is not None
        )

        orders = list(
            session.execute(
                select(OrderModel)
                .where(
                    OrderModel.account_id == account_id,
                    OrderModel.created_at <= eval_now,
                )
                .order_by(OrderModel.created_at.asc(), OrderModel.id.asc())
            )
            .scalars()
            .all()
        )
        order_by_id = {o.id: o for o in orders}
        order_ids = list(order_by_id.keys())

        fills: list[OrderFillModel] = []
        rejected_evals: list[RiskEvaluationModel] = []
        order_status_at_eval: dict[uuid.UUID, str] = {}
        if order_ids:
            fills = list(
                session.execute(
                    select(OrderFillModel)
                    .where(
                        OrderFillModel.order_id.in_(order_ids),
                        OrderFillModel.filled_at <= eval_now,
                    )
                    .order_by(OrderFillModel.filled_at.asc(), OrderFillModel.id.asc())
                )
                .scalars()
                .all()
            )
            transitions = list(
                session.execute(
                    select(OrderStateTransitionModel)
                    .where(
                        OrderStateTransitionModel.order_id.in_(order_ids),
                        OrderStateTransitionModel.occurred_at <= eval_now,
                    )
                    .order_by(
                        OrderStateTransitionModel.occurred_at.asc(),
                        OrderStateTransitionModel.id.asc(),
                    )
                )
                .scalars()
                .all()
            )
            for tr in transitions:
                order_status_at_eval[tr.order_id] = tr.to_status
            for ord_row in orders:
                if ord_row.id not in order_status_at_eval:
                    order_status_at_eval[ord_row.id] = (
                        ord_row.status
                        if _ensure_utc(ord_row.updated_at) <= eval_now
                        else OrderStatus.CREATED.value
                    )
            rejected_evals = list(
                session.execute(
                    select(RiskEvaluationModel)
                    .where(
                        RiskEvaluationModel.order_id.in_(order_ids),
                        RiskEvaluationModel.approved.is_(False),
                        RiskEvaluationModel.evaluated_at <= eval_now,
                    )
                    .order_by(RiskEvaluationModel.evaluated_at.desc())
                )
                .scalars()
                .all()
            )

        journal_entries = list(
            session.execute(
                select(JournalEntryModel)
                .where(
                    JournalEntryModel.account_id == account_id,
                    JournalEntryModel.occurred_at <= eval_now,
                )
                .order_by(JournalEntryModel.occurred_at.asc(), JournalEntryModel.id.asc())
            )
            .scalars()
            .all()
        )
        entry_ids = [je.id for je in journal_entries]
        postings_by_entry: dict[uuid.UUID, list[LedgerPostingModel]] = defaultdict(list)
        if entry_ids:
            posting_rows = list(
                session.execute(
                    select(LedgerPostingModel)
                    .where(LedgerPostingModel.journal_entry_id.in_(entry_ids))
                    .order_by(LedgerPostingModel.id.asc())
                )
                .scalars()
                .all()
            )
            for p_row in posting_rows:
                postings_by_entry[p_row.journal_entry_id].append(p_row)

        corp_actions = list(
            session.execute(
                select(PortfolioCorporateActionModel)
                .where(
                    PortfolioCorporateActionModel.account_id == account_id,
                    PortfolioCorporateActionModel.effective_at <= eval_now,
                )
                .order_by(
                    PortfolioCorporateActionModel.effective_at.asc(),
                    PortfolioCorporateActionModel.id.asc(),
                )
            )
            .scalars()
            .all()
        )

        open_pos_rows = list(
            session.execute(
                select(PositionModel).where(
                    PositionModel.account_id == account_id,
                    PositionModel.quantity > ZERO,
                )
            )
            .scalars()
            .all()
        )

        # Relevant traded/session instruments for bar timeline & data-quality inspection
        relevant_inst_ids: set[uuid.UUID] = {
            *(o.instrument_id for o in orders),
            *(s.instrument_id for s in sessions),
            *(
                p.instrument_id
                for p in open_pos_rows
                if not future_fills_exist
                and (_ensure_utc(p.updated_at) <= eval_now or as_of_utc is None)
            ),
        }
        bars_by_inst: dict[uuid.UUID, list[OhlcvBarModel]] = defaultdict(list)
        conflict_ts_by_inst: dict[uuid.UUID, set[datetime]] = defaultdict(set)
        if relevant_inst_ids:
            bar_rows = list(
                session.execute(
                    select(OhlcvBarModel)
                    .where(
                        OhlcvBarModel.instrument_id.in_(sorted(relevant_inst_ids, key=str)),
                        OhlcvBarModel.bar_timestamp <= eval_now,
                    )
                    .order_by(OhlcvBarModel.bar_timestamp.asc(), OhlcvBarModel.id.asc())
                )
                .scalars()
                .all()
            )
            for br in bar_rows:
                bars_by_inst[br.instrument_id].append(br)
            conflict_rows = list(
                session.execute(
                    select(DataQualityEventModel).where(
                        DataQualityEventModel.instrument_id.in_(sorted(relevant_inst_ids, key=str)),
                        DataQualityEventModel.event_type == "CONFLICT_BAR",
                        DataQualityEventModel.recorded_at <= eval_now,
                    )
                )
                .scalars()
                .all()
            )
            for cr in conflict_rows:
                if cr.bar_timestamp is not None:
                    conflict_ts_by_inst[cr.instrument_id].add(_ensure_utc(cr.bar_timestamp))

        # ------------------------------------------------------------------
        # 1. Execution Quality, Slippage & Strategy Attribution
        # ------------------------------------------------------------------
        fills_by_order_cnt: dict[uuid.UUID, int] = defaultdict(int)
        fills_qty_by_order: dict[uuid.UUID, Decimal] = defaultdict(lambda: ZERO)
        for fl in fills:
            fills_by_order_cnt[fl.order_id] += 1
            fills_qty_by_order[fl.order_id] += fl.fill_quantity

        total_orders = len(orders)
        filled_orders = sum(
            1 for o in orders if order_status_at_eval.get(o.id) == OrderStatus.FILLED.value
        )
        partially_filled_orders = sum(
            1
            for o in orders
            if order_status_at_eval.get(o.id) == OrderStatus.PARTIALLY_FILLED.value
        )
        rejected_orders = sum(
            1 for o in orders if order_status_at_eval.get(o.id) == OrderStatus.RISK_REJECTED.value
        )
        cancelled_orders = sum(
            1 for o in orders if order_status_at_eval.get(o.id) == OrderStatus.CANCELLED.value
        )
        expired_orders = sum(
            1 for o in orders if order_status_at_eval.get(o.id) == OrderStatus.EXPIRED.value
        )
        terminal_vals = {s.value for s in TERMINAL_ORDER_STATUSES}
        open_orders = sum(1 for o in orders if order_status_at_eval.get(o.id) not in terminal_vals)

        total_fills = len(fills)
        partial_fill_events = sum(
            1
            for fl in fills
            if fills_qty_by_order[fl.order_id] < order_by_id[fl.order_id].quantity
            or fills_by_order_cnt[fl.order_id] > 1
            or fl.fill_quantity < order_by_id[fl.order_id].quantity
        )
        total_traded_notional = ZERO
        total_slippage_cost = ZERO
        total_commission = ZERO
        total_tax_cost = ZERO
        total_exchange_fee = ZERO
        total_other_charges = ZERO
        weighted_bps_num = ZERO
        max_slippage_bps = ZERO
        fees_are_estimate_any = any(fl.fees_are_estimate for fl in fills)

        # Track per-strategy stats + chronological cost basis attribution for SELL fills
        strategy_buckets: dict[str, _StrategyAccumulator] = {}

        def _get_strat_bucket(strategy_id: str) -> _StrategyAccumulator:
            if strategy_id not in strategy_buckets:
                strategy_buckets[strategy_id] = _StrategyAccumulator(strategy_id=strategy_id)
            return strategy_buckets[strategy_id]

        for ps in sessions:
            sb = _get_strat_bucket(ps.strategy_id)
            sb.sessions_count += 1
            evs = session_events_by_id.get(ps.id, [])
            if evs:
                bars_ev_count = sum(1 for e in evs if e.event_type == "BAR_PROCESSED")
                lifecycle_state: str | None = None
                for e in evs:
                    if e.event_type in {"SESSION_STARTED", "SESSION_RESUMED"}:
                        lifecycle_state = PaperSessionStatus.RUNNING.value
                    elif e.event_type == "SESSION_PAUSED":
                        lifecycle_state = PaperSessionStatus.PAUSED.value
                    elif e.event_type == "SESSION_STOPPED":
                        lifecycle_state = PaperSessionStatus.STOPPED.value
                    elif e.event_type == "SESSION_CREATED":
                        lifecycle_state = PaperSessionStatus.CREATED.value
                if lifecycle_state == PaperSessionStatus.RUNNING.value:
                    sb.running_sessions_count += 1
                sb.bars_processed += bars_ev_count
            else:
                if (
                    ps.status == PaperSessionStatus.RUNNING.value
                    and _ensure_utc(ps.updated_at) <= eval_now
                ):
                    sb.running_sessions_count += 1
                if _ensure_utc(ps.updated_at) <= eval_now:
                    sb.bars_processed += ps.processed_bars_count

        for ord_row in orders:
            sb = _get_strat_bucket(ord_row.strategy_id)
            sb.orders_submitted += 1
            ord_st = order_status_at_eval.get(ord_row.id)
            if ord_st == OrderStatus.FILLED.value:
                sb.orders_filled += 1
            elif ord_st == OrderStatus.RISK_REJECTED.value:
                sb.orders_rejected += 1
            elif ord_st == OrderStatus.CANCELLED.value:
                sb.orders_cancelled += 1
            elif ord_st == OrderStatus.EXPIRED.value:
                sb.orders_expired += 1

        # Recompute realized P&L per fill using chronological inventory/split sequence.
        # Sort ties deterministically: SPLIT(0) before FILL(1), BUY before SELL, then UUID.
        acct_pos_qty: dict[uuid.UUID, Decimal] = defaultdict(lambda: ZERO)
        acct_pos_avg: dict[uuid.UUID, Decimal] = defaultdict(lambda: ZERO)
        strat_pos_qty: dict[tuple[str, uuid.UUID], Decimal] = defaultdict(lambda: ZERO)
        strat_pos_avg: dict[tuple[str, uuid.UUID], Decimal] = defaultdict(lambda: ZERO)
        strat_buy_fees: dict[tuple[str, uuid.UUID], Decimal] = defaultdict(lambda: ZERO)
        inv_events: list[tuple[datetime, int, int, uuid.UUID, object]] = []
        for ca in corp_actions:
            if ca.action_type == "SPLIT" or (
                ca.action_type == "RIGHTS"
                and ca.rights_policy == "SUBSCRIBE"
                and (ca.subscribed_quantity or ZERO) > ZERO
            ):
                inv_events.append((_ensure_utc(ca.effective_at), 0, 0, ca.id, ca))
        for fill_row in fills:
            ord_side = order_by_id[fill_row.order_id].side
            side_rank = 0 if ord_side == OrderSide.BUY.value else 1
            inv_events.append(
                (_ensure_utc(fill_row.filled_at), 1, side_rank, fill_row.id, fill_row)
            )
        inv_events.sort(key=lambda item: (item[0], item[1], item[2], str(item[3])))

        pos_realized_pnl_total = ZERO
        for _, ev_kind, _, _, ev_obj in inv_events:
            if ev_kind == 0:
                ca_row: PortfolioCorporateActionModel = ev_obj  # type: ignore[assignment]
                inst_meta = instruments.get(ca_row.instrument_id)
                lot_sz = inst_meta.lot_size if inst_meta is not None else Decimal("1")
                old_acct_q = acct_pos_qty[ca_row.instrument_id]
                if ca_row.action_type == "RIGHTS":
                    sub_q = ca_row.subscribed_quantity or ZERO
                    sub_px = ca_row.subscription_price or ZERO
                    if sub_q > ZERO and sub_px > ZERO:
                        old_acct_cost = round_money(old_acct_q * acct_pos_avg[ca_row.instrument_id])
                        add_cost = round_money(sub_q * sub_px)
                        new_acct_q = round_money(old_acct_q + sub_q)
                        acct_pos_qty[ca_row.instrument_id] = new_acct_q
                        acct_pos_avg[ca_row.instrument_id] = round_money(
                            (old_acct_cost + add_cost) / new_acct_q
                        )
                        if old_acct_q > ZERO:
                            for key, old_sq in list(strat_pos_qty.items()):
                                if key[1] == ca_row.instrument_id and old_sq > ZERO:
                                    s_share = old_sq / old_acct_q
                                    add_sq = quantize_to_step(
                                        sub_q * s_share, lot_sz, rounding=ROUND_DOWN
                                    )
                                    if add_sq > ZERO:
                                        old_scost = round_money(old_sq * strat_pos_avg[key])
                                        new_sq = round_money(old_sq + add_sq)
                                        strat_pos_qty[key] = new_sq
                                        strat_pos_avg[key] = round_money(
                                            (old_scost + round_money(add_sq * sub_px)) / new_sq
                                        )
                    continue
                if old_acct_q > ZERO:
                    old_acct_cost = round_money(old_acct_q * acct_pos_avg[ca_row.instrument_id])
                    new_acct_q = compute_split_quantity(
                        old_acct_q,
                        ca_row.ratio,
                        lot_size=lot_sz,
                        rounding_mode=ca_row.rounding_mode,
                    )
                    acct_pos_qty[ca_row.instrument_id] = new_acct_q
                    acct_pos_avg[ca_row.instrument_id] = (
                        round_money(old_acct_cost / new_acct_q) if new_acct_q > ZERO else ZERO
                    )
                for key, old_sq in list(strat_pos_qty.items()):
                    if key[1] == ca_row.instrument_id and old_sq > ZERO:
                        old_scost = round_money(old_sq * strat_pos_avg[key])
                        new_sq = compute_split_quantity(
                            old_sq,
                            ca_row.ratio,
                            lot_size=lot_sz,
                            rounding_mode=ca_row.rounding_mode,
                        )
                        strat_pos_qty[key] = new_sq
                        strat_pos_avg[key] = (
                            round_money(old_scost / new_sq) if new_sq > ZERO else ZERO
                        )
                continue

            fl_ev: OrderFillModel = ev_obj  # type: ignore[assignment]
            ord_row = order_by_id[fl_ev.order_id]
            fill_notional = round_money(fl_ev.fill_quantity * fl_ev.fill_price)
            fill_fees = round_money(
                fl_ev.commission + fl_ev.tax_cost + fl_ev.exchange_fee + fl_ev.other_charges
            )
            total_traded_notional = round_money(total_traded_notional + fill_notional)
            total_slippage_cost = round_money(total_slippage_cost + fl_ev.slippage_cost)
            total_commission = round_money(total_commission + fl_ev.commission)
            total_tax_cost = round_money(total_tax_cost + fl_ev.tax_cost)
            total_exchange_fee = round_money(total_exchange_fee + fl_ev.exchange_fee)
            total_other_charges = round_money(total_other_charges + fl_ev.other_charges)

            if fl_ev.reference_price > ZERO:
                if ord_row.side == OrderSide.BUY.value:
                    adverse_bps = (
                        (fl_ev.fill_price - fl_ev.reference_price) / fl_ev.reference_price
                    ) * (_BPS_SCALE)
                else:
                    adverse_bps = (
                        (fl_ev.reference_price - fl_ev.fill_price) / fl_ev.reference_price
                    ) * (_BPS_SCALE)
            else:
                adverse_bps = fl_ev.slippage_bps
            weighted_bps_num += adverse_bps * fill_notional
            if abs(adverse_bps) > abs(max_slippage_bps):
                max_slippage_bps = round_money(adverse_bps)

            sb = _get_strat_bucket(ord_row.strategy_id)
            sb.fills_count += 1
            sb.traded_notional = round_money(sb.traded_notional + fill_notional)
            sb.total_fees = round_money(sb.total_fees + fill_fees)
            sb.total_slippage_cost = round_money(sb.total_slippage_cost + fl_ev.slippage_cost)

            inst_id = ord_row.instrument_id
            s_key = (ord_row.strategy_id, inst_id)
            if ord_row.side == OrderSide.BUY.value:
                old_aq = acct_pos_qty[inst_id]
                new_aq = old_aq + fl_ev.fill_quantity
                old_acost = round_money(old_aq * acct_pos_avg[inst_id])
                acct_pos_qty[inst_id] = new_aq
                acct_pos_avg[inst_id] = round_money((old_acost + fill_notional) / new_aq)

                old_sq = strat_pos_qty[s_key]
                new_sq = old_sq + fl_ev.fill_quantity
                old_scost = round_money(old_sq * strat_pos_avg[s_key])
                strat_pos_qty[s_key] = new_sq
                strat_pos_avg[s_key] = round_money((old_scost + fill_notional) / new_sq)
                strat_buy_fees[s_key] = round_money(strat_buy_fees[s_key] + fill_fees)

                pos_realized_pnl_total = round_money(pos_realized_pnl_total - fill_fees)
                sb.realized_pnl = round_money(sb.realized_pnl - fill_fees)
            else:
                acct_basis = round_money(fl_ev.fill_quantity * acct_pos_avg[inst_id])
                acct_pos_qty[inst_id] = max(ZERO, acct_pos_qty[inst_id] - fl_ev.fill_quantity)
                if acct_pos_qty[inst_id] == ZERO:
                    acct_pos_avg[inst_id] = ZERO

                s_qty_before = strat_pos_qty[s_key]
                s_basis = round_money(fl_ev.fill_quantity * strat_pos_avg[s_key])
                alloc_buy_fee = (
                    round_money(
                        strat_buy_fees[s_key]
                        * min(fl_ev.fill_quantity, s_qty_before)
                        / s_qty_before
                    )
                    if s_qty_before > ZERO
                    else ZERO
                )
                strat_buy_fees[s_key] = max(
                    ZERO, round_money(strat_buy_fees[s_key] - alloc_buy_fee)
                )
                net_sell_pnl = round_money(fill_notional - s_basis - fill_fees)
                net_roundtrip_pnl = round_money(net_sell_pnl - alloc_buy_fee)
                pos_realized_pnl_total = round_money(
                    pos_realized_pnl_total + (fill_notional - acct_basis - fill_fees)
                )
                strat_pos_qty[s_key] = max(ZERO, strat_pos_qty[s_key] - fl_ev.fill_quantity)
                if strat_pos_qty[s_key] == ZERO:
                    strat_pos_avg[s_key] = ZERO
                    strat_buy_fees[s_key] = ZERO
                sb.realized_pnl = round_money(sb.realized_pnl + net_sell_pnl)
                if net_roundtrip_pnl > ZERO:
                    sb.winning_sell_fills += 1
                elif net_roundtrip_pnl < ZERO:
                    sb.losing_sell_fills += 1

        # Include INCOME:DIVIDEND ledger credits <= eval_now so report.realized_pnl
        # agrees with daily ledger P&L.
        dividend_income_total = ZERO
        for je in journal_entries:
            for line in postings_by_entry.get(je.id, []):
                if (
                    line.account_code == "INCOME:DIVIDEND"
                    and line.currency.upper() == account.base_currency.upper()
                ):
                    amt = Decimal(line.amount)
                    dividend_income_total += amt if line.side == EntrySide.CREDIT.value else -amt
        pos_realized_pnl_total = round_money(pos_realized_pnl_total + dividend_income_total)

        total_fees = round_money(
            total_commission + total_tax_cost + total_exchange_fee + total_other_charges
        )
        actionable_orders = total_orders - rejected_orders
        fill_rate_pct = (
            _safe_bps_pct(
                Decimal(filled_orders + partially_filled_orders), Decimal(actionable_orders)
            )
            if actionable_orders > 0
            else None
        )
        partial_fill_rate_pct = (
            _safe_bps_pct(Decimal(partial_fill_events), Decimal(total_fills))
            if total_fills > 0
            else None
        )
        avg_realized_slippage_bps = (
            round_money(weighted_bps_num / total_traded_notional)
            if total_traded_notional > ZERO
            else None
        )

        ambiguous_path_events = 0
        no_liquidity_events = 0
        for se_ev in session_events:
            raw_outcomes = (se_ev.details_json or {}).get("order_outcomes", [])
            if isinstance(raw_outcomes, list):
                for oc in raw_outcomes:
                    if isinstance(oc, dict):
                        dec = str(oc.get("decision") or oc.get("status") or "")
                        if dec == "AMBIGUOUS_PATH":
                            ambiguous_path_events += 1
                        elif dec == "NO_LIQUIDITY":
                            no_liquidity_events += 1

        execution_quality: dict[str, object] = {
            "total_orders": total_orders,
            "filled_orders": filled_orders,
            "partially_filled_orders": partially_filled_orders,
            "rejected_orders": rejected_orders,
            "cancelled_orders": cancelled_orders,
            "expired_orders": expired_orders,
            "open_orders": open_orders,
            "total_fills": total_fills,
            "partial_fill_events": partial_fill_events,
            "ambiguous_path_events": ambiguous_path_events,
            "no_liquidity_events": no_liquidity_events,
            "fill_rate_pct": fill_rate_pct,
            "partial_fill_rate_pct": partial_fill_rate_pct,
            "total_traded_notional": total_traded_notional,
            "avg_realized_slippage_bps": avg_realized_slippage_bps,
            "max_slippage_bps": max_slippage_bps if total_fills > 0 else None,
            "total_slippage_cost": total_slippage_cost,
            "total_commission": total_commission,
            "total_tax_cost": total_tax_cost,
            "total_exchange_fee": total_exchange_fee,
            "total_other_charges": total_other_charges,
            "total_fees": total_fees,
            "fees_are_estimate": fees_are_estimate_any,
        }

        # ------------------------------------------------------------------
        # 2. Chronological Equity Curve & Drawdown Reconstruction
        # ------------------------------------------------------------------
        # Merge cash postings, fills, splits, and real bar closes chronologically.
        # Tie-break order at identical ts: ledger(0) -> split(1) -> BUY/SELL fill(2) -> bar(3).
        timeline_events: list[tuple[datetime, int, int, str, object]] = []
        for je in journal_entries:
            timeline_events.append((_ensure_utc(je.occurred_at), 0, 0, str(je.id), je))
        for ca in corp_actions:
            if ca.action_type == "SPLIT" or (
                ca.action_type == "RIGHTS"
                and ca.rights_policy == "SUBSCRIBE"
                and (ca.subscribed_quantity or ZERO) > ZERO
            ):
                timeline_events.append((_ensure_utc(ca.effective_at), 1, 0, str(ca.id), ca))
        for fl in fills:
            side_rank = 0 if order_by_id[fl.order_id].side == OrderSide.BUY.value else 1
            timeline_events.append((_ensure_utc(fl.filled_at), 2, side_rank, str(fl.id), fl))
        for inst_id, b_list in bars_by_inst.items():
            for br in b_list:
                tf_rank = _TIMEFRAME_PRIORITY.get(br.timeframe, 9)
                timeline_events.append(
                    (_ensure_utc(br.bar_timestamp), 3, -tf_rank, f"{inst_id}:{br.id}", br)
                )
        timeline_events.sort(key=lambda item: (item[0], item[1], item[2], item[3]))

        cur_cash = ZERO
        cur_reserved = ZERO
        cur_qty: dict[uuid.UUID, Decimal] = defaultdict(lambda: ZERO)
        latest_close: dict[uuid.UUID, Decimal] = {}
        peak_equity = ZERO
        max_drawdown_amount: Decimal | None = None
        max_drawdown_pct: Decimal | None = None
        current_drawdown_pct: Decimal | None = None
        equity_curve: list[dict[str, object]] = []
        daily_ending_cash: dict[date, Decimal] = {}
        daily_ending_equity: dict[date, Decimal | None] = {}
        daily_ending_drawdown_pct: dict[date, Decimal | None] = {}
        daily_ending_snapshot: dict[date, dict[str, object] | None] = {}
        missing_mtm_timestamps: list[tuple[datetime, uuid.UUID]] = []
        currency_mismatch_insts: set[str] = set()

        idx = 0
        total_events = len(timeline_events)
        while idx < total_events:
            batch_ts = timeline_events[idx][0]
            had_account_change = False
            had_held_bar = False
            while idx < total_events and timeline_events[idx][0] == batch_ts:
                _, kind, _, _, payload = timeline_events[idx]
                if kind == 0:
                    je_row: JournalEntryModel = payload  # type: ignore[assignment]
                    for line in postings_by_entry.get(je_row.id, []):
                        if line.currency.upper() != account.base_currency.upper():
                            currency_mismatch_insts.add(f"LEDGER ({line.currency})")
                            continue
                        amt = Decimal(line.amount)
                        signed_amt = amt if line.side == EntrySide.DEBIT.value else -amt
                        if line.account_code in _CASH_CODES:
                            cur_cash += signed_amt
                        if line.account_code == "ASSET:RESERVED_CASH":
                            cur_reserved += signed_amt
                    cur_cash = round_money(cur_cash)
                    cur_reserved = round_money(cur_reserved)
                    had_account_change = True
                elif kind == 1:
                    ca_split: PortfolioCorporateActionModel = payload  # type: ignore[assignment]
                    inst_meta = instruments.get(ca_split.instrument_id)
                    lot_sz = inst_meta.lot_size if inst_meta is not None else Decimal("1")
                    if ca_split.action_type == "RIGHTS":
                        sub_q = ca_split.subscribed_quantity or ZERO
                        cur_qty[ca_split.instrument_id] = round_money(
                            cur_qty[ca_split.instrument_id] + sub_q
                        )
                    else:
                        cur_qty[ca_split.instrument_id] = compute_split_quantity(
                            cur_qty[ca_split.instrument_id],
                            ca_split.ratio,
                            lot_size=lot_sz,
                            rounding_mode=ca_split.rounding_mode,
                        )
                        if ca_split.instrument_id in latest_close and ca_split.ratio > ZERO:
                            latest_close[ca_split.instrument_id] = (
                                latest_close[ca_split.instrument_id] / ca_split.ratio
                            )
                    had_account_change = True
                elif kind == 2:
                    fill_ev: OrderFillModel = payload  # type: ignore[assignment]
                    ord_ev = order_by_id[fill_ev.order_id]
                    if ord_ev.side == OrderSide.BUY.value:
                        cur_qty[ord_ev.instrument_id] += fill_ev.fill_quantity
                    else:
                        cur_qty[ord_ev.instrument_id] = max(
                            ZERO, cur_qty[ord_ev.instrument_id] - fill_ev.fill_quantity
                        )
                    had_account_change = True
                else:
                    bar_ev: OhlcvBarModel = payload  # type: ignore[assignment]
                    latest_close[bar_ev.instrument_id] = bar_ev.close
                    if cur_qty.get(bar_ev.instrument_id, ZERO) > ZERO:
                        had_held_bar = True
                idx += 1

            local_dt = batch_ts.astimezone(tz).date()
            daily_ending_cash[local_dt] = cur_cash

            # Only compute equity point when account changed or held inventory re-marked
            if not (had_account_change or had_held_bar):
                continue

            held_ids = [iid for iid, q in cur_qty.items() if q > ZERO]
            mismatch_id = next(
                (
                    iid
                    for iid in held_ids
                    if instruments.get(iid) is not None
                    and instruments[iid].currency != account.base_currency
                ),
                None,
            )
            if mismatch_id is not None:
                m_inst = instruments[mismatch_id]
                currency_mismatch_insts.add(
                    f"{m_inst.exchange}:{m_inst.symbol} ({m_inst.currency})"
                )
                daily_ending_equity[local_dt] = None
                daily_ending_drawdown_pct[local_dt] = None
                daily_ending_snapshot[local_dt] = None
                current_drawdown_pct = None
                continue

            missing_price_inst = next((iid for iid in held_ids if iid not in latest_close), None)
            if missing_price_inst is not None:
                missing_mtm_timestamps.append((batch_ts, missing_price_inst))
                daily_ending_equity[local_dt] = None
                daily_ending_drawdown_pct[local_dt] = None
                daily_ending_snapshot[local_dt] = None
                current_drawdown_pct = None
                continue

            mtm_val = round_money(
                sum((cur_qty[iid] * latest_close[iid] for iid in held_ids), start=ZERO)
            )
            equity = round_money(cur_cash + mtm_val)
            if equity > peak_equity:
                peak_equity = equity
            dd_amt = round_money(peak_equity - equity) if peak_equity > equity else ZERO
            dd_pct = (
                round_money((dd_amt / peak_equity) * _PCT_HUNDRED) if peak_equity > ZERO else ZERO
            )
            if max_drawdown_amount is None or dd_amt > max_drawdown_amount:
                max_drawdown_amount = dd_amt
            if max_drawdown_pct is None or dd_pct > max_drawdown_pct:
                max_drawdown_pct = dd_pct
            current_drawdown_pct = dd_pct

            equity_curve.append(
                {
                    "timestamp": batch_ts,
                    "cash_balance": cur_cash,
                    "market_value": mtm_val,
                    "equity": equity,
                    "peak_equity": peak_equity,
                    "drawdown_amount": dd_amt,
                    "drawdown_pct": dd_pct,
                }
            )
            daily_ending_equity[local_dt] = equity
            daily_ending_drawdown_pct[local_dt] = dd_pct
            daily_ending_snapshot[local_dt] = {
                "trading_date": local_dt,
                "timestamp": batch_ts,
                "cash_balance": cur_cash,
                "market_value": mtm_val,
                "equity": equity,
            }

        # Canonical daily, end-of-session equity series with strict session-close validation.
        daily_equity_curve = _build_canonical_daily_equity_curve(
            account=account,
            tz=tz,
            eval_now=eval_now,
            instruments=instruments,
            calendars=calendars,
            overrides_by_cal=overrides_by_cal,
            journal_entries=journal_entries,
            postings_by_entry=postings_by_entry,
            corp_actions=corp_actions,
            fills=fills,
            order_by_id=order_by_id,
            bars_by_inst=bars_by_inst,
            conflict_ts_by_inst=conflict_ts_by_inst,
            seeded_positions=(
                [
                    pos_row
                    for pos_row in open_pos_rows
                    if _ensure_utc(pos_row.updated_at) <= eval_now or as_of_utc is None
                ]
                if (not fills and not future_fills_exist)
                else []
            ),
            settings=self._settings,
        )

        # Compute temporally consistent as-of financial state from timeline <= eval_now
        as_of_cash = cur_cash if journal_entries else ZERO
        as_of_reserved = cur_reserved if journal_entries else ZERO
        as_of_available = round_money(as_of_cash - as_of_reserved)
        held_at_eval = [iid for iid, q in cur_qty.items() if q > ZERO]
        if any(
            instruments.get(iid) is not None and instruments[iid].currency != account.base_currency
            for iid in held_at_eval
        ):
            for iid in held_at_eval:
                mismatch_inst = instruments.get(iid)
                if mismatch_inst is not None and mismatch_inst.currency != account.base_currency:
                    currency_mismatch_insts.add(
                        f"{mismatch_inst.exchange}:{mismatch_inst.symbol} "
                        f"({mismatch_inst.currency})"
                    )
            as_of_unrealized: Decimal | None = None
            as_of_equity: Decimal | None = None
            as_of_market_sum: Decimal | None = None
            as_of_max_pos_val: Decimal | None = None
            as_of_unvalued = sum(1 for iid in held_at_eval if iid not in latest_close)
        else:
            as_of_unvalued = sum(1 for iid in held_at_eval if iid not in latest_close)
            if as_of_unvalued > 0:
                as_of_unrealized = None
                as_of_equity = None
                as_of_market_sum = None
                as_of_max_pos_val = None
            else:
                as_of_market_sum = round_money(
                    sum((cur_qty[iid] * latest_close[iid] for iid in held_at_eval), start=ZERO)
                )
                as_of_unrealized = round_money(
                    sum(
                        (
                            cur_qty[iid] * (latest_close[iid] - acct_pos_avg[iid])
                            for iid in held_at_eval
                        ),
                        start=ZERO,
                    )
                )
                as_of_equity = round_money(as_of_cash + as_of_market_sum)
                as_of_max_pos_val = max(
                    (round_money(cur_qty[iid] * latest_close[iid]) for iid in held_at_eval),
                    default=ZERO,
                )

        # Preserve compatibility with direct PositionModel-seeded fixtures (without fills),
        # only when no future fills exist and position was recorded <= eval_now, AND fail closed
        # on any recorded foreign-currency position.
        as_of_open_positions = [
            pos_row
            for pos_row in open_pos_rows
            if _ensure_utc(pos_row.updated_at) <= eval_now or as_of_utc is None
        ]
        for pos_row in as_of_open_positions:
            p_inst = instruments.get(pos_row.instrument_id)
            if p_inst is not None and p_inst.currency != account.base_currency:
                currency_mismatch_insts.add(
                    f"{p_inst.exchange}:{p_inst.symbol} ({p_inst.currency})"
                )
        if currency_mismatch_insts:
            as_of_unrealized = None
            as_of_equity = None
            as_of_market_sum = None
            as_of_max_pos_val = None
            current_drawdown_pct = None

        if not fills and not future_fills_exist and as_of_open_positions:
            snapshot = self._portfolio.get_account_snapshot(session, account_id)
            as_of_cash = snapshot.cash_balance
            as_of_reserved = snapshot.reserved_cash
            as_of_available = snapshot.available_cash
            open_snap_pos = [p for p in snapshot.positions if p.quantity > ZERO]
            as_of_unvalued = sum(1 for p in open_snap_pos if p.market_value is None)
            if currency_mismatch_insts or as_of_unvalued > 0:
                as_of_unrealized = None
                as_of_equity = None
                as_of_market_sum = None
                as_of_max_pos_val = None
                current_drawdown_pct = None
            else:
                as_of_unrealized = snapshot.unrealized_pnl
                as_of_equity = snapshot.equity_value
                as_of_market_sum = round_money(
                    sum((p.market_value or ZERO for p in open_snap_pos), start=ZERO)
                )
                as_of_max_pos_val = max(
                    (p.market_value or ZERO for p in open_snap_pos), default=ZERO
                )
            as_of_realized_pnl = snapshot.realized_pnl
        else:
            as_of_realized_pnl = pos_realized_pnl_total
            if as_of_equity is None:
                current_drawdown_pct = None

        # ------------------------------------------------------------------
        # 3. Daily Paper-Trading Summary (grouped in account reporting_timezone)
        # ------------------------------------------------------------------
        all_dates: set[date] = set(daily_ending_cash.keys())
        orders_by_day: dict[date, list[OrderModel]] = defaultdict(list)
        fills_by_day: dict[date, list[OrderFillModel]] = defaultdict(list)
        cash_flow_by_day: dict[date, Decimal] = defaultdict(lambda: ZERO)

        for ord_row in orders:
            d_local = _ensure_utc(ord_row.created_at).astimezone(tz).date()
            all_dates.add(d_local)
            orders_by_day[d_local].append(ord_row)
        for fl in fills:
            d_local = _ensure_utc(fl.filled_at).astimezone(tz).date()
            all_dates.add(d_local)
            fills_by_day[d_local].append(fl)
        for je in journal_entries:
            d_local = _ensure_utc(je.occurred_at).astimezone(tz).date()
            for line in postings_by_entry.get(je.id, []):
                if line.account_code in _CASH_CODES:
                    amt = Decimal(line.amount)
                    cash_flow_by_day[d_local] += amt if line.side == EntrySide.DEBIT.value else -amt

        daily_summaries: list[dict[str, object]] = []
        running_cash: Decimal | None = None
        for d_local in sorted(all_dates):
            day_start_local = datetime(d_local.year, d_local.month, d_local.day, tzinfo=tz)
            day_end_local = day_start_local + timedelta(days=1)
            day_end_capped = min(
                day_end_local.astimezone(UTC), eval_now + timedelta(microseconds=1)
            )
            day_realized, _ = self._portfolio.calculate_daily_realized_pnl(
                session,
                account_id,
                day_start_utc=day_start_local.astimezone(UTC),
                day_end_utc=day_end_capped,
            )
            day_orders = orders_by_day.get(d_local, [])
            day_fills = fills_by_day.get(d_local, [])
            day_notional = round_money(
                sum((f.fill_quantity * f.fill_price for f in day_fills), start=ZERO)
            )
            day_fees = round_money(
                sum(
                    (
                        f.commission + f.tax_cost + f.exchange_fee + f.other_charges
                        for f in day_fills
                    ),
                    start=ZERO,
                )
            )
            day_slip = round_money(sum((f.slippage_cost for f in day_fills), start=ZERO))
            if d_local in daily_ending_cash:
                running_cash = daily_ending_cash[d_local]
            daily_summaries.append(
                {
                    "trading_date": d_local,
                    "timezone": tz_name,
                    "orders_submitted": len(day_orders),
                    "orders_filled": sum(
                        1
                        for o in day_orders
                        if order_status_at_eval.get(o.id) == OrderStatus.FILLED.value
                    ),
                    "orders_rejected": sum(
                        1
                        for o in day_orders
                        if order_status_at_eval.get(o.id) == OrderStatus.RISK_REJECTED.value
                    ),
                    "orders_cancelled": sum(
                        1
                        for o in day_orders
                        if order_status_at_eval.get(o.id) == OrderStatus.CANCELLED.value
                    ),
                    "orders_expired": sum(
                        1
                        for o in day_orders
                        if order_status_at_eval.get(o.id) == OrderStatus.EXPIRED.value
                    ),
                    "fills_count": len(day_fills),
                    "traded_notional": day_notional,
                    "realized_pnl": day_realized,
                    "total_fees": day_fees,
                    "total_slippage_cost": day_slip,
                    "net_cash_flow": round_money(cash_flow_by_day[d_local]),
                    "ending_cash": running_cash if running_cash is not None else ZERO,
                    "ending_equity": daily_ending_equity.get(d_local),
                    "drawdown_pct": daily_ending_drawdown_pct.get(d_local),
                }
            )
        daily_summaries.reverse()

        # ------------------------------------------------------------------
        # 4. Risk Status & Headroom + Risk Breaches
        # ------------------------------------------------------------------
        local_today = eval_now.astimezone(tz).date()
        today_start = datetime(local_today.year, local_today.month, local_today.day, tzinfo=tz)
        today_end = today_start + timedelta(days=1)
        today_end_capped = min(today_end.astimezone(UTC), eval_now + timedelta(microseconds=1))
        today_realized_pnl, has_today_activity = self._portfolio.calculate_daily_realized_pnl(
            session,
            account_id,
            day_start_utc=today_start.astimezone(UTC),
            day_end_utc=today_end_capped,
        )
        unvalued_positions_count = as_of_unvalued
        gross_exposure_amount: Decimal | None = as_of_market_sum
        equity_base = as_of_equity
        gross_exposure_pct = (
            _safe_bps_pct(gross_exposure_amount, equity_base)
            if gross_exposure_amount is not None and equity_base is not None
            else None
        )
        max_position_concentration_pct: Decimal | None = None
        if (
            unvalued_positions_count == 0
            and as_of_max_pos_val is not None
            and equity_base is not None
            and equity_base > ZERO
        ):
            max_position_concentration_pct = _safe_bps_pct(as_of_max_pos_val, equity_base)

        daily_loss_used = round_money(-today_realized_pnl) if today_realized_pnl < ZERO else ZERO
        max_daily_loss_limit = policy.max_daily_loss if policy is not None else None
        daily_loss_remaining = (
            round_money(max(ZERO, max_daily_loss_limit - daily_loss_used))
            if max_daily_loss_limit is not None
            else None
        )
        daily_loss_breached = bool(
            policy is not None
            and has_today_activity
            and today_realized_pnl <= -abs(policy.max_daily_loss)
        )

        risk_status: dict[str, object] = {
            "policy_name": policy.name if policy is not None else None,
            "trading_date": local_today,
            "reporting_timezone": tz_name,
            "today_realized_pnl": today_realized_pnl,
            "daily_loss_used": daily_loss_used,
            "daily_loss_limit": max_daily_loss_limit,
            "daily_loss_remaining": daily_loss_remaining,
            "daily_loss_breached": daily_loss_breached,
            "gross_exposure_amount": gross_exposure_amount,
            "gross_exposure_pct": gross_exposure_pct,
            "max_position_concentration_pct": max_position_concentration_pct,
            "max_position_pct_limit": (
                round_money(policy.max_position_pct * _PCT_HUNDRED) if policy is not None else None
            ),
            "max_order_notional_limit": policy.max_order_notional if policy is not None else None,
            "open_orders_count": open_orders,
            "max_open_orders_limit": policy.max_open_orders if policy is not None else None,
            "kill_switch_enabled": policy.kill_switch_enabled if policy is not None else False,
            "enforce_market_hours": policy.enforce_market_hours if policy is not None else True,
            "allow_short_selling": False,
            "unvalued_positions_count": unvalued_positions_count,
        }

        risk_breaches: list[dict[str, object]] = []
        for ev in rejected_evals:
            ord_row = order_by_id[ev.order_id]
            inst = instruments.get(ord_row.instrument_id)
            failed_rules = [
                rule_name
                for rule_name, rule_val in (ev.rule_results or {}).items()
                if isinstance(rule_val, dict) and rule_val.get("passed") is False
            ]
            risk_breaches.append(
                {
                    "evaluation_id": ev.id,
                    "order_id": ord_row.id,
                    "client_order_id": ord_row.client_order_id,
                    "strategy_id": ord_row.strategy_id,
                    "symbol": f"{inst.exchange}:{inst.symbol}"
                    if inst
                    else str(ord_row.instrument_id),
                    "side": ord_row.side,
                    "quantity": ord_row.quantity,
                    "breached_rules": failed_rules,
                    "reason": ev.reason,
                    "evaluated_at": _ensure_utc(ev.evaluated_at),
                }
            )

        # ------------------------------------------------------------------
        # 5. Data-Quality & Operational Warnings
        # ------------------------------------------------------------------
        warnings: list[dict[str, object]] = []
        if (
            policy is not None
            and policy.kill_switch_enabled
            and (_ensure_utc(policy.updated_at) <= eval_now or as_of_utc is None)
        ):
            warnings.append(
                {
                    "severity": "HIGH",
                    "category": "RISK_KILL_SWITCH",
                    "source": "risk_policy",
                    "message": (
                        "Emergency risk policy kill switch is enabled; paper execution is halted."
                    ),
                    "occurred_at": _ensure_utc(policy.updated_at),
                }
            )
        if daily_loss_breached:
            warnings.append(
                {
                    "severity": "HIGH",
                    "category": "DAILY_LOSS_CIRCUIT_BREAKER",
                    "source": "risk_policy",
                    "message": (
                        f"Daily realized loss ({today_realized_pnl}) reached limit "
                        f"(-{max_daily_loss_limit}) on {local_today.isoformat()} ({tz_name})."
                    ),
                    "occurred_at": eval_now,
                }
            )
        if currency_mismatch_insts:
            warnings.append(
                {
                    "severity": "HIGH",
                    "category": "CURRENCY_MISMATCH",
                    "source": "portfolio_valuation",
                    "message": (
                        f"Held position(s) {sorted(currency_mismatch_insts)} do not match "
                        f"account base_currency '{account.base_currency}'; refusing to sum "
                        "incompatible currencies into equity."
                    ),
                    "occurred_at": eval_now,
                }
            )
        if unvalued_positions_count > 0:
            warnings.append(
                {
                    "severity": "HIGH",
                    "category": "MISSING_MARKET_PRICE",
                    "source": "portfolio_valuation",
                    "message": (
                        f"{unvalued_positions_count} open position(s) lack persisted OHLCV bars; "
                        "equity and unrealized P&L are marked Unavailable instead of fabricated."
                    ),
                    "occurred_at": eval_now,
                }
            )
        elif missing_mtm_timestamps:
            sample_ts, sample_inst = missing_mtm_timestamps[0]
            inst_obj = instruments.get(sample_inst)
            sym_label = inst_obj.symbol if inst_obj is not None else str(sample_inst)
            warnings.append(
                {
                    "severity": "MEDIUM",
                    "category": "HISTORICAL_MARK_GAP",
                    "source": "equity_curve",
                    "message": (
                        f"Skipped {len(missing_mtm_timestamps)} historical equity point(s) lacking "
                        f"persisted OHLCV close for {sym_label} at {sample_ts.isoformat()}."
                    ),
                    "occurred_at": sample_ts,
                }
            )

        for se in session_events:
            details = se.details_json or {}
            if se.event_type in {
                "BAR_GAP_BLOCKED",
                "BAR_STALE",
                "BAR_DELAYED",
                "BAR_EOD_DISALLOWED",
                "BAR_NO_LIQUIDITY",
            }:
                warnings.append(
                    {
                        "severity": (
                            "HIGH"
                            if se.event_type
                            in {"BAR_GAP_BLOCKED", "BAR_DELAYED", "BAR_EOD_DISALLOWED"}
                            else "MEDIUM"
                        ),
                        "category": se.event_type,
                        "source": f"paper_session:{se.paper_session_id}",
                        "message": se.summary,
                        "occurred_at": _ensure_utc(se.occurred_at),
                    }
                )
            elif details.get("execution_decision") == "ALLOWED_EXPLICIT_GAP":
                warnings.append(
                    {
                        "severity": "MEDIUM",
                        "category": "EXPLICIT_GAP_EXECUTION",
                        "source": f"paper_session:{se.paper_session_id}",
                        "message": f"Executed bar with explicit gap override: {se.summary}",
                        "occurred_at": _ensure_utc(se.occurred_at),
                    }
                )

        checked_insts: set[uuid.UUID] = set()
        for inst_id in sorted(relevant_inst_ids, key=str):
            if inst_id in checked_insts:
                continue
            checked_insts.add(inst_id)
            inst_obj = instruments.get(inst_id)
            b_rows = bars_by_inst.get(inst_id, [])
            delayed_bars = [b for b in b_rows if b.is_delayed]
            if delayed_bars and inst_obj is not None:
                max_del = max(b.delay_minutes for b in delayed_bars)
                srcs = sorted({b.source for b in delayed_bars})
                warnings.append(
                    {
                        "severity": "INFO",
                        "category": "DELAYED_MARKET_DATA",
                        "source": ",".join(srcs),
                        "message": (
                            f"{inst_obj.exchange}:{inst_obj.symbol} uses delayed market data "
                            f"(up to {max_del}m delay, sources={srcs})."
                        ),
                        "occurred_at": _ensure_utc(delayed_bars[-1].bar_timestamp),
                    }
                )
            if inst_obj is not None:
                cal_obj = calendars.get(inst_obj.calendar_code)
                if cal_obj is not None and cal_obj.verification_status != "VERIFIED":
                    warnings.append(
                        {
                            "severity": "INFO",
                            "category": "UNVERIFIED_CALENDAR",
                            "source": cal_obj.code,
                            "message": (
                                f"Calendar '{cal_obj.code}' has status "
                                f"'{cal_obj.verification_status}' (manual/sample schedule)."
                            ),
                            "occurred_at": eval_now,
                        }
                    )

        for ca in corp_actions:
            if ca.verification_status != "VERIFIED":
                inst_obj = instruments.get(ca.instrument_id)
                warnings.append(
                    {
                        "severity": "INFO",
                        "category": "UNVERIFIED_CORPORATE_ACTION",
                        "source": ca.source,
                        "message": (
                            f"Manual {ca.action_type} corporate action on "
                            f"{inst_obj.symbol if inst_obj else ca.instrument_id} "
                            f"(ex_date={ca.ex_date.isoformat()}) has status "
                            f"'{ca.verification_status}'."
                        ),
                        "occurred_at": _ensure_utc(ca.effective_at),
                    }
                )

        # Latest reconciliation snapshot as of eval_now
        latest_recon = session.execute(
            select(ExecutionReconciliationRunModel)
            .where(
                ExecutionReconciliationRunModel.account_id == account_id,
                ExecutionReconciliationRunModel.occurred_at <= eval_now,
            )
            .order_by(ExecutionReconciliationRunModel.occurred_at.desc())
            .limit(1)
        ).scalar_one_or_none()
        latest_reconciliation: dict[str, object] = (
            {
                "run_id": latest_recon.id,
                "status": latest_recon.status,
                "discrepancy_count": latest_recon.discrepancy_count,
                "occurred_at": _ensure_utc(latest_recon.occurred_at),
            }
            if latest_recon is not None
            else {
                "run_id": None,
                "status": "NOT_RUN",
                "discrepancy_count": 0,
                "occurred_at": None,
            }
        )
        if latest_recon is not None and latest_recon.discrepancy_count > 0:
            warnings.append(
                {
                    "severity": "HIGH",
                    "category": "RECONCILIATION_DISCREPANCY",
                    "source": "reconciliation",
                    "message": (
                        f"Latest reconciliation reported {latest_recon.discrepancy_count} "
                        f"discrepancies (status={latest_recon.status})."
                    ),
                    "occurred_at": _ensure_utc(latest_recon.occurred_at),
                }
            )

        warnings.sort(key=lambda w: str(w["occurred_at"]), reverse=True)
        strategy_performance = [
            sb.to_dict()
            for sb in sorted(strategy_buckets.values(), key=lambda item: item.strategy_id)
        ]

        return PaperOperationsReport(
            account_id=account.id,
            account_name=account.name,
            base_currency=account.base_currency,
            reporting_timezone=tz_name,
            as_of_utc=eval_now,
            cash_balance=as_of_cash,
            reserved_cash=as_of_reserved,
            available_cash=as_of_available,
            realized_pnl=as_of_realized_pnl,
            unrealized_pnl=as_of_unrealized,
            equity_value=as_of_equity,
            max_drawdown_amount=max_drawdown_amount,
            max_drawdown_pct=max_drawdown_pct,
            current_drawdown_pct=current_drawdown_pct,
            risk_status=risk_status,
            execution_quality=execution_quality,
            equity_curve=equity_curve[-500:],
            daily_equity_curve=daily_equity_curve,
            daily_summaries=daily_summaries,
            strategy_performance=strategy_performance,
            risk_breaches=risk_breaches,
            data_quality_warnings=warnings,
            latest_reconciliation=latest_reconciliation,
        )
