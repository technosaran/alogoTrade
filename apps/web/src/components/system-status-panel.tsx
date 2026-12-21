"use client";

import * as React from "react";
import {
  Activity,
  Database,
  RefreshCw,
  ShieldCheck,
  Terminal,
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

const PLANNED_MODULES = [
  {
    name: "Market Data Ingestion",
    scope: "India (NSE/BSE) & Global normalized OHLCV feeds",
    phase: "Phase 1",
  },
  {
    name: "Quantitative Research & Backtesting",
    scope: "Historical simulation, factor evaluation, statistical diagnostics",
    phase: "Phase 1–2",
  },
  {
    name: "Risk Engine & Portfolio Ledger",
    scope: "Independent pre-trade risk gate and position accounting",
    phase: "Phase 2",
  },
  {
    name: "Paper & Live Execution Adapters",
    scope: "Broker-isolated execution ports (disabled in Phase 0)",
    phase: "Phase 3+",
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
      <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
        <div>
          <h2 className="text-xl font-semibold tracking-tight">
            System Foundation Status
          </h2>
          <p className="text-sm text-muted-foreground">
            Connected to backend at{" "}
            <code className="rounded bg-muted px-1.5 py-0.5 text-xs">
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

      <div className="grid gap-4 md:grid-cols-3">
        <Card>
          <CardHeader>
            <div className="flex items-center justify-between">
              <CardTitle className="flex items-center gap-2">
                <Activity className="h-4 w-4" aria-hidden="true" />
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
                <div className="flex justify-between">
                  <span className="text-muted-foreground">Service</span>
                  <span className="font-mono text-xs">{healthData.service}</span>
                </div>
                <div className="flex justify-between">
                  <span className="text-muted-foreground">Environment</span>
                  <span>{healthData.environment}</span>
                </div>
                <div className="flex justify-between">
                  <span className="text-muted-foreground">Version</span>
                  <span>{state.health?.payload?.meta.version ?? "—"}</span>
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

        <Card>
          <CardHeader>
            <div className="flex items-center justify-between">
              <CardTitle className="flex items-center gap-2">
                <Database className="h-4 w-4" aria-hidden="true" />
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
                <div className="flex justify-between">
                  <span className="text-muted-foreground">Overall</span>
                  <span className="font-medium">{readinessData?.status}</span>
                </div>
                <p className="text-muted-foreground">{dbStatus.detail}</p>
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

        <Card>
          <CardHeader>
            <div className="flex items-center justify-between">
              <CardTitle className="flex items-center gap-2">
                <ShieldCheck className="h-4 w-4" aria-hidden="true" />
                <span>Execution Safety</span>
              </CardTitle>
              <Badge variant="outline">Phase 0</Badge>
            </div>
            <CardDescription>Runtime trading guardrails</CardDescription>
          </CardHeader>
          <CardContent className="space-y-2 text-sm">
            <div className="flex justify-between">
              <span className="text-muted-foreground">Trading Mode</span>
              <span className="font-mono text-xs">
                {healthData?.trading_mode ?? "disabled"}
              </span>
            </div>
            <div className="flex justify-between">
              <span className="text-muted-foreground">Live Execution</span>
              <span className="font-mono text-xs">
                {healthData ? String(healthData.live_trading_enabled) : "false"}
              </span>
            </div>
            <p className="text-xs text-muted-foreground">
              Broker connectivity and order execution are intentionally disabled in Phase 0.
            </p>
          </CardContent>
        </Card>
      </div>

      <Card>
        <CardHeader>
          <div className="flex items-center justify-between">
            <CardTitle className="flex items-center gap-2">
              <Terminal className="h-4 w-4" aria-hidden="true" />
              <span>Phase 1+ Subsystems (Honest Empty State)</span>
            </CardTitle>
            <Badge variant="secondary">Not Implemented</Badge>
          </div>
          <CardDescription>
            No synthetic market prices, simulated PnL, or mock portfolio balances are generated in Phase 0.
          </CardDescription>
        </CardHeader>
        <CardContent>
          <div className="grid gap-3 sm:grid-cols-2">
            {PLANNED_MODULES.map((module) => (
              <div
                key={module.name}
                className="flex flex-col justify-between rounded-lg border border-dashed border-border bg-muted/40 p-4"
              >
                <div className="flex items-start justify-between gap-2">
                  <span className="text-sm font-medium">{module.name}</span>
                  <Badge variant="outline">{module.phase}</Badge>
                </div>
                <p className="mt-1.5 text-xs text-muted-foreground">
                  {module.scope}
                </p>
                <p className="mt-3 text-xs font-medium text-muted-foreground">
                  Status: Awaiting implementation
                </p>
              </div>
            ))}
          </div>
          {state.lastCheckedAt ? (
            <p className="mt-4 text-xs text-muted-foreground">
              Last backend probe: {state.lastCheckedAt}
            </p>
          ) : null}
        </CardContent>
      </Card>
    </div>
  );
}
