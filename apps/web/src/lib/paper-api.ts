import {
  type AccountSnapshotItem,
  type BackendCheckResult,
  type OrderItem,
  requestEndpoint,
} from "@/lib/api";

export interface PaperSessionItem {
  id: string;
  name: string;
  account_id: string;
  instrument_id: string;
  strategy_id: string;
  strategy_params: Record<string, unknown>;
  timeframe: string;
  status: "CREATED" | "RUNNING" | "PAUSED" | "STOPPED" | string;
  slippage_bps: string;
  max_participation_rate: string;
  fee_schedule_code: string | null;
  gap_policy?: string;
  last_processed_bar_ts: string | null;
  processed_bars_count: number;
  started_at: string | null;
  paused_at: string | null;
  stopped_at: string | null;
  created_at: string;
  updated_at: string;
}

export interface PaperSessionEventItem {
  id: number;
  paper_session_id: string;
  event_type: string;
  bar_id: number | null;
  bar_timestamp: string | null;
  idempotency_key: string;
  orders_evaluated: number;
  orders_filled: number;
  orders_expired: number;
  summary: string;
  details_json: Record<string, unknown>;
  occurred_at: string;
}

export interface BarProcessingResultItem {
  session_id: string;
  bar_id: number;
  bar_timestamp: string;
  status: string;
  idempotent_replay: boolean;
  gap_detected: boolean;
  orders_evaluated: number;
  orders_filled: number;
  orders_expired: number;
  strategy_orders_submitted: number;
  summary: string;
  order_outcomes: Array<Record<string, unknown>>;
  gap_policy?: string;
  execution_decision?: string;
}

export interface OrderTransitionItem {
  id: number;
  from_status: string | null;
  to_status: string;
  reason: string;
  metadata: Record<string, unknown>;
  occurred_at: string;
}

export interface OrderFillItem {
  id: string;
  external_fill_id: string;
  fill_quantity: string;
  fill_price: string;
  reference_price: string;
  slippage_bps: string;
  slippage_cost: string;
  commission: string;
  tax_cost: string;
  exchange_fee: string;
  other_charges: string;
  fee_schedule_code: string;
  fees_are_estimate: boolean;
  net_cash_delta: string;
  filled_at: string;
}

export interface RiskEvaluationItem {
  id: string;
  policy_id: string;
  approved: boolean;
  reason: string;
  rule_results: Record<string, unknown>;
  evaluated_at: string;
}

export interface OrderDetailItem {
  order: OrderItem;
  transitions: OrderTransitionItem[];
  fills: OrderFillItem[];
  risk_evaluations: RiskEvaluationItem[];
}

export interface ReconciliationDiscrepancy {
  code: string;
  severity: string;
  entity_type: string;
  entity_id: string;
  detail: string;
  expected?: string;
  actual?: string;
}

export interface ReconciliationRunItem {
  id: string;
  account_id: string;
  status: "BALANCED" | "DISCREPANCIES_FOUND" | "RECOVERED" | string;
  orders_inspected: number;
  fills_inspected: number;
  positions_inspected: number;
  sessions_inspected: number;
  ledger_balance: string;
  cash_balance: string;
  reserved_cash: string;
  discrepancy_count: number;
  discrepancies: ReconciliationDiscrepancy[];
  actions_taken: Array<Record<string, unknown>>;
  occurred_at: string;
}

export interface OhlcvBarItem {
  id: number;
  instrument_id: string;
  timeframe: string;
  bar_timestamp: string;
  open: string;
  high: string;
  low: string;
  close: string;
  volume: string;
  source: string;
  is_delayed: boolean;
  delay_minutes: number;
  license_note: string;
  is_adjusted: boolean;
}

export interface IngestionSummaryItem {
  run_id: string;
  provider: string;
  bars_inserted: number;
  bars_skipped: number;
  is_delayed: boolean;
  delay_minutes: number;
  license_note: string;
}

