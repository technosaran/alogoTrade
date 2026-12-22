import { type BackendCheckResult, requestEndpoint } from "@/lib/api";

export interface HistoricalDatasetItem {
  id: string;
  instrument_id: string;
  exchange: string;
  symbol: string;
  timeframe: string;
  version: number;
  dataset_tag: string;
  source: string;
  license_note: string;
  is_adjusted: boolean;
  status: string;
  record_count: number;
  accepted_count: number;
  rejected_count: number;
  missing_bars_count: number;
  start_timestamp: string;
  end_timestamp: string;
  source_timezone?: string;
  normalized_timezone?: string;
  checksum_sha256: string;
  imported_at: string;
}

export interface DatasetBarPreviewItem {
  bar_index: number;
  bar_timestamp: string;
  open: string;
  high: string;
  low: string;
  close: string;
  volume: string;
}

export interface HistoricalDatasetReport {
  dataset: HistoricalDatasetItem;
  validation_report: Record<string, unknown>;
  bars_preview: DatasetBarPreviewItem[];
}

export interface StrategyParamSpec {
  name: string;
  param_type: string;
  default: number | string;
  description: string;
  min_value: string | null;
  max_value: string | null;
  choices: string[];
}

export interface StrategyDefinitionItem {
  strategy_id: string;
  name: string;
  description: string;
  version: string;
  supported_asset_classes: string[];
  supported_regions: string[];
  supported_timeframes: string[];
  parameters: StrategyParamSpec[];
  entry_conditions: string;
  exit_conditions: string;
  position_sizing: string;
  risk_constraints: string;
  disclaimer: string;
}

export interface ValidateStrategyResult {
  valid: boolean;
  strategy_id: string;
  strategy_version: string;
  normalized_parameters: Record<string, unknown>;
}

export interface FeeScheduleItem {
  schedule_code: string;
  name: string;
  region: string;
  exchange: string;
  segment: string;
  currency: string;
  is_estimate: boolean;
}

export interface OpenPositionSummary {
  has_open_position: boolean;
  side: string;
  quantity: string;
  average_entry_price: string;
  cost_basis: string;
  final_mark_price: string;
  market_value: string;
  unrealized_gross_pnl: string;
  unrealized_net_pnl: string;
  unrealized_return_pct: string;
  entry_fees_and_taxes: string;
  entry_slippage_cost: string;
  entry_bar_index: number;
  entry_timestamp: string;
  holding_bars: number;
  exposure_pct_of_equity: string;
}

export interface BacktestMetricsPayload {
  initial_capital: string;
  final_equity: string;
  final_cash_balance?: string;
  final_position_value?: string;
  reconciliation_diff?: string;
  gross_pnl?: string;
  net_pnl?: string;
  realized_gross_pnl?: string;
  realized_net_pnl?: string;
  unrealized_gross_pnl?: string;
  unrealized_net_pnl?: string;
  gross_total_return_pct?: string;
  net_total_return_pct?: string;
  total_return_pct: string;
  annualized_return_pct?: string | null;
  cagr_pct: string | null;
  annualized_volatility_pct: string | null;
  sharpe_ratio: string | null;
  sortino_ratio: string | null;
  calmar_ratio?: string | null;
  risk_free_rate?: string;
  annualization_supported?: boolean;
  dividends_received?: string;
  splits_applied_count?: number;
  annualization_session_minutes?: number;
  annualization_periods_per_year?: number | null;
  annualization_error?: string | null;
  max_drawdown_pct: string;
  max_drawdown_amount: string;
  max_drawdown_duration_bars: number;
  max_drawdown_duration_hours: string;
  win_rate_pct: string | null;
  loss_rate_pct: string | null;
  profit_factor: string | null;
  average_win: string | null;
  average_loss: string | null;
  expectancy: string | null;
  number_of_trades: number;
  winning_trades: number;
  losing_trades: number;
  breakeven_trades: number;
  average_holding_bars: string | null;
  average_holding_hours: string | null;
  exposure_pct: string | null;
  total_transaction_costs: string;
  total_slippage_cost: string;
  max_position_exposure_pct: string;
  max_consecutive_losses: number;
  risk_reward_ratio: string | null;
  worst_daily_realized_pnl: string;
  risk_rejections_count: number;
  ambiguous_ohlc_count: number;
  partial_fills_count: number;
  finished_with_open_position?: boolean;
  open_position?: OpenPositionSummary | null;
  insufficient_data_notes?: string[];
}

