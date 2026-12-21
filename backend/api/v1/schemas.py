"""Pydantic v2 API schemas enforcing string-encoded Decimal values."""

from datetime import date, datetime, time
from decimal import Decimal
from typing import Annotated, Literal
import uuid

from pydantic import BaseModel, BeforeValidator, Field, PlainSerializer

from backend.core.domain import (
    AssetClass,
    ExecutionEnvironment,
    MarketRegion,
    OrderSide,
    OrderType,
    TimeInForce,
)
from backend.core.money import format_decimal, to_decimal

StrictDecimal = Annotated[
    Decimal,
    BeforeValidator(to_decimal),
    PlainSerializer(format_decimal, return_type=str),
]


class RegisterInstrumentRequest(BaseModel):
    symbol: str = Field(min_length=1, max_length=64)
    exchange: str = Field(min_length=1, max_length=32)
    region: MarketRegion
    asset_class: AssetClass
    currency: str = Field(min_length=3, max_length=3)
    tick_size: StrictDecimal
    lot_size: StrictDecimal
    calendar_code: str = Field(min_length=1, max_length=32)
    timezone: str | None = None
    isin: str | None = Field(default=None, max_length=32)
    segment: str = Field(default="CASH", max_length=32)


class InstrumentResponse(BaseModel):
    id: uuid.UUID
    symbol: str
    exchange: str
    region: str
    asset_class: str
    currency: str
    tick_size: StrictDecimal
    lot_size: StrictDecimal
    calendar_code: str
    timezone: str
    isin: str | None
    segment: str
    is_active: bool
    created_at: datetime


class CalendarStatusResponse(BaseModel):
    calendar_code: str
    exchange: str
    timezone: str
    calendar_version: str
    evaluated_at_utc: datetime
    local_timestamp: datetime
    is_open: bool
    reason: str
    session_open_local: time | None
    session_close_local: time | None
    override_name: str | None = None
    completeness_status: str = "SAMPLE_DEFAULT"
    coverage_known: bool = True
    override_type: str | None = None


class CalendarOverrideRequest(BaseModel):
    session_date: date
    name: str = Field(min_length=1, max_length=128)
    override_type: Literal["HOLIDAY", "EMERGENCY_CLOSURE", "EARLY_CLOSE", "SPECIAL_SESSION"] = (
        "HOLIDAY"
    )
    is_closed: bool = True
    open_local: time | None = None
    close_local: time | None = None
    version: str = Field(default="2026.1", min_length=1, max_length=32)


class CalendarImportRequest(BaseModel):
    format: Literal["json", "csv"] = "json"
    payload_text: str = Field(min_length=2)
    version: str = Field(min_length=1, max_length=32)
    completeness_status: Literal["COMPLETE", "SAMPLE_DEFAULT"] = "COMPLETE"
    coverage_start_date: date
    coverage_end_date: date


class CalendarImportResponse(BaseModel):
    calendar_code: str
    version: str
    completeness_status: str
    coverage_start_date: date | None
    coverage_end_date: date | None
    overrides_upserted: int


class IngestMarketDataRequest(BaseModel):
    instrument_id: uuid.UUID
    provider: Literal["csv", "stooq_eod"] = "csv"
    timeframe: str = Field(default="1d", min_length=1, max_length=16)
    csv_text: str | None = None
    stooq_symbol: str | None = None
    start_date: date | None = None
    end_date: date | None = None
    is_adjusted: bool = False


class IngestionSummaryResponse(BaseModel):
    run_id: uuid.UUID
    provider: str
    bars_inserted: int
    bars_skipped: int
    is_delayed: bool
    delay_minutes: int
    license_note: str


class OhlcvBarResponse(BaseModel):
    id: int
    instrument_id: uuid.UUID
    timeframe: str
    bar_timestamp: datetime
    open: StrictDecimal
    high: StrictDecimal
    low: StrictDecimal
    close: StrictDecimal
    volume: StrictDecimal
    source: str
    is_delayed: bool
    delay_minutes: int
    license_note: str
    is_adjusted: bool


class RiskPolicyResponse(BaseModel):
    id: uuid.UUID
    name: str
    max_order_notional: StrictDecimal
    max_position_pct: StrictDecimal
    max_daily_loss: StrictDecimal
    max_open_orders: int
    enforce_market_hours: bool
    allow_short_selling: bool
    daily_loss_scope: str = "ACCOUNT"
    is_active: bool
    updated_at: datetime


class UpdateRiskPolicyRequest(BaseModel):
    max_order_notional: StrictDecimal
    max_position_pct: StrictDecimal
    max_daily_loss: StrictDecimal
    max_open_orders: int = Field(ge=1)
    enforce_market_hours: bool


