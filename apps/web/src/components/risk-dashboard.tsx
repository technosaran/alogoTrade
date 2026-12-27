"use client";

import * as React from "react";
import {
  Activity,
  AlertTriangle,
  BarChart3,
  Camera,
  Flame,
  GitBranch,
  Layers,
  RefreshCw,
  ShieldAlert,
  ShieldCheck,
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
  captureRiskSnapshot,
  evaluatePortfolioLimits,
  fetchPortfolioRiskOverview,
  type PortfolioRiskOverviewPayload,
  type RollingRiskPoint,
  runHistoricalStress,
  runHypotheticalStress,
  type StressScenarioResult,
  updatePortfolioLimits,
} from "@/lib/risk-api";

function riskStatusVariant(
  status: string,
): "success" | "warning" | "destructive" | "secondary" {
  if (status === "OK" || status === "RECOVERED" || status === "COMPLETE") return "success";
  if (status === "WARNING" || status === "UNAVAILABLE" || status === "PARTIAL_OR_UNAVAILABLE") {
    return "warning";
  }
  if (status === "BREACH" || status === "CONCENTRATED_CORRELATION") return "destructive";
  return "secondary";
}

function fmtVal(val: string | null | undefined, suffix = ""): string {
  if (val === null || val === undefined || val === "") {
    return "Unavailable";
  }
  return suffix ? `${val}${suffix}` : val;
}

function buildPolyline(
  values: number[],
  width: number,
  height: number,
  minV: number,
  maxV: number,
): string {
  if (values.length === 0) return "";
  const padX = 10;
  const padY = 12;
  const innerW = width - padX * 2;
  const innerH = height - padY * 2;
  const span = maxV - minV || 1;
  return values
    .map((v, idx) => {
      const x =
        values.length === 1
          ? padX + innerW / 2
          : padX + (idx / (values.length - 1)) * innerW;
      const y = padY + (1 - (v - minV) / span) * innerH;
      return `${x.toFixed(1)},${y.toFixed(1)}`;
    })
    .join(" ");
}

function PortfolioDrawdownSvg({
  points,
}: {
  points: Array<{ timestamp: string; drawdown_pct: string | null }>;
}) {
  const valid = points.filter((p) => p.drawdown_pct !== null);
  if (valid.length === 0) {
    return (
      <div className="flex h-36 items-center justify-center rounded-md border border-dashed border-border text-xs text-muted-foreground">
        Unavailable — insufficient valued equity history for drawdown curve.
      </div>
    );
  }
  const vals = valid.map((p) => -Math.abs(Number(p.drawdown_pct)));
  const minVal = Math.min(...vals, -0.01);
  const poly = buildPolyline(vals, 560, 140, minVal, 0);
  return (
    <div className="space-y-1.5">
      <div className="flex justify-between text-[11px] text-muted-foreground">
        <span>Portfolio Drawdown (%)</span>
        <span className="font-mono">Max {minVal.toFixed(2)}%</span>
      </div>
      <svg
        viewBox="0 0 560 140"
        role="img"
        aria-label="Portfolio Drawdown Chart"
        className="h-36 w-full rounded-md border border-border bg-muted/20"
      >
        <polyline fill="none" stroke="#ef4444" strokeWidth="2.2" points={poly} />
      </svg>
    </div>
  );
}

function RollingRiskSvg({ points }: { points: RollingRiskPoint[] }) {
  const vols = points
    .filter((p) => p.annualized_volatility_pct !== null)
    .map((p) => Number(p.annualized_volatility_pct));
  const vars = points
    .filter((p) => p.cvar_pct !== null)
    .map((p) => Number(p.cvar_pct));
  if (vols.length < 2) {
    return (
      <div className="flex h-36 items-center justify-center rounded-md border border-dashed border-border text-xs text-muted-foreground">
        Unavailable — rolling trends require at least rolling window + 2 observations.
      </div>
    );
  }
  const all = [...vols, ...vars];
  const minV = Math.min(...all, 0);
  const maxV = Math.max(...all, 1);
  const volPoly = buildPolyline(vols, 560, 140, minV, maxV);
  const cvarPoly = buildPolyline(vars, 560, 140, minV, maxV);
  return (
    <div className="space-y-1.5">
      <div className="flex justify-between text-[11px] text-muted-foreground">
        <span>Rolling Annualized Vol (%) &amp; CVaR (%)</span>
        <span className="font-mono">{points.length} rolling steps</span>
      </div>
      <svg
        viewBox="0 0 560 140"
        role="img"
        aria-label="Rolling Risk Trends Chart"
        className="h-36 w-full rounded-md border border-border bg-muted/20"
      >
        <polyline fill="none" stroke="#3b82f6" strokeWidth="2" points={volPoly} />
        {vars.length === vols.length ? (
          <polyline fill="none" stroke="#f59e0b" strokeWidth="2" points={cvarPoly} />
        ) : null}
      </svg>
    </div>
  );
}

