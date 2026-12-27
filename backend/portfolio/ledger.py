"""Genuine double-entry portfolio accounting, cash reservation, and P&L ledger."""

from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal
import uuid

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.core.domain import (
    AccountCategory,
    EntrySide,
    ExecutionEnvironment,
    FeeBreakdown,
    JournalEntry,
    LedgerPostingLine,
    OrderSide,
    validate_rights_entitlement_policy,
)
from backend.core.exceptions import ConflictError, DomainValidationError, ResourceNotFoundError
from backend.core.money import (
    ZERO,
    assert_positive,
    assert_same_currency,
    quantize_to_step,
    round_money,
)
from backend.market_data.calendars import validate_timezone_name
from backend.market_data.ingestion import MarketDataIngestionService
from backend.storage.models.instruments import InstrumentModel
from backend.storage.models.portfolio import (
    JournalEntryModel,
    LedgerPostingModel,
    PortfolioAccountModel,
    PortfolioCorporateActionModel,
    PositionModel,
)

VALID_CA_ROUNDING_MODES: frozenset[str] = frozenset({"ROUND_DOWN", "ROUND_HALF_UP", "EXACT"})


def compute_split_quantity(
    pre_qty: Decimal,
    ratio: Decimal,
    *,
    lot_size: Decimal,
    rounding_mode: str = "ROUND_DOWN",
) -> Decimal:
    """Compute post-split share quantity cleanly using explicit Decimal rounding rules."""
    if pre_qty == ZERO:
        return ZERO
    raw = pre_qty * ratio
    mode = rounding_mode.strip().upper()
    if mode == "ROUND_DOWN":
        return quantize_to_step(raw, lot_size, rounding=ROUND_DOWN)
    if mode == "ROUND_HALF_UP":
        return quantize_to_step(raw, lot_size, rounding=ROUND_HALF_UP)
    if mode == "EXACT":
        return raw.quantize(Decimal("0.00000001"), rounding=ROUND_DOWN)
    raise DomainValidationError(
        f"Invalid corporate action rounding_mode '{rounding_mode}'; "
        f"expected one of {sorted(VALID_CA_ROUNDING_MODES)}."
    )


@dataclass(frozen=True, slots=True)
class PositionValuation:
    """Position state paired with optional mark-to-market valuation from real stored bars."""

    instrument_id: uuid.UUID
    symbol: str
    exchange: str
    currency: str
    quantity: Decimal
    avg_entry_price: Decimal
    realized_pnl: Decimal
    latest_close: Decimal | None
    latest_bar_timestamp: datetime | None
    market_value: Decimal | None
    unrealized_pnl: Decimal | None


@dataclass(frozen=True, slots=True)
class AccountValuationSnapshot:
    """Complete account valuation snapshot without fabricated market prices."""

    account_id: uuid.UUID
    name: str
    environment: str
    base_currency: str
    reporting_timezone: str
    cash_balance: Decimal
    reserved_cash: Decimal
    available_cash: Decimal
    realized_pnl: Decimal
    unrealized_pnl: Decimal | None
    equity_value: Decimal | None
    positions: tuple[PositionValuation, ...]


@dataclass(frozen=True, slots=True)
class TrialBalanceReport:
    """Double-entry accounting reconciliation report for an account."""

    account_id: uuid.UUID
    currency: str
    total_debits: Decimal
    total_credits: Decimal
    ledger_available_cash: Decimal
    ledger_reserved_cash: Decimal
    account_cash_balance: Decimal
    account_reserved_cash: Decimal
    is_balanced: bool


