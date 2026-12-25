import { type BackendCheckResult, requestEndpoint } from "@/lib/api";

export interface EligibilityCheckItem {
  code: string;
  category: string;
  status: "PASS" | "REVIEW_REQUIRED" | "BLOCKED" | string;
  summary: string;
  evidence: Record<string, unknown>;
}

export interface EligibilityReportPayload {
  overall_status: "ELIGIBLE" | "REVIEW_REQUIRED" | "BLOCKED" | string;
  evaluated_at: string;
  checks: EligibilityCheckItem[];
  blockers: string[];
  warnings: string[];
  summary: {
    passed_count: number;
    review_required_count: number;
    blocked_count: number;
  };
  disclaimer: string;
}

export interface StrategyVersionItem {
  id: string;
  strategy_id: string;
  version_number: number;
  version_tag: string;
  config_hash_sha256: string;
  strategy_source_ref: string;
  strategy_code_version: string;
  parameters: Record<string, unknown>;
  instrument_universe: Array<Record<string, unknown>>;
  market_region: string;
  timeframe: string;
  indicator_config: Record<string, unknown>;
  entry_rules: string;
  exit_rules: string;
  position_sizing_rule: string;
  risk_constraints_rule: string;
  risk_config: Record<string, unknown>;
  backtest_run_id: string;
  walk_forward_experiment_id: string | null;
  monte_carlo_experiment_id: string | null;
  bootstrap_experiment_id: string | null;
  overfitting_experiment_id: string | null;
  sensitivity_experiment_id: string | null;
  dataset_id: string;
  dataset_version: number;
  dataset_checksum_sha256: string;
  data_provenance: Record<string, unknown>;
  calendar_code: string;
  calendar_verification_status: string;
  calendar_provenance: Record<string, unknown>;
  fee_schedule_code: string;
  slippage_bps: string;
  execution_assumptions: Record<string, unknown>;
  is_locked: boolean;
  lifecycle_status: string;
  created_by: string;
  created_at: string;
}

export interface StrategyPromotionItem {
  id: string;
  strategy_version_id: string;
  current_state: string;
  eligibility_status: string;
  eligibility_policy: Record<string, unknown>;
  eligibility_report: EligibilityReportPayload | null;
  reviewer_id: string | null;
  reviewer_role: string | null;
  approval_timestamp: string | null;
  approval_decision: string | null;
  approval_notes: string | null;
  rejection_reason: string | null;
  validation_evidence: Record<string, unknown> | null;
  approved_risk_config: Record<string, unknown> | null;
  created_at: string;
  updated_at: string;
}

export interface PaperDeploymentSnapshotItem {
  id: string;
  snapshot_version: number;
  strategy_version_id: string;
  promotion_id: string;
  paper_session_id: string | null;
  account_id: string;
  instrument_id: string;
  instrument_universe: Array<Record<string, unknown>>;
  parameters: Record<string, unknown>;
  risk_config: Record<string, unknown>;
  starting_paper_capital: string;
  calendar_code: string;
  calendar_verification_status: string;
  fee_schedule_code: string;
  execution_assumptions: Record<string, unknown>;
  dataset_id: string;
  dataset_version: number;
  dataset_checksum_sha256: string;
  session_config: Record<string, unknown>;
  snapshot_checksum_sha256: string;
  deployment_status: string;
  approved_by: string;
  approved_at: string;
  created_at: string;
  updated_at: string;
}

export interface DeploymentMonitoringPayload {
  snapshot_id: string;
  snapshot_version: number;
  strategy_version_id: string;
  promotion_id: string;
  strategy_id: string;
  version_tag: string;
  lifecycle_state: string;
  deployment_status: string;
  paper_session_id: string | null;
  paper_session_status: string;
  simulated_only: boolean;
  backtest_performance: {
    label: string;
    backtest_run_id: string;
    total_return_pct: string | number | null;
    sharpe_ratio: string | number | null;
    max_drawdown_pct: string | number | null;
  };
  out_of_sample_performance: {
    label: string;
    walk_forward_experiment_id: string | null;
    oos_compounded_return_pct: string | number | null;
    mean_oos_sharpe: string | number | null;
    windows_count: number;
  };
  paper_performance: {
    label: string;
    account_id: string;
    base_currency: string;
    starting_paper_capital: string;
    current_paper_equity: string;
    cash_balance: string;
    reserved_cash: string;
    available_cash: string;
    position_quantity: string;
    market_value: string;
    realized_pnl: string;
    unrealized_pnl: string;
    drawdown_pct: string;
    gross_exposure_pct: string;
    orders_count: number;
    fills_count: number;
    processed_bars_count: number;
    last_processed_bar_ts: string | null;
  };
  operational_health: {
    reconciliation_status: string;
    reconciliation_discrepancies: number;
    data_quality_status: string;
    calendar_verification_status: string;
    risk_breaches_count: number;
    recent_risk_breaches: Array<{ order_id: string; reason: string; evaluated_at: string }>;
  };
}

