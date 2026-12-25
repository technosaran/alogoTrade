# Phase 7 — Advanced Quantitative Research Engine

## 1. Architecture Overview (Local-First Modular Monolith)

Phase 7 extends the existing Phase 0–6 research, backtesting, and PostgreSQL storage architecture without duplicating engines or introducing paid services, cloud databases, Redis, or live broker connections:

- **Core Orchestration**: `backend/research/evaluation.py` (`StrategyEvaluationService`) orchestrates existing deterministic engines (`BacktestingEngine`, `WalkForwardService`, `RobustnessAnalysisService`, `MarketRegimeService`, `ExecutionAnalysisService`) into one consolidated report persisted in PostgreSQL (`strategy_evaluation_reports` + `research_experiments`).
- **Causal Market Regimes**: `backend/research/regime.py` (`MarketRegimeService`, `classify_market_regimes`) classifies bars strictly causally (`bars[0..t]` only) into `TRENDING_UP`, `TRENDING_DOWN` (`TRENDING`), `SIDEWAYS`, `HIGH_VOLATILITY`, `LOW_VOLATILITY`, and composite states.
- **Persistence & Security**: Alembic migration `0017_phase7_research_engine` extends `research_experiments.experiment_type` (`MARKET_REGIME`, `STRATEGY_EVALUATION`), `robustness_results.analysis_type` (`MARKET_REGIME`), adds `strategy_evaluation_reports` with audit/reproducibility fields, and updates `public.grant_quant_runtime_privileges(target_role)` so `quant_app` holds least-privilege ACLs (`DELETE`/`TRUNCATE`/`TRIGGER` revoked).

All Phase 7 endpoints and outputs remain **strictly research-only**, never auto-promote or auto-deploy strategies, and keep `LIVE_TRADING_ENABLED = False`.

---

## 2. Quantitative Methodology & Statistical Assumptions

### A. Walk-Forward Optimization (`backend/research/walk_forward.py`)
- Supports **Rolling** and **Expanding** (anchored) windows across chronological `(train, val, oos)` splits separated by explicit `purge_bars` and `embargo_bars` plus causal `warmup_bars`.
- Accepts discrete `candidate_params_list` or `ParameterAxisSpec` (`axes` via `GRID` or seeded `RANDOM` search, bounded by `MAX_OPTIMIZATION_TRIALS_CAP`).
- Parameters are selected strictly from `train + val`; OOS segments remain completely frozen and unseen (`selection_used_oos = False`).
- Reports per-window and deduplicated non-overlapping aggregate OOS performance (`train_vs_oos_return_decay_pct`, `val_vs_oos_return_decay_pct`, `sharpe_degradation_pct`, `parameter_stability_ratio`, `parameter_drift_events`, stitched OOS return/trade/equity series).

### B. Monte Carlo & Tail-Risk Analysis (`backend/research/robustness.py`)
- Supports both randomized closed-trade PnL resampling (`FIXED_POSITION_ADDITIVE_PNL`) and compounded return resampling (`GEOMETRIC_COMPOUNDED_RETURNS`), IID (`block_size = 1`) or circular moving-block (`block_size > 1`), with lag-1 autocorrelation warnings.
- Computes reproducible (`np.random.default_rng(seed)`) percentiles (`p05`..`p95`, `mean`), **VaR 95% / 99%**, **Expected Shortfall / CVaR (95% & 99%)**, **loss distribution**, **`probability_drawdown_limit_breach`** (`P(max_drawdown >= drawdown_limit_pct)`), **`risk_of_ruin_probability`**, and **equity fan percentiles** (`equity_fan_series`).
- Minimum sample guards remain strict (`< 10` trades or `< 20` returns marked `"Unavailable"`).

### C. Parameter Sensitivity & Plateau Detection (`backend/research/robustness.py`)
- Evaluates 1D lines or 2D parameter grids (`secondary_parameter_name`, `secondary_candidate_values`) on `FULL_DATASET` or isolated `TRAIN_VAL_ONLY`.
- Computes immediate adjacent-grid neighbor comparisons (`neighbor_mean_score`, `neighbor_min_score`, `local_retention_ratio`, `cliff_drop_pct`), connected plateau clusters (`stable_regions`), **`isolated_peak_detected`**, **`plateau_classification`** (`BROAD_PLATEAU`, `MODERATE_REGION`, `FRAGILE_SLOPE`, `ISOLATED_PEAK`), and **heatmap matrices**.

