"use client";

import * as React from "react";
import Link from "next/link";
import {
  Activity,
  ArrowUpRight,
  BarChart3,
  Briefcase,
  CandlestickChart,
  Database,
  FlaskConical,
  Globe2,
  RefreshCw,
  ShieldCheck,
  SlidersHorizontal,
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
  type BackendCheckResult,
  fetchSystemHealth,
  fetchSystemReadiness,
  getApiBaseUrl,
  type HealthReport,
  type ReadinessReport,
} from "@/lib/api";

interface SystemSnapshot {
  health: BackendCheckResult<HealthReport> | null;
  readiness: BackendCheckResult<ReadinessReport> | null;
  loading: boolean;
  lastCheckedAt: string | null;
}

const WORKSPACE_LAUNCHPAD = [
  {
    href: "/paper",
    title: "Paper Trading",
    desc: "Sessions, deterministic OHLC fills, OMS book & reconciliation",
    icon: CandlestickChart,
    accent: "text-emerald-600 dark:text-emerald-400 bg-emerald-500/12",
  },
  {
    href: "/research",
    title: "Research & Backtests",
    desc: "Strategy library, walk-forward validation & Monte Carlo stress lab",
    icon: FlaskConical,
    accent: "text-sky-600 dark:text-sky-400 bg-sky-500/12",
  },
  {
    href: "/risk",
    title: "Risk & Analytics",
    desc: "Verified EOD daily equity curve, VaR/CVaR, drawdowns & stress tests",
    icon: BarChart3,
    accent: "text-rose-600 dark:text-rose-400 bg-rose-500/12",
  },
  {
    href: "/portfolio-construction",
    title: "Portfolio Construction",
    desc: "Minimum-variance, risk parity, MVO, risk budgets & rebalancing",
    icon: SlidersHorizontal,
    accent: "text-violet-600 dark:text-violet-400 bg-violet-500/12",
  },
  {
    href: "/portfolio-lifecycle",
    title: "Portfolio Lifecycle",
    desc: "Allocation approvals, rebalance proposals & paper attribution",
    icon: Briefcase,
    accent: "text-amber-600 dark:text-amber-400 bg-amber-500/12",
  },
  {
    href: "/market-data",
    title: "Market Data",
    desc: "Providers, quality lineage, NSE calendars & corporate actions",
    icon: Database,
    accent: "text-teal-600 dark:text-teal-400 bg-teal-500/12",
  },
  {
    href: "/global-markets",
    title: "Global Markets",
    desc: "Multi-exchange registry, FX valuations & symbol resolution",
    icon: Globe2,
    accent: "text-indigo-600 dark:text-indigo-400 bg-indigo-500/12",
  },
  {
    href: "/governance",
    title: "Governance",
    desc: "Immutable strategy versions, eligibility gates & reviewer audit",
    icon: ShieldCheck,
    accent: "text-emerald-600 dark:text-emerald-400 bg-emerald-500/12",
  },
] as const;

