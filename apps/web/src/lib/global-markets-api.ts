import { type BackendCheckResult, requestEndpoint } from "@/lib/api";

export interface ExchangeRegistryItem {
  code: string;
  canonical_name: string;
  mic_code: string;
  country_code: string;
  market_region: string;
  trading_currency: string;
  timezone: string;
  calendar_code: string;
  trading_days: number[];
  session_windows: Record<string, unknown>;
  supported_asset_classes: string[];
  supported_timeframes: string[];
  settlement_cycle: string;
  settlement_conventions: Record<string, unknown>;
  default_tick_size: string;
  default_lot_size: string;
  compatible_providers: string[];
  support_tier: string;
  is_operationally_supported: boolean;
  limitations: string[];
  updated_at: string;
}

export interface FxRateItem {
  id: string;
  pair: string;
  base_currency: string;
  quote_currency: string;
  rate: string;
  rate_date: string;
  effective_at: string;
  source: string;
  provenance_note: string;
  is_estimated: boolean;
  verification_status: string;
  recorded_by: string;
  created_at: string;
}

export interface InstrumentResolutionPayload {
  query: string;
  exchange_filter: string | null;
  as_of_date: string | null;
  collision_detected: boolean;
  warning: string | null;
  matches: Array<{
    instrument_id: string;
    canonical_symbol: string;
    exchange: string;
    symbol: string;
    region: string;
    asset_class: string;
    currency: string;
    lifecycle_status: string;
    is_tradable: boolean;
    calendar_code: string;
    timezone: string;
  }>;
}

export interface GlobalValuationPayload {
  account_id: string;
  account_name: string;
  base_currency: string;
  as_of_utc: string;
  valuation_timestamp_policy: string;
  fx_complete: boolean;
  price_complete: boolean;
  valuation_complete: boolean;
  fx_status_counts?: Record<string, number>;
  cash_balance_base: string;
  invested_market_value_base: string | null;
  total_equity_base: string | null;
  total_local_price_pnl_base: string | null;
  total_fx_translation_pnl_base: string | null;
  currency_exposure_pct: Record<string, string>;
  currency_hhi_concentration: string | null;
  exchange_exposure_pct: Record<string, string>;
  geographic_exposure_pct: Record<string, string>;
  positions: Array<{
    instrument_id: string;
    canonical_symbol: string;
    exchange: string;
    instrument_currency: string;
    quantity: string;
    price_status?: string;
    latest_close_native: string | null;
    market_value_native: string | null;
    fx_status: string;
    fx_rate_used: string | null;
    market_value_base: string | null;
    local_price_pnl_base: string | null;
    fx_translation_pnl_base: string | null;
  }>;
  warnings: string[];
}

export interface CrossMarketRiskPayload {
  account_id: string;
  base_currency: string;
  as_of_utc: string;
  valuation_timestamp_policy: string;
  status: string;
  observations_count: number;
  synchronized_sessions_count: number;
  max_close_spread_hours: string | null;
  annualized_volatility_pct: string | null;
  diversification_ratio: string | null;
  cross_market_correlation: Array<{ pair: string; correlation: string | null }>;
  currency_exposure_pct: Record<string, string>;
  exchange_exposure_pct: Record<string, string>;
  geographic_exposure_pct: Record<string, string>;
  warnings: string[];
}

export interface GlobalProviderMatrixPayload {
  realtime_global_data_available: boolean;
  disclaimer: string;
  exchanges: ExchangeRegistryItem[];
  providers: Array<{
    provider_name: string;
    display_name: string;
    provider_type: string;
    supported_regions: string[];
    supported_exchanges: string[];
    supported_asset_classes: string[];
    supported_timeframes: string[];
    is_delayed: boolean;
    default_delay_minutes: number;
    requires_network: boolean;
    requires_api_key: boolean;
    license_summary: string;
    limitations: string[];
    health_status: string;
  }>;
}

export function fetchGlobalExchanges(): Promise<BackendCheckResult<ExchangeRegistryItem[]>> {
  return requestEndpoint<ExchangeRegistryItem[]>("/api/v1/global-markets/exchanges");
}

export function fetchProviderMatrix(): Promise<BackendCheckResult<GlobalProviderMatrixPayload>> {
  return requestEndpoint<GlobalProviderMatrixPayload>("/api/v1/global-markets/providers/matrix");
}

export function fetchFxRates(): Promise<BackendCheckResult<FxRateItem[]>> {
  return requestEndpoint<FxRateItem[]>("/api/v1/global-markets/fx/rates");
}

export function recordFxRate(body: {
  base_currency: string;
  quote_currency: string;
  rate: string;
  effective_at: string;
  source: string;
  provenance_note?: string;
}): Promise<BackendCheckResult<FxRateItem>> {
  return requestEndpoint<FxRateItem>("/api/v1/global-markets/fx/rates", {
    method: "POST",
    body,
  });
}

export function resolveGlobalInstruments(
  query: string,
  exchange?: string,
): Promise<BackendCheckResult<InstrumentResolutionPayload>> {
  const params = new URLSearchParams({ query });
  if (exchange?.trim()) params.set("exchange", exchange.trim());
  return requestEndpoint<InstrumentResolutionPayload>(
    `/api/v1/global-markets/instruments/resolve?${params.toString()}`,
  );
}

export function fetchGlobalAccountValuation(
  accountId: string,
): Promise<BackendCheckResult<GlobalValuationPayload>> {
  return requestEndpoint<GlobalValuationPayload>(
    `/api/v1/global-markets/accounts/${accountId}/valuation`,
  );
}

export function fetchCrossMarketRisk(
  accountId: string,
): Promise<BackendCheckResult<CrossMarketRiskPayload>> {
  return requestEndpoint<CrossMarketRiskPayload>(
    `/api/v1/global-markets/accounts/${accountId}/cross-market-risk`,
  );
}
