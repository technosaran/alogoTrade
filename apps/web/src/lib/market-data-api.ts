import { requestEndpoint, type BackendCheckResult, type InstrumentItem } from "@/lib/api";
import type { MarketDataQualityItem } from "@/lib/paper-api";

export interface Phase8InstrumentItem extends InstrumentItem {
  lifecycle_status: string;
  underlying_symbol: string | null;
  expiry_date: string | null;
  strike_price: string | null;
  option_type: string | null;
  delisted_at: string | null;
}

export interface ProviderCapabilitiesItem {
  provider_name: string;
  display_name: string;
  provider_type: string;
  supported_regions: string[];
  supported_exchanges: string[];
  supported_asset_classes: string[];
  supported_timeframes: string[];
  supported_formats: string[];
  is_delayed: boolean;
  default_delay_minutes: number;
  requires_network: boolean;
  requires_api_key: boolean;
  license_summary: string;
  limitations: string[];
}

export interface ProviderHealthItem {
  provider_name: string;
  status: string;
  is_available: boolean;
  checked_at: string;
  latency_ms: number | null;
  message: string;
  details: Record<string, unknown>;
}

export interface IngestionRunItem {
  id: string;
  provider: string;
  status: string;
  instrument_id: string | null;
  timeframe: string | null;
  source_symbol: string | null;
  raw_payload_checksum_sha256: string | null;
  data_format: string;
  verification_status: string;
  is_delayed: boolean;
  delay_minutes: number;
  bars_inserted: number;
  bars_skipped: number;
  bars_conflicted: number;
  started_at: string;
  finished_at: string | null;
}

export interface DataQualityEventItem {
  id: string;
  instrument_id: string;
  timeframe: string;
  provider: string;
  event_type: string;
  severity: string;
  bar_timestamp: string | null;
  summary: string;
  recorded_at: string;
}

export interface Phase8QualityItem extends MarketDataQualityItem {
  lifecycle_status?: string;
  outlier_gap_count?: number;
  conflicted_event_count?: number;
  ca_warnings?: string[];
}

export interface MarketDataDashboardItem {
  timeframe: string;
  instrument_count: number;
  instruments: Phase8QualityItem[];
  providers: ProviderCapabilitiesItem[];
  recent_runs: IngestionRunItem[];
  recent_quality_events: DataQualityEventItem[];
}

export interface InstrumentProviderMappingItem {
  id: string;
  instrument_id: string;
  provider: string;
  provider_symbol: string;
  provider_exchange: string | null;
  effective_from: string;
  effective_to: string | null;
  is_active: boolean;
  is_primary: boolean;
  notes: string;
}

export interface CorporateActionItem {
  id: string;
  instrument_id: string;
  action_type: string;
  ex_date: string;
  ratio: string;
  cash_amount: string;
  subscription_price: string | null;
  rights_existing_shares: string | null;
  rights_new_shares: string | null;
  new_symbol: string | null;
  source: string;
  verification_status: string;
  note: string;
}

export interface AppliedCorporateActionItem {
  id: string;
  action_type: string;
  ex_date: string;
  verification_status: string;
  is_verified: boolean;
  source: string;
  methodology: string;
  single_event_factor: string;
  calculation_details: Record<string, unknown>;
}

export interface ExcludedCorporateActionItem {
  id: string;
  action_type: string;
  ex_date: string;
  verification_status: string;
  source: string;
  reason: string;
}

export interface UnavailableCorporateActionItem {
  id: string;
  action_type: string;
  ex_date: string;
  verification_status: string;
  reason_code: string;
  summary: string;
  details: Record<string, unknown>;
}

export interface AdjustedBarPointItem {
  bar_timestamp: string;
  local_date: string;
  raw_close: string;
  adjusted_close: string;
  adjustment_factor: string;
  raw_volume: string;
  adjusted_volume: string;
}

export interface AdjustedSeriesItem {
  instrument_id: string;
  timeframe: string;
  eligibility_policy: string;
  include_dividends: boolean;
  methodology_version: string;
  cutoff_mode: string;
  ca_cutoff_date: string | null;
  is_point_in_time_safe: boolean;
  is_verified_adjustment: boolean;
  adjustment_available: boolean;
  applied_actions: AppliedCorporateActionItem[];
  excluded_actions: ExcludedCorporateActionItem[];
  unavailable_actions: UnavailableCorporateActionItem[];
  warnings: string[];
  bars: AdjustedBarPointItem[];
}

export interface CorporateActionDiscrepancyItem {
  discrepancy_type: string;
  severity: string;
  bar_timestamp: string | null;
  local_date: string;
  summary: string;
}

export interface CalendarOverrideItem {
  id: string;
  calendar_code: string;
  session_date: string;
  name: string;
  override_type: string;
  is_closed: boolean;
  open_local: string | null;
  close_local: string | null;
  version: string;
}

export function fetchMarketDataDashboard(
  timeframe: string = "1d",
): Promise<BackendCheckResult<MarketDataDashboardItem>> {
  return requestEndpoint<MarketDataDashboardItem>(
    `/api/v1/market-data/dashboard?timeframe=${encodeURIComponent(timeframe)}`,
  );
}

export function fetchProviderHealth(
  probeNetwork: boolean = false,
): Promise<BackendCheckResult<ProviderHealthItem[]>> {
  return requestEndpoint<ProviderHealthItem[]>(
    `/api/v1/market-data/providers/health?probe_network=${probeNetwork ? "true" : "false"}`,
  );
}