class PortfolioAccountingService:
    """Double-entry cash, position inventory, and P&L service."""

    def __init__(self, ingestion_service: MarketDataIngestionService | None = None) -> None:
        self._ingestion = ingestion_service or MarketDataIngestionService()

    def _lock_account(self, session: Session, account_id: uuid.UUID) -> PortfolioAccountModel:
        stmt = select(PortfolioAccountModel).where(PortfolioAccountModel.id == account_id)
        if session.get_bind().dialect.name == "postgresql":
            stmt = stmt.with_for_update()
        account = session.execute(stmt).scalar_one_or_none()
        if account is None:
            raise ResourceNotFoundError(f"Portfolio account '{account_id}' not found.")
        return account

    def _get_or_create_position(
        self,
        session: Session,
        account_id: uuid.UUID,
        instrument_id: uuid.UUID,
    ) -> PositionModel:
        stmt = select(PositionModel).where(
            PositionModel.account_id == account_id,
            PositionModel.instrument_id == instrument_id,
        )
        if session.get_bind().dialect.name == "postgresql":
            stmt = stmt.with_for_update()
        pos = session.execute(stmt).scalar_one_or_none()
        if pos is None:
            pos = PositionModel(
                account_id=account_id,
                instrument_id=instrument_id,
                quantity=ZERO,
                avg_entry_price=ZERO,
                realized_pnl=ZERO,
            )
            session.add(pos)
            session.flush()
        return pos

    def _record_journal_entry(
        self,
        session: Session,
        account_id: uuid.UUID,
        entry: JournalEntry,
    ) -> JournalEntryModel:
        header = JournalEntryModel(
            account_id=account_id,
            reference_type=entry.reference_type,
            reference_id=entry.reference_id,
            currency=entry.currency,
            memo=entry.memo,
            occurred_at=entry.occurred_at.astimezone(UTC),
        )
        session.add(header)
        session.flush()

        for line in entry.lines:
            session.add(
                LedgerPostingModel(
                    journal_entry_id=header.id,
                    account_id=account_id,
                    account_code=line.account_code,
                    account_category=line.account_category.value,
                    side=line.side.value,
                    currency=line.currency,
                    amount=line.amount,
                    description=line.description,
                )
            )
        session.flush()
        return header

    def create_account(
        self,
        session: Session,
        *,
        name: str,
        base_currency: str,
        initial_cash: Decimal,
        reporting_timezone: str = "UTC",
        environment: ExecutionEnvironment = ExecutionEnvironment.PAPER,
        created_at: datetime | None = None,
    ) -> PortfolioAccountModel:
        """Create a paper trading account and post balanced initial capital journal entry."""
        if environment == ExecutionEnvironment.LIVE:
            raise DomainValidationError("LIVE portfolio accounts are forbidden in Phase 1.")
        clean_name = name.strip()
        clean_currency = base_currency.strip().upper()
        clean_tz = reporting_timezone.strip()
        validate_timezone_name(clean_tz)
        if not clean_name:
            raise DomainValidationError("Account name cannot be empty.")
        if len(clean_currency) != 3 or not clean_currency.isalpha():
            raise DomainValidationError("base_currency must be a 3-letter ISO-4217 code.")
        if initial_cash < ZERO:
            raise DomainValidationError("initial_cash cannot be negative.")

        existing = session.execute(
            select(PortfolioAccountModel).where(PortfolioAccountModel.name == clean_name)
        ).scalar_one_or_none()
        if existing is not None:
            raise ConflictError(f"Portfolio account '{clean_name}' already exists.")

        if created_at is None:
            now = datetime.now(UTC)
        elif created_at.tzinfo is None:
            now = created_at.replace(tzinfo=UTC)
        else:
            now = created_at.astimezone(UTC)
        account = PortfolioAccountModel(
            name=clean_name,
            environment=environment.value,
            base_currency=clean_currency,
            reporting_timezone=clean_tz,
            cash_balance=round_money(initial_cash),
            reserved_cash=ZERO,
            created_at=now,
            updated_at=now,
        )
        session.add(account)
        try:
            session.flush()
        except IntegrityError as exc:
            raise ConflictError(f"Portfolio account '{clean_name}' already exists.") from exc

        if initial_cash > ZERO:
            self._post_deposit(session, account, round_money(initial_cash), now, "Initial capital")
        return account

    def deposit_cash(
        self,
        session: Session,
        account_id: uuid.UUID,
        amount: Decimal,
        *,
        memo: str = "Cash deposit",
    ) -> PortfolioAccountModel:
        """Deposit cash into an account with a balanced ASSET:CASH / EQUITY:CAPITAL entry."""
        rounded = round_money(assert_positive(amount, "deposit amount"))
        account = self._lock_account(session, account_id)
        now = datetime.now(UTC)
        account.cash_balance = round_money(account.cash_balance + rounded)
        account.updated_at = now
        self._post_deposit(session, account, rounded, now, memo)
        return account

    def _post_deposit(
        self,
        session: Session,
        account: PortfolioAccountModel,
        amount: Decimal,
        occurred_at: datetime,
        memo: str,
    ) -> None:
        entry = JournalEntry(
            reference_type="DEPOSIT",
            reference_id=str(uuid.uuid4()),
            currency=account.base_currency,
            occurred_at=occurred_at,
            memo=memo,
            lines=(
                LedgerPostingLine(
                    account_code="ASSET:CASH",
                    account_category=AccountCategory.ASSET,
                    side=EntrySide.DEBIT,
                    currency=account.base_currency,
                    amount=amount,
                    description=memo,
                ),
                LedgerPostingLine(
                    account_code="EQUITY:CAPITAL",
                    account_category=AccountCategory.EQUITY,
                    side=EntrySide.CREDIT,
                    currency=account.base_currency,
                    amount=amount,
                    description=memo,
                ),
            ),
        )
        self._record_journal_entry(session, account.id, entry)

    def reserve_cash(
        self,
        session: Session,
        account_id: uuid.UUID,
        order_id: uuid.UUID,
        amount: Decimal,
    ) -> Decimal:
        """Lock available cash into ASSET:RESERVED_CASH for an approved BUY order."""
        rounded = round_money(assert_positive(amount, "reserve amount"))
        account = self._lock_account(session, account_id)
        available = round_money(account.cash_balance - account.reserved_cash)
        if available < rounded:
            raise DomainValidationError(
                f"Insufficient available cash: available={available}, required={rounded}.",
                code="INSUFFICIENT_FUNDS",
            )

        now = datetime.now(UTC)
        account.reserved_cash = round_money(account.reserved_cash + rounded)
        account.updated_at = now

        entry = JournalEntry(
            reference_type="ORDER_RESERVE",
            reference_id=str(order_id),
            currency=account.base_currency,
            occurred_at=now,
            memo="Reserve buying power for BUY order",
            lines=(
                LedgerPostingLine(
                    account_code="ASSET:RESERVED_CASH",
                    account_category=AccountCategory.ASSET,
                    side=EntrySide.DEBIT,
                    currency=account.base_currency,
                    amount=rounded,
                    description=f"Reserve for order {order_id}",
                ),
                LedgerPostingLine(
                    account_code="ASSET:CASH",
                    account_category=AccountCategory.ASSET,
                    side=EntrySide.CREDIT,
                    currency=account.base_currency,
                    amount=rounded,
                    description=f"Reserve for order {order_id}",
                ),
            ),
        )
        self._record_journal_entry(session, account.id, entry)
        return rounded

    def release_reserved_cash(
        self,
        session: Session,
        account_id: uuid.UUID,
        order_id: uuid.UUID,
        amount: Decimal,
        *,
        reason: str = "Release unused cash reservation",
    ) -> Decimal:
        """Return unused reserved cash back to available ASSET:CASH."""
        rounded = round_money(amount)
        if rounded <= ZERO:
            return ZERO
        account = self._lock_account(session, account_id)
        release_amt = min(rounded, account.reserved_cash)
        if release_amt <= ZERO:
            return ZERO

        now = datetime.now(UTC)
        account.reserved_cash = round_money(account.reserved_cash - release_amt)
        account.updated_at = now

        entry = JournalEntry(
            reference_type="ORDER_RELEASE",
            reference_id=str(order_id),
            currency=account.base_currency,
            occurred_at=now,
            memo=reason,
            lines=(
                LedgerPostingLine(
                    account_code="ASSET:CASH",
                    account_category=AccountCategory.ASSET,
                    side=EntrySide.DEBIT,
                    currency=account.base_currency,
                    amount=release_amt,
                    description=reason,
                ),
                LedgerPostingLine(
                    account_code="ASSET:RESERVED_CASH",
                    account_category=AccountCategory.ASSET,
                    side=EntrySide.CREDIT,
                    currency=account.base_currency,
                    amount=release_amt,
                    description=reason,
                ),
            ),
        )
        self._record_journal_entry(session, account.id, entry)
        return release_amt

    def apply_fill_settlement(
        self,
        session: Session,
        *,
        account_id: uuid.UUID,
        instrument: InstrumentModel,
        order_id: uuid.UUID,
        fill_id: uuid.UUID,
        side: OrderSide,
        fill_quantity: Decimal,
        fill_price: Decimal,
        fees: FeeBreakdown,
        order_reserved_remaining: Decimal,
        occurred_at: datetime,
    ) -> tuple[Decimal, Decimal]:
        """Settle a fill using balanced double-entry postings.

        Returns (net_cash_delta, reserved_consumed).
        """
        account = self._lock_account(session, account_id)
        assert_same_currency(account.base_currency, instrument.currency, context="fill settlement")
        position = self._get_or_create_position(session, account_id, instrument.id)

        qty = assert_positive(fill_quantity, "fill_quantity")
        price = assert_positive(fill_price, "fill_price")
        gross_notional = round_money(qty * price)
        total_fees = round_money(fees.total_fees_and_taxes)
        inventory_code = f"ASSET:INVENTORY:{instrument.exchange}:{instrument.symbol}"

        lines: list[LedgerPostingLine] = []
        if side == OrderSide.BUY:
            total_outflow = round_money(gross_notional + total_fees)
            reserved_consumed = min(round_money(order_reserved_remaining), total_outflow)
            reserved_consumed = min(reserved_consumed, account.reserved_cash)
            cash_shortfall = round_money(total_outflow - reserved_consumed)

            available_unreserved = round_money(account.cash_balance - account.reserved_cash)
            if cash_shortfall > available_unreserved:
                raise DomainValidationError(
                    "Insufficient cash to settle BUY fill including fees and slippage.",
                    code="INSUFFICIENT_FUNDS",
                )

            lines.append(
                LedgerPostingLine(
                    account_code=inventory_code,
                    account_category=AccountCategory.ASSET,
                    side=EntrySide.DEBIT,
                    currency=account.base_currency,
                    amount=gross_notional,
                    description=f"BUY {qty} {instrument.symbol} @ {price}",
                )
            )
            self._append_fee_debits(lines, account.base_currency, fees)
            if reserved_consumed > ZERO:
                lines.append(
                    LedgerPostingLine(
                        account_code="ASSET:RESERVED_CASH",
                        account_category=AccountCategory.ASSET,
                        side=EntrySide.CREDIT,
                        currency=account.base_currency,
                        amount=reserved_consumed,
                        description=f"Consume reservation for fill {fill_id}",
                    )
                )
            if cash_shortfall > ZERO:
                lines.append(
                    LedgerPostingLine(
                        account_code="ASSET:CASH",
                        account_category=AccountCategory.ASSET,
                        side=EntrySide.CREDIT,
                        currency=account.base_currency,
                        amount=cash_shortfall,
                        description=f"Settle cash delta for fill {fill_id}",
                    )
                )

            old_qty = position.quantity
            new_qty = old_qty + qty
            old_cost = round_money(old_qty * position.avg_entry_price)
            position.avg_entry_price = round_money((old_cost + gross_notional) / new_qty)
            position.quantity = new_qty
            position.updated_at = occurred_at

            account.cash_balance = round_money(account.cash_balance - total_outflow)
            account.reserved_cash = round_money(account.reserved_cash - reserved_consumed)
            account.updated_at = occurred_at

            self._record_journal_entry(
                session,
                account.id,
                JournalEntry(
                    reference_type="FILL_BUY",
                    reference_id=str(fill_id),
                    currency=account.base_currency,
                    occurred_at=occurred_at,
                    memo=f"Settle BUY fill for order {order_id}",
                    lines=tuple(lines),
                ),
            )
            return (-total_outflow, reserved_consumed)

        # SELL settlement (long-only)
        if position.quantity < qty:
            raise DomainValidationError(
                f"Cannot sell {qty} {instrument.symbol}; held quantity is {position.quantity}."
            )

        basis_relieved = round_money(qty * position.avg_entry_price)
        gross_pnl = round_money(gross_notional - basis_relieved)
        net_proceeds = round_money(gross_notional - total_fees)
        if net_proceeds < ZERO:
            raise DomainValidationError(
                "Sell fill fees exceed gross proceeds; negative net cash settlement rejected."
            )

        if net_proceeds > ZERO:
            lines.append(
                LedgerPostingLine(
                    account_code="ASSET:CASH",
                    account_category=AccountCategory.ASSET,
                    side=EntrySide.DEBIT,
                    currency=account.base_currency,
                    amount=net_proceeds,
                    description=f"SELL {qty} {instrument.symbol} @ {price}",
                )
            )
        self._append_fee_debits(lines, account.base_currency, fees)
        if basis_relieved > ZERO:
            lines.append(
                LedgerPostingLine(
                    account_code=inventory_code,
                    account_category=AccountCategory.ASSET,
                    side=EntrySide.CREDIT,
                    currency=account.base_currency,
                    amount=basis_relieved,
                    description=f"Relieve cost basis for {qty} {instrument.symbol}",
                )
            )
        if gross_pnl > ZERO:
            lines.append(
                LedgerPostingLine(
                    account_code="INCOME:REALIZED_PNL",
                    account_category=AccountCategory.INCOME,
                    side=EntrySide.CREDIT,
                    currency=account.base_currency,
                    amount=gross_pnl,
                    description=f"Realized gross gain on {instrument.symbol}",
                )
            )
        elif gross_pnl < ZERO:
            lines.append(
                LedgerPostingLine(
                    account_code="EXPENSE:REALIZED_LOSS",
                    account_category=AccountCategory.EXPENSE,
                    side=EntrySide.DEBIT,
                    currency=account.base_currency,
                    amount=abs(gross_pnl),
                    description=f"Realized gross loss on {instrument.symbol}",
                )
            )

        position.quantity = position.quantity - qty
        if position.quantity == ZERO:
            position.avg_entry_price = ZERO
        position.realized_pnl = round_money(position.realized_pnl + (gross_pnl - total_fees))
        position.updated_at = occurred_at

        account.cash_balance = round_money(account.cash_balance + net_proceeds)
        account.updated_at = occurred_at

        self._record_journal_entry(
            session,
            account.id,
            JournalEntry(
                reference_type="FILL_SELL",
                reference_id=str(fill_id),
                currency=account.base_currency,
                occurred_at=occurred_at,
                memo=f"Settle SELL fill for order {order_id}",
                lines=tuple(lines),
            ),
        )
        return (net_proceeds, ZERO)

    @staticmethod
    def _append_fee_debits(
        lines: list[LedgerPostingLine],
        currency: str,
        fees: FeeBreakdown,
    ) -> None:
        if fees.commission > ZERO:
            lines.append(
                LedgerPostingLine(
                    account_code="EXPENSE:COMMISSION",
                    account_category=AccountCategory.EXPENSE,
                    side=EntrySide.DEBIT,
                    currency=currency,
                    amount=fees.commission,
                    description=f"Commission ({fees.schedule_id})",
                )
            )
        if fees.tax_cost > ZERO:
            lines.append(
                LedgerPostingLine(
                    account_code="EXPENSE:TAX",
                    account_category=AccountCategory.EXPENSE,
                    side=EntrySide.DEBIT,
                    currency=currency,
                    amount=fees.tax_cost,
                    description=f"Statutory tax estimate ({fees.schedule_id})",
                )
            )
        other_exchange = round_money(fees.exchange_fee + fees.other_charges)
        if other_exchange > ZERO:
            lines.append(
                LedgerPostingLine(
                    account_code="EXPENSE:EXCHANGE_FEE",
                    account_category=AccountCategory.EXPENSE,
                    side=EntrySide.DEBIT,
                    currency=currency,
                    amount=other_exchange,
                    description=f"Exchange/regulatory charges ({fees.schedule_id})",
                )
            )

    def get_account_snapshot(
        self,
        session: Session,
        account_id: uuid.UUID,
    ) -> AccountValuationSnapshot:
        """Compute account snapshot using only persisted bars (never fake prices)."""
        account = session.get(PortfolioAccountModel, account_id)
        if account is None:
            raise ResourceNotFoundError(f"Portfolio account '{account_id}' not found.")

        rows = session.execute(
            select(PositionModel, InstrumentModel)
            .join(InstrumentModel, PositionModel.instrument_id == InstrumentModel.id)
            .where(PositionModel.account_id == account_id)
            .order_by(InstrumentModel.exchange, InstrumentModel.symbol)
        ).all()

        valuations: list[PositionValuation] = []
        total_realized = ZERO
        total_unrealized: Decimal | None = ZERO
        total_market_value: Decimal | None = ZERO

        for pos, inst in rows:
            total_realized = round_money(total_realized + pos.realized_pnl)
            if pos.quantity == ZERO:
                valuations.append(
                    PositionValuation(
                        instrument_id=inst.id,
                        symbol=inst.symbol,
                        exchange=inst.exchange,
                        currency=inst.currency,
                        quantity=ZERO,
                        avg_entry_price=ZERO,
                        realized_pnl=pos.realized_pnl,
                        latest_close=None,
                        latest_bar_timestamp=None,
                        market_value=ZERO,
                        unrealized_pnl=ZERO,
                    )
                )
                continue

            latest_bar = self._ingestion.get_latest_execution_bar(session, inst.id)
            if inst.currency.upper() != account.base_currency.upper() or latest_bar is None:
                total_unrealized = None
                total_market_value = None
                valuations.append(
                    PositionValuation(
                        instrument_id=inst.id,
                        symbol=inst.symbol,
                        exchange=inst.exchange,
                        currency=inst.currency,
                        quantity=pos.quantity,
                        avg_entry_price=pos.avg_entry_price,
                        realized_pnl=pos.realized_pnl,
                        latest_close=latest_bar.close if latest_bar is not None else None,
                        latest_bar_timestamp=(
                            latest_bar.bar_timestamp if latest_bar is not None else None
                        ),
                        market_value=None,
                        unrealized_pnl=None,
                    )
                )
            else:
                mkt_val = round_money(pos.quantity * latest_bar.close)
                cost_basis = round_money(pos.quantity * pos.avg_entry_price)
                unrealized = round_money(mkt_val - cost_basis)
                if total_unrealized is not None and total_market_value is not None:
                    total_unrealized = round_money(total_unrealized + unrealized)
                    total_market_value = round_money(total_market_value + mkt_val)
                valuations.append(
                    PositionValuation(
                        instrument_id=inst.id,
                        symbol=inst.symbol,
                        exchange=inst.exchange,
                        currency=inst.currency,
                        quantity=pos.quantity,
                        avg_entry_price=pos.avg_entry_price,
                        realized_pnl=pos.realized_pnl,
                        latest_close=latest_bar.close,
                        latest_bar_timestamp=latest_bar.bar_timestamp,
                        market_value=mkt_val,
                        unrealized_pnl=unrealized,
                    )
                )

        available_cash = round_money(account.cash_balance - account.reserved_cash)
        equity_value = (
            round_money(account.cash_balance + total_market_value)
            if total_market_value is not None
            else None
        )
        return AccountValuationSnapshot(
            account_id=account.id,
            name=account.name,
            environment=account.environment,
            base_currency=account.base_currency,
            reporting_timezone=account.reporting_timezone,
            cash_balance=account.cash_balance,
            reserved_cash=account.reserved_cash,
            available_cash=available_cash,
            realized_pnl=total_realized,
            unrealized_pnl=total_unrealized,
            equity_value=equity_value,
            positions=tuple(valuations),
        )

    def list_journal_entries(
        self,
        session: Session,
        account_id: uuid.UUID,
        *,
        limit: int = 100,
        offset: int = 0,
    ) -> list[tuple[JournalEntryModel, list[LedgerPostingModel]]]:
        """Return immutable double-entry journal headers and postings."""
        headers = list(
            session.execute(
                select(JournalEntryModel)
                .where(JournalEntryModel.account_id == account_id)
                .order_by(JournalEntryModel.occurred_at.desc(), JournalEntryModel.created_at.desc())
                .limit(limit)
                .offset(offset)
            )
            .scalars()
            .all()
        )
        if not headers:
            return []
        header_ids = [h.id for h in headers]
        postings = list(
            session.execute(
                select(LedgerPostingModel)
                .where(LedgerPostingModel.journal_entry_id.in_(header_ids))
                .order_by(LedgerPostingModel.id.asc())
            )
            .scalars()
            .all()
        )
        by_header: dict[uuid.UUID, list[LedgerPostingModel]] = {h.id: [] for h in headers}
        for p in postings:
            by_header[p.journal_entry_id].append(p)
        return [(h, by_header[h.id]) for h in headers]

    def verify_trial_balance(
        self,
        session: Session,
        account_id: uuid.UUID,
    ) -> TrialBalanceReport:
        """Verify debits == credits across all postings and reconcile cash balances."""
        account = session.get(PortfolioAccountModel, account_id)
        if account is None:
            raise ResourceNotFoundError(f"Portfolio account '{account_id}' not found.")

        postings = list(
            session.execute(
                select(LedgerPostingModel).where(LedgerPostingModel.account_id == account_id)
            )
            .scalars()
            .all()
        )
        total_debits = ZERO
        total_credits = ZERO
        avail_cash_net = ZERO
        reserved_cash_net = ZERO

        for p in postings:
            if p.side == EntrySide.DEBIT.value:
                total_debits += p.amount
                if p.account_code == "ASSET:CASH":
                    avail_cash_net += p.amount
                elif p.account_code == "ASSET:RESERVED_CASH":
                    reserved_cash_net += p.amount
            else:
                total_credits += p.amount
                if p.account_code == "ASSET:CASH":
                    avail_cash_net -= p.amount
                elif p.account_code == "ASSET:RESERVED_CASH":
                    reserved_cash_net -= p.amount

        total_debits = round_money(total_debits)
        total_credits = round_money(total_credits)
        avail_cash_net = round_money(avail_cash_net)
        reserved_cash_net = round_money(reserved_cash_net)

        expected_avail = round_money(account.cash_balance - account.reserved_cash)
        is_balanced = (
            total_debits == total_credits
            and avail_cash_net == expected_avail
            and reserved_cash_net == account.reserved_cash
        )
        return TrialBalanceReport(
            account_id=account.id,
            currency=account.base_currency,
            total_debits=total_debits,
            total_credits=total_credits,
            ledger_available_cash=avail_cash_net,
            ledger_reserved_cash=reserved_cash_net,
            account_cash_balance=account.cash_balance,
            account_reserved_cash=account.reserved_cash,
            is_balanced=is_balanced,
        )

    def calculate_daily_realized_pnl(
        self,
        session: Session,
        account_id: uuid.UUID,
        *,
        day_start_utc: datetime,
        day_end_utc: datetime,
    ) -> tuple[Decimal, bool]:
        """Compute net realized P&L from dated immutable INCOME/EXPENSE ledger postings."""
        start_utc = (
            day_start_utc.replace(tzinfo=UTC)
            if day_start_utc.tzinfo is None
            else day_start_utc.astimezone(UTC)
        )
        end_utc = (
            day_end_utc.replace(tzinfo=UTC)
            if day_end_utc.tzinfo is None
            else day_end_utc.astimezone(UTC)
        )

        rows = session.execute(
            select(
                LedgerPostingModel.account_category,
                LedgerPostingModel.side,
                LedgerPostingModel.amount,
            )
            .join(JournalEntryModel, LedgerPostingModel.journal_entry_id == JournalEntryModel.id)
            .where(
                JournalEntryModel.account_id == account_id,
                JournalEntryModel.occurred_at >= start_utc,
                JournalEntryModel.occurred_at < end_utc,
                LedgerPostingModel.account_category.in_(
                    [AccountCategory.INCOME.value, AccountCategory.EXPENSE.value]
                ),
            )
        ).all()

        if not rows:
            return ZERO, False

        net_pnl = ZERO
        for category, side, amount in rows:
            amt = Decimal(amount)
            if category == AccountCategory.INCOME.value:
                net_pnl += amt if side == EntrySide.CREDIT.value else -amt
            elif category == AccountCategory.EXPENSE.value:
                net_pnl -= amt if side == EntrySide.DEBIT.value else -amt

        return round_money(net_pnl), True

    def apply_corporate_action(
        self,
        session: Session,
        *,
        account_id: uuid.UUID,
        instrument_id: uuid.UUID,
        action_type: str,
        ex_date: date,
        ratio: Decimal,
        idempotency_key: str,
        effective_at: datetime | None = None,
        rounding_mode: str = "ROUND_DOWN",
        rights_policy: str | None = None,
        subscription_price: Decimal | None = None,
        entitlement_sale_price: Decimal | None = None,
        allow_partial_subscription: bool = False,
        source: str = "manual_user_entry",
        note: str = "",
        is_manual_override: bool = True,
    ) -> PortfolioCorporateActionModel:
        """Persist and apply a manual-provenance SPLIT, DIVIDEND, or RIGHTS action."""
        clean_key = idempotency_key.strip()
        if not clean_key or len(clean_key) > 128:
            raise DomainValidationError("idempotency_key must be 1 to 128 characters.")
        clean_type = action_type.strip().upper()
        req_r_pol, req_sale_px = validate_rights_entitlement_policy(
            rights_policy,
            sale_price=entitlement_sale_price,
            required=(clean_type == "RIGHTS"),
        )
        existing_idem = session.execute(
            select(PortfolioCorporateActionModel).where(
                PortfolioCorporateActionModel.idempotency_key == clean_key
            )
        ).scalar_one_or_none()
        if existing_idem is not None:
            if (
                existing_idem.account_id != account_id
                or existing_idem.instrument_id != instrument_id
                or existing_idem.action_type != clean_type
                or existing_idem.ex_date != ex_date
                or existing_idem.ratio != ratio
                or existing_idem.rights_policy != req_r_pol
                or existing_idem.subscription_price != subscription_price
                or existing_idem.entitlement_sale_price != req_sale_px
            ):
                raise ConflictError(
                    "Corporate action Idempotency-Key reused with different parameters.",
                    code="IDEMPOTENCY_CONFLICT",
                )
            return existing_idem

        if clean_type not in {"SPLIT", "DIVIDEND", "RIGHTS"}:
            raise DomainValidationError(f"Unsupported corporate action type '{action_type}'.")
        if ratio <= ZERO:
            raise DomainValidationError("Corporate action ratio/amount must be positive.")
        if clean_type != "RIGHTS" and (
            rights_policy is not None
            or subscription_price is not None
            or entitlement_sale_price is not None
        ):
            raise DomainValidationError(
                "rights_policy, subscription_price, and entitlement_sale_price are valid only for "
                "RIGHTS corporate actions."
            )
        if clean_type == "RIGHTS":
            if req_r_pol == "SUBSCRIBE" and (
                subscription_price is None or subscription_price <= ZERO
            ):
                raise DomainValidationError(
                    "RIGHTS action with rights_policy='SUBSCRIBE' requires subscription_price > 0."
                )
            if subscription_price is not None and subscription_price <= ZERO:
                raise DomainValidationError("subscription_price must be strictly positive.")
        clean_mode = rounding_mode.strip().upper()
        if clean_mode not in VALID_CA_ROUNDING_MODES:
            raise DomainValidationError(
                f"Invalid rounding_mode '{rounding_mode}'; "
                f"expected one of {sorted(VALID_CA_ROUNDING_MODES)}."
            )
        clean_source = source.strip()
        if not clean_source:
            raise DomainValidationError("Corporate action provenance 'source' cannot be empty.")
        if not is_manual_override:
            raise DomainValidationError(
                "Manual corporate actions cannot claim is_manual_override=False "
                "without an automated verified corporate-action feed."
            )

        dup = session.execute(
            select(PortfolioCorporateActionModel).where(
                PortfolioCorporateActionModel.account_id == account_id,
                PortfolioCorporateActionModel.instrument_id == instrument_id,
                PortfolioCorporateActionModel.action_type == clean_type,
                PortfolioCorporateActionModel.ex_date == ex_date,
            )
        ).scalar_one_or_none()
        if dup is not None:
            raise ConflictError(
                f"Duplicate {clean_type} corporate action on ex_date {ex_date.isoformat()} "
                f"for account {account_id}.",
                code="DUPLICATE_CORPORATE_ACTION",
            )

        account = self._lock_account(session, account_id)
        instrument = session.get(InstrumentModel, instrument_id)
        if instrument is None:
            raise ResourceNotFoundError(f"Instrument '{instrument_id}' not found.")
        assert_same_currency(account.base_currency, instrument.currency, context="corporate action")

        eff_utc = (
            effective_at.replace(tzinfo=UTC)
            if effective_at is not None and effective_at.tzinfo is None
            else (effective_at.astimezone(UTC) if effective_at is not None else datetime.now(UTC))
        )
        from backend.storage.models.orders_and_audit import OrderFillModel, OrderModel

        later_fill = session.execute(
            select(OrderFillModel.id)
            .join(OrderModel, OrderFillModel.order_id == OrderModel.id)
            .where(
                OrderModel.account_id == account.id,
                OrderModel.instrument_id == instrument.id,
                OrderFillModel.filled_at > eff_utc,
            )
            .limit(1)
        ).scalar_one_or_none()
        if later_fill is not None:
            raise ConflictError(
                "Corporate action effective_at cannot predate already-settled order fills.",
                code="OUT_OF_ORDER_CORPORATE_ACTION",
            )
        position = self._get_or_create_position(session, account.id, instrument.id)
        pre_qty = position.quantity
        post_qty = pre_qty
        applied_cash = ZERO
        cash_delta = ZERO
        entitled_qty: Decimal | None = None
        subscribed_qty: Decimal | None = None
        ca_id = uuid.uuid4()
        inventory_code = f"ASSET:INVENTORY:{instrument.exchange}:{instrument.symbol}"

        if clean_type == "SPLIT":
            post_qty = compute_split_quantity(
                pre_qty,
                ratio,
                lot_size=instrument.lot_size,
                rounding_mode=clean_mode,
            )
            if pre_qty > ZERO and post_qty <= ZERO:
                raise DomainValidationError(
                    f"Split ratio {ratio} with rounding_mode={clean_mode} and lot_size="
                    f"{instrument.lot_size} reduces position {pre_qty} to zero."
                )
            if pre_qty > ZERO:
                old_cost = round_money(pre_qty * position.avg_entry_price)
                position.quantity = post_qty
                position.avg_entry_price = round_money(old_cost / post_qty)
                position.updated_at = eff_utc
        elif clean_type == "RIGHTS":
            entitled_qty = compute_split_quantity(
                pre_qty,
                ratio,
                lot_size=instrument.lot_size,
                rounding_mode=clean_mode,
            )
            subscribed_qty = ZERO
            if req_r_pol == "SUBSCRIBE":
                if subscription_price is None or subscription_price <= ZERO:
                    raise DomainValidationError(
                        "RIGHTS SUBSCRIBE requires positive subscription_price."
                    )
                available_unreserved = round_money(account.cash_balance - account.reserved_cash)
                if allow_partial_subscription:
                    max_afford = (
                        quantize_to_step(
                            max(ZERO, available_unreserved) / subscription_price,
                            instrument.lot_size,
                            rounding=ROUND_DOWN,
                        )
                        if available_unreserved > ZERO
                        else ZERO
                    )
                    subscribed_qty = min(entitled_qty, max_afford)
                else:
                    full_cost = round_money(entitled_qty * subscription_price)
                    if full_cost > available_unreserved:
                        raise DomainValidationError(
                            f"Insufficient unreserved cash ({available_unreserved}) to subscribe "
                            f"{entitled_qty} rights shares @ {subscription_price} "
                            f"(cost={full_cost}).",
                            code="INSUFFICIENT_FUNDS",
                        )
                    subscribed_qty = entitled_qty
                if subscribed_qty > ZERO:
                    sub_cost = round_money(subscribed_qty * subscription_price)
                    cash_delta = -sub_cost
                    account.cash_balance = round_money(account.cash_balance - sub_cost)
                    account.updated_at = eff_utc
                    old_cost = round_money(pre_qty * position.avg_entry_price)
                    post_qty = round_money(pre_qty + subscribed_qty)
                    position.quantity = post_qty
                    position.avg_entry_price = round_money((old_cost + sub_cost) / post_qty)
                    position.updated_at = eff_utc
                    entry = JournalEntry(
                        reference_type="CORPORATE_ACTION_RIGHTS_SUB",
                        reference_id=str(ca_id),
                        currency=account.base_currency,
                        occurred_at=eff_utc,
                        memo=(
                            f"Rights subscription: {subscribed_qty} {instrument.symbol} "
                            f"@ {subscription_price}/sh (ex {ex_date.isoformat()})"
                        ),
                        lines=(
                            LedgerPostingLine(
                                account_code=inventory_code,
                                account_category=AccountCategory.ASSET,
                                side=EntrySide.DEBIT,
                                currency=account.base_currency,
                                amount=sub_cost,
                                description=(
                                    f"Rights subscribe cost basis {instrument.symbol} ex={ex_date}"
                                ),
                            ),
                            LedgerPostingLine(
                                account_code="ASSET:CASH",
                                account_category=AccountCategory.ASSET,
                                side=EntrySide.CREDIT,
                                currency=account.base_currency,
                                amount=sub_cost,
                                description=f"Rights subscribe {instrument.symbol} ex={ex_date}",
                            ),
                        ),
                    )
                    self._record_journal_entry(session, account.id, entry)
            elif req_r_pol == "SELL_ENTITLEMENT":
                if req_sale_px is None or req_sale_px <= ZERO:
                    raise DomainValidationError(
                        "RIGHTS SELL_ENTITLEMENT requires positive entitlement_sale_price."
                    )
                proceeds = round_money(entitled_qty * req_sale_px) if entitled_qty > ZERO else ZERO
                applied_cash = proceeds
                cash_delta = proceeds
                if proceeds > ZERO:
                    account.cash_balance = round_money(account.cash_balance + proceeds)
                    account.updated_at = eff_utc
                    position.realized_pnl = round_money(position.realized_pnl + proceeds)
                    position.updated_at = eff_utc
                    entry = JournalEntry(
                        reference_type="CORPORATE_ACTION_RIGHTS_SALE",
                        reference_id=str(ca_id),
                        currency=account.base_currency,
                        occurred_at=eff_utc,
                        memo=(
                            f"Rights entitlement sale: {entitled_qty} {instrument.symbol} REs "
                            f"@ {req_sale_px} (ex {ex_date.isoformat()})"
                        ),
                        lines=(
                            LedgerPostingLine(
                                account_code="ASSET:CASH",
                                account_category=AccountCategory.ASSET,
                                side=EntrySide.DEBIT,
                                currency=account.base_currency,
                                amount=proceeds,
                                description=(
                                    f"Rights entitlement proceeds {instrument.symbol} ex={ex_date}"
                                ),
                            ),
                            LedgerPostingLine(
                                account_code="INCOME:RIGHTS_SALE",
                                account_category=AccountCategory.INCOME,
                                side=EntrySide.CREDIT,
                                currency=account.base_currency,
                                amount=proceeds,
                                description=(
                                    f"Rights entitlement sale income {instrument.symbol} "
                                    f"ex={ex_date}"
                                ),
                            ),
                        ),
                    )
                    self._record_journal_entry(session, account.id, entry)
            # For EXPIRE / IGNORE: zero cash credit, zero share addition; row persisted cleanly.
        else:
            if pre_qty > ZERO:
                applied_cash = round_money(pre_qty * ratio)
                cash_delta = applied_cash
                if applied_cash > ZERO:
                    account.cash_balance = round_money(account.cash_balance + applied_cash)
                    account.updated_at = eff_utc
                    entry = JournalEntry(
                        reference_type="CORPORATE_ACTION_DIVIDEND",
                        reference_id=str(ca_id),
                        currency=account.base_currency,
                        occurred_at=eff_utc,
                        memo=(
                            f"Cash dividend on {pre_qty} {instrument.symbol} "
                            f"@ {ratio}/sh (ex {ex_date.isoformat()})"
                        ),
                        lines=(
                            LedgerPostingLine(
                                account_code="ASSET:CASH",
                                account_category=AccountCategory.ASSET,
                                side=EntrySide.DEBIT,
                                currency=account.base_currency,
                                amount=applied_cash,
                                description=f"Dividend cash {instrument.symbol} ex={ex_date}",
                            ),
                            LedgerPostingLine(
                                account_code="INCOME:DIVIDEND",
                                account_category=AccountCategory.INCOME,
                                side=EntrySide.CREDIT,
                                currency=account.base_currency,
                                amount=applied_cash,
                                description=f"Dividend income {instrument.symbol} ex={ex_date}",
                            ),
                        ),
                    )
                    self._record_journal_entry(session, account.id, entry)

        ca_row = PortfolioCorporateActionModel(
            id=ca_id,
            account_id=account.id,
            instrument_id=instrument.id,
            idempotency_key=clean_key,
            action_type=clean_type,
            ex_date=ex_date,
            effective_at=eff_utc,
            ratio=ratio,
            rounding_mode=clean_mode,
            pre_action_quantity=pre_qty,
            post_action_quantity=post_qty,
            applied_cash_amount=applied_cash,
            rights_policy=req_r_pol,
            subscription_price=subscription_price if clean_type == "RIGHTS" else None,
            entitlement_sale_price=req_sale_px if clean_type == "RIGHTS" else None,
            entitled_quantity=entitled_qty,
            subscribed_quantity=subscribed_qty,
            cash_delta_amount=cash_delta,
            applied_to_position=True,
            source=clean_source,
            note=note.strip(),
            is_manual_override=True,
            verification_status="UNVERIFIED_MANUAL",
            created_at=datetime.now(UTC),
        )
        session.add(ca_row)
        session.flush()
        return ca_row

    def list_corporate_actions(
        self,
        session: Session,
        *,
        account_id: uuid.UUID,
        instrument_id: uuid.UUID | None = None,
    ) -> list[PortfolioCorporateActionModel]:
        stmt = select(PortfolioCorporateActionModel).where(
            PortfolioCorporateActionModel.account_id == account_id
        )
        if instrument_id is not None:
            stmt = stmt.where(PortfolioCorporateActionModel.instrument_id == instrument_id)
        stmt = stmt.order_by(
            PortfolioCorporateActionModel.effective_at.asc(),
            PortfolioCorporateActionModel.ex_date.asc(),
        )
        return list(session.execute(stmt).scalars().all())