export interface MarketDataQualityItem {
  instrument_id: string;
  symbol: string;
  exchange: string;
  timeframe: string;
  calendar_code: string;
  calendar_verification_status: string;
  calendar_coverage_start?: string | null;
  calendar_coverage_end?: string | null;
  calendar_coverage_known?: boolean;
  calendar_row_present?: boolean;
  bar_count: number;
  earliest_timestamp: string | null;
  latest_timestamp: string | null;
  sources: string[];
  license_notes: string[];
  has_delayed_data: boolean;
  max_delay_minutes: number;
  is_adjusted_any: boolean;
  missing_interval_count: number;
  execution_ready: boolean;
  execution_status: string;
  execution_detail: string;
  warnings: string[];
}

export interface PaperEquityPointItem {
  timestamp: string;
  cash_balance: string;
  market_value: string;
  equity: string;
  peak_equity: string;
  drawdown_amount: string;
  drawdown_pct: string;
}

export interface PaperRiskStatusItem {
  policy_name: string | null;
  trading_date: string;
  reporting_timezone: string;
  today_realized_pnl: string;
  daily_loss_used: string;
  daily_loss_limit: string | null;
  daily_loss_remaining: string | null;
  daily_loss_breached: boolean;
  gross_exposure_amount: string | null;
  gross_exposure_pct: string | null;
  max_position_concentration_pct: string | null;
  max_position_pct_limit: string | null;
  max_order_notional_limit: string | null;
  open_orders_count: number;
  max_open_orders_limit: number | null;
  kill_switch_enabled: boolean;
  enforce_market_hours: boolean;
  allow_short_selling: boolean;
  unvalued_positions_count: number;
}

export interface PaperExecutionQualityItem {
  total_orders: number;
  filled_orders: number;
  partially_filled_orders: number;
  rejected_orders: number;
  cancelled_orders: number;
  expired_orders: number;
  open_orders: number;
  total_fills: number;
  partial_fill_events: number;
  ambiguous_path_events?: number;
  no_liquidity_events?: number;
  fill_rate_pct: string | null;
  partial_fill_rate_pct: string | null;
  total_traded_notional: string;
  avg_realized_slippage_bps: string | null;
  max_slippage_bps: string | null;
  total_slippage_cost: string;
  total_commission: string;
  total_tax_cost: string;
  total_exchange_fee: string;
  total_other_charges: string;
  total_fees: string;
  fees_are_estimate: boolean;
}

export interface PaperDailySummaryItem {
  trading_date: string;
  timezone: string;
  orders_submitted: number;
  orders_filled: number;
  orders_rejected: number;
  orders_cancelled: number;
  orders_expired: number;
  fills_count: number;
  traded_notional: string;
  realized_pnl: string;
  total_fees: string;
  total_slippage_cost: string;
  net_cash_flow: string;
  ending_cash: string;
  ending_equity: string | null;
  drawdown_pct: string | null;
}

export interface PaperStrategyPerformanceItem {
  strategy_id: string;
  sessions_count: number;
  running_sessions_count: number;
  bars_processed: number;
  orders_submitted: number;
  orders_filled: number;
  orders_rejected: number;
  orders_cancelled: number;
  orders_expired: number;
  fills_count: number;
  traded_notional: string;
  realized_pnl: string;
  total_fees: string;
  total_slippage_cost: string;
  winning_sell_fills: number;
  losing_sell_fills: number;
}

export interface PaperRiskBreachItem {
  evaluation_id: string;
  order_id: string;
  client_order_id: string;
  strategy_id: string;
  symbol: string;
  side: string;
  quantity: string;
  breached_rules: string[];
  reason: string;
  evaluated_at: string;
}

export interface PaperDataQualityWarningItem {
  severity: string;
  category: string;
  source: string;
  message: string;
  occurred_at: string;
}

export interface PaperOperationsReportItem {
  account_id: string;
  account_name: string;
  base_currency: string;
  reporting_timezone: string;
  as_of_utc: string;
  cash_balance: string;
  reserved_cash: string;
  available_cash: string;
  realized_pnl: string;
  unrealized_pnl: string | null;
  equity_value: string | null;
  max_drawdown_amount: string | null;
  max_drawdown_pct: string | null;
  current_drawdown_pct: string | null;
  risk_status: PaperRiskStatusItem;
  execution_quality: PaperExecutionQualityItem;
  equity_curve: PaperEquityPointItem[];
  daily_summaries: PaperDailySummaryItem[];
  strategy_performance: PaperStrategyPerformanceItem[];
  risk_breaches: PaperRiskBreachItem[];
  data_quality_warnings: PaperDataQualityWarningItem[];
  latest_reconciliation: {
    run_id: string | null;
    status: string;
    discrepancy_count: number;
    occurred_at: string | null;
  };
}

