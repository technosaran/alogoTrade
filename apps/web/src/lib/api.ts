export interface ApiMeta {
  request_id: string;
  timestamp: string;
  version: string;
}

export interface ApiError {
  code: string;
  message: string;
}

export interface ApiResponse<T> {
  success: boolean;
  data: T | null;
  error: ApiError | null;
  meta: ApiMeta;
}

export interface HealthReport {
  status: "healthy";
  service: string;
  environment: string;
  trading_mode: string;
  live_trading_enabled: boolean;
}

export interface DependencyStatus {
  status: "healthy" | "unavailable" | "unconfigured";
  detail: string;
}

export interface ReadinessReport {
  status: "ready" | "not_ready";
  dependencies: Record<string, DependencyStatus>;
}

export interface InstrumentItem {
  id: string;
  symbol: string;
  exchange: string;
  region: string;
  asset_class: string;
  currency: string;
  base_currency?: string | null;
  quote_currency?: string | null;
  tick_size: string;
  lot_size: string;
  calendar_code: string;
  segment?: string;
  sector?: string | null;
  industry?: string | null;
  is_active: boolean;
}

export interface PositionValuationItem {
  instrument_id: string;
  symbol: string;
  exchange: string;
  currency: string;
  quantity: string;
  avg_entry_price: string;
  realized_pnl: string;
  latest_close: string | null;
  unrealized_pnl: string | null;
}

export interface AccountSnapshotItem {
  account_id: string;
  name: string;
  environment: string;
  base_currency: string;
  cash_balance: string;
  reserved_cash: string;
  available_cash: string;
  realized_pnl: string;
  unrealized_pnl: string | null;
  equity_value: string | null;
  positions: PositionValuationItem[];
}

export interface OrderItem {
  id: string;
  account_id: string;
  instrument_id: string;
  paper_session_id?: string | null;
  idempotency_key?: string;
  client_order_id: string;
  side: string;
  order_type: string;
  time_in_force?: string;
  quantity: string;
  filled_quantity: string;
  limit_price?: string | null;
  stop_price?: string | null;
  stop_triggered?: boolean;
  status: string;
  rejection_reason: string | null;
  fee_schedule_code?: string | null;
  reserved_cash_amount?: string;
  eligible_after_ts?: string | null;
  last_evaluated_bar_ts?: string | null;
  expires_at_utc?: string | null;
  created_at: string;
  updated_at?: string;
}

export interface RiskPolicyItem {
  id: string;
  name: string;
  max_order_notional: string;
  max_position_pct: string;
  max_daily_loss: string;
  max_open_orders: number;
  enforce_market_hours: boolean;
  allow_short_selling: boolean;
  kill_switch_enabled?: boolean;
}

export interface AuditEventItem {
  id: number;
  event_type: string;
  entity_type: string;
  entity_id: string;
  actor: string;
  occurred_at: string;
}

export interface BackendCheckResult<T> {
  ok: boolean;
  httpStatus: number | null;
  payload: ApiResponse<T> | null;
  networkError: string | null;
}

export function getApiBaseUrl(): string {
  const configured = process.env.NEXT_PUBLIC_API_BASE_URL?.trim();
  return (configured && configured.length > 0 ? configured : "http://127.0.0.1:8000").replace(
    /\/+$/,
    "",
  );
}

export async function requestEndpoint<T>(
  path: string,
  options?: {
    method?: "GET" | "POST" | "PUT";
    body?: unknown;
    headers?: Record<string, string>;
  },
): Promise<BackendCheckResult<T>> {
  const url = `${getApiBaseUrl()}${path}`;
  try {
    const response = await fetch(url, {
      method: options?.method ?? "GET",
      headers: {
        Accept: "application/json",
        ...(options?.body !== undefined ? { "Content-Type": "application/json" } : {}),
        ...(options?.headers ?? {}),
      },
      ...(options?.body !== undefined ? { body: JSON.stringify(options.body) } : {}),
      cache: "no-store",
    });

    const contentType = response.headers.get("content-type") ?? "";
    if (!contentType.includes("application/json")) {
      return {
        ok: false,
        httpStatus: response.status,
        payload: null,
        networkError: `Unexpected non-JSON response (HTTP ${response.status}).`,
      };
    }

    const payload = (await response.json()) as ApiResponse<T>;
    return {
      ok: response.ok && payload.success,
      httpStatus: response.status,
      payload,
      networkError: null,
    };
  } catch (err) {
    const message =
      err instanceof Error ? err.message : "Unable to reach backend API.";
    return {
      ok: false,
      httpStatus: null,
      payload: null,
      networkError: message,
    };
  }
}

async function fetchEndpoint<T>(path: string): Promise<BackendCheckResult<T>> {
  return requestEndpoint<T>(path, { method: "GET" });
}

export function fetchSystemHealth(): Promise<BackendCheckResult<HealthReport>> {
  return fetchEndpoint<HealthReport>("/api/v1/health");
}

export function fetchSystemReadiness(): Promise<BackendCheckResult<ReadinessReport>> {
  return fetchEndpoint<ReadinessReport>("/api/v1/ready");
}

export function fetchInstruments(): Promise<BackendCheckResult<InstrumentItem[]>> {
  return fetchEndpoint<InstrumentItem[]>("/api/v1/instruments");
}

export function fetchAccounts(): Promise<BackendCheckResult<AccountSnapshotItem[]>> {
  return fetchEndpoint<AccountSnapshotItem[]>("/api/v1/portfolio/accounts");
}

export function fetchOrders(): Promise<BackendCheckResult<OrderItem[]>> {
  return fetchEndpoint<OrderItem[]>("/api/v1/orders");
}

export function fetchRiskPolicy(): Promise<BackendCheckResult<RiskPolicyItem>> {
  return fetchEndpoint<RiskPolicyItem>("/api/v1/risk/policy");
}

export function fetchAuditEvents(): Promise<BackendCheckResult<AuditEventItem[]>> {
  return fetchEndpoint<AuditEventItem[]>("/api/v1/audit-events?limit=15");
}
