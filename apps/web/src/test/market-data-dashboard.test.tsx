import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { MarketDataDashboard } from "@/components/market-data-dashboard";

function jsonOk(data: unknown) {
  return new Response(
    JSON.stringify({
      success: true,
      data,
      error: null,
      meta: { request_id: "req-1", timestamp: "2026-12-26T00:00:00Z", version: "0.1.0" },
    }),
    { status: 200, headers: { "content-type": "application/json" } },
  );
}

describe("MarketDataDashboard", () => {
  it("renders multi-instrument coverage, providers, lifecycle, and CA reconciliation", async () => {
    const instId = "11111111-1111-1111-1111-111111111111";
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes("/api/v1/market-data/dashboard")) {
        return jsonOk({
          timeframe: "1d",
          instrument_count: 1,
          instruments: [
            {
              instrument_id: instId,
              symbol: "TCS",
              exchange: "NSE",
              timeframe: "1d",
              lifecycle_status: "ACTIVE",
              calendar_code: "NSE_CASH",
              calendar_verification_status: "SAMPLE_DEFAULT",
              bar_count: 12,
              earliest_timestamp: "2026-01-01T10:00:00Z",
              latest_timestamp: "2026-01-15T10:00:00Z",
              sources: ["nse_bhavcopy_csv"],
              license_notes: ["User-imported NSE Equity Bhavcopy"],
              has_delayed_data: true,
              max_delay_minutes: 1440,
              is_adjusted_any: false,
              missing_interval_count: 0,
              outlier_gap_count: 0,
              conflicted_event_count: 1,
              ca_warnings: [],
              execution_ready: false,
              execution_status: "BLOCKED_EOD_DELAYED",
              execution_detail: "Delayed EOD only",
              warnings: [],
            },
          ],
          providers: [
            {
              provider_name: "nse_bhavcopy_csv",
              display_name: "NSE Bhavcopy CSV Adapter",
              provider_type: "LOCAL_FILE",
              supported_regions: ["INDIA"],
              supported_exchanges: ["NSE"],
              supported_asset_classes: ["EQUITY"],
              supported_timeframes: ["1d"],
              supported_formats: ["nse_bhavcopy"],
              is_delayed: true,
              default_delay_minutes: 1440,
              requires_network: false,
              requires_api_key: false,
              license_summary: "Offline research/paper only",
              limitations: ["Daily (1d) EOD Bhavcopy bars only"],
            },
          ],
          recent_runs: [],
          recent_quality_events: [
            {
              id: "ev-1",
              instrument_id: instId,
              timeframe: "1d",
              provider: "nse_bhavcopy_csv",
              event_type: "CONFLICT_BAR",
              severity: "WARNING",
              bar_timestamp: "2026-01-05T10:00:00Z",
              summary: "Bar conflict preserved existing bar",
              recorded_at: "2026-01-15T10:00:00Z",
            },
          ],
        });
      }
      if (url.includes("/api/v1/market-data/providers/health")) {
        return jsonOk([
          {
            provider_name: "nse_bhavcopy_csv",
            status: "HEALTHY",
            is_available: true,
            checked_at: "2026-12-26T00:00:00Z",
            latency_ms: 0,
            message: "Ready",
            details: {},
          },
        ]);
      }
      if (url.includes("/api/v1/instruments/provider-mappings")) {
        return jsonOk([]);
      }
      if (url.includes("/api/v1/instruments")) {
        return jsonOk([
          {
            id: instId,
            symbol: "TCS",
            exchange: "NSE",
            region: "INDIA",
            asset_class: "EQUITY",
            currency: "INR",
            tick_size: "0.05",
            lot_size: "1",
            calendar_code: "NSE_CASH",
            timezone: "Asia/Kolkata",
            isin: "INE467B01029",
            segment: "CASH",
            is_active: true,
            lifecycle_status: "ACTIVE",
            underlying_symbol: null,
            expiry_date: null,
            strike_price: null,
            option_type: null,
            delisted_at: null,
            created_at: "2026-01-01T00:00:00Z",
          },
        ]);
      }
      if (url.includes("/api/v1/calendars/NSE_CASH/overrides")) {
        return jsonOk([
          {
            id: "ov-1",
            calendar_code: "NSE_CASH",
            session_date: "2026-11-08",
            name: "Diwali Muhurat Special Session (Sample)",
            override_type: "SPECIAL_SESSION",
            is_closed: false,
            open_local: "18:00:00",
            close_local: "19:00:00",
            version: "2026.1",
          },
        ]);
      }
      if (url.includes("/api/v1/calendars")) {
        return jsonOk([
          {
            code: "NSE_CASH",
            exchange: "NSE",
            timezone: "Asia/Kolkata",
            session_open_local: "09:15:00",
            session_close_local: "15:30:00",
            version: "2026.1",
            coverage_start_date: "2026-01-01",
            coverage_end_date: "2026-12-31",
            verification_status: "SAMPLE_DEFAULT",
            updated_at: "2026-01-01T00:00:00Z",
          },
        ]);
      }
      if (url.includes("/api/v1/market-data/corporate-actions/reconcile") && init?.method === "POST") {
        return jsonOk([
          {
            discrepancy_type: "MISSING_CORPORATE_ACTION",
            severity: "WARNING",
            bar_timestamp: "2026-01-10T10:00:00Z",
            local_date: "2026-01-10",
            summary: "Detected 50.00% close move with no recorded corporate action.",
          },
        ]);
      }
      if (url.includes("/api/v1/market-data/adjusted-bars")) {
        return jsonOk({
          instrument_id: instId,
          timeframe: "1d",
          eligibility_policy: "VERIFIED_ONLY",
          include_dividends: false,
          methodology_version: "PHASE8-CA-2.0",
          cutoff_mode: "CURRENT_RETROSPECTIVE",
          ca_cutoff_date: null,
          is_point_in_time_safe: true,
          is_verified_adjustment: false,
          adjustment_available: true,
          applied_actions: [
            {
              id: "ca-rights-1",
              action_type: "RIGHTS",
              ex_date: "2026-01-12",
              verification_status: "UNVERIFIED_MANUAL",
              is_verified: false,
              source: "manual_operator",
              methodology: "RIGHTS_TERP",
              single_event_factor: "0.95",
              calculation_details: {
                previous_close_P: "100",
                existing_shares_N: "4",
                new_shares_R: "1",
                subscription_price_S: "75",
                terp: "95",
              },
            },
          ],
          excluded_actions: [
            {
              id: "ca-excl-1",
              action_type: "SPLIT",
              ex_date: "2026-01-10",
              verification_status: "UNVERIFIED_MANUAL",
              source: "manual_operator",
              reason: "Excluded SPLIT under VERIFIED_ONLY policy.",
            },
          ],
          unavailable_actions: [],
          warnings: ["Excluded SPLIT on 2026-01-10 under VERIFIED_ONLY policy."],
          bars: [
            {
              bar_timestamp: "2026-01-09T10:00:00Z",
              local_date: "2026-01-09",
              raw_close: "100",
              adjusted_close: "95",
              adjustment_factor: "0.95",
              raw_volume: "1000",
              adjusted_volume: "1052.63157895",
            },
          ],
        });
      }
      if (url.includes("/api/v1/market-data/corporate-actions")) {
        return jsonOk([]);
      }
      return jsonOk([]);
    });
    vi.stubGlobal("fetch", fetchMock);

    render(<MarketDataDashboard />);

    await waitFor(() => {
      expect(screen.getAllByText("NSE:TCS").length).toBeGreaterThanOrEqual(1);
    });
    expect(screen.getByText(/DELAYED \(1440m\)/)).toBeInTheDocument();
    expect(screen.getByText("Bar conflict preserved existing bar")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Adj View" }));
    await waitFor(() => {
      expect(screen.getByText(/Applied Actions \(1\)/)).toBeInTheDocument();
    });
    expect(screen.getByText(/Excluded Actions \(1\)/)).toBeInTheDocument();
    expect(screen.getByText(/TERP=95/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Providers & Runs" }));
    expect(screen.getByText("NSE Bhavcopy CSV Adapter")).toBeInTheDocument();
    expect(screen.getByText("Daily (1d) EOD Bhavcopy bars only")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Calendars & Corporate Actions" }));
    expect(
      screen.getByText(/Diwali Muhurat Special Session \(Sample\)/),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Reconcile Bars vs CAs" }));
    await waitFor(() => {
      expect(screen.getByText(/MISSING_CORPORATE_ACTION:/)).toBeInTheDocument();
    });
  });
});
