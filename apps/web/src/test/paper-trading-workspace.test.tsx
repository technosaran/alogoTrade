import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { PaperTradingWorkspace } from "@/components/paper-trading-workspace";

describe("PaperTradingWorkspace", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("renders honest empty and offline states when backend reports 503", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(
      async () =>
        new Response(
          JSON.stringify({
            success: false,
            data: null,
            error: {
              code: "DEPENDENCY_UNAVAILABLE",
              message: "PostgreSQL database is unconfigured or unavailable.",
            },
            meta: { request_id: "r1", timestamp: "2026-12-22T10:00:00Z", version: "0.1.0" },
          }),
          { status: 503, headers: { "Content-Type": "application/json" } },
        ),
    );

    render(<PaperTradingWorkspace />);

    await waitFor(() => {
      expect(
        screen.getByText("PostgreSQL database is unconfigured or unavailable."),
      ).toBeInTheDocument();
      expect(screen.getByText("No Paper Trading Account Found")).toBeInTheDocument();
      expect(screen.getByText("No paper orders recorded for this account yet.")).toBeInTheDocument();
      expect(screen.getByText("No reconciliation runs executed yet.")).toBeInTheDocument();
    });
  });

  it("renders live backend paper account, session, order, and reconciliation data", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      const wrap = (data: unknown) =>
        new Response(
          JSON.stringify({
            success: true,
            data,
            error: null,
            meta: { request_id: "r1", timestamp: "2026-12-22T10:00:00Z", version: "0.1.0" },
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );

      if (url.includes("/api/v1/market-data/quality")) {
        return wrap({
          instrument_id: "bbbb2222-2222-2222-2222-222222222222",
          symbol: "INFY",
          exchange: "NSE",
          timeframe: "1d",
          calendar_code: "NSE_CASH",
          calendar_verification_status: "SAMPLE_DEFAULT",
          bar_count: 5,
          earliest_timestamp: "2026-12-18T10:00:00Z",
          latest_timestamp: "2026-12-22T10:00:00Z",
          sources: ["stooq_eod"],
          license_notes: ["Stooq free historical EOD CSV feed."],
          has_delayed_data: true,
          max_delay_minutes: 1440,
          is_adjusted_any: false,
          missing_interval_count: 0,
          execution_ready: false,
          execution_status: "EOD_DISALLOWED",
          execution_detail: "EOD (1d) bars are disallowed for intraday paper fills.",
          warnings: ["Feed contains delayed market bars (max delay=1440m)."],
        });
      }
      if (url.includes("/api/v1/paper-trading/accounts/") && url.includes("/operations-report")) {
        return wrap({
          account_id: "aaaa1111-1111-1111-1111-111111111111",
          account_name: "Paper Primary INR",
          base_currency: "INR",
          reporting_timezone: "Asia/Kolkata",
          as_of_utc: "2026-12-22T10:00:00Z",
          cash_balance: "95000.00",
          reserved_cash: "5000.00",
          available_cash: "90000.00",
          realized_pnl: "250.00",
          unrealized_pnl: "100.00",
          equity_value: "100350.00",
          max_drawdown_amount: "500.00",
          max_drawdown_pct: "0.50",
          current_drawdown_pct: "0.00",
          risk_status: {
            policy_name: "default-phase1-paper",
            trading_date: "2026-12-22",
            reporting_timezone: "Asia/Kolkata",
            today_realized_pnl: "250.00",
            daily_loss_used: "0.00",
            daily_loss_limit: "10000.00",
            daily_loss_remaining: "10000.00",
            daily_loss_breached: false,
            gross_exposure_amount: "5350.00",
            gross_exposure_pct: "5.33",
            max_position_concentration_pct: "5.33",
            max_position_pct_limit: "25.00",
            max_order_notional_limit: "100000.00",
            open_orders_count: 1,
            max_open_orders_limit: 20,
            kill_switch_enabled: false,
            enforce_market_hours: false,
            allow_short_selling: false,
            unvalued_positions_count: 0,
          },
          execution_quality: {
            total_orders: 2,
            filled_orders: 1,
            partially_filled_orders: 0,
            rejected_orders: 1,
            cancelled_orders: 0,
            expired_orders: 0,
            open_orders: 0,
            total_fills: 1,
            partial_fill_events: 0,
            fill_rate_pct: "100.00",
            partial_fill_rate_pct: "0.00",
            total_traded_notional: "5000.00",
            avg_realized_slippage_bps: "5.00",
            max_slippage_bps: "5.00",
            total_slippage_cost: "2.50",
            total_commission: "1.00",
            total_tax_cost: "5.00",
            total_exchange_fee: "0.20",
            total_other_charges: "0.00",
            total_fees: "6.20",
            fees_are_estimate: true,
          },
          equity_curve: [
            {
              timestamp: "2026-12-21T10:00:00Z",
              cash_balance: "100000.00",
              market_value: "0.00",
              equity: "100000.00",
              peak_equity: "100000.00",
              drawdown_amount: "0.00",
              drawdown_pct: "0.00",
            },
            {
              timestamp: "2026-12-22T10:00:00Z",
              cash_balance: "95000.00",
              market_value: "5350.00",
              equity: "100350.00",
              peak_equity: "100350.00",
              drawdown_amount: "0.00",
              drawdown_pct: "0.00",
            },
          ],
          daily_summaries: [
            {
              trading_date: "2026-12-22",
              timezone: "Asia/Kolkata",
              orders_submitted: 2,
              orders_filled: 1,
              orders_rejected: 1,
              orders_cancelled: 0,
              orders_expired: 0,
              fills_count: 1,
              traded_notional: "5000.00",
              realized_pnl: "250.00",
              total_fees: "6.20",
              total_slippage_cost: "2.50",
              net_cash_flow: "-5000.00",
              ending_cash: "95000.00",
              ending_equity: "100350.00",
              drawdown_pct: "0.00",
            },
          ],
          strategy_performance: [
            {
              strategy_id: "sma_crossover",
              sessions_count: 1,
              running_sessions_count: 1,
              bars_processed: 5,
              orders_submitted: 2,
              orders_filled: 1,
              orders_rejected: 1,
              orders_cancelled: 0,
              orders_expired: 0,
              fills_count: 1,
              traded_notional: "5000.00",
              realized_pnl: "250.00",
              total_fees: "6.20",
              total_slippage_cost: "2.50",
              winning_sell_fills: 1,
              losing_sell_fills: 0,
            },
          ],
          risk_breaches: [
            {
              evaluation_id: "ffff6666-6666-6666-6666-666666666666",
              order_id: "dddd4444-4444-4444-4444-444444444444",
              client_order_id: "CLI-BREACH-1",
              strategy_id: "sma_crossover",
              symbol: "NSE:INFY",
              side: "BUY",
              quantity: "500",
              breached_rules: ["max_order_notional"],
              reason: "Order notional exceeds max 100000.",
              evaluated_at: "2026-12-22T09:05:00Z",
            },
          ],
          data_quality_warnings: [
            {
              severity: "INFO",
              category: "DELAYED_MARKET_DATA",
              source: "stooq_eod",
              message: "NSE:INFY uses delayed market data (1440m).",
              occurred_at: "2026-12-22T10:00:00Z",
            },
          ],
          latest_reconciliation: {
            run_id: "eeee5555-5555-5555-5555-555555555555",
            status: "BALANCED",
            discrepancy_count: 0,
            occurred_at: "2026-12-22T09:20:00Z",
          },
        });
      }
      if (url.includes("/api/v1/portfolio/accounts")) {
        return wrap([
          {
            account_id: "aaaa1111-1111-1111-1111-111111111111",
            name: "Paper Primary INR",
            environment: "PAPER",
            base_currency: "INR",
            cash_balance: "95000.00",
            reserved_cash: "5000.00",
            available_cash: "90000.00",
            realized_pnl: "250.00",
            unrealized_pnl: null,
            equity_value: null,
            positions: [],
          },
        ]);
      }
      if (url.includes("/api/v1/instruments")) {
        return wrap([
          {
            id: "bbbb2222-2222-2222-2222-222222222222",
            symbol: "INFY",
            exchange: "NSE",
            region: "INDIA",
            asset_class: "EQUITY",
            currency: "INR",
            tick_size: "0.05",
            lot_size: "1",
            calendar_code: "NSE_CASH",
            is_active: true,
          },
        ]);
      }
      if (url.includes("/api/v1/paper-trading/sessions/cccc3333-3333-3333-3333-333333333333/events")) {
        return wrap([
          {
            id: 1,
            paper_session_id: "cccc3333-3333-3333-3333-333333333333",
            event_type: "BAR_PROCESSED",
            bar_id: 10,
            bar_timestamp: "2026-12-22T09:15:00Z",
            idempotency_key: "BAR:10:2026-12-22T09:15:00Z",
            orders_evaluated: 1,
            orders_filled: 0,
            orders_expired: 0,
            summary: "Processed bar 10 cleanly.",
            details_json: {},
            occurred_at: "2026-12-22T09:16:00Z",
          },
        ]);
      }
      if (url.includes("/api/v1/paper-trading/sessions")) {
        return wrap([
          {
            id: "cccc3333-3333-3333-3333-333333333333",
            name: "NSE Intraday Session",
            account_id: "aaaa1111-1111-1111-1111-111111111111",
            instrument_id: "bbbb2222-2222-2222-2222-222222222222",
            strategy_id: "manual-paper",
            strategy_params: {},
            timeframe: "1d",
            status: "RUNNING",
            slippage_bps: "5",
            max_participation_rate: "0.10",
            fee_schedule_code: "IN_EQUITY_DELIVERY",
            last_processed_bar_ts: "2026-12-22T09:15:00Z",
            processed_bars_count: 1,
            started_at: "2026-12-22T09:00:00Z",
            paused_at: null,
            stopped_at: null,
            created_at: "2026-12-22T08:59:00Z",
            updated_at: "2026-12-22T09:16:00Z",
          },
        ]);
      }
      if (url.includes("/api/v1/orders")) {
        return wrap([
          {
            id: "dddd4444-4444-4444-4444-444444444444",
            account_id: "aaaa1111-1111-1111-1111-111111111111",
            instrument_id: "bbbb2222-2222-2222-2222-222222222222",
            client_order_id: "CLI-1234",
            side: "BUY",
            order_type: "LIMIT",
            time_in_force: "DAY",
            quantity: "5",
            filled_quantity: "0",
            status: "ACKNOWLEDGED",
            rejection_reason: null,
            reserved_cash_amount: "5000.00",
            created_at: "2026-12-22T09:05:00Z",
          },
        ]);
      }
      if (url.includes("/api/v1/paper-trading/reconciliation")) {
        return wrap([
          {
            id: "eeee5555-5555-5555-5555-555555555555",
            account_id: "aaaa1111-1111-1111-1111-111111111111",
            status: "BALANCED",
            orders_inspected: 1,
            fills_inspected: 0,
            positions_inspected: 0,
            sessions_inspected: 1,
            ledger_balance: "95000.00",
            cash_balance: "95000.00",
            reserved_cash: "5000.00",
            discrepancy_count: 0,
            discrepancies: [],
            actions_taken: [],
            occurred_at: "2026-12-22T09:20:00Z",
          },
        ]);
      }
      return wrap([]);
    });

    render(<PaperTradingWorkspace />);

    await waitFor(() => {
      expect(screen.getByText("95000.00 INR")).toBeInTheDocument();
      expect(screen.getByText("90000.00 INR")).toBeInTheDocument();
      expect(screen.getByText("1 Running Sessions")).toBeInTheDocument();
      expect(screen.getByText("NSE Intraday Session")).toBeInTheDocument();
      expect(screen.getByText("ACKNOWLEDGED")).toBeInTheDocument();
      expect(screen.getAllByText("BALANCED").length).toBeGreaterThanOrEqual(1);
      expect(screen.getByLabelText("Paper Account Equity Curve")).toBeInTheDocument();
      expect(screen.getByText("WITHIN LIMITS")).toBeInTheDocument();
      expect(screen.getByText("EOD_DISALLOWED")).toBeInTheDocument();
      expect(screen.getAllByText("2026-12-22").length).toBeGreaterThanOrEqual(2);
    });

    fireEvent.click(screen.getByRole("button", { name: "Strategy Performance" }));
    expect(screen.getByText("sma_crossover")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Execution Quality" }));
    expect(screen.getByText(/Avg Slip: 5.00 bps/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Risk Breaches" }));
    expect(screen.getByText(/CLI-BREACH-1/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Data Warnings" }));
    expect(screen.getByText(/DELAYED_MARKET_DATA/)).toBeInTheDocument();
  });

  it("surfaces operations-report errors clearly instead of hiding stale data silently", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/operations-report") || url.includes("/market-data/quality")) {
        return new Response(
          JSON.stringify({
            success: false,
            data: null,
            error: { code: "INTERNAL_ERROR", message: "Report backend temporary error" },
            meta: { request_id: "r2", timestamp: "2026-12-22T10:00:00Z", version: "0.1.0" },
          }),
          { status: 500, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/api/v1/portfolio/accounts")) {
        return new Response(
          JSON.stringify({
            success: true,
            data: [
              {
                account_id: "aaaa1111-1111-1111-1111-111111111111",
                name: "Paper Primary INR",
                environment: "PAPER",
                base_currency: "INR",
                cash_balance: "100000.00",
                reserved_cash: "0.00",
                available_cash: "100000.00",
                realized_pnl: "0.00",
                unrealized_pnl: null,
                equity_value: null,
                positions: [],
              },
            ],
            error: null,
            meta: { request_id: "r1", timestamp: "2026-12-22T10:00:00Z", version: "0.1.0" },
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/api/v1/instruments")) {
        return new Response(
          JSON.stringify({
            success: true,
            data: [
              {
                id: "bbbb2222-2222-2222-2222-222222222222",
                symbol: "INFY",
                exchange: "NSE",
                region: "INDIA",
                asset_class: "EQUITY",
                currency: "INR",
                tick_size: "0.05",
                lot_size: "1",
                calendar_code: "NSE_CASH",
                is_active: true,
              },
            ],
            error: null,
            meta: { request_id: "r1", timestamp: "2026-12-22T10:00:00Z", version: "0.1.0" },
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      return new Response(
        JSON.stringify({
          success: true,
          data: [],
          error: null,
          meta: { request_id: "r1", timestamp: "2026-12-22T10:00:00Z", version: "0.1.0" },
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    });

    render(<PaperTradingWorkspace />);
    await waitFor(() => {
      expect(screen.getAllByText(/Report backend temporary error/).length).toBeGreaterThanOrEqual(2);
      expect(screen.getByText(/Market data quality check failed:/)).toBeInTheDocument();
    });
  });

  it("isolates reconciliation per account, highlights HIGH alerts, and never appends % to Unavailable", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      const wrap = (data: unknown) =>
        new Response(
          JSON.stringify({
            success: true,
            data,
            error: null,
            meta: { request_id: "r3", timestamp: "2026-12-22T10:00:00Z", version: "0.1.0" },
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );

      if (url.includes("/api/v1/portfolio/accounts")) {
        return wrap([
          {
            account_id: "acct-1111",
            name: "Acct One INR",
            environment: "PAPER",
            base_currency: "INR",
            cash_balance: "100000.00",
            reserved_cash: "0.00",
            available_cash: "100000.00",
            realized_pnl: "0.00",
            unrealized_pnl: null,
            equity_value: null,
            positions: [
              {
                instrument_id: "inst-usd",
                symbol: "AAPL",
                exchange: "NASDAQ",
                currency: "USD",
                quantity: "2",
                avg_entry_price: "150.00",
                realized_pnl: "0.00",
                latest_close: null,
                latest_bar_timestamp: null,
                market_value: null,
                unrealized_pnl: null,
              },
            ],
          },
        ]);
      }
      if (url.includes("/operations-report")) {
        return wrap({
          account_id: "acct-1111",
          account_name: "Acct One INR",
          base_currency: "INR",
          reporting_timezone: "Asia/Kolkata",
          as_of_utc: "2026-12-22T10:00:00Z",
          cash_balance: "100000.00",
          reserved_cash: "0.00",
          available_cash: "100000.00",
          realized_pnl: "0.00",
          unrealized_pnl: null,
          equity_value: null,
          max_drawdown_amount: null,
          max_drawdown_pct: null,
          current_drawdown_pct: null,
          risk_status: {
            policy_name: "default-phase1-paper",
            trading_date: "2026-12-22",
            reporting_timezone: "Asia/Kolkata",
            today_realized_pnl: "0.00",
            daily_loss_used: "0.00",
            daily_loss_limit: "10000.00",
            daily_loss_remaining: "10000.00",
            daily_loss_breached: false,
            gross_exposure_amount: null,
            gross_exposure_pct: null,
            max_position_concentration_pct: null,
            max_position_pct_limit: "25.00",
            max_order_notional_limit: "100000.00",
            open_orders_count: 0,
            max_open_orders_limit: 20,
            kill_switch_enabled: false,
            enforce_market_hours: false,
            allow_short_selling: false,
            unvalued_positions_count: 1,
          },
          execution_quality: {
            total_orders: 0,
            filled_orders: 0,
            partially_filled_orders: 0,
            rejected_orders: 0,
            cancelled_orders: 0,
            expired_orders: 0,
            open_orders: 0,
            total_fills: 0,
            partial_fill_events: 0,
            fill_rate_pct: null,
            partial_fill_rate_pct: null,
            total_traded_notional: "0.00",
            avg_realized_slippage_bps: null,
            max_slippage_bps: null,
            total_slippage_cost: "0.00",
            total_commission: "0.00",
            total_tax_cost: "0.00",
            total_exchange_fee: "0.00",
            total_other_charges: "0.00",
            total_fees: "0.00",
            fees_are_estimate: true,
          },
          equity_curve: [],
          daily_summaries: [],
          strategy_performance: [],
          risk_breaches: [],
          data_quality_warnings: [
            {
              severity: "HIGH",
              category: "CURRENCY_MISMATCH",
              source: "portfolio_valuation",
              message: "Held USD position mismatches INR base currency.",
              occurred_at: "2026-12-22T10:00:00Z",
            },
          ],
          latest_reconciliation: {
            run_id: null,
            status: "NOT_RUN",
            discrepancy_count: 0,
            occurred_at: null,
          },
        });
      }
      if (url.includes("/api/v1/paper-trading/reconciliation")) {
        // Reconciliation run belonging to ANOTHER account must never appear under acct-1111
        return wrap([
          {
            id: "rec-other",
            account_id: "acct-9999",
            status: "BALANCED",
            orders_inspected: 3,
            fills_inspected: 2,
            positions_inspected: 1,
            sessions_inspected: 1,
            ledger_balance: "50000.00",
            cash_balance: "50000.00",
            reserved_cash: "0.00",
            discrepancy_count: 0,
            discrepancies: [],
            actions_taken: [],
            occurred_at: "2026-12-22T09:00:00Z",
          },
        ]);
      }
      return wrap([]);
    });

    render(<PaperTradingWorkspace />);
    await waitFor(() => {
      expect(screen.getByText(/Active Operational \/ Risk Alerts/)).toBeInTheDocument();
      expect(screen.getByText(/Max DD: Unavailable \(Current Unavailable\)/)).toBeInTheDocument();
      expect(screen.getByText("No reconciliation runs executed yet.")).toBeInTheDocument();
    });
    expect(screen.queryByText(/Unavailable%/)).not.toBeInTheDocument();
  });
});