export function createPaperAccount(body: {
  name: string;
  base_currency: string;
  initial_cash: string;
  reporting_timezone: string;
}): Promise<BackendCheckResult<AccountSnapshotItem>> {
  return requestEndpoint<AccountSnapshotItem>("/api/v1/portfolio/accounts", {
    method: "POST",
    body,
  });
}

export function fetchPaperSessions(
  accountId?: string,
): Promise<BackendCheckResult<PaperSessionItem[]>> {
  const qs = accountId ? `?account_id=${encodeURIComponent(accountId)}` : "";
  return requestEndpoint<PaperSessionItem[]>(`/api/v1/paper-trading/sessions${qs}`);
}

export function createPaperSession(body: {
  name: string;
  account_id: string;
  instrument_id: string;
  strategy_id: string;
  strategy_params?: Record<string, unknown>;
  timeframe: string;
  slippage_bps?: string;
  max_participation_rate?: string;
  gap_policy?: "REJECT_INCOMPLETE" | "ALLOW_GAPS_EXPLICIT";
}): Promise<BackendCheckResult<PaperSessionItem>> {
  return requestEndpoint<PaperSessionItem>("/api/v1/paper-trading/sessions", {
    method: "POST",
    body,
  });
}

export function startPaperSession(
  sessionId: string,
): Promise<BackendCheckResult<PaperSessionItem>> {
  return requestEndpoint<PaperSessionItem>(
    `/api/v1/paper-trading/sessions/${sessionId}/start`,
    { method: "POST" },
  );
}

export function pausePaperSession(
  sessionId: string,
  reason = "Paused by operator",
): Promise<BackendCheckResult<PaperSessionItem>> {
  return requestEndpoint<PaperSessionItem>(
    `/api/v1/paper-trading/sessions/${sessionId}/pause`,
    { method: "POST", body: { reason } },
  );
}

export function resumePaperSession(
  sessionId: string,
  reason = "Resumed by operator",
): Promise<BackendCheckResult<PaperSessionItem>> {
  return requestEndpoint<PaperSessionItem>(
    `/api/v1/paper-trading/sessions/${sessionId}/resume`,
    { method: "POST", body: { reason } },
  );
}

export function stopPaperSession(
  sessionId: string,
  cancelOpenOrders = false,
  reason = "Stopped by operator",
): Promise<BackendCheckResult<PaperSessionItem>> {
  return requestEndpoint<PaperSessionItem>(
    `/api/v1/paper-trading/sessions/${sessionId}/stop`,
    { method: "POST", body: { cancel_open_orders: cancelOpenOrders, reason } },
  );
}

export function fetchPaperSessionEvents(
  sessionId: string,
): Promise<BackendCheckResult<PaperSessionEventItem[]>> {
  return requestEndpoint<PaperSessionEventItem[]>(
    `/api/v1/paper-trading/sessions/${sessionId}/events?limit=100`,
  );
}

export function processSessionBar(
  sessionId: string,
  barId: number,
  asOfUtc?: string,
): Promise<BackendCheckResult<BarProcessingResultItem>> {
  return requestEndpoint<BarProcessingResultItem>(
    `/api/v1/paper-trading/sessions/${sessionId}/process-bar`,
    {
      method: "POST",
      body: { bar_id: barId, ...(asOfUtc ? { as_of_utc: asOfUtc } : {}) },
    },
  );
}

export function processPendingSessionBars(
  sessionId: string,
  asOfUtc?: string,
): Promise<BackendCheckResult<BarProcessingResultItem[]>> {
  return requestEndpoint<BarProcessingResultItem[]>(
    `/api/v1/paper-trading/sessions/${sessionId}/process-pending`,
    { method: "POST", body: asOfUtc ? { as_of_utc: asOfUtc } : {} },
  );
}

