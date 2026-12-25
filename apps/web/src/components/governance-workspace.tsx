"use client";

import * as React from "react";
import {
  AlertTriangle,
  CheckCircle2,
  ClipboardCheck,
  GitBranch,
  History,
  Lock,
  Pause,
  Play,
  RefreshCw,
  ShieldCheck,
  XCircle,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { type AccountSnapshotItem, fetchAccounts, fetchRiskPolicy, type RiskPolicyItem } from "@/lib/api";
import {
  activateDeployment,
  archivePromotion,
  createStrategyVersion,
  type DeploymentMonitoringPayload,
  evaluatePromotionEligibility,
  fetchDeploymentMonitoring,
  fetchDeployments,
  fetchPromotionAuditEvents,
  fetchPromotions,
  fetchStrategyVersions,
  fetchValidations,
  type PaperDeploymentSnapshotItem,
  pauseDeployment,
  type PromotionAuditEventItem,
  resumeDeployment,
  reviewPromotion,
  revokePromotion,
  runIndependentValidation,
  type StrategyPromotionItem,
  type StrategyVersionItem,
  type ValidationRunItem,
} from "@/lib/governance-api";
import {
  type BacktestRunItem,
  fetchBacktestRuns,
  fetchResearchExperiments,
  type ResearchExperimentItem,
} from "@/lib/research-api";

function stateBadgeVariant(state: string): "success" | "warning" | "destructive" | "secondary" {
  if (state === "PAPER_ACTIVE" || state === "APPROVED_FOR_PAPER" || state === "ACTIVE" || state === "ELIGIBLE" || state === "PASS") {
    return "success";
  }
  if (state === "ELIGIBLE_FOR_REVIEW" || state === "REVIEW_REQUIRED" || state === "PAPER_PAUSED" || state === "PAUSED" || state === "RESEARCH_VALIDATION_PENDING" || state === "APPROVED_READY") {
    return "warning";
  }
  if (state === "RESEARCH_REJECTED" || state === "PAPER_REJECTED" || state === "BLOCKED") {
    return "destructive";
  }
  return "secondary";
}

export function GovernanceWorkspace() {
  const [loading, setLoading] = React.useState(true);
  const [busyAction, setBusyAction] = React.useState<string | null>(null);
  const [errorBanner, setErrorBanner] = React.useState<string | null>(null);
  const [statusBanner, setStatusBanner] = React.useState<string | null>(null);

  const [backtests, setBacktests] = React.useState<BacktestRunItem[]>([]);
  const [experiments, setExperiments] = React.useState<ResearchExperimentItem[]>([]);
  const [accounts, setAccounts] = React.useState<AccountSnapshotItem[]>([]);
  const [riskPolicy, setRiskPolicy] = React.useState<RiskPolicyItem | null>(null);
  const [versions, setVersions] = React.useState<StrategyVersionItem[]>([]);
  const [validations, setValidations] = React.useState<ValidationRunItem[]>([]);
  const [promotions, setPromotions] = React.useState<StrategyPromotionItem[]>([]);
  const [deployments, setDeployments] = React.useState<PaperDeploymentSnapshotItem[]>([]);
  const [auditEvents, setAuditEvents] = React.useState<PromotionAuditEventItem[]>([]);
  const [monitoringState, setMonitoringState] = React.useState<{
    snapshotId: string;
    data: DeploymentMonitoringPayload;
  } | null>(null);

  // Version capture inputs
  const [selectedBacktestId, setSelectedBacktestId] = React.useState("");
  const [selectedWfId, setSelectedWfId] = React.useState("");
  const [versionTag, setVersionTag] = React.useState("");

  // Selection & Eligibility policy inputs
  const [selectedPromotionId, setSelectedPromotionId] = React.useState("");
  const [selectedSnapshotId, setSelectedSnapshotId] = React.useState("");
  const [refreshTick, setRefreshTick] = React.useState(0);
  const [reqWalkForward, setReqWalkForward] = React.useState(true);
  const [reqVerifiedCal, setReqVerifiedCal] = React.useState(true);
  const [maxDrawdownCap, setMaxDrawdownCap] = React.useState("35");

  // Human review inputs (token held in React memory only; server binds identity & role)
  const [reviewerToken, setReviewerToken] = React.useState("");
  const [targetAccountId, setTargetAccountId] = React.useState("");
  const [startingCapital, setStartingCapital] = React.useState("100000.00");
  const [approvalNotes, setApprovalNotes] = React.useState("Verified research evidence and risk limits.");
  const [rejectionReason, setRejectionReason] = React.useState("");
  const [overrideWarnings, setOverrideWarnings] = React.useState(false);

  const fetchAllData = React.useCallback(async () => {
    const [btRes, expRes, accRes, riskRes, svRes, valRes, prRes, depRes, audRes] = await Promise.all([
      fetchBacktestRuns(),
      fetchResearchExperiments(),
      fetchAccounts(),
      fetchRiskPolicy(),
      fetchStrategyVersions(),
      fetchValidations(),
      fetchPromotions(),
      fetchDeployments(),
      fetchPromotionAuditEvents(),
    ]);
    if (btRes.ok && btRes.payload?.data) {
      setBacktests(btRes.payload.data);
      setSelectedBacktestId((prev) => prev || btRes.payload?.data?.[0]?.id || "");
    }
    if (expRes.ok && expRes.payload?.data) {
      setExperiments(expRes.payload.data);
    }
    if (accRes.ok && accRes.payload?.data) {
      const paperAccs = accRes.payload.data.filter((a) => a.environment === "PAPER");
      setAccounts(paperAccs);
      setTargetAccountId((prev) => prev || paperAccs[0]?.account_id || "");
    }
    if (riskRes.ok && riskRes.payload?.data) {
      setRiskPolicy(riskRes.payload.data);
    }
    if (svRes.ok && svRes.payload?.data) {
      setVersions(svRes.payload.data);
    }
    if (valRes.ok && valRes.payload?.data) {
      setValidations(valRes.payload.data);
    }
    if (prRes.ok && prRes.payload?.data) {
      setPromotions(prRes.payload.data);
      setSelectedPromotionId((prev) => prev || prRes.payload?.data?.[0]?.id || "");
    }
    if (depRes.ok && depRes.payload?.data) {
      setDeployments(depRes.payload.data);
      setSelectedSnapshotId((prev) => prev || depRes.payload?.data?.[0]?.id || "");
    }
    if (audRes.ok && audRes.payload?.data) {
      setAuditEvents(audRes.payload.data);
    }
    const failures = [btRes, expRes, accRes, riskRes, svRes, valRes, prRes, depRes, audRes]
      .filter((r) => !r.ok)
      .map((r) => r.payload?.error?.message ?? r.networkError ?? "Request failed");
    if (failures.length > 0) {
      setErrorBanner(`Partial governance workspace refresh failure: ${failures[0]}`);
    }
    setLoading(false);
  }, []);

  const loadAll = React.useCallback(async () => {
    setLoading(true);
    setErrorBanner(null);
    await fetchAllData();
    setRefreshTick((t) => t + 1);
  }, [fetchAllData]);

  React.useEffect(() => {
    let active = true;
    void Promise.all([
      fetchBacktestRuns(),
      fetchResearchExperiments(),
      fetchAccounts(),
      fetchRiskPolicy(),
      fetchStrategyVersions(),
      fetchValidations(),
      fetchPromotions(),
      fetchDeployments(),
      fetchPromotionAuditEvents(),
    ]).then(([btRes, expRes, accRes, riskRes, svRes, valRes, prRes, depRes, audRes]) => {
      if (!active) return;
      if (btRes.ok && btRes.payload?.data) {
        setBacktests(btRes.payload.data);
        setSelectedBacktestId((prev) => prev || btRes.payload?.data?.[0]?.id || "");
      }
      if (expRes.ok && expRes.payload?.data) setExperiments(expRes.payload.data);
      if (accRes.ok && accRes.payload?.data) {
        const paperAccs = accRes.payload.data.filter((a) => a.environment === "PAPER");
        setAccounts(paperAccs);
        setTargetAccountId((prev) => prev || paperAccs[0]?.account_id || "");
      }
      if (riskRes.ok && riskRes.payload?.data) setRiskPolicy(riskRes.payload.data);
      if (svRes.ok && svRes.payload?.data) setVersions(svRes.payload.data);
      if (valRes.ok && valRes.payload?.data) setValidations(valRes.payload.data);
      if (prRes.ok && prRes.payload?.data) {
        setPromotions(prRes.payload.data);
        setSelectedPromotionId((prev) => prev || prRes.payload?.data?.[0]?.id || "");
      }
      if (depRes.ok && depRes.payload?.data) {
        setDeployments(depRes.payload.data);
        setSelectedSnapshotId((prev) => prev || depRes.payload?.data?.[0]?.id || "");
      }
      if (audRes.ok && audRes.payload?.data) setAuditEvents(audRes.payload.data);
      setLoading(false);
    });
    return () => {
      active = false;
    };
  }, []);

  React.useEffect(() => {
    if (!selectedSnapshotId) {
      return;
    }
    let active = true;
    void fetchDeploymentMonitoring(selectedSnapshotId).then((res) => {
      if (!active) return;
      if (res.ok && res.payload?.data) {
        setMonitoringState({ snapshotId: selectedSnapshotId, data: res.payload.data });
      } else {
        setMonitoringState(null);
        setErrorBanner(
          res.payload?.error?.message ??
            res.networkError ??
            "Failed to load deployment monitoring metrics.",
        );
      }
    });
    return () => {
      active = false;
    };
  }, [selectedSnapshotId, refreshTick]);

  const activeMonitoring =
    selectedSnapshotId && monitoringState?.snapshotId === selectedSnapshotId
      ? monitoringState.data
      : null;

  const activePromo = promotions.find((p) => p.id === selectedPromotionId) ?? null;
  const activeVersion =
    versions.find((v) => v.id === activePromo?.strategy_version_id) ?? null;
  const activeValidation =
    validations.find((vr) => vr.strategy_version_id === activeVersion?.id) ?? null;
  const wfExperiments = experiments.filter(
    (e) => e.experiment_type === "WALK_FORWARD" && e.status === "COMPLETED",
  );

  async function handleRunValidation() {
    if (!activeVersion) return;
    if (!reviewerToken.trim()) {
      setErrorBanner("Reviewer Token (X-Reviewer-Token) is required to run validation.");
      return;
    }
    setBusyAction("validate");
    setErrorBanner(null);
    setStatusBanner(null);
    const res = await runIndependentValidation(activeVersion.id, {}, reviewerToken.trim());
    setBusyAction(null);
    if (!res.ok || !res.payload?.data) {
      setErrorBanner(
        res.payload?.error?.message ?? res.networkError ?? "Independent validation failed.",
      );
      return;
    }
    setStatusBanner(
      `Independent validation ${res.payload.data.validation_status} (${res.payload.data.total_check_count - res.payload.data.failed_check_count}/${res.payload.data.total_check_count} checks passed).`,
    );
    await loadAll();
  }

  async function handleCreateVersion() {
    if (!selectedBacktestId) return;
    if (!reviewerToken.trim()) {
      setErrorBanner("Reviewer Token (X-Reviewer-Token) is required to submit a strategy version.");
      return;
    }
    setBusyAction("create_version");
    setErrorBanner(null);
    setStatusBanner(null);
    const res = await createStrategyVersion(
      {
        backtest_run_id: selectedBacktestId,
        version_tag: versionTag || undefined,
        walk_forward_experiment_id: selectedWfId || null,
      },
      reviewerToken.trim(),
    );
    setBusyAction(null);
    if (!res.ok || !res.payload?.data) {
      setErrorBanner(res.payload?.error?.message ?? res.networkError ?? "Failed to create strategy version.");
      return;
    }
    setSelectedPromotionId(res.payload.data.promotion.id);
    setStatusBanner(
      `Captured immutable version ${res.payload.data.version.version_tag} by ${res.payload.data.version.created_by} in DRAFT state.`,
    );
    await loadAll();
  }

  async function handleEvaluateEligibility() {
    if (!activePromo) return;
    if (!reviewerToken.trim()) {
      setErrorBanner("Reviewer Token (X-Reviewer-Token) is required to evaluate eligibility.");
      return;
    }
    setBusyAction("evaluate");
    setErrorBanner(null);
    setStatusBanner(null);
    const res = await evaluatePromotionEligibility(
      activePromo.id,
      {
        policy: {
          max_validation_age_hours: 168,
          require_walk_forward: reqWalkForward,
          min_oos_windows: 2,
          require_valid_dataset: true,
          require_verified_calendar: reqVerifiedCal,
          max_drawdown_pct: maxDrawdownCap ? maxDrawdownCap : null,
          min_sample_bars: 60,
          min_trades_count: 1,
        },
      },
      reviewerToken.trim(),
    );
    setBusyAction(null);
    if (!res.ok || !res.payload?.data) {
      setErrorBanner(res.payload?.error?.message ?? res.networkError ?? "Eligibility evaluation failed.");
      return;
    }
    setStatusBanner(
      `Eligibility evaluated: ${res.payload.data.eligibility_status} -> ${res.payload.data.current_state}.`,
    );
    await loadAll();
  }

  async function handleRevoke(promoId: string) {
    if (!reviewerToken.trim()) {
      setErrorBanner("Reviewer Token (X-Reviewer-Token) is required to revoke approval.");
      return;
    }
    setBusyAction("revoke");
    setErrorBanner(null);
    setStatusBanner(null);
    const res = await revokePromotion(
      promoId,
      { reason: rejectionReason.trim() || "Approval revoked via governance console" },
      reviewerToken.trim(),
    );
    setBusyAction(null);
    if (!res.ok) {
      setErrorBanner(res.payload?.error?.message ?? res.networkError ?? "Approval revocation failed.");
      return;
    }
    setStatusBanner("Approval revoked; promotion moved to PAPER_REJECTED and snapshots archived.");
    await loadAll();
  }

  async function handleReview(decision: "APPROVED" | "REJECTED") {
    if (!activePromo) return;
    if (!reviewerToken.trim()) {
      setErrorBanner("Reviewer Token (X-Reviewer-Token) is required; server authentication fails closed.");
      return;
    }
    setBusyAction(decision);
    setErrorBanner(null);
    setStatusBanner(null);
    const res = await reviewPromotion(
      activePromo.id,
      {
        decision,
        approval_notes: approvalNotes,
        rejection_reason: decision === "REJECTED" ? rejectionReason || "Rejected on governance review" : undefined,
        account_id: decision === "APPROVED" ? targetAccountId : undefined,
        starting_paper_capital: decision === "APPROVED" ? startingCapital : undefined,
        override_warnings: overrideWarnings,
      },
      reviewerToken.trim(),
    );
    setBusyAction(null);
    if (!res.ok || !res.payload?.data) {
      setErrorBanner(res.payload?.error?.message ?? res.networkError ?? "Human review action failed.");
      return;
    }
    if (res.payload.data.snapshot) {
      setSelectedSnapshotId(res.payload.data.snapshot.id);
    }
    setStatusBanner(
      decision === "APPROVED"
        ? `Authenticated review by ${res.payload.data.promotion.reviewer_id ?? "reviewer"} recorded; immutable deployment snapshot created.`
        : "Promotion rejected by authenticated human reviewer and audited.",
    );
    await loadAll();
  }

  async function handleDeploymentAction(action: "activate" | "pause" | "resume", snapshotId: string) {
    if (!reviewerToken.trim()) {
      setErrorBanner("Reviewer Token (X-Reviewer-Token) is required for deployment control.");
      return;
    }
    setBusyAction(action);
    setErrorBanner(null);
    setStatusBanner(null);
    const res =
      action === "activate"
        ? await activateDeployment(
            snapshotId,
            { reason: "Operator simulated paper activation" },
            reviewerToken.trim(),
          )
        : action === "pause"
          ? await pauseDeployment(
              snapshotId,
              { reason: "Operator paused simulated deployment" },
              reviewerToken.trim(),
            )
          : await resumeDeployment(
              snapshotId,
              { reason: "Operator resumed simulated deployment" },
              reviewerToken.trim(),
            );
    setBusyAction(null);
    if (!res.ok) {
      setErrorBanner(res.payload?.error?.message ?? res.networkError ?? `Deployment ${action} failed.`);
      return;
    }
    setStatusBanner(`Simulated paper deployment ${action} succeeded.`);
    await loadAll();
    const mon = await fetchDeploymentMonitoring(snapshotId);
    if (mon.ok && mon.payload?.data) {
      setMonitoringState({ snapshotId, data: mon.payload.data });
    } else {
      setMonitoringState(null);
    }
  }

  async function handleArchive(promoId: string) {
    if (!reviewerToken.trim()) {
      setErrorBanner("Reviewer Token (X-Reviewer-Token) is required to archive promotions.");
      return;
    }
    setBusyAction("archive");
    setErrorBanner(null);
    const res = await archivePromotion(
      promoId,
      { reason: "Archived via governance console" },
      reviewerToken.trim(),
    );
    setBusyAction(null);
    if (!res.ok) {
      setErrorBanner(res.payload?.error?.message ?? res.networkError ?? "Archive failed.");
      return;
    }
    setStatusBanner("Promotion archived. Reactivation requires fresh validation and human review.");
    await loadAll();
  }

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-amber-500/30 bg-amber-500/10 px-4 py-3 text-xs">
        <div className="flex items-center gap-2">
          <ShieldCheck className="h-4 w-4 text-amber-400" />
          <span className="font-semibold">SIMULATED PAPER TRADING GOVERNANCE ONLY:</span>
          <span>
            Live trading is permanently disabled. Strategies enter simulated paper trading only
            after immutable versioning, eligibility gates, and explicit human approval.
          </span>
        </div>
        <Button size="sm" variant="outline" onClick={() => void loadAll()} disabled={loading}>
          <RefreshCw className="mr-1.5 h-3.5 w-3.5" />
          Refresh
        </Button>
      </div>

      {errorBanner && (
        <div className="flex items-center gap-2 rounded-md border border-destructive/50 bg-destructive/10 px-4 py-2 text-xs text-destructive">
          <XCircle className="h-4 w-4 shrink-0" />
          <span>{errorBanner}</span>
        </div>
      )}
      {statusBanner && (
        <div className="flex items-center gap-2 rounded-md border border-emerald-500/40 bg-emerald-500/10 px-4 py-2 text-xs text-emerald-400">
          <CheckCircle2 className="h-4 w-4 shrink-0" />
          <span>{statusBanner}</span>
        </div>
      )}

      {/* 1. Capture Immutable Strategy Version */}
      <Card>
        <CardHeader>
          <CardTitle className="flex items-center gap-2 text-base">
            <GitBranch className="h-4 w-4" />
            1. Immutable Strategy Versioning
          </CardTitle>
          <CardDescription>
            Freeze strategy code reference, parameters, universe, dataset checksum, and research
            evidence into a tamper-protected version.
          </CardDescription>
        </CardHeader>
        <CardContent className="grid gap-3 md:grid-cols-4">
          <label className="text-xs">
            Backtest Run
            <select
              aria-label="Backtest Run"
              className="mt-1 w-full rounded border bg-background px-2 py-1.5 text-xs"
              value={selectedBacktestId}
              onChange={(e) => setSelectedBacktestId(e.target.value)}
            >
              {backtests.map((b) => (
                <option key={b.id} value={b.id}>
                  {b.strategy_id} · {b.timeframe} · {b.id.slice(0, 8)}
                </option>
              ))}
            </select>
          </label>
          <label className="text-xs">
            Walk-Forward Evidence
            <select
              aria-label="Walk-Forward Evidence"
              className="mt-1 w-full rounded border bg-background px-2 py-1.5 text-xs"
              value={selectedWfId}
              onChange={(e) => setSelectedWfId(e.target.value)}
            >
              <option value="">None linked</option>
              {wfExperiments.map((w) => (
                <option key={w.id} value={w.id}>
                  {w.name} ({w.id.slice(0, 8)})
                </option>
              ))}
            </select>
          </label>
          <label className="text-xs">
            Version Tag
            <input
              aria-label="Version Tag"
              className="mt-1 w-full rounded border bg-background px-2 py-1.5 text-xs"
              placeholder="auto (vN-hash)"
              value={versionTag}
              onChange={(e) => setVersionTag(e.target.value)}
            />
          </label>
          <div className="flex items-end">
            <Button
              size="sm"
              className="w-full"
              disabled={!selectedBacktestId || busyAction !== null}
              onClick={() => void handleCreateVersion()}
            >
              <Lock className="mr-1.5 h-3.5 w-3.5" />
              Freeze Version
            </Button>
          </div>
        </CardContent>
      </Card>

      {/* 2 & 3. Eligibility Gate + Human Review */}
      <div className="grid gap-6 lg:grid-cols-2">
        <Card>
          <CardHeader>
            <CardTitle className="flex items-center gap-2 text-base">
              <ClipboardCheck className="h-4 w-4" />
              2. Eligibility Gate & Version Details
            </CardTitle>
            <CardDescription>
              Select a strategy promotion to inspect immutable specs and run eligibility checks.
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-4 text-xs">
            <div className="flex flex-wrap items-center gap-2">
              <select
                aria-label="Selected Promotion"
                className="flex-1 rounded border bg-background px-2 py-1.5 text-xs"
                value={selectedPromotionId}
                onChange={(e) => setSelectedPromotionId(e.target.value)}
              >
                {promotions.map((p) => {
                  const sv = versions.find((v) => v.id === p.strategy_version_id);
                  return (
                    <option key={p.id} value={p.id}>
                      {sv ? `${sv.strategy_id} ${sv.version_tag}` : p.strategy_version_id.slice(0, 8)} · {p.current_state}
                    </option>
                  );
                })}
              </select>
              {activePromo && (
                <>
                  <Badge variant={stateBadgeVariant(activePromo.current_state)}>
                    {activePromo.current_state}
                  </Badge>
                  <Badge variant={stateBadgeVariant(activePromo.eligibility_status)}>
                    {activePromo.eligibility_status}
                  </Badge>
                  {activePromo.approval_decision === "REVOKED" && (
                    <Badge variant="destructive">REVOKED</Badge>
                  )}
                </>
              )}
            </div>

            {activeVersion && (
              <div className="rounded border bg-muted/30 p-3 space-y-1">
                <div>
                  <span className="font-semibold">Config SHA-256:</span>{" "}
                  <span className="font-mono">{activeVersion.config_hash_sha256.slice(0, 16)}…</span>{" "}
                  · <span className="font-semibold">Calendar:</span> {activeVersion.calendar_code} (
                  {activeVersion.calendar_verification_status})
                </div>
                <div>
                  <span className="font-semibold">Dataset:</span> v{activeVersion.dataset_version}{" "}
                  (<span className="font-mono">{activeVersion.dataset_checksum_sha256.slice(0, 12)}</span>) ·{" "}
                  <span className="font-semibold">Fees:</span> {activeVersion.fee_schedule_code} ·{" "}
                  <span className="font-semibold">Slippage:</span> {activeVersion.slippage_bps} bps
                </div>
              </div>
            )}

            <div className="grid grid-cols-3 gap-2">
              <label className="flex items-center gap-1.5">
                <input
                  type="checkbox"
                  checked={reqWalkForward}
                  onChange={(e) => setReqWalkForward(e.target.checked)}
                />
                Require Walk-Forward
              </label>
              <label className="flex items-center gap-1.5">
                <input
                  type="checkbox"
                  checked={reqVerifiedCal}
                  onChange={(e) => setReqVerifiedCal(e.target.checked)}
                />
                Require Verified Cal
              </label>
              <label className="flex items-center gap-1">
                Max DD%:
                <input
                  aria-label="Max Drawdown %"
                  className="w-14 rounded border bg-background px-1.5 py-0.5 text-xs"
                  value={maxDrawdownCap}
                  onChange={(e) => setMaxDrawdownCap(e.target.value)}
                />
              </label>
            </div>

            <div className="flex flex-wrap items-center gap-2">
              <Button
                size="sm"
                variant="outline"
                disabled={!activeVersion || busyAction !== null}
                onClick={() => void handleRunValidation()}
              >
                Run Independent Validation
              </Button>
              <Button
                size="sm"
                disabled={!activePromo || busyAction !== null}
                onClick={() => void handleEvaluateEligibility()}
              >
                Evaluate Research Eligibility
              </Button>
              {activeValidation && (
                <Badge variant={stateBadgeVariant(activeValidation.validation_status === "PASSED" ? "PASS" : "BLOCKED")}>
                  Val: {activeValidation.validation_status} ({activeValidation.total_check_count - activeValidation.failed_check_count}/{activeValidation.total_check_count})
                </Badge>
              )}
            </div>

            {activePromo?.eligibility_report && (
              <div className="space-y-2 border-t pt-3">
                <div className="flex items-center justify-between">
                  <span className="font-semibold">
                    Gate Result: {activePromo.eligibility_report.overall_status}
                  </span>
                  <span className="text-muted-foreground">
                    Pass {activePromo.eligibility_report.summary.passed_count} / Warn{" "}
                    {activePromo.eligibility_report.summary.review_required_count} / Block{" "}
                    {activePromo.eligibility_report.summary.blocked_count}
                  </span>
                </div>
                <div className="max-h-48 space-y-1 overflow-y-auto pr-1">
                  {activePromo.eligibility_report.checks.map((c) => (
                    <div key={c.code} className="flex items-start justify-between gap-2 rounded border px-2 py-1">
                      <div>
                        <span className="font-medium">{c.code}</span>
                        <p className="text-[11px] text-muted-foreground">{c.summary}</p>
                      </div>
                      <Badge variant={stateBadgeVariant(c.status)}>{c.status}</Badge>
                    </div>
                  ))}
                </div>
              </div>
            )}
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <CardTitle className="flex items-center gap-2 text-base">
              <ShieldCheck className="h-4 w-4" />
              3. Human Risk Review & Approval
            </CardTitle>
            <CardDescription>
              Explicit human sign-off creates an immutable simulated PaperDeploymentSnapshot.
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-3 text-xs">
            {riskPolicy && (
              <div className="rounded border bg-muted/30 p-2.5 text-[11px]">
                Active Paper Risk Policy: max order {riskPolicy.max_order_notional} · max position{" "}
                {riskPolicy.max_position_pct} · max daily loss {riskPolicy.max_daily_loss} · market
                hours {String(riskPolicy.enforce_market_hours)} · kill switch{" "}
                {String(Boolean(riskPolicy.kill_switch_enabled))} · shorting{" "}
                {String(riskPolicy.allow_short_selling)}
              </div>
            )}
            <div className="grid gap-2 sm:grid-cols-2">
              <label className="sm:col-span-2">
                Reviewer Token (X-Reviewer-Token, in-memory only; server assigns identity &amp; role)
                <input
                  type="password"
                  aria-label="Reviewer Token"
                  placeholder="Required server-configured token"
                  className="mt-1 w-full rounded border bg-background px-2 py-1.5"
                  value={reviewerToken}
                  onChange={(e) => setReviewerToken(e.target.value)}
                />
              </label>
              <label>
                Target PAPER Account
                <select
                  aria-label="Target PAPER Account"
                  className="mt-1 w-full rounded border bg-background px-2 py-1.5"
                  value={targetAccountId}
                  onChange={(e) => setTargetAccountId(e.target.value)}
                >
                  {accounts.map((a) => (
                    <option key={a.account_id} value={a.account_id}>
                      {a.name} ({a.base_currency} {a.cash_balance})
                    </option>
                  ))}
                </select>
              </label>
              <label>
                Starting Paper Capital (1x Cash)
                <input
                  aria-label="Starting Paper Capital"
                  className="mt-1 w-full rounded border bg-background px-2 py-1.5"
                  value={startingCapital}
                  onChange={(e) => setStartingCapital(e.target.value)}
                />
              </label>
            </div>
            <label className="flex items-center gap-2 pt-1">
              <input
                type="checkbox"
                checked={overrideWarnings}
                onChange={(e) => setOverrideWarnings(e.target.checked)}
              />
              Acknowledge REVIEW_REQUIRED warnings
            </label>
            <label className="block">
              Approval Notes / Rejection Reason
              <input
                aria-label="Approval Notes"
                className="mt-1 w-full rounded border bg-background px-2 py-1.5"
                value={approvalNotes}
                onChange={(e) => {
                  setApprovalNotes(e.target.value);
                  setRejectionReason(e.target.value);
                }}
              />
            </label>
            <div className="flex flex-wrap gap-2 pt-1">
              <Button
                size="sm"
                disabled={!activePromo || activePromo.current_state !== "ELIGIBLE_FOR_REVIEW" || busyAction !== null}
                onClick={() => void handleReview("APPROVED")}
              >
                Approve for Simulated Paper
              </Button>
              <Button
                size="sm"
                variant="outline"
                className="border-destructive/50 text-destructive hover:bg-destructive/10"
                disabled={
                  !activePromo ||
                  activePromo.current_state !== "ELIGIBLE_FOR_REVIEW" ||
                  busyAction !== null
                }
                onClick={() => void handleReview("REJECTED")}
              >
                Reject Promotion
              </Button>
              {activePromo &&
                (activePromo.current_state === "APPROVED_FOR_PAPER" ||
                  activePromo.current_state === "PAPER_PAUSED") && (
                  <Button
                    size="sm"
                    variant="outline"
                    className="border-destructive/50 text-destructive hover:bg-destructive/10"
                    disabled={busyAction !== null}
                    onClick={() => void handleRevoke(activePromo.id)}
                  >
                    Revoke Approval
                  </Button>
                )}
              {activePromo && activePromo.current_state !== "PAPER_ARCHIVED" && (
                <Button
                  size="sm"
                  variant="outline"
                  disabled={busyAction !== null}
                  onClick={() => void handleArchive(activePromo.id)}
                >
                  Archive
                </Button>
              )}
            </div>
          </CardContent>
        </Card>
      </div>

      {/* 4. Paper Deployment Snapshots & Separated Performance Monitoring */}
      <Card>
        <CardHeader>
          <CardTitle className="flex items-center gap-2 text-base">
            <AlertTriangle className="h-4 w-4" />
            4. Simulated Paper Deployment Lifecycle & Separated Performance Monitoring
          </CardTitle>
          <CardDescription>
            Backtest, Out-of-Sample, and Live-Data Paper results are always displayed separately.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-4 text-xs">
          <div className="flex flex-wrap items-center gap-2">
            <select
              aria-label="Selected Deployment"
              className="flex-1 rounded border bg-background px-2 py-1.5 text-xs"
              value={selectedSnapshotId}
              onChange={(e) => setSelectedSnapshotId(e.target.value)}
            >
              {deployments.map((d) => (
                <option key={d.id} value={d.id}>
                  Snapshot v{d.snapshot_version} ({d.id.slice(0, 8)}) · {d.deployment_status} ·
                  Capital {d.starting_paper_capital}
                </option>
              ))}
            </select>
            {selectedSnapshotId && (
              <>
                <Button
                  size="sm"
                  disabled={busyAction !== null}
                  onClick={() => void handleDeploymentAction("activate", selectedSnapshotId)}
                >
                  <Play className="mr-1 h-3.5 w-3.5" />
                  Activate Simulated Paper
                </Button>
                <Button
                  size="sm"
                  variant="outline"
                  disabled={busyAction !== null}
                  onClick={() => void handleDeploymentAction("pause", selectedSnapshotId)}
                >
                  <Pause className="mr-1 h-3.5 w-3.5" />
                  Pause
                </Button>
                <Button
                  size="sm"
                  variant="outline"
                  disabled={busyAction !== null}
                  onClick={() => void handleDeploymentAction("resume", selectedSnapshotId)}
                >
                  Resume
                </Button>
              </>
            )}
          </div>

          {activeMonitoring && (
            <div className="grid gap-3 md:grid-cols-4">
              <div className="rounded border p-3 space-y-1">
                <div className="font-semibold text-muted-foreground">Historical Backtest (Research)</div>
                <div>Return: {String(activeMonitoring.backtest_performance.total_return_pct ?? "Unavailable")}%</div>
                <div>Sharpe: {String(activeMonitoring.backtest_performance.sharpe_ratio ?? "Unavailable")}</div>
                <div>Max DD: {String(activeMonitoring.backtest_performance.max_drawdown_pct ?? "Unavailable")}%</div>
              </div>
              <div className="rounded border p-3 space-y-1">
                <div className="font-semibold text-muted-foreground">Walk-Forward OOS (Research)</div>
                <div>OOS Return: {String(activeMonitoring.out_of_sample_performance.oos_compounded_return_pct)}%</div>
                <div>OOS Sharpe: {String(activeMonitoring.out_of_sample_performance.mean_oos_sharpe)}</div>
                <div>Windows: {activeMonitoring.out_of_sample_performance.windows_count}</div>
              </div>
              <div className="rounded border border-emerald-500/30 bg-emerald-500/5 p-3 space-y-1">
                <div className="font-semibold">Simulated Paper Performance</div>
                <div>
                  Equity: {activeMonitoring.paper_performance.base_currency}{" "}
                  {activeMonitoring.paper_performance.current_paper_equity} (Start{" "}
                  {activeMonitoring.paper_performance.starting_paper_capital})
                </div>
                <div>
                  Realized: {activeMonitoring.paper_performance.realized_pnl} · Unrealized:{" "}
                  {activeMonitoring.paper_performance.unrealized_pnl}
                </div>
                <div>
                  DD: {activeMonitoring.paper_performance.drawdown_pct}% · Exposure:{" "}
                  {activeMonitoring.paper_performance.gross_exposure_pct}% · Orders:{" "}
                  {activeMonitoring.paper_performance.orders_count} / Fills:{" "}
                  {activeMonitoring.paper_performance.fills_count}
                </div>
              </div>
              <div className="rounded border p-3 space-y-1">
                <div className="font-semibold text-muted-foreground">Operational Health</div>
                <div>Reconciliation: {activeMonitoring.operational_health.reconciliation_status}</div>
                <div>Dataset: {activeMonitoring.operational_health.data_quality_status}</div>
                <div>Calendar: {activeMonitoring.operational_health.calendar_verification_status}</div>
                <div>
                  Risk Breaches: {activeMonitoring.operational_health.risk_breaches_count} · Last Bar:{" "}
                  {activeMonitoring.paper_performance.last_processed_bar_ts ?? "None"}
                </div>
              </div>
            </div>
          )}
        </CardContent>
      </Card>

      {/* 5. Immutable Promotion Audit Trail */}
      <Card>
        <CardHeader>
          <CardTitle className="flex items-center gap-2 text-base">
            <History className="h-4 w-4" />
            5. Immutable Governance Audit Timeline
          </CardTitle>
        </CardHeader>
        <CardContent className="space-y-1.5 text-xs max-h-60 overflow-y-auto">
          {auditEvents.map((ev) => (
            <div key={ev.id} className="flex flex-wrap items-center justify-between gap-2 rounded border px-3 py-1.5">
              <div>
                <span className="font-semibold">{ev.action}</span> ·{" "}
                <span className="font-mono">
                  {ev.from_state ?? "NONE"} -&gt; {ev.to_state}
                </span>{" "}
                · actor <span className="font-medium">{ev.actor}</span>
                <p className="text-[11px] text-muted-foreground">{ev.reason}</p>
              </div>
              <span className="text-[11px] text-muted-foreground">{ev.occurred_at}</span>
            </div>
          ))}
        </CardContent>
      </Card>
    </div>
  );
}
