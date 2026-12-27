"""Pydantic v2 request schemas for Phase 12 Global Market Expansion & Multi-Exchange API."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from backend.api.v1.schemas import StrictDecimal


class UpsertExchangeRequest(BaseModel):
    canonical_name: str = Field(min_length=1, max_length=128)
    mic_code: str = Field(min_length=4, max_length=16)
    country_code: str = Field(min_length=2, max_length=2)
    market_region: Literal["INDIA", "GLOBAL"] = "GLOBAL"
    trading_currency: str = Field(min_length=3, max_length=3)
    timezone: str = Field(min_length=1, max_length=64)
    calendar_code: str = Field(min_length=1, max_length=32)
    trading_days: list[int] = Field(default_factory=lambda: [0, 1, 2, 3, 4])
    session_windows: dict[str, object] = Field(default_factory=dict)
    supported_asset_classes: list[str] = Field(default_factory=lambda: ["EQUITY"])
    supported_timeframes: list[str] = Field(default_factory=lambda: ["1d"])
    settlement_cycle: str = Field(default="T+1", min_length=2, max_length=16)
    settlement_conventions: dict[str, object] = Field(default_factory=dict)
    default_tick_size: StrictDecimal
    default_lot_size: StrictDecimal
    compatible_providers: list[str] = Field(default_factory=lambda: ["local_csv"])
    support_tier: Literal["PRIMARY_SUPPORTED", "RESEARCH_IMPORT_ONLY", "EXTENSIBLE_TEMPLATE"] = (
        "RESEARCH_IMPORT_ONLY"
    )
    limitations: list[str] = Field(default_factory=list)


class RecordFxRateRequest(BaseModel):
    base_currency: str = Field(min_length=3, max_length=3)
    quote_currency: str = Field(min_length=3, max_length=3)
    rate: StrictDecimal
    effective_at: datetime
    source: str = Field(default="manual_csv", min_length=1, max_length=64)
    provenance_note: str = Field(default="", max_length=255)
    is_estimated: bool = True
    verification_status: Literal["USER_ATTESTED", "UNVERIFIED", "VERIFIED"] = "USER_ATTESTED"
    recorded_by: str = Field(default="operator", min_length=1, max_length=128)
    idempotency_key: str | None = Field(default=None, max_length=128)
