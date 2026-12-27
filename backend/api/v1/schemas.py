"""Pydantic v2 API schemas enforcing string-encoded Decimal values."""

from datetime import date, datetime, time
from decimal import Decimal
from typing import Annotated, Any, Literal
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
    sector: str | None = Field(default=None, max_length=64)
    industry: str | None = Field(default=None, max_length=64)
    base_currency: str | None = Field(default=None, min_length=3, max_length=3)
    quote_currency: str | None = Field(default=None, min_length=3, max_length=3)
    lifecycle_status: str = Field(default="ACTIVE", max_length=24)
    underlying_symbol: str | None = Field(default=None, max_length=64)
    expiry_date: date | None = None
    strike_price: StrictDecimal | None = None
    option_type: str | None = Field(default=None, max_length=8)


class InstrumentResponse(BaseModel):
    id: uuid.UUID
    symbol: str
    exchange: str
    region: str
    asset_class: str
    currency: str
    base_currency: str | None = None
    quote_currency: str | None = None
    tick_size: StrictDecimal
    lot_size: StrictDecimal
    calendar_code: str
    timezone: str
    isin: str | None
    segment: str
    sector: str | None = None
    industry: str | None = None
    is_active: bool
    lifecycle_status: str = "ACTIVE"
    underlying_symbol: str | None = None
    expiry_date: date | None = None
    strike_price: StrictDecimal | None = None
    option_type: str | None = None
    delisted_at: datetime | None = None
    created_at: datetime


class InstrumentClassificationUpdateRequest(BaseModel):
    sector: str | None = Field(default=None, max_length=64)
    industry: str | None = Field(default=None, max_length=64)
    source: str = Field(default="manual-operator", min_length=2, max_length=128)


class CalendarSummaryResponse(BaseModel):
    code: str
    exchange: str
    timezone: str
    session_open_local: time
    session_close_local: time
    version: str
    coverage_start_date: date | None
    coverage_end_date: date | None
    verification_status: str
    source_name: str | None = None
    source_url: str | None = None
    document_reference: str | None = None
    source_document_checksum: str | None = None
    verification_method: str | None = None
    verified_at: datetime | None = None
    verification_expires_at: datetime | None = None
    imported_at: datetime | None = None
    imported_by: str | None = None
    verified_by: str | None = None
    status_change_reason: str | None = None
    updated_at: datetime


class CalendarVerificationHistoryResponse(BaseModel):
    id: uuid.UUID
    calendar_code: str
    calendar_version: str
    previous_status: str | None
    new_status: str
    coverage_start_date: date | None
    coverage_end_date: date | None
    source_name: str | None
    source_url: str | None
    document_reference: str | None
    source_document_checksum: str | None
    verification_method: str | None
    actor: str
    reason: str
    imported_at: datetime | None
    verified_at: datetime | None
    verification_expires_at: datetime | None
    recorded_at: datetime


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
    verification_status: str = "SAMPLE_DEFAULT"
    completeness_status: str = "SAMPLE_DEFAULT"
    coverage_known: bool = True
    override_type: str | None = None
    source_name: str | None = None
    verification_method: str | None = None
    verified_at: datetime | None = None
    verification_expires_at: datetime | None = None
    verified_for_market_hours: bool = False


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
    verification_status: str = "USER_ATTESTED"
    completeness_status: str | None = None
    coverage_start_date: date
    coverage_end_date: date
    source_name: str | None = Field(default=None, max_length=255)
    verification_source: str | None = Field(default=None, max_length=255)
    source_url: str | None = Field(default=None, max_length=512)
    document_reference: str | None = Field(default=None, max_length=255)
    source_document_checksum: str | None = Field(default=None, max_length=80)
    actor: str = Field(default="manual-operator", min_length=2, max_length=128)
    reason: str | None = Field(default=None, max_length=500)


class CalendarImportResponse(BaseModel):
    calendar_code: str
    version: str
    previous_status: str
    verification_status: str
    coverage_start_date: date | None
    coverage_end_date: date | None
    overrides_upserted: int
    source_name: str | None = None
    source_url: str | None = None
    document_reference: str | None = None
    source_document_checksum: str | None = None
    verification_method: str | None = None
    imported_at: datetime
    imported_by: str
    reason: str
    is_verified: bool = False
    verification_note: str


class IngestMarketDataRequest(BaseModel):
    instrument_id: uuid.UUID
    provider: Literal["csv", "nse_bhavcopy_csv", "stooq_eod"] = "csv"
    timeframe: str = Field(default="1d", min_length=1, max_length=16)
    csv_text: str | None = Field(default=None, max_length=5_000_000)
    stooq_symbol: str | None = None
    source_symbol: str | None = Field(default=None, max_length=128)
    start_date: date | None = None
    end_date: date | None = None
    is_adjusted: bool = False
    is_delayed: bool | None = None
    delay_minutes: int | None = Field(default=None, ge=0)


