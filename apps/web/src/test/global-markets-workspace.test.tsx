import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { GlobalMarketsWorkspace } from "@/components/global-markets-workspace";

function envelope(data: unknown) {
  return {
    ok: true,
    status: 200,
    headers: new Headers({ "content-type": "application/json" }),
    json: async () => ({
      success: true,
      data,
      error: null,
      meta: { request_id: "req-p12", timestamp: "2026-12-27T00:00:00Z", version: "0.1.0" },
    }),
  };
}

describe("GlobalMarketsWorkspace", () => {
  const fetchMock = vi.fn();

  beforeEach(() => {
    vi.stubGlobal("fetch", fetchMock);
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    fetchMock.mockReset();
  });

  it("renders exchanges, resolves colliding symbols, and shows multi-currency valuation", async () => {
    fetchMock.mockImplementation(async (url: string, init?: RequestInit) => {
      if (url.includes("/api/v1/portfolio/accounts")) {
        return envelope([
          {
            account_id: "acct-global",
            name: "Global Paper Acct",
            base_currency: "INR",
            cash_balance: "100000",
            environment: "PAPER",
          },
        ]);
      }
      if (url.includes("/api/v1/global-markets/exchanges")) {
        return envelope([
          {
            code: "NSE",
            canonical_name: "National Stock Exchange of India",
            mic_code: "XNSE",
            country_code: "IN",
            market_region: "INDIA",
            trading_currency: "INR",
            timezone: "Asia/Kolkata",
            calendar_code: "NSE_CASH",
            trading_days: [0, 1, 2, 3, 4],
            session_windows: { open_local: "09:15", close_local: "15:30" },
            supported_asset_classes: ["EQUITY"],
            supported_timeframes: ["1d"],
            settlement_cycle: "T+1",
            settlement_conventions: {},
            default_tick_size: "0.05",
            default_lot_size: "1",
            compatible_providers: ["csv"],
            support_tier: "PRIMARY_SUPPORTED",
            is_operationally_supported: true,
            limitations: [],
            updated_at: "2026-12-27T00:00:00Z",
          },
        ]);
      }
      if (url.includes("/api/v1/global-markets/providers/matrix")) {
        return envelope({
          realtime_global_data_available: false,
          disclaimer: "Free EOD/CSV import only; no real-time global feed.",
          exchanges: [],
          providers: [
            {
              provider_name: "stooq_eod",
              display_name: "Stooq EOD",
              provider_type: "EOD_HTTP",
              supported_regions: ["GLOBAL"],
              supported_exchanges: ["NYSE", "NASDAQ", "NSE"],
              supported_asset_classes: ["EQUITY"],
              supported_timeframes: ["1d"],
              is_delayed: true,
              default_delay_minutes: 1440,
              requires_network: true,
              requires_api_key: false,
              license_summary: "Free public EOD only.",
              limitations: ["No intraday bars."],
              health_status: "HEALTHY",
            },
          ],
        });
      }
      if (url.includes("/api/v1/global-markets/fx/rates") && init?.method === "POST") {
        return envelope({
          id: "fx-2",
          pair: "USD/INR",
          base_currency: "USD",
          quote_currency: "INR",
          rate: "85.5",
          rate_date: "2026-12-27",
          effective_at: "2026-12-27T00:00:00Z",
          source: "manual_csv",
          provenance_note: "",
          is_estimated: false,
          verification_status: "MANUAL",
          recorded_by: "operator",
          created_at: "2026-12-27T00:00:00Z",
        });
      }
      if (url.includes("/api/v1/global-markets/fx/rates")) {
        return envelope([
          {
            id: "fx-1",
            pair: "USD/INR",
            base_currency: "USD",
            quote_currency: "INR",
            rate: "85",
            rate_date: "2026-12-27",
            effective_at: "2026-12-27T00:00:00Z",
            source: "rbi_ref",
            provenance_note: "",
            is_estimated: false,
            verification_status: "VERIFIED",
            recorded_by: "operator",
            created_at: "2026-12-27T00:00:00Z",
          },
        ]);
      }
      if (url.includes("/api/v1/research/calendars")) {
        return envelope([
          {
            code: "NSE_CASH",
            exchange: "NSE",
            timezone: "Asia/Kolkata",
            session_open_local: "09:15",
            session_close_local: "15:30",
            verification_status: "SAMPLE_DEFAULT",
            coverage_start_date: "2026-01-01",
            coverage_end_date: "2026-12-31",
            overrides: [],
          },
        ]);
      }
      if (url.includes("/api/v1/global-markets/instruments/resolve")) {
        return envelope({
          query: "TCS",
          exchange_filter: null,
          as_of_date: null,
          collision_detected: true,
          warning: "Cross-exchange collision across NSE, NYSE.",
          matches: [
            {
              instrument_id: "i-1",
              canonical_symbol: "NSE:TCS",
              exchange: "NSE",
              symbol: "TCS",
              region: "INDIA",
              asset_class: "EQUITY",
              currency: "INR",
              lifecycle_status: "ACTIVE",
              is_tradable: true,
              calendar_code: "NSE_CASH",
              timezone: "Asia/Kolkata",
            },
          ],
        });
      }
      if (url.includes("/api/v1/global-markets/accounts/acct-global/valuation")) {
        return envelope({
          account_id: "acct-global",
          account_name: "Global Paper Acct",
          base_currency: "INR",
          as_of_utc: "2026-12-27T00:00:00Z",
          valuation_timestamp_policy: "EXCHANGE_LOCAL_CLOSE_UTC_ALIGNED",
          fx_complete: true,
          price_complete: true,
          valuation_complete: true,
          fx_status_counts: { OK: 1 },
          cash_balance_base: "90000",
          invested_market_value_base: "85000",
          total_equity_base: "175000",
          total_local_price_pnl_base: "5000",
          total_fx_translation_pnl_base: "2500",
          currency_exposure_pct: { INR: "51.43", USD: "48.57" },
          currency_hhi_concentration: "0.5004",
          exchange_exposure_pct: { NYSE: "100" },
          geographic_exposure_pct: { GLOBAL: "100" },
          positions: [],
          warnings: [],
        });
      }
      if (url.includes("/api/v1/global-markets/accounts/acct-global/cross-market-risk")) {
        return envelope({
          account_id: "acct-global",
          base_currency: "INR",
          as_of_utc: "2026-12-27T00:00:00Z",
          valuation_timestamp_policy: "EXCHANGE_LOCAL_CLOSE_UTC_ALIGNED",
          status: "VERIFIED",
          observations_count: 20,
          synchronized_sessions_count: 20,
          max_close_spread_hours: "11.00",
          annualized_volatility_pct: "14.20",
          diversification_ratio: "1.15",
          cross_market_correlation: [],
          currency_exposure_pct: { INR: "51.43", USD: "48.57" },
          exchange_exposure_pct: { NYSE: "100" },
          geographic_exposure_pct: { GLOBAL: "100" },
          warnings: [],
        });
      }
      return envelope([]);
    });

    render(<GlobalMarketsWorkspace />);

    await waitFor(() => {
      expect(screen.getByText(/Global Markets & Multi-Exchange/i)).toBeInTheDocument();
      expect(screen.getByText("175000")).toBeInTheDocument();
      expect(screen.getByText("2500")).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole("button", { name: /^Resolve Symbol$/i }));
    await waitFor(() => {
      expect(screen.getByText(/Cross-exchange collision/i)).toBeInTheDocument();
      expect(screen.getByText(/NSE:TCS/)).toBeInTheDocument();
    });
  });
});
