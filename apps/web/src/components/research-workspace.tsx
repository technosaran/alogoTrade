"use client";

import * as React from "react";
import {
  Activity,
  BarChart3,
  CopyCheck,
  Database,
  GitCompare,
  Play,
  ShieldCheck,
  SlidersHorizontal,
} from "lucide-react";
import { ComparisonEquityChart, DrawdownChart, EquityCurveChart } from "@/components/research-charts";
import { Phase5QuantLab } from "@/components/phase5-quant-lab";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { fetchInstruments, type InstrumentItem } from "@/lib/api";
import {
  type BacktestComparisonResult,
  type BacktestEquityPointItem,
  type BacktestRunItem,
  type BacktestTradeItem,
  type CalendarSummaryItem,
  compareBacktests,
  fetchBacktestEquityCurve,
  fetchBacktestRuns,
  fetchBacktestTrades,
  fetchCalendars,
  fetchDatasetReport,
  fetchFeeSchedules,
  fetchHistoricalDatasets,
  fetchStrategies,
  type FeeScheduleItem,
  type HistoricalDatasetItem,
  type HistoricalDatasetReport,
  importCalendarSchedule,
  importHistoricalDataset,
  reproduceBacktest,
  runBacktest,
  type StrategyDefinitionItem,
  validateStrategyParams,
} from "@/lib/research-api";

function datasetStatusBadgeVariant(status: string): "success" | "warning" | "destructive" {
  if (status === "VALID") return "success";
  if (status === "INCOMPLETE_GAPS" || status === "INSUFFICIENT_COVERAGE") return "warning";
  return "destructive";
}

function calendarStatusBadgeVariant(status: string): "success" | "warning" | "outline" {
  if (status === "VERIFIED") return "success";
  if (status === "USER_ATTESTED") return "warning";
  return "outline";
}

function calendarStatusLabel(status: string): string {
  if (status === "VERIFIED") return "VERIFIED";
  if (status === "USER_ATTESTED") return "USER_ATTESTED (Manual)";
  return "SAMPLE_DEFAULT";
}

function displayMetric(val: string | number | null | undefined, suffix = ""): string {
  if (val === null || val === undefined || val === "") {
    return "Unavailable";
  }
  return `${val}${suffix}`;
}