class IngestionSummaryResponse(BaseModel):
    run_id: uuid.UUID
    provider: str
    bars_inserted: int
    bars_skipped: int
    bars_conflicted: int = 0
    is_delayed: bool
    delay_minutes: int
    license_note: str
    raw_payload_checksum_sha256: str | None = None
    data_quality_event_count: int = 0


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
    source_symbol: str | None = None
    raw_timestamp_str: str | None = None
    is_delayed: bool
    delay_minutes: int
    license_note: str
    is_adjusted: bool
    adjustment_factor: StrictDecimal = Decimal("1")
    verification_status: str = "UNVERIFIED"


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
    kill_switch_enabled: bool = False
    is_active: bool
    updated_at: datetime


class UpdateRiskPolicyRequest(BaseModel):
    max_order_notional: StrictDecimal
    max_position_pct: StrictDecimal
    max_daily_loss: StrictDecimal
    max_open_orders: int = Field(ge=1)
    enforce_market_hours: bool
    kill_switch_enabled: bool | None = None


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
    paper_session_id: uuid.UUID | None = None
    eligible_after_ts: datetime | None = None


class CancelOrderRequest(BaseModel):
    reason: str = Field(default="User requested cancellation", min_length=1, max_length=255)


class OrderResponse(BaseModel):
    id: uuid.UUID
    account_id: uuid.UUID
    instrument_id: uuid.UUID
    paper_session_id: uuid.UUID | None = None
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
    stop_triggered: bool = False
    status: str
    rejection_reason: str | None
    fee_schedule_code: str | None
    reserved_cash_amount: StrictDecimal
    eligible_after_ts: datetime | None = None
    last_evaluated_bar_ts: datetime | None = None
    expires_at_utc: datetime | None = None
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


# ---------------------------------------------------------------------------
# Phase 2: Historical Datasets, Indicators, Strategies, Backtesting Schemas
# ---------------------------------------------------------------------------


class ImportHistoricalDatasetRequest(BaseModel):
    instrument_id: uuid.UUID
    timeframe: Literal["1m", "5m", "15m", "1h", "1d"] = "1d"
    csv_text: str = Field(min_length=10)
    source: str = Field(default="local_csv", min_length=1, max_length=64)
    license_note: str = Field(
        default="User-supplied historical CSV dataset; offline research only.",
        min_length=1,
        max_length=255,
    )
    is_adjusted: bool = False
    fail_on_invalid_rows: bool = True
    expected_start_date: date | None = None
    expected_end_date: date | None = None
    require_complete_calendar: bool = False


class HistoricalDatasetResponse(BaseModel):
    id: uuid.UUID
    instrument_id: uuid.UUID
    exchange: str
    symbol: str
    timeframe: str
    version: int
    dataset_tag: str
    source: str
    license_note: str
    is_adjusted: bool
    parent_dataset_id: uuid.UUID | None = None
    adjustment_metadata_json: dict[str, Any] | None = None
    status: str
    record_count: int
    accepted_count: int
    rejected_count: int
    missing_bars_count: int
    start_timestamp: datetime
    end_timestamp: datetime
    source_timezone: str
    normalized_timezone: str
    checksum_sha256: str
    imported_at: datetime


class DatasetBarPreviewResponse(BaseModel):
    bar_index: int
    bar_timestamp: datetime
    open: StrictDecimal
    high: StrictDecimal
    low: StrictDecimal
    close: StrictDecimal
    volume: StrictDecimal


class HistoricalDatasetReportResponse(BaseModel):
    dataset: HistoricalDatasetResponse
    validation_report: dict[str, object]
    bars_preview: list[DatasetBarPreviewResponse]


class DeriveAdjustedDatasetRequest(BaseModel):
    include_dividends: bool = False
    eligibility_policy: Literal["VERIFIED_ONLY", "INCLUDE_UNVERIFIED"] = "VERIFIED_ONLY"
    include_unverified: bool = False
    ca_cutoff_mode: Literal["POINT_IN_TIME", "CURRENT_RETROSPECTIVE"] = "POINT_IN_TIME"
    ca_cutoff_date: date | None = None
    rights_entitlement_policy: (
        Literal["SUBSCRIBE", "SELL_ENTITLEMENT", "EXPIRE", "IGNORE"] | None
    ) = None
    rights_entitlement_sale_price: StrictDecimal | None = None
    fail_on_unavailable_adjustment: bool = True
    dataset_tag: str | None = Field(default=None, max_length=128)


