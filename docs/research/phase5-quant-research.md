# Phase 5: Quantitative Research, Validation & Strategy Optimization

## 1. Zero-Leakage & Reproducibility Architecture

All Phase 5 modules share deterministic in-memory execution (`BacktestingEngine.simulate_in_memory`) and persistent PostgreSQL tracking (`research_experiments`, `walk_forward_windows`, `optimization_trials`, `robustness_results`, `portfolio_research_runs`, `strategy_comparison_runs`) introduced in migration `0010_phase5_quant_research`.

### Durable Job Lifecycle, Cancellation & Recovery
- **Multi-Session Durability & DB Concurrency Admission:** Long-running walk-forward and optimization jobs commit `PENDING` (Accepted) atomically via `backend/research/job_runner.py`. On PostgreSQL, admission acquires `SELECT pg_advisory_xact_lock(5052026)` **before** counting active jobs or checking idempotency keys, and holds the advisory lock until the `PENDING` insert commits (or rolls back cleanly on rejection/error), preventing concurrent active-limit races even on an empty table. Jobs transition via independent committed SQLAlchemy sessions (`PENDING -> RUNNING -> CANCEL_REQUESTED -> CANCELLED / COMPLETED / FAILED`) and checkpoint every trial/window immediately.
- **Sync & Async Modes:** Both `SYNC` and `ASYNC` (HTTP `202 Accepted` with bounded local thread worker) execute via isolated sessions, checking committed cancellation state between every trial and walk-forward window. Sanitized failure messages are durably committed on errors without leaking secrets.
- **Terminal Integrity & Recovery:** Conditional database updates forbid cancelling or overwriting `COMPLETED`, `FAILED`, or `CANCELLED` experiments (`409 Conflict`). Abandoned `PENDING`/`RUNNING`/`CANCEL_REQUESTED` rows left behind after restarts are recovered cleanly via startup recovery and `POST /api/v1/research/experiments/recover`.

### Chronological Walk-Forward Validation
- **Modes:** `ROLLING` (fixed-length sliding training window) and `EXPANDING` (anchored start, growing training window).
- **Split Separation & Non-Overlapping OOS:** Strict ordering `train_end < val_start <= val_end < oos_start <= oos_end`, separated by configurable `purge_bars` and `embargo_bars`. When `step_bars < test_bars`, aggregate OOS evaluation deduplicates overlapping segments (`OVERLAPPING_DEDUPLICATED`) and reports exact `included_oos_periods`, `excluded_oos_overlap_bars`, and `excluded_oos_gap_bars` so zero bars or trades are double-counted (`enforce_non_overlapping_oos=True` rejects `step_bars < test_bars` upfront).
- **Causal Indicator Warm-Up:** When `warmup_bars > 0`, preceding price bars `[max(0, split_start - warmup_bars) : split_start]` are passed strictly as read-only lookback history (`eval_start_bar_index`), guaranteeing **zero trades and zero metrics** are recorded outside `[split_start : split_end]`.
- **Parameter Selection Isolation:** Out-of-sample test slices are **never evaluated during candidate selection**. Parameters are selected solely from training and validation scores, then scored once on the isolated OOS slice (`selection_used_oos = false`).

### Bounded Parameter Optimization & Recovery
- **Search Methods:** Deterministic `GRID` and seeded `RANDOM` (`numpy.random.default_rng(random_seed)`).
- **Safety Caps:** Pre-enumeration cardinality checking rejects parameter space explosions exceeding `max_trials` (bounded by `MAX_OPTIMIZATION_TRIALS_CAP`, default `200`, max `1000`). Invalid cross-parameter configurations (e.g., `fast_period >= slow_period`) are pruned using `StrategyRegistry` invariants before execution. No `eval`/`exec` is ever used.
- **Concurrency, Cancellation & Recovery:** Process-wide `ResearchConcurrencyGuard` bounds active research runs (`MAX_CONCURRENT_RESEARCH_JOBS`, default `2`). Long optimization runs check cooperative cancellation flags per trial (`POST /api/v1/research/experiments/{id}/cancel`), and `POST /api/v1/research/experiments/recover` safely reconciles interrupted `RUNNING`/`CANCEL_REQUESTED` experiments after restart.

---

## 2. Statistical Robustness, Overfitting & Explicit Limits

