"use client";

import * as React from "react";
import { BookOpen, ClipboardList, ShieldAlert, Wallet } from "lucide-react";
import { Badge } from "@/components/ui/badge";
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
  fetchRiskPolicy,
  type InstrumentItem,
  type OrderItem,
  type RiskPolicyItem,
} from "@/lib/api";

interface Phase1State {
  loading: boolean;
  dbUnavailable: boolean;
  instruments: InstrumentItem[];
  accounts: AccountSnapshotItem[];
  orders: OrderItem[];
  riskPolicy: RiskPolicyItem | null;
  audits: AuditEventItem[];
}

export function Phase1EnginePanel() {
  const [state, setState] = React.useState<Phase1State>({
    loading: true,
    dbUnavailable: false,
    instruments: [],
    accounts: [],
    orders: [],
    riskPolicy: null,
    audits: [],
  });

  React.useEffect(() => {
    let active = true;
    void (async () => {
      const [instRes, acctRes, orderRes, riskRes, auditRes] = await Promise.all([
        fetchInstruments(),
        fetchAccounts(),
        fetchOrders(),
        fetchRiskPolicy(),
        fetchAuditEvents(),
      ]);
      if (!active) return;

      const unavailable =
        !instRes.ok &&
        !acctRes.ok &&
        (instRes.httpStatus === 503 || instRes.networkError !== null);

      setState({
        loading: false,
        dbUnavailable: unavailable,
        instruments: instRes.payload?.data ?? [],
        accounts: acctRes.payload?.data ?? [],
        orders: orderRes.payload?.data ?? [],
        riskPolicy: riskRes.payload?.data ?? null,
        audits: auditRes.payload?.data ?? [],
      });
    })();
    return () => {
      active = false;
    };
  }, []);

  return (
    <section aria-label="Phase 1 Core Engine Inspection" className="space-y-4">
      <div className="flex items-center justify-between">
        <div>
          <h2 className="text-lg font-semibold tracking-tight">
            Phase 1 Core Engine State (Paper Only)
          </h2>
          <p className="text-xs text-muted-foreground">
            Live read-only view from PostgreSQL. String-encoded Decimal values; zero synthetic data.
          </p>
        </div>
        <Badge variant={state.dbUnavailable ? "warning" : "outline"}>
          {state.loading
            ? "Loading"
            : state.dbUnavailable
              ? "Database Unconfigured / Offline"
              : "Connected"}
        </Badge>
      </div>

      <div className="grid gap-4 md:grid-cols-2">
        <Card>
          <CardHeader>
            <div className="flex items-center justify-between">
              <CardTitle className="flex items-center gap-2">
                <BookOpen className="h-4 w-4" aria-hidden="true" />
                <span>Instrument Master</span>
              </CardTitle>
              <Badge variant="secondary">{state.instruments.length}</Badge>
            </div>
            <CardDescription>Registered exchange-qualified instruments</CardDescription>
          </CardHeader>
          <CardContent className="text-sm">
            {state.instruments.length === 0 ? (
              <p className="text-muted-foreground">
                No instruments registered in PostgreSQL yet.
              </p>
            ) : (
              <ul className="space-y-2">
                {state.instruments.map((inst) => (
                  <li
                    key={inst.id}
                    className="flex items-center justify-between rounded border border-border px-3 py-2"
                  >
                    <span className="font-mono text-xs font-semibold">
                      {inst.exchange}:{inst.symbol}
                    </span>
                    <span className="text-xs text-muted-foreground">
                      {inst.currency} · tick {inst.tick_size} · lot {inst.lot_size}
                    </span>
                  </li>
                ))}
              </ul>
            )}
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <div className="flex items-center justify-between">
              <CardTitle className="flex items-center gap-2">
                <Wallet className="h-4 w-4" aria-hidden="true" />
                <span>Paper Portfolio Accounts</span>
              </CardTitle>
              <Badge variant="secondary">{state.accounts.length}</Badge>
            </div>
            <CardDescription>Double-entry cash, reserves &amp; realized P&amp;L</CardDescription>
          </CardHeader>
          <CardContent className="text-sm">
            {state.accounts.length === 0 ? (
              <p className="text-muted-foreground">
                No paper portfolio accounts created yet.
              </p>
            ) : (
              <ul className="space-y-2">
                {state.accounts.map((acct) => (
                  <li
                    key={acct.account_id}
                    className="space-y-1 rounded border border-border px-3 py-2"
                  >
                    <div className="flex items-center justify-between">
                      <span className="font-medium">{acct.name}</span>
                      <span className="font-mono text-xs">
                        {acct.base_currency} {acct.cash_balance}
                      </span>
                    </div>
                    <div className="flex justify-between text-xs text-muted-foreground">
                      <span>Available: {acct.available_cash}</span>
                      <span>
                        Unrealized P&amp;L:{" "}
                        {acct.unrealized_pnl ?? "Unavailable (no stored bars)"}
                      </span>
                    </div>
                  </li>
                ))}
              </ul>
            )}
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <div className="flex items-center justify-between">
              <CardTitle className="flex items-center gap-2">
                <ClipboardList className="h-4 w-4" aria-hidden="true" />
                <span>Paper OMS Orders</span>
              </CardTitle>
              <Badge variant="secondary">{state.orders.length}</Badge>
            </div>
            <CardDescription>Audited order lifecycle &amp; risk rejections</CardDescription>
          </CardHeader>
          <CardContent className="text-sm">
            {state.orders.length === 0 ? (
              <p className="text-muted-foreground">
                No paper orders submitted yet.
              </p>
            ) : (
              <ul className="space-y-2">
                {state.orders.slice(0, 8).map((ord) => (
                  <li
                    key={ord.id}
                    className="flex items-center justify-between rounded border border-border px-3 py-2"
                  >
                    <span className="font-mono text-xs">
                      {ord.side} {ord.quantity} ({ord.order_type})
                    </span>
                    <Badge variant="outline">{ord.status}</Badge>
                  </li>
                ))}
              </ul>
            )}
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <div className="flex items-center justify-between">
              <CardTitle className="flex items-center gap-2">
                <ShieldAlert className="h-4 w-4" aria-hidden="true" />
                <span>Risk Policy &amp; Audit Events</span>
              </CardTitle>
              <Badge variant="secondary">{state.audits.length} events</Badge>
            </div>
            <CardDescription>Pre-trade limits (short selling disabled)</CardDescription>
          </CardHeader>
          <CardContent className="space-y-2 text-sm">
            {state.riskPolicy ? (
              <div className="rounded border border-border px-3 py-2 text-xs">
                <div>Max notional: {state.riskPolicy.max_order_notional}</div>
                <div>Max position %: {state.riskPolicy.max_position_pct}</div>
                <div>
                  Short selling: {String(state.riskPolicy.allow_short_selling)}
                </div>
              </div>
            ) : (
              <p className="text-muted-foreground">
                Risk policy unavailable until database is configured.
              </p>
            )}
          </CardContent>
        </Card>
      </div>
    </section>
  );
}
