"use client";

import * as React from "react";
import {
  Activity,
  AlertTriangle,
  BarChart3,
  CheckCircle2,
  Layers,
  PieChart,
  RefreshCw,
  ShieldAlert,
  Sliders,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import {
  CorrelationHeatmap,
  MonteCarloFanChart,
  ParameterSensitivityHeatmap,
  SensitivityBarChart,
  WalkForwardWindowChart,
} from "@/components/research-charts";
import {
  cancelResearchExperiment,
  compareStrategyEvaluations,
  fetchResearchExperiments,
  fetchStrategyEvaluations,
  recoverResearchExperiments,
  runBootstrapAnalysis,
  runExecutionSensitivity,
  runMonteCarloAnalysis,
  runMultiCriteriaComparison,
  runOverfittingDiagnostics,
  runParameterOptimization,
  runParameterSensitivity,
  runPortfolioResearch,
  runRegimeAnalysis,
  runStrategyEvaluation,
  runWalkForward,
  type BacktestRunItem,
  type EvaluationComparisonResult,
  type HistoricalDatasetItem,
  type MultiComparisonResult,
  type OptimizationRunResult,
  type PortfolioAnalysisResult,
  type ResearchExperimentItem,
  type RobustnessResultPayload,
  type StrategyDefinitionItem,
  type StrategyEvaluationReportItem,
  type WalkForwardRunResult,
} from "@/lib/research-api";

type QuantLabTab =
  | "walkforward"
  | "optimize"
  | "robustness"
  | "regimes"
  | "evaluation"
  | "portfolio"
  | "experiments";

const JOB_STATUS_LABELS: Record<string, string> = {
  PENDING: "Accepted",
  RUNNING: "Running",
  CANCEL_REQUESTED: "Cancellation Requested",
  COMPLETED: "Completed",
  FAILED: "Failed",
  CANCELLED: "Cancelled",
};

function parseIntStrict(raw: string, fallback: number): number {
  const trimmed = raw.trim();
  if (!/^-?\d+$/.test(trimmed)) return fallback;
  const n = Number.parseInt(trimmed, 10);
  return Number.isFinite(n) ? n : fallback;
}

function parseFiniteNumStrict(raw: string): number | null {
  const trimmed = raw.trim();
  if (!trimmed) return null;
  const n = Number(trimmed);
  return Number.isFinite(n) ? n : null;
}

function formatJobStatus(status: string): string {
  return JOB_STATUS_LABELS[status] ?? status;
}

export function Phase5QuantLab({
  datasets,
  strategies,
  selectedDatasetId,
  selectedStrategyId,
  strategyParams,
  backtests,
  selectedRun,
  compareIds,
  gapPolicy,
}: {
  datasets: HistoricalDatasetItem[];
  strategies: StrategyDefinitionItem[];
  selectedDatasetId: string;
  selectedStrategyId: string;
  strategyParams: Record<string, string>;
  backtests: BacktestRunItem[];
  selectedRun: BacktestRunItem | null;
  compareIds: string[];
  gapPolicy: "REJECT_INCOMPLETE" | "ALLOW_GAPS_EXPLICIT";
}) {
  const [activeTab, setActiveTab] = React.useState<QuantLabTab>("walkforward");
  const [experiments, setExperiments] = React.useState<ResearchExperimentItem[]>([]);
  const [labMessage, setLabMessage] = React.useState<string | null>(null);
  const [labError, setLabError] = React.useState<string | null>(null);
  const [busy, setBusy] = React.useState(false);
  const [executionMode, setExecutionMode] = React.useState<"SYNC" | "ASYNC">("SYNC");

  // Walk-Forward state
  const [wfMode, setWfMode] = React.useState<"ROLLING" | "EXPANDING">("ROLLING");
  const [wfTrainBars, setWfTrainBars] = React.useState("30");
  const [wfValBars, setWfValBars] = React.useState("15");
  const [wfTestBars, setWfTestBars] = React.useState("15");
  const [wfStepBars, setWfStepBars] = React.useState("15");
  const [wfPurgeBars, setWfPurgeBars] = React.useState("2");
  const [wfEmbargoBars, setWfEmbargoBars] = React.useState("1");
  const [wfWarmupBars, setWfWarmupBars] = React.useState("5");
  const [wfResultState, setWfResultState] = React.useState<{
    scope: string;
    data: WalkForwardRunResult;
  } | null>(null);

  // Optimization state
  const [optMethod, setOptMethod] = React.useState<"GRID" | "RANDOM">("GRID");
  const [optAxisName, setOptAxisName] = React.useState("");
  const [optAxisMin, setOptAxisMin] = React.useState("2");
  const [optAxisMax, setOptAxisMax] = React.useState("6");
  const [optAxisStep, setOptAxisStep] = React.useState("2");
  const [optMaxTrials, setOptMaxTrials] = React.useState("25");
  const [optSeed, setOptSeed] = React.useState("42");
  const [optResultState, setOptResultState] = React.useState<{
    scope: string;
    data: OptimizationRunResult;
  } | null>(null);

  // Robustness state
  const [mcSimulations, setMcSimulations] = React.useState("500");
  const [mcSeed, setMcSeed] = React.useState("42");
  const [mcResultState, setMcResultState] = React.useState<{
    scope: string;
    data: RobustnessResultPayload;
  } | null>(null);
  const [bootResultState, setBootResultState] = React.useState<{
    scope: string;
    data: RobustnessResultPayload;
  } | null>(null);
  const [sensParam, setSensParam] = React.useState("");
  const [sensValues, setSensValues] = React.useState("2,3,4,5,6");
  const [sensParam2, setSensParam2] = React.useState("");
  const [sensValues2, setSensValues2] = React.useState("");
  const [ddLimitPct, setDdLimitPct] = React.useState("25");
  const [sensResultState, setSensResultState] = React.useState<{
    scope: string;
    data: RobustnessResultPayload;
  } | null>(null);
  const [overfitResultState, setOverfitResultState] = React.useState<{
    scope: string;
    data: RobustnessResultPayload;
  } | null>(null);

  // Market Regime & Unified Strategy Evaluation state (Phase 7)
  const [regimeResultState, setRegimeResultState] = React.useState<{
    scope: string;
    data: RobustnessResultPayload;
  } | null>(null);
  const [evaluations, setEvaluations] = React.useState<StrategyEvaluationReportItem[]>([]);
  const [selectedEvaluation, setSelectedEvaluation] =
    React.useState<StrategyEvaluationReportItem | null>(null);
  const [evalCompareIds, setEvalCompareIds] = React.useState<string[]>([]);
  const [evalComparison, setEvalComparison] =
    React.useState<EvaluationComparisonResult | null>(null);

  // Portfolio & Execution & Multi-Criteria state
  const [portMethod, setPortMethod] = React.useState<
    "EQUAL_WEIGHT" | "INVERSE_VOLATILITY" | "MIN_VARIANCE" | "RISK_PARITY" | "MAX_SHARPE"
  >("RISK_PARITY");
  const [portResultState, setPortResultState] = React.useState<{
    scope: string;
    data: PortfolioAnalysisResult;
  } | null>(null);
  const [execResultState, setExecResultState] = React.useState<{
    scope: string;
    data: ResearchExperimentItem;
  } | null>(null);
  const [multiCompResultState, setMultiCompResultState] = React.useState<{
    scope: string;
    data: MultiComparisonResult;
  } | null>(null);
  const [overfitSourcePref, setOverfitSourcePref] = React.useState<
    "AUTO" | "WALK_FORWARD" | "OPTIMIZATION"
  >("AUTO");

  const datasetScopeKey = `${selectedDatasetId}::${selectedStrategyId}::${gapPolicy}::${JSON.stringify(strategyParams)}`;
  const runScopeKey = selectedRun?.id ?? "";
  const compareScopeKey = (
    compareIds.length >= 2 ? compareIds : backtests.slice(0, 2).map((b) => b.id)
  ).join(",");
  const overfitScopeKey = `${runScopeKey}::${datasetScopeKey}::${overfitSourcePref}`;

  const wfResult = wfResultState?.scope === datasetScopeKey ? wfResultState.data : null;
  const optResult = optResultState?.scope === datasetScopeKey ? optResultState.data : null;
  const sensResult = sensResultState?.scope === datasetScopeKey ? sensResultState.data : null;
  const execResult = execResultState?.scope === datasetScopeKey ? execResultState.data : null;
  const mcResult = mcResultState?.scope === runScopeKey ? mcResultState.data : null;
  const bootResult = bootResultState?.scope === runScopeKey ? bootResultState.data : null;
  const overfitResult = overfitResultState?.scope === overfitScopeKey ? overfitResultState.data : null;
  const regimeResult = regimeResultState?.scope === `${runScopeKey}::${datasetScopeKey}` ? regimeResultState.data : null;
  const portResult = portResultState?.scope === `${compareScopeKey}::${portMethod}` ? portResultState.data : null;
  const multiCompResult = multiCompResultState?.scope === compareScopeKey ? multiCompResultState.data : null;

  const activeStrategy = strategies.find((s) => s.strategy_id === selectedStrategyId) ?? null;
  const defaultNumericParam =
    activeStrategy?.parameters.find(
      (p) => p.param_type === "int" || p.param_type === "decimal",
    )?.name ?? "fast_period";
  const effectiveOptAxis = optAxisName.trim() || defaultNumericParam;
  const effectiveSensParam = sensParam.trim() || defaultNumericParam;

  const refreshExperiments = React.useCallback(async () => {
    const [expRes, evalRes] = await Promise.all([
      fetchResearchExperiments(),
      fetchStrategyEvaluations(),
    ]);
    if (expRes.ok && expRes.payload?.data) {
      setExperiments(expRes.payload.data);
    }
    if (evalRes.ok && evalRes.payload?.data) {
      setEvaluations(evalRes.payload.data);
    }
  }, []);

  React.useEffect(() => {
    let active = true;
    void (async () => {
      const [expRes, evalRes] = await Promise.all([
        fetchResearchExperiments(),
        fetchStrategyEvaluations(),
      ]);
      if (active && expRes.ok && expRes.payload?.data) {
        setExperiments(expRes.payload.data);
      }
      if (active && evalRes.ok && evalRes.payload?.data) {
        setEvaluations(evalRes.payload.data);
      }
    })();
    return () => {
      active = false;
    };
  }, []);

  const hasActiveJobs = experiments.some(
    (e) => e.status === "PENDING" || e.status === "RUNNING" || e.status === "CANCEL_REQUESTED",
  );
  React.useEffect(() => {
    if (!hasActiveJobs) return;
    const timer = window.setInterval(() => {
      void refreshExperiments();
    }, 2000);
    return () => window.clearInterval(timer);
  }, [hasActiveJobs, refreshExperiments]);

  function parsedParams(): Record<string, unknown> {
    const out: Record<string, unknown> = {};
    if (!activeStrategy) return out;
    for (const p of activeStrategy.parameters) {
      const raw = strategyParams[p.name] ?? String(p.default);
      out[p.name] = p.param_type === "int" ? Number.parseInt(raw, 10) : raw;
    }
    return out;
  }

  async function handleRunWalkForward() {
    if (!selectedDatasetId || !selectedStrategyId) {
      setLabError("Select a historical dataset and strategy first.");
      return;
    }
    setBusy(true);
    setLabError(null);
    setLabMessage(null);
    const res = await runWalkForward({
      name: `WF-${selectedStrategyId}-${wfMode}`,
      dataset_id: selectedDatasetId,
      strategy_id: selectedStrategyId,
      window_mode: wfMode,
      train_bars: parseIntStrict(wfTrainBars, 30),
      val_bars: parseIntStrict(wfValBars, 15),
      test_bars: parseIntStrict(wfTestBars, 15),
      step_bars: parseIntStrict(wfStepBars, 15),
      purge_bars: parseIntStrict(wfPurgeBars, 0),
      embargo_bars: parseIntStrict(wfEmbargoBars, 0),
      warmup_bars: parseIntStrict(wfWarmupBars, 0),
      base_params: parsedParams(),
      gap_policy: gapPolicy,
      execution_mode: executionMode,
    });
    if (res.ok && res.payload?.data) {
      setWfResultState({ scope: datasetScopeKey, data: res.payload.data });
      const st = res.payload.data.experiment.status;
      setLabMessage(
        st === "PENDING" || st === "RUNNING"
          ? `Walk-forward job ${formatJobStatus(st)}; inspect progress or cancel in Experiments tab.`
          : "Walk-forward validation completed with isolated OOS windows.",
      );
      await refreshExperiments();
    } else {
      setLabError(res.payload?.error?.message ?? res.networkError ?? "Walk-forward failed.");
    }
    setBusy(false);
  }

  async function handleRunOptimization() {
    if (!selectedDatasetId || !selectedStrategyId) {
      setLabError("Select a historical dataset and strategy first.");
      return;
    }
    const minVal = parseFiniteNumStrict(optAxisMin);
    const maxVal = parseFiniteNumStrict(optAxisMax);
    const stepVal = parseFiniteNumStrict(optAxisStep);
    const seedVal = parseIntStrict(optSeed, 42);
    const maxTrialsVal = parseIntStrict(optMaxTrials, 25);
    if (minVal === null || maxVal === null || stepVal === null || stepVal <= 0) {
      setLabError("Optimization axis min, max, and step must be valid finite numbers (step > 0).");
      return;
    }
    if (seedVal < 0) {
      setLabError("Random seed must be non-negative (>= 0).");
      return;
    }
    setBusy(true);
    setLabError(null);
    setLabMessage(null);
    const res = await runParameterOptimization({
      name: `OPT-${selectedStrategyId}-${optMethod}`,
      dataset_id: selectedDatasetId,
      strategy_id: selectedStrategyId,
      axes: [
        {
          name: effectiveOptAxis,
          min_value: minVal,
          max_value: maxVal,
          step: stepVal,
        },
      ],
      fixed_params: parsedParams(),
      search_method: optMethod,
      max_trials: maxTrialsVal,
      random_seed: seedVal,
      gap_policy: gapPolicy,
      execution_mode: executionMode,
    });
    if (res.ok && res.payload?.data) {
      setOptResultState({ scope: datasetScopeKey, data: res.payload.data });
      const st = res.payload.data.experiment.status;
      setLabMessage(
        st === "PENDING" || st === "RUNNING"
          ? `Optimization job ${formatJobStatus(st)}; monitor or cancel in Experiments tab.`
          : "Parameter optimization finished strictly on train+validation splits.",
      );
      await refreshExperiments();
    } else {
      setLabError(res.payload?.error?.message ?? res.networkError ?? "Optimization failed.");
    }
    setBusy(false);
  }

  async function handleRunMonteCarlo() {
    if (!selectedRun) {
      setLabError("Select a backtest run in Section 5 first.");
      return;
    }
    const simsVal = parseIntStrict(mcSimulations, 500);
    const seedVal = parseIntStrict(mcSeed, 42);
    if (seedVal < 0) {
      setLabError("Monte Carlo random seed must be non-negative (>= 0).");
      return;
    }
    setBusy(true);
    setLabError(null);
    const res = await runMonteCarloAnalysis({
      name: `MC-${selectedRun.strategy_id}`,
      backtest_run_id: selectedRun.id,
      simulations: simsVal,
      random_seed: seedVal,
      drawdown_limit_pct: ddLimitPct.trim() || "25",
      resample_mode: "BOTH",
    });
    if (res.ok && res.payload?.data) {
      setMcResultState({ scope: runScopeKey, data: res.payload.data });
      setLabMessage("Monte Carlo resampling finished.");
      await refreshExperiments();
    } else {
      setLabError(res.payload?.error?.message ?? res.networkError ?? "Monte Carlo failed.");
    }
    setBusy(false);
  }

  async function handleRunBootstrap() {
    if (!selectedRun) {
      setLabError("Select a backtest run in Section 5 first.");
      return;
    }
    const seedVal = parseIntStrict(mcSeed, 42);
    if (seedVal < 0) {
      setLabError("Bootstrap random seed must be non-negative (>= 0).");
      return;
    }
    setBusy(true);
    setLabError(null);
    const res = await runBootstrapAnalysis({
      name: `BOOT-${selectedRun.strategy_id}`,
      backtest_run_id: selectedRun.id,
      resamples: 1000,
      confidence_level: "0.95",
      random_seed: seedVal,
    });
    if (res.ok && res.payload?.data) {
      setBootResultState({ scope: runScopeKey, data: res.payload.data });
      await refreshExperiments();
    } else {
      setLabError(res.payload?.error?.message ?? res.networkError ?? "Bootstrap failed.");
    }
    setBusy(false);
  }

  async function handleRunSensitivity() {
    if (!selectedDatasetId || !selectedStrategyId) {
      setLabError("Select a dataset and strategy first.");
      return;
    }
    setBusy(true);
    setLabError(null);
    const vals = sensValues
      .split(",")
      .map((s) => s.trim())
      .filter(Boolean)
      .map((v) => (/^-?\d+$/.test(v) ? Number.parseInt(v, 10) : v));
    const vals2 = sensValues2
      .split(",")
      .map((s) => s.trim())
      .filter(Boolean)
      .map((v) => (/^-?\d+$/.test(v) ? Number.parseInt(v, 10) : v));
    const res = await runParameterSensitivity({
      name: `SENS-${selectedStrategyId}-${effectiveSensParam}`,
      dataset_id: selectedDatasetId,
      strategy_id: selectedStrategyId,
      base_params: parsedParams(),
      parameter_name: effectiveSensParam,
      candidate_values: vals,
      secondary_parameter_name: sensParam2.trim() || undefined,
      secondary_candidate_values: sensParam2.trim() && vals2.length > 0 ? vals2 : undefined,
      gap_policy: gapPolicy,
    });
    if (res.ok && res.payload?.data) {
      setSensResultState({ scope: datasetScopeKey, data: res.payload.data });
      await refreshExperiments();
    } else {
      setLabError(res.payload?.error?.message ?? res.networkError ?? "Sensitivity analysis failed.");
    }
    setBusy(false);
  }

  async function handleRunOverfitting() {
    if (!selectedRun && !wfResult && !optResult) {
      setLabError("Select a backtest run or run Walk-Forward / Optimization first.");
      return;
    }
    setBusy(true);
    setLabError(null);
    const res = await runOverfittingDiagnostics({
      name: "Overfitting & DSR Audit",
      source_experiment_id:
        overfitSourcePref === "WALK_FORWARD"
          ? wfResult?.experiment.id
          : overfitSourcePref === "OPTIMIZATION"
            ? optResult?.experiment.id
            : (optResult?.experiment.id ?? wfResult?.experiment.id),
      backtest_run_id: selectedRun?.id,
      num_trials_tested:
        overfitSourcePref === "WALK_FORWARD"
          ? Number((wfResult?.experiment.config?.candidate_count as number | undefined) ?? 1)
          : (optResult?.trials.length ?? 1),
    });
    if (res.ok && res.payload?.data) {
      setOverfitResultState({ scope: overfitScopeKey, data: res.payload.data });
      await refreshExperiments();
    } else {
      setLabError(res.payload?.error?.message ?? res.networkError ?? "Overfitting analysis failed.");
    }
    setBusy(false);
  }

  async function handleRunPortfolio() {
    const runIds = compareIds.length >= 2 ? compareIds : backtests.slice(0, 2).map((b) => b.id);
    if (runIds.length < 2) {
      setLabError("Need at least 2 backtest runs (or select 2+ in Section 5) for portfolio research.");
      return;
    }
    setBusy(true);
    setLabError(null);
    const res = await runPortfolioResearch({
      name: `PORT-${portMethod}`,
      backtest_run_ids: runIds,
      optimization_method: portMethod,
    });
    if (res.ok && res.payload?.data) {
      setPortResultState({
        scope: `${compareScopeKey}::${portMethod}`,
        data: res.payload.data,
      });
      await refreshExperiments();
    } else {
      setLabError(res.payload?.error?.message ?? res.networkError ?? "Portfolio analysis failed.");
    }
    setBusy(false);
  }

  async function handleRunExecSensitivity() {
    if (!selectedDatasetId || !selectedStrategyId) {
      setLabError("Select a dataset and strategy first.");
      return;
    }
    setBusy(true);
    setLabError(null);
    const res = await runExecutionSensitivity({
      name: `EXEC-${selectedStrategyId}`,
      dataset_id: selectedDatasetId,
      strategy_id: selectedStrategyId,
      strategy_params: parsedParams(),
      gap_policy: gapPolicy,
    });
    if (res.ok && res.payload?.data) {
      setExecResultState({ scope: datasetScopeKey, data: res.payload.data });
      await refreshExperiments();
    } else {
      setLabError(res.payload?.error?.message ?? res.networkError ?? "Execution sensitivity failed.");
    }
    setBusy(false);
  }

  async function handleRunMultiComparison() {
    const runIds = compareIds.length >= 2 ? compareIds : backtests.slice(0, 2).map((b) => b.id);
    if (runIds.length < 2) {
      setLabError("Select 2+ backtest runs in Section 5 for multi-criteria comparison.");
      return;
    }
    setBusy(true);
    setLabError(null);
    const res = await runMultiCriteriaComparison({
      name: "Balanced Strategy Scorecard",
      backtest_run_ids: runIds,
      require_matching_assumptions: true,
    });
    if (res.ok && res.payload?.data) {
      setMultiCompResultState({
        scope: compareScopeKey,
        data: res.payload.data,
      });
      await refreshExperiments();
    } else {
      setLabError(res.payload?.error?.message ?? res.networkError ?? "Multi-criteria comparison failed.");
    }
    setBusy(false);
  }

  async function handleRunRegimeAnalysis() {
    if (!selectedRun && (!selectedDatasetId || !selectedStrategyId)) {
      setLabError("Select a backtest run or dataset + strategy first.");
      return;
    }
    setBusy(true);
    setLabError(null);
    const res = await runRegimeAnalysis({
      name: `REGIME-${selectedStrategyId || "RUN"}`,
      backtest_run_id: selectedRun?.id,
      dataset_id: selectedRun ? undefined : selectedDatasetId,
      strategy_id: selectedRun ? undefined : selectedStrategyId,
      strategy_params: selectedRun ? undefined : parsedParams(),
      gap_policy: gapPolicy,
    });
    if (res.ok && res.payload?.data) {
      setRegimeResultState({ scope: `${runScopeKey}::${datasetScopeKey}`, data: res.payload.data });
      setLabMessage("Causal market regime analysis completed.");
      await refreshExperiments();
    } else {
      setLabError(res.payload?.error?.message ?? res.networkError ?? "Regime analysis failed.");
    }
    setBusy(false);
  }

  async function handleRunUnifiedEvaluation() {
    if (!selectedDatasetId || !selectedStrategyId) {
      setLabError("Select a historical dataset and strategy first.");
      return;
    }
    const simsVal = parseIntStrict(mcSimulations, 500);
    const seedVal = parseIntStrict(mcSeed, 42);
    const vals = sensValues
      .split(",")
      .map((s) => s.trim())
      .filter(Boolean)
      .map((v) => (/^-?\d+$/.test(v) ? Number.parseInt(v, 10) : v));
    setBusy(true);
    setLabError(null);
    setLabMessage(null);
    const res = await runStrategyEvaluation({
      name: `EVAL-${selectedStrategyId}`,
      dataset_id: selectedDatasetId,
      strategy_id: selectedStrategyId,
      strategy_params: parsedParams(),
      wf_window_mode: wfMode,
      mc_simulations: simsVal,
      drawdown_limit_pct: ddLimitPct.trim() || "25",
      sensitivity_param: effectiveSensParam,
      sensitivity_values: vals.length > 0 ? vals : undefined,
      random_seed: seedVal,
      gap_policy: gapPolicy,
      execution_mode: executionMode,
    });
    if (res.ok && res.payload?.data) {
      if (res.payload.data.evaluation) {
        setSelectedEvaluation(res.payload.data.evaluation);
        setLabMessage(
          `Unified evaluation completed: ${res.payload.data.evaluation.robustness_classification}`,
        );
      } else {
        setLabMessage(
          `Unified evaluation accepted (${formatJobStatus(res.payload.data.experiment.status)}).`,
        );
      }
      await refreshExperiments();
    } else {
      setLabError(
        res.payload?.error?.message ?? res.networkError ?? "Unified evaluation failed.",
      );
    }
    setBusy(false);
  }

  async function handleCompareEvaluations() {
    if (evalCompareIds.length < 2) {
      setLabError("Select at least 2 strategy evaluation reports to compare.");
      return;
    }
    setBusy(true);
    setLabError(null);
    const res = await compareStrategyEvaluations({ evaluation_ids: evalCompareIds });
    if (res.ok && res.payload?.data) {
      setEvalComparison(res.payload.data);
    } else {
      setLabError(res.payload?.error?.message ?? res.networkError ?? "Evaluation comparison failed.");
    }
    setBusy(false);
  }

  async function handleRecoverExperiments() {
    setBusy(true);
    const res = await recoverResearchExperiments();
    if (res.ok) {
      setLabMessage(`Recovered ${res.payload?.data?.length ?? 0} interrupted experiment(s).`);
      await refreshExperiments();
    }
    setBusy(false);
  }

  async function handleCancelExperiment(experimentId: string) {
    setBusy(true);
    setLabError(null);
    const res = await cancelResearchExperiment(experimentId);
    if (res.ok && res.payload?.data) {
      setLabMessage(`Experiment ${experimentId.slice(0, 8)} status: ${formatJobStatus(res.payload.data.status)}.`);
      await refreshExperiments();
    } else {
      setLabError(res.payload?.error?.message ?? res.networkError ?? "Cancellation failed.");
    }
    setBusy(false);
  }

  return (
    <Card>
      <CardHeader>
        <CardTitle className="flex items-center gap-2 text-base">
          <BarChart3 className="h-4 w-4 text-primary" />
          Quantitative Research &amp; Optimization Lab
        </CardTitle>
        <CardDescription>
          Walk-forward validation, parameter optimization, Monte Carlo overfitting checks, and portfolio allocation.
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-4">
        {/* Tabs */}
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border pb-3">
          <div className="flex flex-wrap gap-2">
            {(
              [
                ["walkforward", "Walk-Forward"],
                ["optimize", "Optimization"],
                ["robustness", "Robustness & Overfitting"],
                ["regimes", "Market Regimes"],
                ["evaluation", `Strategy Evaluation (${evaluations.length})`],
                ["portfolio", "Portfolio, Costs & Ranking"],
                ["experiments", `Experiments (${experiments.length})`],
              ] as Array<[QuantLabTab, string]>
            ).map(([tabKey, label]) => (
              <Button
                key={tabKey}
                type="button"
                size="sm"
                variant={activeTab === tabKey ? "default" : "outline"}
                onClick={() => setActiveTab(tabKey)}
              >
                {label}
              </Button>
            ))}
          </div>
          <label className="flex items-center gap-1.5 text-xs text-muted-foreground">
            <span>Execution Mode:</span>
            <select
              aria-label="Job Execution Mode"
              value={executionMode}
              onChange={(e) => setExecutionMode(e.target.value as "SYNC" | "ASYNC")}
              className="rounded border border-border bg-background px-1.5 py-1 text-xs text-foreground"
            >
              <option value="SYNC">SYNC</option>
              <option value="ASYNC">ASYNC</option>
            </select>
          </label>
        </div>

        {labError ? (
          <div
            role="alert"
            className="flex items-center gap-2 rounded-md border border-rose-500/40 bg-rose-500/10 px-3 py-2 text-xs text-rose-700 dark:text-rose-300"
          >
            <ShieldAlert className="h-4 w-4 shrink-0" />
            {labError}
          </div>
        ) : null}

        {labMessage ? (
          <div className="flex items-center gap-2 rounded-md border border-emerald-500/40 bg-emerald-500/10 px-3 py-2 text-xs text-emerald-700 dark:text-emerald-300">
            <CheckCircle2 className="h-4 w-4 shrink-0" />
            {labMessage}
          </div>
        ) : null}

        {/* WALK-FORWARD TAB */}
        {activeTab === "walkforward" ? (
          <div className="space-y-4">
            <div className="grid gap-3 sm:grid-cols-4">
              <label className="space-y-1 text-xs">
                <span className="text-muted-foreground">Window Mode</span>
                <select
                  aria-label="Walk-Forward Mode"
                  value={wfMode}
                  onChange={(e) => setWfMode(e.target.value as "ROLLING" | "EXPANDING")}
                  className="w-full rounded-md border border-border bg-background px-2 py-1.5 text-xs"
                >
                  <option value="ROLLING">ROLLING</option>
                  <option value="EXPANDING">EXPANDING</option>
                </select>
              </label>
              <label className="space-y-1 text-xs">
                <span className="text-muted-foreground">Train / Val / Test Bars</span>
                <div className="flex gap-1">
                  <input
                    aria-label="Train Bars"
                    value={wfTrainBars}
                    onChange={(e) => setWfTrainBars(e.target.value)}
                    className="w-1/3 rounded-md border border-border bg-background px-2 py-1 text-xs"
                  />
                  <input
                    aria-label="Val Bars"
                    value={wfValBars}
                    onChange={(e) => setWfValBars(e.target.value)}
                    className="w-1/3 rounded-md border border-border bg-background px-2 py-1 text-xs"
                  />
                  <input
                    aria-label="Test Bars"
                    value={wfTestBars}
                    onChange={(e) => setWfTestBars(e.target.value)}
                    className="w-1/3 rounded-md border border-border bg-background px-2 py-1 text-xs"
                  />
                </div>
              </label>
              <label className="space-y-1 text-xs">
                <span className="text-muted-foreground">Step / Purge / Embargo / Warmup</span>
                <div className="flex gap-1">
                  <input
                    aria-label="Step Bars"
                    value={wfStepBars}
                    onChange={(e) => setWfStepBars(e.target.value)}
                    className="w-1/4 rounded-md border border-border bg-background px-1.5 py-1 text-xs"
                  />
                  <input
                    aria-label="Purge Bars"
                    value={wfPurgeBars}
                    onChange={(e) => setWfPurgeBars(e.target.value)}
                    className="w-1/4 rounded-md border border-border bg-background px-1.5 py-1 text-xs"
                  />
                  <input
                    aria-label="Embargo Bars"
                    value={wfEmbargoBars}
                    onChange={(e) => setWfEmbargoBars(e.target.value)}
                    className="w-1/4 rounded-md border border-border bg-background px-1.5 py-1 text-xs"
                  />
                  <input
                    aria-label="Warmup Bars"
                    value={wfWarmupBars}
                    onChange={(e) => setWfWarmupBars(e.target.value)}
                    className="w-1/4 rounded-md border border-border bg-background px-1.5 py-1 text-xs"
                  />
                </div>
              </label>
              <div className="flex items-end">
                <Button
                  type="button"
                  size="sm"
                  disabled={busy || datasets.length === 0}
                  onClick={() => void handleRunWalkForward()}
                >
                  Run Walk-Forward Validation
                </Button>
              </div>
            </div>

            {wfResult ? (
              <div className="space-y-3">
                <div className="space-y-2 rounded-md border border-border bg-muted/20 p-3 text-xs">
                  <p className="font-medium">
                    Summary: {String(wfResult.experiment.summary?.windows_count ?? 0)} windows |
                    Compounded OOS Return:{" "}
                    <span className="font-mono">
                      {String(wfResult.experiment.summary?.oos_compounded_return_pct ?? "Unavailable")}%
                    </span>{" "}
                    | Parameter Stability:{" "}
                    <span className="font-mono">
                      {String(wfResult.experiment.summary?.parameter_stability_ratio ?? "Unavailable")}
                    </span>{" "}
                    | OOS used for selection: <span className="font-mono">false</span>
                  </p>
                  {wfResult.experiment.summary?.overfit_note ? (
                    <p
                      className={
                        wfResult.experiment.summary?.overfit_warning
                          ? "font-medium text-amber-600 dark:text-amber-300"
                          : "text-emerald-700 dark:text-emerald-300"
                      }
                    >
                      {String(wfResult.experiment.summary.overfit_note)}
                      {wfResult.experiment.summary?.is_to_oos_sharpe_ratio &&
                      wfResult.experiment.summary.is_to_oos_sharpe_ratio !== "Unavailable"
                        ? ` (IS/OOS Sharpe ratio: ${String(wfResult.experiment.summary.is_to_oos_sharpe_ratio)}x)`
                        : ""}
                    </p>
                  ) : null}
                </div>
                <WalkForwardWindowChart
                  windows={wfResult.windows.map((w) => ({
                    window_index: w.window_index,
                    val_return_pct:
                      w.val_metrics.total_return_pct != null
                        ? Number(w.val_metrics.total_return_pct)
                        : null,
                    oos_return_pct:
                      w.oos_net_return_pct != null ? Number(w.oos_net_return_pct) : null,
                  }))}
                />
                <div className="overflow-x-auto">
                  <table className="w-full text-left text-xs">
                    <thead className="border-b border-border text-muted-foreground">
                      <tr>
                        <th className="py-1.5 pr-3">Window</th>
                        <th className="py-1.5 pr-3">Train</th>
                        <th className="py-1.5 pr-3">Val</th>
                        <th className="py-1.5 pr-3">OOS Test</th>
                        <th className="py-1.5 pr-3">OOS Return %</th>
                        <th className="py-1.5">OOS Trades</th>
                      </tr>
                    </thead>
                    <tbody>
                      {wfResult.windows.map((w) => (
                        <tr key={w.window_index} className="border-b border-border/40 font-mono">
                          <td className="py-1.5 pr-3">#{w.window_index}</td>
                          <td className="py-1.5 pr-3">
                            {w.train_start.slice(0, 10)}→{w.train_end.slice(0, 10)}
                          </td>
                          <td className="py-1.5 pr-3">
                            {w.val_start.slice(0, 10)}→{w.val_end.slice(0, 10)}
                          </td>
                          <td className="py-1.5 pr-3">
                            {w.oos_start.slice(0, 10)}→{w.oos_end.slice(0, 10)}
                          </td>
                          <td className="py-1.5 pr-3">{w.oos_net_return_pct ?? "Unavailable"}</td>
                          <td className="py-1.5">{w.oos_trades_count}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
            ) : (
              <p className="text-xs text-muted-foreground">
                No walk-forward run executed yet in this session. Chronological purge and embargo
                prevent train/val/test leakage.
              </p>
            )}
          </div>
        ) : null}

        {/* OPTIMIZATION TAB */}
        {activeTab === "optimize" ? (
          <div className="space-y-4">
            <div className="grid gap-3 sm:grid-cols-5">
              <label className="space-y-1 text-xs">
                <span className="text-muted-foreground">Search Method</span>
                <select
                  aria-label="Search Method"
                  value={optMethod}
                  onChange={(e) => setOptMethod(e.target.value as "GRID" | "RANDOM")}
                  className="w-full rounded-md border border-border bg-background px-2 py-1.5 text-xs"
                >
                  <option value="GRID">GRID</option>
                  <option value="RANDOM">RANDOM</option>
                </select>
              </label>
              <label className="space-y-1 text-xs">
                <span className="text-muted-foreground">Parameter Axis</span>
                <input
                  aria-label="Optimization Axis Name"
                  placeholder={defaultNumericParam}
                  value={optAxisName}
                  onChange={(e) => setOptAxisName(e.target.value)}
                  className="w-full rounded-md border border-border bg-background px-2 py-1.5 text-xs"
                />
              </label>
              <label className="space-y-1 text-xs">
                <span className="text-muted-foreground">Min / Max / Step</span>
                <div className="flex gap-1">
                  <input
                    aria-label="Axis Min"
                    value={optAxisMin}
                    onChange={(e) => setOptAxisMin(e.target.value)}
                    className="w-1/3 rounded-md border border-border bg-background px-2 py-1 text-xs"
                  />
                  <input
                    aria-label="Axis Max"
                    value={optAxisMax}
                    onChange={(e) => setOptAxisMax(e.target.value)}
                    className="w-1/3 rounded-md border border-border bg-background px-2 py-1 text-xs"
                  />
                  <input
                    aria-label="Axis Step"
                    value={optAxisStep}
                    onChange={(e) => setOptAxisStep(e.target.value)}
                    className="w-1/3 rounded-md border border-border bg-background px-2 py-1 text-xs"
                  />
                </div>
              </label>
              <label className="space-y-1 text-xs">
                <span className="text-muted-foreground">Max Trials / Seed</span>
                <div className="flex gap-1">
                  <input
                    aria-label="Max Trials"
                    value={optMaxTrials}
                    onChange={(e) => setOptMaxTrials(e.target.value)}
                    className="w-1/2 rounded-md border border-border bg-background px-2 py-1 text-xs"
                  />
                  <input
                    aria-label="Random Seed"
                    value={optSeed}
                    onChange={(e) => setOptSeed(e.target.value)}
                    className="w-1/2 rounded-md border border-border bg-background px-2 py-1 text-xs"
                  />
                </div>
              </label>
              <div className="flex items-end">
                <Button
                  type="button"
                  size="sm"
                  disabled={busy || datasets.length === 0}
                  onClick={() => void handleRunOptimization()}
                >
                  <Sliders className="mr-1.5 h-3.5 w-3.5" /> Run Optimization
                </Button>
              </div>
            </div>

            {optResult ? (
              <div className="overflow-x-auto">
                <table className="w-full text-left text-xs">
                  <thead className="border-b border-border text-muted-foreground">
                    <tr>
                      <th className="py-1.5 pr-3">Trial</th>
                      <th className="py-1.5 pr-3">Params</th>
                      <th className="py-1.5 pr-3">Train Score</th>
                      <th className="py-1.5 pr-3">Val Score</th>
                      <th className="py-1.5">Selected</th>
                    </tr>
                  </thead>
                  <tbody>
                    {optResult.trials.map((t) => (
                      <tr key={t.trial_index} className="border-b border-border/40 font-mono">
                        <td className="py-1.5 pr-3">#{t.trial_index}</td>
                        <td className="py-1.5 pr-3">{JSON.stringify(t.params)}</td>
                        <td className="py-1.5 pr-3">{t.train_score ?? "Unavailable"}</td>
                        <td className="py-1.5 pr-3">{t.val_score ?? "Unavailable"}</td>
                        <td className="py-1.5">{t.is_selected ? "SELECTED (Val)" : "—"}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            ) : (
              <p className="text-xs text-muted-foreground">
                Optimization ranks trials strictly on training &amp; validation slices before optional
                single-pass holdout evaluation.
              </p>
            )}
          </div>
        ) : null}

        {/* ROBUSTNESS & OVERFITTING TAB */}
        {activeTab === "robustness" ? (
          <div className="space-y-4">
            <div className="grid gap-3 sm:grid-cols-4">
              <label className="space-y-1 text-xs">
                <span className="text-muted-foreground">MC Sims / Seed / DD Limit %</span>
                <div className="flex gap-1">
                  <input
                    aria-label="Monte Carlo Simulations"
                    value={mcSimulations}
                    onChange={(e) => setMcSimulations(e.target.value)}
                    className="w-1/3 rounded-md border border-border bg-background px-2 py-1 text-xs"
                  />
                  <input
                    aria-label="Monte Carlo Seed"
                    value={mcSeed}
                    onChange={(e) => setMcSeed(e.target.value)}
                    className="w-1/3 rounded-md border border-border bg-background px-2 py-1 text-xs"
                  />
                  <input
                    aria-label="Drawdown Limit %"
                    value={ddLimitPct}
                    onChange={(e) => setDdLimitPct(e.target.value)}
                    className="w-1/3 rounded-md border border-border bg-background px-2 py-1 text-xs"
                  />
                </div>
              </label>
              <label className="space-y-1 text-xs">
                <span className="text-muted-foreground">Sensitivity Axis 1 &amp; Grid</span>
                <div className="flex gap-1">
                  <input
                    aria-label="Sensitivity Parameter"
                    placeholder={defaultNumericParam}
                    value={sensParam}
                    onChange={(e) => setSensParam(e.target.value)}
                    className="w-1/2 rounded-md border border-border bg-background px-2 py-1 text-xs"
                  />
                  <input
                    aria-label="Sensitivity Values"
                    value={sensValues}
                    onChange={(e) => setSensValues(e.target.value)}
                    className="w-1/2 rounded-md border border-border bg-background px-2 py-1 text-xs"
                  />
                </div>
              </label>
              <label className="space-y-1 text-xs">
                <span className="text-muted-foreground">Optional 2D Axis 2 &amp; Values</span>
                <div className="flex gap-1">
                  <input
                    aria-label="Secondary Sensitivity Parameter"
                    placeholder="Optional 2D param"
                    value={sensParam2}
                    onChange={(e) => setSensParam2(e.target.value)}
                    className="w-1/2 rounded-md border border-border bg-background px-2 py-1 text-xs"
                  />
                  <input
                    aria-label="Secondary Sensitivity Values"
                    placeholder="Optional values"
                    value={sensValues2}
                    onChange={(e) => setSensValues2(e.target.value)}
                    className="w-1/2 rounded-md border border-border bg-background px-2 py-1 text-xs"
                  />
                </div>
              </label>
              <div className="flex flex-wrap items-end gap-2 sm:col-span-2">
                <Button type="button" size="sm" disabled={busy} onClick={() => void handleRunMonteCarlo()}>
                  Monte Carlo
                </Button>
                <Button type="button" size="sm" variant="outline" disabled={busy} onClick={() => void handleRunBootstrap()}>
                  Bootstrap CI
                </Button>
                <Button type="button" size="sm" variant="outline" disabled={busy} onClick={() => void handleRunSensitivity()}>
                  Sensitivity
                </Button>
                <select
                  aria-label="Overfitting Source Experiment"
                  value={overfitSourcePref}
                  onChange={(e) =>
                    setOverfitSourcePref(
                      e.target.value as "AUTO" | "WALK_FORWARD" | "OPTIMIZATION",
                    )
                  }
                  className="rounded-md border border-border bg-background px-2 py-1 text-xs"
                >
                  <option value="AUTO">Source: Auto (Opt first)</option>
                  <option value="OPTIMIZATION">Source: Optimization</option>
                  <option value="WALK_FORWARD">Source: Walk-Forward</option>
                </select>
                <Button type="button" size="sm" variant="outline" disabled={busy} onClick={() => void handleRunOverfitting()}>
                  Overfitting / DSR
                </Button>
              </div>
            </div>

            {mcResult ? (
              <div className="space-y-2 rounded-md border border-border p-3 text-xs">
                <p className="font-semibold">
                  Monte Carlo ({mcResult.sufficient_sample ? "Sufficient Sample" : "Insufficient Sample"})
                </p>
                {((mcResult.results.return_simulation as Record<string, unknown> | undefined)
                  ?.equity_fan_series as
                  | Array<{ step: number; p05: string; p25: string; p50: string; p75: string; p95: string }>
                  | undefined) ? (
                  <MonteCarloFanChart
                    fan={
                      (mcResult.results.return_simulation as Record<string, unknown>)
                        .equity_fan_series as Array<{
                        step: number;
                        p05: string;
                        p25: string;
                        p50: string;
                        p75: string;
                        p95: string;
                      }>
                    }
                  />
                ) : null}
                <pre className="mt-1 overflow-x-auto font-mono text-[11px] text-muted-foreground">
                  {JSON.stringify(mcResult.results, null, 2)}
                </pre>
              </div>
            ) : null}

            {bootResult ? (
              <div className="rounded-md border border-border p-3 text-xs">
                <p className="font-semibold">Bootstrap Confidence Intervals</p>
                <pre className="mt-1 overflow-x-auto font-mono text-[11px] text-muted-foreground">
                  {JSON.stringify(bootResult.results, null, 2)}
                </pre>
              </div>
            ) : null}

            {sensResult ? (
              <div className="space-y-2 rounded-md border border-border p-3 text-xs">
                <p className="flex items-center gap-1.5 font-semibold">
                  <Activity className="h-3.5 w-3.5" />
                  Sensitivity Sweep | Plateau:{" "}
                  {String(sensResult.results.plateau_classification ?? "Unavailable")} | Isolated
                  Peak: {String(sensResult.results.isolated_peak_detected ?? false)} | Fragile:{" "}
                  {String(sensResult.results.fragile)}
                </p>
                <ParameterSensitivityHeatmap
                  heatmap={
                    (sensResult.results.heatmap as {
                      x_param: string;
                      y_param: string;
                      x_values: string[];
                      y_values: string[];
                      score_matrix: Array<Array<string | null>>;
                      plateau_mask?: boolean[][];
                      best_cell?: [number, number];
                    } | null) ?? null
                  }
                />
                <SensitivityBarChart
                  parameterName={effectiveSensParam}
                  points={(
                    (sensResult.results.points as Array<{
                      parameter_value: string;
                      score: string;
                      is_baseline?: boolean;
                    }>) ?? []
                  ).map((p) => ({
                    label: p.parameter_value,
                    score: p.score && p.score !== "Unavailable" ? Number(p.score) : null,
                    is_baseline: p.is_baseline,
                  }))}
                />
              </div>
            ) : null}

            {overfitResult ? (
              <div className="rounded-md border border-border p-3 text-xs">
                <p className="flex items-center gap-1.5 font-semibold">
                  <AlertTriangle className="h-3.5 w-3.5 text-amber-500" />
                  Overfitting, Profit Concentration &amp; Multiple-Testing Diagnostics
                </p>
                <pre className="mt-1 overflow-x-auto font-mono text-[11px] text-muted-foreground">
                  {JSON.stringify(overfitResult.results, null, 2)}
                </pre>
              </div>
            ) : null}
          </div>
        ) : null}

        {/* MARKET REGIMES TAB */}
        {activeTab === "regimes" ? (
          <div className="space-y-4">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <p className="text-xs text-muted-foreground">
                Strictly causal market regime attribution (Trending vs Sideways, High vs Low
                Volatility) using bars [0..t] only.
              </p>
              <Button
                type="button"
                size="sm"
                disabled={busy}
                onClick={() => void handleRunRegimeAnalysis()}
              >
                Run Market Regime Analysis
              </Button>
            </div>
            {regimeResult ? (
              <div className="space-y-3">
                <div className="rounded-md border border-border bg-muted/20 p-3 text-xs">
                  Single-Regime Dependency Warning:{" "}
                  <span className="font-mono font-semibold">
                    {String(regimeResult.results.single_regime_dependency_warning ?? false)}
                  </span>{" "}
                  | Dominant Profit Regime:{" "}
                  <span className="font-mono">
                    {String(regimeResult.results.dominant_profit_regime ?? "None")}
                  </span>{" "}
                  | Timestamp-Safe Causal:{" "}
                  <span className="font-mono">
                    {String(regimeResult.results.timestamp_safe_causal ?? true)}
                  </span>
                </div>
                {(
                  [
                    ["Trend Regimes", regimeResult.results.trend_regimes],
                    ["Volatility Regimes", regimeResult.results.volatility_regimes],
                  ] as Array<[string, Record<string, Record<string, unknown>> | undefined]>
                ).map(([secTitle, secMap]) =>
                  secMap ? (
                    <div key={secTitle} className="overflow-x-auto">
                      <p className="mb-1 text-xs font-semibold">{secTitle}</p>
                      <table className="w-full text-left text-xs">
                        <thead className="border-b border-border text-muted-foreground">
                          <tr>
                            <th className="py-1.5 pr-3">Regime</th>
                            <th className="py-1.5 pr-3">Bars (%)</th>
                            <th className="py-1.5 pr-3">Return %</th>
                            <th className="py-1.5 pr-3">Sharpe</th>
                            <th className="py-1.5 pr-3">Max DD %</th>
                            <th className="py-1.5 pr-3">Trades / Win %</th>
                            <th className="py-1.5">Sample</th>
                          </tr>
                        </thead>
                        <tbody>
                          {Object.values(secMap).map((row) => (
                            <tr
                              key={String(row.regime)}
                              className="border-b border-border/40 font-mono"
                            >
                              <td className="py-1.5 pr-3">{String(row.regime)}</td>
                              <td className="py-1.5 pr-3">
                                {String(row.bars_count)} ({String(row.time_share_pct)}%)
                              </td>
                              <td className="py-1.5 pr-3">
                                {String(row.cumulative_return_pct)}
                              </td>
                              <td className="py-1.5 pr-3">{String(row.sharpe_ratio)}</td>
                              <td className="py-1.5 pr-3">{String(row.max_drawdown_pct)}</td>
                              <td className="py-1.5 pr-3">
                                {String(row.trades_count)} / {String(row.win_rate_pct)}%
                              </td>
                              <td className="py-1.5">
                                {row.sufficient_sample ? "Sufficient" : "Insufficient"}
                              </td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  ) : null,
                )}
              </div>
            ) : (
              <p className="text-xs text-muted-foreground">
                Run causal market regime analysis against the selected backtest run or dataset to
                inspect Trending vs Sideways and Volatility splits.
              </p>
            )}
          </div>
        ) : null}

        {/* UNIFIED STRATEGY EVALUATION TAB */}
        {activeTab === "evaluation" ? (
          <div className="space-y-4">
            <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-border bg-muted/20 p-3 text-xs">
              <div>
                <p className="font-semibold">
                  Unified Strategy Evaluation Workflow (Research-Only, Non-Auto-Promoting)
                </p>
                <p className="text-muted-foreground">
                  Executes deterministic backtest, walk-forward OOS, Monte Carlo tail risk,
                  bootstrap CIs, parameter sensitivity, overfitting diagnostics, market regimes, and
                  execution friction stress into one reproducible report.
                </p>
              </div>
              <Button
                type="button"
                size="sm"
                disabled={busy || datasets.length === 0}
                onClick={() => void handleRunUnifiedEvaluation()}
              >
                Run Full Strategy Evaluation
              </Button>
            </div>

            {selectedEvaluation ? (
              <div className="space-y-3 rounded-md border border-border p-3 text-xs">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <p className="font-semibold">
                    Report: {selectedEvaluation.strategy_id} v{selectedEvaluation.strategy_version}{" "}
                    | Classification:{" "}
                    <span className="font-mono text-primary">
                      {selectedEvaluation.robustness_classification}
                    </span>
                  </p>
                  <span className="font-mono text-[11px] text-muted-foreground">
                    Hash: {selectedEvaluation.reproducibility_hash_sha256.slice(0, 16)}… | Seed:{" "}
                    {selectedEvaluation.random_seed}
                  </span>
                </div>

                {selectedEvaluation.warnings.length > 0 ? (
                  <div className="rounded border border-amber-500/40 bg-amber-500/10 p-2 text-[11px]">
                    <p className="font-semibold">Warnings &amp; Limitations:</p>
                    <ul className="list-disc pl-4">
                      {selectedEvaluation.warnings.map((w, idx) => (
                        <li key={idx}>{w}</li>
                      ))}
                    </ul>
                  </div>
                ) : null}

                {Array.isArray(selectedEvaluation.report.assessment_criteria) ? (
                  <div className="overflow-x-auto">
                    <table className="w-full text-left text-xs">
                      <thead className="border-b border-border text-muted-foreground">
                        <tr>
                          <th className="py-1.5 pr-3">Criterion</th>
                          <th className="py-1.5 pr-3">Status</th>
                          <th className="py-1.5 pr-3">Observed Evidence</th>
                          <th className="py-1.5">Documented Basis</th>
                        </tr>
                      </thead>
                      <tbody>
                        {(
                          selectedEvaluation.report.assessment_criteria as Array<{
                            criterion: string;
                            status: string;
                            observed: string;
                            basis: string;
                          }>
                        ).map((c) => (
                          <tr key={c.criterion} className="border-b border-border/40">
                            <td className="py-1.5 pr-3 font-mono">{c.criterion}</td>
                            <td className="py-1.5 pr-3 font-mono font-semibold">{c.status}</td>
                            <td className="py-1.5 pr-3 font-mono">{c.observed}</td>
                            <td className="py-1.5 text-muted-foreground">{c.basis}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                ) : null}
              </div>
            ) : null}

            {evaluations.length > 0 ? (
              <div className="space-y-2">
                <div className="flex items-center justify-between text-xs">
                  <span className="font-semibold">Persisted Strategy Evaluations</span>
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    disabled={busy || evalCompareIds.length < 2}
                    onClick={() => void handleCompareEvaluations()}
                  >
                    Compare Selected ({evalCompareIds.length})
                  </Button>
                </div>
                <div className="overflow-x-auto">
                  <table className="w-full text-left text-xs">
                    <thead className="border-b border-border text-muted-foreground">
                      <tr>
                        <th className="py-1.5 pr-2">Cmp</th>
                        <th className="py-1.5 pr-3">Strategy</th>
                        <th className="py-1.5 pr-3">Classification</th>
                        <th className="py-1.5 pr-3">Baseline Ret %</th>
                        <th className="py-1.5 pr-3">WF OOS Ret %</th>
                        <th className="py-1.5 pr-3">Hash</th>
                        <th className="py-1.5">View</th>
                      </tr>
                    </thead>
                    <tbody>
                      {evaluations.map((ev) => {
                        const checked = evalCompareIds.includes(ev.id);
                        const repObj = ev.report as Record<string, Record<string, Record<string, unknown>>>;
                        const btRet = repObj.baseline_backtest?.metrics?.total_return_pct ?? "—";
                        const wfRet = repObj.walk_forward?.summary?.oos_compounded_return_pct ?? "—";
                        return (
                          <tr key={ev.id} className="border-b border-border/40 font-mono">
                            <td className="py-1.5 pr-2">
                              <input
                                type="checkbox"
                                aria-label={`Compare evaluation ${ev.id}`}
                                checked={checked}
                                onChange={(e) => {
                                  if (e.target.checked) {
                                    setEvalCompareIds((prev) => [...prev, ev.id]);
                                  } else {
                                    setEvalCompareIds((prev) => prev.filter((x) => x !== ev.id));
                                  }
                                }}
                              />
                            </td>
                            <td className="py-1.5 pr-3">
                              {ev.strategy_id} v{ev.strategy_version}
                            </td>
                            <td className="py-1.5 pr-3">{ev.robustness_classification}</td>
                            <td className="py-1.5 pr-3">{String(btRet)}</td>
                            <td className="py-1.5 pr-3">{String(wfRet)}</td>
                            <td className="py-1.5 pr-3">{ev.reproducibility_hash_sha256.slice(0, 10)}</td>
                            <td className="py-1.5">
                              <Button
                                type="button"
                                size="sm"
                                variant="outline"
                                onClick={() => setSelectedEvaluation(ev)}
                              >
                                Inspect
                              </Button>
                            </td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                </div>
              </div>
            ) : null}

            {evalComparison ? (
              <div className="space-y-2 rounded-md border border-border p-3 text-xs">
                <p className="font-semibold">
                  Evaluation Comparison (Assumptions Matched: {String(evalComparison.assumptions_matched)})
                </p>
                <div className="overflow-x-auto">
                  <table className="w-full text-left text-xs">
                    <thead className="border-b border-border text-muted-foreground">
                      <tr>
                        <th className="py-1 pr-3">Strategy</th>
                        <th className="py-1 pr-3">Classification</th>
                        <th className="py-1 pr-3">Base Ret %</th>
                        <th className="py-1 pr-3">WF OOS %</th>
                        <th className="py-1 pr-3">Plateau</th>
                        <th className="py-1 pr-3">MC ES95 %</th>
                        <th className="py-1">Regime Dep</th>
                      </tr>
                    </thead>
                    <tbody>
                      {evalComparison.evaluations.map((row) => (
                        <tr key={row.evaluation_id} className="border-b border-border/40 font-mono">
                          <td className="py-1 pr-3">{row.strategy_id}</td>
                          <td className="py-1 pr-3">{row.robustness_classification}</td>
                          <td className="py-1 pr-3">{row.baseline_return_pct}</td>
                          <td className="py-1 pr-3">{row.wf_oos_return_pct}</td>
                          <td className="py-1 pr-3">{row.plateau_classification}</td>
                          <td className="py-1 pr-3">{row.mc_es95_return_pct}</td>
                          <td className="py-1">{String(row.single_regime_dependency)}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
            ) : null}
          </div>
        ) : null}

        {/* PORTFOLIO, COSTS & RANKING TAB */}
        {activeTab === "portfolio" ? (
          <div className="space-y-4">
            <div className="flex flex-wrap items-end gap-3">
              <label className="space-y-1 text-xs">
                <span className="text-muted-foreground">Long-Only Portfolio Method</span>
                <select
                  aria-label="Portfolio Method"
                  value={portMethod}
                  onChange={(e) =>
                    setPortMethod(
                      e.target.value as
                        | "EQUAL_WEIGHT"
                        | "INVERSE_VOLATILITY"
                        | "MIN_VARIANCE"
                        | "RISK_PARITY"
                        | "MAX_SHARPE",
                    )
                  }
                  className="rounded-md border border-border bg-background px-2 py-1.5 text-xs"
                >
                  <option value="EQUAL_WEIGHT">EQUAL_WEIGHT</option>
                  <option value="INVERSE_VOLATILITY">INVERSE_VOLATILITY</option>
                  <option value="MIN_VARIANCE">MIN_VARIANCE</option>
                  <option value="RISK_PARITY">RISK_PARITY</option>
                  <option value="MAX_SHARPE">MAX_SHARPE</option>
                </select>
              </label>
              <Button type="button" size="sm" disabled={busy} onClick={() => void handleRunPortfolio()}>
                <PieChart className="mr-1.5 h-3.5 w-3.5" /> Analyze Portfolio (1x Long-Only)
              </Button>
              <Button type="button" size="sm" variant="outline" disabled={busy} onClick={() => void handleRunExecSensitivity()}>
                Execution Cost Grid
              </Button>
              <Button type="button" size="sm" variant="outline" disabled={busy} onClick={() => void handleRunMultiComparison()}>
                <Layers className="mr-1.5 h-3.5 w-3.5" /> Multi-Criteria Ranking
              </Button>
            </div>

            {portResult ? (
              <div className="space-y-3 rounded-md border border-border p-3 text-xs">
                <p className="font-semibold">
                  Portfolio Allocation ({portResult.optimization_method}) | Estimation:{" "}
                  {portResult.estimation_start.slice(0, 10)}→{portResult.estimation_end.slice(0, 10)} |
                  OOS: {portResult.oos_start.slice(0, 10)}→{portResult.oos_end.slice(0, 10)}
                </p>
                <CorrelationHeatmap matrix={portResult.correlation_matrix} />
                <div className="grid gap-2 sm:grid-cols-2">
                  <pre className="overflow-x-auto rounded border border-border bg-muted/20 p-2 font-mono text-[11px]">
                    {JSON.stringify({ weights: portResult.weights, risk_contrib: portResult.risk_contributions }, null, 2)}
                  </pre>
                  <pre className="overflow-x-auto rounded border border-border bg-muted/20 p-2 font-mono text-[11px]">
                    {JSON.stringify(portResult.oos_metrics, null, 2)}
                  </pre>
                </div>
              </div>
            ) : null}

            {execResult ? (
              <div className="rounded-md border border-border p-3 text-xs">
                <p className="font-semibold">
                  Execution Cost Sensitivity ({String(execResult.summary?.scenarios_count ?? 0)} scenarios)
                </p>
                <pre className="mt-1 max-h-56 overflow-auto font-mono text-[11px] text-muted-foreground">
                  {JSON.stringify(execResult.summary, null, 2)}
                </pre>
              </div>
            ) : null}

            {multiCompResult ? (
              <div className="rounded-md border border-border p-3 text-xs">
                <p className="font-semibold">
                  Multi-Criteria Strategy Ranking (Matched Assumptions:{" "}
                  {String(multiCompResult.assumptions_matched)})
                </p>
                <div className="mt-2 overflow-x-auto">
                  <table className="w-full text-left text-xs">
                    <thead className="border-b border-border text-muted-foreground">
                      <tr>
                        <th className="py-1 pr-3">Rank</th>
                        <th className="py-1 pr-3">Strategy</th>
                        <th className="py-1 pr-3">Composite Score</th>
                        <th className="py-1">Run ID</th>
                      </tr>
                    </thead>
                    <tbody>
                      {multiCompResult.ranking.map((r) => (
                        <tr key={r.backtest_run_id} className="border-b border-border/40 font-mono">
                          <td className="py-1 pr-3">#{r.rank}</td>
                          <td className="py-1 pr-3">{r.strategy_id}</td>
                          <td className="py-1 pr-3">{r.composite_score}</td>
                          <td className="py-1">{r.backtest_run_id.slice(0, 8)}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
            ) : null}
          </div>
        ) : null}

        {/* PERSISTED EXPERIMENTS ARCHIVE TAB */}
        {activeTab === "experiments" ? (
          <div className="space-y-3">
            <div className="flex items-center justify-between">
              <p className="text-xs text-muted-foreground">
                Reproducible Phase 5 quantitative research jobs stored in PostgreSQL.
              </p>
              <div className="flex gap-2">
                <Button type="button" size="sm" variant="outline" disabled={busy} onClick={() => void refreshExperiments()}>
                  Refresh
                </Button>
                <Button type="button" size="sm" variant="outline" disabled={busy} onClick={() => void handleRecoverExperiments()}>
                  <RefreshCw className="mr-1.5 h-3.5 w-3.5" /> Recover Interrupted Runs
                </Button>
              </div>
            </div>
            {experiments.length === 0 ? (
              <p className="text-xs text-muted-foreground">
                No Phase 5 research experiments persisted yet.
              </p>
            ) : (
              <div className="overflow-x-auto">
                <table className="w-full text-left text-xs">
                  <thead className="border-b border-border text-muted-foreground">
                    <tr>
                      <th className="py-1.5 pr-3">Type</th>
                      <th className="py-1.5 pr-3">Name</th>
                      <th className="py-1.5 pr-3">Strategy</th>
                      <th className="py-1.5 pr-3">Status</th>
                      <th className="py-1.5 pr-3">Progress</th>
                      <th className="py-1.5 pr-3">Detail</th>
                      <th className="py-1.5">Action</th>
                    </tr>
                  </thead>
                  <tbody>
                    {experiments.map((exp) => {
                      const canCancel = exp.status === "PENDING" || exp.status === "RUNNING";
                      return (
                        <tr key={exp.id} className="border-b border-border/40 font-mono">
                          <td className="py-1.5 pr-3">{exp.experiment_type}</td>
                          <td className="py-1.5 pr-3">{exp.name}</td>
                          <td className="py-1.5 pr-3">{exp.strategy_id ?? "Multi"}</td>
                          <td className="py-1.5 pr-3">{formatJobStatus(exp.status)}</td>
                          <td className="py-1.5 pr-3">
                            {exp.progress_completed}/{exp.progress_total}
                          </td>
                          <td className="py-1.5 pr-3 text-muted-foreground">
                            {exp.error_message ? exp.error_message.slice(0, 60) : "—"}
                          </td>
                          <td className="py-1.5">
                            {canCancel ? (
                              <Button
                                type="button"
                                size="sm"
                                variant="outline"
                                className="border-rose-500/40 text-rose-600 hover:bg-rose-500/10"
                                disabled={busy}
                                onClick={() => void handleCancelExperiment(exp.id)}
                              >
                                Cancel
                              </Button>
                            ) : (
                              "—"
                            )}
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            )}
          </div>
        ) : null}
      </CardContent>
    </Card>
  );
}