class IndicatorCalculationResponse(BaseModel):
    dataset_id: uuid.UUID
    dataset_version: int
    timeframe: str
    timestamps: list[datetime]
    closes: list[StrictDecimal]
    series: dict[str, list[StrictDecimal | None]]
    adjustment_provenance: dict[str, Any] | None = None


class StrategyParameterSpecResponse(BaseModel):
    name: str
    param_type: str
    default: int | str
    description: str
    min_value: str | None = None
    max_value: str | None = None
    choices: list[str] = []


class StrategyDefinitionResponse(BaseModel):
    strategy_id: str
    name: str
    description: str
    version: str
    supported_asset_classes: list[str]
    supported_regions: list[str]
    supported_timeframes: list[str]
    parameters: list[StrategyParameterSpecResponse]
    entry_conditions: str
    exit_conditions: str
    position_sizing: str
    risk_constraints: str
    disclaimer: str


class ValidateStrategyRequest(BaseModel):
    strategy_id: str = Field(min_length=1, max_length=64)
    parameters: dict[str, object] = Field(default_factory=dict)
    instrument_id: uuid.UUID | None = None
    timeframe: Literal["1m", "5m", "15m", "1h", "1d"] | None = None


class ValidateStrategyResponse(BaseModel):
    valid: bool
    strategy_id: str
    strategy_version: str
    normalized_parameters: dict[str, object]


class BacktestRiskConfigRequest(BaseModel):
    max_position_pct: StrictDecimal = Decimal("1.00")
    max_capital_allocation_pct: StrictDecimal = Decimal("1.00")
    max_order_notional: StrictDecimal = Decimal("10000000")
    max_daily_loss: StrictDecimal | None = None
    max_drawdown_pct: StrictDecimal = Decimal("0.50")


class CorporateActionRequest(BaseModel):
    ex_date: date
    action_type: Literal["SPLIT", "DIVIDEND"]
    ratio: StrictDecimal
    source: str = Field(default="manual_user_entry", min_length=1, max_length=128)
    note: str = Field(default="", max_length=255)
    is_manual_override: Literal[True] = True


class RunBacktestRequest(BaseModel):
    dataset_id: uuid.UUID
    strategy_id: str = Field(min_length=1, max_length=64)
    strategy_params: dict[str, object] = Field(default_factory=dict)
    initial_capital: StrictDecimal
    fee_schedule_code: str | None = None
    slippage_bps: StrictDecimal = Decimal("5")
    volume_impact_bps: StrictDecimal = Decimal("0")
    max_participation_rate: StrictDecimal = Decimal("0.10")
    gap_policy: Literal["REJECT_INCOMPLETE", "ALLOW_GAPS_EXPLICIT"] = "REJECT_INCOMPLETE"
    risk_free_rate: StrictDecimal = Decimal("0")
    execution_dataset_id: uuid.UUID | None = None
    corporate_actions: list[CorporateActionRequest] = Field(default_factory=list)
    risk_config: BacktestRiskConfigRequest = Field(default_factory=BacktestRiskConfigRequest)
    start_timestamp: datetime | None = None
    end_timestamp: datetime | None = None
    adjustment_mode: Literal["DATASET_DEFAULT", "CA_ADJUSTED"] = "DATASET_DEFAULT"
    ca_eligibility_policy: Literal["VERIFIED_ONLY", "INCLUDE_UNVERIFIED"] = "VERIFIED_ONLY"
    include_unverified_ca: bool = False
    include_dividend_adjustments: bool = False
    ca_cutoff_mode: Literal["POINT_IN_TIME", "CURRENT_RETROSPECTIVE"] = "POINT_IN_TIME"
    ca_cutoff_date: date | None = None
    rights_entitlement_policy: (
        Literal["SUBSCRIBE", "SELL_ENTITLEMENT", "EXPIRE", "IGNORE"] | None
    ) = None
    rights_entitlement_sale_price: StrictDecimal | None = None