- **Monte Carlo Resampling (`monte-carlo`):** Resamples historical net trade PnLs and/or bar returns with replacement (`block_size=1` IID default, or circular moving-block resampling with `block_size > 1` to preserve local autocorrelation and volatility clustering), reporting return/drawdown quantiles (`p05`–`p95`) and empirical Risk-of-Ruin probabilities against a caller-specified drawdown floor.
- **Bootstrap Confidence Intervals (`bootstrap`):** Computes percentile intervals (`95%` default) for mean trade PnL, win rate, mean bar return, and annualized Sharpe.
- **Insufficient Sample Policy:** Minimum sample thresholds (`10` closed trades for trade Monte Carlo, `15` trades for trade Bootstrap, `20` bar returns for return simulations and Deflated Sharpe Ratio) are strictly enforced. When unmet, diagnostics mark `sufficient_sample = false` and output `"Unavailable"` rather than fabricating statistical precision.
- **Parameter Sensitivity & Overfitting Diagnostics:** Sweeps neighboring parameter points within `StrategyParameterSpec` bounds to detect sharp-peak fragility, compares IS vs OOS decay and walk-forward parameter stability, and computes an analytical **Deflated Sharpe Ratio (DSR)** adjusting for multiple testing, sample skewness, and excess kurtosis.
- **No Guarantees:** All Monte Carlo, Bootstrap, DSR, and sensitivity metrics are historical sample diagnostics under simplifying statistical assumptions and **never guarantee** future live or paper profitability.

---

## 3. Long-Only Portfolio Research, Execution Sensitivity & Balanced Ranking

- **Long-Only Bounded-Simplex Constraints:** Multi-sleeve optimization (`EQUAL_WEIGHT`, `INVERSE_VOLATILITY`, `MIN_VARIANCE`, `RISK_PARITY`, `MAX_SHARPE` via SciPy SLSQP, and all fallback paths) projects onto the exact Euclidean bounded simplex and rounds to exact $10^{-8}$ `Decimal` weights obeying `0 <= min_weight <= w_i <= max_weight <= 1` and `sum(w_i) = 1.00000000`. Margin, leverage, and short selling remain disabled; infeasible constraints fail closed.
- **Portfolio Data, Timeframe, Calendar & Currency Integrity:** Every multi-sleeve portfolio run (both `backtest_run_ids` and direct `sleeves`) enforces common currency by default or explicit persisted `AssetClass.FX` dataset conversion (`fx_dataset_by_currency` -> `target_currency` validated against explicit `InstrumentModel.base_currency` and `InstrumentModel.quote_currency` metadata added in migration `0011_fx_base_quote_currencies` — never inferred from symbol strings, never reversed, and never fabricated — with strict timestamp alignment), matching observation `timeframe`, matching `calendar_code` + timezone + `session_minutes_per_day`, strictly chronological non-duplicate timestamps, finite returns, inner-join alignment without zero-filling missing bars (`excluded_observations_count` and `common_observation_range` persisted), and frequency-derived annualization (marking annualized metrics `"Unavailable"` if frequency cannot be established reliably).
- **Execution Cost Provenance:** Sweep grids across slippage, fee multipliers, bid-ask spread, volume participation, and bar delay explicitly classify:
  - *Observed market data* (dataset version + SHA-256 checksum),
  - *User-configured assumptions* (bps, multiplier, delay),
  - *Estimated execution costs* (simulated drag), and
  - *Actual historical broker costs* (`Unavailable`).
- **Multi-Criteria Balanced Comparison:** Compares backtests across all 18 material assumptions (dataset checksum, timeframe, date range, capital, fee code & snapshot, slippage, spread, volume impact, delay, participation cap, execution dataset, session minutes, risk config, corporate actions, gap policy, execution model, risk-free rate), persisting an explicit `assumption_comparison_report`. Single-metric rankings are rejected, unavailable criteria never substitute zero or inflate scores, and ties favor complete criteria coverage.

---

## 4. Operational Readiness & Live Safety Clarification

- Passing Phase 0–5.5 CI checks confirms automated unit, end-to-end, frontend, Docker, and isolated PostgreSQL migration tests (`0001`–`0016`).
- Phase 5.5 adds immutable `StrategyVersionModel`, independent `ValidationRunModel` (`ReferenceVerifier` isolated from production quant imports), configurable `ResearchEligibilityEvaluator`, PBKDF2-SHA256 `X-Reviewer-Token` authorization with server-bound roles (`PORTFOLIO_MANAGER`, `RISK_REVIEWER`, `RESEARCH_OWNER`) preventing self-approval, immutable `PaperDeploymentSnapshotModel`, and PostgreSQL `0016` unforgeable `governance_internal.tx_audit_marks` transaction coupling.
- Local operator workstation provisioning (`.env` configuration, local non-test PostgreSQL instance initialization, and operator DR drills per `docs/operations/operational-runbook.md`) remains an explicit local manual verification step distinct from automated CI.
- `LIVE_TRADING_ENABLED` remains permanently `false` with zero broker SDKs or live execution paths.

---

## 5. Phase 5.3 Mathematical & Statistical Audit Summary

