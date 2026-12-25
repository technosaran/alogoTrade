import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { GovernanceWorkspace } from "@/components/governance-workspace";

describe("GovernanceWorkspace (Phase 5.5)", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it("captures version, evaluates eligibility, records human approval, and shows separated monitoring", async () => {
    const jsonOk = (data: unknown) =>
      new Response(
        JSON.stringify({
          success: true,
          data,
          error: null,
          meta: { request_id: "gov-ui", timestamp: "2026-12-24T00:00:00Z", version: "0.1.0" },
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );

    const versionItem = {
      id: "11111111-1111-1111-1111-111111111111",
      strategy_id: "sma_crossover",
      version_number: 1,
      version_tag: "v1-1.0.0-abc12345",
      config_hash_sha256: "a".repeat(64),
      strategy_source_ref: "SmaCrossoverStrategy@1.0.0",
      strategy_code_version: "1.0.0",
      parameters: { fast_period: 2, slow_period: 5 },
      instrument_universe: [{ symbol: "INFY", exchange: "NSE" }],
      market_region: "INDIA",
      timeframe: "1d",
      indicator_config: {},
      entry_rules: "Fast > Slow",
      exit_rules: "Fast < Slow",
      position_sizing_rule: "1x",
      risk_constraints_rule: "Long only",
      risk_config: {},
      backtest_run_id: "22222222-2222-2222-2222-222222222222",
      walk_forward_experiment_id: "33333333-3333-3333-3333-333333333333",
      monte_carlo_experiment_id: null,
      bootstrap_experiment_id: null,
      overfitting_experiment_id: null,
      sensitivity_experiment_id: null,
      dataset_id: "44444444-4444-4444-4444-444444444444",
      dataset_version: 1,
      dataset_checksum_sha256: "b".repeat(64),
      data_provenance: {},
      calendar_code: "NSE_CASH",
      calendar_verification_status: "USER_ATTESTED",
      calendar_provenance: {},
      fee_schedule_code: "IN_NSE_EQ_DELIVERY_EST_2026",
      slippage_bps: "5",
      execution_assumptions: {},
      is_locked: true,
      lifecycle_status: "ELIGIBLE_FOR_REVIEW",
      created_by: "saran",
      created_at: "2026-12-24T00:00:00Z",
    };

    const promoItem = {
      id: "55555555-5555-5555-5555-555555555555",
      strategy_version_id: versionItem.id,
      current_state: "ELIGIBLE_FOR_REVIEW",
      eligibility_status: "REVIEW_REQUIRED",
      eligibility_policy: {},
      eligibility_report: {
        overall_status: "REVIEW_REQUIRED",
        evaluated_at: "2026-12-24T00:00:00Z",
        checks: [
          {
            code: "walk_forward_validation",
            category: "VALIDATION",
            status: "PASS",
            summary: "Walk-forward verified.",
            evidence: {},
          },
        ],
        blockers: [],
        warnings: ["Manual calendar warning"],
        summary: { passed_count: 1, review_required_count: 1, blocked_count: 0 },
        disclaimer: "Historical metrics do not guarantee future returns.",
      },
      reviewer_id: null,
      reviewer_role: null,
      approval_timestamp: null,
      approval_decision: null,
      approval_notes: null,
      rejection_reason: null,
      validation_evidence: {},
      approved_risk_config: null,
      created_at: "2026-12-24T00:00:00Z",
      updated_at: "2026-12-24T00:00:00Z",
    };

    const snapItem = {
      id: "66666666-6666-6666-6666-666666666666",
      snapshot_version: 1,
      strategy_version_id: versionItem.id,
      promotion_id: promoItem.id,
      paper_session_id: "77777777-7777-7777-7777-777777777777",
      account_id: "88888888-8888-8888-8888-888888888888",
      instrument_id: "99999999-9999-9999-9999-999999999999",
      instrument_universe: [{ symbol: "INFY" }],
      parameters: { fast_period: 2, slow_period: 5 },
      risk_config: {},
      starting_paper_capital: "100000.00",
      calendar_code: "NSE_CASH",
      calendar_verification_status: "USER_ATTESTED",
      fee_schedule_code: "IN_NSE_EQ_DELIVERY_EST_2026",
      execution_assumptions: {},
      dataset_id: versionItem.dataset_id,
      dataset_version: 1,
      dataset_checksum_sha256: "b".repeat(64),
      session_config: {},
      snapshot_checksum_sha256: "c".repeat(64),
      deployment_status: "ACTIVE",
      approved_by: "saran",
      approved_at: "2026-12-24T00:00:00Z",
      created_at: "2026-12-24T00:00:00Z",
      updated_at: "2026-12-24T00:00:00Z",
    };

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/research/backtests")) {
        return jsonOk([
          {
            id: versionItem.backtest_run_id,
            strategy_id: "sma_crossover",
            timeframe: "1d",
          },
        ]);
      }
      if (url.includes("/research/experiments")) return jsonOk([]);
      if (url.includes("/portfolio/accounts")) {
        return jsonOk([
          {
            account_id: snapItem.account_id,
            name: "PaperAcct",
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
      if (url.includes("/risk/policy")) {
        return jsonOk({
          max_order_notional: "100000",
          max_position_pct: "0.25",
          max_daily_loss: "10000",
          max_open_orders: 20,
          enforce_market_hours: false,
          allow_short_selling: false,
        });
      }
      if (url.includes("/governance/versions") && url.endsWith("/validate")) {
        return jsonOk({
          id: "77777777-1111-1111-1111-111111111111",
          strategy_version_id: versionItem.id,
          strategy_id: "sma_crossover",
          version_number: 1,
          config_hash_sha256: versionItem.config_hash_sha256,
          backtest_run_id: versionItem.backtest_run_id,
          dataset_id: versionItem.dataset_id,
          dataset_checksum_sha256: versionItem.dataset_checksum_sha256,
          quant_engine_version: "backtest-engine-2.2.0",
          reference_validation_version: "phase54-ref-1.0.0",
          test_suite_id: "phase54_independent_reference_suite",
          tolerance_profile: {},
          validation_status: "PASSED",
          failed_check_count: 0,
          total_check_count: 7,
          results_summary: {},
          failure_reason: null,
          validated_by: "saran",
          validation_timestamp: "2026-12-24T00:00:00Z",
          invalidated_reason: null,
          invalidated_at: null,
          created_at: "2026-12-24T00:00:00Z",
        });
      }
      if (url.includes("/governance/validations")) {
        return jsonOk([
          {
            id: "77777777-1111-1111-1111-111111111111",
            strategy_version_id: versionItem.id,
            strategy_id: "sma_crossover",
            version_number: 1,
            config_hash_sha256: versionItem.config_hash_sha256,
            backtest_run_id: versionItem.backtest_run_id,
            dataset_id: versionItem.dataset_id,
            dataset_checksum_sha256: versionItem.dataset_checksum_sha256,
            quant_engine_version: "backtest-engine-2.2.0",
            reference_validation_version: "phase54-ref-1.0.0",
            test_suite_id: "phase54_independent_reference_suite",
            tolerance_profile: {},
            validation_status: "PASSED",
            failed_check_count: 0,
            total_check_count: 7,
            results_summary: {},
            failure_reason: null,
            validated_by: "saran",
            validation_timestamp: "2026-12-24T00:00:00Z",
            invalidated_reason: null,
            invalidated_at: null,
            created_at: "2026-12-24T00:00:00Z",
          },
        ]);
      }
      if (url.includes("/governance/versions") && (!init?.method || init.method === "GET")) {
        return jsonOk([versionItem]);
      }
      if (url.includes("/governance/promotions") && url.endsWith("/evaluate")) {
        return jsonOk(promoItem);
      }
      if (url.includes("/governance/promotions") && url.endsWith("/review")) {
        const parsedBody = JSON.parse(String(init?.body ?? "{}"));
        expect(parsedBody).not.toHaveProperty("reviewer_id");
        expect(parsedBody).not.toHaveProperty("reviewer_role");
        return jsonOk({
          promotion: {
            ...promoItem,
            current_state: "APPROVED_FOR_PAPER",
            reviewer_id: "saran",
            reviewer_role: "PORTFOLIO_MANAGER",
          },
          snapshot: snapItem,
        });
      }
      if (url.includes("/governance/promotions")) return jsonOk([promoItem]);
      if (url.includes("/monitoring")) {
        return jsonOk({
          snapshot_id: snapItem.id,
          snapshot_version: 1,
          strategy_version_id: versionItem.id,
          promotion_id: promoItem.id,
          strategy_id: "sma_crossover",
          version_tag: versionItem.version_tag,
          lifecycle_state: "PAPER_ACTIVE",
          deployment_status: "ACTIVE",
          paper_session_id: snapItem.paper_session_id,
          paper_session_status: "RUNNING",
          simulated_only: true,
          backtest_performance: {
            label: "Historical Backtest Research",
            backtest_run_id: versionItem.backtest_run_id,
            total_return_pct: "8.25",
            sharpe_ratio: "1.40",
            max_drawdown_pct: "4.10",
          },
          out_of_sample_performance: {
            label: "Walk-Forward Out-of-Sample Research",
            walk_forward_experiment_id: versionItem.walk_forward_experiment_id,
            oos_compounded_return_pct: "5.12",
            mean_oos_sharpe: "1.15",
            windows_count: 3,
          },
          paper_performance: {
            label: "Simulated Paper Execution Monitoring",
            account_id: snapItem.account_id,
            base_currency: "INR",
            starting_paper_capital: "100000.00",
            current_paper_equity: "101250.00",
            cash_balance: "101250.00",
            reserved_cash: "0",
            available_cash: "101250.00",
            position_quantity: "0",
            market_value: "0",
            realized_pnl: "1250.00",
            unrealized_pnl: "0",
            drawdown_pct: "0.00",
            gross_exposure_pct: "0.00",
            orders_count: 2,
            fills_count: 2,
            processed_bars_count: 5,
            last_processed_bar_ts: "2026-12-24T09:15:00Z",
          },
          operational_health: {
            reconciliation_status: "BALANCED",
            reconciliation_discrepancies: 0,
            data_quality_status: "VALID",
            calendar_verification_status: "USER_ATTESTED",
            risk_breaches_count: 0,
            recent_risk_breaches: [],
          },
        });
      }
      if (url.includes("/governance/deployments")) return jsonOk([snapItem]);
      if (url.includes("/governance/audit-events")) {
        return jsonOk([
          {
            id: 1,
            promotion_id: promoItem.id,
            strategy_version_id: versionItem.id,
            from_state: null,
            to_state: "DRAFT",
            action: "VERSION_CREATED",
            actor: "saran",
            request_id: "gov-1",
            reason: "Frozen version",
            evidence: {},
            occurred_at: "2026-12-24T00:00:00Z",
          },
        ]);
      }
      return jsonOk({});
    });

    render(<GovernanceWorkspace />);

    await waitFor(() => {
      expect(screen.getByText(/SIMULATED PAPER TRADING GOVERNANCE ONLY/i)).toBeInTheDocument();
      expect(screen.getByText(/Historical Backtest \(Research\)/i)).toBeInTheDocument();
      expect(screen.getByText(/Walk-Forward OOS \(Research\)/i)).toBeInTheDocument();
      expect(screen.getByText(/Simulated Paper Performance/i)).toBeInTheDocument();
      expect(screen.getByText(/Realized: 1250\.00/i)).toBeInTheDocument();
      expect(screen.getByText(/VERSION_CREATED/i)).toBeInTheDocument();
      expect(screen.getByText(/Val: PASSED \(7\/7\)/i)).toBeInTheDocument();
    });

    // Browser must never trust or expose editable Created By, Reviewer ID or Reviewer Role inputs
    expect(screen.queryByLabelText(/Created By/i)).not.toBeInTheDocument();
    expect(screen.queryByLabelText(/Reviewer ID/i)).not.toBeInTheDocument();
    expect(screen.queryByLabelText(/Reviewer Role/i)).not.toBeInTheDocument();

    // Token is held only in memory (not stored in localStorage/sessionStorage)
    const tokenInput = screen.getByLabelText(/Reviewer Token/i);
    fireEvent.change(tokenInput, { target: { value: "local-secret-token" } });

    fireEvent.click(screen.getByText(/Run Independent Validation/i));
    await waitFor(() => {
      expect(screen.getByText(/Independent validation PASSED/i)).toBeInTheDocument();
    });

    fireEvent.click(screen.getByText(/Evaluate Research Eligibility/i));
    await waitFor(() => {
      expect(screen.getByText(/Gate Result: REVIEW_REQUIRED/i)).toBeInTheDocument();
    });

    fireEvent.click(screen.getByText(/Approve for Simulated Paper/i));
    await waitFor(() => {
      expect(screen.getByText(/Authenticated review by saran recorded/i)).toBeInTheDocument();
    });
    expect(window.localStorage.length).toBe(0);
    expect(window.sessionStorage.length).toBe(0);
  });
});
