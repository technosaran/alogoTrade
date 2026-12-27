import { type BackendCheckResult, requestEndpoint } from "@/lib/api";

export interface ConstructionConfigItem {
  id: string;
  account_id: string;
  name: string;
  version: number;
  cash_reserve_pct: string;
  max_position_pct: string;
  max_sector_pct: string;
  rebalance_frequency: string;
  rebalance_threshold_pct: string;
  min_trade_value: string;
  slippage_bps: string;
  lookback_days: number;
  min_observations: number;
  estimation_ratio: string;
  covariance_method: string;
  expected_return_method: string;
  updated_by: string;
  updated_at: string;
}

export interface AllocationTargetRow {
  key: string;
  label: string;
  instrument_id: string;
  symbol: string;
  strategy_id: string | null;
  sector: string;
  target_weight: string;
  target_weight_pct: string;
}

export interface StrategyAllocationRow {
  strategy_id: string;
  target_weight: string;
  target_weight_pct: string;
}

export interface RiskContributionRow {
  key?: string;
  label?: string;
  instrument_id?: string;
  symbol?: string;
  strategy_id?: string | null;
  weight_pct: string | null;
  marginal_risk_contribution_pct?: string | null;
  component_risk_contribution_pct: string | null;
  actual_risk_share_pct: string | null;
  target_risk_budget_pct: string | null;
  risk_budget_deviation_pct: string | null;
}

export interface RiskBudgetDecomposition {
  status: string;
  portfolio_volatility_ann_pct: string | null;
  constituent_risk_contributions?: RiskContributionRow[];
  instrument_risk_contributions: RiskContributionRow[];
  instruments?: RiskContributionRow[];
  strategy_risk_contributions: RiskContributionRow[];
  max_abs_risk_budget_deviation_pct: string | null;
  concentration: {
    weight_hhi: string | null;
    risk_hhi: string | null;
    effective_bets: string | null;
  };
  concentration_warnings: string[];
}

export interface PerformanceSummaryMetrics {
  observations_count: number;
  cagr_pct: string | null;
  total_return_pct: string | null;
  annualized_volatility_pct: string | null;
  sharpe_ratio: string | null;
  sortino_ratio: string | null;
  max_drawdown_pct: string | null;
  historical_var_pct: string | null;
  cvar_pct: string | null;
}

export interface PortfolioConstructionRunResult {
  run_id?: string;
  id?: string;
  account_id: string;
  run_name: string;
  as_of_utc: string;
  base_currency: string;
  optimization_method: string;
  solver_status: "ANALYTICAL" | "CONVERGED" | "FAILED_TO_CONVERGE" | "INFEASIBLE" | string;
  solver_message: string;
  solver_iterations: number;
  max_constraint_violation: string | null;
  diversification_ratio: string | null;
  cash_weight: string;
  cash_weight_pct: string;
  gross_exposure: string | null;
  allocations: AllocationTargetRow[];
  strategy_allocations: StrategyAllocationRow[];
  risk_budget: RiskBudgetDecomposition | null;
  in_sample_performance: PerformanceSummaryMetrics | null;
  out_of_sample_performance: PerformanceSummaryMetrics | null;
  expected_return_assumptions: {
    method: string;
    classification: string;
    sample_size: number;
    shrinkage_factor: string | null;
    details: Record<string, unknown>;
    sensitivity: Array<Record<string, unknown>> | null;
  };
  covariance_diagnostics: {
    method: string;
    sample_size: number;
    shrinkage_intensity: string | null;
    min_eigenvalue_raw: string | null;
    condition_number: string | null;
    regularized: boolean;
  };
  window: {
    start_utc: string;
    split_utc: string;
    end_utc: string;
    total_observations: number;
    in_sample_observations: number;
    out_of_sample_observations: number;
    annualization_basis: string;
  };
  constraints: Record<string, unknown>;
  config_hash_sha256: string;
  warnings: string[];
}

export interface AccountRiskBudgetPayload {
  account_id: string;
  as_of_utc: string;
  risk_data_status: "VERIFIED" | "UNAVAILABLE" | string;
  reason?: string;
  verified_eod_observations_count?: number;
  risk_budget: RiskBudgetDecomposition | null;
}

export interface PortfolioComparisonRow {
  portfolio_name: string;
  solver_status: string;
  solver_message: string;
  cagr_pct: string | null;
  annualized_volatility_pct: string | null;
  sharpe_ratio: string | null;
  sortino_ratio: string | null;
  max_drawdown_pct: string | null;
  historical_var_pct: string | null;
  cvar_pct: string | null;
  turnover_pct: string | null;
  estimated_transaction_cost: string | null;
  cash_allocation_pct: string;
  concentration_hhi: string | null;
  diversification_ratio: string | null;
  weights?: Record<string, string | null>;
}

export interface PortfolioComparisonPayload {
  account_id: string;
  as_of_utc: string;
  base_currency: string;
  window: {
    start_utc: string;
    split_utc: string;
    end_utc: string;
    in_sample_observations: number;
    out_of_sample_observations: number;
    annualization_basis: string;
  };
  portfolios: PortfolioComparisonRow[];
  warnings: string[];
}

