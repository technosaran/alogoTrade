import { render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { Phase1EnginePanel } from "@/components/phase1-engine-panel";

describe("Phase1EnginePanel", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("renders honest empty states when database is unconfigured (503)", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(
        JSON.stringify({
          success: false,
          data: null,
          error: { code: "DEPENDENCY_UNAVAILABLE", message: "DATABASE_URL is not configured." },
          meta: { request_id: "r1", timestamp: "2026-12-21T16:00:00Z", version: "0.1.0" },
        }),
        { status: 503, headers: { "Content-Type": "application/json" } },
      ),
    );

    render(<Phase1EnginePanel />);

    await waitFor(() => {
      expect(screen.getByText("Database Unconfigured / Offline")).toBeInTheDocument();
      expect(
        screen.getByText("No instruments registered in PostgreSQL yet."),
      ).toBeInTheDocument();
      expect(
        screen.getByText("No paper portfolio accounts created yet."),
      ).toBeInTheDocument();
      expect(screen.getByText("No paper orders submitted yet.")).toBeInTheDocument();
    });
  });

  it("renders string-encoded Decimal instruments and accounts from backend", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/api/v1/instruments")) {
        return new Response(
          JSON.stringify({
            success: true,
            data: [
              {
                id: "11111111-1111-1111-1111-111111111111",
                symbol: "TCS",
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
            meta: { request_id: "r1", timestamp: "2026-12-21T16:00:00Z", version: "0.1.0" },
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/api/v1/portfolio/accounts")) {
        return new Response(
          JSON.stringify({
            success: true,
            data: [
              {
                account_id: "22222222-2222-2222-2222-222222222222",
                name: "paper-main",
                environment: "PAPER",
                base_currency: "INR",
                cash_balance: "250000",
                reserved_cash: "0",
                available_cash: "250000",
                realized_pnl: "0",
                unrealized_pnl: null,
                equity_value: null,
                positions: [],
              },
            ],
            error: null,
            meta: { request_id: "r2", timestamp: "2026-12-21T16:00:00Z", version: "0.1.0" },
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      return new Response(
        JSON.stringify({
          success: true,
          data: url.includes("/api/v1/risk/policy") ? null : [],
          error: null,
          meta: { request_id: "r3", timestamp: "2026-12-21T16:00:00Z", version: "0.1.0" },
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    });

    render(<Phase1EnginePanel />);

    await waitFor(() => {
      expect(screen.getByText("Connected")).toBeInTheDocument();
      expect(screen.getByText("NSE:TCS")).toBeInTheDocument();
      expect(screen.getByText("paper-main")).toBeInTheDocument();
      expect(screen.getByText("INR 250000")).toBeInTheDocument();
      expect(
        screen.getByText(/Unrealized P&L: Unavailable \(no stored bars\)/),
      ).toBeInTheDocument();
    });
  });
});
