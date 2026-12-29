"use client";

import * as React from "react";
import {
  Activity,
  AlertTriangle,
  BarChart3,
  CheckCircle2,
  ClipboardList,
  Database,
  Pause,
  Play,
  RefreshCw,
  ShieldAlert,
  ShieldCheck,
  Square,
  Wallet,
} from "lucide-react";
import { DrawdownChart, EquityCurveChart } from "@/components/research-charts";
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
  type AuditEventItem,
  fetchAccounts,
  fetchAuditEvents,
  fetchInstruments,
  fetchOrders,
  type InstrumentItem,
  type OrderItem,
} from "@/lib/api";
import {
  type BacktestEquityPointItem,
  fetchStrategies,
  type StrategyDefinitionItem,
} from "@/lib/research-api";
import {
  cancelPaperOrder,
  createPaperAccount,
  createPaperSession,
  expirePaperOrder,
  fetchMarketBars,
  fetchMarketDataQuality,
  fetchOrderDetail,
  fetchPaperOperationsReport,
  fetchPaperSessionEvents,
  fetchPaperSessions,
  fetchReconciliationRuns,
  ingestMarketData,
  type MarketDataQualityItem,
  type OhlcvBarItem,
  type OrderDetailItem,
  type PaperOperationsReportItem,
  type PaperSessionEventItem,
  type PaperSessionItem,
  pausePaperSession,
  processPendingSessionBars,
  processSessionBar,
  type ReconciliationRunItem,
  recoverAccountExecutionState,
  resumePaperSession,
  runAccountReconciliation,
  startPaperSession,
  stopPaperSession,
  submitPaperOrder,
} from "@/lib/paper-api";

const TERMINAL_ORDER_STATES = new Set([
  "RISK_REJECTED",
  "FILLED",
  "CANCELLED",
  "EXPIRED",
  "FAILED",
]);

function orderBadgeVariant(
  status: string,
): "success" | "warning" | "destructive" | "secondary" {
  if (status === "FILLED") return "success";
  if (status === "PARTIALLY_FILLED" || status === "ACKNOWLEDGED") return "warning";
  if (status === "RISK_REJECTED" || status === "FAILED" || status === "CANCELLED") {
    return "destructive";
  }
  return "secondary";
}

function sessionBadgeVariant(
  status: string,
): "success" | "warning" | "destructive" | "secondary" {
  if (status === "RUNNING") return "success";
  if (status === "PAUSED") return "warning";
  if (status === "STOPPED") return "destructive";
  return "secondary";
}

function reconciliationBadgeVariant(
  status: string,
): "success" | "warning" | "destructive" {
  if (status === "BALANCED" || status === "RECOVERED") return "success";
  return "destructive";
}

function displayDecimal(value: string | null | undefined, currency?: string): string {
  if (value === null || value === undefined || value === "") {
    return "Unavailable";
  }
  return currency ? `${value} ${currency}` : value;
}

function displayUnitValue(
  value: string | null | undefined,
  suffix: string,
  fallback = "Unavailable",
): string {
  if (value === null || value === undefined || value === "") {
    return fallback;
  }
  return `${value}${suffix}`;
}

