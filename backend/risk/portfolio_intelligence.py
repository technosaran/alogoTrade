"""Phase 9 unified portfolio intelligence and historical as-of analytics engine."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.core.config import Settings
from backend.core.domain import OrderSide
from backend.core.exceptions import ResourceNotFoundError
from backend.core.money import ZERO, format_decimal, round_money
from backend.execution.operations_report import PaperOperationsReportService
from backend.market_data.calendars import validate_timezone_name
from backend.market_data.ingestion import MarketDataIngestionService
from backend.portfolio.ledger import PortfolioAccountingService, compute_split_quantity
from backend.storage.models.instruments import InstrumentModel
from backend.storage.models.market_data import OhlcvBarModel
from backend.storage.models.orders_and_audit import OrderFillModel, OrderModel
from backend.storage.models.portfolio import (
    PortfolioAccountModel,
    PortfolioCorporateActionModel,
    PositionModel,
)

_PCT_HUNDRED = Decimal("100")


@dataclass(slots=True)
class _RawPosEntry:
    inst: InstrumentModel
    qty: Decimal
    avg_px: Decimal
    cost_basis: Decimal
    latest_bar: OhlcvBarModel | None
    bar_ts: datetime | None
    is_delayed: bool
    is_stale: bool
    mv: Decimal | None
    upnl: Decimal | None
    upnl_pct: Decimal | None


@dataclass(slots=True)
class _AllocBucket:
    group: str
    instruments_count: int = 0
    market_value: Decimal = ZERO
    cost_basis: Decimal = ZERO
    unrealized_pnl: Decimal = ZERO
    has_missing_valuation: bool = False


def _ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


@dataclass(frozen=True, slots=True)
class PositionAnalyticsItem:
    """Point-in-time analytics row for a single held instrument."""

    instrument_id: uuid.UUID
    symbol: str
    exchange: str
    asset_class: str
    currency: str
    sector: str | None
    industry: str | None
    calendar_code: str
    timezone: str
    quantity: Decimal
    avg_entry_price: Decimal
    cost_basis: Decimal
    latest_close: Decimal | None
    latest_bar_timestamp: datetime | None
    latest_bar_timeframe: str | None
    is_delayed: bool
    is_stale: bool
    market_value: Decimal | None
    unrealized_pnl: Decimal | None
    unrealized_pnl_pct: Decimal | None
    weight_pct_equity: Decimal | None
    weight_pct_invested: Decimal | None

    def to_dict(self) -> dict[str, object]:
        return {
            "instrument_id": str(self.instrument_id),
            "symbol": self.symbol,
            "exchange": self.exchange,
            "asset_class": self.asset_class,
            "currency": self.currency,
            "sector": self.sector,
            "industry": self.industry,
            "sector_label": self.sector or "UNCLASSIFIED",
            "calendar_code": self.calendar_code,
            "timezone": self.timezone,
            "quantity": format_decimal(self.quantity),
            "avg_entry_price": format_decimal(self.avg_entry_price),
            "cost_basis": format_decimal(self.cost_basis),
            "latest_close": (
                format_decimal(self.latest_close) if self.latest_close is not None else None
            ),
            "latest_bar_timestamp": (
                self.latest_bar_timestamp.isoformat()
                if self.latest_bar_timestamp is not None
                else None
            ),
            "latest_bar_timeframe": self.latest_bar_timeframe,
            "is_delayed": self.is_delayed,
            "is_stale": self.is_stale,
            "market_value": (
                format_decimal(self.market_value) if self.market_value is not None else None
            ),
            "unrealized_pnl": (
                format_decimal(self.unrealized_pnl) if self.unrealized_pnl is not None else None
            ),
            "unrealized_pnl_pct": (
                format_decimal(self.unrealized_pnl_pct)
                if self.unrealized_pnl_pct is not None
                else None
            ),
            "weight_pct_equity": (
                format_decimal(self.weight_pct_equity)
                if self.weight_pct_equity is not None
                else None
            ),
            "weight_pct_invested": (
                format_decimal(self.weight_pct_invested)
                if self.weight_pct_invested is not None
                else None
            ),
        }


class PortfolioIntelligenceService:
    """Computes point-in-time as-of portfolio allocation, exposure, concentration, & returns."""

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
        self._ops = PaperOperationsReportService(
            settings=settings,
            portfolio=self._portfolio,
            ingestion=self._ingestion,
        )

    def _reconstruct_as_of_holdings(
        self,
        session: Session,
        account: PortfolioAccountModel,
        eval_now: datetime,
        instruments: dict[uuid.UUID, InstrumentModel],
    ) -> tuple[dict[uuid.UUID, Decimal], dict[uuid.UUID, Decimal]]:
        """Reconstruct exact inventory & average cost basis strictly from events <= eval_now."""
        orders = list(
            session.execute(
                select(OrderModel).where(
                    OrderModel.account_id == account.id,
                    OrderModel.created_at <= eval_now,
                )
            )
            .scalars()
            .all()
        )
        order_by_id = {o.id: o for o in orders}
        fills: list[OrderFillModel] = []
        if order_by_id:
            fills = list(
                session.execute(
                    select(OrderFillModel).where(
                        OrderFillModel.order_id.in_(list(order_by_id.keys())),
                        OrderFillModel.filled_at <= eval_now,
                    )
                )
                .scalars()
                .all()
            )
        future_fills_exist = (
            session.execute(
                select(OrderFillModel.id)
                .join(OrderModel, OrderFillModel.order_id == OrderModel.id)
                .where(
                    OrderModel.account_id == account.id,
                    OrderFillModel.filled_at > eval_now,
                )
                .limit(1)
            ).scalar_one_or_none()
            is not None
        )
        corp_actions = list(
            session.execute(
                select(PortfolioCorporateActionModel)
                .where(
                    PortfolioCorporateActionModel.account_id == account.id,
                    PortfolioCorporateActionModel.effective_at <= eval_now,
                )
                .order_by(PortfolioCorporateActionModel.effective_at.asc())
            )
            .scalars()
            .all()
        )

        # Match operations_report seeded-position fixture behavior strictly when no fills exist.
        if not fills and not future_fills_exist and not corp_actions:
            open_rows = list(
                session.execute(
                    select(PositionModel).where(
                        PositionModel.account_id == account.id,
                        PositionModel.quantity > ZERO,
                    )
                )
                .scalars()
                .all()
            )
            qty_map: dict[uuid.UUID, Decimal] = {}
            avg_map: dict[uuid.UUID, Decimal] = {}
            for row in open_rows:
                if _ensure_utc(row.updated_at) <= eval_now:
                    qty_map[row.instrument_id] = row.quantity
                    avg_map[row.instrument_id] = row.avg_entry_price
            return qty_map, avg_map

        inv_events: list[tuple[datetime, int, int, uuid.UUID, object]] = []
        for ca in corp_actions:
            if ca.action_type == "SPLIT" or (
                ca.action_type == "RIGHTS"
                and ca.rights_policy == "SUBSCRIBE"
                and (ca.subscribed_quantity or ZERO) > ZERO
            ):
                inv_events.append((_ensure_utc(ca.effective_at), 0, 0, ca.id, ca))
        for fl in fills:
            side_rank = 0 if order_by_id[fl.order_id].side == OrderSide.BUY.value else 1
            inv_events.append((_ensure_utc(fl.filled_at), 1, side_rank, fl.id, fl))
        inv_events.sort(key=lambda item: (item[0], item[1], item[2], str(item[3])))

        acct_qty: dict[uuid.UUID, Decimal] = defaultdict(lambda: ZERO)
        acct_avg: dict[uuid.UUID, Decimal] = defaultdict(lambda: ZERO)
        for _, kind, _, _, payload in inv_events:
            if kind == 0:
                ca_row: PortfolioCorporateActionModel = payload  # type: ignore[assignment]
                inst_meta = instruments.get(ca_row.instrument_id)
                lot_sz = inst_meta.lot_size if inst_meta is not None else Decimal("1")
                old_q = acct_qty[ca_row.instrument_id]
                if ca_row.action_type == "RIGHTS":
                    sub_q = ca_row.subscribed_quantity or ZERO
                    sub_px = ca_row.subscription_price or ZERO
                    if sub_q > ZERO and sub_px > ZERO:
                        old_cost = round_money(old_q * acct_avg[ca_row.instrument_id])
                        new_q = round_money(old_q + sub_q)
                        acct_qty[ca_row.instrument_id] = new_q
                        acct_avg[ca_row.instrument_id] = (
                            round_money((old_cost + round_money(sub_q * sub_px)) / new_q)
                            if new_q > ZERO
                            else ZERO
                        )
                elif old_q > ZERO:
                    old_cost = round_money(old_q * acct_avg[ca_row.instrument_id])
                    new_q = compute_split_quantity(
                        old_q,
                        ca_row.ratio,
                        lot_size=lot_sz,
                        rounding_mode=ca_row.rounding_mode,
                    )
                    acct_qty[ca_row.instrument_id] = new_q
                    acct_avg[ca_row.instrument_id] = (
                        round_money(old_cost / new_q) if new_q > ZERO else ZERO
                    )
            else:
                fl_ev: OrderFillModel = payload  # type: ignore[assignment]
                ord_ev = order_by_id[fl_ev.order_id]
                iid = ord_ev.instrument_id
                fill_notional = round_money(fl_ev.fill_quantity * fl_ev.fill_price)
                if ord_ev.side == OrderSide.BUY.value:
                    old_q = acct_qty[iid]
                    new_q = old_q + fl_ev.fill_quantity
                    old_cost = round_money(old_q * acct_avg[iid])
                    acct_qty[iid] = new_q
                    acct_avg[iid] = (
                        round_money((old_cost + fill_notional) / new_q) if new_q > ZERO else ZERO
                    )
                else:
                    acct_qty[iid] = max(ZERO, acct_qty[iid] - fl_ev.fill_quantity)
                    if acct_qty[iid] == ZERO:
                        acct_avg[iid] = ZERO

        held_qty = {iid: q for iid, q in acct_qty.items() if q > ZERO}
        held_avg = {iid: acct_avg[iid] for iid in held_qty}
        return held_qty, held_avg

    @staticmethod
    def _latest_bar_as_of(
        session: Session,
        instrument_id: uuid.UUID,
        eval_now: datetime,
    ) -> OhlcvBarModel | None:
        return (
            session.execute(
                select(OhlcvBarModel)
                .where(
                    OhlcvBarModel.instrument_id == instrument_id,
                    OhlcvBarModel.bar_timestamp <= eval_now,
                )
                .order_by(OhlcvBarModel.bar_timestamp.desc(), OhlcvBarModel.id.desc())
                .limit(1)
            )
            .scalars()
            .first()
        )

    @staticmethod
    def _aggregate_allocation(
        items: list[PositionAnalyticsItem],
        key_fn: Callable[[PositionAnalyticsItem], str],
        *,
        total_equity: Decimal | None,
        invested_capital: Decimal | None,
    ) -> list[dict[str, object]]:
        buckets: dict[str, _AllocBucket] = {}
        for item in items:
            label = key_fn(item)
            bucket = buckets.setdefault(label, _AllocBucket(group=label))
            bucket.instruments_count += 1
            bucket.cost_basis = round_money(bucket.cost_basis + item.cost_basis)
            if item.market_value is None or item.unrealized_pnl is None:
                bucket.has_missing_valuation = True
            else:
                bucket.market_value = round_money(bucket.market_value + item.market_value)
                bucket.unrealized_pnl = round_money(bucket.unrealized_pnl + item.unrealized_pnl)

        rows: list[dict[str, object]] = []
        for label in sorted(buckets.keys()):
            b = buckets[label]
            missing_val = b.has_missing_valuation
            mv: Decimal | None = None if missing_val else b.market_value
            upnl: Decimal | None = None if missing_val else b.unrealized_pnl
            w_eq = (
                round_money((mv / total_equity) * _PCT_HUNDRED)
                if mv is not None and total_equity is not None and total_equity > ZERO
                else None
            )
            w_inv = (
                round_money((mv / invested_capital) * _PCT_HUNDRED)
                if mv is not None and invested_capital is not None and invested_capital > ZERO
                else None
            )
            rows.append(
                {
                    "group": label,
                    "instruments_count": b.instruments_count,
                    "market_value": format_decimal(mv) if mv is not None else None,
                    "cost_basis": format_decimal(b.cost_basis),
                    "unrealized_pnl": format_decimal(upnl) if upnl is not None else None,
                    "weight_pct_equity": format_decimal(w_eq) if w_eq is not None else None,
                    "weight_pct_invested": format_decimal(w_inv) if w_inv is not None else None,
                    "valuation_status": "UNAVAILABLE" if missing_val else "COMPLETE",
                }
            )
        rows.sort(
            key=lambda r: float(str(r["market_value"])) if r["market_value"] is not None else -1.0,
            reverse=True,
        )
        return rows

    def analyze_portfolio(
        self,
        session: Session,
        account_id: uuid.UUID,
        *,
        as_of_utc: datetime | None = None,
        stale_after_hours: int = 72,
    ) -> dict[str, object]:
        """Compute full point-in-time portfolio intelligence analytics without mutating state."""
        eval_now = _ensure_utc(as_of_utc) if as_of_utc is not None else datetime.now(UTC)
        account = session.get(PortfolioAccountModel, account_id)
        if account is None:
            raise ResourceNotFoundError(f"Portfolio account '{account_id}' not found.")

        validate_timezone_name(getattr(account, "reporting_timezone", "UTC"))
        report = self._ops.build_account_report(session, account_id, as_of_utc=eval_now)
        instruments = {
            row.id: row for row in session.execute(select(InstrumentModel)).scalars().all()
        }
        held_qty, held_avg = self._reconstruct_as_of_holdings(
            session, account, eval_now, instruments
        )

        warnings: list[str] = []
        missing_price_symbols: list[str] = []
        stale_symbols: list[str] = []
        delayed_symbols: list[str] = []
        currency_mismatch_symbols: list[str] = []
        unclassified_sector_symbols: list[str] = []

        raw_pos_entries: list[_RawPosEntry] = []
        total_cost_basis = ZERO
        all_valued = True
        currency_conflict = False
        stale_cutoff = eval_now - timedelta(hours=max(1, stale_after_hours))

        for iid in sorted(held_qty.keys(), key=str):
            inst = instruments.get(iid)
            if inst is None:
                continue
            qty = held_qty[iid]
            avg_px = held_avg.get(iid, ZERO)
            cost_basis = round_money(qty * avg_px)
            total_cost_basis = round_money(total_cost_basis + cost_basis)

            if inst.currency.upper() != account.base_currency.upper():
                currency_conflict = True
                all_valued = False
                currency_mismatch_symbols.append(f"{inst.exchange}:{inst.symbol} ({inst.currency})")

            if not inst.sector:
                unclassified_sector_symbols.append(f"{inst.exchange}:{inst.symbol}")

            latest_bar = self._latest_bar_as_of(session, iid, eval_now)
            bar_ts = _ensure_utc(latest_bar.bar_timestamp) if latest_bar is not None else None
            is_delayed = bool(latest_bar.is_delayed) if latest_bar is not None else False
            is_stale = bar_ts is not None and bar_ts < stale_cutoff
            if latest_bar is None:
                all_valued = False
                missing_price_symbols.append(f"{inst.exchange}:{inst.symbol}")
                mv: Decimal | None = None
                upnl: Decimal | None = None
                upnl_pct: Decimal | None = None
            elif inst.currency.upper() != account.base_currency.upper():
                mv = None
                upnl = None
                upnl_pct = None
            else:
                mv = round_money(qty * latest_bar.close)
                upnl = round_money(qty * (latest_bar.close - avg_px))
                upnl_pct = (
                    round_money((upnl / cost_basis) * _PCT_HUNDRED) if cost_basis > ZERO else None
                )
            if is_stale:
                stale_symbols.append(f"{inst.exchange}:{inst.symbol}")
            if is_delayed:
                delayed_symbols.append(f"{inst.exchange}:{inst.symbol}")

            raw_pos_entries.append(
                _RawPosEntry(
                    inst=inst,
                    qty=qty,
                    avg_px=avg_px,
                    cost_basis=cost_basis,
                    latest_bar=latest_bar,
                    bar_ts=bar_ts,
                    is_delayed=is_delayed,
                    is_stale=is_stale,
                    mv=mv,
                    upnl=upnl,
                    upnl_pct=upnl_pct,
                )
            )

        if missing_price_symbols:
            warnings.append(
                f"Missing mark-to-market price bar(s) as of {eval_now.isoformat()} for: "
                f"{missing_price_symbols}."
            )
        if stale_symbols:
            warnings.append(
                f"Stale market price bar(s) older than {stale_after_hours}h for: {stale_symbols}."
            )
        if delayed_symbols:
            warnings.append(
                f"Delayed market data detected on held instrument(s): {delayed_symbols}."
            )
        if currency_mismatch_symbols:
            warnings.append(
                f"Foreign-currency holdings lack portfolio FX conversion to "
                f"{account.base_currency}: {currency_mismatch_symbols}."
            )
        if unclassified_sector_symbols:
            warnings.append(
                f"Explicit sector metadata missing for {unclassified_sector_symbols}; "
                "grouped as UNCLASSIFIED without synthetic sector assignment."
            )

        # Fail closed on aggregate equity/exposure if any holding lacks valuation or currency match.
        if not held_qty:
            invested_capital: Decimal | None = ZERO
            total_equity: Decimal | None = report.cash_balance
            unrealized_pnl: Decimal | None = ZERO
        elif not all_valued or currency_conflict or report.equity_value is None:
            invested_capital = None
            total_equity = None
            unrealized_pnl = None
        else:
            invested_capital = round_money(
                sum((e.mv for e in raw_pos_entries if e.mv is not None), ZERO)
            )
            total_equity = round_money(report.cash_balance + invested_capital)
            unrealized_pnl = round_money(
                sum((e.upnl for e in raw_pos_entries if e.upnl is not None), ZERO)
            )

        positions: list[PositionAnalyticsItem] = []
        for entry in raw_pos_entries:
            inst = entry.inst
            mv_val = entry.mv
            latest_bar = entry.latest_bar
            w_eq = (
                round_money((mv_val / total_equity) * _PCT_HUNDRED)
                if mv_val is not None and total_equity is not None and total_equity > ZERO
                else None
            )
            w_inv = (
                round_money((mv_val / invested_capital) * _PCT_HUNDRED)
                if mv_val is not None and invested_capital is not None and invested_capital > ZERO
                else None
            )
            positions.append(
                PositionAnalyticsItem(
                    instrument_id=inst.id,
                    symbol=inst.symbol,
                    exchange=inst.exchange,
                    asset_class=inst.asset_class,
                    currency=inst.currency,
                    sector=inst.sector,
                    industry=inst.industry,
                    calendar_code=inst.calendar_code,
                    timezone=inst.timezone,
                    quantity=entry.qty,
                    avg_entry_price=entry.avg_px,
                    cost_basis=entry.cost_basis,
                    latest_close=latest_bar.close if latest_bar is not None else None,
                    latest_bar_timestamp=entry.bar_ts,
                    latest_bar_timeframe=latest_bar.timeframe if latest_bar is not None else None,
                    is_delayed=entry.is_delayed,
                    is_stale=entry.is_stale,
                    market_value=mv_val,
                    unrealized_pnl=entry.upnl,
                    unrealized_pnl_pct=entry.upnl_pct,
                    weight_pct_equity=w_eq,
                    weight_pct_invested=w_inv,
                )
            )
        positions.sort(
            key=lambda p: float(p.market_value) if p.market_value is not None else -1.0,
            reverse=True,
        )

        # Exposure metrics (long-only, 1x cash-settled)
        long_exposure_pct: Decimal | None = None
        cash_exposure_pct: Decimal | None = None
        gross_exposure_pct: Decimal | None = None
        if total_equity is not None and total_equity > ZERO and invested_capital is not None:
            long_exposure_pct = round_money((invested_capital / total_equity) * _PCT_HUNDRED)
            cash_exposure_pct = round_money((report.cash_balance / total_equity) * _PCT_HUNDRED)
            gross_exposure_pct = long_exposure_pct
        elif total_equity is not None and total_equity == ZERO:
            long_exposure_pct = ZERO
            cash_exposure_pct = ZERO
            gross_exposure_pct = ZERO

        # Concentration metrics over invested weights & total equity
        hhi_invested: Decimal | None = None
        hhi_equity: Decimal | None = None
        effective_holdings: Decimal | None = None
        largest_pos_pct: Decimal | None = None
        top3_conc_pct: Decimal | None = None
        if not positions:
            largest_pos_pct = ZERO
            top3_conc_pct = ZERO
        elif (
            all_valued
            and not currency_conflict
            and total_equity is not None
            and total_equity > ZERO
        ):
            eq_weights = [
                (p.weight_pct_equity or ZERO) / _PCT_HUNDRED for p in positions if p.market_value
            ]
            if eq_weights:
                largest_pos_pct = round_money(max(eq_weights) * _PCT_HUNDRED)
                top3 = sorted(eq_weights, reverse=True)[:3]
                top3_conc_pct = round_money(sum(top3, ZERO) * _PCT_HUNDRED)
                cash_w = max(ZERO, report.cash_balance / total_equity)
                hhi_eq_val = sum((w * w for w in eq_weights), ZERO) + (cash_w * cash_w)
                hhi_equity = round_money(hhi_eq_val)
            if invested_capital is not None and invested_capital > ZERO:
                inv_weights = [
                    (p.market_value or ZERO) / invested_capital
                    for p in positions
                    if p.market_value is not None and p.market_value > ZERO
                ]
                if inv_weights:
                    hhi_inv_val = sum((w * w for w in inv_weights), ZERO)
                    hhi_invested = round_money(hhi_inv_val)
                    if hhi_inv_val > ZERO:
                        effective_holdings = round_money(Decimal("1") / hhi_inv_val)

        # Chronological event-level return series from Operations Report equity_curve
        # and canonical daily end-of-session return series from daily_equity_curve.
        daily_returns: list[dict[str, object]] = []
        bar_returns: list[dict[str, object]] = []
        prev_eq: Decimal | None = None
        first_eq: Decimal | None = None
        last_eq: Decimal | None = None
        for pt in report.equity_curve:
            eq_val = pt.get("equity")
            ts_obj = pt.get("timestamp")
            if not isinstance(eq_val, Decimal) or not isinstance(ts_obj, datetime):
                continue
            if first_eq is None and eq_val > ZERO:
                first_eq = eq_val
            last_eq = eq_val
            raw_dd = pt.get("drawdown_pct")
            dd_dec = raw_dd if isinstance(raw_dd, Decimal) else ZERO
            if prev_eq is not None and prev_eq > ZERO:
                ret_pct = round_money(((eq_val - prev_eq) / prev_eq) * _PCT_HUNDRED)
                cum_pct = (
                    round_money(((eq_val - first_eq) / first_eq) * _PCT_HUNDRED)
                    if first_eq is not None and first_eq > ZERO
                    else ZERO
                )
                bar_returns.append(
                    {
                        "timestamp": ts_obj.isoformat(),
                        "equity": format_decimal(eq_val),
                        "return_pct": format_decimal(ret_pct),
                        "cumulative_return_pct": format_decimal(cum_pct),
                        "drawdown_pct": format_decimal(dd_dec),
                    }
                )
            prev_eq = eq_val

        prev_day_eq: Decimal | None = None
        day_first_eq: Decimal | None = None
        day_last_eq: Decimal | None = None
        verified_eod_count = 0
        for pt in report.daily_equity_curve:
            d_raw = pt.get("trading_date")
            if not isinstance(d_raw, date):
                continue
            d_key = d_raw.isoformat()
            pt_status = str(pt.get("status") or "UNAVAILABLE")
            d_val = pt.get("equity")
            breaks_cont = bool(pt.get("breaks_continuity", pt_status != "VERIFIED_EOD"))

            if pt_status != "VERIFIED_EOD" or not isinstance(d_val, Decimal):
                if breaks_cont:
                    prev_day_eq = None
                daily_returns.append(
                    {
                        "date": d_key,
                        "equity": None,
                        "daily_return_pct": None,
                        "cumulative_return_pct": None,
                        "status": pt_status,
                        "status_reason": str(pt.get("status_reason") or ""),
                    }
                )
                continue

            verified_eod_count += 1
            if day_first_eq is None and d_val > ZERO:
                day_first_eq = d_val
            day_last_eq = d_val
            d_ret: Decimal | None = (
                round_money(((d_val - prev_day_eq) / prev_day_eq) * _PCT_HUNDRED)
                if prev_day_eq is not None and prev_day_eq > ZERO
                else None
            )
            d_cum: Decimal | None = (
                round_money(((d_val - day_first_eq) / day_first_eq) * _PCT_HUNDRED)
                if day_first_eq is not None and day_first_eq > ZERO
                else None
            )
            daily_returns.append(
                {
                    "date": d_key,
                    "equity": format_decimal(d_val),
                    "daily_return_pct": format_decimal(d_ret) if d_ret is not None else None,
                    "cumulative_return_pct": format_decimal(d_cum) if d_cum is not None else None,
                    "status": pt_status,
                    "status_reason": str(pt.get("status_reason") or ""),
                }
            )
            prev_day_eq = d_val

        if (
            verified_eod_count >= 2
            and day_first_eq is not None
            and day_last_eq is not None
            and day_first_eq > ZERO
        ):
            cumulative_return_pct: Decimal | None = round_money(
                ((day_last_eq - day_first_eq) / day_first_eq) * _PCT_HUNDRED
            )
        else:
            cumulative_return_pct = (
                round_money(((last_eq - first_eq) / first_eq) * _PCT_HUNDRED)
                if first_eq is not None and last_eq is not None and first_eq > ZERO
                else None
            )

        # Allocations
        alloc_by_inst = [p.to_dict() for p in positions]
        alloc_by_sector = self._aggregate_allocation(
            positions,
            lambda p: p.sector or "UNCLASSIFIED",
            total_equity=total_equity,
            invested_capital=invested_capital,
        )
        alloc_by_exchange = self._aggregate_allocation(
            positions,
            lambda p: p.exchange,
            total_equity=total_equity,
            invested_capital=invested_capital,
        )
        alloc_by_asset_class = self._aggregate_allocation(
            positions,
            lambda p: p.asset_class,
            total_equity=total_equity,
            invested_capital=invested_capital,
        )

        return {
            "account_id": str(account.id),
            "account_name": account.name,
            "base_currency": account.base_currency,
            "reporting_timezone": account.reporting_timezone,
            "as_of_utc": eval_now.isoformat(),
            "is_empty_portfolio": len(positions) == 0,
            "valuation_complete": all_valued and not currency_conflict,
            "sector_metadata_complete": len(unclassified_sector_symbols) == 0,
            "total_equity": format_decimal(total_equity) if total_equity is not None else None,
            "cash_balance": format_decimal(report.cash_balance),
            "reserved_cash": format_decimal(report.reserved_cash),
            "available_cash": format_decimal(report.available_cash),
            "invested_capital": (
                format_decimal(invested_capital) if invested_capital is not None else None
            ),
            "cost_basis_total": format_decimal(total_cost_basis),
            "realized_pnl": format_decimal(report.realized_pnl),
            "unrealized_pnl": (
                format_decimal(unrealized_pnl) if unrealized_pnl is not None else None
            ),
            "cumulative_return_pct": (
                format_decimal(cumulative_return_pct) if cumulative_return_pct is not None else None
            ),
            "long_exposure_pct": (
                format_decimal(long_exposure_pct) if long_exposure_pct is not None else None
            ),
            "cash_exposure_pct": (
                format_decimal(cash_exposure_pct) if cash_exposure_pct is not None else None
            ),
            "gross_exposure_pct": (
                format_decimal(gross_exposure_pct) if gross_exposure_pct is not None else None
            ),
            "concentration": {
                "holdings_count": len(positions),
                "hhi_invested": format_decimal(hhi_invested) if hhi_invested is not None else None,
                "hhi_equity": format_decimal(hhi_equity) if hhi_equity is not None else None,
                "effective_holdings_count": (
                    format_decimal(effective_holdings) if effective_holdings is not None else None
                ),
                "largest_position_pct": (
                    format_decimal(largest_pos_pct) if largest_pos_pct is not None else None
                ),
                "top_3_concentration_pct": (
                    format_decimal(top3_conc_pct) if top3_conc_pct is not None else None
                ),
            },
            "positions": alloc_by_inst,
            "allocation_by_instrument": alloc_by_inst,
            "allocation_by_sector": alloc_by_sector,
            "allocation_by_exchange": alloc_by_exchange,
            "allocation_by_asset_class": alloc_by_asset_class,
            "daily_returns": daily_returns,
            "daily_equity_curve": [
                {
                    "date": d_v.isoformat()
                    if isinstance((d_v := pt.get("trading_date")), date)
                    else str(d_v),
                    "timestamp": ts_v.isoformat()
                    if isinstance((ts_v := pt.get("timestamp")), datetime)
                    else None,
                    "cash_balance": format_decimal(cb_v)
                    if isinstance((cb_v := pt.get("cash_balance")), Decimal)
                    else None,
                    "market_value": format_decimal(mv_v)
                    if isinstance((mv_v := pt.get("market_value")), Decimal)
                    else None,
                    "equity": format_decimal(eq_v)
                    if isinstance((eq_v := pt.get("equity")), Decimal)
                    else None,
                    "drawdown_amount": format_decimal(dda_v)
                    if isinstance((dda_v := pt.get("drawdown_amount")), Decimal)
                    else None,
                    "drawdown_pct": format_decimal(ddp_v)
                    if isinstance((ddp_v := pt.get("drawdown_pct")), Decimal)
                    else None,
                    "status": str(pt.get("status") or "UNAVAILABLE"),
                    "status_reason": str(pt.get("status_reason") or ""),
                    "is_trading_session": bool(pt.get("is_trading_session", True)),
                    "breaks_continuity": bool(pt.get("breaks_continuity", False)),
                    "session_open_utc": s_open.isoformat()
                    if isinstance((s_open := pt.get("session_open_utc")), datetime)
                    else None,
                    "session_close_utc": s_close.isoformat()
                    if isinstance((s_close := pt.get("session_close_utc")), datetime)
                    else None,
                }
                for pt in report.daily_equity_curve
            ],
            "bar_returns": bar_returns[-500:],
            "equity_curve": [
                {
                    "timestamp": ts_v.isoformat()
                    if isinstance((ts_v := pt.get("timestamp")), datetime)
                    else str(ts_v),
                    "cash_balance": format_decimal(cb_v)
                    if isinstance((cb_v := pt.get("cash_balance")), Decimal)
                    else None,
                    "market_value": format_decimal(mv_v)
                    if isinstance((mv_v := pt.get("market_value")), Decimal)
                    else None,
                    "equity": format_decimal(eq_v)
                    if isinstance((eq_v := pt.get("equity")), Decimal)
                    else None,
                    "drawdown_amount": format_decimal(dda_v)
                    if isinstance((dda_v := pt.get("drawdown_amount")), Decimal)
                    else None,
                    "drawdown_pct": format_decimal(ddp_v)
                    if isinstance((ddp_v := pt.get("drawdown_pct")), Decimal)
                    else None,
                }
                for pt in report.equity_curve[-500:]
            ],
            "data_quality": {
                "missing_price_symbols": missing_price_symbols,
                "stale_symbols": stale_symbols,
                "delayed_symbols": delayed_symbols,
                "currency_mismatch_symbols": currency_mismatch_symbols,
                "unclassified_sector_symbols": unclassified_sector_symbols,
                "stale_after_hours": stale_after_hours,
                "warnings": warnings,
            },
            "warnings": warnings,
            "constraints": {"long_only": True, "cash_settled": True, "max_leverage": "1"},
        }
