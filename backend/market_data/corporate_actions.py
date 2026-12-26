"""Canonical instrument corporate actions, adjusted series, and reconciliation diagnostics."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
import uuid
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.core.exceptions import ConflictError, DomainValidationError, ResourceNotFoundError
from backend.core.money import ZERO
from backend.market_data.ingestion import SUPPORTED_BAR_TIMEFRAMES, _ensure_utc
from backend.market_data.instruments import InstrumentService
from backend.storage.models.market_data import (
    DataQualityEventModel,
    InstrumentCorporateActionModel,
    OhlcvBarModel,
)

VALID_CA_ACTION_TYPES: frozenset[str] = frozenset(
    {"SPLIT", "BONUS", "DIVIDEND", "RIGHTS", "SYMBOL_CHANGE", "MERGER", "DELISTING"}
)
VALID_CA_VERIFICATION_STATUSES: frozenset[str] = frozenset(
    {"UNVERIFIED_MANUAL", "USER_ATTESTED", "VERIFIED"}
)
# Fail closed: no unverified automated claim may be promoted to VERIFIED.
SUPPORTED_CA_VERIFICATION_METHODS: frozenset[str] = frozenset()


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
class CorporateActionDiscrepancy:
    """Diagnostic discrepancy between persisted bars and canonical corporate actions."""

    discrepancy_type: str
    severity: str
    bar_timestamp: datetime | None
    local_date: date
    summary: str
    details: dict[str, object]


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
        ratio: Decimal = Decimal("1"),
        cash_amount: Decimal = ZERO,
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
        if ratio <= ZERO:
            raise DomainValidationError("Corporate action ratio must be strictly positive.")
        if cash_amount < ZERO:
            raise DomainValidationError("Corporate action cash_amount cannot be negative.")
        if clean_type in {"SPLIT", "BONUS"} and ratio == Decimal("1"):
            raise DomainValidationError(
                f"{clean_type} corporate action requires ratio != 1 "
                "(e.g., 2.0 for a 2-for-1 split / 1:1 bonus)."
            )
        if clean_type == "DIVIDEND" and cash_amount <= ZERO:
            raise DomainValidationError("DIVIDEND corporate action requires cash_amount > 0.")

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
                and existing_by_key.ratio == ratio
                and existing_by_key.cash_amount == cash_amount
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
            ratio=ratio,
            cash_amount=cash_amount,
            new_symbol=clean_new_sym,
            target_instrument_id=target_instrument_id,
            raw_payload_json=dict(raw_payload_json or {}),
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
        ).limit(limit)
        return list(session.execute(stmt).scalars().all())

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

    def compute_adjusted_series(
        self,
        session: Session,
        instrument_id: uuid.UUID,
        *,
        timeframe: str = "1d",
        start: datetime | None = None,
        end: datetime | None = None,
        include_dividends: bool = False,
        limit: int = 2000,
    ) -> tuple[list[AdjustedBarPoint], list[InstrumentCorporateActionModel]]:
        """Compute backward split/bonus/dividend-adjusted OHLCV series without altering raw bars."""
        clean_tf = timeframe.strip()
        if clean_tf not in SUPPORTED_BAR_TIMEFRAMES:
            raise DomainValidationError(f"Unsupported timeframe '{timeframe}'.")
        instrument = self._instruments.get_instrument(session, instrument_id)
        tz = ZoneInfo(instrument.timezone)

        stmt = select(OhlcvBarModel).where(
            OhlcvBarModel.instrument_id == instrument.id,
            OhlcvBarModel.timeframe == clean_tf,
        )
        if start is not None:
            stmt = stmt.where(OhlcvBarModel.bar_timestamp >= _ensure_utc(start))
        if end is not None:
            stmt = stmt.where(OhlcvBarModel.bar_timestamp <= _ensure_utc(end))
        stmt = stmt.order_by(OhlcvBarModel.bar_timestamp.asc()).limit(limit)
        raw_bars = list(session.execute(stmt).scalars().all())

        actions = self.list_actions(session, instrument_id=instrument.id, limit=500)
        adj_actions = [
            ca
            for ca in actions
            if ca.action_type in {"SPLIT", "BONUS", "RIGHTS"}
            or (include_dividends and ca.action_type == "DIVIDEND")
        ]

        # Build backward factors from chronologically ordered bars
        bar_dates = [_ensure_utc(b.bar_timestamp).astimezone(tz).date() for b in raw_bars]
        points: list[AdjustedBarPoint] = []
        for idx, bar in enumerate(raw_bars):
            b_date = bar_dates[idx]
            factor = Decimal("1")
            for ca in adj_actions:
                if b_date >= ca.ex_date:
                    continue
                if ca.action_type in {"SPLIT", "BONUS", "RIGHTS"}:
                    factor = factor / ca.ratio
                elif include_dividends and ca.action_type == "DIVIDEND":
                    # Standard proportional dividend adjustment relative to last pre-ex-date close
                    pre_close: Decimal | None = None
                    for prev_idx in range(len(raw_bars) - 1, -1, -1):
                        if bar_dates[prev_idx] < ca.ex_date:
                            pre_close = raw_bars[prev_idx].close
                            break
                    if pre_close is not None and pre_close > ca.cash_amount:
                        factor = factor * ((pre_close - ca.cash_amount) / pre_close)

            quantized_factor = factor.quantize(Decimal("0.00000001"))
            points.append(
                AdjustedBarPoint(
                    bar_timestamp=_ensure_utc(bar.bar_timestamp),
                    local_date=b_date,
                    raw_open=bar.open,
                    raw_high=bar.high,
                    raw_low=bar.low,
                    raw_close=bar.close,
                    raw_volume=bar.volume,
                    adjusted_open=(bar.open * factor).quantize(Decimal("0.00000001")),
                    adjusted_high=(bar.high * factor).quantize(Decimal("0.00000001")),
                    adjusted_low=(bar.low * factor).quantize(Decimal("0.00000001")),
                    adjusted_close=(bar.close * factor).quantize(Decimal("0.00000001")),
                    adjusted_volume=(
                        (bar.volume / factor).quantize(Decimal("0.00000001"))
                        if factor > ZERO
                        else bar.volume
                    ),
                    adjustment_factor=quantized_factor,
                )
            )
        return points, adj_actions

    def reconcile_bars_with_corporate_actions(
        self,
        session: Session,
        instrument_id: uuid.UUID,
        *,
        timeframe: str = "1d",
        discontinuity_threshold: Decimal = Decimal("0.25"),
        persist_events: bool = True,
        limit: int = 2000,
    ) -> list[CorporateActionDiscrepancy]:
        """Detect unadjusted overnight splits/gaps or missing/unverified CA records."""
        instrument = self._instruments.get_instrument(session, instrument_id)
        tz = ZoneInfo(instrument.timezone)
        bars = list(
            session.execute(
                select(OhlcvBarModel)
                .where(
                    OhlcvBarModel.instrument_id == instrument.id,
                    OhlcvBarModel.timeframe == timeframe.strip(),
                )
                .order_by(OhlcvBarModel.bar_timestamp.asc())
                .limit(limit)
            )
            .scalars()
            .all()
        )
        actions = self.list_actions(session, instrument_id=instrument.id, limit=500)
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
                    if ca.verification_status == "UNVERIFIED_MANUAL":
                        discrepancies.append(
                            CorporateActionDiscrepancy(
                                discrepancy_type="UNVERIFIED_CORPORATE_ACTION",
                                severity="INFO",
                                bar_timestamp=_ensure_utc(curr_bar.bar_timestamp),
                                local_date=curr_date,
                                summary=(
                                    f"{ca.action_type} on {ca.ex_date.isoformat()} has status "
                                    f"UNVERIFIED_MANUAL."
                                ),
                                details={"action_id": str(ca.id), "action_type": ca.action_type},
                            )
                        )

        if persist_events and discrepancies:
            session.flush()
        return discrepancies