export function PaperTradingWorkspace() {
  const [loading, setLoading] = React.useState(true);
  const [busyAction, setBusyAction] = React.useState<string | null>(null);
  const [errorBanner, setErrorBanner] = React.useState<string | null>(null);
  const [noticeBanner, setNoticeBanner] = React.useState<string | null>(null);

  const [accounts, setAccounts] = React.useState<AccountSnapshotItem[]>([]);
  const [selectedAccountId, setSelectedAccountId] = React.useState<string>("");
  const [instruments, setInstruments] = React.useState<InstrumentItem[]>([]);
  const [strategies, setStrategies] = React.useState<StrategyDefinitionItem[]>([]);
  const [sessions, setSessions] = React.useState<PaperSessionItem[]>([]);
  const [selectedSessionId, setSelectedSessionId] = React.useState<string>("");
  const [sessionEvents, setSessionEvents] = React.useState<PaperSessionEventItem[]>([]);
  const [sessionDetailError, setSessionDetailError] = React.useState<string | null>(null);
  const [availableBars, setAvailableBars] = React.useState<OhlcvBarItem[]>([]);
  const [orders, setOrders] = React.useState<OrderItem[]>([]);
  const [selectedOrderDetail, setSelectedOrderDetail] = React.useState<OrderDetailItem | null>(
    null,
  );
  const [reconciliationRuns, setReconciliationRuns] = React.useState<ReconciliationRunItem[]>([]);
  const [auditEvents, setAuditEvents] = React.useState<AuditEventItem[]>([]);
  const [opsReport, setOpsReport] = React.useState<PaperOperationsReportItem | null>(null);
  const [opsReportError, setOpsReportError] = React.useState<string | null>(null);
  const [marketQuality, setMarketQuality] = React.useState<MarketDataQualityItem | null>(null);
  const [marketQualityError, setMarketQualityError] = React.useState<string | null>(null);
  const [reportTab, setReportTab] = React.useState<
    "daily" | "strategy" | "execution" | "risk" | "warnings"
  >("daily");

  // Market data ingestion inputs
  const [mdInstrumentId, setMdInstrumentId] = React.useState("");
  const [mdProvider, setMdProvider] = React.useState<"csv" | "stooq_eod">("csv");
  const [mdTimeframe, setMdTimeframe] = React.useState("1d");
  const [mdCsvText, setMdCsvText] = React.useState(
    "timestamp,open,high,low,close,volume\n2026-12-22T09:15:00Z,100.00,103.00,99.50,102.00,15000",
  );
  const [mdStooqSymbol, setMdStooqSymbol] = React.useState("");

  // Account creation form
  const [newAcctName, setNewAcctName] = React.useState("Paper Primary INR");
  const [newAcctCurrency, setNewAcctCurrency] = React.useState("INR");
  const [newAcctCash, setNewAcctCash] = React.useState("100000.00");
  const [newAcctTz, setNewAcctTz] = React.useState("Asia/Kolkata");

  // Session creation form
  const [sessName, setSessName] = React.useState("Paper Session 1");
  const [sessInstrumentId, setSessInstrumentId] = React.useState("");
  const [sessStrategyId, setSessStrategyId] = React.useState("manual-paper");
  const [sessTimeframe, setSessTimeframe] = React.useState("1d");
  const [sessSlippageBps, setSessSlippageBps] = React.useState("5");
  const [sessParticipationRate, setSessParticipationRate] = React.useState("0.10");
  const [sessGapPolicy, setSessGapPolicy] = React.useState<
    "REJECT_INCOMPLETE" | "ALLOW_GAPS_EXPLICIT"
  >("REJECT_INCOMPLETE");

  // Bar processor manual inputs
  const [selectedBarId, setSelectedBarId] = React.useState<string>("");
  const [barEvalAsOfUtc, setBarEvalAsOfUtc] = React.useState<string>("");

  // Order submission form
  const [orderInstrumentId, setOrderInstrumentId] = React.useState("");
  const [orderSessionId, setOrderSessionId] = React.useState("");
  const [orderSide, setOrderSide] = React.useState<"BUY" | "SELL">("BUY");
  const [orderType, setOrderType] = React.useState<"MARKET" | "LIMIT" | "STOP" | "STOP_LIMIT">(
    "LIMIT",
  );
  const [orderTif, setOrderTif] = React.useState<"DAY" | "GTC" | "IOC">("DAY");
  const [orderQty, setOrderQty] = React.useState("5");
  const [orderLimitPrice, setOrderLimitPrice] = React.useState("100.00");
  const [orderStopPrice, setOrderStopPrice] = React.useState("");
  const [orderSimulateFill, setOrderSimulateFill] = React.useState(false);
  const [orderIdempotencyKey, setOrderIdempotencyKey] = React.useState(
    () => `paper-web-${Date.now()}`,
  );

  const applyWorkspaceSnapshot = React.useCallback(
    async (
      acctRes: Awaited<ReturnType<typeof fetchAccounts>>,
      instRes: Awaited<ReturnType<typeof fetchInstruments>>,
      stratRes: Awaited<ReturnType<typeof fetchStrategies>>,
      sessRes: Awaited<ReturnType<typeof fetchPaperSessions>>,
      ordRes: Awaited<ReturnType<typeof fetchOrders>>,
      recRes: Awaited<ReturnType<typeof fetchReconciliationRuns>>,
      auditRes: Awaited<ReturnType<typeof fetchAuditEvents>>,
    ) => {
      const failedCalls = [acctRes, instRes, stratRes, sessRes, ordRes, recRes, auditRes].filter(
        (r) => !r.ok,
      );
      if (failedCalls.length > 0) {
        const first = failedCalls[0];
        setErrorBanner(
          first.payload?.error?.message ??
            first.networkError ??
            `Workspace request failed (HTTP ${first.httpStatus ?? "unknown"}).`,
        );
      } else {
        setErrorBanner(null);
      }

      const acctList = acctRes.payload?.data ?? [];
      const instList = instRes.payload?.data ?? [];
      const sessList = sessRes.payload?.data ?? [];

      setAccounts(acctList);
      setInstruments(instList);
      setStrategies(stratRes.payload?.data ?? []);
      setSessions(sessList);
      setOrders(ordRes.payload?.data ?? []);
      setReconciliationRuns(recRes.payload?.data ?? []);
      setAuditEvents(auditRes.payload?.data ?? []);

      setSelectedAccountId((prev) => prev || acctList[0]?.account_id || "");
      setSessInstrumentId((prev) => prev || instList[0]?.id || "");
      setOrderInstrumentId((prev) => prev || instList[0]?.id || "");
      setMdInstrumentId((prev) => prev || instList[0]?.id || "");
      setSelectedSessionId((prev) => prev || sessList[0]?.id || "");
      setLoading(false);
    },
    [],
  );

  const loadWorkspace = React.useCallback(async () => {
    setLoading(true);
    const results = await Promise.all([
      fetchAccounts(),
      fetchInstruments(),
      fetchStrategies(),
      fetchPaperSessions(),
      fetchOrders(),
      fetchReconciliationRuns(),
      fetchAuditEvents(),
    ]);
    await applyWorkspaceSnapshot(...results);
  }, [applyWorkspaceSnapshot]);

  React.useEffect(() => {
    let active = true;
    void (async () => {
      const results = await Promise.all([
        fetchAccounts(),
        fetchInstruments(),
        fetchStrategies(),
        fetchPaperSessions(),
        fetchOrders(),
        fetchReconciliationRuns(),
        fetchAuditEvents(),
      ]);
      if (!active) return;
      await applyWorkspaceSnapshot(...results);
    })();
    return () => {
      active = false;
    };
  }, [applyWorkspaceSnapshot]);

  const selectedAccount = React.useMemo(
    () => accounts.find((a) => a.account_id === selectedAccountId) ?? accounts[0] ?? null,
    [accounts, selectedAccountId],
  );

  const selectedSession = React.useMemo(
    () => sessions.find((s) => s.id === selectedSessionId) ?? sessions[0] ?? null,
    [sessions, selectedSessionId],
  );

  React.useEffect(() => {
    if (!selectedAccount) {
      return;
    }
    let active = true;
    void (async () => {
      const repRes = await fetchPaperOperationsReport(selectedAccount.account_id);
      if (!active) return;
      const d = repRes.payload?.data;
      if (repRes.ok && d && !Array.isArray(d)) {
        setOpsReport(d);
        setOpsReportError(null);
      } else {
        setOpsReportError(
          repRes.payload?.error?.message ??
            repRes.networkError ??
            "Failed to load operations report; displayed report data may be stale.",
        );
      }
    })();
    return () => {
      active = false;
    };
  }, [selectedAccount]);

  React.useEffect(() => {
    if (!mdInstrumentId) {
      return;
    }
    let active = true;
    void (async () => {
      const mqRes = await fetchMarketDataQuality(mdInstrumentId, mdTimeframe);
      if (!active) return;
      const d = mqRes.payload?.data;
      if (mqRes.ok && d && !Array.isArray(d)) {
        setMarketQuality(d);
        setMarketQualityError(null);
      } else {
        setMarketQuality(null);
        setMarketQualityError(
          mqRes.payload?.error?.message ??
            mqRes.networkError ??
            "Unable to inspect market-data quality.",
        );
      }
    })();
    return () => {
      active = false;
    };
  }, [mdInstrumentId, mdTimeframe]);

  React.useEffect(() => {
    if (!selectedSession) {
      return;
    }
    let active = true;
    void (async () => {
      const [evtRes, barRes] = await Promise.all([
        fetchPaperSessionEvents(selectedSession.id),
        fetchMarketBars(selectedSession.instrument_id, selectedSession.timeframe),
      ]);
      if (!active) return;
      const failedSub = [evtRes, barRes].find((r) => !r.ok);
      if (failedSub) {
        setSessionDetailError(
          failedSub.payload?.error?.message ??
            failedSub.networkError ??
            "Failed to load session events or market bars.",
        );
      } else {
        setSessionDetailError(null);
      }
      setSessionEvents(evtRes.payload?.data ?? []);
      const bars = barRes.payload?.data ?? [];
      setAvailableBars(bars);
      if (bars.length > 0 && !selectedBarId) {
        setSelectedBarId(String(bars[0].id));
      }
    })();
    return () => {
      active = false;
    };
  }, [selectedSession, selectedBarId]);

  const activeOpsReport = React.useMemo(
    () =>
      opsReport && selectedAccount && opsReport.account_id === selectedAccount.account_id
        ? opsReport
        : null,
    [opsReport, selectedAccount],
  );

  const activeMarketQuality = React.useMemo(
    () =>
      marketQuality &&
      marketQuality.instrument_id === mdInstrumentId &&
      marketQuality.timeframe === mdTimeframe
        ? marketQuality
        : null,
    [marketQuality, mdInstrumentId, mdTimeframe],
  );

  const accountOrders = React.useMemo(() => {
    if (!selectedAccount) return orders;
    return orders.filter((o) => o.account_id === selectedAccount.account_id);
  }, [orders, selectedAccount]);

  const pendingOrders = React.useMemo(
    () => accountOrders.filter((o) => !TERMINAL_ORDER_STATES.has(o.status)),
    [accountOrders],
  );

  const accountSessions = React.useMemo(() => {
    if (!selectedAccount) return sessions;
    return sessions.filter((s) => s.account_id === selectedAccount.account_id);
  }, [sessions, selectedAccount]);

  const activeSessionsCount = React.useMemo(
    () => accountSessions.filter((s) => s.status === "RUNNING").length,
    [accountSessions],
  );

  const accountReconciliations = React.useMemo(() => {
    if (!selectedAccount) return reconciliationRuns;
    return reconciliationRuns.filter((r) => r.account_id === selectedAccount.account_id);
  }, [reconciliationRuns, selectedAccount]);

  const latestReconciliation = React.useMemo(
    () => accountReconciliations[0] ?? null,
    [accountReconciliations],
  );

  const highSeverityWarnings = React.useMemo(
    () => (activeOpsReport?.data_quality_warnings ?? []).filter((w) => w.severity === "HIGH"),
    [activeOpsReport],
  );

  const instrumentMap = React.useMemo(() => {
    const map = new Map<string, InstrumentItem>();
    for (const inst of instruments) {
      map.set(inst.id, inst);
    }
    return map;
  }, [instruments]);

  const runAction = async (
    label: string,
    fn: () => Promise<{ ok: boolean; errorMsg?: string; notice?: string }>,
  ) => {
    setBusyAction(label);
    setErrorBanner(null);
    setNoticeBanner(null);
    try {
      const outcome = await fn();
      if (!outcome.ok) {
        setErrorBanner(outcome.errorMsg ?? `${label} failed.`);
      } else if (outcome.notice) {
        setNoticeBanner(outcome.notice);
      }
      await loadWorkspace();
      if (selectedSession) {
        const evtRes = await fetchPaperSessionEvents(selectedSession.id);
        setSessionEvents(evtRes.payload?.data ?? []);
      }
      if (selectedAccount) {
        const repRes = await fetchPaperOperationsReport(selectedAccount.account_id);
        const repData = repRes.payload?.data;
        if (repRes.ok && repData && !Array.isArray(repData)) {
          setOpsReport(repData);
          setOpsReportError(null);
        } else {
          setOpsReportError(
            repRes.payload?.error?.message ??
              repRes.networkError ??
              "Failed to refresh operations report; displayed data may be stale.",
          );
        }
      }
      if (mdInstrumentId) {
        const mqRes = await fetchMarketDataQuality(mdInstrumentId, mdTimeframe);
        const mqData = mqRes.payload?.data;
        if (mqRes.ok && mqData && !Array.isArray(mqData)) {
          setMarketQuality(mqData);
          setMarketQualityError(null);
        } else {
          setMarketQuality(null);
          setMarketQualityError(
            mqRes.payload?.error?.message ??
              mqRes.networkError ??
              "Failed to refresh market-data quality.",
          );
        }
      }
    } finally {
      setBusyAction(null);
    }
  };

  const handleIngestMarketData = (e: React.FormEvent) => {
    e.preventDefault();
    if (!mdInstrumentId) {
      setErrorBanner("Select an instrument before ingesting market data.");
      return;
    }
    void runAction("Ingest Market Data", async () => {
      const res = await ingestMarketData({
        instrument_id: mdInstrumentId,
        provider: mdProvider,
        timeframe: mdTimeframe,
        csv_text: mdProvider === "csv" ? mdCsvText : undefined,
        stooq_symbol: mdProvider === "stooq_eod" ? mdStooqSymbol : undefined,
      });
      if (!res.ok || !res.payload?.data) {
        return {
          ok: false,
          errorMsg:
            res.payload?.error?.message ?? res.networkError ?? "Market data ingestion failed.",
        };
      }
      const sum = res.payload.data;
      return {
        ok: true,
        notice: `Ingested ${sum.bars_inserted} bar(s) (${sum.bars_skipped} skipped) from ${sum.provider}${sum.is_delayed ? ` [Delayed ${sum.delay_minutes}m]` : ""}.`,
      };
    });
  };

  const handleCreateAccount = (e: React.FormEvent) => {
    e.preventDefault();
    void runAction("Create Account", async () => {
      const res = await createPaperAccount({
        name: newAcctName,
        base_currency: newAcctCurrency,
        initial_cash: newAcctCash,
        reporting_timezone: newAcctTz,
      });
      if (!res.ok || !res.payload?.data) {
        return {
          ok: false,
          errorMsg: res.payload?.error?.message ?? res.networkError ?? "Failed to create account.",
        };
      }
      setSelectedAccountId(res.payload.data.account_id);
      return { ok: true, notice: `Created paper account '${res.payload.data.name}'.` };
    });
  };

  const handleCreateSession = (e: React.FormEvent) => {
    e.preventDefault();
    if (!selectedAccount || !sessInstrumentId) {
      setErrorBanner("Select an account and an instrument before creating a session.");
      return;
    }
    void runAction("Create Session", async () => {
      const res = await createPaperSession({
        name: sessName,
        account_id: selectedAccount.account_id,
        instrument_id: sessInstrumentId,
        strategy_id: sessStrategyId,
        timeframe: sessTimeframe,
        slippage_bps: sessSlippageBps,
        max_participation_rate: sessParticipationRate,
        gap_policy: sessGapPolicy,
      });
      if (!res.ok || !res.payload?.data) {
        return {
          ok: false,
          errorMsg: res.payload?.error?.message ?? res.networkError ?? "Failed to create session.",
        };
      }
      setSelectedSessionId(res.payload.data.id);
      setOrderSessionId(res.payload.data.id);
      return { ok: true, notice: `Created paper session '${res.payload.data.name}'.` };
    });
  };

  const handleSubmitOrder = (e: React.FormEvent) => {
    e.preventDefault();
    if (!selectedAccount || !orderInstrumentId) {
      setErrorBanner("Select a paper account and instrument to submit an order.");
      return;
    }
    const needLimit = orderType === "LIMIT" || orderType === "STOP_LIMIT";
    const needStop = orderType === "STOP" || orderType === "STOP_LIMIT";
    void runAction("Submit Paper Order", async () => {
      const res = await submitPaperOrder(orderIdempotencyKey, {
        account_id: selectedAccount.account_id,
        instrument_id: orderInstrumentId,
        paper_session_id: orderSessionId || null,
        side: orderSide,
        order_type: orderType,
        time_in_force: orderTif,
        quantity: orderQty,
        limit_price: needLimit && orderLimitPrice ? orderLimitPrice : null,
        stop_price: needStop && orderStopPrice ? orderStopPrice : null,
        reference_timeframe: selectedSession?.timeframe ?? sessTimeframe,
        simulate_fill: orderSimulateFill,
      });
      if (!res.ok || !res.payload?.data) {
        return {
          ok: false,
          errorMsg: res.payload?.error?.message ?? res.networkError ?? "Order submission failed.",
        };
      }
      const created = res.payload.data;
      setOrderIdempotencyKey(`paper-web-${Date.now()}`);
      const detailRes = await fetchOrderDetail(created.id);
      if (detailRes.ok && detailRes.payload?.data) {
        setSelectedOrderDetail(detailRes.payload.data);
      }
      return {
        ok: true,
        notice: `Order ${created.client_order_id} status: ${created.status}${
          created.rejection_reason ? ` (${created.rejection_reason})` : ""
        }.`,
      };
    });
  };

  const handleInspectOrder = async (orderId: string) => {
    setErrorBanner(null);
    const res = await fetchOrderDetail(orderId);
    if (!res.ok || !res.payload?.data) {
      setErrorBanner(
        res.payload?.error?.message ?? res.networkError ?? "Failed to load order details.",
      );
      return;
    }
    setSelectedOrderDetail(res.payload.data);
  };

  return (
    <div className="space-y-8">
      <div className="relative overflow-hidden rounded-2xl border border-border/80 bg-gradient-to-br from-card via-card to-emerald-500/[0.06] p-5 shadow-sm sm:p-6">
        <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
          <div>
            <div className="flex flex-wrap items-center gap-2.5">
              <h2 className="text-2xl font-semibold tracking-tight">
                Paper Trading
              </h2>
              <Badge variant="success">Paper Mode · Live Off</Badge>
            </div>
            <p className="mt-1 text-sm text-muted-foreground">
              Sessions, OHLC execution, OMS order book, and ledger reconciliation.
            </p>
          </div>
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={() => void loadWorkspace()}
            disabled={loading || busyAction !== null}
          >
            <RefreshCw className={`h-4 w-4 ${loading ? "animate-spin" : ""}`} />
            <span>{loading ? "Refreshing..." : "Refresh Workspace"}</span>
          </Button>
        </div>
      </div>

      {errorBanner && (
        <div
          role="alert"
          className="flex items-start gap-2 rounded-md border border-destructive/50 bg-destructive/10 px-4 py-3 text-sm text-destructive"
        >
          <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
          <span>{errorBanner}</span>
        </div>
      )}

      {noticeBanner && (
        <div
          role="status"
          className="flex items-start gap-2 rounded-md border border-emerald-500/40 bg-emerald-500/10 px-4 py-3 text-sm text-emerald-700 dark:text-emerald-300"
        >
          <CheckCircle2 className="mt-0.5 h-4 w-4 shrink-0" />
          <span className="break-words">{noticeBanner}</span>
        </div>
      )}

      {(highSeverityWarnings.length > 0 ||
        (latestReconciliation && latestReconciliation.discrepancy_count > 0)) && (
        <div
          role="alert"
          className="space-y-1.5 rounded-md border border-amber-500/50 bg-amber-500/10 px-4 py-3 text-xs text-amber-900 dark:text-amber-200"
        >
          <div className="flex flex-wrap items-center justify-between gap-2 font-semibold">
            <span className="flex items-center gap-1.5">
              <AlertTriangle className="h-4 w-4 shrink-0" />
              <span>
                Active Operational / Risk Alerts (
                {highSeverityWarnings.length || latestReconciliation?.discrepancy_count || 0})
              </span>
            </span>
            <Button
              type="button"
              size="sm"
              variant="outline"
              onClick={() => setReportTab("warnings")}
            >
              Inspect Warnings
            </Button>
          </div>
          {highSeverityWarnings.slice(0, 3).map((w, idx) => (
            <div key={`${w.category}-top-${idx}`} className="break-words">
              <strong>[{w.category}]</strong> {w.message}
            </div>
          ))}
        </div>
      )}

      {/* 1. PAPER TRADING DASHBOARD */}
      <section aria-label="Paper Trading Dashboard" className="space-y-4">
        <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
          <h3 className="flex items-center gap-2 text-lg font-semibold">
            <Wallet className="h-5 w-5" />
            <span>Account & Portfolio Overview</span>
          </h3>
          {accounts.length > 0 && (
            <div className="flex items-center gap-2 text-sm">
              <label htmlFor="account-select" className="text-muted-foreground">
                Paper Account:
              </label>
              <select
                id="account-select"
                className="rounded-md border border-border bg-background px-2.5 py-1.5 text-sm"
                value={selectedAccount?.account_id ?? ""}
                onChange={(e) => setSelectedAccountId(e.target.value)}
              >
                {accounts.map((a) => (
                  <option key={a.account_id} value={a.account_id}>
                    {a.name} ({a.base_currency})
                  </option>
                ))}
              </select>
            </div>
          )}
        </div>

        {selectedAccount ? (
          <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
            <Card className="border-t-2 border-t-sky-500/70">
              <CardHeader className="pb-2">
                <CardDescription>Cash & Available Buying Power</CardDescription>
                <CardTitle className="font-mono text-2xl font-semibold tracking-tight">
                  {displayDecimal(selectedAccount.cash_balance, selectedAccount.base_currency)}
                </CardTitle>
              </CardHeader>
              <CardContent className="space-y-1.5 text-xs text-muted-foreground">
                <div className="flex items-center justify-between">
                  <span>Available Cash</span>
                  <span className="font-mono font-medium text-foreground">
                    {displayDecimal(selectedAccount.available_cash, selectedAccount.base_currency)}
                  </span>
                </div>
                <div className="flex items-center justify-between">
                  <span>Reserved Cash</span>
                  <span className="font-mono font-medium text-foreground">
                    {displayDecimal(selectedAccount.reserved_cash, selectedAccount.base_currency)}
                  </span>
                </div>
              </CardContent>
            </Card>

            <Card className="border-t-2 border-t-emerald-500/70">
              <CardHeader className="pb-2">
                <CardDescription>Account Equity & P&amp;L</CardDescription>
                <CardTitle className="font-mono text-2xl font-semibold tracking-tight">
                  {displayDecimal(selectedAccount.equity_value, selectedAccount.base_currency)}
                </CardTitle>
              </CardHeader>
              <CardContent className="space-y-1.5 text-xs text-muted-foreground">
                <div className="flex items-center justify-between">
                  <span>Realized P&amp;L</span>
                  <span
                    className={`font-mono font-semibold ${
                      Number(selectedAccount.realized_pnl) > 0
                        ? "text-emerald-600 dark:text-emerald-400"
                        : Number(selectedAccount.realized_pnl) < 0
                          ? "text-rose-600 dark:text-rose-400"
                          : "text-foreground"
                    }`}
                  >
                    {displayDecimal(selectedAccount.realized_pnl, selectedAccount.base_currency)}
                  </span>
                </div>
                <div className="flex items-center justify-between">
                  <span>Unrealized P&amp;L</span>
                  <span
                    className={`font-mono font-semibold ${
                      selectedAccount.unrealized_pnl && Number(selectedAccount.unrealized_pnl) > 0
                        ? "text-emerald-600 dark:text-emerald-400"
                        : selectedAccount.unrealized_pnl && Number(selectedAccount.unrealized_pnl) < 0
                          ? "text-rose-600 dark:text-rose-400"
                          : "text-foreground"
                    }`}
                  >
                    {displayDecimal(selectedAccount.unrealized_pnl, selectedAccount.base_currency)}
                  </span>
                </div>
              </CardContent>
            </Card>

            <Card className="border-t-2 border-t-violet-500/70">
              <CardHeader className="pb-2">
                <CardDescription>Execution Activity Summary</CardDescription>
                <CardTitle className="font-mono text-2xl font-semibold tracking-tight">
                  {activeSessionsCount} Running Sessions
                </CardTitle>
              </CardHeader>
              <CardContent className="space-y-1.5 text-xs text-muted-foreground">
                <div className="flex items-center justify-between">
                  <span>Pending / Active Orders</span>
                  <span className="font-mono font-medium text-foreground">
                    {pendingOrders.length}
                  </span>
                </div>
                <div className="flex items-center justify-between">
                  <span>Held Positions</span>
                  <span className="font-mono font-medium text-foreground">
                    {selectedAccount.positions.filter((p) => Number(p.quantity) > 0).length}
                  </span>
                </div>
              </CardContent>
            </Card>
          </div>
        ) : (
          <Card>
            <CardHeader>
              <CardTitle className="text-base">No Paper Trading Account Found</CardTitle>
              <CardDescription>
                Create a paper portfolio account to begin.
              </CardDescription>
            </CardHeader>
            <CardContent>
              <form onSubmit={handleCreateAccount} className="grid gap-3 sm:grid-cols-4">
                <input
                  aria-label="Account Name"
                  className="rounded-md border border-border bg-background px-3 py-2 text-sm"
                  value={newAcctName}
                  onChange={(e) => setNewAcctName(e.target.value)}
                  required
                />
                <input
                  aria-label="Base Currency"
                  className="rounded-md border border-border bg-background px-3 py-2 text-sm"
                  value={newAcctCurrency}
                  maxLength={3}
                  onChange={(e) => setNewAcctCurrency(e.target.value.toUpperCase())}
                  required
                />
                <input
                  aria-label="Initial Cash"
                  className="rounded-md border border-border bg-background px-3 py-2 text-sm"
                  value={newAcctCash}
                  onChange={(e) => setNewAcctCash(e.target.value)}
                  required
                />
                <input
                  aria-label="Reporting Timezone"
                  className="rounded-md border border-border bg-background px-3 py-2 text-sm"
                  value={newAcctTz}
                  onChange={(e) => setNewAcctTz(e.target.value)}
                  required
                />
                <div className="sm:col-span-4">
                  <Button type="submit" disabled={busyAction !== null}>
                    Create Paper Account
                  </Button>
                </div>
              </form>
            </CardContent>
          </Card>
        )}

        {selectedAccount && selectedAccount.positions.length > 0 && (
          <Card>
            <CardHeader className="pb-2">
              <CardTitle className="text-base">Open & Settled Positions</CardTitle>
            </CardHeader>
            <CardContent className="overflow-x-auto">
              <table className="w-full text-left text-xs">
                <thead>
                  <tr className="border-b border-border text-muted-foreground">
                    <th className="py-2 pr-4">Instrument</th>
                    <th className="py-2 pr-4">Currency</th>
                    <th className="py-2 pr-4">Quantity</th>
                    <th className="py-2 pr-4">Avg Entry</th>
                    <th className="py-2 pr-4">Latest Bar Close</th>
                    <th className="py-2 pr-4">Realized P&amp;L</th>
                    <th className="py-2">Unrealized P&amp;L</th>
                  </tr>
                </thead>
                <tbody>
                  {selectedAccount.positions.map((pos) => {
                    const isCurrencyMismatch = pos.currency !== selectedAccount.base_currency;
                    return (
                      <tr key={pos.instrument_id} className="border-b border-border/50">
                        <td className="py-2 pr-4 font-medium">
                          {pos.exchange}:{pos.symbol}
                        </td>
                        <td className="py-2 pr-4 font-mono">
                          <span className={isCurrencyMismatch ? "font-semibold text-destructive" : ""}>
                            {pos.currency}
                          </span>
                        </td>
                        <td className="py-2 pr-4 font-mono">{pos.quantity}</td>
                        <td className="py-2 pr-4 font-mono">{pos.avg_entry_price}</td>
                        <td className="py-2 pr-4 font-mono">
                          {pos.latest_close ?? "Unavailable"}
                        </td>
                        <td className="py-2 pr-4 font-mono">{pos.realized_pnl}</td>
                        <td className="py-2 font-mono">{pos.unrealized_pnl ?? "Unavailable"}</td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </CardContent>
          </Card>
        )}

        {selectedAccount && activeOpsReport && (
          <div className="grid gap-4 lg:grid-cols-3">
            <Card className="lg:col-span-2">
              <CardHeader className="pb-2">
                <div className="flex items-center justify-between gap-2">
                  <CardTitle className="text-base">
                    Paper Portfolio Equity &amp; Drawdown
                  </CardTitle>
                  <Badge variant="outline">
                    Max DD: {displayUnitValue(activeOpsReport.max_drawdown_pct, "%")} (Current{" "}
                    {displayUnitValue(activeOpsReport.current_drawdown_pct, "%")})
                  </Badge>
                </div>
                <CardDescription>
                  Marked from ledger cash &amp; OHLCV closes ({activeOpsReport.reporting_timezone}).
                </CardDescription>
              </CardHeader>
              <CardContent className="grid gap-4 sm:grid-cols-2">
                {(() => {
                  const chartPts: BacktestEquityPointItem[] = activeOpsReport.equity_curve.map(
                    (pt, idx) => ({
                      bar_index: idx,
                      bar_timestamp: pt.timestamp,
                      position_quantity: "0",
                      cash_balance: pt.cash_balance,
                      market_value: pt.market_value,
                      equity: pt.equity,
                      drawdown_amount: pt.drawdown_amount,
                      drawdown_pct: pt.drawdown_pct,
                      daily_realized_pnl: "0",
                    }),
                  );
                  return (
                    <>
                      <EquityCurveChart points={chartPts} title="Paper Account Equity Curve" />
                      <DrawdownChart points={chartPts} />
                    </>
                  );
                })()}
              </CardContent>
            </Card>

            <Card>
              <CardHeader className="pb-2">
                <div className="flex items-center justify-between gap-2">
                  <CardTitle className="flex items-center gap-2 text-base">
                    <ShieldAlert className="h-4 w-4" />
                    <span>Risk &amp; Exposure Limits</span>
                  </CardTitle>
                  <Badge
                    variant={
                      activeOpsReport.risk_status.kill_switch_enabled ||
                      activeOpsReport.risk_status.daily_loss_breached
                        ? "destructive"
                        : "success"
                    }
                  >
                    {activeOpsReport.risk_status.kill_switch_enabled
                      ? "KILL SWITCH ACTIVE"
                      : activeOpsReport.risk_status.daily_loss_breached
                        ? "DAILY LOSS HALTED"
                        : "WITHIN LIMITS"}
                  </Badge>
                </div>
                <CardDescription>
                  1x long-only cash constraints • Session date{" "}
                  {activeOpsReport.risk_status.trading_date} (
                  {activeOpsReport.risk_status.reporting_timezone})
                </CardDescription>
              </CardHeader>
              <CardContent className="space-y-2 text-xs">
                <div className="flex justify-between">
                  <span className="text-muted-foreground">Today Realized P&amp;L</span>
                  <span className="font-mono">
                    {displayDecimal(
                      activeOpsReport.risk_status.today_realized_pnl,
                      activeOpsReport.base_currency,
                    )}
                  </span>
                </div>
                <div className="flex justify-between">
                  <span className="text-muted-foreground">Daily Loss Headroom</span>
                  <span className="font-mono">
                    {displayDecimal(
                      activeOpsReport.risk_status.daily_loss_remaining,
                      activeOpsReport.base_currency,
                    )}{" "}
                    /{" "}
                    {displayDecimal(
                      activeOpsReport.risk_status.daily_loss_limit,
                      activeOpsReport.base_currency,
                    )}
                  </span>
                </div>
                <div className="flex justify-between gap-2">
                  <span className="text-muted-foreground">Gross Exposure</span>
                  <span className="font-mono text-right">
                    {displayUnitValue(activeOpsReport.risk_status.gross_exposure_pct, "%")} (
                    {displayDecimal(
                      activeOpsReport.risk_status.gross_exposure_amount,
                      activeOpsReport.base_currency,
                    )}
                    )
                  </span>
                </div>
                <div className="flex justify-between gap-2">
                  <span className="text-muted-foreground">Max Single-Position %</span>
                  <span className="font-mono text-right">
                    {displayUnitValue(
                      activeOpsReport.risk_status.max_position_concentration_pct,
                      "%",
                    )}{" "}
                    /{" "}
                    {displayUnitValue(activeOpsReport.risk_status.max_position_pct_limit, "%")} cap
                  </span>
                </div>
                <div className="flex justify-between">
                  <span className="text-muted-foreground">Open Orders / Limit</span>
                  <span className="font-mono">
                    {activeOpsReport.risk_status.open_orders_count} /{" "}
                    {activeOpsReport.risk_status.max_open_orders_limit ?? "Unavailable"}
                  </span>
                </div>
                <div className="flex justify-between">
                  <span className="text-muted-foreground">Cumulative Fees / Slippage</span>
                  <span className="font-mono">
                    {activeOpsReport.execution_quality.total_fees} /{" "}
                    {activeOpsReport.execution_quality.total_slippage_cost}{" "}
                    {activeOpsReport.base_currency}
                  </span>
                </div>
              </CardContent>
            </Card>
          </div>
        )}
      </section>

      {/* 1B. MARKET DATA INGESTION & QUALITY MONITORING */}
      <section aria-label="Market Data Ingestion and Quality" className="grid gap-6 lg:grid-cols-2">
        <Card>
          <CardHeader>
            <CardTitle className="flex items-center gap-2 text-base">
              <Database className="h-4 w-4" />
              <span>Market Data Ingestion (CSV &amp; Free Delayed EOD)</span>
            </CardTitle>
            <CardDescription>
              Import CSV or Stooq EOD bars with timestamp provenance.
            </CardDescription>
          </CardHeader>
          <CardContent>
            <form onSubmit={handleIngestMarketData} className="grid gap-2.5 sm:grid-cols-3">
              <select
                aria-label="Market Data Instrument"
                className="rounded-md border border-border bg-background px-2.5 py-1.5 text-sm"
                value={mdInstrumentId}
                onChange={(e) => setMdInstrumentId(e.target.value)}
              >
                {instruments.length === 0 && <option value="">No instruments registered</option>}
                {instruments.map((inst) => (
                  <option key={inst.id} value={inst.id}>
                    {inst.exchange}:{inst.symbol}
                  </option>
                ))}
              </select>
              <select
                aria-label="Market Data Provider"
                className="rounded-md border border-border bg-background px-2.5 py-1.5 text-sm"
                value={mdProvider}
                onChange={(e) => setMdProvider(e.target.value as "csv" | "stooq_eod")}
              >
                <option value="csv">csv (Local Verified CSV)</option>
                <option value="stooq_eod">stooq_eod (Delayed Free Daily EOD)</option>
              </select>
              <select
                aria-label="Market Data Timeframe"
                className="rounded-md border border-border bg-background px-2.5 py-1.5 text-sm"
                value={mdTimeframe}
                onChange={(e) => setMdTimeframe(e.target.value)}
              >
                <option value="1m">1m</option>
                <option value="5m">5m</option>
                <option value="15m">15m</option>
                <option value="1h">1h</option>
                <option value="1d">1d</option>
              </select>

              {mdProvider === "csv" ? (
                <div className="space-y-2 sm:col-span-3">
                  <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-muted-foreground">
                    <span>Load local `.csv` file or paste OHLCV rows directly:</span>
                    <input
                      aria-label="Upload CSV File"
                      type="file"
                      accept=".csv,text/csv"
                      className="max-w-full min-w-0 text-xs file:mr-2 file:rounded-md file:border file:border-border file:bg-muted file:px-2.5 file:py-1 file:text-xs"
                      onChange={(e) => {
                        const file = e.target.files?.[0];
                        if (!file) return;
                        void file.text().then((txt) => {
                          setMdCsvText(txt);
                        });
                      }}
                    />
                  </div>
                  <textarea
                    aria-label="Market Data CSV Text"
                    rows={4}
                    className="w-full rounded-md border border-border bg-background p-2 font-mono text-xs"
                    value={mdCsvText}
                    onChange={(e) => setMdCsvText(e.target.value)}
                    required
                  />
                </div>
              ) : (
                <input
                  aria-label="Stooq Symbol"
                  placeholder="e.g. aapl.us or infy.ns (EOD 1d delayed only)"
                  className="rounded-md border border-border bg-background px-3 py-1.5 text-sm sm:col-span-3"
                  value={mdStooqSymbol}
                  onChange={(e) => setMdStooqSymbol(e.target.value)}
                  required
                />
              )}
              <Button
                type="submit"
                size="sm"
                className="sm:col-span-3"
                disabled={!mdInstrumentId || busyAction !== null}
              >
                Ingest Market Bars
              </Button>
            </form>
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <div className="flex items-center justify-between gap-2">
              <CardTitle className="text-base">Market Data Quality &amp; Provenance</CardTitle>
              {activeMarketQuality && (
                <Badge variant={activeMarketQuality.execution_ready ? "success" : "warning"}>
                  {activeMarketQuality.execution_status}
                </Badge>
              )}
            </div>
            <CardDescription>
              Persisted OHLCV completeness, delay labels, calendar coverage, and staleness guard.
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-2 text-xs">
            {marketQualityError && (
              <div
                role="alert"
                className="rounded border border-destructive/40 bg-destructive/10 p-2 text-destructive"
              >
                Market data quality check failed: {marketQualityError}
              </div>
            )}
            {!activeMarketQuality ? (
              <p className="text-muted-foreground">
                Select a registered instrument to inspect persisted bar quality.
              </p>
            ) : (
              <>
                <div className="grid grid-cols-1 gap-1.5 text-muted-foreground sm:grid-cols-2">
                  <div>
                    Instrument:{" "}
                    <span className="font-mono text-foreground">
                      {activeMarketQuality.exchange}:{activeMarketQuality.symbol} (
                      {activeMarketQuality.timeframe})
                    </span>
                  </div>
                  <div>
                    Persisted Bars:{" "}
                    <span className="font-mono text-foreground">
                      {activeMarketQuality.bar_count}
                    </span>
                  </div>
                  <div>
                    Missing Intervals:{" "}
                    <span className="font-mono text-foreground">
                      {activeMarketQuality.missing_interval_count}
                    </span>
                  </div>
                  <div>
                    Delayed Feed:{" "}
                    <span className="font-mono text-foreground">
                      {activeMarketQuality.has_delayed_data
                        ? `YES (${activeMarketQuality.max_delay_minutes}m)`
                        : "NO"}
                    </span>
                  </div>
                  <div>
                    Sources:{" "}
                    <span className="break-words font-mono text-foreground">
                      {activeMarketQuality.sources.join(", ") || "None"}
                    </span>
                  </div>
                  <div>
                    Calendar:{" "}
                    <span className="font-mono text-foreground">
                      {activeMarketQuality.calendar_code} (
                      {activeMarketQuality.calendar_verification_status}
                      {activeMarketQuality.calendar_coverage_start &&
                      activeMarketQuality.calendar_coverage_end
                        ? `, ${activeMarketQuality.calendar_coverage_start}..${activeMarketQuality.calendar_coverage_end}`
                        : ""}
                      {activeMarketQuality.calendar_coverage_known === false
                        ? ", Coverage Unknown"
                        : ""}
                      )
                    </span>
                  </div>
                </div>
                <p className="text-[11px] text-muted-foreground">
                  Latest check: {activeMarketQuality.execution_detail}
                </p>
                {activeMarketQuality.warnings.length > 0 && (
                  <ul className="space-y-1">
                    {activeMarketQuality.warnings.map((w, idx) => (
                      <li
                        key={idx}
                        className="rounded border border-amber-500/40 bg-amber-500/10 p-1.5 text-[11px]"
                      >
                        {w}
                      </li>
                    ))}
                  </ul>
                )}
              </>
            )}
          </CardContent>
        </Card>
      </section>

      {/* 2. PAPER TRADING SESSION MANAGEMENT */}
      <section aria-label="Session Management" className="grid gap-6 lg:grid-cols-2">
        <Card>
          <CardHeader>
            <CardTitle className="flex items-center gap-2 text-base">
              <Activity className="h-4 w-4" />
              <span>Paper Trading Sessions</span>
            </CardTitle>
            <CardDescription>
              Manage sessions and step bar-by-bar execution.
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-4">
            <form onSubmit={handleCreateSession} className="grid gap-2.5 sm:grid-cols-2">
              <input
                aria-label="Session Name"
                placeholder="Session name"
                className="rounded-md border border-border bg-background px-3 py-1.5 text-sm sm:col-span-2"
                value={sessName}
                onChange={(e) => setSessName(e.target.value)}
                required
              />
              <select
                aria-label="Session Instrument"
                className="rounded-md border border-border bg-background px-2.5 py-1.5 text-sm"
                value={sessInstrumentId}
                onChange={(e) => setSessInstrumentId(e.target.value)}
              >
                {instruments.length === 0 && <option value="">No instruments registered</option>}
                {instruments.map((inst) => (
                  <option key={inst.id} value={inst.id}>
                    {inst.exchange}:{inst.symbol} ({inst.currency})
                  </option>
                ))}
              </select>
              <select
                aria-label="Session Strategy"
                className="rounded-md border border-border bg-background px-2.5 py-1.5 text-sm"
                value={sessStrategyId}
                onChange={(e) => setSessStrategyId(e.target.value)}
              >
                <option value="manual-paper">manual-paper (Manual Orders Only)</option>
                {strategies.map((s) => (
                  <option key={s.strategy_id} value={s.strategy_id}>
                    {s.strategy_id} ({s.name})
                  </option>
                ))}
              </select>
              <select
                aria-label="Session Timeframe"
                className="rounded-md border border-border bg-background px-2.5 py-1.5 text-sm"
                value={sessTimeframe}
                onChange={(e) => setSessTimeframe(e.target.value)}
              >
                <option value="1m">1m</option>
                <option value="5m">5m</option>
                <option value="15m">15m</option>
                <option value="1h">1h</option>
                <option value="1d">1d</option>
              </select>
              <div className="flex gap-2">
                <input
                  aria-label="Slippage bps"
                  title="Slippage (bps)"
                  className="w-1/2 rounded-md border border-border bg-background px-2.5 py-1.5 text-sm"
                  value={sessSlippageBps}
                  onChange={(e) => setSessSlippageBps(e.target.value)}
                />
                <input
                  aria-label="Participation Rate"
                  title="Max Participation Rate"
                  className="w-1/2 rounded-md border border-border bg-background px-2.5 py-1.5 text-sm"
                  value={sessParticipationRate}
                  onChange={(e) => setSessParticipationRate(e.target.value)}
                />
              </div>
              <select
                aria-label="Session Gap Policy"
                className="rounded-md border border-border bg-background px-2.5 py-1.5 text-sm sm:col-span-2"
                value={sessGapPolicy}
                onChange={(e) =>
                  setSessGapPolicy(e.target.value as "REJECT_INCOMPLETE" | "ALLOW_GAPS_EXPLICIT")
                }
              >
                <option value="REJECT_INCOMPLETE">
                  REJECT_INCOMPLETE (Fail-Closed on Missing Bars)
                </option>
                <option value="ALLOW_GAPS_EXPLICIT">
                  ALLOW_GAPS_EXPLICIT (Permit Explicit Gap Replay)
                </option>
              </select>
              <Button
                type="submit"
                size="sm"
                className="sm:col-span-2"
                disabled={!selectedAccount || !sessInstrumentId || busyAction !== null}
              >
                Create Paper Session
              </Button>
            </form>

            {accountSessions.length === 0 ? (
              <p className="text-xs text-muted-foreground">
                No paper trading sessions created for this account yet.
              </p>
            ) : (
              <div className="space-y-2">
                {accountSessions.map((sess) => {
                  const inst = instrumentMap.get(sess.instrument_id);
                  const isSelected = selectedSession?.id === sess.id;
                  return (
                    <div
                      key={sess.id}
                      className={`rounded-md border p-3 text-xs ${
                        isSelected ? "border-primary bg-muted/40" : "border-border"
                      }`}
                    >
                      <div className="flex items-center justify-between gap-2">
                        <button
                          type="button"
                          onClick={() => setSelectedSessionId(sess.id)}
                          className="text-left font-medium hover:underline"
                        >
                          {sess.name}{" "}
                          <span className="text-muted-foreground">
                            ({inst ? `${inst.exchange}:${inst.symbol}` : sess.instrument_id},{" "}
                            {sess.timeframe}, {sess.strategy_id})
                          </span>
                        </button>
                        <Badge variant={sessionBadgeVariant(sess.status)}>{sess.status}</Badge>
                      </div>
                      <div className="mt-1 text-muted-foreground">
                        Bars Processed: <span className="font-mono">{sess.processed_bars_count}</span>
                        {" • Gap Policy: "}
                        <span className="font-mono">{sess.gap_policy ?? "REJECT_INCOMPLETE"}</span>
                        {sess.last_processed_bar_ts
                          ? ` • Last Bar: ${sess.last_processed_bar_ts}`
                          : " • No bars processed yet"}
                      </div>
                      <div className="mt-2 flex flex-wrap gap-1.5">
                        {sess.status === "CREATED" && (
                          <Button
                            type="button"
                            size="sm"
                            variant="outline"
                            disabled={busyAction !== null}
                            onClick={() =>
                              void runAction("Start Session", async () => {
                                const r = await startPaperSession(sess.id);
                                return r.ok
                                  ? { ok: true, notice: `Session '${sess.name}' started.` }
                                  : {
                                      ok: false,
                                      errorMsg:
                                        r.payload?.error?.message ?? "Failed to start session.",
                                    };
                              })
                            }
                          >
                            <Play className="mr-1 h-3 w-3" /> Start
                          </Button>
                        )}
                        {sess.status === "RUNNING" && (
                          <Button
                            type="button"
                            size="sm"
                            variant="outline"
                            disabled={busyAction !== null}
                            onClick={() =>
                              void runAction("Pause Session", async () => {
                                const r = await pausePaperSession(sess.id);
                                return r.ok
                                  ? { ok: true, notice: `Session '${sess.name}' paused.` }
                                  : {
                                      ok: false,
                                      errorMsg:
                                        r.payload?.error?.message ?? "Failed to pause session.",
                                    };
                              })
                            }
                          >
                            <Pause className="mr-1 h-3 w-3" /> Pause
                          </Button>
                        )}
                        {sess.status === "PAUSED" && (
                          <Button
                            type="button"
                            size="sm"
                            variant="outline"
                            disabled={busyAction !== null}
                            onClick={() =>
                              void runAction("Resume Session", async () => {
                                const r = await resumePaperSession(sess.id);
                                return r.ok
                                  ? { ok: true, notice: `Session '${sess.name}' resumed.` }
                                  : {
                                      ok: false,
                                      errorMsg:
                                        r.payload?.error?.message ?? "Failed to resume session.",
                                    };
                              })
                            }
                          >
                            <Play className="mr-1 h-3 w-3" /> Resume
                          </Button>
                        )}
                        {sess.status !== "STOPPED" && (
                          <Button
                            type="button"
                            size="sm"
                            variant="outline"
                            className="border-destructive/40 text-destructive hover:bg-destructive/10"
                            disabled={busyAction !== null}
                            onClick={() =>
                              void runAction("Stop Session", async () => {
                                const r = await stopPaperSession(sess.id, true);
                                return r.ok
                                  ? {
                                      ok: true,
                                      notice: `Session '${sess.name}' stopped and open orders cancelled.`,
                                    }
                                  : {
                                      ok: false,
                                      errorMsg:
                                        r.payload?.error?.message ?? "Failed to stop session.",
                                    };
                              })
                            }
                          >
                            <Square className="mr-1 h-3 w-3" /> Stop &amp; Cancel Open
                          </Button>
                        )}
                        {sess.status === "RUNNING" && (
                          <Button
                            type="button"
                            size="sm"
                            disabled={busyAction !== null}
                            onClick={() =>
                              void runAction("Process Pending Bars", async () => {
                                const r = await processPendingSessionBars(
                                  sess.id,
                                  barEvalAsOfUtc || undefined,
                                );
                                if (!r.ok || !r.payload?.data) {
                                  return {
                                    ok: false,
                                    errorMsg:
                                      r.payload?.error?.message ??
                                      "Failed to process pending bars.",
                                  };
                                }
                                return {
                                  ok: true,
                                  notice: `Processed ${r.payload.data.length} chronological bar event(s).`,
                                };
                              })
                            }
                          >
                            Process Pending Bars
                          </Button>
                        )}
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <CardTitle className="text-base">Session Event & Bar Execution Log</CardTitle>
            <CardDescription>
              {selectedSession
                ? `Selected session: ${selectedSession.name} (${selectedSession.status})`
                : "Select a session to inspect bar evaluations and lifecycle audit events."}
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-4">
            {sessionDetailError && (
              <div
                role="alert"
                className="rounded border border-destructive/40 bg-destructive/10 p-2 text-xs text-destructive"
              >
                {sessionDetailError}
              </div>
            )}
            {selectedSession && selectedSession.status === "RUNNING" && (
              <div className="flex flex-wrap items-center gap-2 rounded-md border border-border p-2.5 text-xs">
                <select
                  aria-label="Select Stored Market Bar"
                  className="min-w-0 flex-1 rounded-md border border-border bg-background px-2 py-1 text-xs"
                  value={selectedBarId}
                  onChange={(e) => setSelectedBarId(e.target.value)}
                >
                  {availableBars.length === 0 && <option value="">No persisted bars</option>}
                  {availableBars.map((b) => (
                    <option key={b.id} value={b.id}>
                      #{b.id} • {b.bar_timestamp} • C={b.close} V={b.volume}
                    </option>
                  ))}
                </select>
                <input
                  aria-label="Optional Replay As-Of UTC"
                  placeholder="Optional as_of_utc ISO"
                  className="w-full rounded-md border border-border bg-background px-2 py-1 text-xs sm:w-44"
                  value={barEvalAsOfUtc}
                  onChange={(e) => setBarEvalAsOfUtc(e.target.value)}
                />
                <Button
                  type="button"
                  size="sm"
                  disabled={!selectedBarId || busyAction !== null}
                  onClick={() =>
                    void runAction("Process Single Bar", async () => {
                      const r = await processSessionBar(
                        selectedSession.id,
                        Number(selectedBarId),
                        barEvalAsOfUtc || undefined,
                      );
                      if (!r.ok || !r.payload?.data) {
                        return {
                          ok: false,
                          errorMsg: r.payload?.error?.message ?? "Bar processing failed.",
                        };
                      }
                      return { ok: true, notice: r.payload.data.summary };
                    })
                  }
                >
                  Process Bar
                </Button>
              </div>
            )}

            {!selectedSession || sessionEvents.length === 0 ? (
              <p className="text-xs text-muted-foreground">
                No session execution events recorded yet.
              </p>
            ) : (
              <div className="max-h-72 space-y-2 overflow-y-auto pr-1 text-xs">
                {sessionEvents.map((evt) => (
                  <div key={evt.id} className="rounded border border-border/60 p-2">
                    <div className="flex items-center justify-between gap-2">
                      <Badge variant="outline">{evt.event_type}</Badge>
                      <span className="font-mono text-[11px] text-muted-foreground">
                        {evt.occurred_at}
                      </span>
                    </div>
                    <p className="mt-1">{evt.summary}</p>
                    <div className="mt-1 text-[11px] text-muted-foreground">
                      Evaluated: {evt.orders_evaluated} • Filled: {evt.orders_filled} • Expired:{" "}
                      {evt.orders_expired}
                    </div>
                  </div>
                ))}
              </div>
            )}
          </CardContent>
        </Card>
      </section>

      {/* 3. ORDER MANAGEMENT */}
      <section aria-label="Order Management" className="grid gap-6 lg:grid-cols-2">
        <Card>
          <CardHeader>
            <CardTitle className="flex items-center gap-2 text-base">
              <ClipboardList className="h-4 w-4" />
              <span>Submit Paper Order</span>
            </CardTitle>
            <CardDescription>
              Pre-trade risk validated before double-entry cash reservation.
            </CardDescription>
          </CardHeader>
          <CardContent>
            <form onSubmit={handleSubmitOrder} className="grid gap-2.5 sm:grid-cols-2">
              <select
                aria-label="Order Instrument"
                className="rounded-md border border-border bg-background px-2.5 py-1.5 text-sm"
                value={orderInstrumentId}
                onChange={(e) => setOrderInstrumentId(e.target.value)}
              >
                {instruments.map((inst) => (
                  <option key={inst.id} value={inst.id}>
                    {inst.exchange}:{inst.symbol}
                  </option>
                ))}
              </select>
              <select
                aria-label="Attach Paper Session"
                className="rounded-md border border-border bg-background px-2.5 py-1.5 text-sm"
                value={orderSessionId}
                onChange={(e) => setOrderSessionId(e.target.value)}
              >
                <option value="">Standalone Paper Order</option>
                {accountSessions.map((s) => (
                  <option key={s.id} value={s.id}>
                    Session: {s.name} ({s.status})
                  </option>
                ))}
              </select>
              <select
                aria-label="Order Side"
                className="rounded-md border border-border bg-background px-2.5 py-1.5 text-sm"
                value={orderSide}
                onChange={(e) => setOrderSide(e.target.value as "BUY" | "SELL")}
              >
                <option value="BUY">BUY (Long-only)</option>
                <option value="SELL">SELL</option>
              </select>
              <select
                aria-label="Order Type"
                className="rounded-md border border-border bg-background px-2.5 py-1.5 text-sm"
                value={orderType}
                onChange={(e) =>
                  setOrderType(e.target.value as "MARKET" | "LIMIT" | "STOP" | "STOP_LIMIT")
                }
              >
                <option value="MARKET">MARKET</option>
                <option value="LIMIT">LIMIT</option>
                <option value="STOP">STOP</option>
                <option value="STOP_LIMIT">STOP_LIMIT</option>
              </select>
              <select
                aria-label="Time In Force"
                className="rounded-md border border-border bg-background px-2.5 py-1.5 text-sm"
                value={orderTif}
                onChange={(e) => setOrderTif(e.target.value as "DAY" | "GTC" | "IOC")}
              >
                <option value="DAY">DAY</option>
                <option value="GTC">GTC</option>
                <option value="IOC">IOC</option>
              </select>
              <input
                aria-label="Quantity"
                placeholder="Quantity"
                className="rounded-md border border-border bg-background px-3 py-1.5 text-sm"
                value={orderQty}
                onChange={(e) => setOrderQty(e.target.value)}
                required
              />
              {(orderType === "LIMIT" || orderType === "STOP_LIMIT") && (
                <input
                  aria-label="Limit Price"
                  placeholder="Limit price"
                  className="rounded-md border border-border bg-background px-3 py-1.5 text-sm"
                  value={orderLimitPrice}
                  onChange={(e) => setOrderLimitPrice(e.target.value)}
                  required
                />
              )}
              {(orderType === "STOP" || orderType === "STOP_LIMIT") && (
                <input
                  aria-label="Stop Price"
                  placeholder="Stop price"
                  className="rounded-md border border-border bg-background px-3 py-1.5 text-sm"
                  value={orderStopPrice}
                  onChange={(e) => setOrderStopPrice(e.target.value)}
                  required
                />
              )}
              <input
                aria-label="Idempotency Key"
                className="rounded-md border border-border bg-background px-3 py-1.5 text-xs sm:col-span-2"
                value={orderIdempotencyKey}
                onChange={(e) => setOrderIdempotencyKey(e.target.value)}
                required
              />
              <label className="flex items-center gap-2 text-xs text-muted-foreground sm:col-span-2">
                <input
                  type="checkbox"
                  checked={orderSimulateFill}
                  onChange={(e) => setOrderSimulateFill(e.target.checked)}
                />
                <span>
                  Attempt immediate fill against latest valid market bar (uncheck to leave resting)
                </span>
              </label>
              <Button
                type="submit"
                size="sm"
                className="sm:col-span-2"
                disabled={!selectedAccount || !orderInstrumentId || busyAction !== null}
              >
                Submit Paper Order
              </Button>
            </form>
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <CardTitle className="text-base">Order Book & Lifecycle Inspector</CardTitle>
            <CardDescription>
              Inspect order status, fills, and risk evaluations.
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-4">
            {accountOrders.length === 0 ? (
              <p className="text-xs text-muted-foreground">
                No paper orders recorded for this account yet.
              </p>
            ) : (
              <div className="max-h-64 space-y-2 overflow-y-auto pr-1 text-xs">
                {accountOrders.map((ord) => {
                  const inst = instrumentMap.get(ord.instrument_id);
                  const isTerminal = TERMINAL_ORDER_STATES.has(ord.status);
                  return (
                    <div key={ord.id} className="rounded border border-border p-2.5">
                      <div className="flex items-center justify-between gap-2">
                        <span className="font-medium">
                          {ord.side} {ord.quantity}{" "}
                          {inst ? `${inst.exchange}:${inst.symbol}` : ord.instrument_id} (
                          {ord.order_type}/{ord.time_in_force ?? "DAY"})
                        </span>
                        <Badge variant={orderBadgeVariant(ord.status)}>{ord.status}</Badge>
                      </div>
                      <div className="mt-1 text-[11px] text-muted-foreground">
                        Filled: <span className="font-mono">{ord.filled_quantity}</span> /{" "}
                        <span className="font-mono">{ord.quantity}</span> • Reserved:{" "}
                        <span className="font-mono">{ord.reserved_cash_amount ?? "0"}</span>
                        {ord.stop_triggered ? " • STOP TRIGGERED" : ""}
                      </div>
                      {ord.rejection_reason && (
                        <p className="mt-1 break-words text-[11px] text-destructive">
                          {ord.rejection_reason}
                        </p>
                      )}
                      <div className="mt-2 flex flex-wrap gap-1.5">
                        <Button
                          type="button"
                          size="sm"
                          variant="outline"
                          onClick={() => void handleInspectOrder(ord.id)}
                        >
                          Inspect Lifecycle
                        </Button>
                        {!isTerminal && (
                          <>
                            <Button
                              type="button"
                              size="sm"
                              variant="outline"
                              className="border-destructive/40 text-destructive hover:bg-destructive/10"
                              disabled={busyAction !== null}
                              onClick={() =>
                                void runAction("Cancel Order", async () => {
                                  const r = await cancelPaperOrder(ord.id);
                                  return r.ok
                                    ? { ok: true, notice: `Order ${ord.client_order_id} cancelled.` }
                                    : {
                                        ok: false,
                                        errorMsg: r.payload?.error?.message ?? "Cancel failed.",
                                      };
                                })
                              }
                            >
                              Cancel
                            </Button>
                            <Button
                              type="button"
                              size="sm"
                              variant="outline"
                              disabled={busyAction !== null}
                              onClick={() =>
                                void runAction("Expire Order", async () => {
                                  const r = await expirePaperOrder(ord.id);
                                  return r.ok
                                    ? { ok: true, notice: `Order ${ord.client_order_id} expired.` }
                                    : {
                                        ok: false,
                                        errorMsg: r.payload?.error?.message ?? "Expire failed.",
                                      };
                                })
                              }
                            >
                              Expire
                            </Button>
                          </>
                        )}
                      </div>
                    </div>
                  );
                })}
              </div>
            )}

            {selectedOrderDetail && (
              <div className="rounded-md border border-border bg-muted/30 p-3 text-xs">
                <div className="flex items-center justify-between">
                  <span className="font-semibold">
                    Order Detail: {selectedOrderDetail.order.client_order_id}
                  </span>
                  <Badge variant={orderBadgeVariant(selectedOrderDetail.order.status)}>
                    {selectedOrderDetail.order.status}
                  </Badge>
                </div>
                <div className="mt-2 space-y-2">
                  <div>
                    <div className="font-medium text-muted-foreground">
                      State Transitions ({selectedOrderDetail.transitions.length})
                    </div>
                    <ul className="mt-1 space-y-0.5 font-mono text-[11px]">
                      {selectedOrderDetail.transitions.map((t) => (
                        <li key={t.id}>
                          {t.from_status ?? "INIT"} -&gt; {t.to_status}: {t.reason}
                        </li>
                      ))}
                    </ul>
                  </div>
                  <div>
                    <div className="font-medium text-muted-foreground">
                      Fills ({selectedOrderDetail.fills.length})
                    </div>
                    {selectedOrderDetail.fills.length === 0 ? (
                      <p className="text-[11px] text-muted-foreground">No fills executed.</p>
                    ) : (
                      <ul className="mt-1 space-y-0.5 font-mono text-[11px]">
                        {selectedOrderDetail.fills.map((f) => (
                          <li key={f.id}>
                            {f.external_fill_id}: qty={f.fill_quantity} @ {f.fill_price} (slip=
                            {f.slippage_cost}, comm={f.commission}, tax={f.tax_cost}, net=
                            {f.net_cash_delta})
                          </li>
                        ))}
                      </ul>
                    )}
                  </div>
                  <div>
                    <div className="font-medium text-muted-foreground">
                      Risk Evaluations ({selectedOrderDetail.risk_evaluations.length})
                    </div>
                    <ul className="mt-1 space-y-0.5 text-[11px]">
                      {selectedOrderDetail.risk_evaluations.map((r) => (
                        <li key={r.id}>
                          [{r.approved ? "APPROVED" : "REJECTED"}] {r.reason}
                        </li>
                      ))}
                    </ul>
                  </div>
                </div>
              </div>
            )}
          </CardContent>
        </Card>
      </section>

      {/* 4. EXECUTION RECOVERY & RECONCILIATION */}
      <section aria-label="Reconciliation and Recovery" className="grid gap-6 lg:grid-cols-2">
        <Card>
          <CardHeader>
            <CardTitle className="flex items-center gap-2 text-base">
              <ShieldCheck className="h-4 w-4" />
              <span>Accounting Reconciliation &amp; Restart Recovery</span>
            </CardTitle>
            <CardDescription>
              Verify orders, fills, positions, and ledger balances.
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-4">
            <div className="flex flex-wrap gap-2">
              <Button
                type="button"
                size="sm"
                disabled={!selectedAccount || busyAction !== null}
                onClick={() =>
                  selectedAccount &&
                  void runAction("Run Reconciliation", async () => {
                    const r = await runAccountReconciliation(selectedAccount.account_id);
                    if (!r.ok || !r.payload?.data) {
                      return {
                        ok: false,
                        errorMsg: r.payload?.error?.message ?? "Reconciliation failed.",
                      };
                    }
                    return {
                      ok: true,
                      notice: `Reconciliation completed: ${r.payload.data.status} (${r.payload.data.discrepancy_count} discrepancies).`,
                    };
                  })
                }
              >
                Run Reconciliation
              </Button>
              <Button
                type="button"
                size="sm"
                variant="outline"
                disabled={!selectedAccount || busyAction !== null}
                onClick={() =>
                  selectedAccount &&
                  void runAction("Recover Interrupted State", async () => {
                    const r = await recoverAccountExecutionState(selectedAccount.account_id);
                    if (!r.ok || !r.payload?.data) {
                      return {
                        ok: false,
                        errorMsg: r.payload?.error?.message ?? "Recovery failed.",
                      };
                    }
                    return {
                      ok: true,
                      notice: `Recovery completed: ${r.payload.data.status}, actions=${r.payload.data.actions_taken.length}.`,
                    };
                  })
                }
              >
                Run Restart Recovery
              </Button>
            </div>

            {latestReconciliation ? (
              <div className="space-y-2 rounded-md border border-border p-3 text-xs">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span className="font-semibold">Latest Report</span>
                  <Badge variant={reconciliationBadgeVariant(latestReconciliation.status)}>
                    {latestReconciliation.status}
                  </Badge>
                </div>
                <div className="grid grid-cols-1 gap-1 text-muted-foreground sm:grid-cols-2">
                  <div>Orders Inspected: {latestReconciliation.orders_inspected}</div>
                  <div>Fills Inspected: {latestReconciliation.fills_inspected}</div>
                  <div>Positions Inspected: {latestReconciliation.positions_inspected}</div>
                  <div>Sessions Inspected: {latestReconciliation.sessions_inspected}</div>
                  <div>Ledger Cash: {latestReconciliation.ledger_balance}</div>
                  <div>Account Cash: {latestReconciliation.cash_balance}</div>
                  <div>Reserved Cash: {latestReconciliation.reserved_cash}</div>
                  <div>Discrepancies: {latestReconciliation.discrepancy_count}</div>
                </div>
                {latestReconciliation.discrepancies.length > 0 && (
                  <div className="space-y-1 pt-2">
                    <div className="font-medium text-destructive">Detected Discrepancies</div>
                    {latestReconciliation.discrepancies.map((d, idx) => (
                      <div
                        key={`${d.code}-${idx}`}
                        className="rounded border border-destructive/40 bg-destructive/10 p-2 text-[11px]"
                      >
                        <strong>
                          [{d.severity}] {d.code}
                        </strong>
                        : {d.detail}
                      </div>
                    ))}
                  </div>
                )}
              </div>
            ) : (
              <p className="text-xs text-muted-foreground">
                No reconciliation runs executed yet.
              </p>
            )}
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <CardTitle className="text-base">Reconciliation &amp; System Audit History</CardTitle>
            <CardDescription>
              Immutable historical reconciliation snapshots and OMS audit events.
            </CardDescription>
          </CardHeader>
          <CardContent className="max-h-72 space-y-2 overflow-y-auto pr-1 text-xs">
            {accountReconciliations.map((run) => (
              <div key={run.id} className="flex flex-wrap items-center justify-between gap-2 rounded border border-border p-2">
                <div className="min-w-0">
                  <span className="font-medium">{run.status}</span> • Orders:{run.orders_inspected} •
                  Discrepancies:{run.discrepancy_count}
                  <div className="font-mono text-[11px] text-muted-foreground">{run.occurred_at}</div>
                </div>
                <Badge variant={reconciliationBadgeVariant(run.status)}>
                  {run.actions_taken.length} actions
                </Badge>
              </div>
            ))}
            {auditEvents.slice(0, 8).map((ev) => (
              <div key={ev.id} className="flex flex-wrap items-center justify-between gap-2 rounded border border-border/50 p-2 text-[11px]">
                <span className="break-words">
                  <strong>{ev.event_type}</strong> ({ev.entity_type})
                </span>
                <span className="font-mono text-muted-foreground">{ev.occurred_at}</span>
              </div>
            ))}
            {accountReconciliations.length === 0 && auditEvents.length === 0 && (
              <p className="text-muted-foreground">No audit history available yet.</p>
            )}
          </CardContent>
        </Card>
      </section>

      {/* 5. PHASE 6 PAPER OPERATIONS REPORTING */}
      <section aria-label="Phase 6 Operations Reporting">
        <Card>
          <CardHeader>
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div>
                <CardTitle className="flex items-center gap-2 text-base">
                  <BarChart3 className="h-4 w-4" />
                  <span>Paper Trading Operational Reports</span>
                </CardTitle>
                <CardDescription>
                  Daily P&amp;L, strategy breakdown, execution quality, and warnings
                  {activeOpsReport ? ` (As of ${activeOpsReport.as_of_utc})` : ""}.
                </CardDescription>
              </div>
              <div className="flex flex-wrap gap-1.5">
                {(
                  [
                    ["daily", "Daily Summary"],
                    ["strategy", "Strategy Performance"],
                    ["execution", "Execution Quality"],
                    ["risk", "Risk Breaches"],
                    ["warnings", "Data Warnings"],
                  ] as const
                ).map(([key, label]) => (
                  <Button
                    key={key}
                    type="button"
                    size="sm"
                    variant={reportTab === key ? "default" : "outline"}
                    onClick={() => setReportTab(key)}
                  >
                    {label}
                  </Button>
                ))}
              </div>
            </div>
          </CardHeader>
          <CardContent className="text-xs">
            {opsReportError && (
              <div
                role="alert"
                className="mb-3 rounded border border-destructive/40 bg-destructive/10 p-2 text-destructive"
              >
                {opsReportError}
              </div>
            )}
            {!activeOpsReport ? (
              <p className="text-muted-foreground">
                Select or create a paper trading account to inspect operational reports.
              </p>
            ) : reportTab === "daily" ? (
              activeOpsReport.daily_summaries.length === 0 ? (
                <p className="text-muted-foreground">No daily trading activity recorded yet.</p>
              ) : (
                <div className="overflow-x-auto">
                  <table className="w-full text-left">
                    <thead>
                      <tr className="border-b border-border text-muted-foreground">
                        <th className="py-2 pr-3">Date ({activeOpsReport.reporting_timezone})</th>
                        <th className="py-2 pr-3">Orders (Fill/Rej)</th>
                        <th className="py-2 pr-3">Fills</th>
                        <th className="py-2 pr-3">Traded Notional</th>
                        <th className="py-2 pr-3">Realized P&amp;L</th>
                        <th className="py-2 pr-3">Fees / Slippage</th>
                        <th className="py-2">Ending Equity (DD%)</th>
                      </tr>
                    </thead>
                    <tbody>
                      {activeOpsReport.daily_summaries.map((row) => (
                        <tr key={row.trading_date} className="border-b border-border/50">
                          <td className="py-2 pr-3 font-mono">{row.trading_date}</td>
                          <td className="py-2 pr-3 font-mono">
                            {row.orders_submitted} ({row.orders_filled}/{row.orders_rejected})
                          </td>
                          <td className="py-2 pr-3 font-mono">{row.fills_count}</td>
                          <td className="py-2 pr-3 font-mono">{row.traded_notional}</td>
                          <td className="py-2 pr-3 font-mono">{row.realized_pnl}</td>
                          <td className="py-2 pr-3 font-mono">
                            {row.total_fees} / {row.total_slippage_cost}
                          </td>
                          <td className="py-2 font-mono">
                            {row.ending_equity ?? "Unavailable"} (
                            {displayUnitValue(row.drawdown_pct, "%", "Unavailable")})
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )
            ) : reportTab === "strategy" ? (
              activeOpsReport.strategy_performance.length === 0 ? (
                <p className="text-muted-foreground">No strategy activity recorded yet.</p>
              ) : (
                <div className="overflow-x-auto">
                  <table className="w-full text-left">
                    <thead>
                      <tr className="border-b border-border text-muted-foreground">
                        <th className="py-2 pr-3">Strategy</th>
                        <th className="py-2 pr-3">Sessions (Run)</th>
                        <th className="py-2 pr-3">Bars</th>
                        <th className="py-2 pr-3">Orders (Fill/Rej)</th>
                        <th className="py-2 pr-3">Notional</th>
                        <th className="py-2 pr-3">Realized P&amp;L</th>
                        <th className="py-2">Fees / Slippage</th>
                      </tr>
                    </thead>
                    <tbody>
                      {activeOpsReport.strategy_performance.map((row) => (
                        <tr key={row.strategy_id} className="border-b border-border/50">
                          <td className="py-2 pr-3 font-medium">{row.strategy_id}</td>
                          <td className="py-2 pr-3 font-mono">
                            {row.sessions_count} ({row.running_sessions_count})
                          </td>
                          <td className="py-2 pr-3 font-mono">{row.bars_processed}</td>
                          <td className="py-2 pr-3 font-mono">
                            {row.orders_submitted} ({row.orders_filled}/{row.orders_rejected})
                          </td>
                          <td className="py-2 pr-3 font-mono">{row.traded_notional}</td>
                          <td className="py-2 pr-3 font-mono">{row.realized_pnl}</td>
                          <td className="py-2 font-mono">
                            {row.total_fees} / {row.total_slippage_cost}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )
            ) : reportTab === "execution" ? (
              <div className="grid gap-3 sm:grid-cols-3">
                <div className="rounded border border-border p-2.5">
                  <div className="text-muted-foreground">Orders Breakdown</div>
                  <div className="mt-1 font-mono">
                    Total: {activeOpsReport.execution_quality.total_orders} • Filled:{" "}
                    {activeOpsReport.execution_quality.filled_orders} • Partial:{" "}
                    {activeOpsReport.execution_quality.partially_filled_orders} • Rej:{" "}
                    {activeOpsReport.execution_quality.rejected_orders} • Exp:{" "}
                    {activeOpsReport.execution_quality.expired_orders}
                  </div>
                </div>
                <div className="rounded border border-border p-2.5">
                  <div className="text-muted-foreground">Fill &amp; Slippage Quality</div>
                  <div className="mt-1 font-mono">
                    Fill Rate:{" "}
                    {displayUnitValue(activeOpsReport.execution_quality.fill_rate_pct, "%")} • Avg
                    Slip:{" "}
                    {displayUnitValue(
                      activeOpsReport.execution_quality.avg_realized_slippage_bps,
                      " bps",
                    )}{" "}
                    • Max:{" "}
                    {displayUnitValue(activeOpsReport.execution_quality.max_slippage_bps, " bps")}{" "}
                    • OHLC Ambiguous: {activeOpsReport.execution_quality.ambiguous_path_events ?? 0}{" "}
                    • No Liquidity: {activeOpsReport.execution_quality.no_liquidity_events ?? 0}
                  </div>
                </div>
                <div className="rounded border border-border p-2.5">
                  <div className="text-muted-foreground">
                    Fees Breakdown (
                    {activeOpsReport.execution_quality.fees_are_estimate ? "Estimate" : "Exact"})
                  </div>
                  <div className="mt-1 font-mono">
                    Comm: {activeOpsReport.execution_quality.total_commission} • Tax:{" "}
                    {activeOpsReport.execution_quality.total_tax_cost} • Exch:{" "}
                    {activeOpsReport.execution_quality.total_exchange_fee} • Total:{" "}
                    {activeOpsReport.execution_quality.total_fees} {activeOpsReport.base_currency}
                  </div>
                </div>
              </div>
            ) : reportTab === "risk" ? (
              activeOpsReport.risk_breaches.length === 0 ? (
                <p className="text-muted-foreground">
                  No pre-trade risk-limit breaches recorded for this account.
                </p>
              ) : (
                <div className="space-y-2">
                  {activeOpsReport.risk_breaches.map((b) => (
                    <div
                      key={b.evaluation_id}
                      className="rounded border border-destructive/40 bg-destructive/10 p-2"
                    >
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <span className="font-semibold">
                          {b.client_order_id} • {b.side} {b.quantity} {b.symbol} ({b.strategy_id})
                        </span>
                        <span className="font-mono text-[11px] text-muted-foreground">
                          {b.evaluated_at}
                        </span>
                      </div>
                      <p className="mt-1 break-words text-[11px]">
                        Breached rules: [{b.breached_rules.join(", ") || "policy"}] — {b.reason}
                      </p>
                    </div>
                  ))}
                </div>
              )
            ) : activeOpsReport.data_quality_warnings.length === 0 ? (
              <p className="text-muted-foreground">No active data-quality warnings.</p>
            ) : (
              <div className="space-y-2">
                {activeOpsReport.data_quality_warnings.map((w, idx) => (
                  <div
                    key={`${w.category}-${idx}`}
                    className="rounded border border-border p-2 text-[11px]"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <span>
                        <Badge variant={w.severity === "HIGH" ? "destructive" : "outline"}>
                          {w.severity}
                        </Badge>{" "}
                        <strong>{w.category}</strong> ({w.source})
                      </span>
                      <span className="font-mono text-muted-foreground">{w.occurred_at}</span>
                    </div>
                    <p className="mt-1 break-words">{w.message}</p>
                  </div>
                ))}
              </div>
            )}
          </CardContent>
        </Card>
      </section>
    </div>
  );
}
