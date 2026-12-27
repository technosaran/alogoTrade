"use client";

import * as React from "react";
import {
  AlertTriangle,
  CalendarClock,
  CheckCircle2,
  Coins,
  Globe2,
  RefreshCw,
  Search,
  ShieldAlert,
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
  type CrossMarketRiskPayload,
  type ExchangeRegistryItem,
  fetchCrossMarketRisk,
  fetchFxRates,
  fetchGlobalAccountValuation,
  fetchGlobalExchanges,
  fetchProviderMatrix,
  type FxRateItem,
  type GlobalProviderMatrixPayload,
  type GlobalValuationPayload,
  type InstrumentResolutionPayload,
  recordFxRate,
  resolveGlobalInstruments,
} from "@/lib/global-markets-api";
import { type CalendarSummaryItem, fetchCalendars } from "@/lib/research-api";

function tierBadge(tier: string): "success" | "warning" | "secondary" {
  if (tier === "PRIMARY_SUPPORTED") return "success";
  if (tier === "RESEARCH_IMPORT_ONLY") return "warning";
  return "secondary";
}

function fmt(val: string | null | undefined, suffix = ""): string {
  if (val === null || val === undefined || val === "") return "Unavailable";
  return `${val}${suffix}`;
}

export function GlobalMarketsWorkspace() {
  const [loading, setLoading] = React.useState(true);
  const [busy, setBusy] = React.useState<string | null>(null);
  const [errorBanner, setErrorBanner] = React.useState<string | null>(null);
  const [noticeBanner, setNoticeBanner] = React.useState<string | null>(null);

  const [accounts, setAccounts] = React.useState<AccountSnapshotItem[]>([]);
  const [selectedAccountId, setSelectedAccountId] = React.useState<string>("");
  const [exchanges, setExchanges] = React.useState<ExchangeRegistryItem[]>([]);
  const [calendars, setCalendars] = React.useState<CalendarSummaryItem[]>([]);
  const [matrix, setMatrix] = React.useState<GlobalProviderMatrixPayload | null>(null);
  const [fxRates, setFxRates] = React.useState<FxRateItem[]>([]);
  const [valuation, setValuation] = React.useState<GlobalValuationPayload | null>(null);
  const [crossRisk, setCrossRisk] = React.useState<CrossMarketRiskPayload | null>(null);

  const [searchQuery, setSearchQuery] = React.useState("TCS");
  const [searchExchange, setSearchExchange] = React.useState("");
  const [resolution, setResolution] = React.useState<InstrumentResolutionPayload | null>(null);

  const [fxBase, setFxBase] = React.useState("USD");
  const [fxQuote, setFxQuote] = React.useState("INR");
  const [fxRateVal, setFxRateVal] = React.useState("85.50");
  const [fxSource, setFxSource] = React.useState("rbi_reference_csv");

  const loadAccountGlobal = React.useCallback(async (acctId: string) => {
    const [valRes, riskRes] = await Promise.all([
      fetchGlobalAccountValuation(acctId),
      fetchCrossMarketRisk(acctId),
    ]);
    if (valRes.ok && valRes.payload?.data) setValuation(valRes.payload.data);
    if (riskRes.ok && riskRes.payload?.data) setCrossRisk(riskRes.payload.data);
  }, []);

  React.useEffect(() => {
    let active = true;
    async function init() {
      const [acctRes, exRes, calRes, matRes, fxRes] = await Promise.all([
        fetchAccounts(),
        fetchGlobalExchanges(),
        fetchCalendars(),
        fetchProviderMatrix(),
        fetchFxRates(),
      ]);
      if (!active) return;
      if (exRes.ok && exRes.payload?.data) setExchanges(exRes.payload.data);
      if (calRes.ok && calRes.payload?.data) setCalendars(calRes.payload.data);
      if (matRes.ok && matRes.payload?.data) setMatrix(matRes.payload.data);
      if (fxRes.ok && fxRes.payload?.data) setFxRates(fxRes.payload.data);
      if (acctRes.ok && acctRes.payload?.data) {
        const accts = acctRes.payload.data;
        setAccounts(accts);
        const firstId = accts[0]?.account_id ?? "";
        if (firstId) {
          setSelectedAccountId(firstId);
          await loadAccountGlobal(firstId);
        }
      } else {
        setErrorBanner(
          acctRes.networkError ?? acctRes.payload?.error?.message ?? "Failed to load accounts.",
        );
      }
      if (active) setLoading(false);
    }
    void init();
    return () => {
      active = false;
    };
  }, [loadAccountGlobal]);

  async function handleSearch(e: React.FormEvent) {
    e.preventDefault();
    if (!searchQuery.trim()) return;
    setBusy("search");
    setErrorBanner(null);
    const res = await resolveGlobalInstruments(searchQuery, searchExchange);
    setBusy(null);
    if (!res.ok || !res.payload?.data) {
      setErrorBanner(res.networkError ?? res.payload?.error?.message ?? "Resolution failed.");
      return;
    }
    setResolution(res.payload.data);
  }

  async function handleRecordFx(e: React.FormEvent) {
    e.preventDefault();
    setBusy("fx");
    setErrorBanner(null);
    setNoticeBanner(null);
    const res = await recordFxRate({
      base_currency: fxBase,
      quote_currency: fxQuote,
      rate: fxRateVal,
      effective_at: new Date().toISOString(),
      source: fxSource,
      provenance_note: "Recorded in Global Markets workspace",
    });
    setBusy(null);
    if (!res.ok || !res.payload?.data) {
      setErrorBanner(res.networkError ?? res.payload?.error?.message ?? "FX recording failed.");
      return;
    }
    setNoticeBanner(`Recorded PIT FX rate ${res.payload.data.pair} = ${res.payload.data.rate}.`);
    const fxList = await fetchFxRates();
    if (fxList.ok && fxList.payload?.data) setFxRates(fxList.payload.data);
    if (selectedAccountId) await loadAccountGlobal(selectedAccountId);
  }

  if (loading && exchanges.length === 0) {
    return <div className="p-8 text-sm text-muted-foreground">Loading Global Markets workspace...</div>;
  }

  return (
    <div className="space-y-6">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
        <div>
          <h2 className="text-2xl font-bold tracking-tight">
            Global Markets &amp; Multi-Exchange Infrastructure
          </h2>
          <p className="text-sm text-muted-foreground">
            Exchange registry, canonical EXCHANGE:SYMBOL identity, DST calendars, free provider
            capabilities, multi-currency FX provenance &amp; cross-market risk.
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <select
            aria-label="Global Valuation Account"
            value={selectedAccountId}
            onChange={(e) => {
              setSelectedAccountId(e.target.value);
              void loadAccountGlobal(e.target.value);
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
            onClick={() => selectedAccountId && void loadAccountGlobal(selectedAccountId)}
          >
            <RefreshCw className="mr-1.5 h-3.5 w-3.5" /> Refresh Valuation
          </Button>
        </div>
      </div>

      {matrix && !matrix.realtime_global_data_available ? (
        <div className="rounded-md border border-amber-500/40 bg-amber-500/10 px-4 py-3 text-xs text-amber-800 dark:text-amber-300">
          <ShieldAlert className="mr-1.5 inline h-4 w-4" />
          {matrix.disclaimer}
        </div>
      ) : null}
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

      {/* Exchange Registry & Honest Operational Support Tiers */}
      <Card>
        <CardHeader>
          <CardTitle className="flex items-center gap-2 text-base">
            <Globe2 className="h-4 w-4" /> Exchange Registry &amp; Support Status ({exchanges.length})
          </CardTitle>
          <CardDescription>
            NSE is primary supported; international &amp; BSE exchanges explicitly disclose research
            import and settlement limitations
          </CardDescription>
        </CardHeader>
        <CardContent className="overflow-x-auto text-xs">
          <table className="w-full text-left">
            <thead className="border-b border-border text-muted-foreground">
              <tr>
                <th className="py-1.5 pr-3">Exchange</th>
                <th className="py-1.5 pr-3">Country / Ccy</th>
                <th className="py-1.5 pr-3">Timezone / Cycle</th>
                <th className="py-1.5 pr-3">Support Tier</th>
                <th className="py-1.5 pr-3">Providers</th>
                <th className="py-1.5">Disclosed Limitations</th>
              </tr>
            </thead>
            <tbody>
              {exchanges.map((ex) => (
                <tr key={ex.code} className="border-b border-border/40 align-top">
                  <td className="py-2 pr-3 font-mono font-semibold">
                    {ex.code} ({ex.mic_code})
                    <div className="font-sans text-[11px] font-normal text-muted-foreground">
                      {ex.canonical_name}
                    </div>
                  </td>
                  <td className="py-2 pr-3 font-mono">
                    {ex.country_code} · {ex.trading_currency}
                  </td>
                  <td className="py-2 pr-3 font-mono">
                    {ex.timezone} ({ex.settlement_cycle})
                  </td>
                  <td className="py-2 pr-3">
                    <Badge variant={tierBadge(ex.support_tier)}>{ex.support_tier}</Badge>
                  </td>
                  <td className="py-2 pr-3 font-mono text-[11px]">
                    {ex.compatible_providers.join(", ")}
                  </td>
                  <td className="py-2 text-[11px] text-muted-foreground">
                    {ex.limitations.join(" ") || "None"}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </CardContent>
      </Card>

      {/* Instrument Search & Calendar Status */}
      <div className="grid gap-4 lg:grid-cols-2">
        <Card>
          <CardHeader>
            <CardTitle className="flex items-center gap-2 text-base">
              <Search className="h-4 w-4" /> Exchange-Qualified Symbol Resolution
            </CardTitle>
            <CardDescription>
              Detects cross-exchange ticker collisions and surfaces delisted/suspended status
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-3 text-xs">
            <form onSubmit={handleSearch} className="flex flex-wrap gap-2">
              <input
                aria-label="Symbol or EXCHANGE:SYMBOL"
                value={searchQuery}
                onChange={(e) => setSearchQuery(e.target.value)}
                placeholder="TCS or NSE:TCS"
                className="h-8 flex-1 rounded border border-input bg-background px-2 font-mono"
              />
              <input
                aria-label="Optional Exchange Filter"
                value={searchExchange}
                onChange={(e) => setSearchExchange(e.target.value)}
                placeholder="Exchange (optional)"
                className="h-8 w-36 rounded border border-input bg-background px-2 font-mono"
              />
              <Button type="submit" size="sm" disabled={busy !== null}>
                Resolve Symbol
              </Button>
            </form>
            {resolution ? (
              <div className="space-y-2">
                {resolution.collision_detected && resolution.warning ? (
                  <div className="rounded border border-amber-500/40 bg-amber-500/10 p-2 text-[11px]">
                    {resolution.warning}
                  </div>
                ) : null}
                {resolution.matches.length === 0 ? (
                  <p className="text-muted-foreground">No matching instruments registered.</p>
                ) : (
                  resolution.matches.map((m) => (
                    <div
                      key={m.instrument_id}
                      className="flex items-center justify-between rounded border border-border p-2 font-mono text-[11px]"
                    >
                      <span>
                        {m.canonical_symbol} ({m.currency}, {m.timezone})
                      </span>
                      <Badge variant={m.is_tradable ? "success" : "warning"}>
                        {m.lifecycle_status}
                      </Badge>
                    </div>
                  ))
                )}
              </div>
            ) : null}
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <CardTitle className="flex items-center gap-2 text-base">
              <CalendarClock className="h-4 w-4" /> Market Calendars &amp; Provider Health
            </CardTitle>
            <CardDescription>
              Unverified sample schedules stay explicitly marked; no silent verification
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-2 text-xs">
            {calendars.map((c) => (
              <div
                key={c.code}
                className="flex items-center justify-between rounded border border-border/60 px-2.5 py-1.5 font-mono text-[11px]"
              >
                <span>
                  {c.code} ({c.exchange}) · {c.timezone} [{c.session_open_local}-
                  {c.session_close_local}]
                </span>
                <Badge variant={c.verification_status === "VERIFIED" ? "success" : "warning"}>
                  {c.verification_status}
                </Badge>
              </div>
            ))}
          </CardContent>
        </Card>
      </div>

      {/* Multi-Currency FX Rates, Global Valuation & Cross-Market Risk */}
      <div className="grid gap-4 lg:grid-cols-2">
        <Card>
          <CardHeader>
            <CardTitle className="flex items-center gap-2 text-base">
              <Coins className="h-4 w-4" /> Point-in-Time FX Registry ({fxRates.length})
            </CardTitle>
            <CardDescription>
              No automatic FX conversion; missing or stale FX marks base valuation unavailable
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-3 text-xs">
            <form onSubmit={handleRecordFx} className="grid grid-cols-5 gap-2">
              <input
                aria-label="FX Base"
                value={fxBase}
                onChange={(e) => setFxBase(e.target.value)}
                className="h-8 rounded border border-input bg-background px-2 font-mono uppercase"
              />
              <input
                aria-label="FX Quote"
                value={fxQuote}
                onChange={(e) => setFxQuote(e.target.value)}
                className="h-8 rounded border border-input bg-background px-2 font-mono uppercase"
              />
              <input
                aria-label="FX Rate"
                value={fxRateVal}
                onChange={(e) => setFxRateVal(e.target.value)}
                className="h-8 rounded border border-input bg-background px-2 font-mono"
              />
              <input
                aria-label="FX Source"
                value={fxSource}
                onChange={(e) => setFxSource(e.target.value)}
                className="h-8 rounded border border-input bg-background px-2 font-mono"
              />
              <Button type="submit" size="sm" disabled={busy !== null}>
                Record FX
              </Button>
            </form>
            <div className="max-h-40 space-y-1 overflow-y-auto font-mono text-[11px]">
              {fxRates.length === 0 ? (
                <p className="text-muted-foreground">No FX rates recorded yet.</p>
              ) : (
                fxRates.slice(0, 12).map((fx) => (
                  <div
                    key={fx.id}
                    className="flex items-center justify-between border-b border-border/40 py-1"
                  >
                    <span>
                      {fx.pair} = {fx.rate} ({fx.source})
                    </span>
                    <Badge variant="secondary">{fx.verification_status}</Badge>
                  </div>
                ))
              )}
            </div>
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <CardTitle className="text-base">
              Multi-Currency Valuation &amp; Cross-Market Risk
            </CardTitle>
            <CardDescription>
              Policy: {valuation?.valuation_timestamp_policy ?? "EXCHANGE_LOCAL_CLOSE_UTC_ALIGNED"}
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-3 text-xs">
            {valuation ? (
              <div className="space-y-3">
                <div className="flex flex-wrap gap-2">
                  <Badge variant={valuation.fx_complete ? "success" : "warning"}>
                    FX: {valuation.fx_complete ? "COMPLETE" : "UNAVAILABLE"}
                  </Badge>
                  <Badge variant={valuation.price_complete ? "success" : "warning"}>
                    Prices: {valuation.price_complete ? "COMPLETE" : "UNAVAILABLE"}
                  </Badge>
                  <Badge variant={valuation.valuation_complete ? "success" : "warning"}>
                    Valuation: {valuation.valuation_complete ? "COMPLETE" : "INCOMPLETE"}
                  </Badge>
                </div>
                <div className="grid grid-cols-2 gap-2 sm:grid-cols-3">
                  <div>
                    <div className="text-muted-foreground">Base Equity</div>
                    <div className="font-mono font-semibold">{fmt(valuation.total_equity_base)}</div>
                  </div>
                  <div>
                    <div className="text-muted-foreground">FX Translation P&amp;L</div>
                    <div className="font-mono font-semibold">
                      {fmt(valuation.total_fx_translation_pnl_base)}
                    </div>
                  </div>
                  <div>
                    <div className="text-muted-foreground">Currency HHI</div>
                    <div className="font-mono font-semibold">
                      {fmt(valuation.currency_hhi_concentration)}
                    </div>
                  </div>
                  <div>
                    <div className="text-muted-foreground">Cross-Market Vol</div>
                    <div className="font-mono font-semibold">
                      {fmt(crossRisk?.annualized_volatility_pct, "%")}
                    </div>
                  </div>
                  <div>
                    <div className="text-muted-foreground">Close Spread</div>
                    <div className="font-mono font-semibold">
                      {fmt(crossRisk?.max_close_spread_hours, "h")}
                    </div>
                  </div>
                  <div>
                    <div className="text-muted-foreground">Risk Status</div>
                    <Badge variant={crossRisk?.status === "VERIFIED" ? "success" : "warning"}>
                      {crossRisk?.status ?? "UNAVAILABLE"}
                    </Badge>
                  </div>
                </div>
              </div>
            ) : (
              <p className="text-muted-foreground">Select an account to view multi-currency valuation.</p>
            )}
            {valuation?.warnings?.length ? (
              <div className="space-y-1 text-[11px] text-amber-700 dark:text-amber-300">
                {valuation.warnings.map((w, i) => (
                  <div key={i}>• {w}</div>
                ))}
              </div>
            ) : null}
          </CardContent>
        </Card>
      </div>
    </div>
  );
}
