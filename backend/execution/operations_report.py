"""Phase 6 read-only paper trading monitoring, equity curve, risk headroom, and reporting."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_DOWN, Decimal
import uuid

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
from backend.market_data.calendars import validate_timezone_name
from backend.market_data.ingestion import MarketDataIngestionService
from backend.portfolio.ledger import PortfolioAccountingService, compute_split_quantity
from backend.storage.models.calendars import TradingCalendarModel
from backend.storage.models.instruments import InstrumentModel
from backend.storage.models.market_data import OhlcvBarModel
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

        # Canonical daily, end-of-session equity series (uncapped by the 500-event chart window).
        daily_equity_curve: list[dict[str, object]] = []
        daily_peak_equity = ZERO
        for d_local in sorted(daily_ending_snapshot.keys()):
            snap = daily_ending_snapshot[d_local]
            if snap is None:
                continue
            d_eq = snap["equity"]
            if not isinstance(d_eq, Decimal):
                continue
            if d_eq > daily_peak_equity:
                daily_peak_equity = d_eq
            d_dd_amt = round_money(daily_peak_equity - d_eq) if daily_peak_equity > d_eq else ZERO
            d_dd_pct = (
                round_money((d_dd_amt / daily_peak_equity) * _PCT_HUNDRED)
                if daily_peak_equity > ZERO
                else ZERO
            )
            daily_equity_curve.append(
                {
                    "trading_date": d_local,
                    "timestamp": snap["timestamp"],
                    "cash_balance": snap["cash_balance"],
                    "market_value": snap["market_value"],
                    "equity": d_eq,
                    "peak_equity": daily_peak_equity,
                    "drawdown_amount": d_dd_amt,
                    "drawdown_pct": d_dd_pct,
                }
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
