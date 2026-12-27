"""Pydantic v2 request schemas for Phase 11 Paper Portfolio Lifecycle & Strategy Orchestration."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
import uuid

from pydantic import BaseModel, Field

from backend.api.v1.schemas import StrictDecimal


class TargetAllocationItemInput(BaseModel):
    instrument_id: uuid.UUID
    strategy_id: str | None = Field(default="UNASSIGNED", max_length=64)
    target_weight: StrictDecimal


class CreateAllocationDraftRequest(BaseModel):
    version_label: str = Field(min_length=1, max_length=64)
    strategy_evaluation_id: uuid.UUID | None = None
    construction_run_id: uuid.UUID | None = None
    strategy_version_id: uuid.UUID | None = None
    target_allocations: list[TargetAllocationItemInput] | None = Field(default=None, max_length=50)
    cash_reserve_pct: StrictDecimal = Decimal("0.05")
    max_gross_exposure_pct: StrictDecimal = Decimal("1.00")
    reason: str = Field(
        default="Created paper allocation draft from research outputs.",
        min_length=1,
        max_length=500,
    )
    created_by: str | None = Field(default=None, max_length=128)
    idempotency_key: str | None = Field(default=None, max_length=128)


class LifecycleActionRequest(BaseModel):
    reason: str = Field(min_length=1, max_length=500)
    notes: str | None = Field(default=None, max_length=500)


class CreateRebalanceProposalRequest(BaseModel):
    allocation_version_id: uuid.UUID
    proposal_name: str = Field(min_length=1, max_length=128)
    rebalance_threshold_pct: StrictDecimal = Decimal("0.02")
    min_trade_value: StrictDecimal = Decimal("1000")
    slippage_bps: StrictDecimal = Decimal("5")
    max_position_pct: StrictDecimal = Decimal("0.40")
    max_sector_pct: StrictDecimal = Decimal("0.60")
    fee_schedule_code: str | None = Field(default=None, max_length=64)
    as_of_utc: datetime | None = None
    idempotency_key: str | None = Field(default=None, max_length=128)


class ExecuteRebalanceProposalRequest(BaseModel):
    simulate_fill: bool = True
    reference_timeframe: str = Field(default="1d", max_length=16)


class EvaluateHealthRequest(BaseModel):
    allocation_version_id: uuid.UUID | None = None
    drift_warn_pct: StrictDecimal = Decimal("5.0")
    drift_breach_pct: StrictDecimal = Decimal("15.0")
    drawdown_warn_pct: StrictDecimal = Decimal("10.0")
    drawdown_breach_pct: StrictDecimal = Decimal("20.0")
    concentration_warn_pct: StrictDecimal = Decimal("35.0")
    concentration_breach_pct: StrictDecimal = Decimal("60.0")
    stale_allocation_days: int = Field(default=30, ge=1, le=3650)
    rejected_orders_warn_count: int = Field(default=3, ge=1, le=500)
    as_of_utc: datetime | None = None
    persist: bool = True
    idempotency_key: str | None = Field(default=None, max_length=128)
