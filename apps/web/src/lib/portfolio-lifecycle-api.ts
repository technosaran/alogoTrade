import { type BackendCheckResult, requestEndpoint } from "@/lib/api";

export interface AllocationTargetEntry {
  instrument_id: string;
  symbol: string;
  strategy_id: string;
  sector: string;
  asset_class: string;
  currency: string;
  target_weight: string;
  target_weight_pct: string;
}

export interface PortfolioAllocationVersionItem {
  id: string;
  account_id: string;
  version_number: number;
  version_label: string;
  strategy_evaluation_id: string | null;
  construction_run_id: string | null;
  strategy_version_id: string | null;
  lifecycle_status: string;
  is_locked: boolean;
  is_live_deployment: boolean;
  cash_reserve_pct: string;
  max_gross_exposure_pct: string;
  target_gross_exposure_pct: string;
  spec_hash_sha256: string;
  target_allocations: AllocationTargetEntry[];
  source_summary: Record<string, unknown>;
  created_by: string;
  reviewed_by: string | null;
  reviewer_role: string | null;
  review_notes: string | null;
  rejection_reason: string | null;
  approved_at: string | null;
  activated_at: string | null;
  paused_at: string | null;
  retired_at: string | null;
  idempotency_key: string;
  created_at: string;
  updated_at: string;
}

export interface ExposureOverviewPayload {
  account_id: string;
  account_name: string;
  base_currency: string;
  as_of_utc: string;
  ledger_trial_balanced: boolean;
  valuation_complete: boolean;
  active_allocation_version: PortfolioAllocationVersionItem | null;
  total_equity: string | null;
  cash_balance: string;
  available_cash: string;
  reserved_cash: string;
  cash_allocation_pct: string | null;
  gross_exposure_pct: string | null;
  net_exposure_pct: string | null;
  leverage_ratio: string | null;
  max_abs_drift_pct: string | null;
  hhi_concentration: string | null;
  instrument_exposures: Array<{
    instrument_id: string;
    symbol: string;
    sector: string;
    asset_class: string;
    currency: string;
    quantity: string;
    market_value: string | null;
    current_weight_pct: string | null;
    target_weight_pct: string;
    drift_pct: string | null;
  }>;
  strategy_allocations: Array<{ strategy_id: string; target_weight_pct: string }>;
  sector_exposures_pct: Record<string, string>;
  asset_class_exposures_pct: Record<string, string>;
  currency_exposures: Record<string, string>;
}

export interface RebalanceProposalItem {
  id: string;
  account_id: string;
  allocation_version_id: string;
  proposal_name: string;
  status: string;
  as_of_utc: string;
  rebalance_threshold_pct: string;
  min_trade_value: string;
  slippage_bps: string;
  total_equity: string;
  available_cash: string;
  reserved_cash: string;
  max_abs_drift_pct: string;
  estimated_turnover_pct: string;
  estimated_total_fees: string;
  estimated_slippage_cost: string;
  proposed_orders: Array<Record<string, unknown>>;
  rejected_orders: Array<Record<string, unknown>>;
  exposure_before: Record<string, unknown>;
  exposure_after: Record<string, unknown>;
  risk_check_summary: Record<string, unknown>;
  created_by: string;
  approved_by: string | null;
  reviewer_role: string | null;
  approval_notes: string | null;
  rejection_reason: string | null;
  approved_at: string | null;
  executed_by: string | null;
  executed_at: string | null;
  execution_summary: Record<string, unknown> | null;
  linked_orders: Array<Record<string, unknown>>;
  created_at: string;
}

export interface PortfolioHealthCheckItem {
  id: string;
  account_id: string;
  allocation_version_id: string | null;
  overall_status: string;
  blocks_new_orders: boolean;
  strategy_health: Array<Record<string, unknown>>;
  portfolio_metrics: Record<string, unknown>;
  breaches: Array<{ code: string; severity: string; detail: string }>;
  reconciliation_summary: Record<string, unknown>;
  evaluated_at: string;
}

export interface PortfolioAttributionPayload {
  account_id: string;
  base_currency: string;
  as_of_utc: string;
  valuation_complete: boolean;
  ledger_reconciled: boolean;
  cash_balance: string;
  total_equity: string | null;
  total_realized_pnl: string;
  dividend_income: string;
  total_unrealized_pnl: string | null;
  total_fees_and_taxes: string;
  total_slippage_cost: string;
  by_strategy: Array<Record<string, unknown>>;
  by_instrument: Array<Record<string, unknown>>;
  by_sector: Array<Record<string, unknown>>;
  by_asset_class: Array<Record<string, unknown>>;
}

export interface LifecycleAuditEventItem {
  id: number;
  account_id: string;
  allocation_version_id: string | null;
  proposal_id: string | null;
  event_type: string;
  from_state: string | null;
  to_state: string | null;
  actor: string;
  actor_role: string;
  reason: string;
  occurred_at: string;
}

export interface LifecycleReconciliationPayload {
  account_id: string;
  reconciliation_run_id: string;
  status: string;
  oms_ledger_status: string;
  discrepancy_count: number;
  issues: Array<Record<string, unknown>>;
  links_verified: number;
  stale_proposals_count: number;
  max_abs_drift_pct: string | null;
  occurred_at: string;
}