export interface BacktestRunItem {
  id: string;
  reproduced_from_run_id: string | null;
  dataset_id: string;
  dataset_version: number;
  dataset_checksum_sha256: string;
  instrument_id: string;
  timeframe: string;
  strategy_id: string;
  strategy_version: string;
  strategy_params: Record<string, unknown>;
  initial_capital: string;
  final_equity: string;
  fee_schedule_code: string;
  slippage_bps: string;
  volume_impact_bps?: string;
  max_participation_rate: string;
  execution_dataset_id?: string | null;
  session_minutes_per_day?: number;
  corporate_actions?: Array<{ ex_date: string; action_type: string; ratio: string }> | null;
  gap_policy?: string;
  execution_model?: string;
  risk_free_rate?: string;
  finished_with_open_position?: boolean;
  open_position?: OpenPositionSummary | null;
  risk_config: Record<string, unknown>;
  assumptions: Record<string, unknown>;
  metrics: BacktestMetricsPayload;
  engine_version: string;
  start_timestamp: string;
  end_timestamp: string;
  status: string;
  created_at: string;
  completed_at: string;
}

export interface BacktestTradeItem {
  id: number;
  entry_bar_index: number;
  exit_bar_index: number;
  entry_timestamp: string;
  exit_timestamp: string;
  side: string;
  quantity: string;
  entry_price: string;
  exit_price: string;
  gross_pnl: string;
  fees_and_taxes: string;
  slippage_cost: string;
  net_pnl: string;
  return_pct: string;
  holding_bars: number;
  holding_seconds: number;
  entry_reason: string;
  exit_reason: string;
}

export interface BacktestEquityPointItem {
  bar_index: number;
  bar_timestamp: string;
  position_quantity: string;
  cash_balance: string;
  market_value: string;
  equity: string;
  drawdown_amount: string;
  drawdown_pct: string;
  daily_realized_pnl: string;
}

export interface BacktestComparisonItem {
  run: BacktestRunItem;
  equity_curve: BacktestEquityPointItem[];
}

export interface BacktestComparisonResult {
  instrument_id: string;
  timeframe: string;
  start_timestamp: string;
  end_timestamp: string;
  initial_capital: string;
  fee_schedule_code: string;
  slippage_bps: string;
  max_participation_rate: string;
  runs: BacktestComparisonItem[];
}

export function fetchHistoricalDatasets(): Promise<BackendCheckResult<HistoricalDatasetItem[]>> {
  return requestEndpoint<HistoricalDatasetItem[]>("/api/v1/research/datasets");
}

export function fetchDatasetReport(
  datasetId: string,
): Promise<BackendCheckResult<HistoricalDatasetReport>> {
  return requestEndpoint<HistoricalDatasetReport>(
    `/api/v1/research/datasets/${datasetId}/report`,
  );
}

export function importHistoricalDataset(body: {
  instrument_id: string;
  timeframe: string;
  csv_text: string;
  source?: string;
  is_adjusted?: boolean;
  fail_on_invalid_rows?: boolean;
  require_complete_calendar?: boolean;
}): Promise<BackendCheckResult<HistoricalDatasetReport>> {
  return requestEndpoint<HistoricalDatasetReport>("/api/v1/research/datasets/import", {
    method: "POST",
    body,
  });
}

export interface CalendarSummaryItem {
  code: string;
  exchange: string;
  timezone: string;
  session_open_local: string;
  session_close_local: string;
  version: string;
  coverage_start_date: string | null;
  coverage_end_date: string | null;
  verification_status: "SAMPLE_DEFAULT" | "USER_ATTESTED" | "VERIFIED" | string;
  source_name: string | null;
  source_url: string | null;
  document_reference: string | null;
  source_document_checksum: string | null;
  verification_method: string | null;
  verified_at: string | null;
  verification_expires_at: string | null;
  imported_at: string | null;
  imported_by: string | null;
  verified_by: string | null;
  status_change_reason: string | null;
  updated_at: string;
}