- **Complete Performance & Risk Metric Formulas:** `compute_backtest_metrics` implements and validates total compounded return (`total_return_pct`), calendar-span CAGR (`cagr_pct`), sample annualized volatility (`ddof=1`), excess-return annualized Sharpe & Sortino (`LPM_2` downside deviation against compounded `rf_period`), peak-to-trough max drawdown %, drawdown recovery duration, Calmar ratio, Decimal Recovery Factor (`net_pnl / max_drawdown_amount`), closed-trade win rate, profit factor, expectancy, and `compute_periods_per_year`. Extreme exponentiation overflows, zero variance, zero downside deviation, and insufficient sample counts fail cleanly to `None` / `"Unavailable"` rather than emitting `0`, `NaN`, or `Infinity`.
- **Walk-Forward Causal Warm-Up Parity:** `WalkForwardService` applies strictly causal pre-split lookback `[max(0, split_start - warmup_bars) : split_start]` symmetrically across rolling training windows (`train_start > 0`), validation slices, and OOS slices while forbidding trades before `eval_start_bar_index` and tracking non-simulatable 1-bar overlapping tails separately (`excluded_single_bar_segments`).
- **Bootstrap, Monte Carlo & Overfitting Safeguards:** Both Monte Carlo and Percentile Bootstrap support IID (`block_size=1`) and circular moving-block resampling (`block_size > 1`), compute sample lag-1 autocorrelation (`acf1`) with automatic persistence warnings when IID independence assumptions are violated, enforce Fail-Closed `"Unavailable"` when Deflated Sharpe Ratio higher-moment variance terms degenerate, and compute genuine Combinatorially Symmetric Cross-Validation Probability of Backtest Overfitting (**CSCV PBO**) across $\binom{S}{S/2}$ block combinations when supplied an aligned trial-by-period return matrix or linked to an optimization experiment with `2..MAX_OPTIMIZATION_TRIALS_CAP` completed trials (`>= 21` in-sample bars). Inside every CSCV split, trials with zero or near-zero return standard deviation (`<= std_tolerance`, default `1e-12`) in either IS or OOS are explicitly detected and excluded symmetrically from both selection and OOS ranking (never silently substituting `0.0`), failing closed to `"Unavailable"` whenever fewer than `2` eligible trials remain, and returning explicit `observation_requirements`, `assumptions`, `limitations`, and `eligibility_summary` payloads on both DSR and PBO results.
- **Portfolio Numerical Stability & Performance:** Covariance estimation projects negative sample eigenvalues to PSD symmetrically (`np.linalg.eigh`), records `covariance_diagnostics` (`is_psd_raw`, `min_eigenvalue_raw`, `condition_number`, `near_zero_variance_sleeves`, `regularization_applied`, `frobenius_repair_delta`, `ridge_epsilon_added`), computes scale-invariant Risk Parity (`sum((rc_share - 1/n)^2)`) & Min-Variance SLSQP objectives (`ftol=1e-12`), and applies `risk_free_rate` cleanly to portfolio Sharpe. Backtest simulation uses zero-copy `_CausalBarPrefixView` in `engine.py`, bounded tail lookbacks for `sma_crossover` and `bollinger_mean_reversion`, and tuple-verified `O(1)` incremental causal accumulators for recursive IIR strategies (`ema_crossover`, `rsi_threshold`, `macd_crossover`).

---

## 6. Phase 5.4 Independent Reference Validation, Tolerances & Reproducibility

- **Isolated Reference Layer (`tests/reference/quant_reference.py`):** Independently re-implements all performance ratios, compounded risk-free excess adjustments, Euler risk contributions, spectral PSD conditioning, Bailey–López de Prado DSR, and symmetric CSCV PBO without importing any production `backend.*` calculation code.
- **Annualization Conventions & Irregular Observations:** `cagr_pct` uses actual calendar time `(T_end - T_start) / 86400s` against `365.25` days/year, while `annualized_return_pct`, `annualized_volatility_pct`, `sharpe_ratio`, and `sortino_ratio` scale per-bar statistics using `compute_periods_per_year()` (`252` sessions/year × exchange `session_minutes_per_day / timeframe_minutes`). When bar spacing varies by `> 5x`, `compute_backtest_metrics()` emits an explicit irregular-interval diagnostic note rather than hiding frequency divergence.
- **Numerical Tolerances & Safety:** Accounting & weight allocations maintain exact `10^-8` `Decimal` precision (`sum(w_i) = 1.00000000`). Continuous float64 statistical metrics match independent reference implementations within `1e-6` relative tolerance (`1e-4` on SLSQP / quantized-DB portfolio covariance). Non-finite (`NaN`/`Inf`), non-positive initial capital, non-chronological timestamps, and compounding overflows fail safely via explicit `DomainValidationError` or `"Unavailable"` states.
- **Mathematical Correctness vs. Data Realism:** Independent verification proves that formulas, constraints, and seed-reproducible estimators behave as mathematically specified; it does **not** certify that synthetic CSV test data or historical EOD/OHLC feeds reflect future market regimes, slippage, or live fill liquidity.
