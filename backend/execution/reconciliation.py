"""Phase 3 execution recovery and double-entry portfolio reconciliation service."""

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
import uuid

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend.core.config import Settings
from backend.core.domain import TERMINAL_ORDER_STATUSES, OrderSide, OrderStatus, TimeInForce
from backend.core.exceptions import ResourceNotFoundError
from backend.core.money import ZERO, format_decimal, round_money
from backend.execution.oms import OrderManagementService
from backend.execution.paper_adapter import PaperExecutionAdapter
from backend.execution.state_machine import OrderStateMachine
from backend.market_data.calendars import is_order_expired_at
from backend.monitoring.audit import AuditService
from backend.portfolio.ledger import PortfolioAccountingService, compute_split_quantity
from backend.storage.models.instruments import InstrumentModel
from backend.storage.models.orders_and_audit import OrderFillModel, OrderModel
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


def _ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


@dataclass(frozen=True, slots=True)
class ReconciliationReport:
    """Auditable snapshot of account, order, fill, position, and ledger consistency."""

    id: uuid.UUID
    account_id: uuid.UUID
    status: str  # BALANCED | DISCREPANCIES_FOUND | RECOVERED
    orders_inspected: int
    fills_inspected: int
    positions_inspected: int
    sessions_inspected: int
    ledger_balance: Decimal
    cash_balance: Decimal
    reserved_cash: Decimal
    discrepancy_count: int
    discrepancies: list[dict[str, object]]
    actions_taken: list[dict[str, object]]
    occurred_at: datetime


