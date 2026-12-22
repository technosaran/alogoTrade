import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ResearchWorkspace } from "@/components/research-workspace";

describe("ResearchWorkspace", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it("renders honest empty states without fake backtest results", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = typeof input === "string" ? input : input.toString();
      const body = (data: unknown) =>
        new Response(
          JSON.stringify({
            success: true,
            data,
            error: null,
            meta: { request_id: "t1", timestamp: "2026-12-21T00:00:00Z", version: "0.1.0" },
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      if (url.includes("/research/strategies")) return body([]);
      return body([]);
    });

    render(<ResearchWorkspace />);

    await waitFor(() => {
      expect(screen.getByText("No historical datasets imported yet.")).toBeInTheDocument();
      expect(
        screen.getByText("No backtest runs executed yet. Configure and run a strategy above."),
      ).toBeInTheDocument();
      expect(
        screen.getByText("No closed trades recorded for the selected backtest run."),
      ).toBeInTheDocument();
    });
  });

  it("renders datasets, strategies, metrics (including Unavailable nulls), and charts", async () => {
    const sampleRun = {
      id: "11111111-1111-1111-1111-111111111111",
      reproduced_from_run_id: null,
      dataset_id: "22222222-2222-2222-2222-222222222222",
      dataset_version: 1,
      dataset_checksum_sha256: "abcdef1234567890",
      instrument_id: "33333333-3333-3333-3333-333333333333",
      timeframe: "1d",
      strategy_id: "sma_crossover",
      strategy_version: "1.0.0",
      strategy_params: { fast_period: 2, slow_period: 4, allocation_pct: "0.95" },
      initial_capital: "100000",
      final_equity: "105250.5",
      fee_schedule_code: "US_GLOBAL_EQ_EST_2026",
      slippage_bps: "5",
      volume_impact_bps: "0",
      max_participation_rate: "0.10",
      execution_dataset_id: null,
      session_minutes_per_day: 390,
      corporate_actions: null,
      gap_policy: "REJECT_INCOMPLETE",
      execution_model: "deterministic-ohlc-v2.0",
      risk_free_rate: "0",
      finished_with_open_position: true,
      open_position: {
        has_open_position: true,
        side: "LONG",
        quantity: "10",
        average_entry_price: "100",
        cost_basis: "1000",
        final_mark_price: "110",
        market_value: "1100",
        unrealized_gross_pnl: "100",
        unrealized_net_pnl: "95",
        unrealized_return_pct: "9.45",
        entry_fees_and_taxes: "5",
        entry_slippage_cost: "0",
        entry_bar_index: 5,
        entry_timestamp: "2026-01-08T21:00:00Z",
        holding_bars: 3,
        exposure_pct_of_equity: "1.05",
      },
      risk_config: {},
      assumptions: {
        signal_timing: "Close of bar[t].",
        execution_timing: "Earliest on bar[t+1].",
        market_order_fill_price: "bar[t+1].open + adverse slippage.",
      },
      metrics: {
        initial_capital: "100000",
        final_equity: "105250.5",
        gross_total_return_pct: "5.26",
        net_total_return_pct: "5.25",
        total_return_pct: "5.25",
        annualized_return_pct: "42.1",
        cagr_pct: null,
        annualized_volatility_pct: "12.4",
        sharpe_ratio: "1.45",
        sortino_ratio: null,
        calmar_ratio: null,
        realized_net_pnl: "5155.5",
        unrealized_net_pnl: "95",
        reconciliation_diff: "0",
        max_drawdown_pct: "2.1",
        max_drawdown_amount: "2200",
        max_drawdown_duration_bars: 3,
        max_drawdown_duration_hours: "72",
        win_rate_pct: "100",
        loss_rate_pct: "0",
        profit_factor: null,
        average_win: "5250.5",
        average_loss: null,
        expectancy: "5250.5",
        number_of_trades: 1,
        winning_trades: 1,
        losing_trades: 0,
        breakeven_trades: 0,
        average_holding_bars: "4",
        average_holding_hours: "96",
        exposure_pct: "50",
        total_transaction_costs: "12",
        total_slippage_cost: "5",
        max_position_exposure_pct: "95",
        max_consecutive_losses: 0,
        risk_reward_ratio: null,
        worst_daily_realized_pnl: "0",
        risk_rejections_count: 0,
        ambiguous_ohlc_count: 0,
        partial_fills_count: 0,
        insufficient_data_notes: ["Profit factor undefined (zero losing trades)."],
      },
      engine_version: "backtest-engine-2.0.0",
      start_timestamp: "2026-01-02T21:00:00Z",
      end_timestamp: "2026-01-12T21:00:00Z",
      status: "SUCCEEDED",
      created_at: "2026-12-21T00:00:00Z",
      completed_at: "2026-12-21T00:00:00Z",
    };

    const secondRun = {
      ...sampleRun,
      id: "44444444-4444-4444-4444-444444444444",
      strategy_id: "ema_crossover",
    };

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = typeof input === "string" ? input : input.toString();
      const jsonOk = (data: unknown) =>
        new Response(
          JSON.stringify({
            success: true,
            data,
            error: null,
            meta: { request_id: "t2", timestamp: "2026-12-21T00:00:00Z", version: "0.1.0" },
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );

      if (url.includes("/api/v1/instruments")) {
        return jsonOk([
          {
            id: "33333333-3333-3333-3333-333333333333",
            symbol: "AAPL",
            exchange: "NASDAQ",
            region: "GLOBAL",
            asset_class: "EQUITY",
            currency: "USD",
            tick_size: "0.01",
            lot_size: "1",
            calendar_code: "NASDAQ_CASH",
            is_active: true,
          },
        ]);
      }
      if (url.includes("/research/datasets/") && url.includes("/report")) {
        return jsonOk({
          dataset: {
            id: "22222222-2222-2222-2222-222222222222",
            instrument_id: "33333333-3333-3333-3333-333333333333",
            exchange: "NASDAQ",
            symbol: "AAPL",
            timeframe: "1d",
            version: 1,
            dataset_tag: "NASDAQ:AAPL:1d:v1",
            source: "local_csv",
            license_note: "CSV",
            is_adjusted: false,
            status: "VALID",
            record_count: 10,
            accepted_count: 10,
            rejected_count: 0,
            missing_bars_count: 0,
            start_timestamp: "2026-01-02T21:00:00Z",
            end_timestamp: "2026-01-12T21:00:00Z",
            checksum_sha256: "abcdef1234567890",
            imported_at: "2026-12-21T00:00:00Z",
          },
          validation_report: {},
          bars_preview: [],
        });
      }
      if (url.includes("/research/datasets")) {
        return jsonOk([
          {
            id: "22222222-2222-2222-2222-222222222222",
            instrument_id: "33333333-3333-3333-3333-333333333333",
            exchange: "NASDAQ",
            symbol: "AAPL",
            timeframe: "1d",
            version: 1,
            dataset_tag: "NASDAQ:AAPL:1d:v1",
            source: "local_csv",
            license_note: "CSV",
            is_adjusted: false,
            status: "VALID",
            record_count: 10,
            accepted_count: 10,
            rejected_count: 0,
            missing_bars_count: 0,
            start_timestamp: "2026-01-02T21:00:00Z",
            end_timestamp: "2026-01-12T21:00:00Z",
            checksum_sha256: "abcdef1234567890",
            imported_at: "2026-12-21T00:00:00Z",
          },
        ]);
      }
      if (url.includes("/research/strategies")) {
        return jsonOk([
          {
            strategy_id: "sma_crossover",
            name: "SMA Crossover",
            description: "Dual SMA trend strategy",
            version: "1.0.0",
            supported_asset_classes: ["EQUITY"],
            supported_regions: ["GLOBAL"],
            supported_timeframes: ["1d"],
            parameters: [
              {
                name: "fast_period",
                param_type: "int",
                default: 10,
                description: "Fast period",
                min_value: "2",
                max_value: "200",
                choices: [],
              },
            ],
            entry_conditions: "fast > slow",
            exit_conditions: "fast < slow",
            position_sizing: "1x",
            risk_constraints: "long-only",
            disclaimer: "Research only",
          },
        ]);
      }
      if (url.includes("/fee-schedules")) {
        return jsonOk([
          {
            schedule_code: "US_GLOBAL_EQ_EST_2026",
            name: "US Equities",
            region: "GLOBAL",
            exchange: "GLOBAL",
            segment: "CASH",
            currency: "USD",
            is_estimate: true,
          },
        ]);
      }
      if (url.includes("/research/backtests/compare")) {
        return new Response(
          JSON.stringify({
            success: false,
            data: null,
            error: {
              code: "DOMAIN_VALIDATION_ERROR",
              message: "Strategy comparison rejected: historical start/end periods must match.",
            },
            meta: { request_id: "t2", timestamp: "2026-12-21T00:00:00Z", version: "0.1.0" },
          }),
          { status: 400, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/trades")) {
        return jsonOk([
          {
            id: 1,
            entry_bar_index: 3,
            exit_bar_index: 7,
            entry_timestamp: "2026-01-06T21:00:00Z",
            exit_timestamp: "2026-01-12T21:00:00Z",
            side: "LONG",
            quantity: "50",
            entry_price: "100",
            exit_price: "205.25",
            gross_pnl: "5262.5",
            fees_and_taxes: "12",
            slippage_cost: "5",
            net_pnl: "5250.5",
            return_pct: "5.25",
            holding_bars: 4,
            holding_seconds: 518400,
            entry_reason: "SMA cross up",
            exit_reason: "SMA cross down",
          },
        ]);
      }
      if (url.includes("/equity-curve")) {
        return jsonOk([
          {
            bar_index: 0,
            bar_timestamp: "2026-01-02T21:00:00Z",
            position_quantity: "0",
            cash_balance: "100000",
            market_value: "0",
            equity: "100000",
            drawdown_amount: "0",
            drawdown_pct: "0",
            daily_realized_pnl: "0",
          },
          {
            bar_index: 1,
            bar_timestamp: "2026-01-12T21:00:00Z",
            position_quantity: "0",
            cash_balance: "105250.5",
            market_value: "0",
            equity: "105250.5",
            drawdown_amount: "0",
            drawdown_pct: "0",
            daily_realized_pnl: "5250.5",
          },
        ]);
      }
      if (url.includes("/api/v1/calendars")) {
        return jsonOk([
          {
            code: "NASDAQ_CASH",
            exchange: "NASDAQ",
            timezone: "America/New_York",
            session_open_local: "09:30:00",
            session_close_local: "16:00:00",
            version: "2026.1",
            coverage_start_date: "2026-01-01",
            coverage_end_date: "2026-12-31",
            verification_status: "SAMPLE_DEFAULT",
            source_name: "Bundled Phase 1 Sample Calendar",
            source_url: null,
            document_reference: null,
            source_document_checksum: null,
            verification_method: "BUNDLED_SAMPLE",
            verified_at: null,
            verification_expires_at: null,
            imported_at: "2026-12-21T00:00:00Z",
            imported_by: "system",
            verified_by: null,
            status_change_reason: "Sample default",
            updated_at: "2026-12-21T00:00:00Z",
          },
          {
            code: "NSE_CASH",
            exchange: "NSE",
            timezone: "Asia/Kolkata",
            session_open_local: "09:15:00",
            session_close_local: "15:30:00",
            version: "2027.1",
            coverage_start_date: "2027-01-01",
            coverage_end_date: "2027-12-31",
            verification_status: "USER_ATTESTED",
            source_name: "Manual NSE Circular 2027",
            source_url: "https://example.org/nse-2027",
            document_reference: "NSE-CIRC-2027",
            source_document_checksum: null,
            verification_method: "MANUAL_IMPORT",
            verified_at: null,
            verification_expires_at: null,
            imported_at: "2026-12-22T00:00:00Z",
            imported_by: "operator",
            verified_by: null,
            status_change_reason: "Manual import",
            updated_at: "2026-12-22T00:00:00Z",
          },
          {
            code: "NYSE_CASH",
            exchange: "NYSE",
            timezone: "America/New_York",
            session_open_local: "09:30:00",
            session_close_local: "16:00:00",
            version: "2027.1",
            coverage_start_date: "2027-01-01",
            coverage_end_date: "2027-12-31",
            verification_status: "VERIFIED",
            source_name: "Official NYSE Calendar Notice 2027",
            source_url: "https://example.org/nyse-2027",
            document_reference: "NYSE-2027-CAL",
            source_document_checksum: "a".repeat(64),
            verification_method: "OFFICIAL_DOCUMENT_CHECKSUM",
            verified_at: "2026-12-22T01:00:00Z",
            verification_expires_at: null,
            imported_at: "2026-12-22T00:30:00Z",
            imported_by: "operator",
            verified_by: "verifier",
            status_change_reason: "Checksum matched",
            updated_at: "2026-12-22T01:00:00Z",
          },
        ]);
      }
      if (url.includes("/research/backtests")) {
        return jsonOk([sampleRun, secondRun]);
      }
      return jsonOk([]);
    });

    render(<ResearchWorkspace />);

    await waitFor(() => {
      expect(screen.getByText(/Validation Report: NASDAQ:AAPL:1d:v1/)).toBeInTheDocument();
      expect(screen.getByText(/SMA Crossover \(sma_crossover\)/)).toBeInTheDocument();
      expect(screen.getByLabelText("Equity Curve (sma_crossover)")).toBeInTheDocument();
      expect(screen.getByLabelText("Drawdown Chart")).toBeInTheDocument();
      expect(
        screen.getByText(/Ending Open Position \(Mark-to-Market, Excluded from Closed Trades\)/),
      ).toBeInTheDocument();
      expect(screen.getAllByText("Unavailable").length).toBeGreaterThanOrEqual(2);
      expect(screen.getAllByText("5250.5").length).toBeGreaterThanOrEqual(3);
      expect(screen.getByText("SAMPLE_DEFAULT")).toBeInTheDocument();
      expect(screen.getByText("USER_ATTESTED (Manual)")).toBeInTheDocument();
      expect(screen.getByText("VERIFIED")).toBeInTheDocument();
      expect(screen.getByText(/bundled sample default only/i)).toBeInTheDocument();
      expect(screen.getByText(/manual user-attested schedule requires/i)).toBeInTheDocument();
      expect(screen.queryByRole("option", { name: /VERIFIED/i })).not.toBeInTheDocument();
    });

    // Verify rejected comparison error displays cleanly
    fireEvent.click(screen.getByLabelText(`Select run ${sampleRun.id} for comparison`));
    fireEvent.click(screen.getByLabelText(`Select run ${secondRun.id} for comparison`));
    fireEvent.click(screen.getByRole("button", { name: /Compare Selected Runs/i }));

    await waitFor(() => {
      expect(
        screen.getByText("Strategy comparison rejected: historical start/end periods must match."),
      ).toBeInTheDocument();
    });
  });
});