export function SystemStatusPanel() {
  const [state, setState] = React.useState<SystemSnapshot>({
    health: null,
    readiness: null,
    loading: true,
    lastCheckedAt: null,
  });

  const refresh = React.useCallback(async () => {
    setState((prev) => ({ ...prev, loading: true }));
    const [health, readiness] = await Promise.all([
      fetchSystemHealth(),
      fetchSystemReadiness(),
    ]);
    setState({
      health,
      readiness,
      loading: false,
      lastCheckedAt: new Date().toISOString(),
    });
  }, []);

  React.useEffect(() => {
    let active = true;
    void (async () => {
      const [health, readiness] = await Promise.all([
        fetchSystemHealth(),
        fetchSystemReadiness(),
      ]);
      if (!active) return;
      setState({
        health,
        readiness,
        loading: false,
        lastCheckedAt: new Date().toISOString(),
      });
    })();
    return () => {
      active = false;
    };
  }, []);

  const healthData = state.health?.payload?.data ?? null;
  const readinessData = state.readiness?.payload?.data ?? null;
  const dbStatus = readinessData?.dependencies?.database ?? null;

  const healthBadgeVariant = state.loading
    ? "secondary"
    : state.health?.ok
      ? "success"
      : "destructive";

  const readyBadgeVariant = state.loading
    ? "secondary"
    : state.readiness?.ok
      ? "success"
      : dbStatus?.status === "unconfigured"
        ? "warning"
        : "destructive";

  return (
    <div className="space-y-6">
      <div className="relative overflow-hidden rounded-2xl border border-border/80 bg-gradient-to-br from-card via-card to-emerald-500/[0.06] p-5 shadow-sm sm:p-6">
        <div className="flex flex-col gap-4 sm:flex-row sm:items-center sm:justify-between">
          <div className="space-y-1">
            <div className="flex flex-wrap items-center gap-2">
              <span className="inline-flex h-2 w-2 rounded-full bg-emerald-500 shadow-[0_0_8px_rgba(16,185,129,0.8)]" />
              <h2 className="text-xl font-semibold tracking-tight sm:text-2xl">
                System Foundation Status
              </h2>
            </div>
            <p className="text-sm text-muted-foreground">
              Connected to backend at{" "}
              <code className="rounded-md border border-border/70 bg-muted/70 px-1.5 py-0.5 font-mono text-xs text-foreground">
                {getApiBaseUrl()}
              </code>
            </p>
          </div>
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={() => void refresh()}
            disabled={state.loading}
          >
            <RefreshCw
              className={`h-4 w-4 ${state.loading ? "animate-spin" : ""}`}
              aria-hidden="true"
            />
            <span>{state.loading ? "Checking..." : "Refresh status"}</span>
          </Button>
        </div>

        <div className="mt-5 grid gap-4 md:grid-cols-3">
          <Card className="border-t-2 border-t-emerald-500/70">
            <CardHeader>
              <div className="flex items-center justify-between">
                <CardTitle className="flex items-center gap-2">
                  <Activity className="h-4 w-4 text-emerald-500" aria-hidden="true" />
                  <span>Backend Liveness</span>
                </CardTitle>
                <Badge variant={healthBadgeVariant}>
                  {state.loading
                    ? "Checking"
                    : state.health?.ok
                      ? "Healthy"
                      : "Unreachable"}
                </Badge>
              </div>
              <CardDescription>GET /api/v1/health</CardDescription>
            </CardHeader>
            <CardContent className="space-y-2 text-sm">
              {healthData ? (
                <>
                  <div className="flex justify-between gap-2">
                    <span className="text-muted-foreground">Service</span>
                    <span className="font-mono text-xs">{healthData.service}</span>
                  </div>
                  <div className="flex justify-between gap-2">
                    <span className="text-muted-foreground">Environment</span>
                    <span className="font-medium">{healthData.environment}</span>
                  </div>
                  <div className="flex justify-between gap-2">
                    <span className="text-muted-foreground">Version</span>
                    <span className="font-mono text-xs">
                      {state.health?.payload?.meta.version ?? "—"}
                    </span>
                  </div>
                </>
              ) : (
                <p className="text-muted-foreground">
                  {state.loading
                    ? "Querying backend health endpoint..."
                    : state.health?.networkError ??
                      "Backend API is not running locally."}
                </p>
              )}
            </CardContent>
          </Card>

          <Card className="border-t-2 border-t-sky-500/70">
            <CardHeader>
              <div className="flex items-center justify-between">
                <CardTitle className="flex items-center gap-2">
                  <Database className="h-4 w-4 text-sky-500" aria-hidden="true" />
                  <span>PostgreSQL Readiness</span>
                </CardTitle>
                <Badge variant={readyBadgeVariant}>
                  {state.loading
                    ? "Checking"
                    : dbStatus?.status ?? "Offline"}
                </Badge>
              </div>
              <CardDescription>GET /api/v1/ready</CardDescription>
            </CardHeader>
            <CardContent className="space-y-2 text-sm">
              {dbStatus ? (
                <>
                  <div className="flex justify-between gap-2">
                    <span className="text-muted-foreground">Overall</span>
                    <span className="font-mono text-xs font-medium">
                      {readinessData?.status}
                    </span>
                  </div>
                  <p className="text-xs text-muted-foreground">{dbStatus.detail}</p>
                </>
              ) : (
                <p className="text-muted-foreground">
                  {state.loading
                    ? "Checking database readiness..."
                    : state.readiness?.networkError ??
                      "Unable to verify database readiness while backend is offline."}
                </p>
              )}
            </CardContent>
          </Card>

          <Card className="border-t-2 border-t-amber-500/70">
            <CardHeader>
              <div className="flex items-center justify-between">
                <CardTitle className="flex items-center gap-2">
                  <ShieldCheck className="h-4 w-4 text-amber-500" aria-hidden="true" />
                  <span>Execution Safety</span>
                </CardTitle>
                <Badge variant="outline">Simulated</Badge>
              </div>
              <CardDescription>Runtime guardrails</CardDescription>
            </CardHeader>
            <CardContent className="space-y-2 text-sm">
              <div className="flex justify-between gap-2">
                <span className="text-muted-foreground">Trading Mode</span>
                <span className="font-mono text-xs">
                  {healthData?.trading_mode ?? "disabled"}
                </span>
              </div>
              <div className="flex justify-between gap-2">
                <span className="text-muted-foreground">Live Execution</span>
                <span className="font-mono text-xs">
                  {healthData ? String(healthData.live_trading_enabled) : "false"}
                </span>
              </div>
              <p className="text-xs text-muted-foreground">
                Paper trading only; live broker connections are disabled.
              </p>
            </CardContent>
          </Card>
        </div>
        {state.lastCheckedAt ? (
          <p className="mt-3 font-mono text-[11px] text-muted-foreground">
            Last checked: {state.lastCheckedAt}
          </p>
        ) : null}
      </div>

      {/* Quant Workstation Quick Launchpad */}
      <section aria-label="Workspace Launchpad" className="space-y-3">
        <div>
          <h3 className="text-base font-semibold tracking-tight">
            Quant Workstation Modules
          </h3>
        </div>
        <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
          {WORKSPACE_LAUNCHPAD.map(({ href, title, desc, icon: Icon, accent }) => (
            <Link
              key={href}
              href={href}
              className="group flex flex-col justify-between rounded-xl border border-border/80 bg-card/85 p-4 transition-all duration-150 hover:-translate-y-0.5 hover:border-emerald-500/40 hover:shadow-md"
            >
              <div className="flex items-start justify-between gap-2">
                <span
                  className={`inline-flex h-8 w-8 items-center justify-center rounded-lg ${accent}`}
                >
                  <Icon className="h-4 w-4" aria-hidden="true" />
                </span>
                <ArrowUpRight
                  className="h-4 w-4 text-muted-foreground transition-transform duration-150 group-hover:translate-x-0.5 group-hover:-translate-y-0.5 group-hover:text-emerald-500"
                  aria-hidden="true"
                />
              </div>
              <div className="mt-3">
                <div className="text-sm font-semibold tracking-tight group-hover:text-emerald-600 dark:group-hover:text-emerald-400">
                  {title}
                </div>
                <p className="mt-1 text-xs leading-relaxed text-muted-foreground">
                  {desc}
                </p>
              </div>
            </Link>
          ))}
        </div>
      </section>
    </div>
  );
}
