"""Phase 12 exchange registry, symbol resolution, FX provenance, valuation & cross-market risk."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
import math
from typing import Any
import uuid

import numpy as np
from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from backend.backtesting.metrics import compute_periods_per_year
from backend.core.config import Settings
from backend.core.exceptions import DomainValidationError, ResourceNotFoundError
from backend.core.money import ZERO, format_decimal, round_money
from backend.execution.operations_report import (
    EOD_STATUS_VERIFIED,
    _validate_instrument_session_close,
)
from backend.market_data.calendars import (
    DEFAULT_CALENDAR_OVERRIDES,
    MarketCalendarService,
    validate_timezone_name,
)
from backend.market_data.ingestion import MarketDataIngestionService
from backend.market_data.instruments import NON_TRADABLE_LIFECYCLE_STATUSES
from backend.market_data.providers import build_default_provider_registry
from backend.portfolio.ledger import PortfolioAccountingService
from backend.risk.portfolio_intelligence import PortfolioIntelligenceService
from backend.storage.models.calendars import CalendarOverrideModel, TradingCalendarModel
from backend.storage.models.global_markets import (
    EXCHANGE_SUPPORT_TIERS,
    FX_VERIFICATION_STATUSES,
    ExchangeCorporateActionRuleModel,
    ExchangeRegistryModel,
    FxConversionAuditEventModel,
    FxRateModel,
)
from backend.storage.models.instruments import (
    InstrumentModel,
    InstrumentSymbolHistoryModel,
)
from backend.storage.models.market_data import DataQualityEventModel, OhlcvBarModel
from backend.storage.models.orders_and_audit import OrderFillModel, OrderModel
from backend.storage.models.portfolio import JournalEntryModel, PortfolioAccountModel

_PCT_HUNDRED = Decimal("100")
_VALUATION_TIMESTAMP_POLICY = "EXCHANGE_LOCAL_CLOSE_UTC_ALIGNED"

DEFAULT_EXCHANGE_SPECS: tuple[dict[str, Any], ...] = (
    {
        "code": "NSE",
        "canonical_name": "National Stock Exchange of India",
        "mic_code": "XNSE",
        "country_code": "IN",
        "market_region": "INDIA",
        "trading_currency": "INR",
        "timezone": "Asia/Kolkata",
        "calendar_code": "NSE_CASH",
        "trading_days": [0, 1, 2, 3, 4],
        "session_windows": {
            "open_local": "09:15",
            "close_local": "15:30",
            "special_sessions": "Supported via calendar_overrides (e.g., Diwali Muhurat)",
        },
        "supported_asset_classes": ["EQUITY", "ETF", "FUTURES", "OPTIONS"],
        "supported_timeframes": ["1m", "5m", "15m", "1h", "1d"],
        "settlement_cycle": "T+1",
        "settlement_conventions": {
            "cycle": "T+1",
            "short_selling": "PROHIBITED_BY_PLATFORM",
            "margin_leverage": "CASH_SETTLED_1X_ONLY",
        },
        "default_tick_size": Decimal("0.05"),
        "default_lot_size": Decimal("1"),
        "compatible_providers": ["local_csv", "nse_bhavcopy_csv", "stooq_eod"],
        "support_tier": "PRIMARY_SUPPORTED",
        "is_operationally_supported": True,
        "limitations": [
            "Real-time low-latency exchange feed requires broker/paid subscription; "
            "platform operates offline Bhavcopy/CSV and delayed free EOD feeds."
        ],
    },
    {
        "code": "BSE",
        "canonical_name": "BSE Limited",
        "mic_code": "XBOM",
        "country_code": "IN",
        "market_region": "INDIA",
        "trading_currency": "INR",
        "timezone": "Asia/Kolkata",
        "calendar_code": "BSE_CASH",
        "trading_days": [0, 1, 2, 3, 4],
        "session_windows": {"open_local": "09:15", "close_local": "15:30"},
        "supported_asset_classes": ["EQUITY", "ETF"],
        "supported_timeframes": ["1m", "5m", "15m", "1h", "1d"],
        "settlement_cycle": "T+1",
        "settlement_conventions": {"cycle": "T+1", "currency": "INR"},
        "default_tick_size": Decimal("0.01"),
        "default_lot_size": Decimal("1"),
        "compatible_providers": ["local_csv"],
        "support_tier": "RESEARCH_IMPORT_ONLY",
        "is_operationally_supported": False,
        "limitations": [
            "No built-in free BSE Bhavcopy feed or BSE-specific fee preset verified; "
            "research CSV import only."
        ],
    },
    {
        "code": "NYSE",
        "canonical_name": "New York Stock Exchange",
        "mic_code": "XNYS",
        "country_code": "US",
        "market_region": "GLOBAL",
        "trading_currency": "USD",
        "timezone": "America/New_York",
        "calendar_code": "NYSE_CASH",
        "trading_days": [0, 1, 2, 3, 4],
        "session_windows": {"open_local": "09:30", "close_local": "16:00", "dst": "US/Eastern"},
        "supported_asset_classes": ["EQUITY", "ETF"],
        "supported_timeframes": ["1d", "1h", "15m", "5m", "1m"],
        "settlement_cycle": "T+1",
        "settlement_conventions": {"cycle": "T+1", "currency": "USD"},
        "default_tick_size": Decimal("0.01"),
        "default_lot_size": Decimal("1"),
        "compatible_providers": ["local_csv", "stooq_eod"],
        "support_tier": "RESEARCH_IMPORT_ONLY",
        "is_operationally_supported": False,
        "limitations": [
            "Free real-time US market data is unavailable; Stooq provides delayed 1d EOD only "
            "(no SLA) and CSV supports research imports.",
            "Cross-currency valuation into non-USD accounts requires non-stale PIT FX rates.",
        ],
    },
    {
        "code": "NASDAQ",
        "canonical_name": "NASDAQ Stock Market",
        "mic_code": "XNAS",
        "country_code": "US",
        "market_region": "GLOBAL",
        "trading_currency": "USD",
        "timezone": "America/New_York",
        "calendar_code": "NASDAQ_CASH",
        "trading_days": [0, 1, 2, 3, 4],
        "session_windows": {"open_local": "09:30", "close_local": "16:00", "dst": "US/Eastern"},
        "supported_asset_classes": ["EQUITY", "ETF"],
        "supported_timeframes": ["1d", "1h", "15m", "5m", "1m"],
        "settlement_cycle": "T+1",
        "settlement_conventions": {"cycle": "T+1", "currency": "USD"},
        "default_tick_size": Decimal("0.01"),
        "default_lot_size": Decimal("1"),
        "compatible_providers": ["local_csv", "stooq_eod"],
        "support_tier": "RESEARCH_IMPORT_ONLY",
        "is_operationally_supported": False,
        "limitations": [
            "Free real-time NASDAQ data is unavailable; delayed 1d Stooq EOD & CSV import only."
        ],
    },
    {
        "code": "LSE",
        "canonical_name": "London Stock Exchange",
        "mic_code": "XLON",
        "country_code": "GB",
        "market_region": "GLOBAL",
        "trading_currency": "GBP",
        "timezone": "Europe/London",
        "calendar_code": "LSE_CASH",
        "trading_days": [0, 1, 2, 3, 4],
        "session_windows": {"open_local": "08:00", "close_local": "16:30", "dst": "GMT/BST"},
        "supported_asset_classes": ["EQUITY", "ETF"],
        "supported_timeframes": ["1d", "1h", "15m", "5m", "1m"],
        "settlement_cycle": "T+2",
        "settlement_conventions": {
            "cycle": "T+2",
            "currency": "GBP",
            "unit_warning": "Many UK quotes use GBX (pence); verify 100x scaling on import.",
        },
        "default_tick_size": Decimal("0.01"),
        "default_lot_size": Decimal("1"),
        "compatible_providers": ["local_csv", "stooq_eod"],
        "support_tier": "EXTENSIBLE_TEMPLATE",
        "is_operationally_supported": False,
        "limitations": [
            "GBP UK Stamp Duty Reserve Tax and GBX vs GBP normalization require explicit "
            "fee & calendar attestation prior to paper execution."
        ],
    },
    {
        "code": "FX",
        "canonical_name": "Global Spot FX Reference",
        "mic_code": "XXXX",
        "country_code": "GL",
        "market_region": "GLOBAL",
        "trading_currency": "USD",
        "timezone": "UTC",
        "calendar_code": "FX_24X5",
        "trading_days": [0, 1, 2, 3, 4],
        "session_windows": {"open_local": "00:00", "close_local": "23:59", "session": "24x5"},
        "supported_asset_classes": ["FX"],
        "supported_timeframes": ["1d", "1h", "15m"],
        "settlement_cycle": "T+2",
        "settlement_conventions": {"cycle": "T+2", "automatic_conversion": False},
        "default_tick_size": Decimal("0.0001"),
        "default_lot_size": Decimal("1"),
        "compatible_providers": ["local_csv", "stooq_eod"],
        "support_tier": "RESEARCH_IMPORT_ONLY",
        "is_operationally_supported": False,
        "limitations": [
            "Research/reference FX valuation only; automatic real-money FX conversion prohibited."
        ],
    },
)

DEFAULT_EXCHANGE_CA_RULES: tuple[dict[str, object], ...] = (
    {
        "exchange_code": "NSE",
        "action_type": "SPLIT",
        "settlement_basis": "T+1",
        "ex_date_convention": "EX_DATE_INDIA_SEBI",
        "price_adjustment_formula": "price_adj = raw_price / split_ratio",
        "tax_withholding_note": "India corporate action capital treatment; no cash tax.",
        "requires_manual_attestation": False,
        "validated": True,
        "notes": "NSE equity face-value split and sub-division rule.",
    },
    {
        "exchange_code": "NSE",
        "action_type": "BONUS",
        "settlement_basis": "T+1",
        "ex_date_convention": "EX_DATE_INDIA_SEBI",
        "price_adjustment_formula": "price_adj = raw_price / (1 + bonus_ratio)",
        "tax_withholding_note": "Bonus share issuance cost-basis allocation.",
        "requires_manual_attestation": True,
        "validated": True,
        "notes": "NSE bonus ratio mapped into ratio >= 1 share factor.",
    },
    {
        "exchange_code": "NYSE",
        "action_type": "DIVIDEND",
        "settlement_basis": "T+1",
        "ex_date_convention": "EX_DATE_FINRA_T1",
        "price_adjustment_formula": "total_return_adj = close + gross_dividend_per_share",
        "tax_withholding_note": (
            "US NRWT treaty withholding (15%/25%/30%) applies; track gross vs net."
        ),
        "requires_manual_attestation": True,
        "validated": False,
        "notes": (
            "Requires verified USD corporate action schedule; never reuses Indian TDS assumptions."
        ),
    },
    {
        "exchange_code": "NASDAQ",
        "action_type": "SPLIT",
        "settlement_basis": "T+1",
        "ex_date_convention": "EX_DATE_NASDAQ_T1",
        "price_adjustment_formula": "price_adj = raw_price / ratio",
        "tax_withholding_note": "US IRC Sec. 305 generally non-taxable for proportional splits.",
        "requires_manual_attestation": True,
        "validated": False,
        "notes": "Supports both forward (ratio > 1) and reverse (0 < ratio < 1) splits.",
    },
    {
        "exchange_code": "LSE",
        "action_type": "DIVIDEND",
        "settlement_basis": "T+2",
        "ex_date_convention": "EX_DATE_LSE_THURSDAY",
        "price_adjustment_formula": "total_return_adj = close + dividend_gbp (watch GBX/GBP)",
        "tax_withholding_note": (
            "UK dividend rules; verify GBP vs GBX (1/100 GBP) declaration unit."
        ),
        "requires_manual_attestation": True,
        "validated": False,
        "notes": "Template rule requiring manual unit & ex-date attestation.",
    },
)


def _ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _dec_str(value: Decimal | None) -> str | None:
    return format_decimal(value) if value is not None else None


@dataclass(frozen=True, slots=True)
class FxLookupResult:
    """Point-in-time FX lookup outcome with staleness & missing-rate fail-closed flags."""

    from_currency: str
    to_currency: str
    status: str  # SAME_CURRENCY | OK | STALE | MISSING
    rate: Decimal | None
    fx_rate_id: uuid.UUID | None
    effective_at: datetime | None
    age_hours: float | None
    inverted: bool
    source: str | None
    verification_status: str | None
    reason: str


class GlobalMarketService:
    """Unified multi-exchange registry, symbol resolution, FX & cross-market risk service."""

    def __init__(self, *, settings: Settings) -> None:
        self._settings = settings
        self._calendars = MarketCalendarService()
        self._ingestion = MarketDataIngestionService()
        self._ledger = PortfolioAccountingService(self._ingestion)
        self._intel = PortfolioIntelligenceService(
            settings=settings, portfolio=self._ledger, ingestion=self._ingestion
        )

    # ------------------------------------------------------------------
    # 1. Exchange Registry & Corporate Action Conventions
    # ------------------------------------------------------------------
    def seed_defaults(self, session: Session) -> None:
        """Idempotently seed standard exchange registry entries & exchange CA conventions."""
        self._calendars.seed_defaults(session)
        now_utc = datetime.now(UTC)
        dialect_name = session.get_bind().dialect.name
        for spec in DEFAULT_EXCHANGE_SPECS:
            code = str(spec["code"])
            if session.get(ExchangeRegistryModel, code) is None:
                values: dict[str, object] = {
                    "code": code,
                    "canonical_name": str(spec["canonical_name"]),
                    "mic_code": str(spec["mic_code"]),
                    "country_code": str(spec["country_code"]),
                    "market_region": str(spec["market_region"]),
                    "trading_currency": str(spec["trading_currency"]),
                    "timezone": str(spec["timezone"]),
                    "calendar_code": str(spec["calendar_code"]),
                    "trading_days_json": list(spec["trading_days"]),
                    "session_windows_json": dict(spec["session_windows"]),
                    "supported_asset_classes_json": list(spec["supported_asset_classes"]),
                    "supported_timeframes_json": list(spec["supported_timeframes"]),
                    "settlement_cycle": str(spec["settlement_cycle"]),
                    "settlement_conventions_json": dict(spec["settlement_conventions"]),
                    "default_tick_size": Decimal(str(spec["default_tick_size"])),
                    "default_lot_size": Decimal(str(spec["default_lot_size"])),
                    "compatible_providers_json": list(spec["compatible_providers"]),
                    "support_tier": str(spec["support_tier"]),
                    "is_operationally_supported": bool(spec["is_operationally_supported"]),
                    "limitations_json": list(spec["limitations"]),
                    "updated_at": now_utc,
                }
                if dialect_name == "postgresql":
                    session.execute(
                        pg_insert(ExchangeRegistryModel)
                        .values(**values)
                        .on_conflict_do_nothing(index_elements=["code"])
                    )
                else:
                    session.add(ExchangeRegistryModel(**values))
        session.flush()

        for rule in DEFAULT_EXCHANGE_CA_RULES:
            ex_code = str(rule["exchange_code"])
            act_t = str(rule["action_type"])
            existing_r = session.execute(
                select(ExchangeCorporateActionRuleModel).where(
                    ExchangeCorporateActionRuleModel.exchange_code == ex_code,
                    ExchangeCorporateActionRuleModel.action_type == act_t,
                )
            ).scalar_one_or_none()
            if existing_r is None:
                rule_values: dict[str, object] = {
                    "exchange_code": ex_code,
                    "action_type": act_t,
                    "settlement_basis": str(rule["settlement_basis"]),
                    "ex_date_convention": str(rule["ex_date_convention"]),
                    "price_adjustment_formula": str(rule["price_adjustment_formula"]),
                    "tax_withholding_note": str(rule["tax_withholding_note"]),
                    "requires_manual_attestation": bool(rule["requires_manual_attestation"]),
                    "validated": bool(rule["validated"]),
                    "notes": str(rule["notes"]),
                    "updated_at": now_utc,
                }
                if dialect_name == "postgresql":
                    session.execute(
                        pg_insert(ExchangeCorporateActionRuleModel)
                        .values(id=uuid.uuid4(), **rule_values)
                        .on_conflict_do_nothing(index_elements=["exchange_code", "action_type"])
                    )
                else:
                    session.add(ExchangeCorporateActionRuleModel(**rule_values))
        session.flush()

    def _serialize_exchange(self, row: ExchangeRegistryModel) -> dict[str, object]:
        return {
            "code": row.code,
            "canonical_name": row.canonical_name,
            "mic_code": row.mic_code,
            "country_code": row.country_code,
            "market_region": row.market_region,
            "trading_currency": row.trading_currency,
            "timezone": row.timezone,
            "calendar_code": row.calendar_code,
            "trading_days": list(row.trading_days_json or []),
            "session_windows": dict(row.session_windows_json or {}),
            "supported_asset_classes": list(row.supported_asset_classes_json or []),
            "supported_timeframes": list(row.supported_timeframes_json or []),
            "settlement_cycle": row.settlement_cycle,
            "settlement_conventions": dict(row.settlement_conventions_json or {}),
            "default_tick_size": format_decimal(row.default_tick_size),
            "default_lot_size": format_decimal(row.default_lot_size),
            "compatible_providers": list(row.compatible_providers_json or []),
            "support_tier": row.support_tier,
            "is_operationally_supported": row.is_operationally_supported,
            "limitations": list(row.limitations_json or []),
            "updated_at": row.updated_at.isoformat(),
        }

    def list_exchanges(self, session: Session) -> list[dict[str, object]]:
        self.seed_defaults(session)
        rows = (
            session.execute(
                select(ExchangeRegistryModel).order_by(ExchangeRegistryModel.code.asc())
            )
            .scalars()
            .all()
        )
        return [self._serialize_exchange(r) for r in rows]

    def get_exchange(self, session: Session, exchange_code: str) -> dict[str, object]:
        self.seed_defaults(session)
        clean = exchange_code.strip().upper()
        row = session.get(ExchangeRegistryModel, clean)
        if row is None:
            raise ResourceNotFoundError(f"Exchange '{exchange_code}' not registered.")
        return self._serialize_exchange(row)

    def upsert_exchange(
        self,
        session: Session,
        *,
        code: str,
        canonical_name: str,
        mic_code: str,
        country_code: str,
        market_region: str,
        trading_currency: str,
        timezone: str,
        calendar_code: str,
        trading_days: Sequence[int],
        session_windows: dict[str, object],
        supported_asset_classes: Sequence[str],
        supported_timeframes: Sequence[str],
        settlement_cycle: str,
        settlement_conventions: dict[str, object],
        default_tick_size: Decimal,
        default_lot_size: Decimal,
        compatible_providers: Sequence[str],
        support_tier: str,
        limitations: Sequence[str],
    ) -> dict[str, object]:
        self.seed_defaults(session)
        clean_code = code.strip().upper()
        clean_ccy = trading_currency.strip().upper()
        clean_tier = support_tier.strip().upper()
        if clean_tier not in EXCHANGE_SUPPORT_TIERS:
            raise DomainValidationError(f"Unsupported support_tier '{support_tier}'.")
        if len(clean_ccy) != 3 or not clean_ccy.isalpha():
            raise DomainValidationError("trading_currency must be 3-letter ISO-4217 code.")
        if default_tick_size <= ZERO or default_lot_size <= ZERO:
            raise DomainValidationError("default_tick_size and default_lot_size must be positive.")
        validate_timezone_name(timezone)
        cal = self._calendars.get_calendar(session, calendar_code)

        # Fail closed: custom/template exchanges without verified calendars cannot self-promote.
        is_op = (
            clean_tier == "PRIMARY_SUPPORTED"
            and cal.verification_status == "VERIFIED"
            and clean_code == "NSE"
        )
        now_utc = datetime.now(UTC)
        row = session.get(ExchangeRegistryModel, clean_code)
        if row is None:
            row = ExchangeRegistryModel(
                code=clean_code,
                canonical_name=canonical_name.strip(),
                mic_code=mic_code.strip().upper(),
                country_code=country_code.strip().upper(),
                market_region=market_region.strip().upper(),
                trading_currency=clean_ccy,
                timezone=timezone.strip(),
                calendar_code=cal.code,
                trading_days_json=list(trading_days),
                session_windows_json=dict(session_windows),
                supported_asset_classes_json=list(supported_asset_classes),
                supported_timeframes_json=list(supported_timeframes),
                settlement_cycle=settlement_cycle.strip().upper(),
                settlement_conventions_json=dict(settlement_conventions),
                default_tick_size=default_tick_size,
                default_lot_size=default_lot_size,
                compatible_providers_json=list(compatible_providers),
                support_tier=clean_tier,
                is_operationally_supported=is_op,
                limitations_json=list(limitations),
                updated_at=now_utc,
            )
            session.add(row)
        else:
            row.canonical_name = canonical_name.strip()
            row.mic_code = mic_code.strip().upper()
            row.country_code = country_code.strip().upper()
            row.market_region = market_region.strip().upper()
            row.trading_currency = clean_ccy
            row.timezone = timezone.strip()
            row.calendar_code = cal.code
            row.trading_days_json = list(trading_days)
            row.session_windows_json = dict(session_windows)
            row.supported_asset_classes_json = list(supported_asset_classes)
            row.supported_timeframes_json = list(supported_timeframes)
            row.settlement_cycle = settlement_cycle.strip().upper()
            row.settlement_conventions_json = dict(settlement_conventions)
            row.default_tick_size = default_tick_size
            row.default_lot_size = default_lot_size
            row.compatible_providers_json = list(compatible_providers)
            row.support_tier = clean_tier
            row.is_operationally_supported = is_op
            row.limitations_json = list(limitations)
            row.updated_at = now_utc
        session.flush()
        return self._serialize_exchange(row)

    def list_ca_rules(
        self, session: Session, *, exchange_code: str | None = None
    ) -> list[dict[str, object]]:
        self.seed_defaults(session)
        stmt = select(ExchangeCorporateActionRuleModel).order_by(
            ExchangeCorporateActionRuleModel.exchange_code.asc(),
            ExchangeCorporateActionRuleModel.action_type.asc(),
        )
        if exchange_code is not None and exchange_code.strip():
            stmt = stmt.where(
                ExchangeCorporateActionRuleModel.exchange_code == exchange_code.strip().upper()
            )
        rows = session.execute(stmt).scalars().all()
        return [
            {
                "id": str(r.id),
                "exchange_code": r.exchange_code,
                "action_type": r.action_type,
                "settlement_basis": r.settlement_basis,
                "ex_date_convention": r.ex_date_convention,
                "price_adjustment_formula": r.price_adjustment_formula,
                "tax_withholding_note": r.tax_withholding_note,
                "requires_manual_attestation": r.requires_manual_attestation,
                "validated": r.validated,
                "notes": r.notes,
                "updated_at": r.updated_at.isoformat(),
            }
            for r in rows
        ]

    # ------------------------------------------------------------------
    # 2. Exchange-Qualified Symbol & Historical Ticker Resolution
    # ------------------------------------------------------------------
    def resolve_instruments(
        self,
        session: Session,
        *,
        query: str,
        exchange: str | None = None,
        as_of_date: date | None = None,
        include_inactive: bool = True,
    ) -> dict[str, object]:
        """Resolve canonical instruments with explicit cross-exchange collision protection."""
        raw_q = query.strip().upper()
        if not raw_q:
            raise DomainValidationError("query must be non-empty.")

        target_ex = exchange.strip().upper() if exchange and exchange.strip() else None
        target_sym = raw_q
        if ":" in raw_q:
            parts = raw_q.split(":", 1)
            target_ex = parts[0].strip()
            target_sym = parts[1].strip()

        stmt = select(InstrumentModel).where(
            or_(
                InstrumentModel.symbol == target_sym, InstrumentModel.symbol.like(f"%{target_sym}%")
            )
        )
        if target_ex is not None:
            stmt = stmt.where(InstrumentModel.exchange == target_ex)
        if not include_inactive:
            stmt = stmt.where(InstrumentModel.is_active.is_(True))

        direct_rows = list(
            session.execute(
                stmt.order_by(InstrumentModel.exchange.asc(), InstrumentModel.symbol.asc())
            )
            .scalars()
            .all()
        )
        matched_ids = {r.id for r in direct_rows}

        # Check historical ticker renames <= as_of_date (or all if unspecified)
        hist_stmt = select(InstrumentSymbolHistoryModel).where(
            InstrumentSymbolHistoryModel.old_symbol == target_sym
        )
        if target_ex is not None:
            hist_stmt = hist_stmt.where(InstrumentSymbolHistoryModel.exchange == target_ex)
        if as_of_date is not None:
            hist_stmt = hist_stmt.where(InstrumentSymbolHistoryModel.effective_date >= as_of_date)
        hist_rows = list(session.execute(hist_stmt).scalars().all())
        for hr in hist_rows:
            if hr.instrument_id not in matched_ids:
                inst_h = session.get(InstrumentModel, hr.instrument_id)
                if inst_h is not None and (include_inactive or inst_h.is_active):
                    direct_rows.append(inst_h)
                    matched_ids.add(inst_h.id)

        exact_matches = [r for r in direct_rows if r.symbol == target_sym]
        exchanges_in_exact = {r.exchange for r in exact_matches}
        collision_detected = len(exchanges_in_exact) > 1 and target_ex is None

        items: list[dict[str, object]] = []
        for r in direct_rows:
            tradable = r.is_active and r.lifecycle_status not in NON_TRADABLE_LIFECYCLE_STATUSES
            items.append(
                {
                    "instrument_id": str(r.id),
                    "canonical_symbol": f"{r.exchange}:{r.symbol}",
                    "exchange": r.exchange,
                    "symbol": r.symbol,
                    "region": r.region,
                    "asset_class": r.asset_class,
                    "currency": r.currency,
                    "lifecycle_status": r.lifecycle_status,
                    "is_tradable": tradable,
                    "tick_size": format_decimal(r.tick_size),
                    "lot_size": format_decimal(r.lot_size),
                    "calendar_code": r.calendar_code,
                    "timezone": r.timezone,
                    "delisted_at": r.delisted_at.isoformat() if r.delisted_at else None,
                }
            )

        return {
            "query": raw_q,
            "exchange_filter": target_ex,
            "as_of_date": as_of_date.isoformat() if as_of_date else None,
            "collision_detected": collision_detected,
            "warning": (
                f"Symbol '{target_sym}' exists across multiple exchanges "
                f"({sorted(exchanges_in_exact)}); specify EXCHANGE:SYMBOL."
                if collision_detected
                else None
            ),
            "matches": items,
        }

    # ------------------------------------------------------------------
    # 3. Point-in-Time FX Rate Registry & Staleness-Gated Conversion
    # ------------------------------------------------------------------
    def record_fx_rate(
        self,
        session: Session,
        *,
        base_currency: str,
        quote_currency: str,
        rate: Decimal,
        effective_at: datetime,
        source: str,
        provenance_note: str = "",
        is_estimated: bool = True,
        verification_status: str = "USER_ATTESTED",
        recorded_by: str = "operator",
        idempotency_key: str | None = None,
    ) -> dict[str, object]:
        base_c = base_currency.strip().upper()
        quote_c = quote_currency.strip().upper()
        if len(base_c) != 3 or not base_c.isalpha() or len(quote_c) != 3 or not quote_c.isalpha():
            raise DomainValidationError("FX currencies must be 3-letter ISO-4217 codes.")
        if base_c == quote_c:
            raise DomainValidationError("FX base_currency and quote_currency must differ.")
        if rate <= ZERO:
            raise DomainValidationError("FX rate must be strictly positive.")
        clean_ver = verification_status.strip().upper()
        if clean_ver not in FX_VERIFICATION_STATUSES:
            raise DomainValidationError(f"Unsupported FX verification_status '{clean_ver}'.")

        eff_utc = _ensure_utc(effective_at)
        eff_key = (
            idempotency_key.strip()
            if idempotency_key and idempotency_key.strip()
            else f"fx-{base_c}-{quote_c}-{eff_utc.isoformat()}-{uuid.uuid4()}"
        )
        existing = session.execute(
            select(FxRateModel).where(FxRateModel.idempotency_key == eff_key)
        ).scalar_one_or_none()
        if existing is not None:
            return self._serialize_fx_rate(existing)

        row = FxRateModel(
            base_currency=base_c,
            quote_currency=quote_c,
            rate=round_money(rate),
            rate_date=eff_utc.date(),
            effective_at=eff_utc,
            source=source.strip() or "manual_csv",
            provenance_note=provenance_note.strip()[:255],
            is_estimated=bool(is_estimated),
            verification_status=clean_ver,
            recorded_by=recorded_by.strip()[:128] or "operator",
            idempotency_key=eff_key[:128],
            created_at=datetime.now(UTC),
        )
        session.add(row)
        session.flush()
        return self._serialize_fx_rate(row)

    def _serialize_fx_rate(self, row: FxRateModel) -> dict[str, object]:
        return {
            "id": str(row.id),
            "pair": f"{row.base_currency}/{row.quote_currency}",
            "base_currency": row.base_currency,
            "quote_currency": row.quote_currency,
            "rate": format_decimal(row.rate),
            "rate_date": row.rate_date.isoformat(),
            "effective_at": row.effective_at.isoformat(),
            "source": row.source,
            "provenance_note": row.provenance_note,
            "is_estimated": row.is_estimated,
            "verification_status": row.verification_status,
            "recorded_by": row.recorded_by,
            "idempotency_key": row.idempotency_key,
            "created_at": row.created_at.isoformat(),
        }

    def list_fx_rates(
        self,
        session: Session,
        *,
        base_currency: str | None = None,
        quote_currency: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, object]]:
        stmt = select(FxRateModel).order_by(FxRateModel.effective_at.desc()).limit(limit)
        if base_currency:
            stmt = stmt.where(FxRateModel.base_currency == base_currency.strip().upper())
        if quote_currency:
            stmt = stmt.where(FxRateModel.quote_currency == quote_currency.strip().upper())
        rows = session.execute(stmt).scalars().all()
        return [self._serialize_fx_rate(r) for r in rows]

    def resolve_fx_rate(
        self,
        session: Session,
        from_currency: str,
        to_currency: str,
        *,
        as_of_utc: datetime,
        max_age_hours: int = 72,
        account_id: uuid.UUID | None = None,
        context: str = "valuation",
        record_audit: bool = False,
    ) -> FxLookupResult:
        """Strictly point-in-time FX resolution; missing or stale rates fail closed."""
        src_c = from_currency.strip().upper()
        dst_c = to_currency.strip().upper()
        eval_now = _ensure_utc(as_of_utc)
        if src_c == dst_c:
            return FxLookupResult(
                from_currency=src_c,
                to_currency=dst_c,
                status="SAME_CURRENCY",
                rate=Decimal("1"),
                fx_rate_id=None,
                effective_at=eval_now,
                age_hours=0.0,
                inverted=False,
                source="identity",
                verification_status="VERIFIED",
                reason="Same currency identity (1.0).",
            )

        direct = (
            session.execute(
                select(FxRateModel)
                .where(
                    FxRateModel.base_currency == src_c,
                    FxRateModel.quote_currency == dst_c,
                    FxRateModel.effective_at <= eval_now,
                )
                .order_by(FxRateModel.effective_at.desc(), FxRateModel.created_at.desc())
                .limit(1)
            )
            .scalars()
            .first()
        )
        inv = (
            session.execute(
                select(FxRateModel)
                .where(
                    FxRateModel.base_currency == dst_c,
                    FxRateModel.quote_currency == src_c,
                    FxRateModel.effective_at <= eval_now,
                )
                .order_by(FxRateModel.effective_at.desc(), FxRateModel.created_at.desc())
                .limit(1)
            )
            .scalars()
            .first()
        )

        chosen: FxRateModel | None = None
        inverted = False
        if direct is not None and inv is not None:
            if _ensure_utc(inv.effective_at) > _ensure_utc(direct.effective_at):
                chosen, inverted = inv, True
            else:
                chosen, inverted = direct, False
        elif direct is not None:
            chosen, inverted = direct, False
        elif inv is not None:
            chosen, inverted = inv, True

        if chosen is None:
            res = FxLookupResult(
                from_currency=src_c,
                to_currency=dst_c,
                status="MISSING",
                rate=None,
                fx_rate_id=None,
                effective_at=None,
                age_hours=None,
                inverted=False,
                source=None,
                verification_status=None,
                reason=f"No FX rate <= {eval_now.isoformat()} for {src_c}/{dst_c}.",
            )
        else:
            eff_at = _ensure_utc(chosen.effective_at)
            age_hrs = (eval_now - eff_at).total_seconds() / 3600.0
            eff_rate = (
                round_money(Decimal("1") / chosen.rate) if inverted else round_money(chosen.rate)
            )
            if age_hrs > float(max_age_hours):
                res = FxLookupResult(
                    from_currency=src_c,
                    to_currency=dst_c,
                    status="STALE",
                    rate=None,
                    fx_rate_id=chosen.id,
                    effective_at=eff_at,
                    age_hours=age_hrs,
                    inverted=inverted,
                    source=chosen.source,
                    verification_status=chosen.verification_status,
                    reason=(
                        f"FX rate {src_c}/{dst_c} age ({age_hrs:.1f}h) exceeds "
                        f"max_age_hours ({max_age_hours}h)."
                    ),
                )
            else:
                res = FxLookupResult(
                    from_currency=src_c,
                    to_currency=dst_c,
                    status="OK",
                    rate=eff_rate,
                    fx_rate_id=chosen.id,
                    effective_at=eff_at,
                    age_hours=age_hrs,
                    inverted=inverted,
                    source=chosen.source,
                    verification_status=chosen.verification_status,
                    reason=f"PIT FX {src_c}->{dst_c} from {chosen.source}.",
                )

        if record_audit:
            session.add(
                FxConversionAuditEventModel(
                    account_id=account_id,
                    from_currency=src_c,
                    to_currency=dst_c,
                    fx_rate_id=res.fx_rate_id,
                    rate_used=res.rate,
                    fx_effective_at=res.effective_at,
                    as_of_utc=eval_now,
                    fx_status=res.status,
                    context=context[:128],
                    occurred_at=datetime.now(UTC),
                )
            )
            session.flush()

        return res

    # ------------------------------------------------------------------
    # 4. Multi-Currency Valuation & FX Effects
    # ------------------------------------------------------------------
    def evaluate_global_portfolio_valuation(
        self,
        session: Session,
        account_id: uuid.UUID,
        *,
        as_of_utc: datetime | None = None,
        max_bar_age_hours: int = 72,
        max_fx_age_hours: int = 72,
        record_fx_audit: bool = False,
    ) -> dict[str, object]:
        """Value multi-currency global holdings in account base currency without silent FX."""
        eval_now = _ensure_utc(as_of_utc) if as_of_utc else datetime.now(UTC)
        account = session.get(PortfolioAccountModel, account_id)
        if account is None:
            raise ResourceNotFoundError(f"Portfolio account '{account_id}' not found.")

        self.seed_defaults(session)
        instruments = {r.id: r for r in session.execute(select(InstrumentModel)).scalars().all()}
        exchanges = {
            r.code: r for r in session.execute(select(ExchangeRegistryModel)).scalars().all()
        }
        qty_map, avg_map = self._intel._reconstruct_as_of_holdings(
            session, account, eval_now, instruments
        )

        # Compute cash balance strictly from journal entries <= eval_now (or current if empty JE)
        je_rows = list(
            session.execute(
                select(JournalEntryModel.id).where(
                    JournalEntryModel.account_id == account.id,
                    JournalEntryModel.occurred_at <= eval_now,
                )
            ).scalars()
        )
        cash_bal = account.cash_balance
        if je_rows:
            from backend.storage.models.portfolio import LedgerPostingModel

            cash_sum = ZERO
            postings = (
                session.execute(
                    select(LedgerPostingModel).where(
                        LedgerPostingModel.journal_entry_id.in_(je_rows),
                        LedgerPostingModel.account_code.in_(("ASSET:CASH", "ASSET:RESERVED_CASH")),
                    )
                )
                .scalars()
                .all()
            )
            for p in postings:
                cash_sum += Decimal(str(p.amount)) if p.side == "DEBIT" else -Decimal(str(p.amount))
            cash_bal = round_money(cash_sum)

        # Determine earliest entry timestamp per instrument for FX translation decomposition
        first_fill_ts: dict[uuid.UUID, datetime] = {}
        ord_rows = list(
            session.execute(
                select(OrderModel).where(
                    OrderModel.account_id == account.id,
                    OrderModel.created_at <= eval_now,
                )
            )
            .scalars()
            .all()
        )
        ord_by_id = {o.id: o for o in ord_rows}
        if ord_by_id:
            fills = (
                session.execute(
                    select(OrderFillModel)
                    .where(
                        OrderFillModel.order_id.in_(list(ord_by_id.keys())),
                        OrderFillModel.filled_at <= eval_now,
                    )
                    .order_by(OrderFillModel.filled_at.asc())
                )
                .scalars()
                .all()
            )
            for fl in fills:
                fl_iid = ord_by_id[fl.order_id].instrument_id
                first_fill_ts.setdefault(fl_iid, _ensure_utc(fl.filled_at))

        fx_complete = True
        price_complete = True
        fx_status_counts: dict[str, int] = defaultdict(int)
        warnings: list[str] = []
        held_positions_out: list[dict[str, object]] = []
        total_mtm_base = ZERO
        total_price_pnl_base = ZERO
        total_fx_pnl_base = ZERO

        by_currency_base: dict[str, Decimal] = defaultdict(lambda: ZERO)
        by_currency_base[account.base_currency.upper()] = cash_bal
        by_exchange_base: dict[str, Decimal] = defaultdict(lambda: ZERO)
        by_country_base: dict[str, Decimal] = defaultdict(lambda: ZERO)

        for iid in sorted((k for k, q in qty_map.items() if q > ZERO), key=str):
            inst = instruments.get(iid)
            if inst is None:
                price_complete = False
                fx_complete = False
                warnings.append(f"Missing instrument metadata for '{iid}'.")
                continue
            qty = qty_map[iid]
            avg_px = avg_map.get(iid, ZERO)

            bar = (
                session.execute(
                    select(OhlcvBarModel)
                    .where(
                        OhlcvBarModel.instrument_id == iid,
                        OhlcvBarModel.bar_timestamp <= eval_now,
                    )
                    .order_by(OhlcvBarModel.bar_timestamp.desc())
                    .limit(1)
                )
                .scalars()
                .first()
            )
            bar_ok = bar is not None and bar.close > ZERO
            price_status = "OK" if bar_ok else "MISSING"
            if bar is not None and bar.close > ZERO:
                bar_age = (eval_now - _ensure_utc(bar.bar_timestamp)).total_seconds() / 3600.0
                if bar_age > float(max_bar_age_hours):
                    bar_ok = False
                    price_status = "STALE"
                    warnings.append(
                        f"Stale price bar for {inst.exchange}:{inst.symbol} ({bar_age:.1f}h old)."
                    )
            else:
                warnings.append(f"Missing market bar <= as_of for {inst.exchange}:{inst.symbol}.")
            if not bar_ok:
                price_complete = False

            fx_cur = self.resolve_fx_rate(
                session,
                inst.currency,
                account.base_currency,
                as_of_utc=eval_now,
                max_age_hours=max_fx_age_hours,
                account_id=account.id,
                context=f"global_valuation:{inst.exchange}:{inst.symbol}",
                record_audit=record_fx_audit,
            )
            fx_status_counts[fx_cur.status] += 1
            fx_pos_ok = fx_cur.status in {"SAME_CURRENCY", "OK"} and fx_cur.rate is not None
            if not fx_pos_ok:
                fx_complete = False
                warnings.append(fx_cur.reason)

            entry_ts = first_fill_ts.get(iid, eval_now)
            fx_entry = self.resolve_fx_rate(
                session,
                inst.currency,
                account.base_currency,
                as_of_utc=entry_ts,
                max_age_hours=max_fx_age_hours,
                account_id=account.id,
                context=f"entry_fx:{inst.exchange}:{inst.symbol}",
                record_audit=False,
            )

            mv_native: Decimal | None = None
            mv_base: Decimal | None = None
            price_pnl_base: Decimal | None = None
            fx_pnl_base: Decimal | None = None
            if bar_ok and bar is not None:
                mv_native = round_money(qty * bar.close)
            if bar_ok and mv_native is not None and fx_pos_ok and fx_cur.rate is not None:
                mv_base = round_money(mv_native * fx_cur.rate)
                total_mtm_base = round_money(total_mtm_base + mv_base)
                cost_native = round_money(qty * avg_px)
                if fx_cur.status == "SAME_CURRENCY":
                    price_pnl_base = round_money(mv_native - cost_native)
                    fx_pnl_base = ZERO
                elif fx_entry.rate is not None:
                    # Exact decomposition: (P1 - P0)*FX1 + P0*(FX1 - FX0)
                    price_pnl_base = round_money((mv_native - cost_native) * fx_cur.rate)
                    fx_pnl_base = round_money(cost_native * (fx_cur.rate - fx_entry.rate))
                else:
                    price_pnl_base = round_money((mv_native - cost_native) * fx_cur.rate)
                    fx_pnl_base = None

                total_price_pnl_base = round_money(total_price_pnl_base + price_pnl_base)
                if fx_pnl_base is not None:
                    total_fx_pnl_base = round_money(total_fx_pnl_base + fx_pnl_base)

                ex_meta = exchanges.get(inst.exchange)
                country = ex_meta.country_code if ex_meta else inst.region
                by_currency_base[inst.currency.upper()] = round_money(
                    by_currency_base[inst.currency.upper()] + mv_base
                )
                by_exchange_base[inst.exchange] = round_money(
                    by_exchange_base[inst.exchange] + mv_base
                )
                by_country_base[country] = round_money(by_country_base[country] + mv_base)

            held_positions_out.append(
                {
                    "instrument_id": str(iid),
                    "canonical_symbol": f"{inst.exchange}:{inst.symbol}",
                    "exchange": inst.exchange,
                    "instrument_currency": inst.currency,
                    "quantity": format_decimal(qty),
                    "price_status": price_status,
                    "latest_close_native": _dec_str(bar.close) if bar_ok and bar else None,
                    "market_value_native": _dec_str(mv_native),
                    "fx_status": fx_cur.status,
                    "fx_rate_used": _dec_str(fx_cur.rate),
                    "fx_effective_at": fx_cur.effective_at.isoformat()
                    if fx_cur.effective_at
                    else None,
                    "market_value_base": _dec_str(mv_base),
                    "local_price_pnl_base": _dec_str(price_pnl_base),
                    "fx_translation_pnl_base": _dec_str(fx_pnl_base),
                }
            )

        valuation_complete = bool(fx_complete and price_complete)
        total_equity_base = round_money(cash_bal + total_mtm_base) if valuation_complete else None

        def _pct_map(raw: dict[str, Decimal]) -> dict[str, str]:
            if total_equity_base is None or total_equity_base <= ZERO:
                return {}
            return {
                k: format_decimal(round_money((v / total_equity_base) * _PCT_HUNDRED))
                for k, v in sorted(raw.items())
            }

        ccy_weights = (
            {
                k: (v / total_equity_base)
                for k, v in by_currency_base.items()
                if total_equity_base is not None and total_equity_base > ZERO
            }
            if valuation_complete
            else {}
        )
        ccy_hhi = (
            round_money(sum((w * w for w in ccy_weights.values()), ZERO))
            if ccy_weights and valuation_complete
            else None
        )
        return {
            "account_id": str(account.id),
            "account_name": account.name,
            "base_currency": account.base_currency,
            "as_of_utc": eval_now.isoformat(),
            "valuation_timestamp_policy": _VALUATION_TIMESTAMP_POLICY,
            "fx_complete": fx_complete,
            "price_complete": price_complete,
            "valuation_complete": valuation_complete,
            "fx_status_counts": dict(sorted(fx_status_counts.items())),
            "cash_balance_base": format_decimal(cash_bal),
            "invested_market_value_base": _dec_str(total_mtm_base) if valuation_complete else None,
            "total_equity_base": _dec_str(total_equity_base),
            "total_local_price_pnl_base": (
                _dec_str(total_price_pnl_base) if valuation_complete else None
            ),
            "total_fx_translation_pnl_base": (
                _dec_str(total_fx_pnl_base) if valuation_complete else None
            ),
            "currency_exposure_pct": _pct_map(by_currency_base),
            "currency_hhi_concentration": _dec_str(ccy_hhi),
            "exchange_exposure_pct": _pct_map(by_exchange_base),
            "geographic_exposure_pct": _pct_map(by_country_base),
            "positions": held_positions_out,
            "warnings": warnings,
        }

    # ------------------------------------------------------------------
    # 5. Cross-Market Portfolio Risk (Synced UTC Close + PIT FX)
    # ------------------------------------------------------------------
    def compute_cross_market_risk(
        self,
        session: Session,
        account_id: uuid.UUID,
        *,
        as_of_utc: datetime | None = None,
        lookback_days: int = 60,
        min_observations: int = 15,
        max_fx_age_hours: int = 72,
    ) -> dict[str, object]:
        """Compute timezone-aligned, PIT-FX-adjusted cross-market volatility & correlations."""
        eval_now = _ensure_utc(as_of_utc) if as_of_utc else datetime.now(UTC)
        val = self.evaluate_global_portfolio_valuation(
            session,
            account_id,
            as_of_utc=eval_now,
            max_fx_age_hours=max_fx_age_hours,
        )
        account = session.get(PortfolioAccountModel, account_id)
        if account is None:
            raise ResourceNotFoundError(f"Portfolio account '{account_id}' not found.")

        raw_positions = val["positions"]
        positions: list[dict[str, object]] = (
            [p for p in raw_positions if isinstance(p, dict)]
            if isinstance(raw_positions, list)
            else []
        )
        raw_val_warnings = val["warnings"]
        base_warnings: list[str] = (
            [str(w) for w in raw_val_warnings] if isinstance(raw_val_warnings, list) else []
        )
        if not val["valuation_complete"] or not positions:
            return {
                "account_id": str(account.id),
                "base_currency": account.base_currency,
                "as_of_utc": eval_now.isoformat(),
                "valuation_timestamp_policy": _VALUATION_TIMESTAMP_POLICY,
                "status": "UNAVAILABLE" if positions else "EMPTY",
                "observations_count": 0,
                "synchronized_sessions_count": 0,
                "max_close_spread_hours": None,
                "annualized_volatility_pct": None,
                "cross_market_correlation": [],
                "currency_exposure_pct": val["currency_exposure_pct"],
                "exchange_exposure_pct": val["exchange_exposure_pct"],
                "geographic_exposure_pct": val["geographic_exposure_pct"],
                "diversification_ratio": None,
                "warnings": base_warnings
                + ([] if positions else ["Account holds no active non-cash positions."]),
            }

        calendars = {
            r.code: r for r in session.execute(select(TradingCalendarModel)).scalars().all()
        }
        overrides_by_cal: dict[str, dict[date, CalendarOverrideModel]] = defaultdict(dict)
        for ov in session.execute(select(CalendarOverrideModel)).scalars().all():
            overrides_by_cal[ov.calendar_code][ov.session_date] = ov
        for d_ov in DEFAULT_CALENDAR_OVERRIDES:
            cal_obj = calendars.get(d_ov.calendar_code)
            if (
                cal_obj is not None
                and cal_obj.verification_status == "SAMPLE_DEFAULT"
                and d_ov.session_date not in overrides_by_cal[d_ov.calendar_code]
            ):
                overrides_by_cal[d_ov.calendar_code][d_ov.session_date] = CalendarOverrideModel(
                    calendar_code=d_ov.calendar_code,
                    session_date=d_ov.session_date,
                    name=d_ov.name,
                    override_type=d_ov.override_type,
                    is_closed=d_ov.is_closed,
                    open_local=d_ov.open_local,
                    close_local=d_ov.close_local,
                    version=d_ov.version,
                )

        # Gather verified EOD closes translated into account.base_currency at close_utc
        inst_series: dict[uuid.UUID, dict[date, tuple[datetime, Decimal]]] = {}
        weights_by_iid: dict[uuid.UUID, float] = {}
        labels_by_iid: dict[uuid.UUID, str] = {}
        tot_eq = float(str(val["total_equity_base"]))
        warnings = list(base_warnings)
        close_utc_hours: list[float] = []

        start_date = (eval_now - timedelta(days=lookback_days + 30)).date()
        end_date = eval_now.date()

        for p_item in positions:
            if not isinstance(p_item, dict):
                continue
            iid = uuid.UUID(str(p_item["instrument_id"]))
            inst = session.get(InstrumentModel, iid)
            if inst is None:
                continue
            labels_by_iid[iid] = f"{inst.exchange}:{inst.symbol}"
            weights_by_iid[iid] = float(str(p_item["market_value_base"])) / tot_eq
            cal = calendars.get(inst.calendar_code)
            i_tz = validate_timezone_name(inst.timezone)
            bars = (
                session.execute(
                    select(OhlcvBarModel).where(
                        OhlcvBarModel.instrument_id == iid,
                        OhlcvBarModel.bar_timestamp <= eval_now,
                    )
                )
                .scalars()
                .all()
            )
            by_date_tf: dict[date, dict[str, list[OhlcvBarModel]]] = defaultdict(
                lambda: defaultdict(list)
            )
            for b in bars:
                by_date_tf[_ensure_utc(b.bar_timestamp).astimezone(i_tz).date()][
                    b.timeframe
                ].append(b)
            conflicts = {
                _ensure_utc(ev.bar_timestamp)
                for ev in session.execute(
                    select(DataQualityEventModel).where(
                        DataQualityEventModel.instrument_id == iid,
                        DataQualityEventModel.event_type == "CONFLICT_BAR",
                        DataQualityEventModel.recorded_at <= eval_now,
                    )
                )
                .scalars()
                .all()
                if ev.bar_timestamp is not None
            }
            earliest_b = min(by_date_tf.keys()) if by_date_tf else None
            verified_closes: dict[date, tuple[datetime, Decimal]] = {}
            cur_d = start_date
            while cur_d <= end_date:
                res_c = _validate_instrument_session_close(
                    inst=inst,
                    cal=cal,
                    overrides_by_date=overrides_by_cal.get(inst.calendar_code, {}),
                    bars_on_date_by_tf=by_date_tf.get(cur_d, {}),
                    has_prior_bars=earliest_b is not None and earliest_b < cur_d,
                    conflict_timestamps=conflicts,
                    session_date=cur_d,
                    eval_now=eval_now,
                    settings=self._settings,
                )
                if res_c.status == EOD_STATUS_VERIFIED and res_c.close_price is not None:
                    close_ts = res_c.session_close_utc or res_c.close_ts or eval_now
                    close_utc_hours.append(
                        close_ts.hour + close_ts.minute / 60.0 + close_ts.second / 3600.0
                    )
                    fx_at_close = self.resolve_fx_rate(
                        session,
                        inst.currency,
                        account.base_currency,
                        as_of_utc=close_ts,
                        max_age_hours=max_fx_age_hours,
                    )
                    if fx_at_close.rate is not None:
                        verified_closes[cur_d] = (
                            close_ts,
                            round_money(res_c.close_price * fx_at_close.rate),
                        )
                cur_d += timedelta(days=1)
            inst_series[iid] = verified_closes

        ordered_iids = sorted(inst_series.keys(), key=str)
        common_dates: set[date] | None = None
        for iid in ordered_iids:
            ds = set(inst_series[iid].keys())
            common_dates = ds if common_dates is None else (common_dates & ds)

        sorted_dates = sorted(common_dates or [])
        max_spread_hrs = (
            round(max(close_utc_hours) - min(close_utc_hours), 2) if close_utc_hours else None
        )
        if max_spread_hrs is not None and max_spread_hrs > 2.0:
            warnings.append(
                f"Held exchanges close up to {max_spread_hrs}h apart in UTC; do not treat "
                "cross-market closes as simultaneous."
            )

        if len(sorted_dates) < min_observations + 1:
            return {
                "account_id": str(account.id),
                "base_currency": account.base_currency,
                "as_of_utc": eval_now.isoformat(),
                "valuation_timestamp_policy": _VALUATION_TIMESTAMP_POLICY,
                "status": "UNAVAILABLE",
                "observations_count": max(0, len(sorted_dates) - 1),
                "synchronized_sessions_count": len(sorted_dates),
                "max_close_spread_hours": str(max_spread_hrs)
                if max_spread_hrs is not None
                else None,
                "annualized_volatility_pct": None,
                "cross_market_correlation": [],
                "currency_exposure_pct": val["currency_exposure_pct"],
                "exchange_exposure_pct": val["exchange_exposure_pct"],
                "geographic_exposure_pct": val["geographic_exposure_pct"],
                "diversification_ratio": None,
                "warnings": warnings
                + [
                    f"Only {max(0, len(sorted_dates) - 1)} synchronized verified cross-market "
                    f"returns (minimum {min_observations} required)."
                ],
            }

        # Build aligned base-currency return matrix without bridging across unverified dates
        px_mat = np.array(
            [[float(inst_series[iid][d_val][1]) for iid in ordered_iids] for d_val in sorted_dates],
            dtype=float,
        )
        ret_mat = (px_mat[1:, :] - px_mat[:-1, :]) / px_mat[:-1, :]
        ppy_pair = compute_periods_per_year("1d")
        ppy = float(ppy_pair[0]) if ppy_pair else 252.0
        cov_ann = np.cov(ret_mat, rowvar=False, ddof=1) * ppy
        if cov_ann.ndim == 0:
            cov_ann = np.array([[float(cov_ann)]], dtype=float)
        w_vec = np.array([weights_by_iid[iid] for iid in ordered_iids], dtype=float)
        port_var = float(w_vec @ cov_ann @ w_vec)
        port_vol_ann = math.sqrt(max(0.0, port_var))

        vols = np.sqrt(np.maximum(0.0, np.diag(cov_ann)))
        div_ratio = float((w_vec @ vols) / port_vol_ann) if port_vol_ann > 1e-12 else None

        corr_rows: list[dict[str, object]] = []
        n_a = len(ordered_iids)
        for i in range(n_a):
            for j in range(i + 1, n_a):
                denom = vols[i] * vols[j]
                c_val = float(cov_ann[i, j] / denom) if denom > 1e-12 else None
                lbl_a = labels_by_iid[ordered_iids[i]]
                lbl_b = labels_by_iid[ordered_iids[j]]
                corr_rows.append(
                    {
                        "pair": f"{lbl_a} / {lbl_b}",
                        "correlation": _dec_str(round_money(Decimal(f"{c_val:.8f}")))
                        if c_val is not None
                        else None,
                    }
                )

        return {
            "account_id": str(account.id),
            "base_currency": account.base_currency,
            "as_of_utc": eval_now.isoformat(),
            "valuation_timestamp_policy": _VALUATION_TIMESTAMP_POLICY,
            "status": "VERIFIED",
            "observations_count": len(sorted_dates) - 1,
            "synchronized_sessions_count": len(sorted_dates),
            "max_close_spread_hours": str(max_spread_hrs) if max_spread_hrs is not None else None,
            "annualized_volatility_pct": _dec_str(
                round_money(Decimal(f"{port_vol_ann * 100.0:.8f}"))
            ),
            "diversification_ratio": _dec_str(round_money(Decimal(f"{div_ratio:.8f}")))
            if div_ratio is not None
            else None,
            "cross_market_correlation": corr_rows,
            "currency_exposure_pct": val["currency_exposure_pct"],
            "exchange_exposure_pct": val["exchange_exposure_pct"],
            "geographic_exposure_pct": val["geographic_exposure_pct"],
            "warnings": warnings,
        }

    # ------------------------------------------------------------------
    # 6. Global Market Data Provider Compatibility Matrix
    # ------------------------------------------------------------------
    def get_provider_matrix(self, session: Session) -> dict[str, object]:
        exchanges = self.list_exchanges(session)
        reg = build_default_provider_registry()
        caps = reg.list_capabilities()
        health = {h.provider_name: h for h in reg.check_all_health(probe_network=False)}

        matrix: list[dict[str, object]] = []
        for c in caps:
            h = health.get(c.provider_name)
            matrix.append(
                {
                    "provider_name": c.provider_name,
                    "display_name": c.display_name,
                    "provider_type": c.provider_type,
                    "supported_regions": list(c.supported_regions),
                    "supported_exchanges": list(c.supported_exchanges),
                    "supported_asset_classes": list(c.supported_asset_classes),
                    "supported_timeframes": list(c.supported_timeframes),
                    "is_delayed": c.is_delayed,
                    "default_delay_minutes": c.default_delay_minutes,
                    "requires_network": c.requires_network,
                    "requires_api_key": c.requires_api_key,
                    "license_summary": c.license_summary,
                    "limitations": list(c.limitations),
                    "health_status": h.status if h else "UNKNOWN",
                }
            )
        return {
            "realtime_global_data_available": False,
            "disclaimer": (
                "No paid or scraped real-time global feeds exist in this local-first platform. "
                "Free feeds are CSV/Bhavcopy or delayed 1d EOD only."
            ),
            "exchanges": exchanges,
            "providers": matrix,
        }
