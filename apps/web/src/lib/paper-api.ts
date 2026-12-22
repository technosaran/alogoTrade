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