export interface PromotionAuditEventItem {
  id: number;
  promotion_id: string;
  strategy_version_id: string;
  from_state: string | null;
  to_state: string;
  action: string;
  actor: string;
  request_id: string;
  reason: string;
  evidence: Record<string, unknown>;
  occurred_at: string;
}

export interface ValidationRunItem {
  id: string;
  strategy_version_id: string;
  strategy_id: string;
  version_number: number;
  config_hash_sha256: string;
  backtest_run_id: string;
  dataset_id: string;
  dataset_checksum_sha256: string;
  quant_engine_version: string;
  reference_validation_version: string;
  test_suite_id: string;
  tolerance_profile: Record<string, unknown>;
  validation_status: "PENDING" | "PASSED" | "FAILED" | "INVALIDATED" | string;
  failed_check_count: number;
  total_check_count: number;
  results_summary: Record<string, unknown>;
  failure_reason: string | null;
  validated_by: string;
  validation_timestamp: string;
  invalidated_reason: string | null;
  invalidated_at: string | null;
  created_at: string;
}

export interface CreateVersionBundlePayload {
  version: StrategyVersionItem;
  promotion: StrategyPromotionItem;
}

export interface PromotionReviewBundlePayload {
  promotion: StrategyPromotionItem;
  snapshot: PaperDeploymentSnapshotItem | null;
}

export interface DeploymentActivationPayload {
  snapshot: PaperDeploymentSnapshotItem;
  paper_session_id: string;
  paper_session_status: string;
}

export function fetchStrategyVersions(): Promise<BackendCheckResult<StrategyVersionItem[]>> {
  return requestEndpoint<StrategyVersionItem[]>("/api/v1/governance/versions");
}

export function createStrategyVersion(
  body: {
    backtest_run_id: string;
    version_tag?: string;
    walk_forward_experiment_id?: string | null;
    monte_carlo_experiment_id?: string | null;
    bootstrap_experiment_id?: string | null;
    overfitting_experiment_id?: string | null;
    sensitivity_experiment_id?: string | null;
    portfolio_experiment_id?: string | null;
    idempotency_key?: string;
  },
  reviewerToken: string,
): Promise<BackendCheckResult<CreateVersionBundlePayload>> {
  return requestEndpoint<CreateVersionBundlePayload>("/api/v1/governance/versions", {
    method: "POST",
    body,
    headers: { "X-Reviewer-Token": reviewerToken },
  });
}

export function fetchPromotions(): Promise<BackendCheckResult<StrategyPromotionItem[]>> {
  return requestEndpoint<StrategyPromotionItem[]>("/api/v1/governance/promotions");
}

export function fetchValidations(
  strategyVersionId?: string,
): Promise<BackendCheckResult<ValidationRunItem[]>> {
  const qs = strategyVersionId
    ? `?strategy_version_id=${encodeURIComponent(strategyVersionId)}`
    : "";
  return requestEndpoint<ValidationRunItem[]>(`/api/v1/governance/validations${qs}`);
}

export function runIndependentValidation(
  versionId: string,
  body: { portfolio_experiment_id?: string | null; idempotency_key?: string },
  reviewerToken: string,
): Promise<BackendCheckResult<ValidationRunItem>> {
  return requestEndpoint<ValidationRunItem>(
    `/api/v1/governance/versions/${versionId}/validate`,
    {
      method: "POST",
      body,
      headers: { "X-Reviewer-Token": reviewerToken },
    },
  );
}

