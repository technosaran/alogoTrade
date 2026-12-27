import { type BackendCheckResult, requestEndpoint } from "@/lib/api";

export interface PositionAnalyticsRow {
  instrument_id: string;
  symbol: string;
  exchange: string;
  asset_class: string;
  currency: string;
  sector: string | null;
  industry: string | null;
  sector_label: string;
  calendar_code: string;
  timezone: string;
  quantity: string;
  avg_entry_price: string;
  cost_basis: string;
  latest_close: string | null;
  latest_bar_timestamp: string | null;
  latest_bar_timeframe: string | null;
  is_delayed: boolean;
  is_stale: boolean;
  market_value: string | null;
  unrealized_pnl: string | null;
  unrealized_pnl_pct: string | null;
  weight_pct_equity: string | null;
  weight_pct_invested: string | null;
}

export interface AllocationGroupRow {
  group: string;
  instruments_count: number;
  market_value: string | null;
  cost_basis: string;
  unrealized_pnl: string | null;
  weight_pct_equity: string | null;
  weight_pct_invested: string | null;
  valuation_status: "COMPLETE" | "UNAVAILABLE" | string;
}

export interface EquityCurvePoint {
  timestamp: string;
  cash_balance: string | null;
  market_value: string | null;
  equity: string | null;
  drawdown_amount: string | null;
  drawdown_pct: string | null;
}

export interface PortfolioIntelligencePayload {
  account_id: string;
  account_name: string;
  base_currency: string;
  reporting_timezone: string;
  as_of_utc: string;
  is_empty_portfolio: boolean;
  valuation_complete: boolean;
  sector_metadata_complete: boolean;
  total_equity: string | null;
  cash_balance: string;
  reserved_cash: string;
  available_cash: string;
  invested_capital: string | null;
  cost_basis_total: string;
  realized_pnl: string;
  unrealized_pnl: string | null;
  cumulative_return_pct: string | null;
  long_exposure_pct: string | null;
  cash_exposure_pct: string | null;
  gross_exposure_pct: string | null;
  concentration: {
    holdings_count: number;
    hhi_invested: string | null;
    hhi_equity: string | null;
    effective_holdings_count: string | null;
    largest_position_pct: string | null;
    top_3_concentration_pct: string | null;
  };
  positions: PositionAnalyticsRow[];
  allocation_by_instrument: PositionAnalyticsRow[];
  allocation_by_sector: AllocationGroupRow[];
  allocation_by_exchange: AllocationGroupRow[];
  allocation_by_asset_class: AllocationGroupRow[];
  equity_curve: EquityCurvePoint[];
  warnings: string[];
}

export interface RollingRiskPoint {
  timestamp: string;
  annualized_volatility_pct: string | null;
  sharpe_ratio: string | null;
  historical_var_pct: string | null;
  cvar_pct: string | null;
}

export interface RiskMetricsPayload {
  estimate_classification: string;
  is_forecast: boolean;
  observations_count: number;
  min_observations_required: number;
  confidence_level: string;
  risk_free_rate: string;
  timeframe: string;
  annualization_basis: string;
  valuation_complete?: boolean;
  historical_volatility_pct: string | null;
  annualized_volatility_pct: string | null;
  downside_deviation_pct: string | null;
  annualized_downside_deviation_pct: string | null;
  sharpe_ratio: string | null;
  sortino_ratio: string | null;
  max_drawdown_pct: string | null;
  current_drawdown_pct: string | null;
  max_drawdown_duration_bars: number | null;
  max_drawdown_duration_days: string | null;
  recovery_period_bars: number | null;
  recovery_period_days: string | null;
  recovery_status: string;
  historical_var_pct: string | null;
  historical_var_amount: string | null;
  parametric_var_pct: string | null;
  parametric_var_amount: string | null;
  parametric_var_valid: boolean;
  cvar_pct: string | null;
  cvar_amount: string | null;
  skewness: string | null;
  excess_kurtosis: string | null;
  normality_warning: string | null;
  benchmark: {
    symbol: string | null;
    status: string;
    synchronized_observations: number;
    beta: string | null;
    tracking_error_ann_pct: string | null;
    information_ratio: string | null;
  };
  rolling_metrics: RollingRiskPoint[];
  assumptions: Record<string, string>;
  warnings: string[];
}