class CreateAccountRequest(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    base_currency: str = Field(min_length=3, max_length=3)
    initial_cash: StrictDecimal
    reporting_timezone: str = Field(default="UTC", min_length=1, max_length=64)


class PositionValuationResponse(BaseModel):
    instrument_id: uuid.UUID
    symbol: str
    exchange: str
    currency: str
    quantity: StrictDecimal
    avg_entry_price: StrictDecimal
    realized_pnl: StrictDecimal
    latest_close: StrictDecimal | None
    latest_bar_timestamp: datetime | None
    market_value: StrictDecimal | None
    unrealized_pnl: StrictDecimal | None


class AccountSnapshotResponse(BaseModel):
    account_id: uuid.UUID
    name: str
    environment: str
    base_currency: str
    reporting_timezone: str = "UTC"
    cash_balance: StrictDecimal
    reserved_cash: StrictDecimal
    available_cash: StrictDecimal
    realized_pnl: StrictDecimal
    unrealized_pnl: StrictDecimal | None
    equity_value: StrictDecimal | None
    positions: list[PositionValuationResponse]


class LedgerPostingResponse(BaseModel):
    id: int
    account_code: str
    account_category: str
    side: str
    currency: str
    amount: StrictDecimal
    description: str


class JournalEntryResponse(BaseModel):
    id: uuid.UUID
    reference_type: str
    reference_id: str
    currency: str
    memo: str
    occurred_at: datetime
    postings: list[LedgerPostingResponse]


class TrialBalanceResponse(BaseModel):
    account_id: uuid.UUID
    currency: str
    total_debits: StrictDecimal
    total_credits: StrictDecimal
    ledger_available_cash: StrictDecimal
    ledger_reserved_cash: StrictDecimal
    account_cash_balance: StrictDecimal
    account_reserved_cash: StrictDecimal
    is_balanced: bool


class SubmitOrderRequest(BaseModel):
    account_id: uuid.UUID
    instrument_id: uuid.UUID
    side: OrderSide
    order_type: OrderType
    quantity: StrictDecimal
    limit_price: StrictDecimal | None = None
    stop_price: StrictDecimal | None = None
    time_in_force: TimeInForce = TimeInForce.DAY
    strategy_id: str = Field(default="manual-paper", min_length=1, max_length=64)
    fee_schedule_code: str | None = None
    reference_timeframe: Literal["1m", "5m", "15m", "1h", "1d"] | None = None
    environment: ExecutionEnvironment = ExecutionEnvironment.PAPER
    simulate_fill: bool = True


class CancelOrderRequest(BaseModel):
    reason: str = Field(default="User requested cancellation", min_length=1, max_length=255)


class OrderResponse(BaseModel):
    id: uuid.UUID
    account_id: uuid.UUID
    instrument_id: uuid.UUID
    idempotency_key: str
    client_order_id: str
    environment: str
    strategy_id: str
    side: str
    order_type: str
    time_in_force: str
    quantity: StrictDecimal
    filled_quantity: StrictDecimal
    limit_price: StrictDecimal | None
    stop_price: StrictDecimal | None
    status: str
    rejection_reason: str | None
    fee_schedule_code: str | None
    reserved_cash_amount: StrictDecimal
    idempotent_replay: bool = False
    created_at: datetime
    updated_at: datetime


class OrderTransitionResponse(BaseModel):
    id: int
    from_status: str | None
    to_status: str
    reason: str
    metadata: dict[str, object]
    occurred_at: datetime


class OrderFillResponse(BaseModel):
    id: uuid.UUID
    external_fill_id: str
    fill_quantity: StrictDecimal
    fill_price: StrictDecimal
    reference_price: StrictDecimal
    slippage_bps: StrictDecimal
    slippage_cost: StrictDecimal
    commission: StrictDecimal
    tax_cost: StrictDecimal
    exchange_fee: StrictDecimal
    other_charges: StrictDecimal
    fee_schedule_code: str
    fees_are_estimate: bool
    net_cash_delta: StrictDecimal
    filled_at: datetime


class RiskEvaluationResponse(BaseModel):
    id: uuid.UUID
    policy_id: uuid.UUID
    approved: bool
    reason: str
    rule_results: dict[str, object]
    evaluated_at: datetime


class OrderDetailResponse(BaseModel):
    order: OrderResponse
    transitions: list[OrderTransitionResponse]
    fills: list[OrderFillResponse]
    risk_evaluations: list[RiskEvaluationResponse]


class AuditEventResponse(BaseModel):
    id: int
    request_id: str
    event_type: str
    entity_type: str
    entity_id: str
    actor: str
    payload: dict[str, object]
    occurred_at: datetime


class FeeScheduleResponse(BaseModel):
    schedule_code: str
    name: str
    region: str
    exchange: str
    segment: str
    currency: str
    effective_from: date
    effective_to: date | None
    is_estimate: bool
    commission_bps: StrictDecimal
    commission_flat: StrictDecimal
    min_commission: StrictDecimal
    stt_buy_bps: StrictDecimal
    stt_sell_bps: StrictDecimal
    exchange_txn_bps: StrictDecimal
    sebi_turnover_bps: StrictDecimal
    stamp_duty_buy_bps: StrictDecimal
    gst_on_charges_bps: StrictDecimal
    sec_sell_bps: StrictDecimal
    notes: str