export function evaluatePromotionEligibility(
  promotionId: string,
  body: {
    policy: {
      max_validation_age_hours: number;
      require_walk_forward: boolean;
      min_oos_windows: number;
      require_valid_dataset: boolean;
      require_verified_calendar: boolean;
      max_drawdown_pct: string | null;
      min_sample_bars: number;
      min_trades_count: number;
    };
  },
  reviewerToken: string,
): Promise<BackendCheckResult<StrategyPromotionItem>> {
  return requestEndpoint<StrategyPromotionItem>(
    `/api/v1/governance/promotions/${promotionId}/evaluate`,
    {
      method: "POST",
      body,
      headers: { "X-Reviewer-Token": reviewerToken },
    },
  );
}

export function revokePromotion(
  promotionId: string,
  body: { reason: string },
  reviewerToken: string,
): Promise<BackendCheckResult<StrategyPromotionItem>> {
  return requestEndpoint<StrategyPromotionItem>(
    `/api/v1/governance/promotions/${promotionId}/revoke`,
    {
      method: "POST",
      body,
      headers: { "X-Reviewer-Token": reviewerToken },
    },
  );
}

export function reviewPromotion(
  promotionId: string,
  body: {
    decision: "APPROVED" | "REJECTED";
    approval_notes: string;
    rejection_reason?: string;
    account_id?: string;
    starting_paper_capital?: string;
    override_warnings: boolean;
  },
  reviewerToken: string,
): Promise<BackendCheckResult<PromotionReviewBundlePayload>> {
  return requestEndpoint<PromotionReviewBundlePayload>(
    `/api/v1/governance/promotions/${promotionId}/review`,
    {
      method: "POST",
      body,
      headers: { "X-Reviewer-Token": reviewerToken },
    },
  );
}

export function archivePromotion(
  promotionId: string,
  body: { reason: string },
  reviewerToken: string,
): Promise<BackendCheckResult<StrategyPromotionItem>> {
  return requestEndpoint<StrategyPromotionItem>(
    `/api/v1/governance/promotions/${promotionId}/archive`,
    { method: "POST", body, headers: { "X-Reviewer-Token": reviewerToken } },
  );
}

export function fetchDeployments(): Promise<BackendCheckResult<PaperDeploymentSnapshotItem[]>> {
  return requestEndpoint<PaperDeploymentSnapshotItem[]>("/api/v1/governance/deployments");
}

export function activateDeployment(
  snapshotId: string,
  body: { reason: string; session_name?: string },
  reviewerToken: string,
): Promise<BackendCheckResult<DeploymentActivationPayload>> {
  return requestEndpoint<DeploymentActivationPayload>(
    `/api/v1/governance/deployments/${snapshotId}/activate`,
    { method: "POST", body, headers: { "X-Reviewer-Token": reviewerToken } },
  );
}

export function pauseDeployment(
  snapshotId: string,
  body: { reason: string },
  reviewerToken: string,
): Promise<BackendCheckResult<PaperDeploymentSnapshotItem>> {
  return requestEndpoint<PaperDeploymentSnapshotItem>(
    `/api/v1/governance/deployments/${snapshotId}/pause`,
    { method: "POST", body, headers: { "X-Reviewer-Token": reviewerToken } },
  );
}

export function resumeDeployment(
  snapshotId: string,
  body: { reason: string },
  reviewerToken: string,
): Promise<BackendCheckResult<PaperDeploymentSnapshotItem>> {
  return requestEndpoint<PaperDeploymentSnapshotItem>(
    `/api/v1/governance/deployments/${snapshotId}/resume`,
    { method: "POST", body, headers: { "X-Reviewer-Token": reviewerToken } },
  );
}

export function fetchDeploymentMonitoring(
  snapshotId: string,
): Promise<BackendCheckResult<DeploymentMonitoringPayload>> {
  return requestEndpoint<DeploymentMonitoringPayload>(
    `/api/v1/governance/deployments/${snapshotId}/monitoring`,
  );
}

export function fetchPromotionAuditEvents(
  promotionId?: string,
): Promise<BackendCheckResult<PromotionAuditEventItem[]>> {
  const qs = promotionId ? `?promotion_id=${encodeURIComponent(promotionId)}` : "";
  return requestEndpoint<PromotionAuditEventItem[]>(`/api/v1/governance/audit-events${qs}`);
}