class ExecutionReconciliationService:
    """Inspects and recovers paper execution state without silently mutating ledger truth."""

    def __init__(
        self,
        *,
        settings: Settings,
        portfolio: PortfolioAccountingService | None = None,
        oms: OrderManagementService | None = None,
        adapter: PaperExecutionAdapter | None = None,
        audit: AuditService | None = None,
    ) -> None:
        self._settings = settings
        self._portfolio = portfolio or PortfolioAccountingService()
        self._audit = audit or AuditService()
        self._adapter = adapter or PaperExecutionAdapter(settings)
        self._oms = oms or OrderManagementService(
            settings=settings,
            portfolio=self._portfolio,
            paper_adapter=self._adapter,
            audit=self._audit,
        )

    def _inspect_account(
        self,
        session: Session,
        *,
        account_id: uuid.UUID,
        now_utc: datetime,
    ) -> tuple[
        PortfolioAccountModel,
        Decimal,
        int,
        int,
        int,
        int,
        list[dict[str, object]],
    ]:
        account = session.execute(
            select(PortfolioAccountModel)
            .where(PortfolioAccountModel.id == account_id)
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
        if account is None:
            raise ResourceNotFoundError(f"Portfolio account '{account_id}' not found.")

        trial = self._portfolio.verify_trial_balance(session, account.id)
        discrepancies: list[dict[str, object]] = []

        if not trial.total_debits == trial.total_credits:
            discrepancies.append(
                {
                    "code": "TRIAL_BALANCE_UNBALANCED",
                    "severity": "CRITICAL",
                    "entity_type": "portfolio_account",
                    "entity_id": str(account.id),
                    "detail": (
                        f"Ledger debits ({trial.total_debits}) != credits ({trial.total_credits})."
                    ),
                    "expected": format_decimal(trial.total_debits),
                    "actual": format_decimal(trial.total_credits),
                }
            )

        ledger_total_cash = round_money(trial.ledger_available_cash + trial.ledger_reserved_cash)
        if ledger_total_cash != account.cash_balance:
            discrepancies.append(
                {
                    "code": "CASH_LEDGER_MISMATCH",
                    "severity": "CRITICAL",
                    "entity_type": "portfolio_account",
                    "entity_id": str(account.id),
                    "detail": (
                        f"Account cash_balance ({account.cash_balance}) != "
                        f"ASSET:CASH + ASSET:RESERVED_CASH ({ledger_total_cash})."
                    ),
                    "expected": format_decimal(ledger_total_cash),
                    "actual": format_decimal(account.cash_balance),
                }
            )

        if trial.ledger_reserved_cash != account.reserved_cash:
            discrepancies.append(
                {
                    "code": "RESERVED_CASH_LEDGER_MISMATCH",
                    "severity": "CRITICAL",
                    "entity_type": "portfolio_account",
                    "entity_id": str(account.id),
                    "detail": (
                        f"Account reserved_cash ({account.reserved_cash}) != "
                        f"ASSET:RESERVED_CASH ({trial.ledger_reserved_cash})."
                    ),
                    "expected": format_decimal(trial.ledger_reserved_cash),
                    "actual": format_decimal(account.reserved_cash),
                }
            )

        orders = list(
            session.execute(
                select(OrderModel)
                .where(OrderModel.account_id == account.id)
                .order_by(OrderModel.created_at.asc())
                .execution_options(populate_existing=True)
            )
            .scalars()
            .all()
        )
        order_map = {o.id: o for o in orders}
        order_ids = list(order_map.keys())

        fills: list[OrderFillModel] = []
        if order_ids:
            fills = list(
                session.execute(
                    select(OrderFillModel)
                    .where(OrderFillModel.order_id.in_(order_ids))
                    .order_by(OrderFillModel.filled_at.asc())
                )
                .scalars()
                .all()
            )

        fills_by_order: dict[uuid.UUID, list[OrderFillModel]] = {}
        fills_by_instrument: dict[uuid.UUID, list[tuple[OrderFillModel, OrderModel]]] = {}
        fill_count_by_instrument: dict[uuid.UUID, int] = {}

        fill_journal_refs = {
            row.reference_id
            for row in session.execute(
                select(JournalEntryModel).where(
                    JournalEntryModel.account_id == account.id,
                    JournalEntryModel.reference_type.in_(["FILL_BUY", "FILL_SELL"]),
                )
            )
            .scalars()
            .all()
        }

        for fill in fills:
            fills_by_order.setdefault(fill.order_id, []).append(fill)
            parent = order_map.get(fill.order_id)
            if parent is None:
                discrepancies.append(
                    {
                        "code": "ORPHANED_FILL",
                        "severity": "CRITICAL",
                        "entity_type": "order_fill",
                        "entity_id": str(fill.id),
                        "detail": f"Fill {fill.id} references unknown order {fill.order_id}.",
                    }
                )
                continue
            if parent.status in {OrderStatus.RISK_REJECTED.value, OrderStatus.FAILED.value}:
                discrepancies.append(
                    {
                        "code": "ORPHANED_FILL_INVALID_ORDER_STATE",
                        "severity": "CRITICAL",
                        "entity_type": "order_fill",
                        "entity_id": str(fill.id),
                        "detail": f"Fill {fill.id} attached to rejected/failed order {parent.id}.",
                    }
                )
            if str(fill.id) not in fill_journal_refs:
                discrepancies.append(
                    {
                        "code": "ORPHANED_FILL_NO_LEDGER_ENTRY",
                        "severity": "CRITICAL",
                        "entity_type": "order_fill",
                        "entity_id": str(fill.id),
                        "detail": f"Fill {fill.id} has no matching FILL journal entry.",
                    }
                )
            fills_by_instrument.setdefault(parent.instrument_id, []).append((fill, parent))
            fill_count_by_instrument[parent.instrument_id] = (
                fill_count_by_instrument.get(parent.instrument_id, 0) + 1
            )

        terminal_vals = {s.value for s in TERMINAL_ORDER_STATUSES}
        expected_reserved_sum = ZERO
        intermediate_states = {
            OrderStatus.CREATED.value,
            OrderStatus.VALIDATED.value,
            OrderStatus.PENDING_RISK.value,
            OrderStatus.APPROVED.value,
            OrderStatus.SUBMITTED.value,
            OrderStatus.CANCEL_REQUESTED.value,
        }

        for ord_row in orders:
            ord_fills = fills_by_order.get(ord_row.id, [])
            fills_qty_sum = sum((f.fill_quantity for f in ord_fills), ZERO)
            if fills_qty_sum != ord_row.filled_quantity:
                discrepancies.append(
                    {
                        "code": "ORDER_FILLED_QTY_MISMATCH",
                        "severity": "CRITICAL",
                        "entity_type": "order",
                        "entity_id": str(ord_row.id),
                        "detail": (
                            f"Order filled_quantity ({ord_row.filled_quantity}) != "
                            f"sum of OrderFillModel ({fills_qty_sum})."
                        ),
                        "expected": format_decimal(fills_qty_sum),
                        "actual": format_decimal(ord_row.filled_quantity),
                    }
                )
            if ord_row.filled_quantity > ord_row.quantity:
                discrepancies.append(
                    {
                        "code": "ORDER_OVERFILLED",
                        "severity": "CRITICAL",
                        "entity_type": "order",
                        "entity_id": str(ord_row.id),
                        "detail": (
                            f"Order filled_quantity {ord_row.filled_quantity} exceeds "
                            f"quantity {ord_row.quantity}."
                        ),
                    }
                )
            if (
                ord_row.status == OrderStatus.FILLED.value
                and ord_row.filled_quantity < ord_row.quantity
            ):
                discrepancies.append(
                    {
                        "code": "INCONSISTENT_FILLED_STATUS",
                        "severity": "HIGH",
                        "entity_type": "order",
                        "entity_id": str(ord_row.id),
                        "detail": "Order marked FILLED despite filled_quantity < quantity.",
                    }
                )
            if (
                ord_row.status == OrderStatus.PARTIALLY_FILLED.value
                and ord_row.filled_quantity <= ZERO
            ):
                discrepancies.append(
                    {
                        "code": "INCONSISTENT_PARTIAL_STATUS",
                        "severity": "HIGH",
                        "entity_type": "order",
                        "entity_id": str(ord_row.id),
                        "detail": "Order marked PARTIALLY_FILLED with zero filled_quantity.",
                    }
                )

            if ord_row.status in terminal_vals:
                if ord_row.reserved_cash_amount != ZERO:
                    discrepancies.append(
                        {
                            "code": "TERMINAL_ORDER_WITH_RESERVE",
                            "severity": "HIGH",
                            "entity_type": "order",
                            "entity_id": str(ord_row.id),
                            "detail": (
                                f"Terminal order ({ord_row.status}) still holds "
                                f"reserved_cash_amount={ord_row.reserved_cash_amount}."
                            ),
                        }
                    )
            else:
                expected_reserved_sum = round_money(
                    expected_reserved_sum + ord_row.reserved_cash_amount
                )
                if ord_row.status in intermediate_states:
                    discrepancies.append(
                        {
                            "code": "STUCK_INTERMEDIATE_ORDER",
                            "severity": "HIGH",
                            "entity_type": "order",
                            "entity_id": str(ord_row.id),
                            "detail": (
                                f"Order {ord_row.id} is stuck in intermediate state "
                                f"{ord_row.status}."
                            ),
                        }
                    )
                if ord_row.time_in_force == TimeInForce.DAY.value and is_order_expired_at(
                    ord_row.expires_at_utc, now_utc
                ):
                    exp_ts = _ensure_utc(ord_row.expires_at_utc) if ord_row.expires_at_utc else None
                    discrepancies.append(
                        {
                            "code": "OVERDUE_DAY_ORDER",
                            "severity": "MEDIUM",
                            "entity_type": "order",
                            "entity_id": str(ord_row.id),
                            "detail": (
                                f"Active DAY order expired at "
                                f"{exp_ts.isoformat() if exp_ts else 'unknown'}."
                            ),
                        }
                    )

        if expected_reserved_sum != account.reserved_cash:
            discrepancies.append(
                {
                    "code": "ORDER_RESERVED_CASH_SUM_MISMATCH",
                    "severity": "HIGH",
                    "entity_type": "portfolio_account",
                    "entity_id": str(account.id),
                    "detail": (
                        f"Account reserved_cash ({account.reserved_cash}) != "
                        f"active order reserves ({expected_reserved_sum})."
                    ),
                    "expected": format_decimal(expected_reserved_sum),
                    "actual": format_decimal(account.reserved_cash),
                }
            )

        corporate_actions = list(
            session.execute(
                select(PortfolioCorporateActionModel)
                .where(PortfolioCorporateActionModel.account_id == account.id)
                .order_by(
                    PortfolioCorporateActionModel.effective_at.asc(),
                    PortfolioCorporateActionModel.ex_date.asc(),
                )
            )
            .scalars()
            .all()
        )
        cas_by_instrument: dict[uuid.UUID, list[PortfolioCorporateActionModel]] = {}
        for ca in corporate_actions:
            cas_by_instrument.setdefault(ca.instrument_id, []).append(ca)

        div_entries_by_ref: dict[str, list[JournalEntryModel]] = {}
        rights_entries_by_ref: dict[str, list[JournalEntryModel]] = {}
        for je in (
            session.execute(
                select(JournalEntryModel).where(
                    JournalEntryModel.account_id == account.id,
                    JournalEntryModel.reference_type.in_(
                        [
                            "CORPORATE_ACTION_DIVIDEND",
                            "CORPORATE_ACTION_RIGHTS_SUB",
                            "CORPORATE_ACTION_RIGHTS_SALE",
                        ]
                    ),
                )
            )
            .scalars()
            .all()
        ):
            if je.reference_type == "CORPORATE_ACTION_DIVIDEND":
                div_entries_by_ref.setdefault(je.reference_id, []).append(je)
            else:
                rights_entries_by_ref.setdefault(je.reference_id, []).append(je)

        positions = list(
            session.execute(
                select(PositionModel, InstrumentModel)
                .join(InstrumentModel, PositionModel.instrument_id == InstrumentModel.id)
                .where(PositionModel.account_id == account.id)
                .execution_options(populate_existing=True)
            ).all()
        )
        pos_by_instrument = {pos.instrument_id: (pos, inst) for pos, inst in positions}
        all_instrument_ids = (
            set(pos_by_instrument.keys())
            | set(fills_by_instrument.keys())
            | set(cas_by_instrument.keys())
        )
        ca_by_id = {str(ca.id): ca for ca in corporate_actions}

        # Check orphaned dividend journal entries lacking a persisted corporate action
        for ref_id in div_entries_by_ref:
            if ref_id not in ca_by_id:
                discrepancies.append(
                    {
                        "code": "ORPHANED_DIVIDEND_LEDGER_ENTRY",
                        "severity": "HIGH",
                        "entity_type": "journal_entry",
                        "entity_id": ref_id,
                        "detail": (
                            f"Dividend journal entry references missing corporate action {ref_id}."
                        ),
                    }
                )

        for ref_id in rights_entries_by_ref:
            if ref_id not in ca_by_id:
                discrepancies.append(
                    {
                        "code": "ORPHANED_RIGHTS_LEDGER_ENTRY",
                        "severity": "HIGH",
                        "entity_type": "journal_entry",
                        "entity_id": ref_id,
                        "detail": (
                            f"Rights journal entry references missing corporate action {ref_id}."
                        ),
                    }
                )

        for inst_id in sorted(all_instrument_ids, key=str):
            pos_pair = pos_by_instrument.get(inst_id)
            inst = pos_pair[1] if pos_pair is not None else session.get(InstrumentModel, inst_id)
            if inst is None:
                continue

            inst_fills = fills_by_instrument.get(inst_id, [])
            inst_cas = cas_by_instrument.get(inst_id, [])

            # Merge fills & corporate actions chronologically:
            # (utc_ts, 0=CA / 1=FILL, 0=BUY / 1=SELL, id)
            timeline: list[
                tuple[
                    datetime,
                    int,
                    int,
                    str,
                    tuple[OrderFillModel, OrderModel] | None,
                    PortfolioCorporateActionModel | None,
                ]
            ] = []
            for f_row, p_row in inst_fills:
                side_rank = 0 if p_row.side == OrderSide.BUY.value else 1
                timeline.append(
                    (
                        _ensure_utc(f_row.filled_at),
                        1,
                        side_rank,
                        str(f_row.id),
                        (f_row, p_row),
                        None,
                    )
                )
            for ca in inst_cas:
                timeline.append((_ensure_utc(ca.effective_at), 0, 0, str(ca.id), None, ca))
            timeline.sort(key=lambda item: (item[0], item[1], item[2], item[3]))

            sim_qty = ZERO
            sim_cost_basis = ZERO
            sim_avg_price = ZERO
            seen_ca_keys: set[tuple[str, object]] = set()

            for _ts, _kind, _side_rank, _eid, fill_item, ca_item in timeline:
                if fill_item is not None:
                    f_row, p_row = fill_item
                    if p_row.side == OrderSide.BUY.value:
                        gross_notional = round_money(f_row.fill_quantity * f_row.fill_price)
                        sim_cost_basis = round_money(sim_cost_basis + gross_notional)
                        sim_qty = sim_qty + f_row.fill_quantity
                        sim_avg_price = (
                            round_money(sim_cost_basis / sim_qty) if sim_qty > ZERO else ZERO
                        )
                    else:
                        basis_relieved = round_money(f_row.fill_quantity * sim_avg_price)
                        sim_cost_basis = round_money(sim_cost_basis - basis_relieved)
                        sim_qty = sim_qty - f_row.fill_quantity
                        sim_avg_price = (
                            ZERO if sim_qty <= ZERO else round_money(sim_cost_basis / sim_qty)
                        )
                elif ca_item is not None:
                    ca = ca_item
                    if not ca.source.strip() or not ca.is_manual_override:
                        discrepancies.append(
                            {
                                "code": "INVALID_CORPORATE_ACTION_PROVENANCE",
                                "severity": "HIGH",
                                "entity_type": "corporate_action",
                                "entity_id": str(ca.id),
                                "detail": (
                                    f"Corporate action {ca.id} lacks explicit manual provenance."
                                ),
                            }
                        )
                    dedup_key = (ca.action_type, ca.ex_date)
                    if dedup_key in seen_ca_keys:
                        discrepancies.append(
                            {
                                "code": "DUPLICATE_CORPORATE_ACTION",
                                "severity": "CRITICAL",
                                "entity_type": "corporate_action",
                                "entity_id": str(ca.id),
                                "detail": (
                                    f"Duplicate {ca.action_type} corporate action on "
                                    f"{ca.ex_date.isoformat()} for {inst.symbol}."
                                ),
                            }
                        )
                    seen_ca_keys.add(dedup_key)

                    if not ca.applied_to_position:
                        discrepancies.append(
                            {
                                "code": "UNAPPLIED_CORPORATE_ACTION",
                                "severity": "CRITICAL",
                                "entity_type": "corporate_action",
                                "entity_id": str(ca.id),
                                "detail": (
                                    f"{ca.action_type} corporate action on "
                                    f"{ca.ex_date.isoformat()} for {inst.symbol} has "
                                    "applied_to_position=False."
                                ),
                            }
                        )
                        continue

                    if ca.action_type == "SPLIT":
                        expected_post = compute_split_quantity(
                            sim_qty,
                            ca.ratio,
                            lot_size=inst.lot_size,
                            rounding_mode=ca.rounding_mode,
                        )
                        if (
                            ca.pre_action_quantity != sim_qty
                            or ca.post_action_quantity != expected_post
                        ):
                            discrepancies.append(
                                {
                                    "code": "INCORRECT_CORPORATE_ACTION_QUANTITY",
                                    "severity": "CRITICAL",
                                    "entity_type": "corporate_action",
                                    "entity_id": str(ca.id),
                                    "detail": (
                                        f"Split {ca.id} recorded {ca.pre_action_quantity}->"
                                        f"{ca.post_action_quantity}, expected "
                                        f"{sim_qty}->{expected_post}."
                                    ),
                                    "expected": format_decimal(expected_post),
                                    "actual": format_decimal(ca.post_action_quantity),
                                }
                            )
                        sim_qty = expected_post
                        sim_avg_price = (
                            round_money(sim_cost_basis / sim_qty) if sim_qty > ZERO else ZERO
                        )
                    elif ca.action_type == "DIVIDEND":
                        expected_cash = round_money(sim_qty * ca.ratio)
                        if ca.applied_cash_amount != expected_cash:
                            discrepancies.append(
                                {
                                    "code": "INCORRECT_CORPORATE_ACTION_CASH",
                                    "severity": "CRITICAL",
                                    "entity_type": "corporate_action",
                                    "entity_id": str(ca.id),
                                    "detail": (
                                        f"Dividend {ca.id} applied_cash_amount="
                                        f"{ca.applied_cash_amount}, expected {expected_cash}."
                                    ),
                                    "expected": format_decimal(expected_cash),
                                    "actual": format_decimal(ca.applied_cash_amount),
                                }
                            )
                        div_entries = div_entries_by_ref.get(str(ca.id), [])
                        if expected_cash > ZERO and not div_entries:
                            discrepancies.append(
                                {
                                    "code": "MISSING_DIVIDEND_LEDGER_POSTING",
                                    "severity": "CRITICAL",
                                    "entity_type": "corporate_action",
                                    "entity_id": str(ca.id),
                                    "detail": (
                                        f"Dividend {ca.id} ({expected_cash}) missing "
                                        "CORPORATE_ACTION_DIVIDEND journal entry."
                                    ),
                                }
                            )
                        elif len(div_entries) > 1:
                            discrepancies.append(
                                {
                                    "code": "DUPLICATE_DIVIDEND_LEDGER_POSTING",
                                    "severity": "CRITICAL",
                                    "entity_type": "corporate_action",
                                    "entity_id": str(ca.id),
                                    "detail": (
                                        f"Dividend {ca.id} has {len(div_entries)} duplicate "
                                        "journal entries."
                                    ),
                                }
                            )
                        elif len(div_entries) == 1:
                            div_income = Decimal(
                                session.execute(
                                    select(
                                        func.coalesce(func.sum(LedgerPostingModel.amount), 0)
                                    ).where(
                                        LedgerPostingModel.journal_entry_id == div_entries[0].id,
                                        LedgerPostingModel.account_code == "INCOME:DIVIDEND",
                                        LedgerPostingModel.side == "CREDIT",
                                    )
                                ).scalar_one()
                            )
                            if round_money(div_income) != expected_cash:
                                discrepancies.append(
                                    {
                                        "code": "INCORRECT_CORPORATE_ACTION_CASH",
                                        "severity": "CRITICAL",
                                        "entity_type": "corporate_action",
                                        "entity_id": str(ca.id),
                                        "detail": (
                                            f"Dividend ledger INCOME:DIVIDEND ({div_income}) != "
                                            f"expected ({expected_cash})."
                                        ),
                                    }
                                )
                    elif ca.action_type == "RIGHTS":
                        r_pol = (ca.rights_policy or "").upper()
                        expected_entitled = compute_split_quantity(
                            sim_qty,
                            ca.ratio,
                            lot_size=inst.lot_size,
                            rounding_mode=ca.rounding_mode,
                        )
                        sub_q = ca.subscribed_quantity or ZERO
                        r_entries = rights_entries_by_ref.get(str(ca.id), [])
                        if r_pol == "SUBSCRIBE":
                            sub_px = ca.subscription_price or ZERO
                            if ca.pre_action_quantity != sim_qty or sub_q < ZERO or sub_px <= ZERO:
                                discrepancies.append(
                                    {
                                        "code": "INCORRECT_RIGHTS_SUBSCRIPTION",
                                        "severity": "CRITICAL",
                                        "entity_type": "corporate_action",
                                        "entity_id": str(ca.id),
                                        "detail": (
                                            f"Rights SUBSCRIBE {ca.id} has invalid qty/price."
                                        ),
                                    }
                                )
                            expected_sub_cost = round_money(sub_q * sub_px)
                            expected_post = round_money(sim_qty + sub_q)
                            if ca.post_action_quantity != expected_post:
                                discrepancies.append(
                                    {
                                        "code": "INCORRECT_CORPORATE_ACTION_QUANTITY",
                                        "severity": "CRITICAL",
                                        "entity_type": "corporate_action",
                                        "entity_id": str(ca.id),
                                        "detail": (
                                            f"Rights subscribe {ca.id} post_qty="
                                            f"{ca.post_action_quantity} != "
                                            f"expected {expected_post}."
                                        ),
                                    }
                                )
                            if expected_sub_cost > ZERO and len(r_entries) != 1:
                                discrepancies.append(
                                    {
                                        "code": "MISSING_OR_DUPLICATE_RIGHTS_LEDGER",
                                        "severity": "CRITICAL",
                                        "entity_type": "corporate_action",
                                        "entity_id": str(ca.id),
                                        "detail": (
                                            f"Rights subscribe {ca.id} has {len(r_entries)} "
                                            "journal entries (expected 1)."
                                        ),
                                    }
                                )
                            sim_qty = expected_post
                            sim_cost_basis = round_money(sim_cost_basis + expected_sub_cost)
                            sim_avg_price = (
                                round_money(sim_cost_basis / sim_qty) if sim_qty > ZERO else ZERO
                            )
                        elif r_pol == "SELL_ENTITLEMENT":
                            sale_px = ca.entitlement_sale_price or ZERO
                            expected_proceeds = (
                                round_money(expected_entitled * sale_px)
                                if expected_entitled > ZERO and sale_px > ZERO
                                else ZERO
                            )
                            if (
                                ca.post_action_quantity != sim_qty
                                or ca.applied_cash_amount != expected_proceeds
                                or sale_px <= ZERO
                            ):
                                discrepancies.append(
                                    {
                                        "code": "INCORRECT_RIGHTS_SALE_CASH",
                                        "severity": "CRITICAL",
                                        "entity_type": "corporate_action",
                                        "entity_id": str(ca.id),
                                        "detail": (
                                            f"Rights SELL_ENTITLEMENT {ca.id} proceeds="
                                            f"{ca.applied_cash_amount} != {expected_proceeds}."
                                        ),
                                    }
                                )
                            if expected_proceeds > ZERO and len(r_entries) != 1:
                                discrepancies.append(
                                    {
                                        "code": "MISSING_OR_DUPLICATE_RIGHTS_LEDGER",
                                        "severity": "CRITICAL",
                                        "entity_type": "corporate_action",
                                        "entity_id": str(ca.id),
                                        "detail": (
                                            f"Rights sale {ca.id} has {len(r_entries)} journal "
                                            "entries (expected 1)."
                                        ),
                                    }
                                )
                        elif r_pol in {"EXPIRE", "IGNORE"}:
                            if (
                                ca.post_action_quantity != sim_qty
                                or ca.applied_cash_amount != ZERO
                                or sub_q != ZERO
                                or r_entries
                            ):
                                discrepancies.append(
                                    {
                                        "code": "INVALID_IGNORED_RIGHTS_EFFECT",
                                        "severity": "CRITICAL",
                                        "entity_type": "corporate_action",
                                        "entity_id": str(ca.id),
                                        "detail": (
                                            f"Ignored/expired rights {ca.id} mutated cash or qty."
                                        ),
                                    }
                                )
                        else:
                            discrepancies.append(
                                {
                                    "code": "UNSUPPORTED_RIGHTS_POLICY",
                                    "severity": "CRITICAL",
                                    "entity_type": "corporate_action",
                                    "entity_id": str(ca.id),
                                    "detail": (
                                        f"Rights {ca.id} invalid rights_policy="
                                        f"{ca.rights_policy!r}."
                                    ),
                                }
                            )

            pos = pos_pair[0] if pos_pair is not None else None
            if pos is None:
                if sim_qty != ZERO:
                    discrepancies.append(
                        {
                            "code": "MISSING_POSITION_RECORD",
                            "severity": "CRITICAL",
                            "entity_type": "portfolio_account",
                            "entity_id": str(account.id),
                            "detail": (
                                f"Instrument {inst.symbol} has expected quantity {sim_qty} "
                                "but no PositionModel row."
                            ),
                        }
                    )
                continue

            if pos.quantity != sim_qty:
                discrepancies.append(
                    {
                        "code": "POSITION_FILL_QTY_MISMATCH",
                        "severity": "CRITICAL",
                        "entity_type": "position",
                        "entity_id": str(pos.id),
                        "detail": (
                            f"Position {inst.symbol} quantity ({pos.quantity}) != "
                            f"corporate-action-adjusted fill quantity ({sim_qty})."
                        ),
                        "expected": format_decimal(sim_qty),
                        "actual": format_decimal(pos.quantity),
                    }
                )

            inv_code = f"ASSET:INVENTORY:{inst.exchange}:{inst.symbol}"
            debits = Decimal(
                session.execute(
                    select(func.coalesce(func.sum(LedgerPostingModel.amount), 0))
                    .join(
                        JournalEntryModel,
                        LedgerPostingModel.journal_entry_id == JournalEntryModel.id,
                    )
                    .where(
                        JournalEntryModel.account_id == account.id,
                        LedgerPostingModel.account_code == inv_code,
                        LedgerPostingModel.side == "DEBIT",
                    )
                ).scalar_one()
            )
            credits = Decimal(
                session.execute(
                    select(func.coalesce(func.sum(LedgerPostingModel.amount), 0))
                    .join(
                        JournalEntryModel,
                        LedgerPostingModel.journal_entry_id == JournalEntryModel.id,
                    )
                    .where(
                        JournalEntryModel.account_id == account.id,
                        LedgerPostingModel.account_code == inv_code,
                        LedgerPostingModel.side == "CREDIT",
                    )
                ).scalar_one()
            )
            ledger_inv_cost = round_money(debits - credits)
            book_cost = round_money(pos.quantity * pos.avg_entry_price)
            fill_cnt = fill_count_by_instrument.get(inst_id, 0) + len(inst_cas)
            tolerance = max(Decimal("0.01"), Decimal("0.01") * fill_cnt)
            if abs(ledger_inv_cost - book_cost) > tolerance:
                discrepancies.append(
                    {
                        "code": "POSITION_INVENTORY_LEDGER_MISMATCH",
                        "severity": "HIGH",
                        "entity_type": "position",
                        "entity_id": str(pos.id),
                        "detail": (
                            f"Position {inst.symbol} book cost ({book_cost}) deviates from "
                            f"ledger {inv_code} ({ledger_inv_cost})."
                        ),
                    }
                )

        sessions = list(
            session.execute(
                select(PaperTradingSessionModel).where(
                    PaperTradingSessionModel.account_id == account.id
                )
            )
            .scalars()
            .all()
        )
        for sess in sessions:
            bar_events = list(
                session.execute(
                    select(PaperSessionEventModel).where(
                        PaperSessionEventModel.paper_session_id == sess.id,
                        PaperSessionEventModel.event_type == "BAR_PROCESSED",
                    )
                )
                .scalars()
                .all()
            )
            seen_bars: set[int] = set()
            for evt in bar_events:
                if evt.bar_id is not None:
                    if evt.bar_id in seen_bars:
                        discrepancies.append(
                            {
                                "code": "DUPLICATE_SESSION_BAR_EVENT",
                                "severity": "CRITICAL",
                                "entity_type": "paper_session",
                                "entity_id": str(sess.id),
                                "detail": f"Duplicate BAR_PROCESSED event for bar {evt.bar_id}.",
                            }
                        )
                    seen_bars.add(evt.bar_id)

        return (
            account,
            ledger_total_cash,
            len(orders),
            len(fills),
            len(positions),
            len(sessions),
            discrepancies,
        )

    def reconcile_account(
        self,
        session: Session,
        *,
        account_id: uuid.UUID,
        as_of_utc: datetime | None = None,
        persist: bool = True,
        request_id: str = "system",
    ) -> ReconciliationReport:
        """Audit double-entry ledger, cash reserves, orders, fills, positions, and sessions."""
        now_utc = _ensure_utc(as_of_utc) if as_of_utc is not None else datetime.now(UTC)
        (
            account,
            ledger_cash,
            orders_cnt,
            fills_cnt,
            pos_cnt,
            sess_cnt,
            discrepancies,
        ) = self._inspect_account(session, account_id=account_id, now_utc=now_utc)

        status = "BALANCED" if not discrepancies else "DISCREPANCIES_FOUND"
        run_id = uuid.uuid4()
        if persist:
            run_row = ExecutionReconciliationRunModel(
                id=run_id,
                account_id=account.id,
                request_id=request_id,
                status=status,
                orders_inspected=orders_cnt,
                fills_inspected=fills_cnt,
                positions_inspected=pos_cnt,
                sessions_inspected=sess_cnt,
                ledger_balance=ledger_cash,
                cash_balance=account.cash_balance,
                reserved_cash=account.reserved_cash,
                discrepancy_count=len(discrepancies),
                discrepancies_json=discrepancies,
                actions_taken_json=[],
                occurred_at=now_utc,
            )
            session.add(run_row)
            self._audit.record(
                session,
                request_id=request_id,
                event_type="RECONCILIATION_COMPLETED",
                entity_type="portfolio_account",
                entity_id=str(account.id),
                actor="reconciliation_service",
                payload={
                    "run_id": str(run_id),
                    "status": status,
                    "discrepancies": len(discrepancies),
                },
                occurred_at=now_utc,
            )
            session.flush()

        return ReconciliationReport(
            id=run_id,
            account_id=account.id,
            status=status,
            orders_inspected=orders_cnt,
            fills_inspected=fills_cnt,
            positions_inspected=pos_cnt,
            sessions_inspected=sess_cnt,
            ledger_balance=ledger_cash,
            cash_balance=account.cash_balance,
            reserved_cash=account.reserved_cash,
            discrepancy_count=len(discrepancies),
            discrepancies=discrepancies,
            actions_taken=[],
            occurred_at=now_utc,
        )

    def recover_interrupted_state(
        self,
        session: Session,
        *,
        account_id: uuid.UUID,
        as_of_utc: datetime | None = None,
        request_id: str = "system",
    ) -> ReconciliationReport:
        """Safely recover interrupted intermediate orders and overdue DAY orders after restart."""
        now_utc = _ensure_utc(as_of_utc) if as_of_utc is not None else datetime.now(UTC)
        account = self._oms._lock_account(session, account_id)

        orders_stmt = (
            select(OrderModel)
            .where(OrderModel.account_id == account.id)
            .order_by(OrderModel.created_at.asc(), OrderModel.id.asc())
        )
        if session.get_bind().dialect.name == "postgresql":
            orders_stmt = orders_stmt.with_for_update()
        orders = list(session.execute(orders_stmt).scalars().all())
        actions_taken: list[dict[str, object]] = []
        terminal_vals = {s.value for s in TERMINAL_ORDER_STATUSES}

        for ord_row in orders:
            # 1. Fail orders interrupted before risk completion
            if ord_row.status in {
                OrderStatus.CREATED.value,
                OrderStatus.VALIDATED.value,
                OrderStatus.PENDING_RISK.value,
            }:
                if ord_row.reserved_cash_amount > ZERO:
                    released = self._portfolio.release_reserved_cash(
                        session,
                        ord_row.account_id,
                        ord_row.id,
                        ord_row.reserved_cash_amount,
                        reason="Recovery released reserve for pre-risk interrupted order.",
                    )
                    ord_row.reserved_cash_amount = round_money(
                        ord_row.reserved_cash_amount - released
                    )
                prev = ord_row.status
                OrderStateMachine.transition(
                    session,
                    ord_row,
                    OrderStatus.FAILED,
                    reason="Recovered interrupted order prior to risk completion.",
                    occurred_at=now_utc,
                )
                actions_taken.append(
                    {
                        "action": "FAILED_INTERRUPTED_PRE_RISK_ORDER",
                        "order_id": str(ord_row.id),
                        "from_status": prev,
                        "to_status": ord_row.status,
                    }
                )
                continue

            # 2. Recover orders interrupted between risk approval / submission and ack
            if ord_row.status in {OrderStatus.APPROVED.value, OrderStatus.SUBMITTED.value}:
                prev = ord_row.status
                if ord_row.status == OrderStatus.APPROVED.value:
                    OrderStateMachine.transition(
                        session,
                        ord_row,
                        OrderStatus.SUBMITTED,
                        reason="Recovery completing dispatch to paper execution adapter.",
                        occurred_at=now_utc,
                    )
                OrderStateMachine.transition(
                    session,
                    ord_row,
                    OrderStatus.ACKNOWLEDGED,
                    reason="Recovery re-established ACKNOWLEDGED resting state.",
                    occurred_at=now_utc,
                )
                actions_taken.append(
                    {
                        "action": "RECOVERED_TO_ACKNOWLEDGED",
                        "order_id": str(ord_row.id),
                        "from_status": prev,
                        "to_status": ord_row.status,
                    }
                )

            # 3. Complete interrupted CANCEL_REQUESTED transitions
            if ord_row.status == OrderStatus.CANCEL_REQUESTED.value:
                if ord_row.filled_quantity >= ord_row.quantity:
                    OrderStateMachine.transition(
                        session,
                        ord_row,
                        OrderStatus.FILLED,
                        reason="Recovery finalized FILLED status after completed fills.",
                        occurred_at=now_utc,
                    )
                    actions_taken.append(
                        {"action": "FINALIZED_FILLED_CANCEL_RACE", "order_id": str(ord_row.id)}
                    )
                else:
                    if ord_row.reserved_cash_amount > ZERO:
                        released = self._portfolio.release_reserved_cash(
                            session,
                            ord_row.account_id,
                            ord_row.id,
                            ord_row.reserved_cash_amount,
                            reason="Recovery released reserve for interrupted cancellation.",
                        )
                        ord_row.reserved_cash_amount = round_money(
                            ord_row.reserved_cash_amount - released
                        )
                    OrderStateMachine.transition(
                        session,
                        ord_row,
                        OrderStatus.CANCELLED,
                        reason="Recovery completed pending CANCEL_REQUESTED transition.",
                        occurred_at=now_utc,
                    )
                    actions_taken.append(
                        {"action": "COMPLETED_PENDING_CANCEL", "order_id": str(ord_row.id)}
                    )
                continue

            # 4. Expire overdue active DAY orders using inclusive boundary (>= expires_at_utc)
            if (
                ord_row.status not in terminal_vals
                and ord_row.time_in_force == TimeInForce.DAY.value
                and is_order_expired_at(ord_row.expires_at_utc, now_utc)
            ):
                self._oms.expire_order(
                    session,
                    order_id=ord_row.id,
                    reason="Recovery expired overdue DAY order after session close.",
                    request_id=request_id,
                    expired_at=now_utc,
                    allow_governed_caller=True,
                )
                actions_taken.append(
                    {"action": "EXPIRED_OVERDUE_DAY_ORDER", "order_id": str(ord_row.id)}
                )
                continue

            # 5. Release leaked reserves on already-terminal orders via double-entry journal
            if ord_row.status in terminal_vals and ord_row.reserved_cash_amount > ZERO:
                released = self._portfolio.release_reserved_cash(
                    session,
                    ord_row.account_id,
                    ord_row.id,
                    ord_row.reserved_cash_amount,
                    reason=f"Recovery released leaked reserve on terminal {ord_row.status} order.",
                )
                ord_row.reserved_cash_amount = round_money(ord_row.reserved_cash_amount - released)
                actions_taken.append(
                    {
                        "action": "RELEASED_TERMINAL_RESERVE",
                        "order_id": str(ord_row.id),
                        "amount": format_decimal(released),
                    }
                )

        session.flush()
        (
            account,
            ledger_cash,
            orders_cnt,
            fills_cnt,
            pos_cnt,
            sess_cnt,
            discrepancies,
        ) = self._inspect_account(session, account_id=account.id, now_utc=now_utc)

        if discrepancies:
            status = "DISCREPANCIES_FOUND"
        elif actions_taken:
            status = "RECOVERED"
        else:
            status = "BALANCED"

        run_id = uuid.uuid4()
        session.add(
            ExecutionReconciliationRunModel(
                id=run_id,
                account_id=account.id,
                request_id=request_id,
                status=status,
                orders_inspected=orders_cnt,
                fills_inspected=fills_cnt,
                positions_inspected=pos_cnt,
                sessions_inspected=sess_cnt,
                ledger_balance=ledger_cash,
                cash_balance=account.cash_balance,
                reserved_cash=account.reserved_cash,
                discrepancy_count=len(discrepancies),
                discrepancies_json=discrepancies,
                actions_taken_json=actions_taken,
                occurred_at=now_utc,
            )
        )
        self._audit.record(
            session,
            request_id=request_id,
            event_type="EXECUTION_RECOVERY_COMPLETED",
            entity_type="portfolio_account",
            entity_id=str(account.id),
            actor="reconciliation_service",
            payload={
                "run_id": str(run_id),
                "status": status,
                "actions_count": len(actions_taken),
                "discrepancy_count": len(discrepancies),
            },
            occurred_at=now_utc,
        )
        session.flush()
        return ReconciliationReport(
            id=run_id,
            account_id=account.id,
            status=status,
            orders_inspected=orders_cnt,
            fills_inspected=fills_cnt,
            positions_inspected=pos_cnt,
            sessions_inspected=sess_cnt,
            ledger_balance=ledger_cash,
            cash_balance=account.cash_balance,
            reserved_cash=account.reserved_cash,
            discrepancy_count=len(discrepancies),
            discrepancies=discrepancies,
            actions_taken=actions_taken,
            occurred_at=now_utc,
        )

    def list_runs(
        self,
        session: Session,
        *,
        account_id: uuid.UUID | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[ExecutionReconciliationRunModel]:
        stmt = select(ExecutionReconciliationRunModel)
        if account_id is not None:
            stmt = stmt.where(ExecutionReconciliationRunModel.account_id == account_id)
        stmt = (
            stmt.order_by(ExecutionReconciliationRunModel.occurred_at.desc())
            .limit(limit)
            .offset(offset)
        )
        return list(session.execute(stmt).scalars().all())