export function submitPaperOrder(
  idempotencyKey: string,
  body: {
    account_id: string;
    instrument_id: string;
    paper_session_id?: string | null;
    side: "BUY" | "SELL";
    order_type: "MARKET" | "LIMIT" | "STOP" | "STOP_LIMIT";
    time_in_force: "DAY" | "GTC" | "IOC";
    quantity: string;
    limit_price?: string | null;
    stop_price?: string | null;
    reference_timeframe?: string | null;
    simulate_fill: boolean;
  },
): Promise<BackendCheckResult<OrderItem>> {
  return requestEndpoint<OrderItem>("/api/v1/orders", {
    method: "POST",
    headers: { "Idempotency-Key": idempotencyKey },
    body,
  });
}

export function cancelPaperOrder(
  orderId: string,
  reason = "User requested cancellation",
): Promise<BackendCheckResult<OrderItem>> {
  return requestEndpoint<OrderItem>(`/api/v1/orders/${orderId}/cancel`, {
    method: "POST",
    body: { reason },
  });
}

export function expirePaperOrder(
  orderId: string,
  reason = "Manual session expiry",
): Promise<BackendCheckResult<OrderItem>> {
  return requestEndpoint<OrderItem>(`/api/v1/orders/${orderId}/expire`, {
    method: "POST",
    body: { reason },
  });
}

export function fetchOrderDetail(
  orderId: string,
): Promise<BackendCheckResult<OrderDetailItem>> {
  return requestEndpoint<OrderDetailItem>(`/api/v1/orders/${orderId}`);
}

export function fetchMarketBars(
  instrumentId: string,
  timeframe: string,
): Promise<BackendCheckResult<OhlcvBarItem[]>> {
  return requestEndpoint<OhlcvBarItem[]>(
    `/api/v1/market-data/bars?instrument_id=${encodeURIComponent(instrumentId)}&timeframe=${encodeURIComponent(timeframe)}&limit=100`,
  );
}

export function runAccountReconciliation(
  accountId: string,
): Promise<BackendCheckResult<ReconciliationRunItem>> {
  return requestEndpoint<ReconciliationRunItem>(
    `/api/v1/paper-trading/reconciliation/${accountId}`,
    { method: "POST" },
  );
}

export function recoverAccountExecutionState(
  accountId: string,
): Promise<BackendCheckResult<ReconciliationRunItem>> {
  return requestEndpoint<ReconciliationRunItem>(
    `/api/v1/paper-trading/reconciliation/${accountId}/recover`,
    { method: "POST" },
  );
}

export function fetchReconciliationRuns(
  accountId?: string,
): Promise<BackendCheckResult<ReconciliationRunItem[]>> {
  const qs = accountId ? `?account_id=${encodeURIComponent(accountId)}` : "";
  return requestEndpoint<ReconciliationRunItem[]>(
    `/api/v1/paper-trading/reconciliation${qs}`,
  );
}

export function ingestMarketData(body: {
  instrument_id: string;
  provider: "csv" | "stooq_eod";
  timeframe: string;
  csv_text?: string;
  stooq_symbol?: string;
  is_adjusted?: boolean;
}): Promise<BackendCheckResult<IngestionSummaryItem>> {
  return requestEndpoint<IngestionSummaryItem>("/api/v1/market-data/ingest", {
    method: "POST",
    body,
  });
}

export function fetchMarketDataQuality(
  instrumentId: string,
  timeframe: string,
): Promise<BackendCheckResult<MarketDataQualityItem>> {
  return requestEndpoint<MarketDataQualityItem>(
    `/api/v1/market-data/quality?instrument_id=${encodeURIComponent(instrumentId)}&timeframe=${encodeURIComponent(timeframe)}`,
  );
}

export function fetchPaperOperationsReport(
  accountId: string,
): Promise<BackendCheckResult<PaperOperationsReportItem>> {
  return requestEndpoint<PaperOperationsReportItem>(
    `/api/v1/paper-trading/accounts/${encodeURIComponent(accountId)}/operations-report`,
  );
}
