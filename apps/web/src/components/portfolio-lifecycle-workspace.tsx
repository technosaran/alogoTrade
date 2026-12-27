"use client";

import * as React from "react";
import {
  Activity,
  AlertTriangle,
  CheckCircle2,
  ClipboardCheck,
  GitBranch,
  History,
  Lock,
  Pause,
  Play,
  RefreshCw,
  Scale,
  ShieldAlert,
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
import { type AccountSnapshotItem, fetchAccounts } from "@/lib/api";
import {
  fetchConstructionRuns,
  type PortfolioConstructionRunResult,
} from "@/lib/portfolio-construction-api";
import {
  acknowledgeHealthBreach,
  actOnRebalanceProposal,
  createAllocationDraft,
  createRebalanceProposal,
  evaluatePortfolioHealth,
  type ExposureOverviewPayload,
  fetchAllocationVersions,
  fetchExposureOverview,
  fetchHealthChecks,
  fetchLifecycleAuditEvents,
  fetchPortfolioAttribution,
  fetchRebalanceProposals,
  type LifecycleAuditEventItem,
  type LifecycleReconciliationPayload,
  type PortfolioAllocationVersionItem,
  type PortfolioAttributionPayload,
  type PortfolioHealthCheckItem,
  type RebalanceProposalItem,
  runLifecycleReconciliation,
  transitionAllocationVersion,
} from "@/lib/portfolio-lifecycle-api";
import {
  fetchStrategyEvaluations,
  type StrategyEvaluationReportItem,
} from "@/lib/research-api";

function stateBadge(
  status: string,
): "success" | "warning" | "destructive" | "secondary" {
  if (
    status === "ACTIVE_PAPER" ||
    status === "APPROVED" ||
    status === "HEALTHY" ||
    status === "EXECUTED" ||
    status === "BALANCED"
  ) {
    return "success";
  }
  if (
    status === "UNDER_REVIEW" ||
    status === "PAUSED" ||
    status === "WARNING" ||
    status === "PROPOSED" ||
    status === "PARTIALLY_EXECUTED"
  ) {
    return "warning";
  }
  if (
    status === "REJECTED" ||
    status === "CRITICAL_BREACH" ||
    status === "FAILED" ||
    status === "DISCREPANCIES_FOUND"
  ) {
    return "destructive";
  }
  return "secondary";
}

function fmt(val: string | null | undefined, suffix = ""): string {
  if (val === null || val === undefined || val === "") return "Unavailable";
  return `${val}${suffix}`;
}

function resError(res: {
  networkError: string | null;
  payload: { error?: { message: string } | null } | null;
}): string {
  return res.networkError ?? res.payload?.error?.message ?? "Request failed.";
}

export function PortfolioLifecycleWorkspace() {
  const [loading, setLoading] = React.useState(true);
  const [busy, setBusy] = React.useState<string | null>(null);
  const [errorBanner, setErrorBanner] = React.useState<string | null>(null);
  const [noticeBanner, setNoticeBanner] = React.useState<string | null>(null);

  const [accounts, setAccounts] = React.useState<AccountSnapshotItem[]>([]);
  const [selectedAccountId, setSelectedAccountId] = React.useState<string>("");
  const [evaluations, setEvaluations] = React.useState<StrategyEvaluationReportItem[]>([]);
  const [constructionRuns, setConstructionRuns] = React.useState<
    Array<{
      id: string;
      run_name: string;
      optimization_method: string;
      solver_status: string;
      created_at: string;
      result: PortfolioConstructionRunResult;
    }>
  >([]);

  const [versions, setVersions] = React.useState<PortfolioAllocationVersionItem[]>([]);
  const [exposure, setExposure] = React.useState<ExposureOverviewPayload | null>(null);
  const [proposals, setProposals] = React.useState<RebalanceProposalItem[]>([]);
  const [healthChecks, setHealthChecks] = React.useState<PortfolioHealthCheckItem[]>([]);
  const [attribution, setAttribution] = React.useState<PortfolioAttributionPayload | null>(null);
  const [auditEvents, setAuditEvents] = React.useState<LifecycleAuditEventItem[]>([]);
  const [reconResult, setReconResult] = React.useState<LifecycleReconciliationPayload | null>(null);

  // Form states
  const [reviewerToken, setReviewerToken] = React.useState("");
  const [actionReason, setActionReason] = React.useState(
    "Operator reviewed research evidence and risk limits",
  );
  const [draftLabel, setDraftLabel] = React.useState("Paper Portfolio v1");
  const [selectedEvalId, setSelectedEvalId] = React.useState("");
  const [selectedConstrId, setSelectedConstrId] = React.useState("");
  const [cashReservePct, setCashReservePct] = React.useState("0.05");
  const [proposalName, setProposalName] = React.useState("Paper Rebalance Cycle");
  const [selectedVersionForProp, setSelectedVersionForProp] = React.useState("");

  const loadAccountData = React.useCallback(async (acctId: string) => {
    const [verRes, expRes, propRes, hcRes, attrRes, audRes, crRes] = await Promise.all([
      fetchAllocationVersions(acctId),
      fetchExposureOverview(acctId),
      fetchRebalanceProposals(acctId),
      fetchHealthChecks(acctId),
      fetchPortfolioAttribution(acctId),
      fetchLifecycleAuditEvents(acctId),
      fetchConstructionRuns(acctId),
    ]);
    if (verRes.ok && verRes.payload?.data) {
      const vers = verRes.payload.data;
      setVersions(vers);
      const pref =
        vers.find((v) => v.lifecycle_status === "ACTIVE_PAPER") ??
        vers.find((v) => v.lifecycle_status === "APPROVED") ??
        vers[0];
      if (pref) setSelectedVersionForProp(pref.id);
    }
    if (expRes.ok && expRes.payload?.data) setExposure(expRes.payload.data);
    if (propRes.ok && propRes.payload?.data) setProposals(propRes.payload.data);
    if (hcRes.ok && hcRes.payload?.data) setHealthChecks(hcRes.payload.data);
    if (attrRes.ok && attrRes.payload?.data) setAttribution(attrRes.payload.data);
    if (audRes.ok && audRes.payload?.data) setAuditEvents(audRes.payload.data);
    if (crRes.ok && crRes.payload?.data) {
      const runs = crRes.payload.data;
      setConstructionRuns(runs);
      if (runs[0]) setSelectedConstrId((prev) => prev || runs[0].id);
    }
  }, []);

  React.useEffect(() => {
    let active = true;
    async function init() {
      const [acctRes, evRes] = await Promise.all([
        fetchAccounts(),
        fetchStrategyEvaluations(),
      ]);
      if (!active) return;
      if (acctRes.ok && acctRes.payload?.data) {
        const accts = acctRes.payload.data;
        setAccounts(accts);
        const firstId = accts[0]?.account_id ?? "";
        if (firstId) {
          setSelectedAccountId(firstId);
          await loadAccountData(firstId);
        }
      } else {
        setErrorBanner(resError(acctRes));
      }
      if (evRes.ok && evRes.payload?.data) {
        const evs = evRes.payload.data;
        setEvaluations(evs);
        if (evs[0]) setSelectedEvalId((prev) => prev || evs[0].id);
      }
      if (active) setLoading(false);
    }
    void init();
    return () => {
      active = false;
    };
  }, [loadAccountData]);

  async function handleCreateDraft(e: React.FormEvent) {
    e.preventDefault();
    if (!selectedAccountId || !selectedConstrId) {
      setErrorBanner("Select a portfolio account and converged Phase 10 construction run.");
      return;
    }
    setBusy("draft");
    setErrorBanner(null);
    setNoticeBanner(null);
    const res = await createAllocationDraft(
      selectedAccountId,
      {
        version_label: draftLabel,
        strategy_evaluation_id: selectedEvalId || null,
        construction_run_id: selectedConstrId,
        cash_reserve_pct: cashReservePct,
        reason: actionReason,
      },
      reviewerToken,
    );
    setBusy(null);
    if (!res.ok || !res.payload?.data) {
      setErrorBanner(resError(res));
      return;
    }
    setNoticeBanner(
      `Created DRAFT allocation v${res.payload.data.version_number} (${res.payload.data.version_label}). Explicit approval is required before activation.`,
    );
    await loadAccountData(selectedAccountId);
  }

  async function handleTransition(
    versionId: string,
    action: "submit-review" | "approve" | "reject" | "activate" | "pause" | "retire",
  ) {
    if (!actionReason.trim()) {
      setErrorBanner("An explicit audit reason is required for lifecycle transitions.");
      return;
    }
    setBusy(`${action}-${versionId}`);
    setErrorBanner(null);
    setNoticeBanner(null);
    const res = await transitionAllocationVersion(
      versionId,
      action,
      { reason: actionReason },
      reviewerToken,
    );
    setBusy(null);
    if (!res.ok || !res.payload?.data) {
      setErrorBanner(resError(res));
      return;
    }
    setNoticeBanner(
      `Allocation v${res.payload.data.version_number} transitioned to ${res.payload.data.lifecycle_status}.`,
    );
    if (selectedAccountId) await loadAccountData(selectedAccountId);
  }

  async function handleCreateProposal(e: React.FormEvent) {
    e.preventDefault();
    if (!selectedAccountId || !selectedVersionForProp) {
      setErrorBanner("Select an APPROVED or ACTIVE_PAPER allocation version.");
      return;
    }
    setBusy("create-prop");
    setErrorBanner(null);
    setNoticeBanner(null);
    const res = await createRebalanceProposal(
      selectedAccountId,
      {
        allocation_version_id: selectedVersionForProp,
        proposal_name: proposalName,
      },
      reviewerToken,
    );
    setBusy(null);
    if (!res.ok || !res.payload?.data) {
      setErrorBanner(resError(res));
      return;
    }
    setNoticeBanner(
      `Proposal '${res.payload.data.proposal_name}' previewed (${res.payload.data.proposed_orders.length} proposed orders, 0 submitted).`,
    );
    await loadAccountData(selectedAccountId);
  }

  async function handleProposalAction(
    proposalId: string,
    action: "approve" | "reject" | "execute",
  ) {
    setBusy(`${action}-${proposalId}`);
    setErrorBanner(null);
    setNoticeBanner(null);
    const body =
      action === "execute"
        ? { simulate_fill: true, reference_timeframe: "1d" }
        : { reason: actionReason };
    const res = await actOnRebalanceProposal(proposalId, action, body, reviewerToken);
    setBusy(null);
    if (!res.ok || !res.payload?.data) {
      setErrorBanner(resError(res));
      return;
    }
    setNoticeBanner(
      `Proposal '${res.payload.data.proposal_name}' is now ${res.payload.data.status}.`,
    );
    if (selectedAccountId) await loadAccountData(selectedAccountId);
  }

  async function handleEvaluateHealth() {
    if (!selectedAccountId) return;
    setBusy("eval-health");
    setErrorBanner(null);
    const res = await evaluatePortfolioHealth(selectedAccountId, {});
    setBusy(null);
    if (!res.ok || !res.payload?.data) {
      setErrorBanner(resError(res));
      return;
    }
    setNoticeBanner(`Health evaluation completed: ${res.payload.data.overall_status}.`);
    await loadAccountData(selectedAccountId);
  }

  async function handleAcknowledgeHealth(hcId: string) {
    if (!selectedAccountId) return;
    setBusy(`ack-${hcId}`);
    setErrorBanner(null);
    const res = await acknowledgeHealthBreach(
      selectedAccountId,
      hcId,
      actionReason,
      reviewerToken,
    );
    setBusy(null);
    if (!res.ok) {
      setErrorBanner(resError(res));
      return;
    }
    setNoticeBanner("Non-ledger health breach acknowledged in audit log.");
    await loadAccountData(selectedAccountId);
  }

  async function handleReconcile() {
    if (!selectedAccountId) return;
    setBusy("recon");
    setErrorBanner(null);
    const res = await runLifecycleReconciliation(selectedAccountId, reviewerToken);
    setBusy(null);
    if (!res.ok || !res.payload?.data) {
      setErrorBanner(resError(res));
      return;
    }
    setReconResult(res.payload.data);
    setNoticeBanner(
      `Reconciliation status: ${res.payload.data.status} (${res.payload.data.links_verified} OMS links verified).`,
    );
    await loadAccountData(selectedAccountId);
  }

  if (loading && accounts.length === 0) {
    return (
      <div className="p-8 text-sm text-muted-foreground">
        Loading paper portfolio lifecycle workspace...
      </div>
    );
  }

  const latestHealth = healthChecks[0] ?? null;

  return (
    <div className="space-y-6">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
        <div>
          <h2 className="text-2xl font-bold tracking-tight">
            Paper Portfolio Lifecycle &amp; Orchestration
          </h2>
          <p className="text-sm text-muted-foreground">
            Controlled research-to-paper promotion, target allocation governance, OMS rebalance
            proposals, health monitoring &amp; ledger attribution.
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <select
            aria-label="Lifecycle Account"
            value={selectedAccountId}
            onChange={(e) => {
              setSelectedAccountId(e.target.value);
              void loadAccountData(e.target.value);
            }}
            className="h-9 rounded-md border border-input bg-background px-3 text-xs"
          >
            {accounts.map((a) => (
              <option key={a.account_id} value={a.account_id}>
                {a.name} ({a.base_currency})
              </option>
            ))}
          </select>
          <Button
            size="sm"
            variant="outline"
            onClick={() => selectedAccountId && void loadAccountData(selectedAccountId)}
          >
            <RefreshCw className="mr-1.5 h-3.5 w-3.5" /> Refresh
          </Button>
          <Button
            size="sm"
            variant="outline"
            onClick={() => void handleReconcile()}
            disabled={busy !== null || !selectedAccountId}
          >
            <Scale className="mr-1.5 h-3.5 w-3.5" /> Reconcile OMS &amp; Ledger
          </Button>
        </div>
      </div>

      {errorBanner ? (
        <div className="rounded-md border border-destructive/40 bg-destructive/10 px-4 py-3 text-xs text-destructive">
          <AlertTriangle className="mr-1.5 inline h-4 w-4" />
          {errorBanner}
        </div>
      ) : null}
      {noticeBanner ? (
        <div className="rounded-md border border-emerald-500/40 bg-emerald-500/10 px-4 py-2.5 text-xs text-emerald-700 dark:text-emerald-300">
          <CheckCircle2 className="mr-1.5 inline h-4 w-4" />
          {noticeBanner}
        </div>
      ) : null}

      {/* Operator Controls & Research-to-Paper Draft Creation */}
      <Card>
        <CardHeader>
          <CardTitle className="flex items-center gap-2 text-base">
            <GitBranch className="h-4 w-4" /> Research-to-Paper Promotion &amp; Operator Credentials
          </CardTitle>
          <CardDescription>
            Paper-only (LIVE_TRADING_ENABLED=false) · Explicit human approval &amp; token required
            for all transitions · Never auto-promotes or auto-rebalances
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-4 text-xs">
          <div className="grid gap-3 sm:grid-cols-2">
            <label className="space-y-1">
              <span>Operator Reviewer Token (X-Reviewer-Token)</span>
              <input
                type="password"
                value={reviewerToken}
                onChange={(e) => setReviewerToken(e.target.value)}
                placeholder="Enter reviewer credential"
                className="h-8 w-full rounded border border-input bg-background px-2 font-mono"
              />
            </label>
            <label className="space-y-1">
              <span>Audit Reason / Review Notes</span>
              <input
                value={actionReason}
                onChange={(e) => setActionReason(e.target.value)}
                className="h-8 w-full rounded border border-input bg-background px-2"
              />
            </label>
          </div>

          <form
            onSubmit={handleCreateDraft}
            className="grid gap-3 border-t border-border pt-3 sm:grid-cols-5"
          >
            <label className="space-y-1">
              <span>Allocation Label</span>
              <input
                value={draftLabel}
                onChange={(e) => setDraftLabel(e.target.value)}
                className="h-8 w-full rounded border border-input bg-background px-2"
              />
            </label>
            <label className="space-y-1">
              <span>Phase 7 Evaluation</span>
              <select
                aria-label="Phase 7 Evaluation"
                value={selectedEvalId}
                onChange={(e) => setSelectedEvalId(e.target.value)}
                className="h-8 w-full rounded border border-input bg-background px-2"
              >
                <option value="">None / Direct Construction</option>
                {evaluations.map((ev) => (
                  <option key={ev.id} value={ev.id}>
                    {ev.strategy_id} ({ev.robustness_classification})
                  </option>
                ))}
              </select>
            </label>
            <label className="space-y-1">
              <span>Phase 10 Construction Run</span>
              <select
                aria-label="Phase 10 Construction Run"
                value={selectedConstrId}
                onChange={(e) => setSelectedConstrId(e.target.value)}
                className="h-8 w-full rounded border border-input bg-background px-2"
              >
                {constructionRuns.length === 0 ? (
                  <option value="">No construction runs</option>
                ) : null}
                {constructionRuns.map((cr) => (
                  <option key={cr.id} value={cr.id}>
                    {cr.run_name} ({cr.optimization_method})
                  </option>
                ))}
              </select>
            </label>
            <label className="space-y-1">
              <span>Cash Reserve (0..0.99)</span>
              <input
                value={cashReservePct}
                onChange={(e) => setCashReservePct(e.target.value)}
                className="h-8 w-full rounded border border-input bg-background px-2 font-mono"
              />
            </label>
            <div className="flex items-end">
              <Button type="submit" size="sm" disabled={busy !== null || !selectedConstrId}>
                Create Allocation Draft
              </Button>
            </div>
          </form>
        </CardContent>
      </Card>

      {/* Exposure, Risk & Strategy Allocation Versions */}
      <div className="grid gap-4 lg:grid-cols-2">
        <Card>
          <CardHeader>
            <CardTitle className="flex items-center gap-2 text-base">
              <Lock className="h-4 w-4" /> Strategy Allocation Versions ({versions.length})
            </CardTitle>
            <CardDescription>
              Versioned, immutable once approved, at most one ACTIVE_PAPER per account
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-2 text-xs">
            {versions.length === 0 ? (
              <p className="text-muted-foreground">No paper allocation versions created yet.</p>
            ) : (
              versions.map((v) => (
                <div key={v.id} className="space-y-2 rounded border border-border p-3">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div>
                      <span className="font-semibold">
                        v{v.version_number} · {v.version_label}
                      </span>{" "}
                      {v.is_locked ? <Lock className="inline h-3 w-3 text-muted-foreground" /> : null}
                      <div className="text-[11px] text-muted-foreground">
                        Gross {v.target_gross_exposure_pct} · Cash Reserve {v.cash_reserve_pct} ·{" "}
                        {v.target_allocations.length} allocations
                      </div>
                    </div>
                    <Badge variant={stateBadge(v.lifecycle_status)}>{v.lifecycle_status}</Badge>
                  </div>
                  <div className="flex flex-wrap gap-1.5">
                    {v.lifecycle_status === "DRAFT" ? (
                      <Button
                        size="sm"
                        variant="outline"
                        onClick={() => void handleTransition(v.id, "submit-review")}
                        disabled={busy !== null}
                      >
                        Submit for Review
                      </Button>
                    ) : null}
                    {v.lifecycle_status === "UNDER_REVIEW" ? (
                      <>
                        <Button
                          size="sm"
                          onClick={() => void handleTransition(v.id, "approve")}
                          disabled={busy !== null}
                        >
                          <CheckCircle2 className="mr-1 h-3 w-3" /> Approve
                        </Button>
                        <Button
                          size="sm"
                          variant="outline"
                          className="border-destructive/50 text-destructive hover:bg-destructive/10"
                          onClick={() => void handleTransition(v.id, "reject")}
                          disabled={busy !== null}
                        >
                          <XCircle className="mr-1 h-3 w-3" /> Reject
                        </Button>
                      </>
                    ) : null}
                    {v.lifecycle_status === "APPROVED" || v.lifecycle_status === "PAUSED" ? (
                      <Button
                        size="sm"
                        onClick={() => void handleTransition(v.id, "activate")}
                        disabled={busy !== null}
                      >
                        <Play className="mr-1 h-3 w-3" /> Activate Paper
                      </Button>
                    ) : null}
                    {v.lifecycle_status === "ACTIVE_PAPER" ? (
                      <Button
                        size="sm"
                        variant="outline"
                        onClick={() => void handleTransition(v.id, "pause")}
                        disabled={busy !== null}
                      >
                        <Pause className="mr-1 h-3 w-3" /> Pause
                      </Button>
                    ) : null}
                    {v.lifecycle_status === "APPROVED" ||
                    v.lifecycle_status === "ACTIVE_PAPER" ||
                    v.lifecycle_status === "PAUSED" ? (
                      <Button
                        size="sm"
                        variant="outline"
                        onClick={() => void handleTransition(v.id, "retire")}
                        disabled={busy !== null}
                      >
                        Retire
                      </Button>
                    ) : null}
                  </div>
                </div>
              ))
            )}
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <CardTitle className="flex items-center gap-2 text-base">
              <Scale className="h-4 w-4" /> Target vs Actual Paper Exposure
            </CardTitle>
            <CardDescription>
              Sourced exclusively from the double-entry portfolio ledger (max 1x gross, cash-settled)
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-3 text-xs">
            {exposure ? (
              <>
                <div className="grid grid-cols-2 gap-2 sm:grid-cols-3">
                  <div>
                    <div className="text-muted-foreground">Total Equity</div>
                    <div className="font-mono font-semibold">{fmt(exposure.total_equity)}</div>
                  </div>
                  <div>
                    <div className="text-muted-foreground">Available Cash</div>
                    <div className="font-mono font-semibold">{exposure.available_cash}</div>
                  </div>
                  <div>
                    <div className="text-muted-foreground">Gross Exposure</div>
                    <div className="font-mono font-semibold">
                      {fmt(exposure.gross_exposure_pct, "%")}
                    </div>
                  </div>
                  <div>
                    <div className="text-muted-foreground">Max Abs Drift</div>
                    <div className="font-mono font-semibold">
                      {fmt(exposure.max_abs_drift_pct, "%")}
                    </div>
                  </div>
                  <div>
                    <div className="text-muted-foreground">HHI Concentration</div>
                    <div className="font-mono font-semibold">{fmt(exposure.hhi_concentration)}</div>
                  </div>
                  <div>
                    <div className="text-muted-foreground">Ledger Balanced</div>
                    <div className="font-mono font-semibold">
                      {exposure.ledger_trial_balanced ? "YES" : "NO"}
                    </div>
                  </div>
                </div>
                {exposure.instrument_exposures.length > 0 ? (
                  <div className="overflow-x-auto">
                    <table className="w-full text-left font-mono text-[11px]">
                      <thead className="border-b border-border text-muted-foreground">
                        <tr>
                          <th className="py-1 pr-2">Instrument</th>
                          <th className="py-1 pr-2">Actual %</th>
                          <th className="py-1 pr-2">Target %</th>
                          <th className="py-1">Drift %</th>
                        </tr>
                      </thead>
                      <tbody>
                        {exposure.instrument_exposures.map((r) => (
                          <tr key={r.instrument_id} className="border-b border-border/40">
                            <td className="py-1 pr-2">{r.symbol}</td>
                            <td className="py-1 pr-2">{fmt(r.current_weight_pct, "%")}</td>
                            <td className="py-1 pr-2">{r.target_weight_pct}%</td>
                            <td className="py-1">{fmt(r.drift_pct, "%")}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                ) : null}
              </>
            ) : (
              <p className="text-muted-foreground">No exposure snapshot available.</p>
            )}
          </CardContent>
        </Card>
      </div>

      {/* Controlled Rebalance Proposal -> Approval -> OMS Execution */}
      <Card>
        <CardHeader>
          <CardTitle className="flex items-center gap-2 text-base">
            <ClipboardCheck className="h-4 w-4" /> Rebalance Proposal &amp; Controlled OMS Execution
          </CardTitle>
          <CardDescription>
            Propose -&gt; Human Approval -&gt; Paper OMS Execution (idempotent, sells before buys,
            never bypasses risk checks)
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-4 text-xs">
          <form onSubmit={handleCreateProposal} className="grid gap-3 sm:grid-cols-3">
            <label className="space-y-1">
              <span>Proposal Name</span>
              <input
                value={proposalName}
                onChange={(e) => setProposalName(e.target.value)}
                className="h-8 w-full rounded border border-input bg-background px-2"
              />
            </label>
            <label className="space-y-1">
              <span>Approved / Active Allocation Version</span>
              <select
                aria-label="Allocation Version for Proposal"
                value={selectedVersionForProp}
                onChange={(e) => setSelectedVersionForProp(e.target.value)}
                className="h-8 w-full rounded border border-input bg-background px-2"
              >
                {versions.length === 0 ? <option value="">None</option> : null}
                {versions.map((v) => (
                  <option key={v.id} value={v.id}>
                    v{v.version_number} {v.version_label} ({v.lifecycle_status})
                  </option>
                ))}
              </select>
            </label>
            <div className="flex items-end">
              <Button type="submit" size="sm" disabled={busy !== null || !selectedVersionForProp}>
                Generate Rebalance Proposal
              </Button>
            </div>
          </form>

          {proposals.length === 0 ? (
            <p className="text-muted-foreground">No rebalance proposals generated yet.</p>
          ) : (
            <div className="space-y-2">
              {proposals.map((p) => (
                <div key={p.id} className="space-y-2 rounded border border-border p-3">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div>
                      <span className="font-semibold">{p.proposal_name}</span>
                      <span className="ml-2 font-mono text-[11px] text-muted-foreground">
                        Turnover {p.estimated_turnover_pct}% · Est. Fees {p.estimated_total_fees} ·
                        Slippage {p.estimated_slippage_cost}
                      </span>
                    </div>
                    <Badge variant={stateBadge(p.status)}>{p.status}</Badge>
                  </div>
                  <div className="text-[11px] text-muted-foreground">
                    Proposed OMS Orders: {p.proposed_orders.length} · Rejected / Constrained:{" "}
                    {p.rejected_orders.length} · Linked Submitted Orders: {p.linked_orders.length}
                  </div>
                  <div className="flex flex-wrap gap-1.5">
                    {p.status === "PROPOSED" ? (
                      <>
                        <Button
                          size="sm"
                          onClick={() => void handleProposalAction(p.id, "approve")}
                          disabled={busy !== null}
                        >
                          Approve Proposal
                        </Button>
                        <Button
                          size="sm"
                          variant="outline"
                          className="border-destructive/50 text-destructive hover:bg-destructive/10"
                          onClick={() => void handleProposalAction(p.id, "reject")}
                          disabled={busy !== null}
                        >
                          Reject Proposal
                        </Button>
                      </>
                    ) : null}
                    {p.status === "APPROVED" || p.status === "PARTIALLY_EXECUTED" ? (
                      <Button
                        size="sm"
                        onClick={() => void handleProposalAction(p.id, "execute")}
                        disabled={busy !== null}
                      >
                        Execute via Paper OMS
                      </Button>
                    ) : null}
                  </div>
                </div>
              ))}
            </div>
          )}
        </CardContent>
      </Card>

      {/* Health Monitoring, Portfolio Attribution & Reconciliation */}
      <div className="grid gap-4 lg:grid-cols-2">
        <Card>
          <CardHeader className="flex flex-row items-center justify-between space-y-0">
            <div>
              <CardTitle className="flex items-center gap-2 text-base">
                <ShieldAlert className="h-4 w-4" /> Strategy &amp; Portfolio Health Monitoring
              </CardTitle>
              <CardDescription>
                Critical risk/ledger breaches fail closed and block new paper orders
              </CardDescription>
            </div>
            <Button
              size="sm"
              variant="outline"
              onClick={() => void handleEvaluateHealth()}
              disabled={busy !== null || !selectedAccountId}
            >
              Run Health Check
            </Button>
          </CardHeader>
          <CardContent className="space-y-3 text-xs">
            {latestHealth ? (
              <>
                <div className="flex items-center justify-between">
                  <Badge variant={stateBadge(latestHealth.overall_status)}>
                    {latestHealth.overall_status}
                  </Badge>
                  <span className="font-mono text-[11px]">
                    New Orders Blocked: {latestHealth.blocks_new_orders ? "YES" : "NO"}
                  </span>
                </div>
                {latestHealth.breaches.length > 0 ? (
                  <div className="space-y-1">
                    {latestHealth.breaches.map((b, idx) => (
                      <div
                        key={`${b.code}-${idx}`}
                        className="rounded border border-amber-500/40 bg-amber-500/10 p-2 text-[11px]"
                      >
                        <span className="font-semibold">
                          [{b.severity}] {b.code}:
                        </span>{" "}
                        {b.detail}
                      </div>
                    ))}
                  </div>
                ) : (
                  <p className="text-muted-foreground">No active warnings or breaches.</p>
                )}
                {latestHealth.blocks_new_orders ? (
                  <Button
                    size="sm"
                    variant="outline"
                    onClick={() => void handleAcknowledgeHealth(latestHealth.id)}
                    disabled={busy !== null}
                  >
                    Acknowledge Non-Ledger Breach
                  </Button>
                ) : null}
              </>
            ) : (
              <p className="text-muted-foreground">No health evaluations recorded yet.</p>
            )}

            {reconResult ? (
              <div className="border-t border-border pt-2 text-[11px]">
                <div className="flex items-center justify-between">
                  <span className="font-semibold">Latest Reconciliation</span>
                  <Badge variant={stateBadge(reconResult.status)}>{reconResult.status}</Badge>
                </div>
                <div className="text-muted-foreground">
                  OMS Status: {reconResult.oms_ledger_status} · Links Verified:{" "}
                  {reconResult.links_verified} · Discrepancies: {reconResult.discrepancy_count}
                </div>
              </div>
            ) : null}
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <CardTitle className="flex items-center gap-2 text-base">
              <Activity className="h-4 w-4" /> Ledger-Reconciled Attribution &amp; Audit Trail
            </CardTitle>
            <CardDescription>
              Strategies, instruments, sectors, cash, fees, slippage, realized &amp; unrealized P&amp;L
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-3 text-xs">
            {attribution ? (
              <div className="grid grid-cols-2 gap-2 sm:grid-cols-3">
                <div>
                  <div className="text-muted-foreground">Realized P&amp;L</div>
                  <div className="font-mono font-semibold">{attribution.total_realized_pnl}</div>
                </div>
                <div>
                  <div className="text-muted-foreground">Unrealized P&amp;L</div>
                  <div className="font-mono font-semibold">
                    {fmt(attribution.total_unrealized_pnl)}
                  </div>
                </div>
                <div>
                  <div className="text-muted-foreground">Dividends</div>
                  <div className="font-mono font-semibold">{attribution.dividend_income}</div>
                </div>
                <div>
                  <div className="text-muted-foreground">Fees &amp; Taxes</div>
                  <div className="font-mono font-semibold">{attribution.total_fees_and_taxes}</div>
                </div>
                <div>
                  <div className="text-muted-foreground">Slippage Cost</div>
                  <div className="font-mono font-semibold">{attribution.total_slippage_cost}</div>
                </div>
                <div>
                  <div className="text-muted-foreground">Ledger Reconciled</div>
                  <div className="font-mono font-semibold">
                    {attribution.ledger_reconciled ? "YES" : "NO"}
                  </div>
                </div>
              </div>
            ) : null}

            <div className="border-t border-border pt-2">
              <div className="mb-1 flex items-center gap-1.5 font-semibold">
                <History className="h-3.5 w-3.5" /> Immutable Lifecycle Audit Events (
                {auditEvents.length})
              </div>
              <div className="max-h-40 space-y-1 overflow-y-auto text-[11px]">
                {auditEvents.slice(0, 12).map((ev) => (
                  <div key={ev.id} className="border-b border-border/40 py-1">
                    <span className="font-mono font-medium">{ev.event_type}</span> · {ev.actor} (
                    {ev.actor_role}) — {ev.reason}
                  </div>
                ))}
              </div>
            </div>
          </CardContent>
        </Card>
      </div>
    </div>
  );
}
