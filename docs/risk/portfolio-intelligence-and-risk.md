# Phase 9 — Portfolio Intelligence & Advanced Risk Management

## Architecture Overview
Phase 9 builds unified portfolio intelligence, statistical risk modeling, correlation/diversification diagnostics, configurable portfolio risk limits, stress testing, and risk attribution on top of the existing Phase 0–8 double-entry ledger, OMS, corporate-action accounting, and PostgreSQL 16 storage layers.

### Non-Negotiable Safety & Mathematical Policies
- **Long-only, cash-settled, 1× exposure:** `max_gross_exposure_pct` is database-constrained to `<= 1.0`. No leverage, margin, short selling, or live broker routing (`LIVE_TRADING_ENABLED=false`).
- **Observational risk posture:** Portfolio risk analytics and limit evaluations **never** silently alter orders or holdings.
- **Zero fabricated data:** Missing mark-to-market bars, stale prices, insufficient return observations (`< min_observations`), zero-variance return series, missing explicit sector metadata (`UNCLASSIFIED`), and foreign-currency mismatches fail closed as `None` / `UNAVAILABLE` with explicit warnings—never substituted with `0` or synthetic prices.
- **Point-in-time reconstruction:** Historical `as_of_utc` analytics reconstruct cash, fills, splits, and rights actions strictly `<= as_of_utc` using ledger/order/bar history and never incorporate future observations.

## Mathematical Definitions & Assumptions
- **Historical & Annualized Volatility:** Sample standard deviation $s = \sqrt{\frac{1}{N-1}\sum (r_i - \bar{r})^2}$; annualized volatility $s \cdot \sqrt{P}$ using verified `compute_periods_per_year()` exchange session bars per year.
- **Downside Deviation:** Full-sample semi-deviation below the period risk-free Minimum Acceptable Return ($\text{MAR}$): $\sigma_D = \sqrt{\frac{1}{N}\sum \min(0, r_i - r_f)^2}$.
- **Sharpe & Sortino Ratios:** Excess annualized return over annualized volatility or annualized downside deviation; marked `Unavailable` when denominator $\le 10^{-12}$.
- **Value at Risk (VaR) & CVaR:** Expressed as positive loss magnitude at tail $\alpha = 1 - \text{confidence}$.
  - *Historical VaR:* Empirical quantile $-q_{\alpha}(r)$ using `"lower"` empirical quantile.
  - *Expected Shortfall (CVaR):* Mean loss across observations $\le q_{\alpha}(r)$, guaranteeing $\text{CVaR} \ge \text{Historical VaR}$.
  - *Parametric VaR:* $-(\bar{r} + z_{\alpha} s)$, flagged with empirical skewness & excess kurtosis normality warnings when $|\text{skew}| > 0.5$ or $\text{excess kurtosis} > 1.0$.
- **Correlation & Hidden Concentration:** Pairwise correlations inner-join exact common timestamps across compatible exchange calendars/timezones. Effective uncorrelated bets $N_{\text{eff}} = 1 / \sum p_k^2$ uses correlation matrix eigenvalue shares alongside the Diversification Ratio $\frac{\sum w_i \sigma_i}{\sigma_p}$.
- **Euler Volatility Risk Attribution:** Marginal Risk Contribution $\text{MRC}_i = (\Sigma w)_i / \sigma_p$ and Component Volatility $\text{CC}_i = w_i \cdot \text{MRC}_i$ satisfy $\sum_i \text{CC}_i = \sigma_p$.

## Database Tables & Security (Migration `0021_phase9_portfolio_risk`)
- `instruments`: Added optional explicit `sector` and `industry` classification columns.
- `portfolio_risk_limits`: Per-account configurable warning & breach limits with versioned audit logging (`audit_events`).
- `portfolio_risk_breaches`, `portfolio_risk_snapshots`, `stress_scenario_runs`: Protected by PostgreSQL `BEFORE UPDATE OR DELETE` and `BEFORE TRUNCATE` immutability triggers (`prevent_phase3_audit_mutation`, `prevent_phase3_audit_truncate`) and restricted in `grant_quant_runtime_privileges()` so `quant_app` holds strictly `SELECT, INSERT`.
