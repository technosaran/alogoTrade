"""Instrument master registry, provider symbol mapping, and symbol history service."""

from datetime import UTC, date, datetime
from decimal import Decimal
import uuid

from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.core.domain import AssetClass, InstrumentId, InstrumentSpec, MarketRegion
from backend.core.exceptions import ConflictError, DomainValidationError, ResourceNotFoundError
from backend.core.money import ZERO
from backend.market_data.calendars import MarketCalendarService, validate_timezone_name
from backend.storage.models.instruments import (
    InstrumentModel,
    InstrumentProviderMappingModel,
    InstrumentSymbolHistoryModel,
)

VALID_LIFECYCLE_STATUSES: frozenset[str] = frozenset(
    {"ACTIVE", "SUSPENDED", "DELISTED", "MERGED", "RENAMED"}
)
NON_TRADABLE_LIFECYCLE_STATUSES: frozenset[str] = frozenset({"SUSPENDED", "DELISTED", "MERGED"})
VALID_OPTION_TYPES: frozenset[str] = frozenset({"CE", "PE", "CALL", "PUT"})


class InstrumentService:
    """Manages canonical exchange-qualified financial instruments and vendor mappings."""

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
        sector: str | None = None,
        industry: str | None = None,
        base_currency: str | None = None,
        quote_currency: str | None = None,
        lifecycle_status: str = "ACTIVE",
        underlying_symbol: str | None = None,
        expiry_date: date | None = None,
        strike_price: Decimal | None = None,
        option_type: str | None = None,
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

        clean_lifecycle = lifecycle_status.strip().upper()
        if clean_lifecycle not in VALID_LIFECYCLE_STATUSES:
            raise DomainValidationError(
                f"Invalid lifecycle_status {lifecycle_status!r}; expected one of "
                f"{sorted(VALID_LIFECYCLE_STATUSES)}."
            )

        clean_option_type: str | None = None
        if option_type is not None:
            clean_option_type = option_type.strip().upper()
            if clean_option_type not in VALID_OPTION_TYPES:
                raise DomainValidationError(
                    f"Invalid option_type {option_type!r}; expected one of "
                    f"{sorted(VALID_OPTION_TYPES)}."
                )
            if asset_class != AssetClass.OPTIONS:
                raise DomainValidationError(
                    "option_type is valid only for AssetClass.OPTIONS instruments."
                )
        if strike_price is not None:
            if strike_price <= ZERO:
                raise DomainValidationError("strike_price must be strictly positive.")
            if asset_class != AssetClass.OPTIONS:
                raise DomainValidationError(
                    "strike_price is valid only for AssetClass.OPTIONS instruments."
                )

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

        is_active = clean_lifecycle not in NON_TRADABLE_LIFECYCLE_STATUSES
        delisted_at = datetime.now(UTC) if clean_lifecycle in {"DELISTED", "MERGED"} else None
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
            sector=sector.strip().upper() if sector and sector.strip() else None,
            industry=industry.strip().upper() if industry and industry.strip() else None,
            is_active=is_active,
            lifecycle_status=clean_lifecycle,
            underlying_symbol=underlying_symbol.strip().upper() if underlying_symbol else None,
            expiry_date=expiry_date,
            strike_price=strike_price,
            option_type=clean_option_type,
            delisted_at=delisted_at,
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

    def search_instruments(
        self,
        session: Session,
        *,
        query: str | None = None,
        region: MarketRegion | None = None,
        exchange: str | None = None,
        asset_class: AssetClass | None = None,
        lifecycle_status: str | None = None,
        active_only: bool = False,
        limit: int = 100,
        offset: int = 0,
    ) -> list[InstrumentModel]:
        """Search registered instruments by symbol, ISIN, underlying, exchange, or lifecycle."""
        stmt = select(InstrumentModel)
        if region is not None:
            stmt = stmt.where(InstrumentModel.region == region.value)
        if exchange is not None:
            stmt = stmt.where(InstrumentModel.exchange == exchange.strip().upper())
        if asset_class is not None:
            stmt = stmt.where(InstrumentModel.asset_class == asset_class.value)
        if lifecycle_status is not None:
            clean_status = lifecycle_status.strip().upper()
            if clean_status not in VALID_LIFECYCLE_STATUSES:
                raise DomainValidationError(f"Invalid lifecycle_status {lifecycle_status!r}.")
            stmt = stmt.where(InstrumentModel.lifecycle_status == clean_status)
        if active_only:
            stmt = stmt.where(InstrumentModel.is_active.is_(True))
        if query is not None and query.strip():
            pattern = f"%{query.strip().upper()}%"
            stmt = stmt.where(
                or_(
                    InstrumentModel.symbol.ilike(pattern),
                    InstrumentModel.exchange.ilike(pattern),
                    InstrumentModel.isin.ilike(pattern),
                    InstrumentModel.underlying_symbol.ilike(pattern),
                )
            )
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
        model.lifecycle_status = "ACTIVE" if is_active else "SUSPENDED"
        session.flush()
        return model

    def update_lifecycle_status(
        self,
        session: Session,
        instrument_id: uuid.UUID,
        *,
        lifecycle_status: str,
        reason: str,
        source: str = "manual-operator",
        effective_date: date | None = None,
    ) -> InstrumentModel:
        """Transition instrument lifecycle state safely and log immutable audit history."""
        clean_status = lifecycle_status.strip().upper()
        if clean_status not in VALID_LIFECYCLE_STATUSES:
            raise DomainValidationError(
                f"Invalid lifecycle_status {lifecycle_status!r}; expected one of "
                f"{sorted(VALID_LIFECYCLE_STATUSES)}."
            )
        clean_reason = reason.strip()
        if not clean_reason:
            raise DomainValidationError("Lifecycle status change requires a non-empty reason.")

        model = self.get_instrument(session, instrument_id)
        eff_date = effective_date or datetime.now(UTC).date()
        model.lifecycle_status = clean_status
        if clean_status in NON_TRADABLE_LIFECYCLE_STATUSES:
            model.is_active = False
            if clean_status in {"DELISTED", "MERGED"} and model.delisted_at is None:
                model.delisted_at = datetime.now(UTC)
        else:
            model.is_active = True
            model.delisted_at = None

        session.add(
            InstrumentSymbolHistoryModel(
                instrument_id=model.id,
                exchange=model.exchange,
                old_symbol=model.symbol,
                new_symbol=model.symbol,
                effective_date=eff_date,
                change_reason=f"LIFECYCLE:{clean_status} - {clean_reason}"[:128],
                source=source.strip() or "manual-operator",
                recorded_at=datetime.now(UTC),
            )
        )
        session.flush()
        return model

    def rename_instrument_symbol(
        self,
        session: Session,
        instrument_id: uuid.UUID,
        *,
        new_symbol: str,
        effective_date: date,
        reason: str,
        source: str = "manual-operator",
    ) -> InstrumentModel:
        """Rename canonical symbol while appending an immutable symbol history transition record."""
        clean_new = new_symbol.strip().upper()
        if not clean_new:
            raise DomainValidationError("new_symbol cannot be empty.")
        clean_reason = reason.strip()
        if not clean_reason:
            raise DomainValidationError("Symbol rename requires a non-empty reason.")

        model = self.get_instrument(session, instrument_id)
        if clean_new == model.symbol:
            raise DomainValidationError("new_symbol must differ from current symbol.")
        conflict = self.find_by_exchange_symbol(session, model.exchange, clean_new)
        if conflict is not None and conflict.id != model.id:
            raise ConflictError(
                f"Cannot rename: target symbol '{model.exchange}:{clean_new}' already exists.",
                code="DUPLICATE_INSTRUMENT",
            )

        old_sym = model.symbol
        model.symbol = clean_new
        session.add(
            InstrumentSymbolHistoryModel(
                instrument_id=model.id,
                exchange=model.exchange,
                old_symbol=old_sym,
                new_symbol=clean_new,
                effective_date=effective_date,
                change_reason=clean_reason[:128],
                source=source.strip() or "manual-operator",
                recorded_at=datetime.now(UTC),
            )
        )
        session.flush()
        return model

    def list_symbol_history(
        self,
        session: Session,
        instrument_id: uuid.UUID,
        *,
        limit: int = 100,
    ) -> list[InstrumentSymbolHistoryModel]:
        """List chronological symbol rename and lifecycle audit records for an instrument."""
        self.get_instrument(session, instrument_id)
        stmt = (
            select(InstrumentSymbolHistoryModel)
            .where(InstrumentSymbolHistoryModel.instrument_id == instrument_id)
            .order_by(
                InstrumentSymbolHistoryModel.effective_date.desc(),
                InstrumentSymbolHistoryModel.recorded_at.desc(),
            )
            .limit(limit)
        )
        return list(session.execute(stmt).scalars().all())

    def add_provider_mapping(
        self,
        session: Session,
        *,
        instrument_id: uuid.UUID,
        provider: str,
        provider_symbol: str,
        provider_exchange: str | None = None,
        effective_from: date | None = None,
        effective_to: date | None = None,
        is_primary: bool = True,
        notes: str = "",
    ) -> InstrumentProviderMappingModel:
        """Register an explicit provider symbol mapping preventing cross-exchange collisions."""
        self.get_instrument(session, instrument_id)
        clean_provider = provider.strip().lower()
        clean_sym = provider_symbol.strip()
        if not clean_provider or not clean_sym:
            raise DomainValidationError("provider and provider_symbol must be non-empty.")
        eff_from = effective_from or date(2000, 1, 1)
        if effective_to is not None and effective_to < eff_from:
            raise DomainValidationError("effective_to cannot precede effective_from.")

        existing_active = list(
            session.execute(
                select(InstrumentProviderMappingModel).where(
                    InstrumentProviderMappingModel.provider == clean_provider,
                    InstrumentProviderMappingModel.provider_symbol == clean_sym,
                    InstrumentProviderMappingModel.is_active.is_(True),
                )
            )
            .scalars()
            .all()
        )
        for row in existing_active:
            if row.instrument_id != instrument_id and (
                row.effective_to is None or row.effective_to >= eff_from
            ):
                raise ConflictError(
                    f"Provider symbol '{clean_provider}:{clean_sym}' is already mapped to "
                    f"another instrument ({row.instrument_id}).",
                    code="PROVIDER_SYMBOL_COLLISION",
                )

        mapping = InstrumentProviderMappingModel(
            instrument_id=instrument_id,
            provider=clean_provider,
            provider_symbol=clean_sym,
            provider_exchange=provider_exchange.strip().upper() if provider_exchange else None,
            effective_from=eff_from,
            effective_to=effective_to,
            is_active=True,
            is_primary=is_primary,
            notes=notes.strip()[:255],
            created_at=datetime.now(UTC),
        )
        session.add(mapping)
        try:
            session.flush()
        except IntegrityError as exc:
            raise ConflictError(
                f"Duplicate provider mapping for '{clean_provider}:{clean_sym}' "
                f"effective {eff_from.isoformat()}.",
                code="DUPLICATE_PROVIDER_MAPPING",
            ) from exc
        return mapping

    def list_provider_mappings(
        self,
        session: Session,
        *,
        instrument_id: uuid.UUID | None = None,
        provider: str | None = None,
        active_only: bool = True,
        limit: int = 100,
    ) -> list[InstrumentProviderMappingModel]:
        """List explicit provider symbol mappings with optional filters."""
        stmt = select(InstrumentProviderMappingModel)
        if instrument_id is not None:
            stmt = stmt.where(InstrumentProviderMappingModel.instrument_id == instrument_id)
        if provider is not None:
            stmt = stmt.where(InstrumentProviderMappingModel.provider == provider.strip().lower())
        if active_only:
            stmt = stmt.where(InstrumentProviderMappingModel.is_active.is_(True))
        stmt = stmt.order_by(
            InstrumentProviderMappingModel.provider,
            InstrumentProviderMappingModel.provider_symbol,
        ).limit(limit)
        return list(session.execute(stmt).scalars().all())

    def resolve_provider_symbol(
        self,
        session: Session,
        *,
        provider: str,
        provider_symbol: str,
        as_of_date: date | None = None,
    ) -> tuple[InstrumentModel, InstrumentProviderMappingModel]:
        """Resolve an external vendor symbol deterministically to a canonical instrument."""
        clean_provider = provider.strip().lower()
        clean_sym = provider_symbol.strip()
        stmt = select(InstrumentProviderMappingModel).where(
            InstrumentProviderMappingModel.provider == clean_provider,
            InstrumentProviderMappingModel.provider_symbol == clean_sym,
            InstrumentProviderMappingModel.is_active.is_(True),
        )
        candidates = list(session.execute(stmt).scalars().all())
        if as_of_date is not None:
            candidates = [
                c
                for c in candidates
                if c.effective_from <= as_of_date
                and (c.effective_to is None or as_of_date <= c.effective_to)
            ]
        if not candidates:
            raise ResourceNotFoundError(
                f"No active provider mapping found for '{clean_provider}:{clean_sym}'."
            )
        if len({c.instrument_id for c in candidates}) > 1:
            raise ConflictError(
                f"Ambiguous active mappings for '{clean_provider}:{clean_sym}'.",
                code="AMBIGUOUS_PROVIDER_MAPPING",
            )
        chosen = sorted(candidates, key=lambda c: c.effective_from, reverse=True)[0]
        return self.get_instrument(session, chosen.instrument_id), chosen

    def deactivate_provider_mapping(
        self,
        session: Session,
        mapping_id: uuid.UUID,
        *,
        effective_to: date | None = None,
    ) -> InstrumentProviderMappingModel:
        """Retire a provider mapping cleanly without deleting historical provenance."""
        mapping = session.get(InstrumentProviderMappingModel, mapping_id)
        if mapping is None:
            raise ResourceNotFoundError(f"Provider mapping '{mapping_id}' not found.")
        mapping.is_active = False
        if effective_to is not None:
            if effective_to < mapping.effective_from:
                raise DomainValidationError("effective_to cannot precede effective_from.")
            mapping.effective_to = effective_to
        session.flush()
        return mapping

    def update_sector_classification(
        self,
        session: Session,
        instrument_id: uuid.UUID,
        *,
        sector: str | None = None,
        industry: str | None = None,
    ) -> InstrumentModel:
        """Explicitly set or clear instrument sector and industry metadata."""
        inst = self.get_instrument(session, instrument_id)
        inst.sector = sector.strip().upper() if sector and sector.strip() else None
        inst.industry = industry.strip().upper() if industry and industry.strip() else None
        session.flush()
        return inst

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
            lifecycle_status=model.lifecycle_status,
            underlying_symbol=model.underlying_symbol,
            expiry_date=model.expiry_date,
            strike_price=model.strike_price,
            option_type=model.option_type,
            delisted_at=model.delisted_at,
        )
