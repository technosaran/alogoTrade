"""Auditable fail-closed pre-trade risk validator."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend.core.config import Settings
from backend.core.domain import (
    TERMINAL_ORDER_STATUSES,
    ExecutionEnvironment,
    FeeSchedule,
    OrderSide,
    OrderType,
    RiskDecision,
    ValidatedOrder,
)
from backend.core.exceptions import LiveTradingDisabledError
from backend.core.money import ZERO, is_exact_step_multiple, round_money
from backend.execution.fees import FeeScheduleService
from backend.market_data.calendars import MarketCalendarService, validate_timezone_name
from backend.market_data.ingestion import MarketDataIngestionService, validate_execution_bar
from backend.market_data.instruments import InstrumentService
from backend.monitoring.audit import AuditService
from backend.portfolio.ledger import PortfolioAccountingService
from backend.risk.policies import RiskPolicyService
from backend.storage.models.instruments import InstrumentModel
from backend.storage.models.market_data import OhlcvBarModel
from backend.storage.models.orders_and_audit import (
    OrderModel,
    RiskEvaluationModel,
)
from backend.storage.models.portfolio import PortfolioAccountModel, PositionModel


def _ensure_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


class PreTradeRiskValidator:
    """Fail-closed risk gate executed before every order enters the paper OMS."""

    def _evaluate_concentration(
        self,
        session: Session,
        *,
        order: OrderModel,
        account: PortfolioAccountModel,
        instrument: InstrumentModel,
        held_qty: Decimal,
        order_qty: Decimal,
        ref_price: Decimal,
        max_position_pct: Decimal,
        now_utc: datetime,
    ) -> tuple[bool, str]:
        terminal_values = [s.value for s in TERMINAL_ORDER_STATUSES]
        open_buy_qty = Decimal(
            session.execute(
                select(
                    func.coalesce(func.sum(OrderModel.quantity - OrderModel.filled_quantity), 0)
                ).where(
                    OrderModel.account_id == account.id,
                    OrderModel.instrument_id == instrument.id,
                    OrderModel.side == OrderSide.BUY.value,
                    OrderModel.id != order.id,
                    OrderModel.status.notin_(terminal_values),
                )
            ).scalar_one()
        )
        projected_value = round_money((held_qty + open_buy_qty + order_qty) * ref_price)
        all_positions = list(
            session.execute(
                select(PositionModel).where(
                    PositionModel.account_id == account.id,
                    PositionModel.quantity > ZERO,
                )
            )
            .scalars()
            .all()
        )
        inventory_value = ZERO
        for open_pos in all_positions:
            if open_pos.instrument_id == instrument.id:
                inventory_value += round_money(open_pos.quantity * ref_price)
                continue
            pos_inst = session.get(InstrumentModel, open_pos.instrument_id)
            if pos_inst is not None and pos_inst.currency.upper() != account.base_currency.upper():
                continue
            pos_bar = self._ingestion.get_latest_execution_bar(session, open_pos.instrument_id)
            pos_ts = _ensure_utc(pos_bar.bar_timestamp) if pos_bar is not None else None
            mark = (
                pos_bar.close
                if pos_bar is not None and pos_ts is not None and pos_ts <= now_utc
                else open_pos.avg_entry_price
            )
            inventory_value += round_money(open_pos.quantity * mark)
        account_equity_base = max(round_money(account.cash_balance + inventory_value), Decimal("1"))
        max_allowed_value = round_money(account_equity_base * max_position_pct)
        return (
            projected_value <= max_allowed_value,
            (
                f"Projected position {projected_value} exceeds "
                f"{max_position_pct} concentration cap ({max_allowed_value})."
            ),
        )

    """Evaluates and persists pre-trade risk decisions prior to any execution dispatch."""

    def __init__(
        self,
        *,
        settings: Settings,
        calendar_service: MarketCalendarService | None = None,
        ingestion_service: MarketDataIngestionService | None = None,
        policy_service: RiskPolicyService | None = None,
        audit_service: AuditService | None = None,
        portfolio_service: PortfolioAccountingService | None = None,
    ) -> None:
        self._settings = settings
        self._calendars = calendar_service or MarketCalendarService()
        self._ingestion = ingestion_service or MarketDataIngestionService()
        self._policies = policy_service or RiskPolicyService()
        self._audit = audit_service or AuditService()
        self._portfolio = portfolio_service or PortfolioAccountingService(self._ingestion)

    def evaluate_order(
        self,
        session: Session,
        *,
        order: OrderModel,
        account: PortfolioAccountModel,
        instrument: InstrumentModel,
        fee_schedule: FeeSchedule,
        request_id: str,
        evaluated_at: datetime | None = None,
        reference_timeframe: str | None = None,
    ) -> tuple[RiskDecision, Decimal]:
        """Run all pre-trade risk checks and persist RiskEvaluationModel.

        Returns (RiskDecision, estimated_cash_reserve_needed).
        """
        now_utc = _ensure_utc(evaluated_at) or datetime.now(UTC)

        if (
            self._settings.LIVE_TRADING_ENABLED
            or order.environment == ExecutionEnvironment.LIVE.value
        ):
            raise LiveTradingDisabledError("Live execution is strictly disabled in Phase 1.")

        policy = self._policies.get_active_policy(session)
        checks: dict[str, dict[str, object]] = {}
        rejection_reason: str | None = None

        def record_check(name: str, passed: bool, detail: str) -> None:
            nonlocal rejection_reason
            checks[name] = {"passed": passed, "detail": detail}
            if not passed and rejection_reason is None:
                rejection_reason = detail

        # 1. Runtime trading mode & policy kill-switch
        record_check(
            "trading_mode",
            self._settings.TRADING_MODE == "paper",
            f"TRADING_MODE is '{self._settings.TRADING_MODE}'; must be 'paper' to submit orders.",
        )
        record_check(
            "kill_switch",
            not bool(getattr(policy, "kill_switch_enabled", False)),
            "Emergency risk policy kill switch is enabled; all new orders blocked.",
        )

        # 2. Instrument tradability, lifecycle status & currency alignment
        inst_lifecycle = getattr(instrument, "lifecycle_status", "ACTIVE")
        record_check(
            "instrument_active",
            bool(instrument.is_active) and inst_lifecycle == "ACTIVE",
            (
                f"Instrument {instrument.exchange}:{instrument.symbol} is non-tradable "
                f"(is_active={instrument.is_active}, lifecycle_status={inst_lifecycle})."
            ),
        )
        record_check(
            "currency_match",
            account.base_currency.upper() == instrument.currency.upper(),
            f"Account currency {account.base_currency} != instrument {instrument.currency}.",
        )

        # 3. Lot size & tick size precision
        lot_ok = order.quantity > ZERO and is_exact_step_multiple(
            order.quantity, instrument.lot_size
        )
        record_check(
            "lot_size",
            lot_ok,
            f"Quantity {order.quantity} must be a positive multiple of {instrument.lot_size}.",
        )

        tick_ok = True
        tick_msg = "Price tick alignment verified."
        if order.order_type in {OrderType.LIMIT.value, OrderType.STOP_LIMIT.value}:
            if order.limit_price is None or order.limit_price <= ZERO:
                tick_ok = False
                tick_msg = f"{order.order_type} order requires positive limit_price."
            elif not is_exact_step_multiple(order.limit_price, instrument.tick_size):
                tick_ok = False
                tick_msg = (
                    f"limit_price {order.limit_price} must align with tick_size "
                    f"{instrument.tick_size}."
                )
        elif order.limit_price is not None and (
            order.limit_price <= ZERO
            or not is_exact_step_multiple(order.limit_price, instrument.tick_size)
        ):
            tick_ok = False
            tick_msg = (
                f"limit_price {order.limit_price} must align with tick_size {instrument.tick_size}."
            )

        if order.order_type in {OrderType.STOP.value, OrderType.STOP_LIMIT.value}:
            if order.stop_price is None or order.stop_price <= ZERO:
                tick_ok = False
                tick_msg = f"{order.order_type} order requires positive stop_price."
            elif not is_exact_step_multiple(order.stop_price, instrument.tick_size):
                tick_ok = False
                tick_msg = (
                    f"stop_price {order.stop_price} must align with tick_size "
                    f"{instrument.tick_size}."
                )
        elif order.stop_price is not None and (
            order.stop_price <= ZERO
            or not is_exact_step_multiple(order.stop_price, instrument.tick_size)
        ):
            tick_ok = False
            tick_msg = (
                f"stop_price {order.stop_price} must align with tick_size {instrument.tick_size}."
            )
        record_check("tick_size", tick_ok, tick_msg)

        # 4. Market calendar session check (fail closed unless VERIFIED with valid evidence)
        if policy.enforce_market_hours:
            cal_status = self._calendars.evaluate_session(
                session,
                instrument.calendar_code,
                at_utc=now_utc,
                require_verified_coverage=True,
            )
            record_check("market_hours", cal_status.is_open, cal_status.reason)
        else:
            record_check("market_hours", True, "Market hours check disabled by active policy.")

        # 5. Reference price & notional valuation (reject future or bad bars)
        latest_bar = self._ingestion.get_latest_execution_bar(
            session,
            instrument.id,
            timeframe=reference_timeframe,
        )
        bar_ok, bar_status, bar_reason = validate_execution_bar(
            latest_bar,
            instrument_timezone=instrument.timezone,
            as_of_utc=now_utc,
            settings=self._settings,
            expected_timeframe=reference_timeframe,
        )
        ref_price: Decimal | None = None
        price_error_detail = (
            "No persisted market data bar or limit/stop price available for risk valuation."
        )

        if bar_status in {"FUTURE_DATA", "INVALID_DATA", "DELAYED_DATA", "EOD_DISALLOWED"}:
            price_error_detail = bar_reason
        elif order.order_type in {OrderType.LIMIT.value, OrderType.STOP_LIMIT.value}:
            if order.limit_price is not None and order.limit_price > ZERO:
                ref_price = order.limit_price
        elif order.order_type == OrderType.STOP.value:
            if order.stop_price is not None and order.stop_price > ZERO:
                ref_price = (
                    max(order.stop_price, latest_bar.close)
                    if bar_ok and latest_bar is not None
                    else order.stop_price
                )
        elif bar_ok and latest_bar is not None:
            ref_price = latest_bar.close
        else:
            price_error_detail = bar_reason

        if ref_price is None:
            record_check("price_availability", False, price_error_detail)
            estimated_notional = ZERO
            reserve_needed = ZERO
        else:
            record_check("price_availability", True, f"Valuation price={ref_price}")
            estimated_notional = round_money(order.quantity * ref_price)
            slip_buffer = round_money(
                estimated_notional * self._settings.PAPER_SLIPPAGE_BPS / Decimal("10000")
            )
            side_enum = OrderSide(order.side)
            fee_est = FeeScheduleService.calculate_fees(
                fee_schedule,
                side=side_enum,
                notional=round_money(estimated_notional + slip_buffer),
                slippage_cost=slip_buffer,
            )
            reserve_needed = round_money(
                estimated_notional + slip_buffer + fee_est.total_fees_and_taxes
            )

        # 6. Order notional limit
        notional_ok = ref_price is not None and estimated_notional <= policy.max_order_notional
        record_check(
            "max_order_notional",
            notional_ok,
            f"Order notional {estimated_notional} exceeds max {policy.max_order_notional}.",
        )

        # 7. Long-only buying power / position availability
        pos = session.execute(
            select(PositionModel).where(
                PositionModel.account_id == account.id,
                PositionModel.instrument_id == instrument.id,
            )
        ).scalar_one_or_none()
        held_qty = pos.quantity if pos is not None else ZERO

        terminal_values = [s.value for s in TERMINAL_ORDER_STATUSES]
        open_orders_count = int(
            session.execute(
                select(func.count(OrderModel.id)).where(
                    OrderModel.account_id == account.id,
                    OrderModel.id != order.id,
                    OrderModel.status.notin_(terminal_values),
                )
            ).scalar_one()
        )
        record_check(
            "max_open_orders",
            open_orders_count < policy.max_open_orders,
            f"Open orders ({open_orders_count}) reached max ({policy.max_open_orders}).",
        )

        if order.side == OrderSide.BUY.value:
            available_cash = round_money(account.cash_balance - account.reserved_cash)
            cash_ok = ref_price is not None and available_cash >= reserve_needed
            record_check(
                "buying_power",
                cash_ok,
                f"Insufficient cash: available={available_cash}, required={reserve_needed}.",
            )

            # Position concentration check against total cash + existing inventory
            if ref_price is not None:
                conc_ok, conc_msg = self._evaluate_concentration(
                    session,
                    order=order,
                    account=account,
                    instrument=instrument,
                    held_qty=held_qty,
                    order_qty=order.quantity,
                    ref_price=ref_price,
                    max_position_pct=policy.max_position_pct,
                    now_utc=now_utc,
                )
                record_check("max_position_pct", conc_ok, conc_msg)
            else:
                record_check(
                    "max_position_pct", False, "Cannot evaluate concentration without price."
                )
        else:
            # SELL: reserve check against unexecuted open SELL orders
            open_sell_qty = Decimal(
                session.execute(
                    select(
                        func.coalesce(func.sum(OrderModel.quantity - OrderModel.filled_quantity), 0)
                    ).where(
                        OrderModel.account_id == account.id,
                        OrderModel.instrument_id == instrument.id,
                        OrderModel.side == OrderSide.SELL.value,
                        OrderModel.id != order.id,
                        OrderModel.status.notin_(terminal_values),
                    )
                ).scalar_one()
            )
            sellable_qty = held_qty - open_sell_qty
            record_check(
                "long_only_sell_inventory",
                sellable_qty >= order.quantity,
                f"Insufficient position: sellable={sellable_qty}, requested={order.quantity}.",
            )
            reserve_needed = ZERO

        # 8. Account-level daily realized loss circuit breaker (canonical reporting_timezone)
        acct_tz_name = getattr(account, "reporting_timezone", "UTC")
        tz = validate_timezone_name(acct_tz_name)
        local_now = now_utc.astimezone(tz)
        local_day_start = datetime(local_now.year, local_now.month, local_now.day, tzinfo=tz)
        local_day_end = local_day_start + timedelta(days=1)
        window_start_utc = local_day_start.astimezone(UTC)
        window_end_utc = local_day_end.astimezone(UTC)
        today_total_realized, has_realized_activity = self._portfolio.calculate_daily_realized_pnl(
            session,
            account.id,
            day_start_utc=window_start_utc,
            day_end_utc=window_end_utc,
        )
        daily_loss_ok = True
        if has_realized_activity and today_total_realized <= -abs(policy.max_daily_loss):
            daily_loss_ok = order.side == OrderSide.SELL.value
        scope = getattr(policy, "daily_loss_scope", "ACCOUNT")
        record_check(
            "daily_loss_circuit_breaker",
            daily_loss_ok,
            (
                f"[{scope}] Daily realized P&L on {local_day_start.date().isoformat()} "
                f"({acct_tz_name}): {today_total_realized} (limit -{policy.max_daily_loss})."
                if daily_loss_ok
                else f"[{scope}] Daily realized loss limit breached on "
                f"{local_day_start.date().isoformat()} ({acct_tz_name}): "
                f"{today_total_realized} <= -{policy.max_daily_loss}."
            ),
        )

        approved = rejection_reason is None
        summary_reason = "All pre-trade risk checks passed." if approved else str(rejection_reason)

        eval_model = RiskEvaluationModel(
            order_id=order.id,
            policy_id=policy.id,
            approved=approved,
            reason=summary_reason,
            rule_results=checks,
            evaluated_at=now_utc,
        )
        session.add(eval_model)
        session.flush()

        self._audit.record(
            session,
            request_id=request_id,
            event_type="RISK_APPROVED" if approved else "RISK_REJECTED",
            entity_type="order",
            entity_id=str(order.id),
            actor="risk_validator",
            payload={"approved": approved, "reason": summary_reason, "policy_id": str(policy.id)},
            occurred_at=now_utc,
        )

        validated_order: ValidatedOrder | None = None
        if approved:
            spec = InstrumentService.to_spec(instrument)
            from backend.core.domain import OrderIntent, TimeInForce

            validated_order = ValidatedOrder(
                intent=OrderIntent(
                    strategy_id=order.strategy_id,
                    instrument=spec.instrument_id,
                    side=OrderSide(order.side),
                    quantity=order.quantity,
                    order_type=OrderType(order.order_type),
                    limit_price=order.limit_price,
                    stop_price=order.stop_price,
                    time_in_force=TimeInForce(order.time_in_force),
                    idempotency_key=order.idempotency_key,
                ),
                validation_id=str(eval_model.id),
                approved_at=now_utc,
                environment=ExecutionEnvironment.PAPER,
            )

        decision = RiskDecision(
            approved=approved,
            reason=summary_reason,
            validated_order=validated_order,
            rule_results=checks,
        )
        return decision, reserve_needed

    def revalidate_resting_order(
        self,
        session: Session,
        *,
        order: OrderModel,
        account: PortfolioAccountModel,
        instrument: InstrumentModel,
        reference_bar: OhlcvBarModel | None,
        fee_schedule: FeeSchedule,
        request_id: str,
        evaluated_at: datetime | None = None,
        expected_timeframe: str | None = None,
    ) -> RiskDecision:
        """Re-run pre-trade risk gates before a resting paper order executes on a new bar.

        Unlike initial submission, cash already reserved on this specific BUY order is
        credited toward available buying power for its remaining unfilled quantity.
        """
        now_utc = _ensure_utc(evaluated_at) or datetime.now(UTC)
        if (
            self._settings.LIVE_TRADING_ENABLED
            or order.environment == ExecutionEnvironment.LIVE.value
        ):
            raise LiveTradingDisabledError("Live execution is strictly disabled.")

        policy = self._policies.get_active_policy(session)
        checks: dict[str, dict[str, object]] = {}
        rejection_reason: str | None = None

        def record_check(name: str, passed: bool, detail: str) -> None:
            nonlocal rejection_reason
            checks[name] = {"passed": passed, "detail": detail}
            if not passed and rejection_reason is None:
                rejection_reason = detail

        record_check(
            "trading_mode",
            self._settings.TRADING_MODE == "paper",
            f"TRADING_MODE is '{self._settings.TRADING_MODE}'; must be 'paper' to execute.",
        )
        record_check(
            "kill_switch",
            not bool(getattr(policy, "kill_switch_enabled", False)),
            "Emergency risk policy kill switch is enabled; resting execution blocked.",
        )
        inst_lifecycle = getattr(instrument, "lifecycle_status", "ACTIVE")
        record_check(
            "instrument_active",
            bool(instrument.is_active) and inst_lifecycle == "ACTIVE",
            (
                f"Instrument {instrument.exchange}:{instrument.symbol} is non-tradable "
                f"(is_active={instrument.is_active}, lifecycle_status={inst_lifecycle})."
            ),
        )
        record_check(
            "currency_match",
            account.base_currency.upper() == instrument.currency.upper(),
            f"Account currency {account.base_currency} != instrument {instrument.currency}.",
        )

        if policy.enforce_market_hours:
            cal_at = (
                _ensure_utc(reference_bar.bar_timestamp) if reference_bar is not None else now_utc
            )
            cal_status = self._calendars.evaluate_session(
                session,
                instrument.calendar_code,
                at_utc=cal_at,
                require_verified_coverage=True,
            )
            record_check("market_hours", cal_status.is_open, cal_status.reason)
        else:
            record_check("market_hours", True, "Market hours check disabled by active policy.")

        remaining_qty = order.quantity - order.filled_quantity
        bar_ok, bar_status, bar_reason = validate_execution_bar(
            reference_bar,
            instrument_timezone=instrument.timezone,
            as_of_utc=now_utc,
            settings=self._settings,
            expected_timeframe=expected_timeframe,
        )
        ref_price: Decimal | None = None
        price_error_detail = (
            "No valid reference or limit price available to re-validate resting order."
        )
        if bar_status in {"FUTURE_DATA", "INVALID_DATA", "DELAYED_DATA", "EOD_DISALLOWED"}:
            price_error_detail = bar_reason
        elif order.order_type in {OrderType.LIMIT.value, OrderType.STOP_LIMIT.value}:
            ref_price = order.limit_price
        elif order.order_type == OrderType.STOP.value:
            if order.stop_price is not None and order.stop_price > ZERO:
                ref_price = (
                    max(order.stop_price, reference_bar.close)
                    if bar_ok and reference_bar is not None and reference_bar.close > ZERO
                    else order.stop_price
                )
        elif bar_ok and reference_bar is not None and reference_bar.close > ZERO:
            ref_price = reference_bar.close

        if ref_price is None or ref_price <= ZERO:
            record_check(
                "price_availability",
                False,
                price_error_detail
                if reference_bar is None or not bar_ok
                else ("No valid reference or limit price available to re-validate resting order."),
            )
            remaining_notional = ZERO
            required_reserve = ZERO
        else:
            record_check("price_availability", True, f"Valuation price={ref_price}")
            remaining_notional = round_money(remaining_qty * ref_price)
            slip_buffer = round_money(
                remaining_notional * self._settings.PAPER_SLIPPAGE_BPS / Decimal("10000")
            )
            fee_est = FeeScheduleService.calculate_fees(
                fee_schedule,
                side=OrderSide(order.side),
                notional=round_money(remaining_notional + slip_buffer),
                slippage_cost=slip_buffer,
            )
            required_reserve = round_money(
                remaining_notional + slip_buffer + fee_est.total_fees_and_taxes
            )

        record_check(
            "max_order_notional",
            ref_price is not None and remaining_notional <= policy.max_order_notional,
            (f"Remaining notional {remaining_notional} exceeds max {policy.max_order_notional}."),
        )

        if order.side == OrderSide.BUY.value:
            effective_buying_power = round_money(
                account.cash_balance - account.reserved_cash + order.reserved_cash_amount
            )
            record_check(
                "buying_power",
                ref_price is not None and effective_buying_power >= required_reserve,
                (
                    f"Insufficient cash at execution: available_plus_order_reserve="
                    f"{effective_buying_power}, required={required_reserve}."
                ),
            )
            if ref_price is not None:
                pos = session.execute(
                    select(PositionModel).where(
                        PositionModel.account_id == account.id,
                        PositionModel.instrument_id == instrument.id,
                    )
                ).scalar_one_or_none()
                held_qty = pos.quantity if pos is not None else ZERO
                conc_ok, conc_msg = self._evaluate_concentration(
                    session,
                    order=order,
                    account=account,
                    instrument=instrument,
                    held_qty=held_qty,
                    order_qty=remaining_qty,
                    ref_price=ref_price,
                    max_position_pct=policy.max_position_pct,
                    now_utc=now_utc,
                )
                record_check("max_position_pct", conc_ok, conc_msg)
            else:
                record_check(
                    "max_position_pct", False, "Cannot evaluate concentration without price."
                )
        else:
            pos = session.execute(
                select(PositionModel).where(
                    PositionModel.account_id == account.id,
                    PositionModel.instrument_id == instrument.id,
                )
            ).scalar_one_or_none()
            held_qty = pos.quantity if pos is not None else ZERO
            record_check(
                "long_only_sell_inventory",
                held_qty >= remaining_qty,
                (
                    f"Insufficient held inventory at execution: held={held_qty}, "
                    f"remaining={remaining_qty}."
                ),
            )

        acct_tz_name = getattr(account, "reporting_timezone", "UTC")
        tz = validate_timezone_name(acct_tz_name)
        local_now = now_utc.astimezone(tz)
        local_day_start = datetime(local_now.year, local_now.month, local_now.day, tzinfo=tz)
        local_day_end = local_day_start + timedelta(days=1)
        today_total_realized, has_realized_activity = self._portfolio.calculate_daily_realized_pnl(
            session,
            account.id,
            day_start_utc=local_day_start.astimezone(UTC),
            day_end_utc=local_day_end.astimezone(UTC),
        )
        daily_loss_ok = True
        if has_realized_activity and today_total_realized <= -abs(policy.max_daily_loss):
            daily_loss_ok = order.side == OrderSide.SELL.value
        scope = getattr(policy, "daily_loss_scope", "ACCOUNT")
        record_check(
            "daily_loss_circuit_breaker",
            daily_loss_ok,
            (
                f"[{scope}] Daily realized P&L {today_total_realized} within limit "
                f"-{policy.max_daily_loss}."
                if daily_loss_ok
                else f"[{scope}] Daily realized loss limit breached ({today_total_realized} "
                f"<= -{policy.max_daily_loss}); resting BUY order blocked."
            ),
        )

        approved = rejection_reason is None
        summary_reason = (
            "Resting order pre-execution risk checks passed." if approved else str(rejection_reason)
        )
        eval_model = RiskEvaluationModel(
            order_id=order.id,
            policy_id=policy.id,
            approved=approved,
            reason=summary_reason,
            rule_results=checks,
            evaluated_at=now_utc,
        )
        session.add(eval_model)
        session.flush()

        self._audit.record(
            session,
            request_id=request_id,
            event_type=("RESTING_RISK_APPROVED" if approved else "RESTING_RISK_REJECTED"),
            entity_type="order",
            entity_id=str(order.id),
            actor="risk_validator",
            payload={"approved": approved, "reason": summary_reason, "policy_id": str(policy.id)},
            occurred_at=now_utc,
        )

        validated_order: ValidatedOrder | None = None
        if approved:
            spec = InstrumentService.to_spec(instrument)
            from backend.core.domain import OrderIntent, TimeInForce

            validated_order = ValidatedOrder(
                intent=OrderIntent(
                    strategy_id=order.strategy_id,
                    instrument=spec.instrument_id,
                    side=OrderSide(order.side),
                    quantity=order.quantity,
                    order_type=OrderType(order.order_type),
                    limit_price=order.limit_price,
                    stop_price=order.stop_price,
                    time_in_force=TimeInForce(order.time_in_force),
                    idempotency_key=order.idempotency_key,
                ),
                validation_id=str(eval_model.id),
                approved_at=now_utc,
                environment=ExecutionEnvironment.PAPER,
            )

        return RiskDecision(
            approved=approved,
            reason=summary_reason,
            validated_order=validated_order,
            rule_results=checks,
        )
