import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { PortfolioConstructionWorkspace } from "@/components/portfolio-construction-workspace";

function jsonOk(data: unknown) {
  return new Response(
    JSON.stringify({
      success: true,
      data,
      error: null,
      meta: { request_id: "req-p10", timestamp: "2026-12-27T00:00:00Z", version: "0.1.0" },
    }),
    { status: 200, headers: { "content-type": "application/json" } },
  );
}

describe("PortfolioConstructionWorkspace", () => {
  it("renders workspace, executes optimizer, compares portfolios, and simulates rebalancing", async () => {
    const acctId = "11111111-1111-1111-1111-111111111111";
    const instA = "22222222-2222-2222-2222-222222222222";
    const instB = "33333333-3333-3333-3333-333333333333";

    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      if (url.includes("/api/v1/portfolio/accounts")) {
        return jsonOk([
          {
            account_id: acctId,
            name: "P10-Paper",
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
        return jsonOk([
          { id: instA, symbol: "TCS", exchange: "NSE", currency: "INR" },
          { id: instB, symbol: "INFY", exchange: "NSE", currency: "INR" },
        ]);
      }
      if (url.endsWith("/configs")) {
        return jsonOk([]);
      }
      if (url.endsWith("/runs") && method === "GET") {
        return jsonOk([]);
      }
      if (url.includes("/risk-budget")) {
        return jsonOk({
          account_id: acctId,
          as_of_utc: "2026-12-27T00:00:00Z",
          risk_data_status: "VERIFIED",
          risk_budget: null,
        });
      }
      if (url.endsWith("/runs") && method === "POST") {
        return jsonOk({
          run_id: "run-p10-1",
          account_id: acctId,
          run_name: "Phase 10 Core Allocation",
          as_of_utc: "2026-12-27T00:00:00Z",
          base_currency: "INR",
          optimization_method: "RISK_PARITY",
          solver_status: "CONVERGED",
          solver_message: "SLSQP converged cleanly.",
          solver_iterations: 8,
          max_constraint_violation: "0.00000000",
          diversification_ratio: "1.25000000",
          cash_weight: "0.05000000",
          cash_weight_pct: "5.00000000",
          gross_exposure: "0.95000000",
          allocations: [
            {
              key: `sma_crossover_1:${instA}`,
              label: "sma_crossover_1 @ NSE:TCS",
              instrument_id: instA,
              symbol: "NSE:TCS",
              strategy_id: "sma_crossover_1",
              sector: "IT",
              target_weight: "0.50000000",
              target_weight_pct: "50.00000000",
            },
            {
              key: `sma_crossover_2:${instB}`,
              label: "sma_crossover_2 @ NSE:INFY",
              instrument_id: instB,
              symbol: "NSE:INFY",
              strategy_id: "sma_crossover_2",
              sector: "IT",
              target_weight: "0.45000000",
              target_weight_pct: "45.00000000",
            },
          ],
          strategy_allocations: [
            { strategy_id: "sma_crossover_1", target_weight: "0.50000000", target_weight_pct: "50.00000000" },
            { strategy_id: "sma_crossover_2", target_weight: "0.45000000", target_weight_pct: "45.00000000" },
          ],
          risk_budget: {
            status: "AVAILABLE",
            portfolio_volatility_ann_pct: "14.20000000",
            instrument_risk_contributions: [
              {
                instrument_id: instA,
                symbol: "NSE:TCS",
                weight_pct: "50.00000000",
                component_risk_contribution_pct: "7.10000000",
                actual_risk_share_pct: "50.00000000",
                target_risk_budget_pct: "50.00000000",
                risk_budget_deviation_pct: "0.00000000",
              },
            ],
            strategy_risk_contributions: [],
            max_abs_risk_budget_deviation_pct: "0.00000000",
            concentration: { weight_hhi: "0.50000000", risk_hhi: "0.50000000", effective_bets: "2.00000000" },
            concentration_warnings: [],
          },
          in_sample_performance: null,
          out_of_sample_performance: {
            observations_count: 20,
            cagr_pct: "12.50000000",
            total_return_pct: "1.20000000",
            annualized_volatility_pct: "14.20000000",
            sharpe_ratio: "0.88000000",
            sortino_ratio: "1.10000000",
            max_drawdown_pct: "3.40000000",
            historical_var_pct: "1.80000000",
            cvar_pct: "2.20000000",
          },
          expected_return_assumptions: {
            method: "NONE",
            classification: "NOT_ESTIMATED_VARIANCE_RISK_ONLY",
            sample_size: 40,
            shrinkage_factor: null,
            details: {},
            sensitivity: null,
          },
          covariance_diagnostics: {
            method: "LEDOIT_WOLF_SHRINKAGE",
            sample_size: 40,
            shrinkage_intensity: "0.15000000",
            min_eigenvalue_raw: "0.00010000",
            condition_number: "3.20000000",
            regularized: false,
          },
          window: {
            start_utc: "2026-01-01T00:00:00Z",
            split_utc: "2026-02-01T00:00:00Z",
            end_utc: "2026-03-01T00:00:00Z",
            total_observations: 60,
            in_sample_observations: 40,
            out_of_sample_observations: 20,
            annualization_basis: "252 sessions",
          },
          constraints: {},
          config_hash_sha256: "a".repeat(64),
          warnings: [],
        });
      }
      if (url.includes("/rebalance/preview")) {
        return jsonOk({
          simulation_id: "sim-1",
          account_id: acctId,
          simulation_name: "Rebalance",
          simulation_kind: "PREVIEW",
          is_simulation: true,
          orders_submitted: 0,
          holdings_mutated: false,
          as_of_utc: "2026-12-27T00:00:00Z",
          base_currency: "INR",
          rebalance_frequency: "MONTHLY",
          rebalance_threshold_pct: "5.00000000",
          threshold_triggered: true,
          max_abs_drift_pct: "50.00000000",
          portfolio_equity: "100000.00",
          current_cash: "100000.00",
          projected_cash_after: "5000.00",
          cash_reserve_target: "5000.00",
          estimated_turnover_pct: "47.50000000",
          gross_traded_notional: "95000.00",
          estimated_total_fees: "109.00",
          estimated_slippage_cost: "47.50",
          pre_rebalance_risk_limit_status: "OK",
          drifts: [],
          suggested_trades: [
            {
              instrument_id: instA,
              symbol: "NSE:TCS",
              side: "BUY",
              suggested_quantity: "50",
              reference_price: "1000",
              estimated_notional: "50000",
              estimated_fees: "57.50",
              estimated_slippage_cost: "25.00",
              fee_schedule_code: "IN_NSE_EQ_DELIVERY_EST_2026",
              status: "PROPOSED_SIMULATION_ONLY",
            },
          ],
          warnings: [],
        });
      }
      return jsonOk({});
    });
    vi.stubGlobal("fetch", fetchMock);

    render(<PortfolioConstructionWorkspace />);
    await waitFor(() => expect(screen.getByText(/NSE:TCS/)).toBeInTheDocument());

    fireEvent.click(screen.getByRole("button", { name: "Optimize Portfolio" }));
    await waitFor(() => expect(screen.getByText("CONVERGED")).toBeInTheDocument());
    expect(screen.getByText(/Target Allocation \(RISK_PARITY\)/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /Simulate Rebalance/ }));
    await waitFor(() =>
      expect(screen.getByText(/SIMULATION ONLY · 0 ORDERS/)).toBeInTheDocument(),
    );
    vi.unstubAllGlobals();
  });
});