export function ingestMarketDataBatch(body: {
  instrument_id: string;
  provider: "csv" | "nse_bhavcopy_csv" | "stooq_eod";
  timeframe: string;
  csv_text?: string;
  stooq_symbol?: string;
  is_adjusted?: boolean;
}): Promise<BackendCheckResult<Record<string, unknown>>> {
  return requestEndpoint<Record<string, unknown>>("/api/v1/market-data/ingest", {
    method: "POST",
    body,
  });
}

export function recordDataQualitySnapshot(
  instrumentId: string,
  timeframe: string = "1d",
): Promise<BackendCheckResult<Phase8QualityItem>> {
  return requestEndpoint<Phase8QualityItem>(
    `/api/v1/market-data/quality/snapshot?instrument_id=${encodeURIComponent(instrumentId)}&timeframe=${encodeURIComponent(timeframe)}`,
    { method: "POST" },
  );
}

export function fetchPhase8Instruments(
  query?: string,
): Promise<BackendCheckResult<Phase8InstrumentItem[]>> {
  const qs = query?.trim()
    ? `?active_only=false&query=${encodeURIComponent(query.trim())}`
    : "?active_only=false";
  return requestEndpoint<Phase8InstrumentItem[]>(`/api/v1/instruments${qs}`);
}

export function updateInstrumentLifecycle(
  instrumentId: string,
  body: { lifecycle_status: string; reason: string; source?: string },
): Promise<BackendCheckResult<Phase8InstrumentItem>> {
  return requestEndpoint<Phase8InstrumentItem>(
    `/api/v1/instruments/${encodeURIComponent(instrumentId)}/lifecycle`,
    { method: "POST", body },
  );
}

export function fetchProviderMappings(
  instrumentId?: string,
): Promise<BackendCheckResult<InstrumentProviderMappingItem[]>> {
  const qs = instrumentId
    ? `?instrument_id=${encodeURIComponent(instrumentId)}`
    : "";
  return requestEndpoint<InstrumentProviderMappingItem[]>(
    `/api/v1/instruments/provider-mappings${qs}`,
  );
}

export function createProviderMapping(
  instrumentId: string,
  body: { provider: string; provider_symbol: string; notes?: string },
): Promise<BackendCheckResult<InstrumentProviderMappingItem>> {
  return requestEndpoint<InstrumentProviderMappingItem>(
    `/api/v1/instruments/${encodeURIComponent(instrumentId)}/provider-mappings`,
    { method: "POST", body },
  );
}

export function fetchCorporateActions(
  instrumentId?: string,
): Promise<BackendCheckResult<CorporateActionItem[]>> {
  const qs = instrumentId
    ? `?instrument_id=${encodeURIComponent(instrumentId)}`
    : "";
  return requestEndpoint<CorporateActionItem[]>(
    `/api/v1/market-data/corporate-actions${qs}`,
  );
}

export function createCorporateAction(body: {
  instrument_id: string;
  action_type: string;
  ex_date: string;
  ratio?: string;
  cash_amount: string;
  subscription_price?: string;
  rights_existing_shares?: string;
  rights_new_shares?: string;
  note?: string;
}): Promise<BackendCheckResult<CorporateActionItem>> {
  return requestEndpoint<CorporateActionItem>("/api/v1/market-data/corporate-actions", {
    method: "POST",
    body,
  });
}

export function reconcileCorporateActions(
  instrumentId: string,
  timeframe: string = "1d",
): Promise<BackendCheckResult<CorporateActionDiscrepancyItem[]>> {
  return requestEndpoint<CorporateActionDiscrepancyItem[]>(
    `/api/v1/market-data/corporate-actions/reconcile?instrument_id=${encodeURIComponent(instrumentId)}&timeframe=${encodeURIComponent(timeframe)}`,
    { method: "POST" },
  );
}

export function fetchAdjustedBars(
  instrumentId: string,
  timeframe: string = "1d",
  options?: {
    includeDividends?: boolean;
    eligibilityPolicy?: "VERIFIED_ONLY" | "INCLUDE_UNVERIFIED";
    includeUnverified?: boolean;
    cutoffMode?: "CURRENT_RETROSPECTIVE" | "POINT_IN_TIME";
    caCutoffDate?: string;
  },
): Promise<BackendCheckResult<AdjustedSeriesItem>> {
  const qs = new URLSearchParams({
    instrument_id: instrumentId,
    timeframe,
    include_dividends: options?.includeDividends ? "true" : "false",
    eligibility_policy: options?.eligibilityPolicy ?? "VERIFIED_ONLY",
    include_unverified: options?.includeUnverified ? "true" : "false",
    cutoff_mode: options?.cutoffMode ?? "CURRENT_RETROSPECTIVE",
  });
  if (options?.caCutoffDate) {
    qs.set("ca_cutoff_date", options.caCutoffDate);
  }
  return requestEndpoint<AdjustedSeriesItem>(
    `/api/v1/market-data/adjusted-bars?${qs.toString()}`,
  );
}

export function fetchCalendarOverrides(
  calendarCode: string,
): Promise<BackendCheckResult<CalendarOverrideItem[]>> {
  return requestEndpoint<CalendarOverrideItem[]>(
    `/api/v1/calendars/${encodeURIComponent(calendarCode)}/overrides`,
  );
}
