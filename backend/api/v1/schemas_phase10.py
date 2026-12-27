"""Phase 10 Pydantic schemas for Portfolio Construction, Optimization, & Rebalancing."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Literal
import uuid

from pydantic import BaseModel, Field

from backend.api.v1.schemas import StrictDecimal


class PortfolioConstituentRequest(BaseModel):
    instrument_id: uuid.UUID
    strategy_id: str | None = Field(default=None, max_length=64)
    backtest_run_id: uuid.UUID | None = None
    min_weight: StrictDecimal = Decimal("0")
    max_weight: StrictDecimal = Decimal("1")
    expected_return_override: StrictDecimal | None = None
    target_risk_budget: StrictDecimal | None = None


class SavePortfolioConstructionConfigRequest(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    cash_reserve_pct: StrictDecimal = Decimal("0.05")
    max_position_pct: StrictDecimal = Decimal("0.35")
    max_sector_pct: StrictDecimal = Decimal("0.50")
    rebalance_frequency: Literal["WEEKLY", "MONTHLY", "QUARTERLY", "THRESHOLD", "HYBRID"] = (
        "MONTHLY"
    )
    rebalance_threshold_pct: StrictDecimal = Decimal("0.05")
    min_trade_value: StrictDecimal = Decimal("1000")
    slippage_bps: StrictDecimal = Decimal("5")
    lookback_days: int = Field(default=60, ge=20, le=2000)
    min_observations: int = Field(default=20, ge=10, le=1000)
    estimation_ratio: StrictDecimal = Decimal("0.70")
    covariance_method: Literal["SAMPLE", "LEDOIT_WOLF_SHRINKAGE"] = "LEDOIT_WOLF_SHRINKAGE"
    expected_return_method: Literal[
        "NONE", "HISTORICAL_MEAN", "USER_SUPPLIED", "JAMES_STEIN_SHRINKAGE"
    ] = "NONE"
    config_json: dict[str, object] | None = None


class RunPortfolioConstructionRequest(BaseModel):
    run_name: str = Field(min_length=1, max_length=128)
    constituents: list[PortfolioConstituentRequest] = Field(min_length=1, max_length=30)
    optimization_method: Literal[
        "EQUAL_WEIGHT",
        "MINIMUM_VARIANCE",
        "MEAN_VARIANCE",
        "RISK_PARITY",
        "MAXIMUM_DIVERSIFICATION",
        "USER_DEFINED",
    ] = "RISK_PARITY"
    covariance_method: Literal["SAMPLE", "LEDOIT_WOLF_SHRINKAGE"] = "LEDOIT_WOLF_SHRINKAGE"
    expected_return_method: Literal[
        "NONE", "HISTORICAL_MEAN", "USER_SUPPLIED", "JAMES_STEIN_SHRINKAGE"
    ] = "NONE"
    cash_reserve_pct: StrictDecimal = Decimal("0.05")
    max_position_pct: StrictDecimal = Decimal("0.40")
    max_sector_pct: StrictDecimal = Decimal("0.60")
    sector_limits: dict[str, StrictDecimal] | None = None
    risk_free_rate: StrictDecimal = Decimal("0")
    risk_aversion: StrictDecimal | None = None
    lookback_days: int = Field(default=60, ge=20, le=2000)
    min_observations: int = Field(default=20, ge=10, le=1000)
    estimation_ratio: StrictDecimal = Decimal("0.70")
    user_weights: dict[str, StrictDecimal] | None = None
    config_id: uuid.UUID | None = None
    as_of_utc: datetime | None = None
    persist: bool = True
    idempotency_key: str | None = Field(default=None, max_length=128)


class ComparePortfoliosRequest(BaseModel):
    constituents: list[PortfolioConstituentRequest] = Field(min_length=1, max_length=30)
    cash_reserve_pct: StrictDecimal = Decimal("0.05")
    max_position_pct: StrictDecimal = Decimal("0.40")
    max_sector_pct: StrictDecimal = Decimal("0.60")
    sector_limits: dict[str, StrictDecimal] | None = None
    covariance_method: Literal["SAMPLE", "LEDOIT_WOLF_SHRINKAGE"] = "LEDOIT_WOLF_SHRINKAGE"
    expected_return_method: Literal[
        "NONE", "HISTORICAL_MEAN", "USER_SUPPLIED", "JAMES_STEIN_SHRINKAGE"
    ] = "JAMES_STEIN_SHRINKAGE"
    risk_free_rate: StrictDecimal = Decimal("0")
    lookback_days: int = Field(default=60, ge=20, le=2000)
    min_observations: int = Field(default=20, ge=10, le=1000)
    estimation_ratio: StrictDecimal = Decimal("0.70")
    slippage_bps: StrictDecimal = Decimal("5")
    fee_bps: StrictDecimal = Decimal("10")
    user_weights: dict[str, StrictDecimal] | None = None
    as_of_utc: datetime | None = None


class PreviewRebalanceRequest(BaseModel):
    simulation_name: str = Field(min_length=1, max_length=128)
    target_weights_by_instrument: dict[uuid.UUID, StrictDecimal]
    cash_reserve_pct: StrictDecimal = Decimal("0.05")
    max_position_pct: StrictDecimal = Decimal("0.40")
    max_sector_pct: StrictDecimal = Decimal("0.60")
    rebalance_threshold_pct: StrictDecimal = Decimal("0.02")
    min_trade_value: StrictDecimal = Decimal("1000")
    slippage_bps: StrictDecimal = Decimal("5")
    rebalance_frequency: Literal["WEEKLY", "MONTHLY", "QUARTERLY", "THRESHOLD", "HYBRID"] = (
        "MONTHLY"
    )
    fee_schedule_code: str | None = Field(default=None, max_length=64)
    construction_run_id: uuid.UUID | None = None
    as_of_utc: datetime | None = None
    persist: bool = True
    idempotency_key: str | None = Field(default=None, max_length=128)


class RunRebalanceBacktestRequest(BaseModel):
    simulation_name: str = Field(min_length=1, max_length=128)
    instrument_ids: list[uuid.UUID] = Field(min_length=1, max_length=30)
    start_date: date
    end_date: date
    optimization_method: Literal[
        "EQUAL_WEIGHT",
        "MINIMUM_VARIANCE",
        "MEAN_VARIANCE",
        "RISK_PARITY",
        "MAXIMUM_DIVERSIFICATION",
        "USER_DEFINED",
    ] = "RISK_PARITY"
    covariance_method: Literal["SAMPLE", "LEDOIT_WOLF_SHRINKAGE"] = "LEDOIT_WOLF_SHRINKAGE"
    expected_return_method: Literal[
        "NONE", "HISTORICAL_MEAN", "USER_SUPPLIED", "JAMES_STEIN_SHRINKAGE"
    ] = "NONE"
    rebalance_frequency: Literal["WEEKLY", "MONTHLY", "QUARTERLY", "THRESHOLD", "HYBRID"] = (
        "MONTHLY"
    )
    rebalance_every_n_days: int | None = Field(default=None, ge=1, le=252)
    rebalance_threshold_pct: StrictDecimal = Decimal("0.05")
    lookback_days: int = Field(default=30, ge=15, le=1000)
    cash_reserve_pct: StrictDecimal = Decimal("0.05")
    max_position_pct: StrictDecimal = Decimal("0.50")
    max_sector_pct: StrictDecimal = Decimal("0.70")
    fee_bps: StrictDecimal = Decimal("10")
    slippage_bps: StrictDecimal = Decimal("5")
    initial_capital: StrictDecimal = Decimal("100000")
    benchmark_instrument_id: uuid.UUID | None = None
    user_weights_by_instrument: dict[uuid.UUID, StrictDecimal] | None = None
    as_of_utc: datetime | None = None
    persist: bool = True
    idempotency_key: str | None = Field(default=None, max_length=128)