export function RiskDashboard() {
  const [loading, setLoading] = React.useState(true);
  const [busyAction, setBusyAction] = React.useState<string | null>(null);
  const [errorBanner, setErrorBanner] = React.useState<string | null>(null);
  const [noticeBanner, setNoticeBanner] = React.useState<string | null>(null);

  const [accounts, setAccounts] = React.useState<AccountSnapshotItem[]>([]);
  const [selectedAccountId, setSelectedAccountId] = React.useState<string>("");
  const [instruments, setInstruments] = React.useState<InstrumentItem[]>([]);
  const [benchmarkInstId, setBenchmarkInstId] = React.useState<string>("");
  const [confidenceLevel, setConfidenceLevel] = React.useState<string>("0.95");
  const [lookbackBars, setLookbackBars] = React.useState<number>(90);

  const [overview, setOverview] = React.useState<PortfolioRiskOverviewPayload | null>(null);
  const [activeScenarioResult, setActiveScenarioResult] =
    React.useState<StressScenarioResult | null>(null);

  // Stress form state
  const [hypoName, setHypoName] = React.useState("Market Selloff -15%");
  const [hypoMarketShock, setHypoMarketShock] = React.useState("-15");
  const [hypoVolMult, setHypoVolMult] = React.useState("1.5");
  const [histName, setHistName] = React.useState("Historical Drawdown Replay");
  const [histStart, setHistStart] = React.useState("2026-01-01");
  const [histEnd, setHistEnd] = React.useState("2026-03-01");

  // Limits form state (kept in memory only; reviewer token never persisted)
  const [limitMaxInst, setLimitMaxInst] = React.useState("0.25");
  const [limitMaxSector, setLimitMaxSector] = React.useState("0.40");
  const [limitMaxDd, setLimitMaxDd] = React.useState("0.20");
  const [limitMinCash, setLimitMinCash] = React.useState("0.05");
  const [limitMaxVol, setLimitMaxVol] = React.useState("0.35");
  const [reviewerToken, setReviewerToken] = React.useState("");

  const loadOverview = React.useCallback(
    async (acctId: string, conf = confidenceLevel, lb = lookbackBars, bench = benchmarkInstId) => {
      if (!acctId) {
        setOverview(null);
        return;
      }
      const res = await fetchPortfolioRiskOverview(acctId, {
        confidence_level: conf,
        lookback_bars: lb,
        benchmark_instrument_id: bench || undefined,
      });
      if (res.ok && res.payload?.data) {
        const payload = res.payload.data;
        setOverview(payload);
        setLimitMaxInst(payload.limit_evaluation.limits.max_single_instrument_pct);
        setLimitMaxSector(payload.limit_evaluation.limits.max_sector_pct);
        setLimitMaxDd(payload.limit_evaluation.limits.max_portfolio_drawdown_pct);
        setLimitMinCash(payload.limit_evaluation.limits.min_cash_reserve_pct);
        setLimitMaxVol(payload.limit_evaluation.limits.max_portfolio_volatility_pct);
      } else {
        setErrorBanner(
          res.payload?.error?.message ?? res.networkError ?? "Failed to load portfolio risk overview.",
        );
      }
    },
    [benchmarkInstId, confidenceLevel, lookbackBars],
  );

  React.useEffect(() => {
    let cancelled = false;
    (async () => {
      const [acctRes, instRes] = await Promise.all([fetchAccounts(), fetchInstruments()]);
      if (cancelled) return;
      if (instRes.ok && instRes.payload?.data) {
        setInstruments(instRes.payload.data);
      }
      if (acctRes.ok && acctRes.payload?.data) {
        const list = acctRes.payload.data;
        setAccounts(list);
        const targetId = list[0]?.account_id || "";
        setSelectedAccountId(targetId);
        if (targetId) {
          const ovRes = await fetchPortfolioRiskOverview(targetId, {
            confidence_level: "0.95",
            lookback_bars: 90,
          });
          if (!cancelled && ovRes.ok && ovRes.payload?.data) {
            const payload = ovRes.payload.data;
            setOverview(payload);
            setLimitMaxInst(payload.limit_evaluation.limits.max_single_instrument_pct);
            setLimitMaxSector(payload.limit_evaluation.limits.max_sector_pct);
            setLimitMaxDd(payload.limit_evaluation.limits.max_portfolio_drawdown_pct);
            setLimitMinCash(payload.limit_evaluation.limits.min_cash_reserve_pct);
            setLimitMaxVol(payload.limit_evaluation.limits.max_portfolio_volatility_pct);
          } else if (!cancelled && !ovRes.ok) {
            setErrorBanner(
              ovRes.payload?.error?.message ?? ovRes.networkError ?? "Failed to load portfolio risk overview.",
            );
          }
        }
      } else if (!acctRes.ok) {
        setErrorBanner(acctRes.networkError ?? acctRes.payload?.error?.message ?? "Unable to load accounts.");
      }
      if (!cancelled) {
        setLoading(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  async function handleEvaluateLimits() {
    if (!selectedAccountId) return;
    setBusyAction("evaluate-limits");
    setErrorBanner(null);
    const res = await evaluatePortfolioLimits(selectedAccountId);
    if (res.ok && res.payload?.data) {
      setNoticeBanner(`Limit evaluation recorded: overall status ${res.payload.data.overall_status}.`);
      await loadOverview(selectedAccountId);
    } else {
      setErrorBanner(res.payload?.error?.message ?? res.networkError ?? "Limit evaluation failed.");
    }
    setBusyAction(null);
  }

  async function handleSaveLimits(e: React.FormEvent) {
    e.preventDefault();
    if (!selectedAccountId || !overview) return;
    setBusyAction("save-limits");
    setErrorBanner(null);
    const cur = overview.limit_evaluation.limits;
    const warnRatio = (maxStr: string) => (Number(maxStr) * 0.8).toFixed(4);
    const res = await updatePortfolioLimits(
      selectedAccountId,
      {
        ...cur,
        max_single_instrument_pct: limitMaxInst,
        warn_single_instrument_pct: warnRatio(limitMaxInst),
        max_sector_pct: limitMaxSector,
        warn_sector_pct: warnRatio(limitMaxSector),
        max_portfolio_drawdown_pct: limitMaxDd,
        warn_portfolio_drawdown_pct: warnRatio(limitMaxDd),
        min_cash_reserve_pct: limitMinCash,
        warn_cash_reserve_pct: Math.min(1, Number(limitMinCash) + 0.05).toFixed(4),
        max_portfolio_volatility_pct: limitMaxVol,
        warn_portfolio_volatility_pct: warnRatio(limitMaxVol),
      },
      reviewerToken,
    );
    if (res.ok && res.payload?.data) {
      setNoticeBanner(`Updated portfolio risk limits (v${res.payload.data.version}).`);
      await loadOverview(selectedAccountId);
    } else {
      setErrorBanner(res.payload?.error?.message ?? res.networkError ?? "Limit update rejected.");
    }
    setBusyAction(null);
  }

  async function handleCaptureSnapshot() {
    if (!selectedAccountId) return;
    setBusyAction("snapshot");
    setErrorBanner(null);
    const res = await captureRiskSnapshot(selectedAccountId);
    if (res.ok) {
      setNoticeBanner("Captured immutable SHA-256 hashed portfolio risk snapshot.");
      await loadOverview(selectedAccountId);
    } else {
      setErrorBanner(res.payload?.error?.message ?? res.networkError ?? "Snapshot failed.");
    }
    setBusyAction(null);
  }

  async function handleRunHypothetical(e: React.FormEvent) {
    e.preventDefault();
    if (!selectedAccountId) return;
    setBusyAction("hypo");
    setErrorBanner(null);
    const res = await runHypotheticalStress(selectedAccountId, {
      scenario_name: hypoName,
      market_shock_pct: hypoMarketShock || undefined,
      volatility_multiplier: hypoVolMult || undefined,
    });
    if (res.ok && res.payload?.data) {
      setActiveScenarioResult(res.payload.data);
      setNoticeBanner(`Hypothetical simulation '${res.payload.data.scenario_name}' completed.`);
      await loadOverview(selectedAccountId);
    } else {
      setErrorBanner(res.payload?.error?.message ?? res.networkError ?? "Hypothetical scenario failed.");
    }
    setBusyAction(null);
  }

  async function handleRunHistorical(e: React.FormEvent) {
    e.preventDefault();
    if (!selectedAccountId) return;
    setBusyAction("hist");
    setErrorBanner(null);
    const res = await runHistoricalStress(selectedAccountId, {
      scenario_name: histName,
      start_date: histStart,
      end_date: histEnd,
    });
    if (res.ok && res.payload?.data) {
      setActiveScenarioResult(res.payload.data);
      setNoticeBanner(`Historical stress replay '${res.payload.data.scenario_name}' completed.`);
      await loadOverview(selectedAccountId);
    } else {
      setErrorBanner(res.payload?.error?.message ?? res.networkError ?? "Historical scenario failed.");
    }
    setBusyAction(null);
  }

  const intel = overview?.intelligence;
  const metrics = overview?.risk_metrics;
  const corr = overview?.correlation;
  const limits = overview?.limit_evaluation;
  const attr = overview?.attribution;
  const allWarnings = [
    ...(intel?.warnings ?? []),
    ...(metrics?.warnings ?? []),
    ...(corr?.warnings ?? []),
    ...(attr?.warnings ?? []),
  ];

  return (
    <div className="space-y-6">
      <div className="flex flex-col gap-4 md:flex-row md:items-center md:justify-between">
        <div>
          <h2 className="text-xl font-bold tracking-tight sm:text-2xl">
            Portfolio Intelligence &amp; Risk Management
          </h2>
          <p className="text-xs text-muted-foreground sm:text-sm">
            Phase 9 point-in-time analytics, VaR/CVaR, correlation risk, limits, stress testing, and attribution.
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <select
            aria-label="Portfolio Account"
            value={selectedAccountId}
            onChange={(e) => {
              const id = e.target.value;
              setSelectedAccountId(id);
              void loadOverview(id);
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
          <select
            aria-label="Confidence Level"
            value={confidenceLevel}
            onChange={(e) => {
              setConfidenceLevel(e.target.value);
              if (selectedAccountId) void loadOverview(selectedAccountId, e.target.value, lookbackBars, benchmarkInstId);
            }}
            className="h-9 rounded-md border border-input bg-background px-2 text-xs"
          >
            <option value="0.95">95% VaR/CVaR</option>
            <option value="0.99">99% VaR/CVaR</option>
          </select>
          <select
            aria-label="Lookback Bars"
            value={String(lookbackBars)}
            onChange={(e) => {
              const lb = Number(e.target.value);
              setLookbackBars(lb);
              if (selectedAccountId) void loadOverview(selectedAccountId, confidenceLevel, lb, benchmarkInstId);
            }}
            className="h-9 rounded-md border border-input bg-background px-2 text-xs"
          >
            <option value="30">30 bars</option>
            <option value="60">60 bars</option>
            <option value="90">90 bars</option>
            <option value="180">180 bars</option>
            <option value="365">365 bars</option>
          </select>
          <select
            aria-label="Benchmark Instrument"
            value={benchmarkInstId}
            onChange={(e) => {
              setBenchmarkInstId(e.target.value);
              if (selectedAccountId) void loadOverview(selectedAccountId, confidenceLevel, lookbackBars, e.target.value);
            }}
            className="h-9 rounded-md border border-input bg-background px-2 text-xs"
          >
            <option value="">No Benchmark</option>
            {instruments.map((inst) => (
              <option key={inst.id} value={inst.id}>
                Bench: {inst.exchange}:{inst.symbol}
              </option>
            ))}
          </select>
          <Button
            size="sm"
            variant="outline"
            onClick={() => void loadOverview(selectedAccountId)}
            disabled={loading || !selectedAccountId}
          >
            <RefreshCw className="mr-1.5 h-3.5 w-3.5" /> Refresh
          </Button>
          <Button
            size="sm"
            onClick={() => void handleCaptureSnapshot()}
            disabled={!selectedAccountId || busyAction === "snapshot"}
          >
            <Camera className="mr-1.5 h-3.5 w-3.5" /> Capture Snapshot
          </Button>
        </div>
      </div>

      {errorBanner ? (
        <div className="flex items-center gap-2 rounded-md border border-destructive/50 bg-destructive/10 px-4 py-2.5 text-xs text-destructive">
          <ShieldAlert className="h-4 w-4 shrink-0" />
          <span>{errorBanner}</span>
        </div>
      ) : null}
      {noticeBanner ? (
        <div className="flex items-center gap-2 rounded-md border border-emerald-500/40 bg-emerald-500/10 px-4 py-2.5 text-xs text-emerald-300">
          <ShieldCheck className="h-4 w-4 shrink-0" />
          <span>{noticeBanner}</span>
        </div>
      ) : null}

      {accounts.length === 0 && !loading ? (
        <Card>
          <CardHeader>
            <CardTitle className="text-base">No Portfolio Accounts Available</CardTitle>
            <CardDescription>
              Create a paper portfolio account on the Paper Trading tab to inspect live risk intelligence.
            </CardDescription>
          </CardHeader>
        </Card>
      ) : null}

      {overview && intel && metrics && corr && limits && attr ? (
        <>
          {/* 1. Portfolio Health Overview */}
          <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
            <Card>
              <CardHeader className="pb-2">
                <CardDescription>Total Equity ({intel.base_currency})</CardDescription>
                <CardTitle className="font-mono text-lg">
                  {fmtVal(intel.total_equity, ` ${intel.base_currency}`)}
                </CardTitle>
              </CardHeader>
              <CardContent className="text-xs text-muted-foreground">
                Cash: {intel.cash_balance} · Invested: {fmtVal(intel.invested_capital)}
              </CardContent>
            </Card>
            <Card>
              <CardHeader className="pb-2">
                <CardDescription>Exposure &amp; Cash Reserve</CardDescription>
                <CardTitle className="font-mono text-lg">
                  Long {fmtVal(intel.long_exposure_pct, "%")} / Cash {fmtVal(intel.cash_exposure_pct, "%")}
                </CardTitle>
              </CardHeader>
              <CardContent className="text-xs text-muted-foreground">
                1x Cash-Settled Long-Only · Reserved {intel.reserved_cash}
              </CardContent>
            </Card>
            <Card>
              <CardHeader className="pb-2">
                <CardDescription>Concentration (HHI / Effective N)</CardDescription>
                <CardTitle className="font-mono text-lg">
                  {intel.is_empty_portfolio
                    ? "Empty Portfolio"
                    : `${fmtVal(intel.concentration.effective_holdings_count)} eff. holdings`}
                </CardTitle>
              </CardHeader>
              <CardContent className="text-xs text-muted-foreground">
                Holdings: {intel.concentration.holdings_count} · Top-1: {fmtVal(intel.concentration.largest_position_pct, "%")}
              </CardContent>
            </Card>
            <Card>
              <CardHeader className="pb-2">
                <CardDescription>Risk Posture &amp; Freshness</CardDescription>
                <CardTitle className="flex items-center gap-2 text-lg">
                  <Badge variant={riskStatusVariant(limits.overall_status)}>{limits.overall_status}</Badge>
                </CardTitle>
              </CardHeader>
              <CardContent className="text-xs text-muted-foreground">
                As of {intel.as_of_utc.slice(0, 19).replace("T", " ")} UTC
              </CardContent>
            </Card>
          </div>

          {allWarnings.length > 0 ? (
            <Card className="border-amber-500/40 bg-amber-500/5">
              <CardHeader className="pb-2">
                <CardTitle className="flex items-center gap-2 text-sm">
                  <AlertTriangle className="h-4 w-4 text-amber-400" /> Data Quality &amp; Statistical Warnings ({allWarnings.length})
                </CardTitle>
              </CardHeader>
              <CardContent className="space-y-1 text-xs text-muted-foreground">
                {allWarnings.slice(0, 8).map((w, idx) => (
                  <p key={idx}>• {w}</p>
                ))}
              </CardContent>
            </Card>
          ) : null}

          {/* 2. Allocation & Concentration + 3. Advanced Risk Metrics & VaR/CVaR */}
          <div className="grid gap-4 lg:grid-cols-2">
            <Card>
              <CardHeader>
                <CardTitle className="flex items-center gap-2 text-base">
                  <Layers className="h-4 w-4" /> Allocation &amp; Sector Concentration
                </CardTitle>
                <CardDescription>
                  Weights over total equity. Missing sectors remain explicitly marked UNCLASSIFIED.
                </CardDescription>
              </CardHeader>
              <CardContent className="space-y-4">
                {intel.positions.length === 0 ? (
                  <p className="text-xs text-muted-foreground">
                    Empty portfolio — 100% in cash ({intel.cash_balance} {intel.base_currency}).
                  </p>
                ) : (
                  <div className="space-y-2">
                    {intel.positions.map((pos) => {
                      const pctNum = pos.weight_pct_equity ? Math.min(100, Number(pos.weight_pct_equity)) : 0;
                      return (
                        <div key={pos.instrument_id} className="space-y-1 text-xs">
                          <div className="flex justify-between">
                            <span className="font-medium">
                              {pos.exchange}:{pos.symbol} ({pos.sector_label})
                            </span>
                            <span className="font-mono">
                              {fmtVal(pos.weight_pct_equity, "%")} · MV {fmtVal(pos.market_value)}
                            </span>
                          </div>
                          <div className="h-2 w-full overflow-hidden rounded bg-muted">
                            <div
                              className="h-full bg-emerald-500"
                              style={{ width: `${pctNum}%` }}
                            />
                          </div>
                        </div>
                      );
                    })}
                  </div>
                )}
                {intel.allocation_by_sector.length > 0 ? (
                  <div className="border-t border-border pt-3 text-xs">
                    <div className="mb-1.5 font-medium">By Sector</div>
                    <div className="grid grid-cols-2 gap-2">
                      {intel.allocation_by_sector.map((sec) => (
                        <div key={sec.group} className="flex justify-between rounded bg-muted/40 px-2 py-1">
                          <span>{sec.group}</span>
                          <span className="font-mono">{fmtVal(sec.weight_pct_equity, "%")}</span>
                        </div>
                      ))}
                    </div>
                  </div>
                ) : null}
              </CardContent>
            </Card>

            <Card>
              <CardHeader>
                <CardTitle className="flex items-center gap-2 text-base">
                  <Activity className="h-4 w-4" /> Risk Metrics &amp; VaR / CVaR
                </CardTitle>
                <CardDescription>
                  {metrics.estimate_classification} (obs={metrics.observations_count}, min={metrics.min_observations_required}) · Not a forecast.
                </CardDescription>
              </CardHeader>
              <CardContent className="space-y-3 text-xs">
                <div className="grid grid-cols-2 gap-2 sm:grid-cols-3">
                  <div className="rounded border border-border p-2">
                    <div className="text-muted-foreground">Ann. Volatility</div>
                    <div className="font-mono font-semibold">{fmtVal(metrics.annualized_volatility_pct, "%")}</div>
                  </div>
                  <div className="rounded border border-border p-2">
                    <div className="text-muted-foreground">Downside Dev. (Ann)</div>
                    <div className="font-mono font-semibold">{fmtVal(metrics.annualized_downside_deviation_pct, "%")}</div>
                  </div>
                  <div className="rounded border border-border p-2">
                    <div className="text-muted-foreground">Sharpe / Sortino</div>
                    <div className="font-mono font-semibold">
                      {fmtVal(metrics.sharpe_ratio)} / {fmtVal(metrics.sortino_ratio)}
                    </div>
                  </div>
                  <div className="rounded border border-border p-2">
                    <div className="text-muted-foreground">Historical VaR ({metrics.confidence_level})</div>
                    <div className="font-mono font-semibold">
                      {fmtVal(metrics.historical_var_pct, "%")} ({fmtVal(metrics.historical_var_amount)})
                    </div>
                  </div>
                  <div className="rounded border border-border p-2">
                    <div className="text-muted-foreground">CVaR / Expected Shortfall</div>
                    <div className="font-mono font-semibold text-amber-400">
                      {fmtVal(metrics.cvar_pct, "%")} ({fmtVal(metrics.cvar_amount)})
                    </div>
                  </div>
                  <div className="rounded border border-border p-2">
                    <div className="text-muted-foreground">Parametric VaR</div>
                    <div className="font-mono font-semibold">
                      {metrics.parametric_var_valid ? fmtVal(metrics.parametric_var_pct, "%") : "Unavailable"}
                    </div>
                  </div>
                </div>
                <div className="flex flex-wrap gap-3 text-[11px] text-muted-foreground">
                  <span>Max DD: {fmtVal(metrics.max_drawdown_pct, "%")}</span>
                  <span>Duration: {metrics.max_drawdown_duration_bars ?? "Unavailable"} bars</span>
                  <span>Recovery: {metrics.recovery_status}</span>
                  <span>
                    Benchmark ({metrics.benchmark.symbol ?? "None"}): Beta {fmtVal(metrics.benchmark.beta)} · TE{" "}
                    {fmtVal(metrics.benchmark.tracking_error_ann_pct, "%")}
                  </span>
                </div>
                {metrics.normality_warning ? (
                  <p className="text-[11px] text-amber-400">{metrics.normality_warning}</p>
                ) : null}
              </CardContent>
            </Card>
          </div>

          {/* 4. Drawdown & Historical Risk Trends Charts */}
          <div className="grid gap-4 lg:grid-cols-2">
            <Card>
              <CardHeader className="pb-2">
                <CardTitle className="flex items-center gap-2 text-base">
                  <BarChart3 className="h-4 w-4" /> Portfolio Drawdown History
                </CardTitle>
              </CardHeader>
              <CardContent>
                <PortfolioDrawdownSvg points={intel.equity_curve} />
              </CardContent>
            </Card>
            <Card>
              <CardHeader className="pb-2">
                <CardTitle className="flex items-center gap-2 text-base">
                  <Activity className="h-4 w-4" /> Historical Rolling Risk Trends
                </CardTitle>
              </CardHeader>
              <CardContent>
                <RollingRiskSvg points={metrics.rolling_metrics} />
              </CardContent>
            </Card>
          </div>

          {/* 5. Correlation Matrix & Diversification + 6. Risk Attribution */}
          <div className="grid gap-4 lg:grid-cols-2">
            <Card>
              <CardHeader>
                <CardTitle className="flex items-center gap-2 text-base">
                  <GitBranch className="h-4 w-4" /> Correlation &amp; Diversification
                </CardTitle>
                <CardDescription>
                  Status: {corr.status} · Div Ratio: {fmtVal(corr.diversification_ratio)} · Effective Bets:{" "}
                  {fmtVal(corr.effective_uncorrelated_bets)}
                </CardDescription>
              </CardHeader>
              <CardContent className="space-y-3 text-xs">
                {corr.symbols.length === 0 ? (
                  <p className="text-muted-foreground">No positions held for correlation analysis.</p>
                ) : (
                  <div className="overflow-x-auto">
                    <table className="w-full border-collapse text-left font-mono text-[11px]">
                      <thead>
                        <tr className="border-b border-border">
                          <th className="py-1 pr-2">Instrument</th>
                          {corr.symbols.map((s) => (
                            <th key={s} className="px-2 py-1">
                              {s}
                            </th>
                          ))}
                        </tr>
                      </thead>
                      <tbody>
                        {corr.symbols.map((rowSym, rIdx) => (
                          <tr key={rowSym} className="border-b border-border/50">
                            <td className="py-1 pr-2 font-semibold">{rowSym}</td>
                            {corr.correlation_matrix[rIdx]?.map((cell, cIdx) => (
                              <td key={cIdx} className="px-2 py-1">
                                {cell ?? "Unavailable"}
                              </td>
                            ))}
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}
              </CardContent>
            </Card>

            <Card>
              <CardHeader>
                <CardTitle className="flex items-center gap-2 text-base">
                  <Layers className="h-4 w-4" /> Risk Attribution &amp; Correlation Benefit
                </CardTitle>
                <CardDescription>
                  Standalone Vol {fmtVal(attr.correlation_impact.standalone_weighted_volatility_pct, "%")} vs
                  Correlated Vol {fmtVal(attr.correlation_impact.correlated_portfolio_volatility_pct, "%")} (Benefit{" "}
                  {fmtVal(attr.correlation_impact.diversification_benefit_pct, "%")})
                </CardDescription>
              </CardHeader>
              <CardContent className="space-y-2 text-xs">
                {attr.volatility_attribution.length === 0 ? (
                  <p className="text-muted-foreground">
                    Component volatility attribution unavailable until synchronized history meets threshold.
                  </p>
                ) : (
                  <div className="space-y-1.5">
                    {attr.volatility_attribution.map((row) => (
                      <div
                        key={row.instrument_id}
                        className="flex items-center justify-between rounded bg-muted/40 px-2.5 py-1.5"
                      >
                        <span className="font-medium">{row.symbol}</span>
                        <span className="font-mono">
                          MRC {fmtVal(row.marginal_risk_contribution_pct, "%")} · Share{" "}
                          {fmtVal(row.volatility_contribution_share_pct, "%")}
                        </span>
                      </div>
                    ))}
                  </div>
                )}
                {attr.drawdown_attribution.length > 0 ? (
                  <div className="border-t border-border pt-2">
                    <div className="mb-1 font-medium">Drawdown Contribution Drivers</div>
                    {attr.drawdown_attribution.slice(0, 4).map((d) => (
                      <div key={d.instrument_id} className="flex justify-between font-mono text-[11px]">
                        <span>{d.symbol}</span>
                        <span>
                          {d.peak_to_trough_move_pct}% ({d.estimated_drawdown_pnl})
                        </span>
                      </div>
                    ))}
                  </div>
                ) : null}
              </CardContent>
            </Card>
          </div>

          {/* 7. Configurable Portfolio Risk Limits + 8. Stress Testing */}
          <div className="grid gap-4 lg:grid-cols-2">
            <Card>
              <CardHeader className="flex flex-row items-center justify-between space-y-0">
                <div>
                  <CardTitle className="flex items-center gap-2 text-base">
                    <ShieldCheck className="h-4 w-4" /> Risk Limits &amp; Breach History
                  </CardTitle>
                  <CardDescription>
                    v{limits.limit_version} · Fail-closed: {String(limits.fail_closed_on_missing_data)}
                  </CardDescription>
                </div>
                <Button
                  size="sm"
                  variant="outline"
                  onClick={() => void handleEvaluateLimits()}
                  disabled={busyAction === "evaluate-limits"}
                >
                  Evaluate &amp; Log
                </Button>
              </CardHeader>
              <CardContent className="space-y-4 text-xs">
                <div className="space-y-1.5">
                  {limits.checks.map((chk) => (
                    <div
                      key={chk.limit_name}
                      className="flex items-center justify-between rounded border border-border px-2.5 py-1.5"
                    >
                      <div>
                        <div className="font-medium">{chk.limit_name}</div>
                        <div className="text-[11px] text-muted-foreground">{chk.reason}</div>
                      </div>
                      <Badge variant={riskStatusVariant(chk.status)}>{chk.status}</Badge>
                    </div>
                  ))}
                </div>
                <form onSubmit={(e) => void handleSaveLimits(e)} className="grid grid-cols-2 gap-2 border-t border-border pt-3">
                  <label className="space-y-1">
                    <span>Max Instrument</span>
                    <input
                      value={limitMaxInst}
                      onChange={(e) => setLimitMaxInst(e.target.value)}
                      className="h-8 w-full rounded border border-input bg-background px-2 font-mono"
                    />
                  </label>
                  <label className="space-y-1">
                    <span>Max Sector</span>
                    <input
                      value={limitMaxSector}
                      onChange={(e) => setLimitMaxSector(e.target.value)}
                      className="h-8 w-full rounded border border-input bg-background px-2 font-mono"
                    />
                  </label>
                  <label className="space-y-1">
                    <span>Max Drawdown</span>
                    <input
                      value={limitMaxDd}
                      onChange={(e) => setLimitMaxDd(e.target.value)}
                      className="h-8 w-full rounded border border-input bg-background px-2 font-mono"
                    />
                  </label>
                  <label className="space-y-1">
                    <span>Min Cash Reserve</span>
                    <input
                      value={limitMinCash}
                      onChange={(e) => setLimitMinCash(e.target.value)}
                      className="h-8 w-full rounded border border-input bg-background px-2 font-mono"
                    />
                  </label>
                  <label className="space-y-1">
                    <span>Max Volatility</span>
                    <input
                      value={limitMaxVol}
                      onChange={(e) => setLimitMaxVol(e.target.value)}
                      className="h-8 w-full rounded border border-input bg-background px-2 font-mono"
                    />
                  </label>
                  <label className="space-y-1">
                    <span>Reviewer Token (if weakening)</span>
                    <input
                      type="password"
                      value={reviewerToken}
                      onChange={(e) => setReviewerToken(e.target.value)}
                      placeholder="Memory-only"
                      className="h-8 w-full rounded border border-input bg-background px-2"
                    />
                  </label>
                  <div className="col-span-2">
                    <Button type="submit" size="sm" disabled={busyAction === "save-limits"}>
                      Save Portfolio Limits
                    </Button>
                  </div>
                </form>
              </CardContent>
            </Card>

            <Card>
              <CardHeader>
                <CardTitle className="flex items-center gap-2 text-base">
                  <Flame className="h-4 w-4" /> Stress Testing &amp; Scenario Analysis
                </CardTitle>
                <CardDescription>
                  Hypothetical simulations are clearly labeled counterfactual models, not predictions.
                </CardDescription>
              </CardHeader>
              <CardContent className="space-y-4 text-xs">
                <form onSubmit={(e) => void handleRunHypothetical(e)} className="grid grid-cols-3 gap-2">
                  <input
                    aria-label="Hypothetical Scenario Name"
                    value={hypoName}
                    onChange={(e) => setHypoName(e.target.value)}
                    className="col-span-3 h-8 rounded border border-input bg-background px-2"
                  />
                  <input
                    aria-label="Market Shock %"
                    value={hypoMarketShock}
                    onChange={(e) => setHypoMarketShock(e.target.value)}
                    placeholder="Shock %"
                    className="h-8 rounded border border-input bg-background px-2 font-mono"
                  />
                  <input
                    aria-label="Volatility Multiplier"
                    value={hypoVolMult}
                    onChange={(e) => setHypoVolMult(e.target.value)}
                    placeholder="Vol mult"
                    className="h-8 rounded border border-input bg-background px-2 font-mono"
                  />
                  <Button type="submit" size="sm" disabled={busyAction === "hypo"}>
                    Run Simulation
                  </Button>
                </form>

                <form onSubmit={(e) => void handleRunHistorical(e)} className="grid grid-cols-3 gap-2 border-t border-border pt-3">
                  <input
                    aria-label="Historical Scenario Name"
                    value={histName}
                    onChange={(e) => setHistName(e.target.value)}
                    className="col-span-3 h-8 rounded border border-input bg-background px-2"
                  />
                  <input
                    type="date"
                    aria-label="Historical Start Date"
                    value={histStart}
                    onChange={(e) => setHistStart(e.target.value)}
                    className="h-8 rounded border border-input bg-background px-2 font-mono"
                  />
                  <input
                    type="date"
                    aria-label="Historical End Date"
                    value={histEnd}
                    onChange={(e) => setHistEnd(e.target.value)}
                    className="h-8 rounded border border-input bg-background px-2 font-mono"
                  />
                  <Button type="submit" size="sm" variant="outline" disabled={busyAction === "hist"}>
                    Replay Window
                  </Button>
                </form>

                {activeScenarioResult ? (
                  <div className="rounded border border-amber-500/40 bg-amber-500/5 p-3">
                    <div className="flex items-center justify-between font-medium">
                      <span>{activeScenarioResult.scenario_name}</span>
                      <Badge variant="warning">{activeScenarioResult.scenario_kind} SIMULATION</Badge>
                    </div>
                    <div className="mt-1 font-mono">
                      P&amp;L Impact: {fmtVal(activeScenarioResult.estimated_pnl_impact)} (
                      {fmtVal(activeScenarioResult.estimated_equity_impact_pct, "%")})
                    </div>
                  </div>
                ) : null}
              </CardContent>
            </Card>
          </div>

          {/* 9. Immutable Breach/Snapshot Log & Phase 0-8 Engine Integrations */}
          <div className="grid gap-4 lg:grid-cols-2">
            <Card>
              <CardHeader>
                <CardTitle className="text-base">Immutable Breach &amp; Snapshot Audit</CardTitle>
                <CardDescription>
                  Append-only limit breaches ({overview.recent_breaches.length}) &amp; risk snapshots ({overview.recent_snapshots.length}).
                </CardDescription>
              </CardHeader>
              <CardContent className="space-y-2 text-xs">
                {overview.recent_breaches.length === 0 ? (
                  <p className="text-muted-foreground">No recorded portfolio risk breaches.</p>
                ) : (
                  overview.recent_breaches.slice(0, 5).map((b) => (
                    <div key={b.id} className="flex justify-between rounded bg-muted/40 px-2 py-1">
                      <span>{b.limit_name}: {b.reason}</span>
                      <Badge variant={riskStatusVariant(b.status)}>{b.status}</Badge>
                    </div>
                  ))
                )}
              </CardContent>
            </Card>
            <Card>
              <CardHeader>
                <CardTitle className="text-base">Research, Regime &amp; Pre-Trade Integration</CardTitle>
                <CardDescription>
                  Paper sessions: {overview.integrations.paper_sessions_count} · Active strategies:{" "}
                  {overview.integrations.active_strategies.join(", ") || "None"}
                </CardDescription>
              </CardHeader>
              <CardContent className="space-y-1.5 text-xs text-muted-foreground">
                <div>
                  WFO summaries: {overview.integrations.walk_forward_context.length} · Monte Carlo:{" "}
                  {overview.integrations.monte_carlo_context.length} · Regimes:{" "}
                  {overview.integrations.regime_context.length}
                </div>
                <div>
                  Data Quality Events: {overview.integrations.market_data_quality_events.length} · Pre-Trade Policy:{" "}
                  {overview.integrations.pretrade_risk_policy
                    ? String(overview.integrations.pretrade_risk_policy.name)
                    : "Not seeded"}
                </div>
                {attr.limitations.map((lim, i) => (
                  <p key={i} className="text-[11px]">• {lim}</p>
                ))}
              </CardContent>
            </Card>
          </div>
        </>
      ) : null}
    </div>
  );
}