export interface CorrelationPayload {
  status: string;
  holdings_count: number;
  synchronized_all_observations: number;
  evaluation_start_utc: string | null;
  evaluation_end_utc: string | null;
  symbols: string[];
  correlation_matrix: Array<Array<string | null>>;
  high_correlation_pairs: Array<{
    pair: string;
    correlation: string | null;
    observation_count: number;
  }>;
  correlated_exposure_pct_equity: string | null;
  diversification_ratio: string | null;
  effective_uncorrelated_bets: string | null;
  hidden_concentration_detected: boolean;
  calendar_mismatch_pairs: string[];
  warnings: string[];
}

export interface RiskLimitConfig {
  id: string | null;
  account_id: string;
  version: number;
  is_default_unpersisted: boolean;
  max_single_instrument_pct: string;
  warn_single_instrument_pct: string;
  max_sector_pct: string;
  warn_sector_pct: string;
  max_portfolio_drawdown_pct: string;
  warn_portfolio_drawdown_pct: string;
  max_gross_exposure_pct: string;
  warn_gross_exposure_pct: string;
  min_cash_reserve_pct: string;
  warn_cash_reserve_pct: string;
  max_correlated_exposure_pct: string;
  warn_correlated_exposure_pct: string;
  max_portfolio_volatility_pct: string;
  warn_portfolio_volatility_pct: string;
  correlation_threshold: string;
  lookback_days: number;
  confidence_level: string;
  fail_closed_on_missing_data: boolean;
  updated_by: string;
  updated_at: string | null;
}

export interface LimitCheckRow {
  limit_name: string;
  status: "OK" | "WARNING" | "BREACH" | "UNAVAILABLE" | string;
  measured_value: string | null;
  warning_threshold: string;
  breach_threshold: string;
  reason: string;
}

export interface LimitEvaluationPayload {
  account_id: string;
  as_of_utc: string;
  limit_version: number;
  fail_closed_on_missing_data: boolean;
  overall_status: "OK" | "WARNING" | "BREACH" | "UNAVAILABLE" | string;
  checks: LimitCheckRow[];
  limits: RiskLimitConfig;
}

export interface RiskBreachRecord {
  id: string;
  limit_version: number;
  limit_name: string;
  status: string;
  measured_value: string | null;
  warning_threshold: string | null;
  breach_threshold: string | null;
  reason: string;
  as_of_utc: string;
  recorded_at: string;
}

export interface StressContributionRow {
  instrument_id: string;
  symbol: string;
  sector: string;
  market_value_before: string;
  applied_shock_pct: string | null;
  shock_source: string;
  pnl_impact: string | null;
  market_value_after: string | null;
  equity_impact_pct: string | null;
}

export interface StressScenarioResult {
  run_id?: string;
  id?: string;
  scenario_name: string;
  scenario_kind: "HYPOTHETICAL" | "HISTORICAL" | string;
  is_simulation: boolean;
  label?: string;
  base_currency: string;
  as_of_utc: string;
  portfolio_equity_before: string | null;
  portfolio_equity_after?: string | null;
  estimated_pnl_impact: string | null;
  estimated_equity_impact_pct: string | null;
  gross_exposure_pct_after?: string | null;
  instrument_contributions?: StressContributionRow[];
  warnings?: string[];
}

export interface RiskAttributionPayload {
  volatility_attribution: Array<{
    instrument_id: string;
    symbol: string;
    weight_pct_invested: string | null;
    standalone_volatility_pct: string | null;
    marginal_risk_contribution_pct: string | null;
    component_volatility_pct: string | null;
    volatility_contribution_share_pct: string | null;
  }>;
  drawdown_attribution: Array<{
    instrument_id: string;
    symbol: string;
    peak_price: string;
    trough_price: string;
    peak_to_trough_move_pct: string;
    estimated_drawdown_pnl: string;
  }>;
  sector_concentration_attribution: Array<{
    sector: string;
    instruments_count: number;
    weight_pct_equity: string | null;
    weight_pct_invested: string | null;
    concentration_hhi_share_pct: string | null;
  }>;
  correlation_impact: {
    status: string;
    standalone_weighted_volatility_pct: string | null;
    correlated_portfolio_volatility_pct: string | null;
    uncorrelated_diagonal_volatility_pct: string | null;
    diversification_benefit_pct: string | null;
  };
  rolling_risk_trends: RollingRiskPoint[];
  limitations: string[];
  warnings: string[];
}

