"use client";

import * as React from "react";
import {
  Activity,
  AlertTriangle,
  BarChart3,
  CheckCircle2,
  GitCompare,
  Layers,
  PieChart,
  RefreshCw,
  Scale,
  Sliders,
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
import {
  type AccountSnapshotItem,
  fetchAccounts,
  fetchInstruments,
  type InstrumentItem,
} from "@/lib/api";
import {
  type AccountRiskBudgetPayload,
  comparePortfolios,
  type ConstructionConfigItem,
  fetchAccountRiskBudget,
  fetchConstructionConfigs,
  fetchConstructionRuns,
  type PortfolioComparisonPayload,
  type PortfolioConstructionRunResult,
  previewPortfolioRebalance,
  type RebalanceBacktestPayload,
  type RebalancePreviewPayload,
  runPortfolioConstruction,
  runRebalanceBacktest,
  saveConstructionConfig,
} from "@/lib/portfolio-construction-api";

function solverBadgeVariant(
  status: string,
): "success" | "warning" | "destructive" | "secondary" {
  if (status === "CONVERGED" || status === "ANALYTICAL" || status === "VERIFIED") {
    return "success";
  }
  if (status === "EXISTING_HOLDINGS") return "secondary";
  if (status === "FAILED_TO_CONVERGE" || status === "INFEASIBLE") return "destructive";
  return "warning";
}

function fmt(val: string | null | undefined, suffix = ""): string {
  if (val === null || val === undefined || val === "") return "Unavailable";
  return suffix ? `${val}${suffix}` : val;
}

function OosEquitySvg({
  points,
}: {
  points: Array<{ date: string; equity: string | null }>;
}) {
  const valid = points
    .map((p) => ({ date: p.date, v: p.equity ? Number(p.equity) : NaN }))
    .filter((p) => Number.isFinite(p.v));
  if (valid.length < 2) {
    return (
      <div className="rounded-md border border-dashed border-border p-4 text-xs text-muted-foreground">
        Out-of-sample rebalancing equity curve unavailable (requires at least 2 points).
      </div>
    );
  }
  const vals = valid.map((p) => p.v);
  const minV = Math.min(...vals);
  const maxV = Math.max(...vals);
  const span = maxV - minV || 1;
  const w = 520;
  const h = 130;
  const padX = 10;
  const padY = 12;
  const poly = valid
    .map((p, idx) => {
      const x = padX + (idx / (valid.length - 1)) * (w - padX * 2);
      const y = padY + (1 - (p.v - minV) / span) * (h - padY * 2);
      return `${x.toFixed(1)},${y.toFixed(1)}`;
    })
    .join(" ");

  return (
    <div className="space-y-1">
      <svg viewBox={`0 0 ${w} ${h}`} className="h-32 w-full rounded bg-muted/30">
        <polyline
          fill="none"
          stroke="hsl(var(--primary))"
          strokeWidth="2"
          points={poly}
        />
      </svg>
      <div className="flex justify-between font-mono text-[11px] text-muted-foreground">
        <span>{valid[0].date}</span>
        <span>
          Min {minV.toFixed(2)} · Max {maxV.toFixed(2)}
        </span>
        <span>{valid[valid.length - 1].date}</span>
      </div>
    </div>
  );
}

export function PortfolioConstructionWorkspace() {
  const [accounts, setAccounts] = React.useState<AccountSnapshotItem[]>([]);
  const [instruments, setInstruments] = React.useState<InstrumentItem[]>([]);
  const [selectedAccountId, setSelectedAccountId] = React.useState("");
  const [selectedInstIds, setSelectedInstIds] = React.useState<string[]>([]);
  const [strategyLabel, setStrategyLabel] = React.useState("sma_crossover");

  // Optimizer & constraint state
  const [runName, setRunName] = React.useState("Phase 10 Core Allocation");
  const [optMethod, setOptMethod] = React.useState("RISK_PARITY");
  const [covMethod, setCovMethod] = React.useState("LEDOIT_WOLF_SHRINKAGE");
  const [expRetMethod, setExpRetMethod] = React.useState("NONE");
  const [cashReservePct, setCashReservePct] = React.useState("0.05");
  const [maxPosPct, setMaxPosPct] = React.useState("0.45");
  const [maxSectorPct, setMaxSectorPct] = React.useState("0.70");
  const [lookbackDays, setLookbackDays] = React.useState("60");
  const [rebalFreq, setRebalFreq] = React.useState("MONTHLY");
  const [rebalThresh, setRebalThresh] = React.useState("0.05");
  const [minTradeVal, setMinTradeVal] = React.useState("1000");
  const [slippageBps, setSlippageBps] = React.useState("5");
  const [btStart, setBtStart] = React.useState("2026-01-02");
  const [btEnd, setBtEnd] = React.useState("2026-03-31");

  const [configs, setConfigs] = React.useState<ConstructionConfigItem[]>([]);
  const [historyRuns, setHistoryRuns] = React.useState<
    Array<{
      id: string;
      run_name: string;
      optimization_method: string;
      solver_status: string;
      created_at: string;
      result: PortfolioConstructionRunResult;
    }>
  >([]);
  const [activeRun, setActiveRun] = React.useState<PortfolioConstructionRunResult | null>(null);
  const [accountRiskBudget, setAccountRiskBudget] =
    React.useState<AccountRiskBudgetPayload | null>(null);
  const [comparison, setComparison] = React.useState<PortfolioComparisonPayload | null>(null);
  const [rebalPreview, setRebalPreview] = React.useState<RebalancePreviewPayload | null>(null);
  const [rebalBacktest, setRebalBacktest] = React.useState<RebalanceBacktestPayload | null>(null);

  const [busy, setBusy] = React.useState<string | null>(null);
  const [errorBanner, setErrorBanner] = React.useState<string | null>(null);
  const [noticeBanner, setNoticeBanner] = React.useState<string | null>(null);

  const loadAccountContext = React.useCallback(async (acctId: string) => {
    const [cfgRes, runsRes, rbRes] = await Promise.all([
      fetchConstructionConfigs(acctId),
      fetchConstructionRuns(acctId),
      fetchAccountRiskBudget(acctId),
    ]);
    if (cfgRes.ok && cfgRes.payload?.data) setConfigs(cfgRes.payload.data);
    if (runsRes.ok && runsRes.payload?.data) {
      setHistoryRuns(runsRes.payload.data);
      if (runsRes.payload.data.length > 0 && !activeRun) {
        setActiveRun(runsRes.payload.data[0].result);
      }
    }
    if (rbRes.ok && rbRes.payload?.data) setAccountRiskBudget(rbRes.payload.data);
  }, [activeRun]);

  React.useEffect(() => {
    let active = true;
    async function init() {
      const [acctRes, instRes] = await Promise.all([fetchAccounts(), fetchInstruments()]);
      if (!active) return;
      if (instRes.ok && instRes.payload?.data) {
        const list = instRes.payload.data;
        setInstruments(list);
        setSelectedInstIds(list.slice(0, Math.min(4, list.length)).map((i) => i.id));
      }
      if (acctRes.ok && acctRes.payload?.data && acctRes.payload.data.length > 0) {
        const list = acctRes.payload.data;
        setAccounts(list);
        setSelectedAccountId(list[0].account_id);
        await loadAccountContext(list[0].account_id);
      }
    }
    void init();
    return () => {
      active = false;
    };
  }, [loadAccountContext]);

  function buildConstituentsPayload() {
    return selectedInstIds.map((iid, idx) => ({
      instrument_id: iid,
      strategy_id: strategyLabel.trim() ? `${strategyLabel.trim()}_${idx + 1}` : null,
    }));
  }

  async function handleSaveConfig(e: React.FormEvent) {
    e.preventDefault();
    if (!selectedAccountId) return;
    setBusy("save-config");
    setErrorBanner(null);
    const res = await saveConstructionConfig(selectedAccountId, {
      name: runName || "default-config",
      cash_reserve_pct: cashReservePct,
      max_position_pct: maxPosPct,
      max_sector_pct: maxSectorPct,
      rebalance_frequency: rebalFreq,
      rebalance_threshold_pct: rebalThresh,
      min_trade_value: minTradeVal,
      slippage_bps: slippageBps,
      lookback_days: Number(lookbackDays),
      min_observations: 20,
      covariance_method: covMethod,
      expected_return_method: expRetMethod,
    });
    if (res.ok && res.payload?.data) {
      setNoticeBanner(`Saved construction config v${res.payload.data.version}.`);
      await loadAccountContext(selectedAccountId);
    } else {
      setErrorBanner(res.payload?.error?.message ?? res.networkError ?? "Config save failed.");
    }
    setBusy(null);
  }

  async function handleRunOptimizer(e: React.FormEvent) {
    e.preventDefault();
    if (!selectedAccountId) return;
    setBusy("run-opt");
    setErrorBanner(null);
    const res = await runPortfolioConstruction(selectedAccountId, {
      run_name: runName,
      constituents: buildConstituentsPayload(),
      optimization_method: optMethod,
      covariance_method: covMethod,
      expected_return_method:
        optMethod === "MEAN_VARIANCE" && expRetMethod === "NONE"
          ? "JAMES_STEIN_SHRINKAGE"
          : expRetMethod,
      cash_reserve_pct: cashReservePct,
      max_position_pct: maxPosPct,
      max_sector_pct: maxSectorPct,
      lookback_days: Number(lookbackDays),
      min_observations: 20,
      persist: true,
    });
    if (res.ok && res.payload?.data) {
      setActiveRun(res.payload.data);
      setNoticeBanner(
        `Construction run '${res.payload.data.run_name}' finished with status ${res.payload.data.solver_status}.`,
      );
      await loadAccountContext(selectedAccountId);
    } else {
      setErrorBanner(res.payload?.error?.message ?? res.networkError ?? "Optimization failed.");
    }
    setBusy(null);
  }

  async function handleCompareAll() {
    if (!selectedAccountId) return;
    setBusy("compare");
    setErrorBanner(null);
    const res = await comparePortfolios(selectedAccountId, {
      constituents: buildConstituentsPayload(),
      cash_reserve_pct: cashReservePct,
      max_position_pct: maxPosPct,
      max_sector_pct: maxSectorPct,
      covariance_method: covMethod,
      expected_return_method: expRetMethod === "NONE" ? "JAMES_STEIN_SHRINKAGE" : expRetMethod,
      lookback_days: Number(lookbackDays),
      min_observations: 20,
      slippage_bps: slippageBps,
    });
    if (res.ok && res.payload?.data) {
      setComparison(res.payload.data);
      setNoticeBanner("Portfolio comparison completed across all optimizers on identical OOS window.");
    } else {
      setErrorBanner(res.payload?.error?.message ?? res.networkError ?? "Comparison failed.");
    }
    setBusy(null);
  }

  async function handlePreviewRebalance() {
    if (!selectedAccountId || !activeRun) return;
    setBusy("preview-rebal");
    setErrorBanner(null);
    const targets: Record<string, string> = {};
    for (const a of activeRun.allocations) {
      const cur = Number(targets[a.instrument_id] ?? "0");
      targets[a.instrument_id] = (cur + Number(a.target_weight)).toFixed(8);
    }
    const res = await previewPortfolioRebalance(selectedAccountId, {
      simulation_name: `Rebalance: ${activeRun.run_name}`,
      target_weights_by_instrument: targets,
      cash_reserve_pct: cashReservePct,
      max_position_pct: maxPosPct,
      max_sector_pct: maxSectorPct,
      rebalance_threshold_pct: rebalThresh,
      min_trade_value: minTradeVal,
      slippage_bps: slippageBps,
      rebalance_frequency: rebalFreq,
      construction_run_id: activeRun.run_id ?? activeRun.id ?? null,
    });
    if (res.ok && res.payload?.data) {
      setRebalPreview(res.payload.data);
      setNoticeBanner("Research-only rebalancing simulation computed (0 orders submitted).");
    } else {
      setErrorBanner(res.payload?.error?.message ?? res.networkError ?? "Rebalance preview failed.");
    }
    setBusy(null);
  }

  async function handleRunBacktest() {
    if (!selectedAccountId) return;
    setBusy("backtest");
    setErrorBanner(null);
    const res = await runRebalanceBacktest(selectedAccountId, {
      simulation_name: `OOS Rebal Backtest (${optMethod})`,
      instrument_ids: selectedInstIds,
      start_date: btStart,
      end_date: btEnd,
      optimization_method: optMethod,
      covariance_method: covMethod,
      expected_return_method: expRetMethod,
      rebalance_frequency: rebalFreq,
      rebalance_threshold_pct: rebalThresh,
      lookback_days: Math.max(15, Math.min(30, Number(lookbackDays))),
      cash_reserve_pct: cashReservePct,
      max_position_pct: maxPosPct,
      max_sector_pct: maxSectorPct,
      slippage_bps: slippageBps,
    });
    if (res.ok && res.payload?.data) {
      setRebalBacktest(res.payload.data);
      setNoticeBanner("Walk-forward OOS rebalancing backtest completed.");
    } else {
      setErrorBanner(res.payload?.error?.message ?? res.networkError ?? "Backtest failed.");
    }
    setBusy(null);
  }

  function toggleInstrument(id: string) {
    setSelectedInstIds((prev) =>
      prev.includes(id) ? prev.filter((item) => item !== id) : [...prev, id],
    );
  }

  return (
    <div className="space-y-6">
      <div className="flex flex-col gap-4 md:flex-row md:items-center md:justify-between">
        <div>
          <h2 className="text-xl font-bold tracking-tight sm:text-2xl">
            Portfolio Construction &amp; Strategy Allocation
          </h2>
          <p className="text-xs text-muted-foreground sm:text-sm">
            Phase 10 long-only, cash-settled optimization (1x max), risk budgeting, and research-only rebalancing.
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <select
            aria-label="Construction Account"
            value={selectedAccountId}
            onChange={(e) => {
              setSelectedAccountId(e.target.value);
              void loadAccountContext(e.target.value);
            }}
            className="h-9 rounded-md border border-input bg-background px-3 text-xs"
          >
            {accounts.length === 0 ? <option value="">No accounts</option> : null}
            {accounts.map((a) => (
              <option key={a.account_id} value={a.account_id}>
                {a.name} ({a.base_currency})
              </option>
            ))}
          </select>
          <Button
            size="sm"
            variant="outline"
            onClick={() => selectedAccountId && void loadAccountContext(selectedAccountId)}
          >
            <RefreshCw className="mr-1.5 h-3.5 w-3.5" /> Refresh
          </Button>
          <Button
            size="sm"
            variant="outline"
            onClick={() => void handleCompareAll()}
            disabled={busy !== null || selectedInstIds.length === 0}
          >
            <GitCompare className="mr-1.5 h-3.5 w-3.5" /> Compare All 5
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

      {/* 1. Optimizer & Constraint Configuration */}
      <Card>
        <CardHeader>
          <CardTitle className="flex items-center gap-2 text-base">
            <Sliders className="h-4 w-4" /> Optimizer &amp; Constraint Configuration
          </CardTitle>
          <CardDescription>
            Long-only, cash-settled, max 1x gross exposure · Saved configs: {configs.length} · Runs: {historyRuns.length}
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-4 text-xs">
          <div>
            <div className="mb-1.5 font-medium">Universe Instruments ({selectedInstIds.length} selected)</div>
            {instruments.length === 0 ? (
              <p className="text-muted-foreground">No registered instruments available.</p>
            ) : (
              <div className="flex flex-wrap gap-2">
                {instruments.map((inst) => {
                  const checked = selectedInstIds.includes(inst.id);
                  return (
                    <button
                      key={inst.id}
                      type="button"
                      onClick={() => toggleInstrument(inst.id)}
                      className={`rounded-md border px-2.5 py-1 text-xs transition-colors ${
                        checked
                          ? "border-primary bg-primary/10 font-medium text-primary"
                          : "border-border text-muted-foreground"
                      }`}
                    >
                      {inst.exchange}:{inst.symbol}
                    </button>
                  );
                })}
              </div>
            )}
          </div>

          <form onSubmit={(e) => void handleRunOptimizer(e)} className="grid gap-3 md:grid-cols-4">
            <label className="space-y-1">
              <span>Run / Config Name</span>
              <input
                value={runName}
                onChange={(e) => setRunName(e.target.value)}
                className="h-8 w-full rounded border border-input bg-background px-2"
              />
            </label>
            <label className="space-y-1">
              <span>Optimization Method</span>
              <select
                aria-label="Optimization Method"
                value={optMethod}
                onChange={(e) => setOptMethod(e.target.value)}
                className="h-8 w-full rounded border border-input bg-background px-2"
              >
                <option value="EQUAL_WEIGHT">Equal Weight</option>
                <option value="MINIMUM_VARIANCE">Minimum Variance</option>
                <option value="MEAN_VARIANCE">Mean-Variance</option>
                <option value="RISK_PARITY">Risk Parity</option>
                <option value="MAXIMUM_DIVERSIFICATION">Maximum Diversification</option>
              </select>
            </label>
            <label className="space-y-1">
              <span>Covariance Estimator</span>
              <select
                aria-label="Covariance Estimator"
                value={covMethod}
                onChange={(e) => setCovMethod(e.target.value)}
                className="h-8 w-full rounded border border-input bg-background px-2"
              >
                <option value="LEDOIT_WOLF_SHRINKAGE">Ledoit-Wolf Shrinkage</option>
                <option value="SAMPLE">Sample Covariance</option>
              </select>
            </label>
            <label className="space-y-1">
              <span>Expected Return Assumption</span>
              <select
                aria-label="Expected Return Assumption"
                value={expRetMethod}
                onChange={(e) => setExpRetMethod(e.target.value)}
                className="h-8 w-full rounded border border-input bg-background px-2"
              >
                <option value="NONE">None (Risk/Variance Only)</option>
                <option value="HISTORICAL_MEAN">Historical Mean (Uncertain)</option>
                <option value="JAMES_STEIN_SHRINKAGE">James-Stein Shrinkage</option>
              </select>
            </label>
            <label className="space-y-1">
              <span>Strategy Sleeve Prefix</span>
              <input
                value={strategyLabel}
                onChange={(e) => setStrategyLabel(e.target.value)}
                className="h-8 w-full rounded border border-input bg-background px-2 font-mono"
              />
            </label>
            <label className="space-y-1">
              <span>Cash Reserve (0..0.99)</span>
              <input
                value={cashReservePct}
                onChange={(e) => setCashReservePct(e.target.value)}
                className="h-8 w-full rounded border border-input bg-background px-2 font-mono"
              />
            </label>
            <label className="space-y-1">
              <span>Max Position Weight</span>
              <input
                value={maxPosPct}
                onChange={(e) => setMaxPosPct(e.target.value)}
                className="h-8 w-full rounded border border-input bg-background px-2 font-mono"
              />
            </label>
            <label className="space-y-1">
              <span>Max Sector Weight</span>
              <input
                value={maxSectorPct}
                onChange={(e) => setMaxSectorPct(e.target.value)}
                className="h-8 w-full rounded border border-input bg-background px-2 font-mono"
              />
            </label>
            <label className="space-y-1">
              <span>Lookback Days</span>
              <input
                value={lookbackDays}
                onChange={(e) => setLookbackDays(e.target.value)}
                className="h-8 w-full rounded border border-input bg-background px-2 font-mono"
              />
            </label>
            <label className="space-y-1">
              <span>Rebalance Schedule</span>
              <select
                aria-label="Rebalance Schedule"
                value={rebalFreq}
                onChange={(e) => setRebalFreq(e.target.value)}
                className="h-8 w-full rounded border border-input bg-background px-2"
              >
                <option value="WEEKLY">Weekly</option>
                <option value="MONTHLY">Monthly</option>
                <option value="QUARTERLY">Quarterly</option>
                <option value="THRESHOLD">Threshold Drift</option>
                <option value="HYBRID">Hybrid</option>
              </select>
            </label>
            <label className="space-y-1">
              <span>Drift / Min Trade / Slippage (bps)</span>
              <div className="flex gap-1.5">
                <input
                  aria-label="Drift Threshold"
                  value={rebalThresh}
                  onChange={(e) => setRebalThresh(e.target.value)}
                  className="h-8 w-1/3 rounded border border-input bg-background px-2 font-mono"
                />
                <input
                  aria-label="Min Trade Value"
                  value={minTradeVal}
                  onChange={(e) => setMinTradeVal(e.target.value)}
                  className="h-8 w-1/3 rounded border border-input bg-background px-2 font-mono"
                />
                <input
                  aria-label="Slippage (bps)"
                  value={slippageBps}
                  onChange={(e) => setSlippageBps(e.target.value)}
                  className="h-8 w-1/3 rounded border border-input bg-background px-2 font-mono"
                />
              </div>
            </label>
            <div className="flex items-end gap-2">
              <Button type="submit" size="sm" disabled={busy !== null || selectedInstIds.length === 0}>
                Optimize Portfolio
              </Button>
              <Button
                type="button"
                size="sm"
                variant="outline"
                onClick={(e) => void handleSaveConfig(e)}
                disabled={busy !== null || !selectedAccountId}
              >
                Save Config
              </Button>
            </div>
          </form>
        </CardContent>
      </Card>

      {/* 2. Target Allocation, Strategy Allocation & Solver Diagnostics */}
      {activeRun ? (
        <div className="grid gap-4 lg:grid-cols-2">
          <Card>
            <CardHeader className="flex flex-row items-center justify-between space-y-0">
              <div>
                <CardTitle className="flex items-center gap-2 text-base">
                  <PieChart className="h-4 w-4" /> Target Allocation ({activeRun.optimization_method})
                </CardTitle>
                <CardDescription>
                  Cash Reserve {activeRun.cash_weight_pct}% · Gross Exposure {fmt(activeRun.gross_exposure)} · DR {fmt(activeRun.diversification_ratio)}
                </CardDescription>
              </div>
              <Badge variant={solverBadgeVariant(activeRun.solver_status)}>
                {activeRun.solver_status}
              </Badge>
            </CardHeader>
            <CardContent className="space-y-3 text-xs">
              <p className="text-muted-foreground">{activeRun.solver_message}</p>
              <div className="space-y-2">
                {activeRun.allocations.map((row) => (
                  <div key={row.key} className="space-y-1">
                    <div className="flex justify-between">
                      <span className="font-medium">
                        {row.label} <span className="text-muted-foreground">({row.sector})</span>
                      </span>
                      <span className="font-mono">{row.target_weight_pct}%</span>
                    </div>
                    <div className="h-2 w-full overflow-hidden rounded bg-muted">
                      <div
                        className="h-full bg-primary"
                        style={{ width: `${Math.min(100, Number(row.target_weight_pct))}%` }}
                      />
                    </div>
                  </div>
                ))}
                <div className="flex justify-between border-t border-border pt-2 font-mono text-[11px]">
                  <span>Cash Allocation</span>
                  <span>{activeRun.cash_weight_pct}%</span>
                </div>
              </div>

              {activeRun.strategy_allocations.length > 0 ? (
                <div className="border-t border-border pt-2">
                  <div className="mb-1 font-medium">Strategy-Level Allocation</div>
                  {activeRun.strategy_allocations.map((s) => (
                    <div key={s.strategy_id} className="flex justify-between font-mono text-[11px]">
                      <span>{s.strategy_id}</span>
                      <span>{s.target_weight_pct}%</span>
                    </div>
                  ))}
                </div>
              ) : null}

              <div className="rounded bg-muted/40 p-2.5 text-[11px] text-muted-foreground">
                <div>
                  Covariance: {activeRun.covariance_diagnostics.method} · Cond{" "}
                  {fmt(activeRun.covariance_diagnostics.condition_number)} · Regularized:{" "}
                  {String(activeRun.covariance_diagnostics.regularized)}
                </div>
                <div>
                  Expected Returns: {activeRun.expected_return_assumptions.method} (
                  {activeRun.expected_return_assumptions.classification})
                </div>
                {activeRun.out_of_sample_performance ? (
                  <div className="mt-1 font-mono text-foreground">
                    OOS ({activeRun.window.out_of_sample_observations} bars): CAGR{" "}
                    {fmt(activeRun.out_of_sample_performance.cagr_pct, "%")} · Vol{" "}
                    {fmt(activeRun.out_of_sample_performance.annualized_volatility_pct, "%")} · Sharpe{" "}
                    {fmt(activeRun.out_of_sample_performance.sharpe_ratio)}
                  </div>
                ) : null}
              </div>

              {activeRun.warnings.length > 0 ? (
                <div className="space-y-1 text-[11px] text-amber-600 dark:text-amber-400">
                  {activeRun.warnings.map((w, i) => (
                    <div key={i}>• {w}</div>
                  ))}
                </div>
              ) : null}
            </CardContent>
          </Card>

          {/* 3. Risk Budget Visualization */}
          <Card>
            <CardHeader className="flex flex-row items-center justify-between space-y-0">
              <div>
                <CardTitle className="flex items-center gap-2 text-base">
                  <Layers className="h-4 w-4" /> Risk Budgeting (Actual vs Target)
                </CardTitle>
                <CardDescription>
                  Euler MRC / Component Risk · Phase 9 Live Data Status:{" "}
                  {accountRiskBudget?.risk_data_status ?? "UNAVAILABLE"}
                </CardDescription>
              </div>
              <Button
                size="sm"
                variant="outline"
                onClick={() => void handlePreviewRebalance()}
                disabled={busy !== null}
              >
                <Scale className="mr-1.5 h-3.5 w-3.5" /> Simulate Rebalance
              </Button>
            </CardHeader>
            <CardContent className="space-y-3 text-xs">
              {activeRun.risk_budget ? (
                <>
                  <div className="flex justify-between rounded bg-muted/40 px-2.5 py-1.5 font-mono">
                    <span>Portfolio Ann. Vol</span>
                    <span>{fmt(activeRun.risk_budget.portfolio_volatility_ann_pct, "%")}</span>
                  </div>
                  <div className="space-y-1.5">
                    {activeRun.risk_budget.instrument_risk_contributions.map((r, i) => (
                      <div
                        key={r.instrument_id ?? i}
                        className="flex items-center justify-between rounded border border-border px-2.5 py-1.5"
                      >
                        <span className="font-medium">{r.symbol}</span>
                        <span className="font-mono text-[11px]">
                          Actual {fmt(r.actual_risk_share_pct, "%")} vs Target{" "}
                          {fmt(r.target_risk_budget_pct, "%")} (Dev{" "}
                          {fmt(r.risk_budget_deviation_pct, "%")})
                        </span>
                      </div>
                    ))}
                  </div>
                  {activeRun.risk_budget.concentration_warnings.map((cw, idx) => (
                    <div key={idx} className="text-[11px] text-amber-600 dark:text-amber-400">
                      • {cw}
                    </div>
                  ))}
                </>
              ) : (
                <p className="text-muted-foreground">Risk budget unavailable for failed solver run.</p>
              )}
            </CardContent>
          </Card>
        </div>
      ) : null}

      {/* 4. Research-Only Rebalancing Preview */}
      {rebalPreview ? (
        <Card>
          <CardHeader className="flex flex-row items-center justify-between space-y-0">
            <div>
              <CardTitle className="flex items-center gap-2 text-base">
                <Scale className="h-4 w-4" /> Research-Only Rebalancing Preview
              </CardTitle>
              <CardDescription>
                Turnover {rebalPreview.estimated_turnover_pct}% · Est. Fees{" "}
                {rebalPreview.estimated_total_fees} {rebalPreview.base_currency} · Slippage{" "}
                {rebalPreview.estimated_slippage_cost} · Risk Check:{" "}
                {rebalPreview.pre_rebalance_risk_limit_status}
              </CardDescription>
            </div>
            <Badge variant="warning">SIMULATION ONLY · {rebalPreview.orders_submitted} ORDERS</Badge>
          </CardHeader>
          <CardContent className="space-y-3 text-xs">
            <div className="overflow-x-auto">
              <table className="w-full text-left font-mono text-[11px]">
                <thead>
                  <tr className="border-b border-border text-muted-foreground">
                    <th className="py-1.5">Symbol</th>
                    <th className="py-1.5">Side</th>
                    <th className="py-1.5">Qty</th>
                    <th className="py-1.5">Notional</th>
                    <th className="py-1.5">Fees</th>
                    <th className="py-1.5">Slippage</th>
                    <th className="py-1.5">Status</th>
                  </tr>
                </thead>
                <tbody>
                  {rebalPreview.suggested_trades.map((tr) => (
                    <tr key={`${tr.instrument_id}-${tr.side}`} className="border-b border-border/50">
                      <td className="py-1.5 font-sans font-medium">{tr.symbol}</td>
                      <td className="py-1.5">{tr.side}</td>
                      <td className="py-1.5">{tr.suggested_quantity}</td>
                      <td className="py-1.5">{tr.estimated_notional}</td>
                      <td className="py-1.5">{tr.estimated_fees}</td>
                      <td className="py-1.5">{tr.estimated_slippage_cost}</td>
                      <td className="py-1.5">{tr.status}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </CardContent>
        </Card>
      ) : null}

      {/* 5. Portfolio Comparison Table */}
      {comparison ? (
        <Card>
          <CardHeader>
            <CardTitle className="flex items-center gap-2 text-base">
              <BarChart3 className="h-4 w-4" /> Portfolio Comparison (Identical OOS Window)
            </CardTitle>
            <CardDescription>
              In-sample {comparison.window.in_sample_observations} bars · OOS{" "}
              {comparison.window.out_of_sample_observations} bars
            </CardDescription>
          </CardHeader>
          <CardContent className="overflow-x-auto text-xs">
            <table className="w-full text-left font-mono text-[11px]">
              <thead>
                <tr className="border-b border-border text-muted-foreground">
                  <th className="py-1.5">Portfolio</th>
                  <th className="py-1.5">Solver</th>
                  <th className="py-1.5">CAGR%</th>
                  <th className="py-1.5">Vol%</th>
                  <th className="py-1.5">Sharpe</th>
                  <th className="py-1.5">Sortino</th>
                  <th className="py-1.5">MaxDD%</th>
                  <th className="py-1.5">VaR%</th>
                  <th className="py-1.5">CVaR%</th>
                  <th className="py-1.5">Turn%</th>
                  <th className="py-1.5">Cash%</th>
                  <th className="py-1.5">DR</th>
                </tr>
              </thead>
              <tbody>
                {comparison.portfolios.map((row) => (
                  <tr key={row.portfolio_name} className="border-b border-border/50">
                    <td className="py-1.5 font-sans font-medium">{row.portfolio_name}</td>
                    <td className="py-1.5">
                      <Badge variant={solverBadgeVariant(row.solver_status)}>
                        {row.solver_status}
                      </Badge>
                    </td>
                    <td className="py-1.5">{fmt(row.cagr_pct)}</td>
                    <td className="py-1.5">{fmt(row.annualized_volatility_pct)}</td>
                    <td className="py-1.5">{fmt(row.sharpe_ratio)}</td>
                    <td className="py-1.5">{fmt(row.sortino_ratio)}</td>
                    <td className="py-1.5">{fmt(row.max_drawdown_pct)}</td>
                    <td className="py-1.5">{fmt(row.historical_var_pct)}</td>
                    <td className="py-1.5">{fmt(row.cvar_pct)}</td>
                    <td className="py-1.5">{fmt(row.turnover_pct)}</td>
                    <td className="py-1.5">{row.cash_allocation_pct}</td>
                    <td className="py-1.5">{fmt(row.diversification_ratio)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </CardContent>
        </Card>
      ) : null}

      {/* 6. Historical Rebalancing Backtest (Out-of-Sample Walk-Forward) */}
      <Card>
        <CardHeader className="flex flex-row items-center justify-between space-y-0">
          <div>
            <CardTitle className="flex items-center gap-2 text-base">
              <Activity className="h-4 w-4" /> Walk-Forward Rebalancing Backtest
            </CardTitle>
            <CardDescription>
              Zero look-ahead periodic/threshold simulation with verified corporate actions, fees, &amp; slippage.
            </CardDescription>
          </div>
          <div className="flex items-center gap-2">
            <input
              type="date"
              aria-label="Backtest Start Date"
              value={btStart}
              onChange={(e) => setBtStart(e.target.value)}
              className="h-8 rounded border border-input bg-background px-2 font-mono text-xs"
            />
            <input
              type="date"
              aria-label="Backtest End Date"
              value={btEnd}
              onChange={(e) => setBtEnd(e.target.value)}
              className="h-8 rounded border border-input bg-background px-2 font-mono text-xs"
            />
            <Button
              size="sm"
              variant="outline"
              onClick={() => void handleRunBacktest()}
              disabled={busy !== null || selectedInstIds.length === 0}
            >
              Run OOS Backtest
            </Button>
          </div>
        </CardHeader>
        <CardContent className="space-y-3 text-xs">
          {rebalBacktest ? (
            <>
              <div className="grid gap-2 sm:grid-cols-4">
                <div className="rounded bg-muted/40 p-2 font-mono">
                  <div className="text-[11px] text-muted-foreground">OOS CAGR</div>
                  <div className="text-sm font-semibold">{fmt(rebalBacktest.performance.cagr_pct, "%")}</div>
                </div>
                <div className="rounded bg-muted/40 p-2 font-mono">
                  <div className="text-[11px] text-muted-foreground">OOS Sharpe</div>
                  <div className="text-sm font-semibold">{fmt(rebalBacktest.performance.sharpe_ratio)}</div>
                </div>
                <div className="rounded bg-muted/40 p-2 font-mono">
                  <div className="text-[11px] text-muted-foreground">Rebalances / Turnover</div>
                  <div className="text-sm font-semibold">
                    {rebalBacktest.rebalance_count} ({fmt(rebalBacktest.estimated_turnover_pct, "%")})
                  </div>
                </div>
                <div className="rounded bg-muted/40 p-2 font-mono">
                  <div className="text-[11px] text-muted-foreground">Fees + Slippage</div>
                  <div className="text-sm font-semibold">
                    {fmt(rebalBacktest.estimated_total_fees)} / {fmt(rebalBacktest.estimated_slippage_cost)}
                  </div>
                </div>
              </div>
              <OosEquitySvg points={rebalBacktest.oos_equity_curve} />
            </>
          ) : (
            <p className="text-muted-foreground">
              Select universe instruments and click Run OOS Backtest to simulate periodic/threshold rebalancing.
            </p>
          )}
        </CardContent>
      </Card>
    </div>
  );
}
