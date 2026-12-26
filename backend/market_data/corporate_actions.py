"""Canonical instrument corporate actions, TERP rights/dividend adjustments, and diagnostics."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from decimal import Decimal
import uuid
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.core.domain import InstrumentSpec, MarketBar
from backend.core.exceptions import ConflictError, DomainValidationError, ResourceNotFoundError
from backend.core.money import ZERO, format_decimal
from backend.market_data.ingestion import SUPPORTED_BAR_TIMEFRAMES, _ensure_utc
from backend.market_data.instruments import InstrumentService
from backend.storage.models.market_data import (
    DataQualityEventModel,
    InstrumentCorporateActionModel,
    OhlcvBarModel,
)

CA_METHODOLOGY_VERSION = "PHASE8-CA-2.0"

VALID_CA_ACTION_TYPES: frozenset[str] = frozenset(
    {"SPLIT", "BONUS", "DIVIDEND", "RIGHTS", "SYMBOL_CHANGE", "MERGER", "DELISTING"}
)
PRICE_ADJUSTMENT_ACTION_TYPES: frozenset[str] = frozenset({"SPLIT", "BONUS", "RIGHTS", "DIVIDEND"})
VALID_CA_VERIFICATION_STATUSES: frozenset[str] = frozenset(
    {"UNVERIFIED_MANUAL", "USER_ATTESTED", "VERIFIED"}
)
VALID_CA_ELIGIBILITY_POLICIES: frozenset[str] = frozenset({"VERIFIED_ONLY", "INCLUDE_UNVERIFIED"})
VALID_CA_CUTOFF_MODES: frozenset[str] = frozenset({"CURRENT_RETROSPECTIVE", "POINT_IN_TIME"})
# Fail closed: no unverified automated claim may be promoted to VERIFIED.
SUPPORTED_CA_VERIFICATION_METHODS: frozenset[str] = frozenset()

# Deterministic same-date application order across multiple actions sharing an ex_date.
_SAME_DATE_ACTION_PRIORITY: dict[str, int] = {
    "SPLIT": 10,
    "BONUS": 20,
    "RIGHTS": 30,
    "DIVIDEND": 40,
}

PriorCloseResolver = Callable[[date], tuple[Decimal, datetime] | None]


@dataclass(frozen=True, slots=True)
class AdjustedBarPoint:
    """Backward-adjusted bar view alongside immutable raw OHLCV values."""

    bar_timestamp: datetime
    local_date: date
    raw_open: Decimal
    raw_high: Decimal
    raw_low: Decimal
    raw_close: Decimal
    raw_volume: Decimal
    adjusted_open: Decimal
    adjusted_high: Decimal
    adjusted_low: Decimal
    adjusted_close: Decimal
    adjusted_volume: Decimal
    adjustment_factor: Decimal


@dataclass(frozen=True, slots=True)
class AppliedCorporateActionRecord:
    """Audit record for an applied corporate action with exact mathematical metadata."""

    id: uuid.UUID
    action_type: str
    ex_date: date
    verification_status: str
    is_verified: bool
    source: str
    methodology: str
    single_event_factor: Decimal
    calculation_details: dict[str, object]


@dataclass(frozen=True, slots=True)
class ExcludedCorporateActionRecord:
    """Diagnostic record explaining why a corporate action was excluded by policy."""

    id: uuid.UUID
    action_type: str
    ex_date: date
    verification_status: str
    source: str
    reason: str


@dataclass(frozen=True, slots=True)
class UnavailableCorporateActionRecord:
    """Diagnostic record when an eligible corporate action cannot be mathematically computed."""

    id: uuid.UUID
    action_type: str
    ex_date: date
    verification_status: str
    reason_code: str
    summary: str
    details: dict[str, object]


@dataclass(frozen=True, slots=True)
class AdjustedSeriesResult:
    """Complete adjusted bar series with methodology, verification provenance, and diagnostics."""

    instrument_id: uuid.UUID
    timeframe: str
    eligibility_policy: str
    include_dividends: bool
    methodology_version: str
    cutoff_mode: str
    ca_cutoff_date: date | None
    is_point_in_time_safe: bool
    is_verified_adjustment: bool
    adjustment_available: bool
    applied_actions: tuple[AppliedCorporateActionRecord, ...]
    excluded_actions: tuple[ExcludedCorporateActionRecord, ...]
    unavailable_actions: tuple[UnavailableCorporateActionRecord, ...]
    warnings: tuple[str, ...]
    bars: tuple[AdjustedBarPoint, ...]


@dataclass(frozen=True, slots=True)
class CorporateActionDiscrepancy:
    """Diagnostic discrepancy between persisted bars and canonical corporate actions."""

    discrepancy_type: str
    severity: str
    bar_timestamp: datetime | None
    local_date: date
    summary: str
    details: dict[str, object]


def resolve_eligibility_policy(
    *,
    eligibility_policy: str = "VERIFIED_ONLY",
    include_unverified: bool = False,
) -> str:
    """Normalize explicit corporate-action eligibility policy without silent opt-in."""
    clean = eligibility_policy.strip().upper()
    if clean not in VALID_CA_ELIGIBILITY_POLICIES:
        raise DomainValidationError(
            f"Invalid corporate-action eligibility_policy {eligibility_policy!r}; "
            f"expected one of {sorted(VALID_CA_ELIGIBILITY_POLICIES)}."
        )
    if include_unverified:
        return "INCLUDE_UNVERIFIED"
    return clean


def resolve_ca_cutoff_mode(cutoff_mode: str = "CURRENT_RETROSPECTIVE") -> str:
    """Validate corporate-action point-in-time vs current-retrospective cutoff policy."""
    clean = cutoff_mode.strip().upper()
    if clean not in VALID_CA_CUTOFF_MODES:
        raise DomainValidationError(
            f"Invalid corporate-action cutoff_mode {cutoff_mode!r}; "
            f"expected one of {sorted(VALID_CA_CUTOFF_MODES)}."
        )
    return clean


class CorporateActionRegistryService:
    """Manages canonical instrument corporate actions, adjustments, and CA diagnostics."""

    def __init__(self, instrument_service: InstrumentService | None = None) -> None:
        self._instruments = instrument_service or InstrumentService()

    def record_action(
        self,
        session: Session,
        *,
        instrument_id: uuid.UUID,
        action_type: str,
        ex_date: date,
        ratio: Decimal | None = None,
        cash_amount: Decimal = ZERO,
        subscription_price: Decimal | None = None,
        rights_existing_shares: Decimal | None = None,
        rights_new_shares: Decimal | None = None,
        record_date: date | None = None,
        effective_date: date | None = None,
        new_symbol: str | None = None,
        target_instrument_id: uuid.UUID | None = None,
        raw_payload_json: dict[str, object] | None = None,
        source: str = "manual_operator",
        source_url: str | None = None,
        source_document_checksum: str | None = None,
        verification_status: str = "UNVERIFIED_MANUAL",
        verification_method: str | None = None,
        is_manual_override: bool = True,
        note: str = "",
        idempotency_key: str | None = None,
        apply_instrument_lifecycle: bool = False,
    ) -> InstrumentCorporateActionModel:
        """Record an immutable corporate action entry while preventing silent overwrites."""
        instrument = self._instruments.get_instrument(session, instrument_id)

        clean_type = action_type.strip().upper()
        if clean_type not in VALID_CA_ACTION_TYPES:
            raise DomainValidationError(
                f"Unsupported corporate action type {action_type!r}; expected one of "
                f"{sorted(VALID_CA_ACTION_TYPES)}."
            )
        if cash_amount < ZERO:
            raise DomainValidationError("Corporate action cash_amount cannot be negative.")
        if clean_type in {"SPLIT", "BONUS"} and (
            ratio is None or ratio <= ZERO or ratio == Decimal("1")
        ):
            raise DomainValidationError(
                f"{clean_type} corporate action requires ratio != 1 and > 0 "
                "(e.g., 2.0 for a 2-for-1 split / 1:1 bonus)."
            )
        if clean_type == "DIVIDEND" and cash_amount <= ZERO:
            raise DomainValidationError("DIVIDEND corporate action requires cash_amount > 0.")

        payload = dict(raw_payload_json or {})
        eff_ratio: Decimal
        if clean_type == "RIGHTS":
            if subscription_price is None or subscription_price <= ZERO:
                raise DomainValidationError(
                    "RIGHTS corporate action requires subscription_price > 0 for TERP calculation."
                )
            if (rights_existing_shares is None) != (rights_new_shares is None):
                raise DomainValidationError(
                    "Provide both rights_existing_shares (N) and rights_new_shares (R), or neither."
                )
            if rights_existing_shares is not None and rights_new_shares is not None:
                if rights_existing_shares <= ZERO or rights_new_shares <= ZERO:
                    raise DomainValidationError(
                        "rights_existing_shares and rights_new_shares must be strictly positive."
                    )
                derived_ratio = (rights_new_shares / rights_existing_shares).quantize(
                    Decimal("0.00000001")
                )
                if ratio is not None:
                    if ratio <= ZERO:
                        raise DomainValidationError(
                            "Corporate action ratio must be strictly positive."
                        )
                    if abs(ratio - derived_ratio) > Decimal("0.0001"):
                        raise DomainValidationError(
                            f"Provided ratio ({ratio}) does not match R/N ({derived_ratio})."
                        )
                eff_ratio = derived_ratio
                payload["rights_ratio_source"] = "SHARES_N_R"
            else:
                if ratio is None:
                    raise DomainValidationError(
                        "RIGHTS corporate action requires explicit rights_existing_shares (N) and "
                        "rights_new_shares (R), or an explicitly supplied positive R/N ratio; "
                        "1:1 ratio is never defaulted."
                    )
                if ratio <= ZERO:
                    raise DomainValidationError(
                        "RIGHTS corporate action ratio must be strictly positive."
                    )
                eff_ratio = ratio
                payload["rights_ratio_source"] = "EXPLICIT_RATIO"
        else:
            eff_ratio = Decimal("1") if ratio is None else ratio
            if eff_ratio <= ZERO:
                raise DomainValidationError("Corporate action ratio must be strictly positive.")
            if (
                subscription_price is not None
                or rights_existing_shares is not None
                or rights_new_shares is not None
            ):
                raise DomainValidationError(
                    "subscription_price, rights_existing_shares, and rights_new_shares are "
                    "valid only for RIGHTS corporate actions."
                )

        clean_new_sym = new_symbol.strip().upper() if new_symbol else None
        if clean_type == "SYMBOL_CHANGE" and not clean_new_sym:
            raise DomainValidationError("SYMBOL_CHANGE corporate action requires new_symbol.")
        if target_instrument_id is not None:
            self._instruments.get_instrument(session, target_instrument_id)

        clean_verif = verification_status.strip().upper()
        if clean_verif not in VALID_CA_VERIFICATION_STATUSES:
            raise DomainValidationError(f"Invalid verification_status {verification_status!r}.")
        if clean_verif == "VERIFIED" and (
            verification_method is None
            or verification_method not in SUPPORTED_CA_VERIFICATION_METHODS
        ):
            raise DomainValidationError(
                "Corporate actions cannot be marked VERIFIED without a supported external "
                "verification source; use UNVERIFIED_MANUAL or USER_ATTESTED."
            )

        clean_source = source.strip() or "manual_operator"
        eff_key = (
            idempotency_key.strip()
            if idempotency_key and idempotency_key.strip()
            else f"{instrument.id}:{clean_type}:{ex_date.isoformat()}"
        )

        existing_by_key = session.execute(
            select(InstrumentCorporateActionModel).where(
                InstrumentCorporateActionModel.idempotency_key == eff_key
            )
        ).scalar_one_or_none()
        if existing_by_key is not None:
            if (
                existing_by_key.instrument_id == instrument.id
                and existing_by_key.action_type == clean_type
                and existing_by_key.ex_date == ex_date
                and existing_by_key.ratio == eff_ratio
                and existing_by_key.cash_amount == cash_amount
                and existing_by_key.subscription_price == subscription_price
                and existing_by_key.rights_existing_shares == rights_existing_shares
                and existing_by_key.rights_new_shares == rights_new_shares
            ):
                return existing_by_key
            raise ConflictError(
                f"Corporate action idempotency key '{eff_key}' conflicts with existing terms.",
                code="CORPORATE_ACTION_CONFLICT",
            )

        existing_natural = session.execute(
            select(InstrumentCorporateActionModel).where(
                InstrumentCorporateActionModel.instrument_id == instrument.id,
                InstrumentCorporateActionModel.action_type == clean_type,
                InstrumentCorporateActionModel.ex_date == ex_date,
            )
        ).scalar_one_or_none()
        if existing_natural is not None:
            raise ConflictError(
                f"Conflicting {clean_type} corporate action already exists for "
                f"{instrument.exchange}:{instrument.symbol} on {ex_date.isoformat()}.",
                code="CORPORATE_ACTION_CONFLICT",
            )

        model = InstrumentCorporateActionModel(
            instrument_id=instrument.id,
            action_type=clean_type,
            ex_date=ex_date,
            record_date=record_date,
            effective_date=effective_date,
            ratio=eff_ratio,
            cash_amount=cash_amount,
            subscription_price=subscription_price,
            rights_existing_shares=rights_existing_shares,
            rights_new_shares=rights_new_shares,
            new_symbol=clean_new_sym,
            target_instrument_id=target_instrument_id,
            raw_payload_json=payload,
            source=clean_source[:128],
            source_url=source_url.strip()[:512] if source_url else None,
            source_document_checksum=(
                source_document_checksum.strip().lower() if source_document_checksum else None
            ),
            verification_status=clean_verif,
            is_manual_override=is_manual_override,
            note=note.strip()[:500],
            idempotency_key=eff_key[:128],
            created_at=datetime.now(UTC),
        )
        session.add(model)
        try:
            session.flush()
        except IntegrityError as exc:
            raise ConflictError(
                f"Duplicate or conflicting corporate action on {ex_date.isoformat()}.",
                code="CORPORATE_ACTION_CONFLICT",
            ) from exc

        if apply_instrument_lifecycle:
            eff = effective_date or ex_date
            if clean_type == "SYMBOL_CHANGE" and clean_new_sym:
                self._instruments.rename_instrument_symbol(
                    session,
                    instrument.id,
                    new_symbol=clean_new_sym,
                    effective_date=eff,
                    reason=f"CA SYMBOL_CHANGE ({note or clean_source})",
                    source=clean_source,
                )
            elif clean_type in {"DELISTING", "MERGER"}:
                target_status = "DELISTED" if clean_type == "DELISTING" else "MERGED"
                self._instruments.update_lifecycle_status(
                    session,
                    instrument.id,
                    lifecycle_status=target_status,
                    reason=f"CA {clean_type} ({note or clean_source})",
                    source=clean_source,
                    effective_date=eff,
                )

        return model

    def list_actions(
        self,
        session: Session,
        *,
        instrument_id: uuid.UUID | None = None,
        action_type: str | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
        limit: int = 200,
    ) -> list[InstrumentCorporateActionModel]:
        """List persisted instrument corporate actions ordered chronologically by ex-date."""
        stmt = select(InstrumentCorporateActionModel)
        if instrument_id is not None:
            stmt = stmt.where(InstrumentCorporateActionModel.instrument_id == instrument_id)
        if action_type is not None:
            clean_type = action_type.strip().upper()
            if clean_type not in VALID_CA_ACTION_TYPES:
                raise DomainValidationError(f"Unsupported action_type {action_type!r}.")
            stmt = stmt.where(InstrumentCorporateActionModel.action_type == clean_type)
        if start_date is not None:
            stmt = stmt.where(InstrumentCorporateActionModel.ex_date >= start_date)
        if end_date is not None:
            stmt = stmt.where(InstrumentCorporateActionModel.ex_date <= end_date)
        stmt = stmt.order_by(
            InstrumentCorporateActionModel.ex_date.asc(),
            InstrumentCorporateActionModel.created_at.asc(),
            InstrumentCorporateActionModel.id.asc(),
        ).limit(limit)
        return list(session.execute(stmt).scalars().all())

    def fetch_actions_for_window(
        self,
        session: Session,
        instrument_id: uuid.UUID,
        *,
        min_ex_date: date | None = None,
        max_ex_date: date | None = None,
    ) -> list[InstrumentCorporateActionModel]:
        """Load complete date-filtered corporate action history without arbitrary row caps."""
        stmt = select(InstrumentCorporateActionModel).where(
            InstrumentCorporateActionModel.instrument_id == instrument_id
        )
        if min_ex_date is not None:
            stmt = stmt.where(InstrumentCorporateActionModel.ex_date > min_ex_date)
        if max_ex_date is not None:
            stmt = stmt.where(InstrumentCorporateActionModel.ex_date <= max_ex_date)
        stmt = stmt.order_by(
            InstrumentCorporateActionModel.ex_date.asc(),
            InstrumentCorporateActionModel.created_at.asc(),
            InstrumentCorporateActionModel.id.asc(),
        )
        rows = list(session.execute(stmt).scalars().all())
        rows.sort(
            key=lambda ca: (
                ca.ex_date,
                _SAME_DATE_ACTION_PRIORITY.get(ca.action_type, 99),
                _ensure_utc(ca.created_at),
                str(ca.id),
            )
        )
        return rows

    def attest_action(
        self,
        session: Session,
        action_id: uuid.UUID,
        *,
        verification_status: str,
        note: str | None = None,
        source_document_checksum: str | None = None,
    ) -> InstrumentCorporateActionModel:
        """Update manual attestation status while refusing unverified VERIFIED promotion."""
        model = session.get(InstrumentCorporateActionModel, action_id)
        if model is None:
            raise ResourceNotFoundError(f"Corporate action '{action_id}' not found.")
        clean_verif = verification_status.strip().upper()
        if clean_verif not in VALID_CA_VERIFICATION_STATUSES:
            raise DomainValidationError(f"Invalid verification_status {verification_status!r}.")
        if clean_verif == "VERIFIED":
            raise DomainValidationError(
                "Corporate actions cannot be promoted to VERIFIED without an external "
                "verified source."
            )
        model.verification_status = clean_verif
        if note is not None:
            model.note = note.strip()[:500]
        if source_document_checksum is not None:
            model.source_document_checksum = source_document_checksum.strip().lower()
        session.flush()
        return model

    def resolve_ohlcv_prior_close(
        self,
        session: Session,
        *,
        instrument_id: uuid.UUID,
        timeframe: str,
        ex_date: date,
        timezone_name: str,
    ) -> tuple[Decimal, datetime] | None:
        """Fetch latest valid close strictly before ex_date independent of query window."""
        tz = ZoneInfo(timezone_name)
        ex_midnight_utc = datetime.combine(ex_date, time(0, 0), tzinfo=tz).astimezone(UTC)
        # Filter strictly < ex_date midnight in SQL so high-frequency intraday bars on ex_date
        # never crowd out the previous trading day's final bar.
        candidates = list(
            session.execute(
                select(OhlcvBarModel)
                .where(
                    OhlcvBarModel.instrument_id == instrument_id,
                    OhlcvBarModel.timeframe == timeframe,
                    OhlcvBarModel.bar_timestamp < ex_midnight_utc,
                    OhlcvBarModel.close > ZERO,
                )
                .order_by(OhlcvBarModel.bar_timestamp.desc())
                .limit(5)
            )
            .scalars()
            .all()
        )
        for row in candidates:
            ts_utc = _ensure_utc(row.bar_timestamp)
            if ts_utc.astimezone(tz).date() < ex_date and row.close > ZERO:
                return row.close, ts_utc
        return None

    def adjust_market_bars(
        self,
        session: Session,
        *,
        spec: InstrumentSpec,
        instrument_id: uuid.UUID,
        timeframe: str,
        bars: Sequence[MarketBar],
        include_dividends: bool = False,
        eligibility_policy: str = "VERIFIED_ONLY",
        include_unverified: bool = False,
        cutoff_mode: str = "CURRENT_RETROSPECTIVE",
        ca_cutoff_date: date | None = None,
        prior_close_resolver: PriorCloseResolver | None = None,
    ) -> AdjustedSeriesResult:
        """Apply eligible historical adjustments onto raw bars without mutating raw values."""
        clean_tf = timeframe.strip()
        if clean_tf not in SUPPORTED_BAR_TIMEFRAMES:
            raise DomainValidationError(f"Unsupported timeframe '{timeframe}'.")
        policy = resolve_eligibility_policy(
            eligibility_policy=eligibility_policy,
            include_unverified=include_unverified,
        )
        clean_cutoff_mode = resolve_ca_cutoff_mode(cutoff_mode)
        tz = ZoneInfo(spec.timezone)
        resolver = prior_close_resolver or (
            lambda d: self.resolve_ohlcv_prior_close(
                session,
                instrument_id=instrument_id,
                timeframe=clean_tf,
                ex_date=d,
                timezone_name=spec.timezone,
            )
        )

        ordered_bars = sorted(bars, key=lambda b: _ensure_utc(b.timestamp))
        if not ordered_bars:
            return AdjustedSeriesResult(
                instrument_id=instrument_id,
                timeframe=clean_tf,
                eligibility_policy=policy,
                include_dividends=include_dividends,
                methodology_version=CA_METHODOLOGY_VERSION,
                cutoff_mode=clean_cutoff_mode,
                ca_cutoff_date=ca_cutoff_date,
                is_point_in_time_safe=True,
                is_verified_adjustment=True,
                adjustment_available=True,
                applied_actions=(),
                excluded_actions=(),
                unavailable_actions=(),
                warnings=(),
                bars=(),
            )

        bar_dates = [_ensure_utc(b.timestamp).astimezone(tz).date() for b in ordered_bars]
        min_bar_date = bar_dates[0]
        max_bar_date = bar_dates[-1]
        effective_cutoff: date | None = (
            ca_cutoff_date
            if ca_cutoff_date is not None
            else (max_bar_date if clean_cutoff_mode == "POINT_IN_TIME" else None)
        )

        all_candidate_actions = self.fetch_actions_for_window(
            session,
            instrument_id,
            min_ex_date=min_bar_date,
        )
        relevant_actions = [
            ca
            for ca in all_candidate_actions
            if ca.action_type in {"SPLIT", "BONUS", "RIGHTS"}
            or (include_dividends and ca.action_type == "DIVIDEND")
        ]

        applied_records: list[AppliedCorporateActionRecord] = []
        excluded_records: list[ExcludedCorporateActionRecord] = []
        unavailable_records: list[UnavailableCorporateActionRecord] = []
        warnings: list[str] = []

        # Track whether all relevant adjustments succeeded mathematically
        adjustment_available = True
        used_unverified = False

        # Precompute single-event factors and metadata cleanly (never per-bar duplicated DB queries)
        event_factors: list[tuple[date, Decimal]] = []

        # Check same-date mixed actions for explicit operational warning
        actions_by_date: dict[date, list[InstrumentCorporateActionModel]] = {}
        for ca in relevant_actions:
            if effective_cutoff is not None and ca.ex_date > effective_cutoff:
                continue
            actions_by_date.setdefault(ca.ex_date, []).append(ca)
        for ex_d, same_day_list in sorted(actions_by_date.items()):
            if len(same_day_list) > 1:
                warnings.append(
                    f"Multiple corporate actions share ex_date {ex_d.isoformat()} "
                    f"({[c.action_type for c in same_day_list]}); applied deterministically in "
                    "SPLIT -> BONUS -> RIGHTS -> DIVIDEND order."
                )

        for ca in relevant_actions:
            if effective_cutoff is not None and ca.ex_date > effective_cutoff:
                reason = (
                    f"Excluded future {ca.action_type} on {ca.ex_date.isoformat()} beyond "
                    f"point-in-time cutoff {effective_cutoff.isoformat()} "
                    f"(cutoff_mode={clean_cutoff_mode})."
                )
                excluded_records.append(
                    ExcludedCorporateActionRecord(
                        id=ca.id,
                        action_type=ca.action_type,
                        ex_date=ca.ex_date,
                        verification_status=ca.verification_status,
                        source=ca.source,
                        reason=reason,
                    )
                )
                warnings.append(reason)
                continue

            is_verified = ca.verification_status == "VERIFIED"
            if policy == "VERIFIED_ONLY" and not is_verified:
                reason = (
                    f"Excluded {ca.action_type} on {ca.ex_date.isoformat()} under VERIFIED_ONLY "
                    f"policy (status={ca.verification_status})."
                )
                excluded_records.append(
                    ExcludedCorporateActionRecord(
                        id=ca.id,
                        action_type=ca.action_type,
                        ex_date=ca.ex_date,
                        verification_status=ca.verification_status,
                        source=ca.source,
                        reason=reason,
                    )
                )
                warnings.append(reason)
                continue

            if not is_verified:
                used_unverified = True

            if ca.action_type in {"SPLIT", "BONUS"}:
                if ca.ratio <= ZERO:
                    adjustment_available = False
                    msg = (
                        f"{ca.action_type} on {ca.ex_date.isoformat()} has non-positive ratio "
                        f"{ca.ratio}; adjustment unavailable."
                    )
                    unavailable_records.append(
                        UnavailableCorporateActionRecord(
                            id=ca.id,
                            action_type=ca.action_type,
                            ex_date=ca.ex_date,
                            verification_status=ca.verification_status,
                            reason_code="INVALID_RATIO",
                            summary=msg,
                            details={"ratio": format_decimal(ca.ratio)},
                        )
                    )
                    warnings.append(msg)
                    continue
                single_factor = (Decimal("1") / ca.ratio).quantize(Decimal("0.00000001"))
                event_factors.append((ca.ex_date, single_factor))
                applied_records.append(
                    AppliedCorporateActionRecord(
                        id=ca.id,
                        action_type=ca.action_type,
                        ex_date=ca.ex_date,
                        verification_status=ca.verification_status,
                        is_verified=is_verified,
                        source=ca.source,
                        methodology="SPLIT_BONUS_RATIO",
                        single_event_factor=single_factor,
                        calculation_details={
                            "formula": "factor = 1 / ratio",
                            "ratio": format_decimal(ca.ratio),
                            "single_event_factor": format_decimal(single_factor),
                        },
                    )
                )
            elif ca.action_type == "RIGHTS":
                sub_price = ca.subscription_price
                if sub_price is None or sub_price <= ZERO:
                    adjustment_available = False
                    msg = (
                        f"RIGHTS on {ca.ex_date.isoformat()} lacks valid subscription_price; "
                        "TERP adjustment unavailable."
                    )
                    unavailable_records.append(
                        UnavailableCorporateActionRecord(
                            id=ca.id,
                            action_type=ca.action_type,
                            ex_date=ca.ex_date,
                            verification_status=ca.verification_status,
                            reason_code="MISSING_RIGHTS_SUBSCRIPTION_PRICE",
                            summary=msg,
                            details={
                                "subscription_price": (
                                    format_decimal(sub_price) if sub_price is not None else None
                                ),
                            },
                        )
                    )
                    warnings.append(msg)
                    continue

                raw_meta = ca.raw_payload_json if isinstance(ca.raw_payload_json, dict) else {}
                rights_ratio_source: str | None = None
                n_shares: Decimal | None = None
                r_shares: Decimal | None = None
                if (
                    ca.rights_existing_shares is not None
                    and ca.rights_new_shares is not None
                    and ca.rights_existing_shares > ZERO
                    and ca.rights_new_shares > ZERO
                ):
                    n_shares = ca.rights_existing_shares
                    r_shares = ca.rights_new_shares
                    rights_ratio_source = "SHARES_N_R"
                elif (
                    ca.rights_existing_shares is None
                    and ca.rights_new_shares is None
                    and raw_meta.get("rights_ratio_source") == "EXPLICIT_RATIO"
                    and ca.ratio > ZERO
                ):
                    n_shares = Decimal("1")
                    r_shares = ca.ratio
                    rights_ratio_source = "EXPLICIT_RATIO"

                if n_shares is None or r_shares is None or rights_ratio_source is None:
                    adjustment_available = False
                    msg = (
                        f"RIGHTS on {ca.ex_date.isoformat()} lacks explicit share counts (N, R) "
                        "or explicitly attested R/N ratio; TERP withheld without inventing 1:1."
                    )
                    unavailable_records.append(
                        UnavailableCorporateActionRecord(
                            id=ca.id,
                            action_type=ca.action_type,
                            ex_date=ca.ex_date,
                            verification_status=ca.verification_status,
                            reason_code="MISSING_RIGHTS_RATIO",
                            summary=msg,
                            details={
                                "rights_existing_shares": (
                                    format_decimal(ca.rights_existing_shares)
                                    if ca.rights_existing_shares is not None
                                    else None
                                ),
                                "rights_new_shares": (
                                    format_decimal(ca.rights_new_shares)
                                    if ca.rights_new_shares is not None
                                    else None
                                ),
                                "recorded_ratio": format_decimal(ca.ratio),
                                "rights_ratio_source": raw_meta.get("rights_ratio_source"),
                            },
                        )
                    )
                    warnings.append(msg)
                    continue

                prior_pair = resolver(ca.ex_date)
                if prior_pair is None:
                    adjustment_available = False
                    msg = (
                        f"RIGHTS TERP unavailable on {ca.ex_date.isoformat()}: "
                        "no valid closing bar found strictly before ex_date."
                    )
                    unavailable_records.append(
                        UnavailableCorporateActionRecord(
                            id=ca.id,
                            action_type=ca.action_type,
                            ex_date=ca.ex_date,
                            verification_status=ca.verification_status,
                            reason_code="MISSING_PRE_EX_CLOSE",
                            summary=msg,
                            details={"ex_date": ca.ex_date.isoformat()},
                        )
                    )
                    warnings.append(msg)
                    continue

                prev_close, prev_ts = prior_pair
                terp = (prev_close * n_shares + sub_price * r_shares) / (n_shares + r_shares)
                single_factor = (terp / prev_close).quantize(Decimal("0.00000001"))
                if sub_price >= prev_close:
                    warnings.append(
                        f"RIGHTS on {ca.ex_date.isoformat()} has subscription_price ({sub_price}) "
                        f">= previous close ({prev_close}); TERP factor >= 1."
                    )
                event_factors.append((ca.ex_date, single_factor))
                applied_records.append(
                    AppliedCorporateActionRecord(
                        id=ca.id,
                        action_type=ca.action_type,
                        ex_date=ca.ex_date,
                        verification_status=ca.verification_status,
                        is_verified=is_verified,
                        source=ca.source,
                        methodology="RIGHTS_TERP",
                        single_event_factor=single_factor,
                        calculation_details={
                            "formula": "TERP = (P * N + S * R) / (N + R); factor = TERP / P",
                            "rights_ratio_source": rights_ratio_source,
                            "previous_close_P": format_decimal(prev_close),
                            "prior_bar_timestamp": prev_ts.isoformat(),
                            "existing_shares_N": format_decimal(n_shares),
                            "new_shares_R": format_decimal(r_shares),
                            "subscription_price_S": format_decimal(sub_price),
                            "terp": format_decimal(terp.quantize(Decimal("0.00000001"))),
                            "single_event_factor": format_decimal(single_factor),
                        },
                    )
                )
            elif ca.action_type == "DIVIDEND":
                if ca.cash_amount <= ZERO:
                    adjustment_available = False
                    msg = (
                        f"DIVIDEND on {ca.ex_date.isoformat()} has non-positive cash_amount "
                        f"{ca.cash_amount}; adjustment unavailable."
                    )
                    unavailable_records.append(
                        UnavailableCorporateActionRecord(
                            id=ca.id,
                            action_type=ca.action_type,
                            ex_date=ca.ex_date,
                            verification_status=ca.verification_status,
                            reason_code="INVALID_DIVIDEND_AMOUNT",
                            summary=msg,
                            details={"cash_amount": format_decimal(ca.cash_amount)},
                        )
                    )
                    warnings.append(msg)
                    continue

                prior_pair = resolver(ca.ex_date)
                if prior_pair is None:
                    adjustment_available = False
                    msg = (
                        f"DIVIDEND adjustment unavailable on {ca.ex_date.isoformat()}: "
                        "no valid closing bar found strictly before ex_date."
                    )
                    unavailable_records.append(
                        UnavailableCorporateActionRecord(
                            id=ca.id,
                            action_type=ca.action_type,
                            ex_date=ca.ex_date,
                            verification_status=ca.verification_status,
                            reason_code="MISSING_PRE_EX_CLOSE",
                            summary=msg,
                            details={"ex_date": ca.ex_date.isoformat()},
                        )
                    )
                    warnings.append(msg)
                    continue

                prev_close, prev_ts = prior_pair
                if ca.cash_amount >= prev_close:
                    adjustment_available = False
                    msg = (
                        f"DIVIDEND ({ca.cash_amount}) on {ca.ex_date.isoformat()} >= previous "
                        f"close ({prev_close}); proportional adjustment invalid and withheld."
                    )
                    unavailable_records.append(
                        UnavailableCorporateActionRecord(
                            id=ca.id,
                            action_type=ca.action_type,
                            ex_date=ca.ex_date,
                            verification_status=ca.verification_status,
                            reason_code="DIVIDEND_EXCEEDS_OR_EQUALS_CLOSE",
                            summary=msg,
                            details={
                                "previous_close_P": format_decimal(prev_close),
                                "prior_bar_timestamp": prev_ts.isoformat(),
                                "cash_amount_D": format_decimal(ca.cash_amount),
                            },
                        )
                    )
                    warnings.append(msg)
                    continue

                single_factor = ((prev_close - ca.cash_amount) / prev_close).quantize(
                    Decimal("0.00000001")
                )
                event_factors.append((ca.ex_date, single_factor))
                applied_records.append(
                    AppliedCorporateActionRecord(
                        id=ca.id,
                        action_type=ca.action_type,
                        ex_date=ca.ex_date,
                        verification_status=ca.verification_status,
                        is_verified=is_verified,
                        source=ca.source,
                        methodology="PROPORTIONAL_DIVIDEND",
                        single_event_factor=single_factor,
                        calculation_details={
                            "formula": "factor = (P - D) / P",
                            "previous_close_P": format_decimal(prev_close),
                            "prior_bar_timestamp": prev_ts.isoformat(),
                            "cash_dividend_D": format_decimal(ca.cash_amount),
                            "single_event_factor": format_decimal(single_factor),
                        },
                    )
                )

        if used_unverified:
            warnings.append(
                "Exploratory adjustment includes unverified or user-attested corporate actions "
                f"(eligibility_policy={policy}); not valid for verified production research."
            )

        points: list[AdjustedBarPoint] = []
        for idx, bar in enumerate(ordered_bars):
            b_date = bar_dates[idx]
            cumulative_factor = Decimal("1")
            for ex_d, ev_factor in event_factors:
                if b_date < ex_d:
                    cumulative_factor = cumulative_factor * ev_factor
            q_factor = cumulative_factor.quantize(Decimal("0.00000001"))
            points.append(
                AdjustedBarPoint(
                    bar_timestamp=_ensure_utc(bar.timestamp),
                    local_date=b_date,
                    raw_open=bar.open,
                    raw_high=bar.high,
                    raw_low=bar.low,
                    raw_close=bar.close,
                    raw_volume=bar.volume,
                    adjusted_open=(bar.open * cumulative_factor).quantize(Decimal("0.00000001")),
                    adjusted_high=(bar.high * cumulative_factor).quantize(Decimal("0.00000001")),
                    adjusted_low=(bar.low * cumulative_factor).quantize(Decimal("0.00000001")),
                    adjusted_close=(bar.close * cumulative_factor).quantize(Decimal("0.00000001")),
                    adjusted_volume=(
                        (bar.volume / cumulative_factor).quantize(Decimal("0.00000001"))
                        if cumulative_factor > ZERO
                        else bar.volume
                    ),
                    adjustment_factor=q_factor,
                )
            )

        used_post_range_action = any(a.ex_date > max_bar_date for a in applied_records)
        if clean_cutoff_mode == "CURRENT_RETROSPECTIVE" and used_post_range_action:
            warnings.append(
                "Retrospective chart adjustment includes corporate action(s) with ex_date after "
                f"last bar ({max_bar_date.isoformat()}); not point-in-time safe for research."
            )
        is_point_in_time_safe = not used_post_range_action and (
            clean_cutoff_mode == "POINT_IN_TIME"
            or effective_cutoff is not None
            or not used_post_range_action
        )
        is_verified_adjustment = (
            policy == "VERIFIED_ONLY" and not used_unverified and adjustment_available
        )
        return AdjustedSeriesResult(
            instrument_id=instrument_id,
            timeframe=clean_tf,
            eligibility_policy=policy,
            include_dividends=include_dividends,
            methodology_version=CA_METHODOLOGY_VERSION,
            cutoff_mode=clean_cutoff_mode,
            ca_cutoff_date=effective_cutoff,
            is_point_in_time_safe=is_point_in_time_safe,
            is_verified_adjustment=is_verified_adjustment,
            adjustment_available=adjustment_available,
            applied_actions=tuple(applied_records),
            excluded_actions=tuple(excluded_records),
            unavailable_actions=tuple(unavailable_records),
            warnings=tuple(warnings),
            bars=tuple(points),
        )

    def compute_adjusted_series(
        self,
        session: Session,
        instrument_id: uuid.UUID,
        *,
        timeframe: str = "1d",
        start: datetime | None = None,
        end: datetime | None = None,
        include_dividends: bool = False,
        eligibility_policy: str = "VERIFIED_ONLY",
        include_unverified: bool = False,
        cutoff_mode: str = "CURRENT_RETROSPECTIVE",
        ca_cutoff_date: date | None = None,
        limit: int | None = None,
    ) -> AdjustedSeriesResult:
        """Compute backward-adjusted OHLCV series without altering raw DB rows."""
        clean_tf = timeframe.strip()
        if clean_tf not in SUPPORTED_BAR_TIMEFRAMES:
            raise DomainValidationError(f"Unsupported timeframe '{timeframe}'.")
        instrument = self._instruments.get_instrument(session, instrument_id)
        spec = self._instruments.to_spec(instrument)

        stmt = select(OhlcvBarModel).where(
            OhlcvBarModel.instrument_id == instrument.id,
            OhlcvBarModel.timeframe == clean_tf,
        )
        if start is not None:
            stmt = stmt.where(OhlcvBarModel.bar_timestamp >= _ensure_utc(start))
        if end is not None:
            stmt = stmt.where(OhlcvBarModel.bar_timestamp <= _ensure_utc(end))
        stmt = stmt.order_by(OhlcvBarModel.bar_timestamp.asc())
        if limit is not None:
            stmt = stmt.limit(limit)
        raw_rows = list(session.execute(stmt).scalars().all())

        market_bars = [
            MarketBar(
                instrument=spec.instrument_id,
                timestamp=_ensure_utc(row.bar_timestamp),
                open=row.open,
                high=row.high,
                low=row.low,
                close=row.close,
                volume=row.volume,
            )
            for row in raw_rows
        ]
        return self.adjust_market_bars(
            session,
            spec=spec,
            instrument_id=instrument.id,
            timeframe=clean_tf,
            bars=market_bars,
            include_dividends=include_dividends,
            eligibility_policy=eligibility_policy,
            include_unverified=include_unverified,
            cutoff_mode=cutoff_mode,
            ca_cutoff_date=ca_cutoff_date,
        )

    def reconcile_bars_with_corporate_actions(
        self,
        session: Session,
        instrument_id: uuid.UUID,
        *,
        timeframe: str = "1d",
        discontinuity_threshold: Decimal = Decimal("0.25"),
        persist_events: bool = True,
        limit: int | None = None,
    ) -> list[CorporateActionDiscrepancy]:
        """Detect unadjusted overnight splits/gaps or missing/unverified CA records."""
        instrument = self._instruments.get_instrument(session, instrument_id)
        tz = ZoneInfo(instrument.timezone)
        stmt = (
            select(OhlcvBarModel)
            .where(
                OhlcvBarModel.instrument_id == instrument.id,
                OhlcvBarModel.timeframe == timeframe.strip(),
            )
            .order_by(OhlcvBarModel.bar_timestamp.asc())
        )
        if limit is not None:
            stmt = stmt.limit(limit)
        bars = list(session.execute(stmt).scalars().all())
        if len(bars) < 2:
            return []

        min_date = _ensure_utc(bars[0].bar_timestamp).astimezone(tz).date()
        max_date = _ensure_utc(bars[-1].bar_timestamp).astimezone(tz).date()
        actions = self.fetch_actions_for_window(
            session,
            instrument.id,
            min_ex_date=min_date,
            max_ex_date=max_date,
        )
        discrepancies: list[CorporateActionDiscrepancy] = []

        for idx in range(1, len(bars)):
            prev_bar = bars[idx - 1]
            curr_bar = bars[idx]
            if prev_bar.close <= ZERO:
                continue
            pct_move = abs(curr_bar.close - prev_bar.close) / prev_bar.close
            if pct_move < discontinuity_threshold:
                continue

            curr_date = _ensure_utc(curr_bar.bar_timestamp).astimezone(tz).date()
            prev_date = _ensure_utc(prev_bar.bar_timestamp).astimezone(tz).date()
            matching = [ca for ca in actions if prev_date < ca.ex_date <= curr_date]
            if not matching:
                summary = (
                    f"Detected {(pct_move * Decimal('100')).quantize(Decimal('0.01'))}% close move "
                    f"on {curr_date.isoformat()} ({prev_bar.close} -> {curr_bar.close}) "
                    "with no recorded corporate action."
                )
                item = CorporateActionDiscrepancy(
                    discrepancy_type="MISSING_CORPORATE_ACTION",
                    severity="WARNING",
                    bar_timestamp=_ensure_utc(curr_bar.bar_timestamp),
                    local_date=curr_date,
                    summary=summary,
                    details={
                        "prev_close": str(prev_bar.close),
                        "curr_close": str(curr_bar.close),
                        "pct_change": str(pct_move.quantize(Decimal("0.0001"))),
                    },
                )
                discrepancies.append(item)
                if persist_events:
                    session.add(
                        DataQualityEventModel(
                            instrument_id=instrument.id,
                            timeframe=timeframe.strip(),
                            provider=curr_bar.source,
                            ingestion_run_id=curr_bar.ingestion_run_id,
                            event_type="CA_PRICE_DISCONTINUITY",
                            severity="WARNING",
                            bar_timestamp=_ensure_utc(curr_bar.bar_timestamp),
                            summary=summary[:500],
                            details_json=item.details,
                            recorded_at=datetime.now(UTC),
                        )
                    )
            else:
                for ca in matching:
                    if ca.action_type in {"SPLIT", "BONUS"} and curr_bar.close > ZERO:
                        observed_ratio = prev_bar.close / curr_bar.close
                        rel_diff = abs(observed_ratio - ca.ratio) / ca.ratio
                        if rel_diff > Decimal("0.20") and not curr_bar.is_adjusted:
                            summary = (
                                f"Recorded {ca.action_type} ratio={ca.ratio} on {ca.ex_date} "
                                f"differs from observed raw drop ratio={observed_ratio:.2f}."
                            )
                            discrepancies.append(
                                CorporateActionDiscrepancy(
                                    discrepancy_type="RATIO_MISMATCH",
                                    severity="WARNING",
                                    bar_timestamp=_ensure_utc(curr_bar.bar_timestamp),
                                    local_date=curr_date,
                                    summary=summary,
                                    details={
                                        "recorded_ratio": str(ca.ratio),
                                        "observed_ratio": str(
                                            observed_ratio.quantize(Decimal("0.0001"))
                                        ),
                                    },
                                )
                            )
                    if ca.verification_status != "VERIFIED":
                        discrepancies.append(
                            CorporateActionDiscrepancy(
                                discrepancy_type="UNVERIFIED_CORPORATE_ACTION",
                                severity="INFO",
                                bar_timestamp=_ensure_utc(curr_bar.bar_timestamp),
                                local_date=curr_date,
                                summary=(
                                    f"{ca.action_type} on {ca.ex_date.isoformat()} has status "
                                    f"{ca.verification_status}."
                                ),
                                details={"action_id": str(ca.id), "action_type": ca.action_type},
                            )
                        )

        if persist_events and discrepancies:
            session.flush()
        return discrepancies