### D. Statistical Overfitting & Profit Concentration (`backend/research/robustness.py`)
- **Profit Concentration**: Measures `top_1_trade_profit_share_pct`, `top_3_trades_profit_share_pct`, `profit_hhi`, monthly return concentration, and whether removing the top 1 or top 3 winning trades renders the strategy unprofitable (`strategy_turns_unprofitable_without_top_1`).
- **Multiple-Testing Bias ($N_{\text{eff}}$)**: Adjusts Sharpe t-statistics using average pairwise trial return correlation ($N_{\text{eff}} = N / (1 + (N - 1)\max(0, \bar{\rho}))$) and reports Bonferroni 5% multiple-testing cutoffs alongside Bailey & López de Prado **Deflated Sharpe Ratio (DSR)** and **CSCV Probability of Backtest Overfitting (PBO)** with symmetric zero-variance trial exclusions.
- **Sample-Size Diagnostics**: Reports `trades_per_free_parameter`, `bars_per_free_parameter`, and sufficiency tiers (`ADEQUATE`, `BORDERLINE`, `INSUFFICIENT`).

### E. Market Regime Analysis (`backend/research/regime.py`)
- Causal Wilder **ADX (`trend_window`)** + directional indicators (`+DI`/`-DI`) + **Kaufman Efficiency Ratio** classify `TRENDING_UP`, `TRENDING_DOWN` (`TRENDING`), or `SIDEWAYS` using `[0..t]` only.
- Causal rolling realized volatility compared against its trailing/expanding causal median `[0..t]` classifies `HIGH_VOLATILITY` vs `LOW_VOLATILITY`.
- Produces regime-segmented cumulative return, annualized return, Sharpe, max drawdown, win rate, profit factor, transition counts, insufficient-sample warnings (`< 15` bars), and `single_regime_dependency_warning` (`> 75%` net profit concentrated in one minority regime).

---

## 3. API Endpoints (`/api/v1/research`)

- `POST /api/v1/research/regime-analysis`: Run standalone causal market regime attribution against a `backtest_run_id` or `(dataset_id, strategy_id, strategy_params)`.
- `POST /api/v1/research/evaluations`: Execute unified end-to-end Phase 7 strategy evaluation (`SYNC` or `ASYNC`, idempotent, cancellable) and persist `StrategyEvaluationReportModel`.
- `GET /api/v1/research/evaluations`: List persisted strategy evaluation reports (filterable by `strategy_id` and `classification`).
- `GET /api/v1/research/evaluations/{evaluation_id}`: Fetch complete consolidated evaluation report and child links.
- `POST /api/v1/research/evaluations/compare`: Compare 2 to 10 evaluation reports side-by-side across assumption matching, WF OOS, plateau stability, tail risk, and regime dependence.
- Extended existing endpoints:
  - `POST /api/v1/research/walk-forward` now accepts `axes`, `search_method`, `max_trials`.
  - `POST /api/v1/research/robustness/sensitivity` now accepts `secondary_parameter_name`, `secondary_candidate_values`, `evaluation_scope`, `train_val_ratio`.
  - `POST /api/v1/research/robustness/monte-carlo` now accepts `source_experiment_id` and `drawdown_limit_pct`.
  - `POST /api/v1/research/robustness/bootstrap` now accepts `source_experiment_id` and `idempotency_key`.

---

## 4. Documented Assessment Rules & Limitations

Unified evaluations assign one non-promotional research classification:
- `FRAGILE_OVERFIT_RISK`: Any robustness/OOS/cost/overfitting/peak-isolation gate failed (regardless of high historical return).
- `INSUFFICIENT_EVIDENCE`: Sample size (`< 15` trades / `< 30` bars) or statistical modules are unavailable.
- `MODERATE_CAUTION`: Non-critical warnings remain (e.g., borderline sample size or single-regime profit dependency).
- `ROBUST_EVIDENCE`: All 8 documented statistical, cost, OOS, drawdown, and regime checks passed.

### Known Quantitative Limitations
- All simulations run on historical OHLCV bar data (`local_csv` or delayed EOD), which omits Level-2 order book dynamics and intrabar microstructure unless sub-bar datasets are supplied.
- Circular block bootstrap and Monte Carlo assume approximate regime stationarity over resampled blocks.
- Effective independent trial shrinkage ($N_{\text{eff}}$) requires a multi-trial aligned return matrix; single-run requests without `trial_return_matrix` or optimization linkage conservatively report raw trial counts.