export interface PortfolioRiskOverviewPayload {
  account_id: string;
  as_of_utc: string;
  intelligence: PortfolioIntelligencePayload;
  risk_metrics: RiskMetricsPayload;
  correlation: CorrelationPayload;
  limit_evaluation: LimitEvaluationPayload;
  attribution: RiskAttributionPayload;
  recent_breaches: RiskBreachRecord[];
  recent_scenarios: StressScenarioResult[];
  recent_snapshots: Array<{
    id: string;
    as_of_utc: string;
    overall_risk_status: string;
    equity_value: string | null;
    snapshot_hash_sha256: string;
  }>;
  integrations: {
    paper_sessions_count: number;
    active_strategies: string[];
    walk_forward_context: Array<Record<string, unknown>>;
    monte_carlo_context: Array<Record<string, unknown>>;
    regime_context: Array<Record<string, unknown>>;
    market_data_quality_events: Array<{
      id: string;
      event_type: string;
      severity: string;
      detail: string;
      recorded_at: string;
    }>;
    pretrade_risk_policy: Record<string, unknown> | null;
  };
}

export function fetchPortfolioRiskOverview(
  accountId: string,
  params?: {
    confidence_level?: string;
    lookback_bars?: number;
    benchmark_instrument_id?: string;
  },
): Promise<BackendCheckResult<PortfolioRiskOverviewPayload>> {
  const qs = new URLSearchParams();
  if (params?.confidence_level) qs.set("confidence_level", params.confidence_level);
  if (params?.lookback_bars) qs.set("lookback_bars", String(params.lookback_bars));
  if (params?.benchmark_instrument_id) {
    qs.set("benchmark_instrument_id", params.benchmark_instrument_id);
  }
  const suffix = qs.toString() ? `?${qs.toString()}` : "";
  return requestEndpoint<PortfolioRiskOverviewPayload>(
    `/api/v1/portfolio-risk/accounts/${accountId}/overview${suffix}`,
    { method: "GET" },
  );
}

export function evaluatePortfolioLimits(
  accountId: string,
): Promise<BackendCheckResult<LimitEvaluationPayload>> {
  return requestEndpoint<LimitEvaluationPayload>(
    `/api/v1/portfolio-risk/accounts/${accountId}/limits/evaluate`,
    { method: "POST", body: { persist_breaches: true } },
  );
}

export function updatePortfolioLimits(
  accountId: string,
  body: Record<string, unknown>,
  reviewerToken?: string,
): Promise<BackendCheckResult<RiskLimitConfig>> {
  const headers: Record<string, string> = {};
  if (reviewerToken && reviewerToken.trim()) {
    headers["X-Reviewer-Token"] = reviewerToken.trim();
  }
  return requestEndpoint<RiskLimitConfig>(
    `/api/v1/portfolio-risk/accounts/${accountId}/limits`,
    { method: "PUT", headers, body },
  );
}

export function captureRiskSnapshot(
  accountId: string,
): Promise<BackendCheckResult<Record<string, unknown>>> {
  return requestEndpoint<Record<string, unknown>>(
    `/api/v1/portfolio-risk/accounts/${accountId}/snapshots`,
    { method: "POST", body: {} },
  );
}

export function runHypotheticalStress(
  accountId: string,
  body: {
    scenario_name: string;
    market_shock_pct?: string;
    sector_shocks_pct?: Record<string, string>;
    volatility_multiplier?: string;
  },
): Promise<BackendCheckResult<StressScenarioResult>> {
  return requestEndpoint<StressScenarioResult>(
    `/api/v1/portfolio-risk/accounts/${accountId}/scenarios/hypothetical`,
    { method: "POST", body },
  );
}

export function runHistoricalStress(
  accountId: string,
  body: {
    scenario_name: string;
    start_date: string;
    end_date: string;
    sector_filter?: string;
  },
): Promise<BackendCheckResult<StressScenarioResult>> {
  return requestEndpoint<StressScenarioResult>(
    `/api/v1/portfolio-risk/accounts/${accountId}/scenarios/historical`,
    { method: "POST", body },
  );
}
