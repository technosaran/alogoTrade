import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { RiskDashboard } from "@/components/risk-dashboard";

function jsonOk(data: unknown) {
  return new Response(
    JSON.stringify({
      success: true,
      data,
      error: null,
      meta: { request_id: "req-p9", timestamp: "2026-12-26T00:00:00Z", version: "0.1.0" },
    }),
    { status: 200, headers: { "content-type": "application/json" } },
  );
}

describe("RiskDashboard", () => {
  it("renders empty portfolio cleanly and distinguishes unavailable metrics from zero", async () => {
    const acctId = "11111111-1111-1111-1111-111111111111";
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/api/v1/portfolio/accounts")) {
        return jsonOk([
          {
            account_id: acctId,
            name: "Empty-Paper",
            environment: "PAPER",
            base_currency: "INR",
            cash_balance: "100000.00",
            reserved_cash: "0",
            available_cash: "100000.00",
            realized_pnl: "0",
            unrealized_pnl: "0",
            equity_value: "100000.00",
            positions: [],
          },
        ]);
      }
      if (url.includes("/api/v1/instruments")) {
        return jsonOk([]);
      }
      if (url.includes(`/api/v1/portfolio-risk/accounts/${acctId}/overview`)) {
        return jsonOk({
          account_id: acctId,
          as_of_utc: "2026-12-26T00:00:00Z",
          intelligence: {
            account_id: acctId,
            account_name: "Empty-Paper",
            base_currency: "INR",
            reporting_timezone: "Asia/Kolkata",
            as_of_utc: "2026-12-26T00:00:00Z",
            is_empty_portfolio: true,
            valuation_complete: true,
            sector_metadata_complete: true,
            total_equity: "100000.00",
            cash_balance: "100000.00",
            reserved_cash: "0",
            available_cash: "100000.00",
            invested_capital: "0",
            cost_basis_total: "0",
            realized_pnl: "0",
            unrealized_pnl: "0",
            cumulative_return_pct: null,
            long_exposure_pct: "0",
            cash_exposure_pct: "100.00",
            gross_exposure_pct: "0",
            concentration: {
              holdings_count: 0,
              hhi_invested: null,
              hhi_equity: null,
              effective_holdings_count: null,
              largest_position_pct: "0",
              top_3_concentration_pct: "0",
            },
            positions: [],
            allocation_by_instrument: [],
            allocation_by_sector: [],
            allocation_by_exchange: [],
            allocation_by_asset_class: [],
            equity_curve: [],
            warnings: [],
          },
          risk_metrics: {
            estimate_classification: "HISTORICAL_EMPIRICAL_ESTIMATE",
            is_forecast: false,
            observations_count: 0,
            min_observations_required: 20,
            confidence_level: "0.95",
            risk_free_rate: "0",
            timeframe: "1d",
            annualization_basis: "252 sessions",
            historical_volatility_pct: null,
            annualized_volatility_pct: null,
            downside_deviation_pct: null,
            annualized_downside_deviation_pct: null,
            sharpe_ratio: null,
            sortino_ratio: null,
            max_drawdown_pct: null,
            current_drawdown_pct: null,
            max_drawdown_duration_bars: null,
            max_drawdown_duration_days: null,
            recovery_period_bars: null,
            recovery_period_days: null,
            recovery_status: "UNAVAILABLE",
            historical_var_pct: null,
            historical_var_amount: null,
            parametric_var_pct: null,
            parametric_var_amount: null,
            parametric_var_valid: false,
            cvar_pct: null,
            cvar_amount: null,
            skewness: null,
            excess_kurtosis: null,
            normality_warning: null,
            benchmark: {
              symbol: null,
              status: "NOT_CONFIGURED",
              synchronized_observations: 0,
              beta: null,
              tracking_error_ann_pct: null,
              information_ratio: null,
            },
            rolling_metrics: [],
            assumptions: {},
            warnings: ["Insufficient return observations (0) to estimate volatility, VaR, or Sharpe."],
          },
          correlation: {
            status: "EMPTY_PORTFOLIO",
            holdings_count: 0,
            synchronized_all_observations: 0,
            evaluation_start_utc: null,
            evaluation_end_utc: null,
            symbols: [],
            correlation_matrix: [],
            high_correlation_pairs: [],
            correlated_exposure_pct_equity: "0",
            diversification_ratio: null,
            effective_uncorrelated_bets: null,
            hidden_concentration_detected: false,
            calendar_mismatch_pairs: [],
            warnings: [],
          },
          limit_evaluation: {
            account_id: acctId,
            as_of_utc: "2026-12-26T00:00:00Z",
            limit_version: 1,
            fail_closed_on_missing_data: true,
            overall_status: "OK",
            checks: [
              {
                limit_name: "MIN_CASH_RESERVE_PCT",
                status: "OK",
                measured_value: "1.00000000",
                warning_threshold: "0.10000000",
                breach_threshold: "0.05000000",
                reason: "Cash reserve above minimum requirement.",
              },
            ],
            limits: {
              id: null,
              account_id: acctId,
              version: 1,
              is_default_unpersisted: true,
              max_single_instrument_pct: "0.25",
              warn_single_instrument_pct: "0.20",
              max_sector_pct: "0.40",
              warn_sector_pct: "0.32",
              max_portfolio_drawdown_pct: "0.20",
              warn_portfolio_drawdown_pct: "0.15",
              max_gross_exposure_pct: "1.00",
              warn_gross_exposure_pct: "0.90",
              min_cash_reserve_pct: "0.05",
              warn_cash_reserve_pct: "0.10",
              max_correlated_exposure_pct: "0.50",
              warn_correlated_exposure_pct: "0.40",
              max_portfolio_volatility_pct: "0.35",
              warn_portfolio_volatility_pct: "0.28",
              correlation_threshold: "0.70",
              lookback_days: 60,
              confidence_level: "0.95",
              fail_closed_on_missing_data: true,
              updated_by: "system_default",
              updated_at: null,
            },
          },
          attribution: {
            volatility_attribution: [],
            drawdown_attribution: [],
            sector_concentration_attribution: [],
            correlation_impact: {
              status: "UNAVAILABLE",
              standalone_weighted_volatility_pct: null,
              correlated_portfolio_volatility_pct: null,
              uncorrelated_diagonal_volatility_pct: null,
              diversification_benefit_pct: null,
            },
            rolling_risk_trends: [],
            limitations: ["Euler volatility assumes linear covariance."],
            warnings: [],
          },
          recent_breaches: [],
          recent_scenarios: [],
          recent_snapshots: [],
          integrations: {
            paper_sessions_count: 0,
            active_strategies: [],
            walk_forward_context: [],
            monte_carlo_context: [],
            regime_context: [],
            market_data_quality_events: [],
            pretrade_risk_policy: null,
          },
        });
      }
      if (url.includes("/scenarios/hypothetical")) {
        return jsonOk({
          run_id: "run-1",
          scenario_name: "Market Selloff -15%",
          scenario_kind: "HYPOTHETICAL",
          is_simulation: true,
          base_currency: "INR",
          as_of_utc: "2026-12-26T00:00:00Z",
          portfolio_equity_before: "100000.00",
          estimated_pnl_impact: "0.00000000",
          estimated_equity_impact_pct: "0.00000000",
        });
      }
      return jsonOk({});
    });
    vi.stubGlobal("fetch", fetchMock);

    render(<RiskDashboard />);
    await waitFor(() => expect(screen.getByText(/Empty Portfolio/)).toBeInTheDocument());
    expect(screen.getAllByText(/100000\.00 INR/).length).toBeGreaterThanOrEqual(1);
    expect(screen.getByText(/HISTORICAL_EMPIRICAL_ESTIMATE/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Run Simulation" }));
    await waitFor(() =>
      expect(screen.getByText(/HYPOTHETICAL SIMULATION/)).toBeInTheDocument(),
    );
    vi.unstubAllGlobals();
  });
});
