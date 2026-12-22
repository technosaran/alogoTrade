"use client";

import * as React from "react";
import {
  Activity,
  AlertTriangle,
  CheckCircle2,
  ClipboardList,
  Pause,
  Play,
  RefreshCw,
  ShieldCheck,
  Square,
  Wallet,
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
  type AuditEventItem,
  fetchAccounts,
  fetchAuditEvents,
  fetchInstruments,
  fetchOrders,
  type InstrumentItem,
  type OrderItem,
} from "@/lib/api";
import { fetchStrategies, type StrategyDefinitionItem } from "@/lib/research-api";
import {
  cancelPaperOrder,
  createPaperAccount,
  createPaperSession,
  expirePaperOrder,
  fetchMarketBars,
  fetchOrderDetail,
  fetchPaperSessionEvents,
  fetchPaperSessions,
  fetchReconciliationRuns,
  type OhlcvBarItem,
  type OrderDetailItem,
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
  const [availableBars, setAvailableBars] = React.useState<OhlcvBarItem[]>([]);
  const [orders, setOrders] = React.useState<OrderItem[]>([]);
  const [selectedOrderDetail, setSelectedOrderDetail] = React.useState<OrderDetailItem | null>(
    null,
  );
  const [reconciliationRuns, setReconciliationRuns] = React.useState<ReconciliationRunItem[]>([]);
  const [auditEvents, setAuditEvents] = React.useState<AuditEventItem[]>([]);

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
      const firstFailure = [acctRes, instRes, sessRes, ordRes].find(
        (r) => !r.ok && r.networkError !== null,
      );
      if (firstFailure) {
        setErrorBanner(firstFailure.networkError ?? "Unable to reach backend API.");
      } else if (acctRes.httpStatus === 503) {
        setErrorBanner(
          acctRes.payload?.error?.message ?? "PostgreSQL database is unconfigured or unavailable.",
        );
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

  const latestReconciliation = React.useMemo(() => {
    if (!selectedAccount) return reconciliationRuns[0] ?? null;
    return (
      reconciliationRuns.find((r) => r.account_id === selectedAccount.account_id) ??
      reconciliationRuns[0] ??
      null
    );
  }, [reconciliationRuns, selectedAccount]);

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
    } finally {
      setBusyAction(null);
    }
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
      <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
        <div>
          <div className="flex items-center gap-2">
            <h2 className="text-2xl font-semibold tracking-tight">
              Paper Trading & Execution Reliability
            </h2>
            <Badge variant="outline">Simulated Only • Live Disabled</Badge>
          </div>
          <p className="text-sm text-muted-foreground">
            Persistent paper sessions, deterministic OHLC order lifecycle, double-entry
            reservations, and restart reconciliation.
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
          <span>{noticeBanner}</span>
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
            <Card>
              <CardHeader className="pb-2">
                <CardDescription>Cash & Available Buying Power</CardDescription>
                <CardTitle className="text-xl">
                  {displayDecimal(selectedAccount.cash_balance, selectedAccount.base_currency)}
                </CardTitle>
              </CardHeader>
              <CardContent className="space-y-1 text-xs text-muted-foreground">
                <div>
                  Available Cash:{" "}
                  <span className="font-mono text-foreground">
                    {displayDecimal(selectedAccount.available_cash, selectedAccount.base_currency)}
                  </span>
                </div>
                <div>
                  Reserved Cash:{" "}
                  <span className="font-mono text-foreground">
                    {displayDecimal(selectedAccount.reserved_cash, selectedAccount.base_currency)}
                  </span>
                </div>
              </CardContent>
            </Card>

            <Card>
              <CardHeader className="pb-2">
                <CardDescription>Account Equity & P&amp;L</CardDescription>
                <CardTitle className="text-xl">
                  {displayDecimal(selectedAccount.equity_value, selectedAccount.base_currency)}
                </CardTitle>
              </CardHeader>
              <CardContent className="space-y-1 text-xs text-muted-foreground">
                <div>
                  Realized P&amp;L:{" "}
                  <span className="font-mono text-foreground">
                    {displayDecimal(selectedAccount.realized_pnl, selectedAccount.base_currency)}
                  </span>
                </div>
                <div>
                  Unrealized P&amp;L:{" "}
                  <span className="font-mono text-foreground">
                    {displayDecimal(selectedAccount.unrealized_pnl, selectedAccount.base_currency)}
                  </span>
                </div>
              </CardContent>
            </Card>

            <Card>
              <CardHeader className="pb-2">
                <CardDescription>Execution Activity Summary</CardDescription>
                <CardTitle className="text-xl">
                  {activeSessionsCount} Running Sessions
                </CardTitle>
              </CardHeader>
              <CardContent className="space-y-1 text-xs text-muted-foreground">
                <div>
                  Pending / Active Orders:{" "}
                  <span className="font-mono text-foreground">{pendingOrders.length}</span>
                </div>
                <div>
                  Held Positions:{" "}
                  <span className="font-mono text-foreground">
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
                Create a zero-cost simulated paper portfolio account in PostgreSQL to begin.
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
                    <th className="py-2 pr-4">Quantity</th>
                    <th className="py-2 pr-4">Avg Entry</th>
                    <th className="py-2 pr-4">Latest Bar Close</th>
                    <th className="py-2 pr-4">Realized P&amp;L</th>
                    <th className="py-2">Unrealized P&amp;L</th>
                  </tr>
                </thead>
                <tbody>
                  {selectedAccount.positions.map((pos) => (
                    <tr key={pos.instrument_id} className="border-b border-border/50">
                      <td className="py-2 pr-4 font-medium">
                        {pos.exchange}:{pos.symbol}
                      </td>
                      <td className="py-2 pr-4 font-mono">{pos.quantity}</td>
                      <td className="py-2 pr-4 font-mono">{pos.avg_entry_price}</td>
                      <td className="py-2 pr-4 font-mono">
                        {pos.latest_close ?? "Unavailable"}
                      </td>
                      <td className="py-2 pr-4 font-mono">{pos.realized_pnl}</td>
                      <td className="py-2 font-mono">{pos.unrealized_pnl ?? "Unavailable"}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </CardContent>
          </Card>
        )}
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
              Create, start, pause, resume, stop, and drive bar-by-bar event execution.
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
            {selectedSession && selectedSession.status === "RUNNING" && (
              <div className="flex flex-wrap items-center gap-2 rounded-md border border-border p-2.5 text-xs">
                <select
                  aria-label="Select Stored Market Bar"
                  className="flex-1 rounded-md border border-border bg-background px-2 py-1 text-xs"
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
                  className="w-44 rounded-md border border-border bg-background px-2 py-1 text-xs"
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
              Every order passes PreTradeRiskValidator before Paper OMS and double-entry reservation.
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
              View order states, cancel/expire eligible orders, and inspect partial fills &amp; risk.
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
                        <p className="mt-1 text-[11px] text-destructive">{ord.rejection_reason}</p>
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
              Verify orders, fills, positions, cash reserves, and double-entry ledger balances.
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
                <div className="flex items-center justify-between">
                  <span className="font-semibold">Latest Report</span>
                  <Badge variant={reconciliationBadgeVariant(latestReconciliation.status)}>
                    {latestReconciliation.status}
                  </Badge>
                </div>
                <div className="grid grid-cols-2 gap-1 text-muted-foreground">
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
            {reconciliationRuns.map((run) => (
              <div key={run.id} className="flex items-center justify-between rounded border border-border p-2">
                <div>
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
              <div key={ev.id} className="flex items-center justify-between rounded border border-border/50 p-2 text-[11px]">
                <span>
                  <strong>{ev.event_type}</strong> ({ev.entity_type})
                </span>
                <span className="font-mono text-muted-foreground">{ev.occurred_at}</span>
              </div>
            ))}
            {reconciliationRuns.length === 0 && auditEvents.length === 0 && (
              <p className="text-muted-foreground">No audit history available yet.</p>
            )}
          </CardContent>
        </Card>
      </section>
    </div>
  );
}
