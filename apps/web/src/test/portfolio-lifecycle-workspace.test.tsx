import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { PortfolioLifecycleWorkspace } from "@/components/portfolio-lifecycle-workspace";

function envelope(data: unknown) {
  return {
    ok: true,
    status: 200,
    headers: new Headers({ "content-type": "application/json" }),
    json: async () => ({
      success: true,
      data,
      error: null,
      meta: { request_id: "req-p11", timestamp: "2026-12-27T00:00:00Z", version: "0.1.0" },
    }),
  };
}

describe("PortfolioLifecycleWorkspace", () => {
  const fetchMock = vi.fn();

  beforeEach(() => {
    vi.stubGlobal("fetch", fetchMock);
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    fetchMock.mockReset();
  });

  it("renders lifecycle workspace, transitions allocation, previews & approves rebalance", async () => {
    const versionObj = {
      id: "ver-1",
      account_id: "acct-1",
      version_number: 1,
      version_label: "Q1 Paper Portfolio",
      strategy_evaluation_id: "eval-1",
      construction_run_id: "cr-1",
      strategy_version_id: null,
      lifecycle_status: "ACTIVE_PAPER",
      is_locked: true,
      is_live_deployment: false,
      cash_reserve_pct: "0.10",
      max_gross_exposure_pct: "1.00",
      target_gross_exposure_pct: "0.90",
      spec_hash_sha256: "a".repeat(64),
      target_allocations: [
        {
          instrument_id: "inst-1",
          symbol: "NSE:TCS",
          strategy_id: "strat_it",
          sector: "IT",
          asset_class: "EQUITY",
          currency: "INR",
          target_weight: "0.90",
          target_weight_pct: "90",
        },
      ],
      source_summary: {},
      created_by: "operator_alice",
      reviewed_by: "operator_alice",
      reviewer_role: "PORTFOLIO_MANAGER",
      review_notes: "Approved",
      rejection_reason: null,
      approved_at: "2026-12-27T10:00:00Z",
      activated_at: "2026-12-27T10:05:00Z",
      paused_at: null,
      retired_at: null,
      idempotency_key: "k1",
      created_at: "2026-12-27T09:50:00Z",
      updated_at: "2026-12-27T10:05:00Z",
    };

    const proposalObj = {
      id: "prop-1",
      account_id: "acct-1",
      allocation_version_id: "ver-1",
      proposal_name: "Initial Deploy",
      status: "PROPOSED",
      as_of_utc: "2026-12-27T10:10:00Z",
      rebalance_threshold_pct: "0.02",
      min_trade_value: "1000",
      slippage_bps: "5",
      total_equity: "100000",
      available_cash: "100000",
      reserved_cash: "0",
      max_abs_drift_pct: "90",
      estimated_turnover_pct: "90",
      estimated_total_fees: "10",
      estimated_slippage_cost: "45",
      proposed_orders: [{ instrument_id: "inst-1", side: "BUY", quantity: "900" }],
      rejected_orders: [],
      exposure_before: {},
      exposure_after: {},
      risk_check_summary: { orders_submitted: 0 },
      created_by: "operator_alice",
      approved_by: null,
      reviewer_role: null,
      approval_notes: null,
      rejection_reason: null,
      approved_at: null,
      executed_by: null,
      executed_at: null,
      execution_summary: null,
      linked_orders: [],
      created_at: "2026-12-27T10:10:00Z",
    };

    fetchMock.mockImplementation(async (input: string, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/api/v1/portfolio/accounts")) {
        return envelope([
          {
            account_id: "acct-1",
            name: "Main Paper",
            environment: "PAPER",
            base_currency: "INR",
            reporting_timezone: "Asia/Kolkata",
            cash_balance: "100000",
            reserved_cash: "0",
            available_cash: "100000",
            realized_pnl: "0",
            unrealized_pnl: "0",
            equity_value: "100000",
            positions: [],
          },
        ]);
      }
      if (url.endsWith("/api/v1/research/evaluations")) {
        return envelope([
          { id: "eval-1", name: "Eval SMA", strategy_id: "sma_crossover", verdict: "PROMISING" },
        ]);
      }
      if (url.endsWith("/api/v1/portfolio-lifecycle/accounts/acct-1/allocations")) {
        return envelope([versionObj]);
      }
      if (url.endsWith("/api/v1/portfolio-lifecycle/accounts/acct-1/exposure")) {
        return envelope({
          account_id: "acct-1",
          account_name: "Main Paper",
          base_currency: "INR",
          as_of_utc: "2026-12-27T10:10:00Z",
          ledger_trial_balanced: true,
          valuation_complete: true,
          active_allocation_version: versionObj,
          total_equity: "100000",
          cash_balance: "100000",
          available_cash: "100000",
          reserved_cash: "0",
          cash_allocation_pct: "100",
          gross_exposure_pct: "0",
          net_exposure_pct: "0",
          leverage_ratio: "0",
          max_abs_drift_pct: "90",
          hhi_concentration: "0",
          instrument_exposures: [
            {
              instrument_id: "inst-1",
              symbol: "NSE:TCS",
              sector: "IT",
              asset_class: "EQUITY",
              currency: "INR",
              quantity: "0",
              market_value: "0",
              current_weight_pct: "0",
              target_weight_pct: "90",
              drift_pct: "-90",
            },
          ],
          strategy_allocations: [{ strategy_id: "strat_it", target_weight_pct: "90" }],
          sector_exposures_pct: {},
          asset_class_exposures_pct: {},
          currency_exposures: { INR: "100000" },
        });
      }
      if (url.endsWith("/api/v1/portfolio-lifecycle/accounts/acct-1/proposals") && init?.method === "POST") {
        return envelope(proposalObj);
      }
      if (url.endsWith("/api/v1/portfolio-lifecycle/accounts/acct-1/proposals")) {
        return envelope([proposalObj]);
      }
      if (url.endsWith("/api/v1/portfolio-lifecycle/proposals/prop-1/approve")) {
        return envelope({ ...proposalObj, status: "APPROVED" });
      }
      if (url.endsWith("/api/v1/portfolio-lifecycle/accounts/acct-1/health")) {
        return envelope([
          {
            id: "hc-1",
            account_id: "acct-1",
            allocation_version_id: "ver-1",
            overall_status: "HEALTHY",
            blocks_new_orders: false,
            strategy_health: [],
            portfolio_metrics: {},
            breaches: [],
            reconciliation_summary: { status: "BALANCED" },
            evaluated_at: "2026-12-27T10:12:00Z",
          },
        ]);
      }
      if (url.endsWith("/api/v1/portfolio-lifecycle/accounts/acct-1/attribution")) {
        return envelope({
          account_id: "acct-1",
          base_currency: "INR",
          as_of_utc: "2026-12-27T10:12:00Z",
          valuation_complete: true,
          ledger_reconciled: true,
          cash_balance: "100000",
          total_equity: "100000",
          total_realized_pnl: "0",
          dividend_income: "0",
          total_unrealized_pnl: "0",
          total_fees_and_taxes: "0",
          total_slippage_cost: "0",
          by_strategy: [],
          by_instrument: [],
          by_sector: [],
          by_asset_class: [],
        });
      }
      if (url.endsWith("/api/v1/portfolio-lifecycle/accounts/acct-1/audit-events")) {
        return envelope([
          {
            id: 1,
            account_id: "acct-1",
            allocation_version_id: "ver-1",
            proposal_id: null,
            event_type: "ALLOCATION_ACTIVATED_PAPER",
            from_state: "APPROVED",
            to_state: "ACTIVE_PAPER",
            actor: "operator_alice",
            actor_role: "PORTFOLIO_MANAGER",
            reason: "Activated",
            occurred_at: "2026-12-27T10:05:00Z",
          },
        ]);
      }
      if (url.endsWith("/api/v1/portfolio-construction/accounts/acct-1/runs")) {
        return envelope([
          {
            id: "cr-1",
            run_name: "RP Run",
            optimization_method: "RISK_PARITY",
            expected_return_method: "NONE",
            covariance_method: "LEDOIT_WOLF_SHRINKAGE",
            solver_status: "CONVERGED",
            as_of_utc: "2026-12-27T09:40:00Z",
            observations_count: 35,
            cash_reserve_pct: "0.10",
            config_hash_sha256: "h",
            created_at: "2026-12-27T09:40:00Z",
          },
        ]);
      }
      return envelope([]);
    });

    render(<PortfolioLifecycleWorkspace />);
    await waitFor(() => {
      expect(screen.getAllByText(/Q1 Paper Portfolio/i).length).toBeGreaterThan(0);
    });
    expect(screen.getAllByText(/ACTIVE_PAPER/i).length).toBeGreaterThan(0);
    expect(screen.getAllByText(/NSE:TCS/i).length).toBeGreaterThan(0);
    expect(screen.getAllByText(/HEALTHY/i).length).toBeGreaterThan(0);

    fireEvent.click(screen.getByRole("button", { name: /Approve Proposal/i }));
    await waitFor(() => {
      expect(screen.getByText(/Proposal 'Initial Deploy' is now APPROVED/i)).toBeTruthy();
    });
  });
});
