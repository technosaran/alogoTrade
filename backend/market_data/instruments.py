"""Instrument master registry service."""

from decimal import Decimal
import uuid

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.core.domain import AssetClass, InstrumentId, InstrumentSpec, MarketRegion
from backend.core.exceptions import ConflictError, DomainValidationError, ResourceNotFoundError
from backend.core.money import ZERO
from backend.market_data.calendars import MarketCalendarService, validate_timezone_name
from backend.storage.models.instruments import InstrumentModel


class InstrumentService:
    """Manages canonical exchange-qualified financial instruments."""

    def __init__(self, calendar_service: MarketCalendarService | None = None) -> None:
        self._calendars = calendar_service or MarketCalendarService()

    def register_instrument(
        self,
        session: Session,
        *,
        symbol: str,
        exchange: str,
        region: MarketRegion,
        asset_class: AssetClass,
        currency: str,
        tick_size: Decimal,
        lot_size: Decimal,
        calendar_code: str,
        timezone: str | None = None,
        isin: str | None = None,
        segment: str = "CASH",
        base_currency: str | None = None,
        quote_currency: str | None = None,
    ) -> InstrumentModel:
        """Validate and persist a new instrument in the master registry."""
        clean_symbol = symbol.strip().upper()
        clean_exchange = exchange.strip().upper()
        clean_currency = currency.strip().upper()
        if not clean_symbol or not clean_exchange:
            raise DomainValidationError("Instrument symbol and exchange must be non-empty.")
        if len(clean_currency) != 3 or not clean_currency.isalpha():
            raise DomainValidationError("Instrument currency must be a 3-letter ISO-4217 code.")
        if tick_size <= ZERO or lot_size <= ZERO:
            raise DomainValidationError("tick_size and lot_size must be strictly positive.")

        norm_base: str | None = None
        norm_quote: str | None = None
        if asset_class == AssetClass.FX:
            if not base_currency or not quote_currency:
                raise DomainValidationError(
                    "FX instruments must specify explicit base_currency and quote_currency."
                )
            norm_base = base_currency.strip().upper()
            norm_quote = quote_currency.strip().upper()
            if (
                len(norm_base) != 3
                or not norm_base.isalpha()
                or len(norm_quote) != 3
                or not norm_quote.isalpha()
            ):
                raise DomainValidationError(
                    "FX base_currency and quote_currency must be 3-letter ISO-4217 codes."
                )
            if norm_base == norm_quote:
                raise DomainValidationError("FX base_currency and quote_currency must differ.")
            if norm_quote != clean_currency:
                raise DomainValidationError(
                    f"FX instrument settlement currency '{clean_currency}' must match "
                    f"quote_currency '{norm_quote}'."
                )
        elif base_currency is not None or quote_currency is not None:
            raise DomainValidationError(
                "base_currency and quote_currency are valid only for AssetClass.FX instruments."
            )

        cal = self._calendars.get_calendar(session, calendar_code)
        resolved_tz = timezone.strip() if timezone else cal.timezone
        validate_timezone_name(resolved_tz)

        existing = self.find_by_exchange_symbol(session, clean_exchange, clean_symbol)
        if existing is not None:
            raise ConflictError(
                f"Instrument '{clean_exchange}:{clean_symbol}' already exists.",
                code="DUPLICATE_INSTRUMENT",
            )

        model = InstrumentModel(
            symbol=clean_symbol,
            exchange=clean_exchange,
            region=region.value,
            asset_class=asset_class.value,
            currency=clean_currency,
            base_currency=norm_base,
            quote_currency=norm_quote,
            tick_size=tick_size,
            lot_size=lot_size,
            calendar_code=cal.code,
            timezone=resolved_tz,
            isin=isin.strip().upper() if isin else None,
            segment=segment.strip().upper() or "CASH",
            is_active=True,
        )
        session.add(model)
        try:
            session.flush()
        except IntegrityError as exc:
            raise ConflictError(
                f"Instrument '{clean_exchange}:{clean_symbol}' already exists.",
                code="DUPLICATE_INSTRUMENT",
            ) from exc
        return model

    def get_instrument(self, session: Session, instrument_id: uuid.UUID) -> InstrumentModel:
        """Fetch an instrument by UUID or raise ResourceNotFoundError."""
        model = session.get(InstrumentModel, instrument_id)
        if model is None:
            raise ResourceNotFoundError(f"Instrument '{instrument_id}' not found.")
        return model

    def find_by_exchange_symbol(
        self,
        session: Session,
        exchange: str,
        symbol: str,
    ) -> InstrumentModel | None:
        """Look up an instrument by canonical exchange and symbol."""
        stmt = select(InstrumentModel).where(
            InstrumentModel.exchange == exchange.strip().upper(),
            InstrumentModel.symbol == symbol.strip().upper(),
        )
        return session.execute(stmt).scalar_one_or_none()

    def list_instruments(
        self,
        session: Session,
        *,
        region: MarketRegion | None = None,
        exchange: str | None = None,
        active_only: bool = True,
        limit: int = 100,
        offset: int = 0,
    ) -> list[InstrumentModel]:
        """Return registered instruments matching optional filters."""
        stmt = select(InstrumentModel)
        if region is not None:
            stmt = stmt.where(InstrumentModel.region == region.value)
        if exchange is not None:
            stmt = stmt.where(InstrumentModel.exchange == exchange.strip().upper())
        if active_only:
            stmt = stmt.where(InstrumentModel.is_active.is_(True))
        stmt = (
            stmt.order_by(InstrumentModel.exchange, InstrumentModel.symbol)
            .limit(limit)
            .offset(offset)
        )
        return list(session.execute(stmt).scalars().all())

    def set_active(
        self,
        session: Session,
        instrument_id: uuid.UUID,
        *,
        is_active: bool,
    ) -> InstrumentModel:
        """Enable or deactivate an instrument without deleting historical references."""
        model = self.get_instrument(session, instrument_id)
        model.is_active = is_active
        session.flush()
        return model

    @staticmethod
    def to_spec(model: InstrumentModel) -> InstrumentSpec:
        """Convert an ORM InstrumentModel to an immutable domain InstrumentSpec."""
        return InstrumentSpec(
            instrument_id=InstrumentId(
                symbol=model.symbol,
                exchange=model.exchange,
                region=MarketRegion(model.region),
                asset_class=AssetClass(model.asset_class),
                currency=model.currency,
            ),
            tick_size=model.tick_size,
            lot_size=model.lot_size,
            calendar_code=model.calendar_code,
            timezone=model.timezone,
            isin=model.isin,
            segment=model.segment,
            is_active=model.is_active,
            base_currency=model.base_currency,
            quote_currency=model.quote_currency,
        )