export interface RebalancePreviewPayload {
  simulation_id?: string;
  account_id: string;
  simulation_name: string;
  simulation_kind: "PREVIEW" | string;
  is_simulation: boolean;
  orders_submitted: number;
  holdings_mutated: boolean;
  as_of_utc: string;
  base_currency: string;
  rebalance_frequency: string;
  rebalance_threshold_pct: string;
  threshold_triggered: boolean;
  max_abs_drift_pct: string;
  portfolio_equity: string;
  current_cash: string;
  projected_cash_after: string;
  cash_reserve_target: string;
  estimated_turnover_pct: string;
  gross_traded_notional: string;
  estimated_total_fees: string;
  estimated_slippage_cost: string;
  pre_rebalance_risk_limit_status: string;
  drifts: Array<{
    instrument_id: string;
    symbol: string;
    sector: string;
    current_weight_pct: string;
    target_weight_pct: string;
    drift_pct: string;
    threshold_breached: boolean;
  }>;
  suggested_trades: Array<{
    instrument_id: string;
    symbol: string;
    side: "BUY" | "SELL" | string;
    suggested_quantity: string;
    reference_price: string;
    estimated_notional: string;
    estimated_fees: string;
    estimated_slippage_cost: string;
    fee_schedule_code: string;
    status: string;
  }>;
  warnings: string[];
}

export interface RebalanceBacktestPayload {
  simulation_id?: string;
  account_id: string;
  simulation_name: string;
  simulation_kind: "HISTORICAL_BACKTEST" | string;
  is_simulation: boolean;
  orders_submitted: number;
  holdings_mutated: boolean;
  as_of_utc: string;
  base_currency: string;
  optimization_method: string;
  rebalance_frequency: string;
  rebalance_threshold_pct: string;
  lookback_days: number;
  rebalance_count: number;
  estimated_turnover_pct: string | null;
  estimated_total_fees: string | null;
  estimated_slippage_cost: string | null;
  performance: PerformanceSummaryMetrics;
  benchmark: (PerformanceSummaryMetrics & { symbol: string; status: string }) | null;
  rebalance_events: Array<{
    date: string;
    solver_status: string;
    traded_notional: string | null;
    fees: string | null;
    slippage: string | null;
  }>;
  oos_equity_curve: Array<{ date: string; equity: string | null; cash: string | null }>;
  warnings: string[];
}

export function fetchConstructionConfigs(
  accountId: string,
): Promise<BackendCheckResult<ConstructionConfigItem[]>> {
  return requestEndpoint<ConstructionConfigItem[]>(
    `/api/v1/portfolio-construction/accounts/${accountId}/configs`,
  );
}

export function saveConstructionConfig(
  accountId: string,
  payload: Record<string, unknown>,
): Promise<BackendCheckResult<ConstructionConfigItem>> {
  return requestEndpoint<ConstructionConfigItem>(
    `/api/v1/portfolio-construction/accounts/${accountId}/configs`,
    { method: "PUT", body: JSON.stringify(payload) },
  );
}

export function fetchConstructionRuns(
  accountId: string,
): Promise<BackendCheckResult<Array<{ id: string; run_name: string; optimization_method: string; solver_status: string; created_at: string; result: PortfolioConstructionRunResult }>>> {
  return requestEndpoint(
    `/api/v1/portfolio-construction/accounts/${accountId}/runs`,
  );
}

export function runPortfolioConstruction(
  accountId: string,
  payload: Record<string, unknown>,
): Promise<BackendCheckResult<PortfolioConstructionRunResult>> {
  return requestEndpoint<PortfolioConstructionRunResult>(
    `/api/v1/portfolio-construction/accounts/${accountId}/runs`,
    { method: "POST", body: JSON.stringify(payload) },
  );
}

export function fetchAccountRiskBudget(
  accountId: string,
): Promise<BackendCheckResult<AccountRiskBudgetPayload>> {
  return requestEndpoint<AccountRiskBudgetPayload>(
    `/api/v1/portfolio-construction/accounts/${accountId}/risk-budget`,
  );
}

export function comparePortfolios(
  accountId: string,
  payload: Record<string, unknown>,
): Promise<BackendCheckResult<PortfolioComparisonPayload>> {
  return requestEndpoint<PortfolioComparisonPayload>(
    `/api/v1/portfolio-construction/accounts/${accountId}/compare`,
    { method: "POST", body: JSON.stringify(payload) },
  );
}

export function previewPortfolioRebalance(
  accountId: string,
  payload: Record<string, unknown>,
): Promise<BackendCheckResult<RebalancePreviewPayload>> {
  return requestEndpoint<RebalancePreviewPayload>(
    `/api/v1/portfolio-construction/accounts/${accountId}/rebalance/preview`,
    { method: "POST", body: JSON.stringify(payload) },
  );
}

export function runRebalanceBacktest(
  accountId: string,
  payload: Record<string, unknown>,
): Promise<BackendCheckResult<RebalanceBacktestPayload>> {
  return requestEndpoint<RebalanceBacktestPayload>(
    `/api/v1/portfolio-construction/accounts/${accountId}/rebalance/backtest`,
    { method: "POST", body: JSON.stringify(payload) },
  );
}