class BacktestRunResponse(BaseModel):
    id: uuid.UUID
    reproduced_from_run_id: uuid.UUID | None
    dataset_id: uuid.UUID
    dataset_version: int
    dataset_checksum_sha256: str
    instrument_id: uuid.UUID
    timeframe: str
    strategy_id: str
    strategy_version: str
    strategy_params: dict[str, object]
    initial_capital: StrictDecimal
    final_equity: StrictDecimal
    fee_schedule_code: str
    fee_schedule_snapshot: dict[str, object]
    slippage_bps: StrictDecimal
    volume_impact_bps: StrictDecimal
    max_participation_rate: StrictDecimal
    execution_dataset_id: uuid.UUID | None
    session_minutes_per_day: int
    corporate_actions: list[dict[str, object]] | None
    gap_policy: str
    execution_model: str
    risk_free_rate: StrictDecimal
    finished_with_open_position: bool
    open_position: dict[str, object] | None
    risk_config: dict[str, object]
    assumptions: dict[str, object]
    metrics: dict[str, object]
    engine_version: str
    start_timestamp: datetime
    end_timestamp: datetime
    status: str
    created_at: datetime
    completed_at: datetime


class BacktestTradeResponse(BaseModel):
    id: int
    entry_bar_index: int
    exit_bar_index: int
    entry_timestamp: datetime
    exit_timestamp: datetime
    side: str
    quantity: StrictDecimal
    entry_price: StrictDecimal
    exit_price: StrictDecimal
    gross_pnl: StrictDecimal
    fees_and_taxes: StrictDecimal
    slippage_cost: StrictDecimal
    net_pnl: StrictDecimal
    return_pct: StrictDecimal
    holding_bars: int
    holding_seconds: int
    entry_reason: str
    exit_reason: str


class BacktestOrderResponse(BaseModel):
    id: uuid.UUID
    logical_order_id: uuid.UUID | None
    event_sequence: int
    signal_bar_index: int
    signal_timestamp: datetime
    execution_bar_index: int | None
    execution_timestamp: datetime | None
    side: str
    order_type: str
    quantity: StrictDecimal
    event_fill_quantity: StrictDecimal
    filled_quantity: StrictDecimal
    remaining_quantity: StrictDecimal
    limit_price: StrictDecimal | None
    stop_price: StrictDecimal | None
    fill_price: StrictDecimal | None
    status: str
    reason: str


class BacktestEquityPointResponse(BaseModel):
    bar_index: int
    bar_timestamp: datetime
    position_quantity: StrictDecimal
    cash_balance: StrictDecimal
    market_value: StrictDecimal
    equity: StrictDecimal
    drawdown_amount: StrictDecimal
    drawdown_pct: StrictDecimal
    daily_realized_pnl: StrictDecimal


class CompareBacktestsRequest(BaseModel):
    run_ids: list[uuid.UUID] = Field(min_length=2, max_length=10)


class BacktestComparisonItemResponse(BaseModel):
    run: BacktestRunResponse
    equity_curve: list[BacktestEquityPointResponse]


class BacktestComparisonResponse(BaseModel):
    dataset_id: uuid.UUID
    dataset_version: int
    dataset_checksum_sha256: str
    instrument_id: uuid.UUID
    timeframe: str
    start_timestamp: datetime
    end_timestamp: datetime
    initial_capital: StrictDecimal
    fee_schedule_code: str
    slippage_bps: StrictDecimal
    volume_impact_bps: StrictDecimal
    max_participation_rate: StrictDecimal
    execution_dataset_id: uuid.UUID | None
    session_minutes_per_day: int
    gap_policy: str
    execution_model: str
    risk_free_rate: StrictDecimal
    runs: list[BacktestComparisonItemResponse]


# ---------------------------------------------------------------------------
# Phase 3: Paper Trading Sessions, Event Execution & Reconciliation Schemas
# ---------------------------------------------------------------------------