function tokenHeaders(reviewerToken: string): Record<string, string> {
  return reviewerToken.trim() ? { "X-Reviewer-Token": reviewerToken.trim() } : {};
}

export function fetchAllocationVersions(
  accountId: string,
): Promise<BackendCheckResult<PortfolioAllocationVersionItem[]>> {
  return requestEndpoint<PortfolioAllocationVersionItem[]>(
    `/api/v1/portfolio-lifecycle/accounts/${accountId}/allocations`,
  );
}

export function createAllocationDraft(
  accountId: string,
  body: Record<string, unknown>,
  reviewerToken: string,
): Promise<BackendCheckResult<PortfolioAllocationVersionItem>> {
  return requestEndpoint<PortfolioAllocationVersionItem>(
    `/api/v1/portfolio-lifecycle/accounts/${accountId}/allocations/draft`,
    { method: "POST", body, headers: tokenHeaders(reviewerToken) },
  );
}

export function transitionAllocationVersion(
  versionId: string,
  action: "submit-review" | "approve" | "reject" | "activate" | "pause" | "retire",
  body: { reason: string; notes?: string },
  reviewerToken: string,
): Promise<BackendCheckResult<PortfolioAllocationVersionItem>> {
  return requestEndpoint<PortfolioAllocationVersionItem>(
    `/api/v1/portfolio-lifecycle/allocations/${versionId}/${action}`,
    { method: "POST", body, headers: tokenHeaders(reviewerToken) },
  );
}

export function fetchExposureOverview(
  accountId: string,
): Promise<BackendCheckResult<ExposureOverviewPayload>> {
  return requestEndpoint<ExposureOverviewPayload>(
    `/api/v1/portfolio-lifecycle/accounts/${accountId}/exposure`,
  );
}

export function fetchRebalanceProposals(
  accountId: string,
): Promise<BackendCheckResult<RebalanceProposalItem[]>> {
  return requestEndpoint<RebalanceProposalItem[]>(
    `/api/v1/portfolio-lifecycle/accounts/${accountId}/proposals`,
  );
}

export function createRebalanceProposal(
  accountId: string,
  body: Record<string, unknown>,
  reviewerToken: string,
): Promise<BackendCheckResult<RebalanceProposalItem>> {
  return requestEndpoint<RebalanceProposalItem>(
    `/api/v1/portfolio-lifecycle/accounts/${accountId}/proposals`,
    { method: "POST", body, headers: tokenHeaders(reviewerToken) },
  );
}

export function actOnRebalanceProposal(
  proposalId: string,
  action: "approve" | "reject" | "execute",
  body: Record<string, unknown>,
  reviewerToken: string,
): Promise<BackendCheckResult<RebalanceProposalItem>> {
  return requestEndpoint<RebalanceProposalItem>(
    `/api/v1/portfolio-lifecycle/proposals/${proposalId}/${action}`,
    { method: "POST", body, headers: tokenHeaders(reviewerToken) },
  );
}

export function fetchHealthChecks(
  accountId: string,
): Promise<BackendCheckResult<PortfolioHealthCheckItem[]>> {
  return requestEndpoint<PortfolioHealthCheckItem[]>(
    `/api/v1/portfolio-lifecycle/accounts/${accountId}/health`,
  );
}

export function evaluatePortfolioHealth(
  accountId: string,
  body: Record<string, unknown> = {},
): Promise<BackendCheckResult<PortfolioHealthCheckItem>> {
  return requestEndpoint<PortfolioHealthCheckItem>(
    `/api/v1/portfolio-lifecycle/accounts/${accountId}/health/evaluate`,
    { method: "POST", body },
  );
}

export function acknowledgeHealthBreach(
  accountId: string,
  healthCheckId: string,
  reason: string,
  reviewerToken: string,
): Promise<BackendCheckResult<Record<string, unknown>>> {
  return requestEndpoint<Record<string, unknown>>(
    `/api/v1/portfolio-lifecycle/accounts/${accountId}/health/${healthCheckId}/acknowledge`,
    { method: "POST", body: { reason }, headers: tokenHeaders(reviewerToken) },
  );
}

export function fetchPortfolioAttribution(
  accountId: string,
): Promise<BackendCheckResult<PortfolioAttributionPayload>> {
  return requestEndpoint<PortfolioAttributionPayload>(
    `/api/v1/portfolio-lifecycle/accounts/${accountId}/attribution`,
  );
}

export function runLifecycleReconciliation(
  accountId: string,
  reviewerToken: string,
): Promise<BackendCheckResult<LifecycleReconciliationPayload>> {
  return requestEndpoint<LifecycleReconciliationPayload>(
    `/api/v1/portfolio-lifecycle/accounts/${accountId}/reconcile`,
    { method: "POST", body: {}, headers: tokenHeaders(reviewerToken) },
  );
}

export function fetchLifecycleAuditEvents(
  accountId: string,
): Promise<BackendCheckResult<LifecycleAuditEventItem[]>> {
  return requestEndpoint<LifecycleAuditEventItem[]>(
    `/api/v1/portfolio-lifecycle/accounts/${accountId}/audit-events`,
  );
}