export function ResearchWorkspace() {
  const [loading, setLoading] = React.useState(true);
  const [errorBanner, setErrorBanner] = React.useState<string | null>(null);
  const [statusBanner, setStatusBanner] = React.useState<string | null>(null);

  const [instruments, setInstruments] = React.useState<InstrumentItem[]>([]);
  const [datasets, setDatasets] = React.useState<HistoricalDatasetItem[]>([]);
  const [selectedDatasetReport, setSelectedDatasetReport] =
    React.useState<HistoricalDatasetReport | null>(null);
  const [strategies, setStrategies] = React.useState<StrategyDefinitionItem[]>([]);
  const [feeSchedules, setFeeSchedules] = React.useState<FeeScheduleItem[]>([]);
  const [calendars, setCalendars] = React.useState<CalendarSummaryItem[]>([]);
  const [backtests, setBacktests] = React.useState<BacktestRunItem[]>([]);

  // Form states: Historical CSV Import
  const [importInstrumentId, setImportInstrumentId] = React.useState("");
  const [importTimeframe, setImportTimeframe] = React.useState("1d");
  const [importCsvText, setImportCsvText] = React.useState("");
  const [importingCsv, setImportingCsv] = React.useState(false);

  // Strategy & Backtest config states
  const [selectedStrategyId, setSelectedStrategyId] = React.useState("");
  const [strategyParams, setStrategyParams] = React.useState<Record<string, string>>({});
  const [validationMessage, setValidationMessage] = React.useState<string | null>(null);
  const [selectedDatasetId, setSelectedDatasetId] = React.useState("");
  const [initialCapital, setInitialCapital] = React.useState("100000");
  const [feeScheduleCode, setFeeScheduleCode] = React.useState("");
  const [slippageBps, setSlippageBps] = React.useState("5");
  const [participationRate, setParticipationRate] = React.useState("0.10");
  const [maxPositionPct, setMaxPositionPct] = React.useState("0.95");
  const [maxAllocPct, setMaxAllocPct] = React.useState("0.95");
  const [maxOrderNotional, setMaxOrderNotional] = React.useState("1000000");
  const [maxDailyLoss, setMaxDailyLoss] = React.useState("20000");
  const [maxDrawdownPct, setMaxDrawdownPct] = React.useState("0.50");
  const [volumeImpactBps, setVolumeImpactBps] = React.useState("0");
  const [executionDatasetId, setExecutionDatasetId] = React.useState("");
  const [requireCompleteCalendar, setRequireCompleteCalendar] = React.useState(false);
  const [calCode, setCalCode] = React.useState("NASDAQ_CASH");
  const [calStart, setCalStart] = React.useState("2026-01-01");
  const [calEnd, setCalEnd] = React.useState("2027-12-31");
  const [calSource, setCalSource] = React.useState("");
  const [calSourceUrl, setCalSourceUrl] = React.useState("");
  const [calDocChecksum, setCalDocChecksum] = React.useState("");
  const [calPayload, setCalPayload] = React.useState("");
  const [gapPolicy, setGapPolicy] = React.useState<"REJECT_INCOMPLETE" | "ALLOW_GAPS_EXPLICIT">(
    "REJECT_INCOMPLETE",
  );
  const [riskFreeRate, setRiskFreeRate] = React.useState("0");
  const [runningBacktest, setRunningBacktest] = React.useState(false);

  // Active run inspection
  const [selectedRun, setSelectedRun] = React.useState<BacktestRunItem | null>(null);
  const [runTrades, setRunTrades] = React.useState<BacktestTradeItem[]>([]);
  const [runEquity, setRunEquity] = React.useState<BacktestEquityPointItem[]>([]);

  // Comparison
  const [compareIds, setCompareIds] = React.useState<string[]>([]);
  const [comparison, setComparison] = React.useState<BacktestComparisonResult | null>(null);
  const [compareError, setCompareError] = React.useState<string | null>(null);

  const activeRunReqRef = React.useRef(0);

  const loadRunDetails = React.useCallback(async (run: BacktestRunItem) => {
    const reqSeq = ++activeRunReqRef.current;
    setSelectedRun(run);
    const [tradesRes, eqRes] = await Promise.all([
      fetchBacktestTrades(run.id),
      fetchBacktestEquityCurve(run.id),
    ]);
    if (activeRunReqRef.current !== reqSeq) return;
    setRunTrades(tradesRes.payload?.data ?? []);
    setRunEquity(eqRes.payload?.data ?? []);
  }, []);

  React.useEffect(() => {
    let active = true;
    void (async () => {
      const [instRes, dsRes, stratRes, feeRes, calRes, btRes] = await Promise.all([
        fetchInstruments(),
        fetchHistoricalDatasets(),
        fetchStrategies(),
        fetchFeeSchedules(),
        fetchCalendars(),
        fetchBacktestRuns(),
      ]);
      if (!active) return;

      const instList = instRes.payload?.data ?? [];
      const dsList = dsRes.payload?.data ?? [];
      const stratList = stratRes.payload?.data ?? [];
      const feeList = feeRes.payload?.data ?? [];
      const calList = calRes.payload?.data ?? [];
      const btList = btRes.payload?.data ?? [];

      setInstruments(instList);
      setDatasets(dsList);
      setStrategies(stratList);
      setFeeSchedules(feeList);
      setCalendars(calList);
      setBacktests(btList);

      if (instList.length > 0) {
        setImportInstrumentId(instList[0].id);
      }
      if (dsList.length > 0) {
        setSelectedDatasetId(dsList[0].id);
        const repRes = await fetchDatasetReport(dsList[0].id);
        if (!active) return;
        setSelectedDatasetReport(repRes.payload?.data ?? null);
      }
      if (stratList.length > 0) {
        const first = stratList[0];
        setSelectedStrategyId(first.strategy_id);
        const defaults: Record<string, string> = {};
        first.parameters.forEach((p) => {
          defaults[p.name] = String(p.default);
        });
        setStrategyParams(defaults);
      }
      if (btList.length > 0) {
        await loadRunDetails(btList[0]);
      }
      if (active) {
        setLoading(false);
      }
    })();
    return () => {
      active = false;
    };
  }, [loadRunDetails]);

  const activeStrategy = React.useMemo(
    () => strategies.find((s) => s.strategy_id === selectedStrategyId) ?? null,
    [selectedStrategyId, strategies],
  );

  const selectedDataset = React.useMemo(
    () => datasets.find((d) => d.id === selectedDatasetId) ?? null,
    [selectedDatasetId, datasets],
  );

  function handleStrategySelect(strategyId: string) {
    setSelectedStrategyId(strategyId);
    setValidationMessage(null);
    const meta = strategies.find((s) => s.strategy_id === strategyId);
    if (meta) {
      const next: Record<string, string> = {};
      meta.parameters.forEach((p) => {
        next[p.name] = String(p.default);
      });
      setStrategyParams(next);
    }
  }

  async function handleImportCalendar(e: React.FormEvent) {
    e.preventDefault();
    setErrorBanner(null);
    setStatusBanner(null);
    if (!calSource.trim() || !calPayload.trim()) {
      setErrorBanner(
        "Provide an identifiable source name and holiday overrides JSON to import a USER_ATTESTED calendar schedule.",
      );
      return;
    }
    const res = await importCalendarSchedule(calCode, {
      format: "json",
      payload_text: calPayload,
      version: `${calStart.slice(0, 4)}.1`,
      coverage_start_date: calStart,
      coverage_end_date: calEnd,
      source_name: calSource.trim(),
      source_url: calSourceUrl.trim() || undefined,
      source_document_checksum: calDocChecksum.trim() || undefined,
    });
    if (res.ok && res.payload?.data) {
      const calRes = await fetchCalendars();
      if (calRes.ok && calRes.payload?.data) {
        setCalendars(calRes.payload.data);
      }
      setStatusBanner(
        `Imported ${res.payload.data.calendar_code} as ${res.payload.data.verification_status} (${res.payload.data.coverage_start_date}..${res.payload.data.coverage_end_date}, ${res.payload.data.overrides_upserted} overrides). ${res.payload.data.verification_note}`,
      );
    } else {
      setErrorBanner(res.payload?.error?.message ?? res.networkError ?? "Calendar import failed.");
    }
  }

  async function handleInspectDataset(datasetId: string) {
    setSelectedDatasetId(datasetId);
    const res = await fetchDatasetReport(datasetId);
    if (res.ok && res.payload?.data) {
      setSelectedDatasetReport(res.payload.data);
    } else {
      setErrorBanner(res.payload?.error?.message ?? res.networkError ?? "Failed to load report.");
    }
  }

  async function handleImportDataset(e: React.FormEvent) {
    e.preventDefault();
    setErrorBanner(null);
    setStatusBanner(null);
    if (!importInstrumentId || !importCsvText.trim()) {
      setErrorBanner("Select an instrument and provide CSV OHLCV data before importing.");
      return;
    }
    setImportingCsv(true);
    const res = await importHistoricalDataset({
      instrument_id: importInstrumentId,
      timeframe: importTimeframe,
      csv_text: importCsvText,
      source: "local_csv",
      fail_on_invalid_rows: false,
      require_complete_calendar: requireCompleteCalendar,
    });
    setImportingCsv(false);
    if (res.ok && res.payload?.data) {
      const ds = res.payload.data.dataset;
      setSelectedDatasetReport(res.payload.data);
      setDatasets((prev) => [ds, ...prev]);
      setSelectedDatasetId(ds.id);
      setStatusBanner(
        `Imported ${ds.dataset_tag}: ${ds.accepted_count} accepted, ${ds.rejected_count} rejected, ${ds.missing_bars_count} missing bars.`,
      );
    } else {
      setErrorBanner(res.payload?.error?.message ?? res.networkError ?? "Dataset import failed.");
    }
  }

  async function handleValidateParams() {
    setErrorBanner(null);
    setValidationMessage(null);
    const ds = datasets.find((d) => d.id === selectedDatasetId);
    const res = await validateStrategyParams({
      strategy_id: selectedStrategyId,
      parameters: strategyParams,
      instrument_id: ds?.instrument_id,
      timeframe: ds?.timeframe,
    });
    if (res.ok && res.payload?.data) {
      setValidationMessage(
        `Validated ${res.payload.data.strategy_id} v${res.payload.data.strategy_version}.`,
      );
    } else {
      setValidationMessage(
        `Invalid: ${res.payload?.error?.message ?? res.networkError ?? "Validation error"}`,
      );
    }
  }

  async function handleRunBacktest(e: React.FormEvent) {
    e.preventDefault();
    setErrorBanner(null);
    setStatusBanner(null);
    if (!selectedDatasetId || !selectedStrategyId) {
      setErrorBanner("Select both a historical dataset and a strategy.");
      return;
    }
    setRunningBacktest(true);
    const res = await runBacktest({
      dataset_id: selectedDatasetId,
      strategy_id: selectedStrategyId,
      strategy_params: strategyParams,
      initial_capital: initialCapital,
      fee_schedule_code: feeScheduleCode || undefined,
      slippage_bps: slippageBps,
      volume_impact_bps: volumeImpactBps || "0",
      max_participation_rate: participationRate,
      execution_dataset_id: executionDatasetId || undefined,
      gap_policy: gapPolicy,
      risk_free_rate: riskFreeRate,
      risk_config: {
        max_position_pct: maxPositionPct,
        max_capital_allocation_pct: maxAllocPct,
        max_order_notional: maxOrderNotional,
        max_daily_loss: maxDailyLoss || undefined,
        max_drawdown_pct: maxDrawdownPct,
      },
    });
    setRunningBacktest(false);
    if (res.ok && res.payload?.data) {
      const created = res.payload.data;
      setBacktests((prev) => [created, ...prev]);
      await loadRunDetails(created);
      setStatusBanner(
        `Backtest ${created.strategy_id} completed (${created.metrics.number_of_trades} trades, return ${created.metrics.total_return_pct}%).`,
      );
    } else {
      setErrorBanner(res.payload?.error?.message ?? res.networkError ?? "Backtest execution failed.");
    }
  }

  async function handleReproduce(runId: string) {
    setErrorBanner(null);
    const res = await reproduceBacktest(runId);
    if (res.ok && res.payload?.data) {
      const clone = res.payload.data;
      setBacktests((prev) => [clone, ...prev]);
      await loadRunDetails(clone);
      setStatusBanner(
        `Reproduced run ${runId.slice(0, 8)} -> ${clone.id.slice(0, 8)} (final equity ${clone.final_equity}).`,
      );
    } else {
      setErrorBanner(res.payload?.error?.message ?? res.networkError ?? "Reproduction failed.");
    }
  }

  function toggleCompare(runId: string) {
    setCompareIds((prev) =>
      prev.includes(runId) ? prev.filter((id) => id !== runId) : [...prev, runId],
    );
  }

  async function handleCompare() {
    setCompareError(null);
    const res = await compareBacktests(compareIds);
    if (res.ok && res.payload?.data) {
      setComparison(res.payload.data);
    } else {
      setComparison(null);
      setCompareError(
        res.payload?.error?.message ?? res.networkError ?? "Strategy comparison failed.",
      );
    }
  }

  return (
    <div className="space-y-8" aria-label="Phase 2 Quantitative Research Workspace">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <h2 className="text-xl font-semibold tracking-tight">
            Research &amp; Backtesting
          </h2>
          <p className="text-xs text-muted-foreground">
            Historical datasets, causal strategies, and cost-adjusted simulations.
          </p>
        </div>
        <Badge variant="outline">Backtest · Live Off</Badge>
      </div>

      {loading ? (
        <Card>
          <CardContent className="py-6 text-sm text-muted-foreground">
            Loading research datasets, strategy library, and backtest runs...
          </CardContent>
        </Card>
      ) : null}

      {errorBanner ? (
        <div
          role="alert"
          className="rounded-md border border-rose-500/40 bg-rose-500/10 px-4 py-3 text-sm text-rose-700 dark:text-rose-300"
        >
          {errorBanner}
        </div>
      ) : null}

      {statusBanner ? (
        <div
          role="status"
          className="rounded-md border border-emerald-500/40 bg-emerald-500/10 px-4 py-3 text-sm text-emerald-700 dark:text-emerald-300"
        >
          {statusBanner}
        </div>
      ) : null}

      {/* 1. Historical Data */}
      <Card>
        <CardHeader>
          <CardTitle className="flex items-center gap-2 text-base">
            <Database className="h-4 w-4 text-primary" />
            Historical Datasets
          </CardTitle>
          <CardDescription>
            Import versioned OHLCV CSV datasets.
          </CardDescription>
        </CardHeader>
        <CardContent className="grid gap-6 lg:grid-cols-2">
          <form onSubmit={handleImportDataset} className="space-y-3">
            <div className="grid gap-3 sm:grid-cols-2">
              <label className="space-y-1 text-xs">
                <span className="font-medium">Instrument</span>
                <select
                  aria-label="Dataset Instrument"
                  value={importInstrumentId}
                  onChange={(e) => setImportInstrumentId(e.target.value)}
                  className="w-full rounded-md border border-border bg-background px-2.5 py-1.5 text-sm"
                >
                  {instruments.length === 0 ? (
                    <option value="">No instruments registered</option>
                  ) : (
                    instruments.map((inst) => (
                      <option key={inst.id} value={inst.id}>
                        {inst.exchange}:{inst.symbol} ({inst.currency})
                      </option>
                    ))
                  )}
                </select>
              </label>
              <label className="space-y-1 text-xs">
                <span className="font-medium">Timeframe</span>
                <select
                  aria-label="Dataset Timeframe"
                  value={importTimeframe}
                  onChange={(e) => setImportTimeframe(e.target.value)}
                  className="w-full rounded-md border border-border bg-background px-2.5 py-1.5 text-sm"
                >
                  {["1d", "1h", "15m", "5m", "1m"].map((tf) => (
                    <option key={tf} value={tf}>
                      {tf}
                    </option>
                  ))}
                </select>
              </label>
            </div>
            <label className="block space-y-1 text-xs">
              <span className="font-medium">OHLCV CSV (timestamp,open,high,low,close,volume)</span>
              <textarea
                aria-label="Historical CSV Payload"
                rows={4}
                value={importCsvText}
                onChange={(e) => setImportCsvText(e.target.value)}
                placeholder="timestamp,open,high,low,close,volume&#10;2026-01-02,100.00,103.00,99.50,102.00,10000"
                className="w-full rounded-md border border-border bg-background p-2 font-mono text-xs"
              />
            </label>
            <label className="flex items-center gap-2 text-xs">
              <input
                type="checkbox"
                checked={requireCompleteCalendar}
                onChange={(e) => setRequireCompleteCalendar(e.target.checked)}
              />
              <span>Require VERIFIED exchange calendar coverage</span>
            </label>
            <Button type="submit" size="sm" disabled={importingCsv || instruments.length === 0}>
              {importingCsv ? "Validating & Importing..." : "Import Versioned CSV Dataset"}
            </Button>
          </form>

          <details className="rounded-md border border-border p-3 text-xs lg:col-span-2">
            <summary className="cursor-pointer font-medium">
              Exchange Calendars &amp; Verification Provenance (2026 / 2027+)
            </summary>
            <div className="mt-3 space-y-2">
              {calendars.length === 0 ? (
                <p className="text-muted-foreground">No exchange calendars loaded yet.</p>
              ) : (
                <ul className="space-y-2">
                  {calendars.map((cal) => (
                    <li key={cal.code} className="rounded-md border border-border/70 p-2">
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <span className="font-mono font-semibold">
                          {cal.code} ({cal.exchange} · {cal.timezone} · v{cal.version})
                        </span>
                        <Badge variant={calendarStatusBadgeVariant(cal.verification_status)}>
                          {calendarStatusLabel(cal.verification_status)}
                        </Badge>
                      </div>
                      <p className="mt-1 text-muted-foreground">
                        Coverage: {cal.coverage_start_date ?? "Unknown"} →{" "}
                        {cal.coverage_end_date ?? "Unknown"} · Source:{" "}
                        {cal.source_name ?? "Unspecified"}
                        {cal.verification_method ? ` · Method: ${cal.verification_method}` : ""}
                        {cal.verified_at ? ` · Verified: ${cal.verified_at.slice(0, 10)}` : ""}
                      </p>
                      {cal.source_url || cal.document_reference ? (
                        <p className="text-muted-foreground">
                          Ref: {cal.document_reference ?? cal.source_url}
                        </p>
                      ) : null}
                      {cal.verification_status !== "VERIFIED" ? (
                        <p className="mt-1 text-amber-600 dark:text-amber-300">
                          Cannot satisfy VERIFIED market-hours enforcement:{" "}
                          {cal.verification_status === "SAMPLE_DEFAULT"
                            ? "bundled sample default only (unverified beyond baseline holidays)."
                            : "manual user-attested schedule only (no independent exchange verification provider exists in Phase 2)."}
                        </p>
                      ) : null}
                    </li>
                  ))}
                </ul>
              )}
            </div>
            <form onSubmit={handleImportCalendar} className="mt-3 grid gap-2 sm:grid-cols-4">
              <select
                aria-label="Calendar Code"
                value={calCode}
                onChange={(e) => setCalCode(e.target.value)}
                className="rounded-md border border-border bg-background px-2 py-1 text-xs"
              >
                {["NASDAQ_CASH", "NYSE_CASH", "NSE_CASH", "BSE_CASH"].map((c) => (
                  <option key={c} value={c}>
                    {c}
                  </option>
                ))}
              </select>
              <input
                aria-label="Coverage Start Date"
                value={calStart}
                onChange={(e) => setCalStart(e.target.value)}
                className="rounded-md border border-border bg-background px-2 py-1 font-mono text-xs"
              />
              <input
                aria-label="Coverage End Date"
                value={calEnd}
                onChange={(e) => setCalEnd(e.target.value)}
                className="rounded-md border border-border bg-background px-2 py-1 font-mono text-xs"
              />
              <Button type="submit" size="sm" variant="outline">
                Import Manual Schedule (USER_ATTESTED)
              </Button>
              <input
                aria-label="Calendar Source Name"
                placeholder="Source name (e.g. Manual NSE Holiday Circular 2027 — recorded as USER_ATTESTED)"
                value={calSource}
                onChange={(e) => setCalSource(e.target.value)}
                className="rounded-md border border-border bg-background px-2 py-1 text-xs sm:col-span-2"
              />
              <input
                aria-label="Calendar Source URL"
                placeholder="Optional source URL (informational only)"
                value={calSourceUrl}
                onChange={(e) => setCalSourceUrl(e.target.value)}
                className="rounded-md border border-border bg-background px-2 py-1 text-xs"
              />
              <input
                aria-label="Calendar Document Checksum"
                placeholder="Optional 64-hex SHA-256 checksum"
                value={calDocChecksum}
                onChange={(e) => setCalDocChecksum(e.target.value)}
                className="rounded-md border border-border bg-background px-2 py-1 font-mono text-xs"
              />
              <textarea
                aria-label="Calendar Overrides JSON"
                rows={2}
                placeholder='[{"session_date":"2027-01-26","name":"Republic Day","override_type":"HOLIDAY"}]'
                value={calPayload}
                onChange={(e) => setCalPayload(e.target.value)}
                className="rounded-md border border-border bg-background p-2 font-mono text-xs sm:col-span-4"
              />
            </form>
          </details>

          <div className="space-y-3">
            <h3 className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
              Stored Historical Datasets ({datasets.length})
            </h3>
            {datasets.length === 0 ? (
              <p className="text-sm text-muted-foreground">
                No historical datasets imported yet.
              </p>
            ) : (
              <ul className="space-y-2">
                {datasets.map((ds) => (
                  <li
                    key={ds.id}
                    className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-border p-2.5 text-xs"
                  >
                    <div>
                      <p className="font-mono font-medium">{ds.dataset_tag}</p>
                      <p className="text-muted-foreground">
                        {ds.start_timestamp.slice(0, 10)} → {ds.end_timestamp.slice(0, 10)} ·{" "}
                        {ds.record_count} bars · {ds.source} · SHA {ds.checksum_sha256.slice(0, 10)}
                      </p>
                    </div>
                    <div className="flex items-center gap-2">
                      <Badge variant={datasetStatusBadgeVariant(ds.status)}>{ds.status}</Badge>
                      <Button
                        type="button"
                        variant="outline"
                        size="sm"
                        onClick={() => void handleInspectDataset(ds.id)}
                      >
                        Inspect
                      </Button>
                    </div>
                  </li>
                ))}
              </ul>
            )}

            {selectedDatasetReport ? (
              <div className="space-y-1.5 rounded-md border border-border bg-muted/20 p-3 text-xs">
                <p className="font-medium">
                  Validation Report: {selectedDatasetReport.dataset.dataset_tag} (
                  {selectedDatasetReport.dataset.status})
                </p>
                <p className="text-muted-foreground">
                  Accepted: {selectedDatasetReport.dataset.accepted_count} · Rejected:{" "}
                  {selectedDatasetReport.dataset.rejected_count} · Missing Gaps:{" "}
                  {selectedDatasetReport.dataset.missing_bars_count} · TZ:{" "}
                  {selectedDatasetReport.dataset.source_timezone ?? "UTC"} → UTC
                </p>
                {selectedDatasetReport.dataset.status !== "VALID" ||
                selectedDatasetReport.dataset.missing_bars_count > 0 ? (
                  <p className="text-amber-600 dark:text-amber-300">
                    Incomplete data warning: status={selectedDatasetReport.dataset.status},
                    missing_bars={selectedDatasetReport.dataset.missing_bars_count}. Backtesting is
                    blocked by default under REJECT_INCOMPLETE.
                  </p>
                ) : null}
                {Array.isArray(selectedDatasetReport.validation_report.warnings) &&
                selectedDatasetReport.validation_report.warnings.length > 0 ? (
                  <p className="text-amber-600 dark:text-amber-300">
                    Calendar notice:{" "}
                    {selectedDatasetReport.validation_report.warnings.map(String).join(" ")}
                  </p>
                ) : null}
              </div>
            ) : null}
          </div>
        </CardContent>
      </Card>

      {/* 2. Strategy Library & 3. Strategy Configuration */}
      <div className="grid gap-6 lg:grid-cols-2">
        <Card>
          <CardHeader>
            <CardTitle className="flex items-center gap-2 text-base">
              <BarChart3 className="h-4 w-4 text-primary" />
              Strategy Library ({strategies.length})
            </CardTitle>
            <CardDescription>
              Built-in deterministic strategies and custom DSL engine.
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-3">
            {strategies.length === 0 ? (
              <p className="text-sm text-muted-foreground">No strategies available.</p>
            ) : (
              strategies.map((s) => (
                <button
                  key={s.strategy_id}
                  type="button"
                  onClick={() => handleStrategySelect(s.strategy_id)}
                  className={`w-full rounded-md border p-3 text-left text-xs transition-colors ${
                    selectedStrategyId === s.strategy_id
                      ? "border-primary bg-primary/5"
                      : "border-border hover:bg-muted/30"
                  }`}
                >
                  <div className="flex items-center justify-between">
                    <span className="font-semibold">
                      {s.name} ({s.strategy_id})
                    </span>
                    <Badge variant="secondary">v{s.version}</Badge>
                  </div>
                  <p className="mt-1 text-muted-foreground">{s.description}</p>
                  <p className="mt-1 font-mono text-[11px] text-muted-foreground">
                    Entry: {s.entry_conditions}
                  </p>
                </button>
              ))
            )}
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <CardTitle className="flex items-center gap-2 text-base">
              <SlidersHorizontal className="h-4 w-4 text-primary" />
              Strategy &amp; Backtest Setup
            </CardTitle>
            <CardDescription>
              Configure parameters, fee schedule, slippage, and risk limits.
            </CardDescription>
          </CardHeader>
          <CardContent>
            <form onSubmit={handleRunBacktest} className="space-y-4">
              {activeStrategy ? (
                <div className="space-y-2 rounded-md border border-border p-3">
                  <div className="flex items-center justify-between">
                    <span className="text-xs font-semibold">
                      Parameters: {activeStrategy.name}
                    </span>
                    <Button
                      type="button"
                      variant="outline"
                      size="sm"
                      onClick={() => void handleValidateParams()}
                    >
                      Validate Params
                    </Button>
                  </div>
                    {activeStrategy.strategy_id === "custom_dsl_v1" ? (
                      <div className="flex flex-wrap gap-1.5">
                        {[
                          [
                            "Trend + RSI + SuperTrend",
                            JSON.stringify({
                              entry_logic: "AND",
                              entry_rules: [
                                { indicator: "ema", op: "price_above", period: 21 },
                                { indicator: "rsi", op: "<=", period: 14, threshold: "55" },
                              ],
                              exit_logic: "OR",
                              exit_rules: [
                                { indicator: "supertrend", op: "bearish", period: 10, multiplier: "3" },
                                { indicator: "rsi", op: ">=", period: 14, threshold: "72" },
                              ],
                            }),
                          ],
                          [
                            "ADX + Donchian Breakout",
                            JSON.stringify({
                              entry_logic: "AND",
                              entry_rules: [
                                { indicator: "donchian", op: "breakout_high", period: 20 },
                                { indicator: "adx", op: ">=", period: 14, threshold: "20" },
                              ],
                              exit_logic: "OR",
                              exit_rules: [
                                { indicator: "donchian", op: "breakout_low", period: 10 },
                                { indicator: "supertrend", op: "bearish", period: 10, multiplier: "3" },
                              ],
                            }),
                          ],
                          [
                            "Bollinger + Stochastic",
                            JSON.stringify({
                              entry_logic: "AND",
                              entry_rules: [
                                { indicator: "bollinger", op: "below_lower", period: 20, std_dev: "2" },
                                { indicator: "stochastic", op: "k_below", k_period: 14, d_period: 3, threshold: "25" },
                              ],
                              exit_logic: "OR",
                              exit_rules: [
                                { indicator: "bollinger", op: "above_mid", period: 20, std_dev: "2" },
                                { indicator: "stochastic", op: "k_above", k_period: 14, d_period: 3, threshold: "80" },
                              ],
                            }),
                          ],
                        ].map(([presetLabel, presetJson]) => (
                          <button
                            key={presetLabel}
                            type="button"
                            onClick={() =>
                              setStrategyParams((prev) => ({ ...prev, dsl_json: presetJson }))
                            }
                            className="rounded-md border border-border bg-muted/50 px-2 py-1 text-[11px] font-medium hover:border-primary/50 hover:bg-muted"
                          >
                            {presetLabel}
                          </button>
                        ))}
                      </div>
                    ) : null}
                  <div className="grid gap-2 sm:grid-cols-2">
                    {activeStrategy.parameters.map((param) => (
                      <label
                        key={param.name}
                        className={`space-y-1 text-xs ${param.param_type === "json" ? "sm:col-span-2" : ""}`}
                      >
                        <span className="font-mono">{param.name}</span>
                        {param.param_type === "choice" ? (
                          <select
                            aria-label={`Param ${param.name}`}
                            value={strategyParams[param.name] ?? String(param.default)}
                            onChange={(e) =>
                              setStrategyParams((prev) => ({
                                ...prev,
                                [param.name]: e.target.value,
                              }))
                            }
                            className="w-full rounded-md border border-border bg-background px-2 py-1 text-xs"
                          >
                            {param.choices.map((ch) => (
                              <option key={ch} value={ch}>
                                {ch}
                              </option>
                            ))}
                          </select>
                        ) : param.param_type === "json" ? (
                          <textarea
                            aria-label={`Param ${param.name}`}
                            rows={4}
                            value={strategyParams[param.name] ?? String(param.default)}
                            onChange={(e) =>
                              setStrategyParams((prev) => ({
                                ...prev,
                                [param.name]: e.target.value,
                              }))
                            }
                            className="w-full rounded-md border border-border bg-background px-2 py-1.5 font-mono text-[11px]"
                          />
                        ) : (
                          <input
                            aria-label={`Param ${param.name}`}
                            type="text"
                            value={strategyParams[param.name] ?? String(param.default)}
                            onChange={(e) =>
                              setStrategyParams((prev) => ({
                                ...prev,
                                [param.name]: e.target.value,
                              }))
                            }
                            className="w-full rounded-md border border-border bg-background px-2 py-1 font-mono text-xs"
                          />
                        )}
                      </label>
                    ))}
                  </div>
                  {validationMessage ? (
                    <p className="text-xs text-muted-foreground">{validationMessage}</p>
                  ) : null}
                </div>
              ) : null}

              <div className="grid gap-3 sm:grid-cols-2">
                <label className="space-y-1 text-xs">
                  <span className="font-medium">Dataset</span>
                  <select
                    aria-label="Backtest Dataset"
                    value={selectedDatasetId}
                    onChange={(e) => setSelectedDatasetId(e.target.value)}
                    className="w-full rounded-md border border-border bg-background px-2 py-1.5 text-xs"
                  >
                    {datasets.length === 0 ? (
                      <option value="">No datasets available</option>
                    ) : (
                      datasets.map((d) => (
                        <option key={d.id} value={d.id}>
                          {d.dataset_tag} ({d.record_count} bars)
                        </option>
                      ))
                    )}
                  </select>
                </label>
                <label className="space-y-1 text-xs">
                  <span className="font-medium">Fee Schedule</span>
                  <select
                    aria-label="Fee Schedule"
                    value={feeScheduleCode}
                    onChange={(e) => setFeeScheduleCode(e.target.value)}
                    className="w-full rounded-md border border-border bg-background px-2 py-1.5 text-xs"
                  >
                    <option value="">Auto-resolve by instrument</option>
                    {feeSchedules.map((f) => (
                      <option key={f.schedule_code} value={f.schedule_code}>
                        {f.schedule_code} ({f.currency})
                      </option>
                    ))}
                  </select>
                </label>
                <label className="space-y-1 text-xs">
                  <span className="font-medium">Initial Capital</span>
                  <input
                    aria-label="Initial Capital"
                    value={initialCapital}
                    onChange={(e) => setInitialCapital(e.target.value)}
                    className="w-full rounded-md border border-border bg-background px-2 py-1.5 font-mono text-xs"
                  />
                </label>
                <label className="space-y-1 text-xs">
                  <span className="font-medium">Slippage (bps) / Max Participation</span>
                  <div className="flex gap-2">
                    <input
                      aria-label="Slippage bps"
                      value={slippageBps}
                      onChange={(e) => setSlippageBps(e.target.value)}
                      className="w-1/2 rounded-md border border-border bg-background px-2 py-1.5 font-mono text-xs"
                    />
                    <input
                      aria-label="Participation Rate"
                      value={participationRate}
                      onChange={(e) => setParticipationRate(e.target.value)}
                      className="w-1/2 rounded-md border border-border bg-background px-2 py-1.5 font-mono text-xs"
                    />
                  </div>
                </label>
                <label className="space-y-1 text-xs">
                  <span className="font-medium">Max Position Pct / Max Allocation Pct</span>
                  <div className="flex gap-2">
                    <input
                      aria-label="Max Position Pct"
                      value={maxPositionPct}
                      onChange={(e) => setMaxPositionPct(e.target.value)}
                      className="w-1/2 rounded-md border border-border bg-background px-2 py-1.5 font-mono text-xs"
                    />
                    <input
                      aria-label="Max Allocation Pct"
                      value={maxAllocPct}
                      onChange={(e) => setMaxAllocPct(e.target.value)}
                      className="w-1/2 rounded-md border border-border bg-background px-2 py-1.5 font-mono text-xs"
                    />
                  </div>
                </label>
                <label className="space-y-1 text-xs">
                  <span className="font-medium">Max Order Notional / Daily Loss / Max DD</span>
                  <div className="flex gap-1.5">
                    <input
                      aria-label="Max Order Notional"
                      value={maxOrderNotional}
                      onChange={(e) => setMaxOrderNotional(e.target.value)}
                      className="w-1/3 rounded-md border border-border bg-background px-1.5 py-1.5 font-mono text-xs"
                    />
                    <input
                      aria-label="Max Daily Loss"
                      value={maxDailyLoss}
                      onChange={(e) => setMaxDailyLoss(e.target.value)}
                      className="w-1/3 rounded-md border border-border bg-background px-1.5 py-1.5 font-mono text-xs"
                    />
                    <input
                      aria-label="Max Drawdown Pct"
                      value={maxDrawdownPct}
                      onChange={(e) => setMaxDrawdownPct(e.target.value)}
                      className="w-1/3 rounded-md border border-border bg-background px-1.5 py-1.5 font-mono text-xs"
                    />
                  </div>
                </label>
                <label className="space-y-1 text-xs">
                  <span className="font-medium">Volume Impact (bps) / Sub-Bar Replay Dataset</span>
                  <div className="flex gap-2">
                    <input
                      aria-label="Volume Impact bps"
                      value={volumeImpactBps}
                      onChange={(e) => setVolumeImpactBps(e.target.value)}
                      className="w-1/3 rounded-md border border-border bg-background px-2 py-1.5 font-mono text-xs"
                    />
                    <select
                      aria-label="Execution Sub-Bar Dataset"
                      value={executionDatasetId}
                      onChange={(e) => setExecutionDatasetId(e.target.value)}
                      className="w-2/3 rounded-md border border-border bg-background px-2 py-1.5 text-xs"
                    >
                      <option value="">None (Primary OHLC only)</option>
                      {datasets
                        .filter(
                          (d) =>
                            d.id !== selectedDatasetId &&
                            (!selectedDataset || d.instrument_id === selectedDataset.instrument_id),
                        )
                        .map((d) => (
                          <option key={d.id} value={d.id}>
                            {d.dataset_tag} ({d.timeframe})
                          </option>
                        ))}
                    </select>
                  </div>
                </label>
                <label className="space-y-1 text-xs">
                  <span className="font-medium">Gap Policy</span>
                  <select
                    aria-label="Gap Policy"
                    value={gapPolicy}
                    onChange={(e) =>
                      setGapPolicy(
                        e.target.value as "REJECT_INCOMPLETE" | "ALLOW_GAPS_EXPLICIT",
                      )
                    }
                    className="w-full rounded-md border border-border bg-background px-2 py-1.5 text-xs"
                  >
                    <option value="REJECT_INCOMPLETE">REJECT_INCOMPLETE (Strict Default)</option>
                    <option value="ALLOW_GAPS_EXPLICIT">ALLOW_GAPS_EXPLICIT (Audited Override)</option>
                  </select>
                </label>
                <label className="space-y-1 text-xs">
                  <span className="font-medium">Annual Risk-Free Rate (0.04 = 4%)</span>
                  <input
                    aria-label="Risk Free Rate"
                    value={riskFreeRate}
                    onChange={(e) => setRiskFreeRate(e.target.value)}
                    className="w-full rounded-md border border-border bg-background px-2 py-1.5 font-mono text-xs"
                  />
                </label>
              </div>
              {selectedDataset && selectedDataset.status !== "VALID" ? (
                <div
                  role="alert"
                  className="rounded-md border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs text-amber-700 dark:text-amber-300"
                >
                  Selected dataset status is {selectedDataset.status} (missing bars:{" "}
                  {selectedDataset.missing_bars_count}, rejected:{" "}
                  {selectedDataset.rejected_count}). Backtest will reject unless valid or explicitly
                  overridden where allowed.
                </div>
              ) : null}
              <Button type="submit" disabled={runningBacktest || datasets.length === 0}>
                <Play className="h-3.5 w-3.5" />
                {runningBacktest ? "Simulating Backtest..." : "Run Deterministic Backtest"}
              </Button>
            </form>
          </CardContent>
        </Card>
      </div>

      {/* 5. Backtest Results, 7. Equity Curve, 8. Drawdown Chart, 9. Performance Metrics */}
      <Card>
        <CardHeader>
          <CardTitle className="flex items-center gap-2 text-base">
            <Activity className="h-4 w-4 text-primary" />
            Backtest Results &amp; Analytics
          </CardTitle>
          <CardDescription>
            Equity curve, drawdown, and risk-adjusted metrics.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-6">
          {backtests.length === 0 ? (
            <p className="text-sm text-muted-foreground">
              No backtest runs executed yet. Configure and run a strategy above.
            </p>
          ) : (
            <div className="space-y-2">
              {backtests.map((run) => {
                const isSelected = selectedRun?.id === run.id;
                const checked = compareIds.includes(run.id);
                return (
                  <div
                    key={run.id}
                    className={`flex flex-wrap items-center justify-between gap-2 rounded-md border p-3 text-xs ${
                      isSelected ? "border-primary bg-primary/5" : "border-border"
                    }`}
                  >
                    <div className="flex items-center gap-3">
                      <input
                        type="checkbox"
                        aria-label={`Select run ${run.id} for comparison`}
                        checked={checked}
                        onChange={() => toggleCompare(run.id)}
                      />
                      <div>
                        <p className="font-mono font-semibold">
                          {run.strategy_id} v{run.strategy_version} · {run.timeframe} · Capital{" "}
                          {run.initial_capital} → {run.final_equity}
                        </p>
                        <p className="text-muted-foreground">
                          Dataset v{run.dataset_version} ({run.dataset_checksum_sha256.slice(0, 8)}) ·
                          Trades {run.metrics.number_of_trades} · Return{" "}
                          {run.metrics.total_return_pct}% · Fees {run.fee_schedule_code}
                        </p>
                      </div>
                    </div>
                    <div className="flex items-center gap-2">
                      <Badge variant="success">{run.status}</Badge>
                      <Button
                        type="button"
                        variant="outline"
                        size="sm"
                        onClick={() => void loadRunDetails(run)}
                      >
                        View
                      </Button>
                      <Button
                        type="button"
                        variant="outline"
                        size="sm"
                        onClick={() => void handleReproduce(run.id)}
                      >
                        <CopyCheck className="h-3.5 w-3.5" />
                        Reproduce
                      </Button>
                    </div>
                  </div>
                );
              })}
            </div>
          )}

          {selectedRun ? (
            <div className="space-y-6 border-t border-border pt-4">
              <div className="grid gap-4 lg:grid-cols-2">
                <EquityCurveChart
                  points={runEquity}
                  title={`Equity Curve (${selectedRun.strategy_id})`}
                  grossTotalReturnPct={selectedRun.metrics.gross_total_return_pct ?? null}
                  netTotalReturnPct={selectedRun.metrics.total_return_pct}
                  totalFrictionCost={
                    selectedRun.metrics.total_transaction_costs != null &&
                    selectedRun.metrics.total_slippage_cost != null
                      ? (
                          Number(selectedRun.metrics.total_transaction_costs) +
                          Number(selectedRun.metrics.total_slippage_cost)
                        ).toFixed(2)
                      : null
                  }
                  initialCapital={selectedRun.initial_capital}
                />
                <DrawdownChart points={runEquity} />
              </div>

              <div className="grid gap-2 sm:grid-cols-3 lg:grid-cols-6">
                {[
                  ["Net Return", displayMetric(selectedRun.metrics.total_return_pct, "%")],
                  ["Gross Return", displayMetric(selectedRun.metrics.gross_total_return_pct, "%")],
                  ["Ann. Return", displayMetric(selectedRun.metrics.annualized_return_pct, "%")],
                  ["CAGR", displayMetric(selectedRun.metrics.cagr_pct, "%")],
                  [
                    "Ann. Volatility",
                    displayMetric(selectedRun.metrics.annualized_volatility_pct, "%"),
                  ],
                  ["Sharpe Ratio", displayMetric(selectedRun.metrics.sharpe_ratio)],
                  ["Sortino Ratio", displayMetric(selectedRun.metrics.sortino_ratio)],
                  ["Calmar Ratio", displayMetric(selectedRun.metrics.calmar_ratio)],
                  ["Max Drawdown", `${selectedRun.metrics.max_drawdown_pct}%`],
                  ["Realized Net P&L", displayMetric(selectedRun.metrics.realized_net_pnl)],
                  ["Unrealized Net P&L", displayMetric(selectedRun.metrics.unrealized_net_pnl)],
                  ["Win Rate (Closed)", displayMetric(selectedRun.metrics.win_rate_pct, "%")],
                  ["Profit Factor", displayMetric(selectedRun.metrics.profit_factor)],
                  ["Avg Win", displayMetric(selectedRun.metrics.average_win)],
                  ["Avg Loss", displayMetric(selectedRun.metrics.average_loss)],
                  ["Expectancy", displayMetric(selectedRun.metrics.expectancy)],
                  ["Closed Trades", String(selectedRun.metrics.number_of_trades)],
                  ["Tx Costs / Slip", `${selectedRun.metrics.total_transaction_costs} / ${selectedRun.metrics.total_slippage_cost}`],
                ].map(([label, val]) => (
                  <div key={label} className="rounded-md border border-border p-2.5 text-xs">
                    <p className="text-muted-foreground">{label}</p>
                    <p className="font-mono font-semibold">{val}</p>
                  </div>
                ))}
              </div>

              {selectedRun.open_position ? (
                <div className="rounded-md border border-amber-500/40 bg-amber-500/10 p-3 text-xs">
                  <p className="font-semibold text-amber-800 dark:text-amber-200">
                    Ending Open Position (Mark-to-Market, Excluded from Closed Trades)
                  </p>
                  <p className="mt-1 font-mono">
                    Qty {selectedRun.open_position.quantity} · Avg Entry{" "}
                    {selectedRun.open_position.average_entry_price} · Final Mark{" "}
                    {selectedRun.open_position.final_mark_price} · Market Value{" "}
                    {selectedRun.open_position.market_value} · Unrealized Net P&amp;L{" "}
                    {selectedRun.open_position.unrealized_net_pnl} (
                    {selectedRun.open_position.unrealized_return_pct}%) · Exposure{" "}
                    {selectedRun.open_position.exposure_pct_of_equity}%
                  </p>
                </div>
              ) : (
                <p className="text-xs text-muted-foreground">
                  Ending Open Position: Flat (0 shares held at horizon end; 100% cash).
                </p>
              )}

              <div className="rounded-md border border-border bg-muted/20 p-3 text-xs">
                <p className="flex items-center gap-1.5 font-semibold">
                  <ShieldCheck className="h-4 w-4 text-primary" />
                  Recorded Assumptions &amp; Provenance ({selectedRun.engine_version})
                </p>
                <p className="mt-1 text-muted-foreground">
                  {String(selectedRun.assumptions.signal_timing ?? "")}{" "}
                  {String(selectedRun.assumptions.execution_timing ?? "")}{" "}
                  Gap Policy: {selectedRun.gap_policy ?? "REJECT_INCOMPLETE"} · Rf:{" "}
                  {selectedRun.risk_free_rate ?? "0"} · Session Mins:{" "}
                  {selectedRun.session_minutes_per_day ?? 390} · Impact:{" "}
                  {selectedRun.volume_impact_bps ?? "0"} bps · Dividends:{" "}
                  {selectedRun.metrics.dividends_received ?? "0"} · Reconciliation Diff:{" "}
                  {selectedRun.metrics.reconciliation_diff ?? "0"} · Risk rejections:{" "}
                  {selectedRun.metrics.risk_rejections_count} · Ambiguous OHLC skips:{" "}
                  {selectedRun.metrics.ambiguous_ohlc_count}.
                </p>
                {selectedRun.metrics.insufficient_data_notes &&
                selectedRun.metrics.insufficient_data_notes.length > 0 ? (
                  <p className="mt-1 text-amber-600 dark:text-amber-300">
                    Notes: {selectedRun.metrics.insufficient_data_notes.join(" ")}
                  </p>
                ) : null}
              </div>
            </div>
          ) : null}
        </CardContent>
      </Card>

      {/* 6. Trade History */}
      <Card>
        <CardHeader>
          <CardTitle className="text-base">
            Trade History ({runTrades.length} shown{runTrades.length >= 200 ? " — capped at 200" : ""})
          </CardTitle>
          <CardDescription>
            Closed round-trip fills, fees, slippage, and net P&amp;L.
          </CardDescription>
        </CardHeader>
        <CardContent>
          {runTrades.length === 0 ? (
            <p className="text-sm text-muted-foreground">
              No closed trades recorded for the selected backtest run.
            </p>
          ) : (
            <div className="overflow-x-auto">
              <table className="w-full text-left text-xs">
                <thead className="border-b border-border text-muted-foreground">
                  <tr>
                    <th className="py-2 pr-3">Entry → Exit</th>
                    <th className="py-2 pr-3">Qty</th>
                    <th className="py-2 pr-3">Entry Px</th>
                    <th className="py-2 pr-3">Exit Px</th>
                    <th className="py-2 pr-3">Fees</th>
                    <th className="py-2 pr-3">Net P&amp;L</th>
                    <th className="py-2">Return %</th>
                  </tr>
                </thead>
                <tbody>
                  {runTrades.map((tr) => (
                    <tr key={tr.id} className="border-b border-border/50 font-mono">
                      <td className="py-2 pr-3">
                        {tr.entry_timestamp.slice(0, 10)} → {tr.exit_timestamp.slice(0, 10)}
                      </td>
                      <td className="py-2 pr-3">{tr.quantity}</td>
                      <td className="py-2 pr-3">{tr.entry_price}</td>
                      <td className="py-2 pr-3">{tr.exit_price}</td>
                      <td className="py-2 pr-3">{tr.fees_and_taxes}</td>
                      <td className="py-2 pr-3">{tr.net_pnl}</td>
                      <td className="py-2">{tr.return_pct}%</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </CardContent>
      </Card>

      {/* 10. Strategy Comparison */}
      <Card>
        <CardHeader>
          <CardTitle className="flex items-center gap-2 text-base">
            <GitCompare className="h-4 w-4 text-primary" />
            Strategy Comparison ({compareIds.length} selected)
          </CardTitle>
          <CardDescription>
            Compare 2+ runs with matching instrument, timeframe, capital, and fees.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          <div className="flex items-center gap-3">
            <Button
              type="button"
              size="sm"
              disabled={compareIds.length < 2}
              onClick={() => void handleCompare()}
            >
              Compare Selected Runs ({compareIds.length})
            </Button>
          </div>

          {compareError ? (
            <div
              role="alert"
              className="rounded-md border border-rose-500/40 bg-rose-500/10 px-3 py-2 text-xs text-rose-700 dark:text-rose-300"
            >
              {compareError}
            </div>
          ) : null}

          {comparison ? (
            <div className="space-y-4">
              <ComparisonEquityChart
                seriesList={comparison.runs.map((item) => ({
                  label: `${item.run.strategy_id} (${item.run.id.slice(0, 6)})`,
                  points: item.equity_curve,
                }))}
              />
              <div className="overflow-x-auto">
                <table className="w-full text-left text-xs">
                  <thead className="border-b border-border text-muted-foreground">
                    <tr>
                      <th className="py-2 pr-3">Strategy</th>
                      <th className="py-2 pr-3">Final Equity</th>
                      <th className="py-2 pr-3">Return %</th>
                      <th className="py-2 pr-3">Sharpe</th>
                      <th className="py-2 pr-3">Max DD %</th>
                      <th className="py-2 pr-3">Trades</th>
                      <th className="py-2">Win Rate</th>
                    </tr>
                  </thead>
                  <tbody>
                    {comparison.runs.map(({ run }) => (
                      <tr key={run.id} className="border-b border-border/50 font-mono">
                        <td className="py-2 pr-3">{run.strategy_id}</td>
                        <td className="py-2 pr-3">{run.final_equity}</td>
                        <td className="py-2 pr-3">{run.metrics.total_return_pct}%</td>
                        <td className="py-2 pr-3">{displayMetric(run.metrics.sharpe_ratio)}</td>
                        <td className="py-2 pr-3">{run.metrics.max_drawdown_pct}%</td>
                        <td className="py-2 pr-3">{run.metrics.number_of_trades}</td>
                        <td className="py-2">{displayMetric(run.metrics.win_rate_pct, "%")}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          ) : (
            <p className="text-xs text-muted-foreground">
              Check at least 2 backtest runs in Section 5 and click Compare. Mismatched datasets,
              timeframes, or fee/capital parameters are rejected automatically.
            </p>
          )}
        </CardContent>
      </Card>

      <Phase5QuantLab
        datasets={datasets}
        strategies={strategies}
        selectedDatasetId={selectedDatasetId}
        selectedStrategyId={selectedStrategyId}
        strategyParams={strategyParams}
        backtests={backtests}
        selectedRun={selectedRun}
        compareIds={compareIds}
        gapPolicy={gapPolicy}
      />
    </div>
  );
}
