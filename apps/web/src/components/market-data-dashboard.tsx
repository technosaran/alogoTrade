"use client";

import * as React from "react";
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
  createCorporateAction,
  createProviderMapping,
  fetchAdjustedBars,
  fetchCalendarOverrides,
  fetchCorporateActions,
  fetchMarketDataDashboard,
  fetchPhase8Instruments,
  fetchProviderHealth,
  fetchProviderMappings,
  ingestMarketDataBatch,
  reconcileCorporateActions,
  recordDataQualitySnapshot,
  updateInstrumentLifecycle,
  type AdjustedSeriesItem,
  type CalendarOverrideItem,
  type CorporateActionDiscrepancyItem,
  type CorporateActionItem,
  type InstrumentProviderMappingItem,
  type MarketDataDashboardItem,
  type Phase8InstrumentItem,
  type ProviderHealthItem,
} from "@/lib/market-data-api";
import { fetchCalendars, type CalendarSummaryItem } from "@/lib/research-api";

type TabId = "overview" | "providers" | "instruments" | "calendars_ca";

export function MarketDataDashboard() {
  const [activeTab, setActiveTab] = React.useState<TabId>("overview");
  const [timeframe, setTimeframe] = React.useState<"1d" | "15m" | "5m" | "1h" | "1m">("1d");
  const [loading, setLoading] = React.useState<boolean>(true);
  const [statusMessage, setStatusMessage] = React.useState<string | null>(null);
  const [errorMessage, setErrorMessage] = React.useState<string | null>(null);

  const [dashboard, setDashboard] = React.useState<MarketDataDashboardItem | null>(null);
  const [providerHealth, setProviderHealth] = React.useState<ProviderHealthItem[]>([]);
  const [instruments, setInstruments] = React.useState<Phase8InstrumentItem[]>([]);
  const [searchQuery, setSearchQuery] = React.useState<string>("");
  const [mappings, setMappings] = React.useState<InstrumentProviderMappingItem[]>([]);
  const [calendars, setCalendars] = React.useState<CalendarSummaryItem[]>([]);
  const [selectedCal, setSelectedCal] = React.useState<string>("NSE_CASH");
  const [calOverrides, setCalOverrides] = React.useState<CalendarOverrideItem[]>([]);
  const [corporateActions, setCorporateActions] = React.useState<CorporateActionItem[]>([]);
  const [caDiscrepancies, setCaDiscrepancies] = React.useState<
    CorporateActionDiscrepancyItem[]
  >([]);
  const [adjustedSeries, setAdjustedSeries] = React.useState<AdjustedSeriesItem | null>(null);

  // Forms
  const [selectedInstrumentId, setSelectedInstrumentId] = React.useState<string>("");
  const [ingestProvider, setIngestProvider] = React.useState<
    "csv" | "nse_bhavcopy_csv" | "stooq_eod"
  >("csv");
  const [ingestCsvText, setIngestCsvText] = React.useState<string>("");
  const [stooqSymbol, setStooqSymbol] = React.useState<string>("");
  const [mappingProvider, setMappingProvider] = React.useState<string>("stooq_eod");
  const [mappingSymbol, setMappingSymbol] = React.useState<string>("");
  const [caActionType, setCaActionType] = React.useState<string>("SPLIT");
  const [caExDate, setCaExDate] = React.useState<string>("2026-06-01");
  const [caRatio, setCaRatio] = React.useState<string>("2.0");
  const [caCash, setCaCash] = React.useState<string>("0");
  const [caSubPrice, setCaSubPrice] = React.useState<string>("");
  const [caRightsExisting, setCaRightsExisting] = React.useState<string>("");
  const [caRightsNew, setCaRightsNew] = React.useState<string>("");
  const [caNote, setCaNote] = React.useState<string>("");
  const [adjIncludeDividends, setAdjIncludeDividends] = React.useState<boolean>(false);
  const [adjPolicy, setAdjPolicy] = React.useState<"VERIFIED_ONLY" | "INCLUDE_UNVERIFIED">(
    "VERIFIED_ONLY",
  );
  const [adjCutoffMode, setAdjCutoffMode] = React.useState<
    "CURRENT_RETROSPECTIVE" | "POINT_IN_TIME"
  >("CURRENT_RETROSPECTIVE");

  const applyResults = React.useCallback(
    (
      dashRes: Awaited<ReturnType<typeof fetchMarketDataDashboard>>,
      healthRes: Awaited<ReturnType<typeof fetchProviderHealth>>,
      instRes: Awaited<ReturnType<typeof fetchPhase8Instruments>>,
      mapRes: Awaited<ReturnType<typeof fetchProviderMappings>>,
      calRes: Awaited<ReturnType<typeof fetchCalendars>>,
      caRes: Awaited<ReturnType<typeof fetchCorporateActions>>,
      ovRes: Awaited<ReturnType<typeof fetchCalendarOverrides>>,
    ) => {
      if (dashRes.ok && dashRes.payload?.data) {
        setDashboard(dashRes.payload.data);
        setErrorMessage(null);
      } else if (!dashRes.ok) {
        setErrorMessage(
          dashRes.payload?.error?.message ??
            dashRes.networkError ??
            "Failed to load market data dashboard.",
        );
      }
      if (healthRes.ok && healthRes.payload?.data) {
        setProviderHealth(healthRes.payload.data);
      }
      if (instRes.ok && instRes.payload?.data) {
        setInstruments(instRes.payload.data);
        setSelectedInstrumentId((prev) =>
          !prev && instRes.payload?.data && instRes.payload.data.length > 0
            ? instRes.payload.data[0].id
            : prev,
        );
      }
      if (mapRes.ok && mapRes.payload?.data) {
        setMappings(mapRes.payload.data);
      }
      if (calRes.ok && calRes.payload?.data) {
        setCalendars(calRes.payload.data);
      }
      if (caRes.ok && caRes.payload?.data) {
        setCorporateActions(caRes.payload.data);
      }
      if (ovRes.ok && ovRes.payload?.data) {
        setCalOverrides(ovRes.payload.data);
      }
      setLoading(false);
    },
    [],
  );

  const loadAll = React.useCallback(async () => {
    setLoading(true);
    setErrorMessage(null);
    const results = await Promise.all([
      fetchMarketDataDashboard(timeframe),
      fetchProviderHealth(false),
      fetchPhase8Instruments(searchQuery),
      fetchProviderMappings(),
      fetchCalendars(),
      fetchCorporateActions(),
      fetchCalendarOverrides(selectedCal),
    ]);
    applyResults(...results);
  }, [timeframe, searchQuery, selectedCal, applyResults]);

  React.useEffect(() => {
    let active = true;
    void (async () => {
      const results = await Promise.all([
        fetchMarketDataDashboard(timeframe),
        fetchProviderHealth(false),
        fetchPhase8Instruments(searchQuery),
        fetchProviderMappings(),
        fetchCalendars(),
        fetchCorporateActions(),
        fetchCalendarOverrides(selectedCal),
      ]);
      if (!active) return;
      applyResults(...results);
    })();
    return () => {
      active = false;
    };
  }, [timeframe, searchQuery, selectedCal, applyResults]);

  async function handleIngestSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (!selectedInstrumentId) return;
    setErrorMessage(null);
    setStatusMessage(null);
    const res = await ingestMarketDataBatch({
      instrument_id: selectedInstrumentId,
      provider: ingestProvider,
      timeframe,
      ...(ingestProvider === "stooq_eod"
        ? { stooq_symbol: stooqSymbol }
        : { csv_text: ingestCsvText }),
    });
    if (res.ok) {
      setStatusMessage("Market data ingestion run persisted.");
      await loadAll();
    } else {
      setErrorMessage(
        res.payload?.error?.message ?? res.networkError ?? "Ingestion failed.",
      );
    }
  }

  async function handleSnapshot(instrumentId: string) {
    setErrorMessage(null);
    const res = await recordDataQualitySnapshot(instrumentId, timeframe);
    if (res.ok) {
      setStatusMessage("Quality snapshot recorded to data_quality_events.");
      await loadAll();
    } else {
      setErrorMessage(
        res.payload?.error?.message ?? res.networkError ?? "Snapshot failed.",
      );
    }
  }

  async function handleLoadAdjusted(
    instrumentId: string,
    overridePolicy?: "VERIFIED_ONLY" | "INCLUDE_UNVERIFIED",
    overrideDiv?: boolean,
    overrideCutoffMode?: "CURRENT_RETROSPECTIVE" | "POINT_IN_TIME",
  ) {
    setErrorMessage(null);
    const pol = overridePolicy ?? adjPolicy;
    const incDiv = overrideDiv ?? adjIncludeDividends;
    const cMode = overrideCutoffMode ?? adjCutoffMode;
    const res = await fetchAdjustedBars(instrumentId, timeframe, {
      includeDividends: incDiv,
      eligibilityPolicy: pol,
      includeUnverified: pol === "INCLUDE_UNVERIFIED",
      cutoffMode: cMode,
    });
    if (res.ok && res.payload?.data) {
      setAdjustedSeries(res.payload.data);
    } else {
      setErrorMessage(
        res.payload?.error?.message ?? res.networkError ?? "Failed to compute adjusted bars.",
      );
    }
  }

  async function handleReconcileCa(instrumentId: string) {
    setErrorMessage(null);
    const res = await reconcileCorporateActions(instrumentId, timeframe);
    if (res.ok && res.payload?.data) {
      setCaDiscrepancies(res.payload.data);
      setStatusMessage(`CA reconciliation completed (${res.payload.data.length} findings).`);
      await loadAll();
    } else {
      setErrorMessage(
        res.payload?.error?.message ?? res.networkError ?? "CA reconciliation failed.",
      );
    }
  }

  async function handleLifecycleChange(instrumentId: string, nextStatus: string) {
    setErrorMessage(null);
    const res = await updateInstrumentLifecycle(instrumentId, {
      lifecycle_status: nextStatus,
      reason: `Operator lifecycle update to ${nextStatus}`,
    });
    if (res.ok) {
      setStatusMessage(`Instrument lifecycle updated to ${nextStatus}.`);
      await loadAll();
    } else {
      setErrorMessage(
        res.payload?.error?.message ?? res.networkError ?? "Lifecycle update failed.",
      );
    }
  }

  async function handleAddMapping(e: React.FormEvent) {
    e.preventDefault();
    if (!selectedInstrumentId || !mappingSymbol.trim()) return;
    setErrorMessage(null);
    const res = await createProviderMapping(selectedInstrumentId, {
      provider: mappingProvider,
      provider_symbol: mappingSymbol.trim(),
    });
    if (res.ok) {
      setMappingSymbol("");
      setStatusMessage("Provider symbol mapping saved.");
      await loadAll();
    } else {
      setErrorMessage(
        res.payload?.error?.message ?? res.networkError ?? "Mapping failed.",
      );
    }
  }

  async function handleCreateCa(e: React.FormEvent) {
    e.preventDefault();
    if (!selectedInstrumentId) return;
    setErrorMessage(null);
    const hasSharesNR = Boolean(caRightsExisting.trim() && caRightsNew.trim());
    const hasPartialSharesNR =
      Boolean(caRightsExisting.trim()) !== Boolean(caRightsNew.trim());
    if (caActionType === "RIGHTS") {
      if (!caSubPrice.trim()) {
        setErrorMessage("RIGHTS action requires a positive Subscription Price S.");
        return;
      }
      if (hasPartialSharesNR) {
        setErrorMessage(
          "Provide both Existing Shares (N) and New Rights Shares (R), or neither.",
        );
        return;
      }
      if (!hasSharesNR && !caRatio.trim()) {
        setErrorMessage(
          "RIGHTS action requires both Existing/New shares (N & R) or an explicit positive R/N ratio.",
        );
        return;
      }
    }
    const res = await createCorporateAction({
      instrument_id: selectedInstrumentId,
      action_type: caActionType,
      ex_date: caExDate,
      ...(caRatio.trim() ? { ratio: caRatio.trim() } : {}),
      cash_amount: caCash,
      ...(caActionType === "RIGHTS" && caSubPrice.trim()
        ? { subscription_price: caSubPrice.trim() }
        : {}),
      ...(caActionType === "RIGHTS" && hasSharesNR
        ? {
            rights_existing_shares: caRightsExisting.trim(),
            rights_new_shares: caRightsNew.trim(),
          }
        : {}),
      note: caNote,
    });
    if (res.ok) {
      setCaNote("");
      setCaSubPrice("");
      setCaRightsExisting("");
      setCaRightsNew("");
      setStatusMessage("Corporate action recorded as UNVERIFIED_MANUAL.");
      await loadAll();
    } else {
      setErrorMessage(
        res.payload?.error?.message ?? res.networkError ?? "Corporate action failed.",
      );
    }
  }

  return (
    <div className="space-y-6">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
        <div>
          <h2 className="text-xl font-semibold tracking-tight">
            Market Data &amp; Exchange Infrastructure
          </h2>
          <p className="text-xs text-muted-foreground">
            Offline CSV, NSE Bhavcopy, free EOD provenance, calendar coverage, and corporate-action integrity.
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <Badge variant="warning">ZERO-COST / DELAYED RESEARCH &amp; PAPER ONLY</Badge>
          <select
            aria-label="Dashboard Timeframe"
            className="rounded-md border border-border bg-background px-2.5 py-1.5 text-xs"
            value={timeframe}
            onChange={(e) =>
              setTimeframe(e.target.value as "1d" | "15m" | "5m" | "1h" | "1m")
            }
          >
            <option value="1d">1d (EOD)</option>
            <option value="15m">15m</option>
            <option value="5m">5m</option>
            <option value="1h">1h</option>
            <option value="1m">1m</option>
          </select>
          <Button size="sm" variant="outline" onClick={() => void loadAll()}>
            Refresh
          </Button>
        </div>
      </div>

      <div className="flex flex-wrap gap-2 border-b border-border pb-3">
        {(
          [
            ["overview", "Coverage & Ingestion"],
            ["providers", "Providers & Runs"],
            ["instruments", "Instruments & Mappings"],
            ["calendars_ca", "Calendars & Corporate Actions"],
          ] as const
        ).map(([id, label]) => (
          <Button
            key={id}
            size="sm"
            variant={activeTab === id ? "default" : "outline"}
            onClick={() => setActiveTab(id)}
          >
            {label}
          </Button>
        ))}
      </div>

      {statusMessage && (
        <div className="rounded-md border border-emerald-500/40 bg-emerald-500/10 px-3 py-2 text-xs text-emerald-700 dark:text-emerald-300">
          {statusMessage}
        </div>
      )}
      {errorMessage && (
        <div className="rounded-md border border-rose-500/40 bg-rose-500/10 px-3 py-2 text-xs text-rose-700 dark:text-rose-300">
          {errorMessage}
        </div>
      )}

      {activeTab === "overview" && (
        <div className="space-y-6">
          <Card>
            <CardHeader>
              <CardTitle className="text-base">Multi-Instrument Data Coverage</CardTitle>
              <CardDescription>
                Bar counts, delay classification, missing intervals, conflicts, and execution readiness.
              </CardDescription>
            </CardHeader>
            <CardContent>
              {loading && !dashboard ? (
                <p className="text-xs text-muted-foreground">Loading coverage...</p>
              ) : (dashboard?.instruments.length ?? 0) === 0 ? (
                <p className="text-xs text-muted-foreground">
                  No instruments registered yet.
                </p>
              ) : (
                <div className="overflow-x-auto">
                  <table className="w-full text-left text-xs">
                    <thead>
                      <tr className="border-b border-border text-muted-foreground">
                        <th className="py-2 pr-3">Instrument</th>
                        <th className="py-2 pr-3">Lifecycle</th>
                        <th className="py-2 pr-3">Bars</th>
                        <th className="py-2 pr-3">Gaps / Conflicts</th>
                        <th className="py-2 pr-3">Delay</th>
                        <th className="py-2 pr-3">Readiness</th>
                        <th className="py-2">Actions</th>
                      </tr>
                    </thead>
                    <tbody>
                      {dashboard?.instruments.map((row) => (
                        <tr key={row.instrument_id} className="border-b border-border/50">
                          <td className="py-2 pr-3 font-medium">
                            {row.exchange}:{row.symbol}
                          </td>
                          <td className="py-2 pr-3">
                            <Badge
                              variant={
                                (row.lifecycle_status ?? "ACTIVE") === "ACTIVE"
                                  ? "success"
                                  : "destructive"
                              }
                            >
                              {row.lifecycle_status ?? "ACTIVE"}
                            </Badge>
                          </td>
                          <td className="py-2 pr-3">{row.bar_count}</td>
                          <td className="py-2 pr-3">
                            {row.missing_interval_count} gaps / {row.conflicted_event_count ?? 0} conflicts
                          </td>
                          <td className="py-2 pr-3">
                            {row.has_delayed_data
                              ? `DELAYED (${row.max_delay_minutes}m)`
                              : "UNMARKED"}
                          </td>
                          <td className="py-2 pr-3">
                            <Badge variant={row.execution_ready ? "success" : "warning"}>
                              {row.execution_status}
                            </Badge>
                          </td>
                          <td className="flex gap-2 py-2">
                            <Button
                              size="sm"
                              variant="outline"
                              onClick={() => void handleSnapshot(row.instrument_id)}
                            >
                              Snapshot
                            </Button>
                            <Button
                              size="sm"
                              variant="outline"
                              onClick={() => void handleLoadAdjusted(row.instrument_id)}
                            >
                              Adj View
                            </Button>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </CardContent>
          </Card>

          <div className="grid gap-6 md:grid-cols-2">
            <Card>
              <CardHeader>
                <CardTitle className="text-base">Ingest Market Data</CardTitle>
                <CardDescription>
                  CSV, NSE Bhavcopy CSV (classic or UDiFF), or Stooq delayed EOD.
                </CardDescription>
              </CardHeader>
              <CardContent>
                <form className="space-y-3 text-xs" onSubmit={handleIngestSubmit}>
                  <div className="grid gap-2 sm:grid-cols-2">
                    <select
                      aria-label="Target Instrument"
                      className="rounded-md border border-border bg-background px-2 py-1.5"
                      value={selectedInstrumentId}
                      onChange={(e) => setSelectedInstrumentId(e.target.value)}
                    >
                      {instruments.map((inst) => (
                        <option key={inst.id} value={inst.id}>
                          {inst.exchange}:{inst.symbol}
                        </option>
                      ))}
                    </select>
                    <select
                      aria-label="Data Provider"
                      className="rounded-md border border-border bg-background px-2 py-1.5"
                      value={ingestProvider}
                      onChange={(e) =>
                        setIngestProvider(
                          e.target.value as "csv" | "nse_bhavcopy_csv" | "stooq_eod",
                        )
                      }
                    >
                      <option value="csv">Local CSV</option>
                      <option value="nse_bhavcopy_csv">NSE Bhavcopy CSV</option>
                      <option value="stooq_eod">Stooq Free EOD</option>
                    </select>
                  </div>
                  {ingestProvider === "stooq_eod" ? (
                    <input
                      aria-label="Stooq Symbol"
                      className="w-full rounded-md border border-border bg-background px-2.5 py-1.5"
                      placeholder="e.g. aapl.us or spy.us"
                      value={stooqSymbol}
                      onChange={(e) => setStooqSymbol(e.target.value)}
                    />
                  ) : (
                    <textarea
                      aria-label="CSV Payload"
                      className="min-h-24 w-full rounded-md border border-border bg-background p-2 font-mono text-xs"
                      placeholder="Paste OHLCV or NSE Bhavcopy CSV rows..."
                      value={ingestCsvText}
                      onChange={(e) => setIngestCsvText(e.target.value)}
                    />
                  )}
                  <Button type="submit" size="sm" disabled={!selectedInstrumentId}>
                    Ingest Bars
                  </Button>
                </form>
              </CardContent>
            </Card>

            <Card>
              <CardHeader>
                <CardTitle className="text-base">Data Quality Events &amp; Trends</CardTitle>
                <CardDescription>
                  Immutable conflict logs, CA discontinuity warnings, and quality snapshots.
                </CardDescription>
              </CardHeader>
              <CardContent className="space-y-2 text-xs">
                {(dashboard?.recent_quality_events.length ?? 0) === 0 ? (
                  <p className="text-muted-foreground">No quality events logged yet.</p>
                ) : (
                  dashboard?.recent_quality_events.slice(0, 8).map((ev) => (
                    <div
                      key={ev.id}
                      className="rounded border border-border/60 p-2"
                    >
                      <div className="flex items-center justify-between gap-2">
                        <Badge
                          variant={
                            ev.severity === "WARNING" ? "warning" : "secondary"
                          }
                        >
                          {ev.event_type}
                        </Badge>
                        <span className="text-[11px] text-muted-foreground">
                          {ev.provider} · {ev.timeframe}
                        </span>
                      </div>
                      <p className="mt-1">{ev.summary}</p>
                    </div>
                  ))
                )}
              </CardContent>
            </Card>
          </div>

          {adjustedSeries && (
            <Card>
              <CardHeader>
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div>
                    <CardTitle className="text-base">
                      Raw vs Adjusted Series ({adjustedSeries.bars.length} bars)
                    </CardTitle>
                    <CardDescription>
                      Methodology: {adjustedSeries.methodology_version} · Policy:{" "}
                      {adjustedSeries.eligibility_policy} · Scope: {adjustedSeries.cutoff_mode}
                      {adjustedSeries.ca_cutoff_date
                        ? ` (cutoff ${adjustedSeries.ca_cutoff_date})`
                        : ""}
                    </CardDescription>
                  </div>
                  <div className="flex flex-wrap items-center gap-2 text-xs">
                    <Badge
                      variant={
                        adjustedSeries.is_verified_adjustment ? "success" : "warning"
                      }
                    >
                      {adjustedSeries.is_verified_adjustment
                        ? "VERIFIED ADJUSTMENT"
                        : "EXPLORATORY / UNVERIFIED"}
                    </Badge>
                    <Badge
                      variant={
                        adjustedSeries.is_point_in_time_safe ? "secondary" : "warning"
                      }
                    >
                      {adjustedSeries.is_point_in_time_safe
                        ? "POINT-IN-TIME SAFE"
                        : "RETROSPECTIVE POST-RANGE"}
                    </Badge>
                    <Badge
                      variant={
                        adjustedSeries.adjustment_available ? "secondary" : "destructive"
                      }
                    >
                      {adjustedSeries.adjustment_available
                        ? "ADJUSTMENT AVAILABLE"
                        : "MISSING DATA / UNAVAILABLE"}
                    </Badge>
                    <select
                      aria-label="Adjustment Eligibility Policy"
                      className="rounded-md border border-border bg-background px-2 py-1"
                      value={adjPolicy}
                      onChange={(e) => {
                        const next = e.target.value as
                          | "VERIFIED_ONLY"
                          | "INCLUDE_UNVERIFIED";
                        setAdjPolicy(next);
                        void handleLoadAdjusted(
                          adjustedSeries.instrument_id,
                          next,
                          adjIncludeDividends,
                        );
                      }}
                    >
                      <option value="VERIFIED_ONLY">VERIFIED_ONLY (Default)</option>
                      <option value="INCLUDE_UNVERIFIED">
                        INCLUDE_UNVERIFIED (Exploratory)
                      </option>
                    </select>
                    <select
                      aria-label="Adjustment Cutoff Scope"
                      className="rounded-md border border-border bg-background px-2 py-1"
                      value={adjCutoffMode}
                      onChange={(e) => {
                        const nextScope = e.target.value as
                          | "CURRENT_RETROSPECTIVE"
                          | "POINT_IN_TIME";
                        setAdjCutoffMode(nextScope);
                        void handleLoadAdjusted(
                          adjustedSeries.instrument_id,
                          adjPolicy,
                          adjIncludeDividends,
                          nextScope,
                        );
                      }}
                    >
                      <option value="CURRENT_RETROSPECTIVE">Chart Retrospective</option>
                      <option value="POINT_IN_TIME">Point-in-Time (Research)</option>
                    </select>
                    <label className="flex items-center gap-1">
                      <input
                        type="checkbox"
                        checked={adjIncludeDividends}
                        onChange={(e) => {
                          const nextDiv = e.target.checked;
                          setAdjIncludeDividends(nextDiv);
                          void handleLoadAdjusted(
                            adjustedSeries.instrument_id,
                            adjPolicy,
                            nextDiv,
                          );
                        }}
                      />
                      Dividends
                    </label>
                  </div>
                </div>
              </CardHeader>
              <CardContent className="space-y-4 overflow-x-auto text-xs">
                {adjustedSeries.warnings.length > 0 && (
                  <div className="space-y-1">
                    {adjustedSeries.warnings.map((w, i) => (
                      <div
                        key={`adj-warn-${i}`}
                        className="rounded border border-amber-500/40 bg-amber-500/10 px-2.5 py-1.5"
                      >
                        {w}
                      </div>
                    ))}
                  </div>
                )}

                {adjustedSeries.unavailable_actions.length > 0 && (
                  <div className="space-y-1">
                    <p className="font-semibold">Unavailable Adjustments (Withheld)</p>
                    {adjustedSeries.unavailable_actions.map((u) => (
                      <div
                        key={u.id}
                        className="rounded border border-rose-500/40 bg-rose-500/10 px-2.5 py-1.5"
                      >
                        <strong>
                          {u.action_type} ({u.ex_date}) · {u.reason_code}:
                        </strong>{" "}
                        {u.summary}
                      </div>
                    ))}
                  </div>
                )}

                <div className="grid gap-3 md:grid-cols-2">
                  <div className="rounded border border-border/60 p-2.5">
                    <p className="mb-1.5 font-semibold">
                      Applied Actions ({adjustedSeries.applied_actions.length})
                    </p>
                    {adjustedSeries.applied_actions.length === 0 ? (
                      <p className="text-muted-foreground">No adjustments applied.</p>
                    ) : (
                      <ul className="space-y-1.5">
                        {adjustedSeries.applied_actions.map((a) => (
                          <li key={a.id} className="rounded border border-border/40 p-1.5">
                            <div className="flex items-center justify-between gap-2">
                              <span className="font-medium">
                                {a.ex_date} · {a.action_type} ({a.methodology}) · factor=
                                {a.single_event_factor}
                              </span>
                              <Badge variant={a.is_verified ? "success" : "warning"}>
                                {a.verification_status}
                              </Badge>
                            </div>
                            {a.methodology === "RIGHTS_TERP" && (
                              <p className="mt-1 font-mono text-[11px] text-muted-foreground">
                                TERP={String(a.calculation_details.terp ?? "—")} (P=
                                {String(a.calculation_details.previous_close_P ?? "—")}, N=
                                {String(a.calculation_details.existing_shares_N ?? "—")}, R=
                                {String(a.calculation_details.new_shares_R ?? "—")}, S=
                                {String(a.calculation_details.subscription_price_S ?? "—")})
                              </p>
                            )}
                            {a.methodology === "PROPORTIONAL_DIVIDEND" && (
                              <p className="mt-1 font-mono text-[11px] text-muted-foreground">
                                P={String(a.calculation_details.previous_close_P ?? "—")}, D=
                                {String(a.calculation_details.cash_dividend_D ?? "—")}
                              </p>
                            )}
                          </li>
                        ))}
                      </ul>
                    )}
                  </div>
                  <div className="rounded border border-border/60 p-2.5">
                    <p className="mb-1.5 font-semibold">
                      Excluded Actions ({adjustedSeries.excluded_actions.length})
                    </p>
                    {adjustedSeries.excluded_actions.length === 0 ? (
                      <p className="text-muted-foreground">No excluded actions.</p>
                    ) : (
                      <ul className="space-y-1.5">
                        {adjustedSeries.excluded_actions.map((ex) => (
                          <li key={ex.id} className="rounded border border-border/40 p-1.5">
                            <span className="font-medium">
                              {ex.ex_date} · {ex.action_type} ({ex.verification_status})
                            </span>
                            <p className="text-muted-foreground">{ex.reason}</p>
                          </li>
                        ))}
                      </ul>
                    )}
                  </div>
                </div>

                <table className="w-full text-left">
                  <thead>
                    <tr className="border-b border-border text-muted-foreground">
                      <th className="py-1.5 pr-3">Date</th>
                      <th className="py-1.5 pr-3">Raw Close</th>
                      <th className="py-1.5 pr-3">Adj Close</th>
                      <th className="py-1.5">Factor</th>
                    </tr>
                  </thead>
                  <tbody>
                    {adjustedSeries.bars.slice(-10).map((b) => (
                      <tr key={b.bar_timestamp} className="border-b border-border/40">
                        <td className="py-1.5 pr-3">{b.local_date}</td>
                        <td className="py-1.5 pr-3">{b.raw_close}</td>
                        <td className="py-1.5 pr-3">{b.adjusted_close}</td>
                        <td className="py-1.5">{b.adjustment_factor}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </CardContent>
            </Card>
          )}
        </div>
      )}

      {activeTab === "providers" && (
        <div className="space-y-6">
          <div className="grid gap-4 md:grid-cols-3">
            {dashboard?.providers.map((p) => {
              const health = providerHealth.find(
                (h) => h.provider_name === p.provider_name,
              );
              return (
                <Card key={p.provider_name}>
                  <CardHeader>
                    <div className="flex items-center justify-between gap-2">
                      <CardTitle className="text-sm">{p.display_name}</CardTitle>
                      <Badge variant={health?.is_available ? "success" : "warning"}>
                        {health?.status ?? "UNKNOWN"}
                      </Badge>
                    </div>
                    <CardDescription className="text-xs">
                      {p.provider_type} · Delay: {p.default_delay_minutes}m
                    </CardDescription>
                  </CardHeader>
                  <CardContent className="space-y-2 text-xs">
                    <p className="text-muted-foreground">{p.license_summary}</p>
                    <ul className="list-disc space-y-1 pl-4 text-muted-foreground">
                      {p.limitations.map((lim) => (
                        <li key={lim}>{lim}</li>
                      ))}
                    </ul>
                  </CardContent>
                </Card>
              );
            })}
          </div>

          <Card>
            <CardHeader>
              <CardTitle className="text-base">Recent Ingestion Runs &amp; Lineage</CardTitle>
              <CardDescription>
                Payload SHA-256 checksums, format adapters, and bar conflict metrics.
              </CardDescription>
            </CardHeader>
            <CardContent className="overflow-x-auto text-xs">
              <table className="w-full text-left">
                <thead>
                  <tr className="border-b border-border text-muted-foreground">
                    <th className="py-2 pr-3">Provider</th>
                    <th className="py-2 pr-3">Format</th>
                    <th className="py-2 pr-3">Inserted / Skipped / Conflicts</th>
                    <th className="py-2">Checksum</th>
                  </tr>
                </thead>
                <tbody>
                  {dashboard?.recent_runs.map((run) => (
                    <tr key={run.id} className="border-b border-border/40">
                      <td className="py-2 pr-3 font-medium">{run.provider}</td>
                      <td className="py-2 pr-3">{run.data_format}</td>
                      <td className="py-2 pr-3">
                        {run.bars_inserted} / {run.bars_skipped} / {run.bars_conflicted}
                      </td>
                      <td className="py-2 font-mono text-[11px]">
                        {run.raw_payload_checksum_sha256?.slice(0, 16) ?? "—"}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </CardContent>
          </Card>
        </div>
      )}

      {activeTab === "instruments" && (
        <div className="space-y-6">
          <Card>
            <CardHeader>
              <CardTitle className="text-base">Instrument Registry &amp; Lifecycle</CardTitle>
              <CardDescription>
                Search equities, ETFs, FX, or F&amp;O contracts and manage lifecycle states.
              </CardDescription>
            </CardHeader>
            <CardContent className="space-y-4 text-xs">
              <input
                aria-label="Search Instruments"
                className="w-full max-w-sm rounded-md border border-border bg-background px-2.5 py-1.5"
                placeholder="Search symbol, exchange, ISIN..."
                value={searchQuery}
                onChange={(e) => setSearchQuery(e.target.value)}
              />
              <div className="overflow-x-auto">
                <table className="w-full text-left">
                  <thead>
                    <tr className="border-b border-border text-muted-foreground">
                      <th className="py-2 pr-3">Instrument</th>
                      <th className="py-2 pr-3">Class</th>
                      <th className="py-2 pr-3">Status</th>
                      <th className="py-2">Actions</th>
                    </tr>
                  </thead>
                  <tbody>
                    {instruments.map((inst) => (
                      <tr key={inst.id} className="border-b border-border/40">
                        <td className="py-2 pr-3 font-medium">
                          {inst.exchange}:{inst.symbol} ({inst.currency})
                        </td>
                        <td className="py-2 pr-3">{inst.asset_class}</td>
                        <td className="py-2 pr-3">
                          <Badge
                            variant={
                              inst.lifecycle_status === "ACTIVE" ? "success" : "destructive"
                            }
                          >
                            {inst.lifecycle_status}
                          </Badge>
                        </td>
                        <td className="flex gap-2 py-2">
                          <Button
                            size="sm"
                            variant="outline"
                            onClick={() => void handleLifecycleChange(inst.id, "SUSPENDED")}
                          >
                            Suspend
                          </Button>
                          <Button
                            size="sm"
                            variant="outline"
                            onClick={() => void handleLifecycleChange(inst.id, "ACTIVE")}
                          >
                            Activate
                          </Button>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </CardContent>
          </Card>

          <Card>
            <CardHeader>
              <CardTitle className="text-base">Provider Symbol Mappings</CardTitle>
              <CardDescription>
                Conflict-free mapping between vendor tickers and canonical instruments.
              </CardDescription>
            </CardHeader>
            <CardContent className="space-y-4 text-xs">
              <form className="flex flex-wrap gap-2" onSubmit={handleAddMapping}>
                <select
                  aria-label="Mapping Instrument"
                  className="rounded-md border border-border bg-background px-2 py-1.5"
                  value={selectedInstrumentId}
                  onChange={(e) => setSelectedInstrumentId(e.target.value)}
                >
                  {instruments.map((inst) => (
                    <option key={inst.id} value={inst.id}>
                      {inst.exchange}:{inst.symbol}
                    </option>
                  ))}
                </select>
                <input
                  aria-label="Mapping Provider"
                  className="rounded-md border border-border bg-background px-2 py-1.5"
                  value={mappingProvider}
                  onChange={(e) => setMappingProvider(e.target.value)}
                />
                <input
                  aria-label="Mapping Symbol"
                  className="rounded-md border border-border bg-background px-2 py-1.5"
                  placeholder="Provider symbol (e.g. aapl.us)"
                  value={mappingSymbol}
                  onChange={(e) => setMappingSymbol(e.target.value)}
                />
                <Button type="submit" size="sm" disabled={!selectedInstrumentId}>
                  Add Mapping
                </Button>
              </form>
              {mappings.length > 0 && (
                <ul className="space-y-1">
                  {mappings.map((m) => (
                    <li key={m.id} className="rounded border border-border/50 px-2 py-1">
                      {m.provider}: <span className="font-mono">{m.provider_symbol}</span> →{" "}
                      {m.instrument_id}
                    </li>
                  ))}
                </ul>
              )}
            </CardContent>
          </Card>
        </div>
      )}

      {activeTab === "calendars_ca" && (
        <div className="space-y-6">
          <Card>
            <CardHeader>
              <CardTitle className="text-base">Exchange Calendars &amp; Overrides</CardTitle>
              <CardDescription>
                Verification status stays strictly SAMPLE_DEFAULT or USER_ATTESTED unless externally verified.
              </CardDescription>
            </CardHeader>
            <CardContent className="space-y-3 text-xs">
              <div className="flex flex-wrap gap-2">
                {calendars.map((c) => (
                  <Button
                    key={c.code}
                    size="sm"
                    variant={selectedCal === c.code ? "default" : "outline"}
                    onClick={() => setSelectedCal(c.code)}
                  >
                    {c.code} ({c.verification_status})
                  </Button>
                ))}
              </div>
              <div className="space-y-1">
                {calOverrides.map((ov) => (
                  <div
                    key={ov.id}
                    className="flex items-center justify-between rounded border border-border/50 px-2.5 py-1.5"
                  >
                    <span>
                      {ov.session_date} · {ov.name} ({ov.override_type})
                    </span>
                    <Badge variant={ov.is_closed ? "warning" : "secondary"}>
                      {ov.is_closed
                        ? "CLOSED"
                        : `${ov.open_local ?? ""}–${ov.close_local ?? ""}`}
                    </Badge>
                  </div>
                ))}
              </div>
            </CardContent>
          </Card>

          <Card>
            <CardHeader>
              <CardTitle className="text-base">
                Canonical Corporate Actions &amp; Reconciliation
              </CardTitle>
              <CardDescription>
                Record SPLIT, BONUS, DIVIDEND, RIGHTS, SYMBOL_CHANGE, MERGER, or DELISTING provenance.
              </CardDescription>
            </CardHeader>
            <CardContent className="space-y-4 text-xs">
              <form className="grid gap-2 sm:grid-cols-5" onSubmit={handleCreateCa}>
                <select
                  aria-label="CA Action Type"
                  className="rounded-md border border-border bg-background px-2 py-1.5"
                  value={caActionType}
                  onChange={(e) => {
                    const nextType = e.target.value;
                    setCaActionType(nextType);
                    if (nextType === "RIGHTS") {
                      setCaRatio("");
                    } else if (!caRatio.trim() && (nextType === "SPLIT" || nextType === "BONUS")) {
                      setCaRatio("2.0");
                    }
                  }}
                >
                  <option value="SPLIT">SPLIT</option>
                  <option value="BONUS">BONUS</option>
                  <option value="DIVIDEND">DIVIDEND</option>
                  <option value="RIGHTS">RIGHTS</option>
                  <option value="SYMBOL_CHANGE">SYMBOL_CHANGE</option>
                  <option value="MERGER">MERGER</option>
                  <option value="DELISTING">DELISTING</option>
                </select>
                <input
                  aria-label="CA Ex Date"
                  type="date"
                  className="rounded-md border border-border bg-background px-2 py-1.5"
                  value={caExDate}
                  onChange={(e) => setCaExDate(e.target.value)}
                />
                <input
                  aria-label="CA Ratio"
                  className="rounded-md border border-border bg-background px-2 py-1.5"
                  placeholder={
                    caActionType === "RIGHTS"
                      ? "Explicit R/N ratio (optional if N & R set)"
                      : "Ratio (e.g. 2.0)"
                  }
                  value={caRatio}
                  onChange={(e) => setCaRatio(e.target.value)}
                />
                <input
                  aria-label="CA Cash Amount"
                  className="rounded-md border border-border bg-background px-2 py-1.5"
                  placeholder="Cash amount"
                  value={caCash}
                  onChange={(e) => setCaCash(e.target.value)}
                />
                <input
                  aria-label="CA Note"
                  className="rounded-md border border-border bg-background px-2 py-1.5"
                  placeholder="Note / document ref"
                  value={caNote}
                  onChange={(e) => setCaNote(e.target.value)}
                />
                {caActionType === "RIGHTS" && (
                  <>
                    <input
                      aria-label="Rights Subscription Price"
                      className="rounded-md border border-border bg-background px-2 py-1.5"
                      placeholder="Subscription Price S"
                      value={caSubPrice}
                      onChange={(e) => setCaSubPrice(e.target.value)}
                    />
                    <input
                      aria-label="Rights Existing Shares N"
                      className="rounded-md border border-border bg-background px-2 py-1.5"
                      placeholder="Existing Shares N"
                      value={caRightsExisting}
                      onChange={(e) => setCaRightsExisting(e.target.value)}
                    />
                    <input
                      aria-label="Rights New Shares R"
                      className="rounded-md border border-border bg-background px-2 py-1.5"
                      placeholder="New Rights Shares R"
                      value={caRightsNew}
                      onChange={(e) => setCaRightsNew(e.target.value)}
                    />
                  </>
                )}
                <div className="flex gap-2 sm:col-span-5">
                  <Button type="submit" size="sm" disabled={!selectedInstrumentId}>
                    Record Corporate Action
                  </Button>
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    disabled={!selectedInstrumentId}
                    onClick={() => void handleReconcileCa(selectedInstrumentId)}
                  >
                    Reconcile Bars vs CAs
                  </Button>
                </div>
              </form>

              {caDiscrepancies.length > 0 && (
                <div className="space-y-1">
                  {caDiscrepancies.map((d, i) => (
                    <div
                      key={`${d.local_date}-${i}`}
                      className="rounded border border-amber-500/40 bg-amber-500/10 px-2.5 py-1.5"
                    >
                      <strong>{d.discrepancy_type}:</strong> {d.summary}
                    </div>
                  ))}
                </div>
              )}

              {corporateActions.length > 0 && (
                <ul className="space-y-1">
                  {corporateActions.map((ca) => (
                    <li
                      key={ca.id}
                      className="flex items-center justify-between rounded border border-border/50 px-2.5 py-1.5"
                    >
                      <span>
                        {ca.ex_date} · {ca.action_type} · ratio={ca.ratio} · cash={ca.cash_amount}
                      </span>
                      <Badge variant="warning">{ca.verification_status}</Badge>
                    </li>
                  ))}
                </ul>
              )}
            </CardContent>
          </Card>
        </div>
      )}
    </div>
  );
}
