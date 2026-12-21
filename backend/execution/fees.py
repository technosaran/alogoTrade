"""Configurable fee and statutory tax estimate schedules for India & Global markets."""

from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.core.domain import FeeBreakdown, FeeSchedule, MarketRegion, OrderSide
from backend.core.exceptions import DomainValidationError, ResourceNotFoundError
from backend.core.money import ZERO, bps_of, round_money
from backend.storage.models.orders_and_audit import FeeScheduleModel

DEFAULT_FEE_SCHEDULES: tuple[FeeSchedule, ...] = (
    FeeSchedule(
        schedule_id="IN_NSE_EQ_DELIVERY_EST_2026",
        name="India NSE Equity Delivery (Configurable Estimate)",
        region=MarketRegion.INDIA,
        exchange="NSE",
        segment="CASH",
        currency="INR",
        effective_from=date(2026, 1, 1),
        effective_to=None,
        is_estimate=True,
        commission_bps=Decimal("0"),
        commission_flat=Decimal("0"),
        min_commission=Decimal("0"),
        stt_buy_bps=Decimal("10"),
        stt_sell_bps=Decimal("10"),
        exchange_txn_bps=Decimal("0.297"),
        sebi_turnover_bps=Decimal("0.01"),
        stamp_duty_buy_bps=Decimal("1.5"),
        gst_on_charges_bps=Decimal("1800"),
        sec_sell_bps=Decimal("0"),
        notes=(
            "Configurable paper estimate for NSE equity delivery (0.1% STT buy/sell, "
            "0.015% buy stamp duty, NSE txn & SEBI turnover est, 18% GST on charges). "
            "Not a statutory tax invoice."
        ),
    ),
    FeeSchedule(
        schedule_id="IN_NSE_EQ_INTRADAY_EST_2026",
        name="India NSE Equity Intraday (Configurable Estimate)",
        region=MarketRegion.INDIA,
        exchange="NSE",
        segment="INTRADAY",
        currency="INR",
        effective_from=date(2026, 1, 1),
        effective_to=None,
        is_estimate=True,
        commission_bps=Decimal("3"),
        commission_flat=Decimal("20"),
        min_commission=Decimal("0"),
        stt_buy_bps=Decimal("0"),
        stt_sell_bps=Decimal("2.5"),
        exchange_txn_bps=Decimal("0.297"),
        sebi_turnover_bps=Decimal("0.01"),
        stamp_duty_buy_bps=Decimal("0.3"),
        gst_on_charges_bps=Decimal("1800"),
        sec_sell_bps=Decimal("0"),
        notes=(
            "Configurable paper estimate for NSE equity intraday (min(flat 20 INR, 3 bps), "
            "0.025% sell STT, 0.003% buy stamp duty, 18% GST). Estimate only."
        ),
    ),
    FeeSchedule(
        schedule_id="US_GLOBAL_EQ_EST_2026",
        name="Global/US Equities (Configurable Estimate)",
        region=MarketRegion.GLOBAL,
        exchange="GLOBAL",
        segment="CASH",
        currency="USD",
        effective_from=date(2026, 1, 1),
        effective_to=None,
        is_estimate=True,
        commission_bps=Decimal("1"),
        commission_flat=Decimal("0"),
        min_commission=Decimal("1.00"),
        stt_buy_bps=Decimal("0"),
        stt_sell_bps=Decimal("0"),
        exchange_txn_bps=Decimal("0"),
        sebi_turnover_bps=Decimal("0"),
        stamp_duty_buy_bps=Decimal("0"),
        gst_on_charges_bps=Decimal("0"),
        sec_sell_bps=Decimal("0.278"),
        notes=(
            "Configurable global USD equity paper estimate (1 bps commission, $1.00 min, "
            "regulatory sell fee estimate). Estimate only; verify against broker schedule."
        ),
    ),
)


