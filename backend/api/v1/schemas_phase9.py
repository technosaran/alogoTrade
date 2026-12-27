"""Phase 9 Pydantic schemas for Portfolio Intelligence & Advanced Risk Management."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
import uuid

from pydantic import BaseModel, Field, field_validator

from backend.api.v1.schemas import StrictDecimal


class UpdatePortfolioRiskLimitsRequest(BaseModel):
    max_single_instrument_pct: StrictDecimal = Decimal("0.25")
    warn_single_instrument_pct: StrictDecimal = Decimal("0.20")
    max_sector_pct: StrictDecimal = Decimal("0.40")
    warn_sector_pct: StrictDecimal = Decimal("0.32")
    max_portfolio_drawdown_pct: StrictDecimal = Decimal("0.20")
    warn_portfolio_drawdown_pct: StrictDecimal = Decimal("0.15")
    max_gross_exposure_pct: StrictDecimal = Decimal("1.00")
    warn_gross_exposure_pct: StrictDecimal = Decimal("0.90")
    min_cash_reserve_pct: StrictDecimal = Decimal("0.05")
    warn_cash_reserve_pct: StrictDecimal = Decimal("0.10")
    max_correlated_exposure_pct: StrictDecimal = Decimal("0.50")
    warn_correlated_exposure_pct: StrictDecimal = Decimal("0.40")
    max_portfolio_volatility_pct: StrictDecimal = Decimal("0.35")
    warn_portfolio_volatility_pct: StrictDecimal = Decimal("0.28")
    correlation_threshold: StrictDecimal = Decimal("0.70")
    lookback_days: int = Field(default=60, ge=20, le=2000)
    confidence_level: StrictDecimal = Decimal("0.95")
    fail_closed_on_missing_data: bool = True

    @field_validator("fail_closed_on_missing_data")
    @classmethod
    def _require_fail_closed(cls, value: bool) -> bool:
        if not value:
            raise ValueError(
                "fail_closed_on_missing_data cannot be disabled; missing or unreliable risk "
                "data must always remain UNAVAILABLE."
            )
        return True


class EvaluateRiskLimitsRequest(BaseModel):
    as_of_utc: datetime | None = None
    persist_breaches: bool = True
    idempotency_key: str | None = Field(default=None, max_length=128)


class CaptureRiskSnapshotRequest(BaseModel):
    as_of_utc: datetime | None = None


class HypotheticalStressScenarioRequest(BaseModel):
    scenario_name: str = Field(min_length=1, max_length=128)
    as_of_utc: datetime | None = None
    market_shock_pct: StrictDecimal | None = None
    instrument_shocks_pct: dict[str, StrictDecimal] | None = None
    sector_shocks_pct: dict[str, StrictDecimal] | None = None
    volatility_multiplier: StrictDecimal | None = None
    persist: bool = True


class HistoricalStressScenarioRequest(BaseModel):
    scenario_name: str = Field(min_length=1, max_length=128)
    start_date: date
    end_date: date
    as_of_utc: datetime | None = None
    sector_filter: str | None = Field(default=None, max_length=64)
    persist: bool = True


class BacktestRiskProfileQuery(BaseModel):
    confidence_level: StrictDecimal = Decimal("0.95")
    rolling_window: int = Field(default=20, ge=5, le=500)
    benchmark_instrument_id: uuid.UUID | None = None