export function fetchCalendars(): Promise<BackendCheckResult<CalendarSummaryItem[]>> {
  return requestEndpoint<CalendarSummaryItem[]>("/api/v1/calendars");
}

export function importCalendarSchedule(
  calendarCode: string,
  body: {
    format: "json" | "csv";
    payload_text: string;
    version: string;
    coverage_start_date: string;
    coverage_end_date: string;
    source_name: string;
    source_url?: string;
    document_reference?: string;
    source_document_checksum?: string;
    actor?: string;
    reason?: string;
  },
): Promise<
  BackendCheckResult<{
    calendar_code: string;
    version: string;
    previous_status: string;
    verification_status: string;
    coverage_start_date: string | null;
    coverage_end_date: string | null;
    overrides_upserted: number;
    source_name?: string | null;
    source_url?: string | null;
    document_reference?: string | null;
    source_document_checksum?: string | null;
    verification_method?: string | null;
    is_verified: boolean;
    verification_note: string;
  }>
> {
  return requestEndpoint(`/api/v1/calendars/${calendarCode}/import`, {
    method: "POST",
    body,
  });
}

export function fetchStrategies(): Promise<BackendCheckResult<StrategyDefinitionItem[]>> {
  return requestEndpoint<StrategyDefinitionItem[]>("/api/v1/research/strategies");
}

export function validateStrategyParams(body: {
  strategy_id: string;
  parameters: Record<string, unknown>;
  instrument_id?: string;
  timeframe?: string;
}): Promise<BackendCheckResult<ValidateStrategyResult>> {
  return requestEndpoint<ValidateStrategyResult>("/api/v1/research/strategies/validate", {
    method: "POST",
    body,
  });
}

export function fetchFeeSchedules(): Promise<BackendCheckResult<FeeScheduleItem[]>> {
  return requestEndpoint<FeeScheduleItem[]>("/api/v1/fee-schedules");
}

export function fetchBacktestRuns(): Promise<BackendCheckResult<BacktestRunItem[]>> {
  return requestEndpoint<BacktestRunItem[]>("/api/v1/research/backtests");
}

export function runBacktest(body: {
  dataset_id: string;
  strategy_id: string;
  strategy_params: Record<string, unknown>;
  initial_capital: string;
  fee_schedule_code?: string;
  slippage_bps: string;
  volume_impact_bps?: string;
  max_participation_rate: string;
  execution_dataset_id?: string;
  gap_policy: "REJECT_INCOMPLETE" | "ALLOW_GAPS_EXPLICIT";
  risk_free_rate: string;
  risk_config: {
    max_position_pct: string;
    max_capital_allocation_pct: string;
    max_order_notional: string;
    max_daily_loss?: string;
    max_drawdown_pct: string;
  };
}): Promise<BackendCheckResult<BacktestRunItem>> {
  return requestEndpoint<BacktestRunItem>("/api/v1/research/backtests", {
    method: "POST",
    body,
  });
}

export function fetchBacktestTrades(
  runId: string,
): Promise<BackendCheckResult<BacktestTradeItem[]>> {
  return requestEndpoint<BacktestTradeItem[]>(`/api/v1/research/backtests/${runId}/trades`);
}

export function fetchBacktestEquityCurve(
  runId: string,
): Promise<BackendCheckResult<BacktestEquityPointItem[]>> {
  return requestEndpoint<BacktestEquityPointItem[]>(
    `/api/v1/research/backtests/${runId}/equity-curve`,
  );
}

export function reproduceBacktest(
  runId: string,
): Promise<BackendCheckResult<BacktestRunItem>> {
  return requestEndpoint<BacktestRunItem>(`/api/v1/research/backtests/${runId}/reproduce`, {
    method: "POST",
  });
}

export function compareBacktests(
  runIds: string[],
): Promise<BackendCheckResult<BacktestComparisonResult>> {
  return requestEndpoint<BacktestComparisonResult>("/api/v1/research/backtests/compare", {
    method: "POST",
    body: { run_ids: runIds },
  });
}