class FeeScheduleService:
    """Manages versioned fee schedules and deterministic itemized fee calculations."""

    def seed_defaults(self, session: Session) -> None:
        """Idempotently seed default India and Global fee schedule presets."""
        for sched in DEFAULT_FEE_SCHEDULES:
            existing = session.execute(
                select(FeeScheduleModel).where(FeeScheduleModel.schedule_code == sched.schedule_id)
            ).scalar_one_or_none()
            if existing is None:
                session.add(
                    FeeScheduleModel(
                        schedule_code=sched.schedule_id,
                        name=sched.name,
                        region=sched.region.value,
                        exchange=sched.exchange,
                        segment=sched.segment,
                        currency=sched.currency,
                        effective_from=sched.effective_from,
                        effective_to=sched.effective_to,
                        is_estimate=sched.is_estimate,
                        commission_bps=sched.commission_bps,
                        commission_flat=sched.commission_flat,
                        min_commission=sched.min_commission,
                        stt_buy_bps=sched.stt_buy_bps,
                        stt_sell_bps=sched.stt_sell_bps,
                        exchange_txn_bps=sched.exchange_txn_bps,
                        sebi_turnover_bps=sched.sebi_turnover_bps,
                        stamp_duty_buy_bps=sched.stamp_duty_buy_bps,
                        gst_on_charges_bps=sched.gst_on_charges_bps,
                        sec_sell_bps=sched.sec_sell_bps,
                        notes=sched.notes,
                    )
                )
        session.flush()

    def resolve_for_instrument(
        self,
        session: Session,
        *,
        schedule_code: str | None,
        region: MarketRegion,
        segment: str,
        currency: str,
        as_of_date: date,
        exchange: str | None = None,
    ) -> FeeSchedule:
        """Resolve a FeeSchedule verifying region, exchange, segment, currency, and dates."""
        norm_segment = segment.strip().upper()
        norm_currency = currency.strip().upper()
        norm_exchange = exchange.strip().upper() if exchange is not None else None

        if schedule_code:
            model = session.execute(
                select(FeeScheduleModel).where(FeeScheduleModel.schedule_code == schedule_code)
            ).scalar_one_or_none()
            if model is None:
                raise ResourceNotFoundError(f"Fee schedule '{schedule_code}' not found.")
        else:
            stmt = (
                select(FeeScheduleModel)
                .where(
                    FeeScheduleModel.region == region.value,
                    FeeScheduleModel.segment == norm_segment,
                    FeeScheduleModel.currency == norm_currency,
                    FeeScheduleModel.effective_from <= as_of_date,
                    (
                        FeeScheduleModel.effective_to.is_(None)
                        | (FeeScheduleModel.effective_to >= as_of_date)
                    ),
                )
                .order_by(FeeScheduleModel.effective_from.desc())
            )
            candidates = list(session.execute(stmt).scalars().all())
            model = None
            if norm_exchange is not None:
                model = next(
                    (c for c in candidates if c.exchange.strip().upper() == norm_exchange),
                    None,
                )
                if model is None and region == MarketRegion.GLOBAL:
                    model = next(
                        (c for c in candidates if c.exchange.strip().upper() in {"GLOBAL", "*"}),
                        None,
                    )
            elif candidates:
                model = candidates[0]

            if model is None:
                exch_label = norm_exchange or "*"
                raise DomainValidationError(
                    f"No applicable fee schedule for {region.value}/{exch_label}/"
                    f"{norm_segment}/{norm_currency} on {as_of_date}."
                )

        if model.region.strip().upper() != region.value.upper():
            raise DomainValidationError(
                f"Fee schedule '{model.schedule_code}' region {model.region} "
                f"does not match {region.value}."
            )
        if norm_exchange is not None:
            sched_exchange = model.exchange.strip().upper()
            wildcard_ok = model.region.strip().upper() == MarketRegion.GLOBAL.value and (
                sched_exchange in {"GLOBAL", "*"}
            )
            if sched_exchange != norm_exchange and not wildcard_ok:
                raise DomainValidationError(
                    f"Fee schedule '{model.schedule_code}' exchange {model.exchange} "
                    f"does not match {exchange}."
                )
        if model.segment.strip().upper() != norm_segment:
            raise DomainValidationError(
                f"Fee schedule '{model.schedule_code}' segment {model.segment} "
                f"does not match {segment}."
            )
        if model.currency.strip().upper() != norm_currency:
            raise DomainValidationError(
                f"Fee schedule '{model.schedule_code}' currency {model.currency} "
                f"does not match {currency}."
            )
        if as_of_date < model.effective_from or (
            model.effective_to is not None and as_of_date > model.effective_to
        ):
            raise DomainValidationError(
                f"Fee schedule '{model.schedule_code}' is not effective on {as_of_date}."
            )

        return self.to_domain(model)

    @staticmethod
    def to_domain(model: FeeScheduleModel) -> FeeSchedule:
        """Convert ORM FeeScheduleModel into immutable domain FeeSchedule."""
        return FeeSchedule(
            schedule_id=model.schedule_code,
            name=model.name,
            region=MarketRegion(model.region),
            exchange=model.exchange,
            segment=model.segment,
            currency=model.currency,
            effective_from=model.effective_from,
            effective_to=model.effective_to,
            is_estimate=model.is_estimate,
            commission_bps=model.commission_bps,
            commission_flat=model.commission_flat,
            min_commission=model.min_commission,
            stt_buy_bps=model.stt_buy_bps,
            stt_sell_bps=model.stt_sell_bps,
            exchange_txn_bps=model.exchange_txn_bps,
            sebi_turnover_bps=model.sebi_turnover_bps,
            stamp_duty_buy_bps=model.stamp_duty_buy_bps,
            gst_on_charges_bps=model.gst_on_charges_bps,
            sec_sell_bps=model.sec_sell_bps,
            notes=model.notes,
        )

    @staticmethod
    def calculate_fees(
        schedule: FeeSchedule,
        *,
        side: OrderSide,
        notional: Decimal,
        slippage_cost: Decimal = ZERO,
    ) -> FeeBreakdown:
        """Compute itemized brokerage, exchange, regulatory, and tax estimates."""
        pct_comm = bps_of(notional, schedule.commission_bps)
        if schedule.commission_flat > ZERO and schedule.commission_bps > ZERO:
            commission = min(schedule.commission_flat, pct_comm)
        elif schedule.commission_flat > ZERO:
            commission = schedule.commission_flat
        else:
            commission = pct_comm

        if schedule.min_commission > ZERO and commission > ZERO:
            commission = max(commission, schedule.min_commission)
        elif schedule.min_commission > ZERO and schedule.commission_bps > ZERO:
            commission = max(commission, schedule.min_commission)

        exchange_fee = bps_of(notional, schedule.exchange_txn_bps)
        sebi_fee = bps_of(notional, schedule.sebi_turnover_bps)

        if side == OrderSide.BUY:
            stt = bps_of(notional, schedule.stt_buy_bps)
            stamp = bps_of(notional, schedule.stamp_duty_buy_bps)
            sec_fee = ZERO
        else:
            stt = bps_of(notional, schedule.stt_sell_bps)
            stamp = ZERO
            sec_fee = bps_of(notional, schedule.sec_sell_bps)

        gst_base = round_money(commission + exchange_fee + sebi_fee)
        gst = bps_of(gst_base, schedule.gst_on_charges_bps)

        tax_cost = round_money(stt + stamp + sec_fee + gst)
        return FeeBreakdown(
            commission=round_money(commission),
            slippage_cost=round_money(slippage_cost),
            tax_cost=tax_cost,
            exchange_fee=round_money(exchange_fee),
            other_charges=round_money(sebi_fee),
            is_estimate=schedule.is_estimate,
            schedule_id=schedule.schedule_id,
        )
