import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ResearchWorkspace } from "@/components/research-workspace";

describe("Phase 5 Quant Lab in ResearchWorkspace", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it("renders Phase 5 quant tabs, executes walk-forward, and persists experiments", async () => {
    const sampleDataset = {
      id: "22222222-2222-2222-2222-222222222222",
      instrument_id: "33333333-3333-3333-3333-333333333333",
      exchange: "NSE",
      symbol: "INFY",
      timeframe: "1d",
      version: 1,
      dataset_tag: "NSE:INFY:1d:v1",
      source: "synthetic_ui_fixture",
      license_note: "Synthetic UI test fixture.",
      is_adjusted: false,
      status: "VALID",
      record_count: 90,
      accepted_count: 90,
      rejected_count: 0,
      missing_bars_count: 0,
      start_timestamp: "2026-01-02T09:15:00Z",
      end_timestamp: "2026-05-15T09:15:00Z",
      source_timezone: "Asia/Kolkata",
      normalized_timezone: "UTC",
      checksum_sha256: "abc123",
      imported_at: "2026-12-24T00:00:00Z",
    };

    const jsonOk = (data: unknown) =>
      new Response(
        JSON.stringify({
          success: true,
          data,
          error: null,
          meta: { request_id: "p5-ui", timestamp: "2026-12-24T00:00:00Z", version: "0.1.0" },
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );

    const createdExperiments: unknown[] = [];
    const createdEvaluations: unknown[] = [];
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input.toString();
      const method = (init?.method ?? "GET").toUpperCase();
      if (url.includes("/report")) {
        return jsonOk({
          dataset: sampleDataset,
          validation_report: { gap_count: 0, sample_rejected_rows: [] },
        });
      }
      if (url.includes("/research/experiments")) {
        return jsonOk(createdExperiments);
      }
      if (url.includes("/research/datasets") && !url.includes("/report")) {
        return jsonOk([sampleDataset]);
      }
      if (url.includes("/research/strategies")) {
        return jsonOk([
          {
            strategy_id: "sma_crossover",
            name: "SMA Crossover",
            description: "Trend following SMA",
            version: "1.0.0",
            supported_asset_classes: ["EQUITY"],
            supported_regions: ["INDIA", "GLOBAL"],
            supported_timeframes: ["1d"],
            parameters: [
              { name: "fast_period", param_type: "int", default: 2, min_value: 2, max_value: 50 },
              { name: "slow_period", param_type: "int", default: 5, min_value: 3, max_value: 200 },
            ],
          },
        ]);
      }
      if (url.includes("/research/walk-forward")) {
        const wfExp = {
          id: "44444444-4444-4444-4444-444444444444",
          experiment_type: "WALK_FORWARD",
          name: "WF-sma_crossover-ROLLING",
          status: "COMPLETED",
          strategy_id: "sma_crossover",
          strategy_version: "1.0.0",
          dataset_id: sampleDataset.id,
          dataset_version: 1,
          dataset_checksum_sha256: "abc123",
          timeframe: "1d",
          random_seed: null,
          config: {},
          assumptions: {},
          summary: {
            windows_count: 2,
            oos_compounded_return_pct: "4.25",
            parameter_stability_ratio: "1.00",
            selection_used_oos: false,
          },
          warnings: [],
          error_message: null,
          cancel_requested: false,
          progress_completed: 2,
          progress_total: 2,
          started_at: "2026-12-24T00:00:00Z",
          completed_at: "2026-12-24T00:00:01Z",
          created_at: "2026-12-24T00:00:00Z",
        };
        createdExperiments.push(wfExp);
        return jsonOk({
          experiment: wfExp,
          windows: [
            {
              window_index: 0,
              window_mode: "ROLLING",
              train_start: "2026-01-02T00:00:00Z",
              train_end: "2026-02-10T00:00:00Z",
              val_start: "2026-02-12T00:00:00Z",
              val_end: "2026-03-01T00:00:00Z",
              oos_start: "2026-03-03T00:00:00Z",
              oos_end: "2026-03-25T00:00:00Z",
              purge_bars: 2,
              embargo_bars: 1,
              warmup_bars: 5,
              selected_params: { fast_period: 2, slow_period: 5 },
              selection_objective: "BALANCED_SCORE",
              train_metrics: { total_return_pct: "3.10" },
              val_metrics: { total_return_pct: "2.40" },
              oos_metrics: { total_return_pct: "2.10" },
              oos_initial_equity: "100000.00",
              oos_final_equity: "102100.00",
              oos_net_return_pct: "2.10",
              oos_trades_count: 3,
              insufficient_data: false,
              status: "COMPLETED",
            },
          ],
        });
      }
      if (url.includes("/research/regime-analysis")) {
        return jsonOk({
          experiment: {
            id: "55555555-5555-5555-5555-555555555555",
            experiment_type: "MARKET_REGIME",
            name: "REGIME-RUN",
            status: "COMPLETED",
            strategy_id: "sma_crossover",
            strategy_version: "1.0.0",
            dataset_id: sampleDataset.id,
            dataset_version: 1,
            dataset_checksum_sha256: "abc123",
            timeframe: "1d",
            random_seed: null,
            config: {},
            assumptions: {},
            summary: {},
            warnings: [],
            error_message: null,
            cancel_requested: false,
            progress_completed: 90,
            progress_total: 90,
            started_at: "2026-12-25T00:00:00Z",
            completed_at: "2026-12-25T00:00:01Z",
            created_at: "2026-12-25T00:00:00Z",
          },
          robustness_id: "66666666-6666-6666-6666-666666666666",
          analysis_type: "MARKET_REGIME",
          sample_size: 90,
          sufficient_sample: true,
          assumptions: {},
          results: {
            timestamp_safe_causal: true,
            single_regime_dependency_warning: false,
            dominant_profit_regime: null,
            trend_regimes: {
              TRENDING: {
                regime: "TRENDING",
                bars_count: 50,
                time_share_pct: "55.56",
                cumulative_return_pct: "6.40",
                sharpe_ratio: "1.45",
                max_drawdown_pct: "3.10",
                trades_count: 5,
                win_rate_pct: "60.00",
                sufficient_sample: true,
              },
            },
            volatility_regimes: {
              LOW_VOLATILITY: {
                regime: "LOW_VOLATILITY",
                bars_count: 45,
                time_share_pct: "50.00",
                cumulative_return_pct: "4.10",
                sharpe_ratio: "1.10",
                max_drawdown_pct: "2.20",
                trades_count: 4,
                win_rate_pct: "75.00",
                sufficient_sample: true,
              },
            },
          },
        });
      }
      if (url.endsWith("/research/evaluations") && method === "GET") {
        return jsonOk(createdEvaluations);
      }
      if (url.endsWith("/research/evaluations") && method === "POST") {
        const evPayload = {
          experiment: {
            id: "77777777-7777-7777-7777-777777777777",
            experiment_type: "STRATEGY_EVALUATION",
            name: "EVAL-sma_crossover",
            status: "COMPLETED",
            strategy_id: "sma_crossover",
            strategy_version: "1.0.0",
            dataset_id: sampleDataset.id,
            dataset_version: 1,
            dataset_checksum_sha256: "abc123",
            timeframe: "1d",
            random_seed: 42,
            config: {},
            assumptions: {},
            summary: {},
            warnings: [],
            error_message: null,
            cancel_requested: false,
            progress_completed: 7,
            progress_total: 7,
            started_at: "2026-12-25T00:00:00Z",
            completed_at: "2026-12-25T00:00:02Z",
            created_at: "2026-12-25T00:00:00Z",
          },
          evaluation: {
            id: "88888888-8888-8888-8888-888888888888",
            experiment_id: "77777777-7777-7777-7777-777777777777",
            baseline_backtest_run_id: "99999999-9999-9999-9999-999999999999",
            walk_forward_experiment_id: null,
            monte_carlo_experiment_id: null,
            bootstrap_experiment_id: null,
            sensitivity_experiment_id: null,
            overfitting_experiment_id: null,
            regime_experiment_id: null,
            execution_experiment_id: null,
            strategy_id: "sma_crossover",
            strategy_version: "1.0.0",
            dataset_id: sampleDataset.id,
            dataset_version: 1,
            dataset_checksum_sha256: "abc123",
            timeframe: "1d",
            random_seed: 42,
            start_timestamp: "2026-01-02T09:15:00Z",
            end_timestamp: "2026-05-15T09:15:00Z",
            robustness_classification: "MODERATE_CAUTION",
            reproducibility_hash_sha256: "deadbeef1234567890",
            report: {
              assessment_criteria: [
                {
                  criterion: "sample_sufficiency",
                  status: "WARNING",
                  observed: "trades=12, bars=90",
                  basis: "Minimum 30 closed trades recommended.",
                },
              ],
            },
            assumptions: {},
            warnings: ["Low closed trade count (12 < 30)."],
            created_at: "2026-12-25T00:00:02Z",
          },
        };
        createdEvaluations.push(evPayload.evaluation);
        return jsonOk(evPayload);
      }
      return jsonOk([]);
    });

    render(<ResearchWorkspace />);

    await waitFor(() => {
      expect(
        screen.getByText(/11\. Phase 5 Quantitative Research & Optimization Lab/),
      ).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole("button", { name: /Run Walk-Forward Validation/i }));

    await waitFor(() => {
      expect(
        screen.getByText("Walk-forward validation completed with isolated OOS windows."),
      ).toBeInTheDocument();
      expect(
        screen.getByLabelText("Walk-Forward Validation vs Out-of-Sample Returns"),
      ).toBeInTheDocument();
      expect(screen.getByText(/4\.25%/)).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole("button", { name: /Market Regimes/i }));
    fireEvent.click(screen.getByRole("button", { name: /Run Market Regime Analysis/i }));
    await waitFor(() => {
      expect(screen.getByText("TRENDING")).toBeInTheDocument();
      expect(screen.getByText("LOW_VOLATILITY")).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole("button", { name: /Strategy Evaluation \(0\)/i }));
    fireEvent.click(screen.getByRole("button", { name: /Run Full Strategy Evaluation/i }));
    await waitFor(() => {
      expect(screen.getByText("sample_sufficiency")).toBeInTheDocument();
      expect(screen.getByText(/Unified evaluation completed: MODERATE_CAUTION/)).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole("button", { name: /Experiments \(1\)/i }));
    await waitFor(() => {
      expect(screen.getByText(/Recover Interrupted Runs/i)).toBeInTheDocument();
      expect(screen.getByText("Completed")).toBeInTheDocument();
    });

    expect(screen.getByLabelText("Job Execution Mode")).toBeInTheDocument();
  });
});
