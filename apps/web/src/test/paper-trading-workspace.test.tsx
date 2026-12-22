import { render, screen, waitFor } from "@testing-library/react";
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
    });
  });
});