class CreatePaperSessionRequest(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    account_id: uuid.UUID
    instrument_id: uuid.UUID
    strategy_id: str = Field(default="manual-paper", min_length=1, max_length=64)
    strategy_params: dict[str, object] = Field(default_factory=dict)
    timeframe: Literal["1m", "5m", "15m", "1h", "1d"] = "1d"
    slippage_bps: StrictDecimal | None = None
    max_participation_rate: StrictDecimal | None = None
    fee_schedule_code: str | None = Field(default=None, max_length=64)
    gap_policy: Literal["REJECT_INCOMPLETE", "ALLOW_GAPS_EXPLICIT"] = "REJECT_INCOMPLETE"


class PaperSessionStopRequest(BaseModel):
    reason: str = Field(default="Stopped by operator", min_length=1, max_length=255)
    cancel_open_orders: bool = False


class PaperSessionTransitionRequest(BaseModel):
    reason: str = Field(default="Operator action", min_length=1, max_length=255)


class ProcessMarketBarRequest(BaseModel):
    bar_id: int = Field(ge=1)
    as_of_utc: datetime | None = None
    generate_strategy_signal: bool = True


class ProcessPendingBarsRequest(BaseModel):
    as_of_utc: datetime | None = None
    limit: int = Field(default=500, ge=1, le=2000)


class PaperSessionResponse(BaseModel):
    id: uuid.UUID
    name: str
    account_id: uuid.UUID
    instrument_id: uuid.UUID
    strategy_id: str
    strategy_params: dict[str, object]
    timeframe: str
    status: str
    slippage_bps: StrictDecimal
    max_participation_rate: StrictDecimal
    fee_schedule_code: str | None
    gap_policy: str = "REJECT_INCOMPLETE"
    last_processed_bar_ts: datetime | None
    processed_bars_count: int
    started_at: datetime | None
    paused_at: datetime | None
    stopped_at: datetime | None
    created_at: datetime
    updated_at: datetime


class PaperSessionEventResponse(BaseModel):
    id: int
    paper_session_id: uuid.UUID
    event_type: str
    bar_id: int | None
    bar_timestamp: datetime | None
    idempotency_key: str
    orders_evaluated: int
    orders_filled: int
    orders_expired: int
    summary: str
    details_json: dict[str, object]
    occurred_at: datetime


class BarProcessingResponse(BaseModel):
    session_id: uuid.UUID
    bar_id: int
    bar_timestamp: datetime
    status: str
    idempotent_replay: bool
    gap_detected: bool
    orders_evaluated: int
    orders_filled: int
    orders_expired: int
    strategy_orders_submitted: int
    summary: str
    order_outcomes: list[dict[str, object]]
    gap_policy: str = "REJECT_INCOMPLETE"
    execution_decision: str = "EXECUTED"


class ApplyPortfolioCorporateActionRequest(BaseModel):
    instrument_id: uuid.UUID
    action_type: Literal["SPLIT", "DIVIDEND", "RIGHTS"]
    ex_date: date
    effective_at: datetime | None = None
    ratio: StrictDecimal
    rounding_mode: Literal["ROUND_DOWN", "ROUND_HALF_UP", "EXACT"] = "ROUND_DOWN"
    rights_policy: Literal["SUBSCRIBE", "SELL_ENTITLEMENT", "EXPIRE", "IGNORE"] | None = None
    subscription_price: StrictDecimal | None = None
    entitlement_sale_price: StrictDecimal | None = None
    allow_partial_subscription: bool = False
    source: str = Field(default="manual_user_entry", min_length=1, max_length=128)
    note: str = Field(default="", max_length=500)
    is_manual_override: bool = True


class PortfolioCorporateActionResponse(BaseModel):
    id: uuid.UUID
    account_id: uuid.UUID
    instrument_id: uuid.UUID
    idempotency_key: str
    action_type: str
    ex_date: date
    effective_at: datetime
    ratio: StrictDecimal
    rounding_mode: str
    pre_action_quantity: StrictDecimal
    post_action_quantity: StrictDecimal
    applied_cash_amount: StrictDecimal
    rights_policy: str | None = None
    subscription_price: StrictDecimal | None = None
    entitlement_sale_price: StrictDecimal | None = None
    entitled_quantity: StrictDecimal | None = None
    subscribed_quantity: StrictDecimal | None = None
    cash_delta_amount: StrictDecimal | None = None
    applied_to_position: bool
    source: str
    note: str
    is_manual_override: bool
    verification_status: str
    created_at: datetime


class ReconciliationRunResponse(BaseModel):
    id: uuid.UUID
    account_id: uuid.UUID
    status: str
    orders_inspected: int
    fills_inspected: int
    positions_inspected: int
    sessions_inspected: int
    ledger_balance: StrictDecimal
    cash_balance: StrictDecimal
    reserved_cash: StrictDecimal
    discrepancy_count: int
    discrepancies: list[dict[str, object]]
    actions_taken: list[dict[str, object]]
    occurred_at: datetime


# ---------------------------------------------------------------------------
# Phase 6: Market-Data Quality & Paper Trading Operations Reporting Schemas
# ---------------------------------------------------------------------------


class MarketDataQualityResponse(BaseModel):
    instrument_id: uuid.UUID
    symbol: str
    exchange: str
    timeframe: str
    lifecycle_status: str = "ACTIVE"
    calendar_code: str
    calendar_verification_status: str
    calendar_coverage_start: date | None = None
    calendar_coverage_end: date | None = None
    calendar_coverage_known: bool = True
    calendar_row_present: bool = True
    bar_count: int
    earliest_timestamp: datetime | None
    latest_timestamp: datetime | None
    sources: list[str]
    license_notes: list[str]
    has_delayed_data: bool
    max_delay_minutes: int
    is_adjusted_any: bool
    missing_interval_count: int
    outlier_gap_count: int = 0
    conflicted_event_count: int = 0
    ca_warnings: list[str] = Field(default_factory=list)
    execution_ready: bool
    execution_status: str
    execution_detail: str
    warnings: list[str]


class PaperEquityPointResponse(BaseModel):
    timestamp: datetime
    cash_balance: StrictDecimal
    market_value: StrictDecimal
    equity: StrictDecimal
    peak_equity: StrictDecimal
    drawdown_amount: StrictDecimal
    drawdown_pct: StrictDecimal


class PaperDailyEquityPointResponse(BaseModel):
    trading_date: date
    timestamp: datetime | None
    cash_balance: StrictDecimal | None
    market_value: StrictDecimal | None
    equity: StrictDecimal | None
    peak_equity: StrictDecimal | None
    drawdown_amount: StrictDecimal | None
    drawdown_pct: StrictDecimal | None
    status: str = "VERIFIED_EOD"
    status_reason: str = ""
    is_trading_session: bool = True
    breaks_continuity: bool = False
    session_open_utc: datetime | None = None
    session_close_utc: datetime | None = None


class PaperRiskStatusResponse(BaseModel):
    policy_name: str | None
    trading_date: date
    reporting_timezone: str
    today_realized_pnl: StrictDecimal
    daily_loss_used: StrictDecimal
    daily_loss_limit: StrictDecimal | None
    daily_loss_remaining: StrictDecimal | None
    daily_loss_breached: bool
    gross_exposure_amount: StrictDecimal | None
    gross_exposure_pct: StrictDecimal | None
    max_position_concentration_pct: StrictDecimal | None
    max_position_pct_limit: StrictDecimal | None
    max_order_notional_limit: StrictDecimal | None
    open_orders_count: int
    max_open_orders_limit: int | None
    kill_switch_enabled: bool
    enforce_market_hours: bool
    allow_short_selling: bool
    unvalued_positions_count: int


class PaperExecutionQualityResponse(BaseModel):
    total_orders: int
    filled_orders: int
    partially_filled_orders: int
    rejected_orders: int
    cancelled_orders: int
    expired_orders: int
    open_orders: int
    total_fills: int
    partial_fill_events: int
    ambiguous_path_events: int = 0
    no_liquidity_events: int = 0
    fill_rate_pct: StrictDecimal | None
    partial_fill_rate_pct: StrictDecimal | None
    total_traded_notional: StrictDecimal
    avg_realized_slippage_bps: StrictDecimal | None
    max_slippage_bps: StrictDecimal | None
    total_slippage_cost: StrictDecimal
    total_commission: StrictDecimal
    total_tax_cost: StrictDecimal
    total_exchange_fee: StrictDecimal
    total_other_charges: StrictDecimal
    total_fees: StrictDecimal
    fees_are_estimate: bool


class PaperDailySummaryResponse(BaseModel):
    trading_date: date
    timezone: str
    orders_submitted: int
    orders_filled: int
    orders_rejected: int
    orders_cancelled: int
    orders_expired: int
    fills_count: int
    traded_notional: StrictDecimal
    realized_pnl: StrictDecimal
    total_fees: StrictDecimal
    total_slippage_cost: StrictDecimal
    net_cash_flow: StrictDecimal
    ending_cash: StrictDecimal
    ending_equity: StrictDecimal | None
    drawdown_pct: StrictDecimal | None


class PaperStrategyPerformanceResponse(BaseModel):
    strategy_id: str
    sessions_count: int
    running_sessions_count: int
    bars_processed: int
    orders_submitted: int
    orders_filled: int
    orders_rejected: int
    orders_cancelled: int
    orders_expired: int
    fills_count: int
    traded_notional: StrictDecimal
    realized_pnl: StrictDecimal
    total_fees: StrictDecimal
    total_slippage_cost: StrictDecimal
    winning_sell_fills: int
    losing_sell_fills: int


class PaperRiskBreachResponse(BaseModel):
    evaluation_id: uuid.UUID
    order_id: uuid.UUID
    client_order_id: str
    strategy_id: str
    symbol: str
    side: str
    quantity: StrictDecimal
    breached_rules: list[str]
    reason: str
    evaluated_at: datetime


class PaperDataQualityWarningResponse(BaseModel):
    severity: str
    category: str
    source: str
    message: str
    occurred_at: datetime


class PaperLatestReconciliationSummaryResponse(BaseModel):
    run_id: uuid.UUID | None
    status: str
    discrepancy_count: int
    occurred_at: datetime | None


class PaperOperationsReportResponse(BaseModel):
    account_id: uuid.UUID
    account_name: str
    base_currency: str
    reporting_timezone: str
    as_of_utc: datetime
    cash_balance: StrictDecimal
    reserved_cash: StrictDecimal
    available_cash: StrictDecimal
    realized_pnl: StrictDecimal
    unrealized_pnl: StrictDecimal | None
    equity_value: StrictDecimal | None
    max_drawdown_amount: StrictDecimal | None
    max_drawdown_pct: StrictDecimal | None
    current_drawdown_pct: StrictDecimal | None
    risk_status: PaperRiskStatusResponse
    execution_quality: PaperExecutionQualityResponse
    equity_curve: list[PaperEquityPointResponse]
    daily_equity_curve: list[PaperDailyEquityPointResponse] = Field(default_factory=list)
    daily_summaries: list[PaperDailySummaryResponse]
    strategy_performance: list[PaperStrategyPerformanceResponse]
    risk_breaches: list[PaperRiskBreachResponse]
    data_quality_warnings: list[PaperDataQualityWarningResponse]
    latest_reconciliation: PaperLatestReconciliationSummaryResponse


# ---------------------------------------------------------------------------
# Phase 8: Market Data Infrastructure, Providers, Mappings & Corporate Actions
# ---------------------------------------------------------------------------


class InstrumentLifecycleUpdateRequest(BaseModel):
    lifecycle_status: Literal["ACTIVE", "SUSPENDED", "DELISTED", "MERGED", "RENAMED"]
    reason: str = Field(min_length=2, max_length=256)
    source: str = Field(default="manual-operator", min_length=2, max_length=128)
    effective_date: date | None = None


class InstrumentRenameRequest(BaseModel):
    new_symbol: str = Field(min_length=1, max_length=64)
    effective_date: date
    reason: str = Field(min_length=2, max_length=256)
    source: str = Field(default="manual-operator", min_length=2, max_length=128)


class InstrumentSymbolHistoryResponse(BaseModel):
    id: uuid.UUID
    instrument_id: uuid.UUID
    exchange: str
    old_symbol: str
    new_symbol: str
    effective_date: date
    change_reason: str
    source: str
    recorded_at: datetime


class InstrumentProviderMappingRequest(BaseModel):
    provider: str = Field(min_length=2, max_length=64)
    provider_symbol: str = Field(min_length=1, max_length=128)
    provider_exchange: str | None = Field(default=None, max_length=64)
    effective_from: date | None = None
    effective_to: date | None = None
    is_primary: bool = True
    notes: str = Field(default="", max_length=255)


class InstrumentProviderMappingResponse(BaseModel):
    id: uuid.UUID
    instrument_id: uuid.UUID
    provider: str
    provider_symbol: str
    provider_exchange: str | None
    effective_from: date
    effective_to: date | None
    is_active: bool
    is_primary: bool
    notes: str
    created_at: datetime


class CalendarOverrideResponse(BaseModel):
    id: uuid.UUID
    calendar_code: str
    session_date: date
    name: str
    override_type: str
    is_closed: bool
    open_local: time | None
    close_local: time | None
    version: str
    created_at: datetime


class ProviderCapabilitiesResponse(BaseModel):
    provider_name: str
    display_name: str
    provider_type: str
    supported_regions: list[str]
    supported_exchanges: list[str]
    supported_asset_classes: list[str]
    supported_timeframes: list[str]
    supported_formats: list[str]
    is_delayed: bool
    default_delay_minutes: int
    requires_network: bool
    requires_api_key: bool
    license_summary: str
    limitations: list[str]


class ProviderHealthResponse(BaseModel):
    provider_name: str
    status: str
    is_available: bool
    checked_at: datetime
    latency_ms: int | None
    message: str
    details: dict[str, Any]


class IngestionRunResponse(BaseModel):
    id: uuid.UUID
    provider: str
    status: str
    instrument_id: uuid.UUID | None
    timeframe: str | None
    source_symbol: str | None
    source_url: str | None
    raw_payload_checksum_sha256: str | None
    data_format: str
    verification_status: str
    ingest_actor: str | None
    is_delayed: bool
    delay_minutes: int
    license_note: str
    bars_inserted: int
    bars_skipped: int
    bars_conflicted: int
    error_detail: str | None
    started_at: datetime
    finished_at: datetime | None


class DataQualityEventResponse(BaseModel):
    id: uuid.UUID
    instrument_id: uuid.UUID
    timeframe: str
    provider: str
    ingestion_run_id: uuid.UUID | None
    event_type: str
    severity: str
    bar_timestamp: datetime | None
    summary: str
    details_json: dict[str, Any]
    recorded_at: datetime


class MarketDataDashboardResponse(BaseModel):
    timeframe: str
    instrument_count: int
    instruments: list[MarketDataQualityResponse]
    providers: list[ProviderCapabilitiesResponse]
    recent_runs: list[IngestionRunResponse]
    recent_quality_events: list[DataQualityEventResponse]


class CorporateActionCreateRequest(BaseModel):
    instrument_id: uuid.UUID
    action_type: Literal[
        "SPLIT", "BONUS", "DIVIDEND", "RIGHTS", "SYMBOL_CHANGE", "MERGER", "DELISTING"
    ]
    ex_date: date
    ratio: StrictDecimal | None = Field(default=None, gt=Decimal("0"))
    cash_amount: StrictDecimal = Decimal("0")
    subscription_price: StrictDecimal | None = None
    rights_existing_shares: StrictDecimal | None = None
    rights_new_shares: StrictDecimal | None = None
    record_date: date | None = None
    effective_date: date | None = None
    new_symbol: str | None = Field(default=None, max_length=64)
    target_instrument_id: uuid.UUID | None = None
    source: str = Field(default="manual_operator", min_length=2, max_length=128)
    source_url: str | None = Field(default=None, max_length=512)
    source_document_checksum: str | None = Field(default=None, max_length=64)
    verification_status: Literal["UNVERIFIED_MANUAL", "USER_ATTESTED"] = "UNVERIFIED_MANUAL"
    is_manual_override: bool = True
    note: str = Field(default="", max_length=500)
    idempotency_key: str | None = Field(default=None, max_length=128)
    apply_instrument_lifecycle: bool = False


class CorporateActionAttestRequest(BaseModel):
    verification_status: Literal["UNVERIFIED_MANUAL", "USER_ATTESTED"]
    note: str | None = Field(default=None, max_length=500)
    source_document_checksum: str | None = Field(default=None, max_length=64)


class CorporateActionResponse(BaseModel):
    id: uuid.UUID
    instrument_id: uuid.UUID
    action_type: str
    ex_date: date
    record_date: date | None
    effective_date: date | None
    ratio: StrictDecimal
    cash_amount: StrictDecimal
    subscription_price: StrictDecimal | None = None
    rights_existing_shares: StrictDecimal | None = None
    rights_new_shares: StrictDecimal | None = None
    new_symbol: str | None
    target_instrument_id: uuid.UUID | None
    source: str
    source_url: str | None
    source_document_checksum: str | None
    verification_status: str
    is_manual_override: bool
    note: str
    idempotency_key: str
    created_at: datetime


class AppliedCorporateActionResponse(BaseModel):
    id: uuid.UUID
    action_type: str
    ex_date: date
    verification_status: str
    is_verified: bool
    source: str
    methodology: str
    single_event_factor: StrictDecimal
    calculation_details: dict[str, Any]


class ExcludedCorporateActionResponse(BaseModel):
    id: uuid.UUID
    action_type: str
    ex_date: date
    verification_status: str
    source: str
    reason: str


class UnavailableCorporateActionResponse(BaseModel):
    id: uuid.UUID
    action_type: str
    ex_date: date
    verification_status: str
    reason_code: str
    summary: str
    details: dict[str, Any]


class AdjustedBarPointResponse(BaseModel):
    bar_timestamp: datetime
    local_date: date
    raw_open: StrictDecimal
    raw_high: StrictDecimal
    raw_low: StrictDecimal
    raw_close: StrictDecimal
    raw_volume: StrictDecimal
    adjusted_open: StrictDecimal
    adjusted_high: StrictDecimal
    adjusted_low: StrictDecimal
    adjusted_close: StrictDecimal
    adjusted_volume: StrictDecimal
    adjustment_factor: StrictDecimal


class AdjustedSeriesResponse(BaseModel):
    instrument_id: uuid.UUID
    timeframe: str
    eligibility_policy: str
    include_dividends: bool
    methodology_version: str
    cutoff_mode: str
    ca_cutoff_date: date | None = None
    is_point_in_time_safe: bool
    is_verified_adjustment: bool
    adjustment_available: bool
    applied_actions: list[AppliedCorporateActionResponse]
    excluded_actions: list[ExcludedCorporateActionResponse]
    unavailable_actions: list[UnavailableCorporateActionResponse]
    warnings: list[str]
    bars: list[AdjustedBarPointResponse]


class CorporateActionDiscrepancyResponse(BaseModel):
    discrepancy_type: str
    severity: str
    bar_timestamp: datetime | None
    local_date: date
    summary: str
    details: dict[str, Any]
