"""Phase 5 robustness, Monte Carlo, bootstrap, sensitivity, and overfitting diagnostics."""

from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal
import hashlib
import itertools
import json
import math
import uuid

import numpy as np
from scipy import stats
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.backtesting.engine import BacktestingEngine, BacktestRiskConfig, CorporateActionSpec
from backend.backtesting.metrics import compute_periods_per_year
from backend.core.config import Settings, get_settings
from backend.core.exceptions import ConflictError, DomainValidationError, ResourceNotFoundError
from backend.core.money import ZERO, format_decimal, round_money
from backend.monitoring.audit import AuditService
from backend.research.context_loader import (
    OBJECTIVE_METRICS,
    ResearchConcurrencyGuard,
    canonical_params_hash,
    extract_ca_provenance_for_research,
    extract_objective_score,
    load_simulation_context,
    serialize_json_value,
    serialize_metrics,
)
from backend.storage.models.phase5_research import (
    OptimizationTrialModel,
    ResearchExperimentModel,
    RobustnessResultModel,
    WalkForwardWindowModel,
)
from backend.storage.models.research import (
    BacktestEquityPointModel,
    BacktestRunModel,
    BacktestTradeModel,
)
from backend.strategies.registry import StrategyRegistry

MIN_MONTE_CARLO_TRADES = 10
MIN_BOOTSTRAP_TRADES = 15
MIN_BOOTSTRAP_RETURNS = 20
MIN_DSR_OBSERVATIONS = 20
MIN_PBO_OBSERVATIONS = 20
MIN_PBO_ELIGIBLE_TRIALS = 2
DEFAULT_PBO_STD_TOLERANCE = 1e-12


def _compute_path_drawdowns_and_ruin(
    paths: np.ndarray,
    initial_capital: float,
    ruin_equity_floor: float,
) -> tuple[np.ndarray, np.ndarray, float]:
    """Compute terminal return %, max drawdown %, and ruin fraction across equity paths."""
    initial_col = np.full((paths.shape[0], 1), initial_capital, dtype=float)
    full_paths = np.concatenate([initial_col, paths], axis=1)
    running_peaks = np.maximum.accumulate(full_paths, axis=1)
    drawdowns = np.where(
        running_peaks > 0.0,
        np.clip((running_peaks - full_paths) / running_peaks, 0.0, 1.0),
        1.0,
    )
    max_dd_pct = np.max(drawdowns, axis=1) * 100.0
    terminal_ret_pct = ((full_paths[:, -1] - initial_capital) / initial_capital) * 100.0
    ruined = np.any(full_paths <= ruin_equity_floor, axis=1)
    ruin_prob = float(np.mean(ruined))
    return terminal_ret_pct, max_dd_pct, ruin_prob


def _resample_series_matrix(
    arr: np.ndarray,
    *,
    num_draws: int,
    block_size: int,
    rng: np.random.Generator,
) -> np.ndarray:
    """Resample IID (block_size=1) or circular moving blocks (block_size>1) deterministically."""
    n = len(arr)
    if block_size <= 1:
        idx_mat = rng.integers(0, n, size=(num_draws, n))
        return arr[idx_mat]
    if block_size > n:
        raise DomainValidationError(
            f"block_size ({block_size}) cannot exceed available sample length ({n})."
        )
    num_blocks = math.ceil(n / block_size)
    starts = rng.integers(0, n, size=(num_draws, num_blocks))
    offsets = np.arange(block_size)
    block_indices = (starts[:, :, None] + offsets[None, None, :]) % n
    flattened = block_indices.reshape(num_draws, num_blocks * block_size)[:, :n]
    return arr[flattened]


def _compute_lag1_autocorr(arr: np.ndarray) -> float | None:
    """Compute sample lag-1 autocorrelation when length >= 10 and variance > 0."""
    if len(arr) < 10:
        return None
    x0 = arr[:-1]
    x1 = arr[1:]
    s0 = float(np.std(x0, ddof=1))
    s1 = float(np.std(x1, ddof=1))
    if s0 <= 1e-12 or s1 <= 1e-12:
        return None
    c = float(np.corrcoef(x0, x1)[0, 1])
    return c if math.isfinite(c) else None


def _percentiles_dict(values: np.ndarray) -> dict[str, str]:
    """Compute standard distribution quantiles as formatted Decimal strings."""
    if len(values) == 0 or not np.all(np.isfinite(values)):
        raise DomainValidationError("Simulation values contain empty or non-finite entries.")
    return {
        "p05": format_decimal(round_money(Decimal(str(float(np.percentile(values, 5)))))),
        "p25": format_decimal(round_money(Decimal(str(float(np.percentile(values, 25)))))),
        "p50": format_decimal(round_money(Decimal(str(float(np.percentile(values, 50)))))),
        "p75": format_decimal(round_money(Decimal(str(float(np.percentile(values, 75)))))),
        "p95": format_decimal(round_money(Decimal(str(float(np.percentile(values, 95)))))),
        "mean": format_decimal(round_money(Decimal(str(float(np.mean(values)))))),
    }


def _compute_tail_risk_summary(
    ret_dist: np.ndarray,
    dd_dist: np.ndarray,
    drawdown_limit_pct: float,
) -> dict[str, object]:
    """Compute VaR, Expected Shortfall (CVaR), loss probabilities, and drawdown breach risk."""
    if len(ret_dist) == 0 or len(dd_dist) == 0:
        return {"status": "Unavailable"}
    var95 = float(np.percentile(ret_dist, 5.0))
    var99 = float(np.percentile(ret_dist, 1.0))
    tail95_ret = ret_dist[ret_dist <= var95]
    tail99_ret = ret_dist[ret_dist <= var99]
    es95_ret = float(np.mean(tail95_ret)) if len(tail95_ret) > 0 else var95
    es99_ret = float(np.mean(tail99_ret)) if len(tail99_ret) > 0 else var99

    dd95 = float(np.percentile(dd_dist, 95.0))
    dd99 = float(np.percentile(dd_dist, 99.0))
    tail95_dd = dd_dist[dd_dist >= dd95]
    tail99_dd = dd_dist[dd_dist >= dd99]
    es95_dd = float(np.mean(tail95_dd)) if len(tail95_dd) > 0 else dd95
    es99_dd = float(np.mean(tail99_dd)) if len(tail99_dd) > 0 else dd99

    losses = np.maximum(-ret_dist, 0.0)
    breach_prob = float(np.mean(dd_dist >= drawdown_limit_pct))
    loss_prob = float(np.mean(ret_dist < 0.0))
    return {
        "var_95_return_pct": format_decimal(round_money(Decimal(str(var95)))),
        "var_99_return_pct": format_decimal(round_money(Decimal(str(var99)))),
        "expected_shortfall_95_return_pct": format_decimal(round_money(Decimal(str(es95_ret)))),
        "expected_shortfall_99_return_pct": format_decimal(round_money(Decimal(str(es99_ret)))),
        "expected_shortfall_95_max_drawdown_pct": format_decimal(
            round_money(Decimal(str(es95_dd)))
        ),
        "expected_shortfall_99_max_drawdown_pct": format_decimal(
            round_money(Decimal(str(es99_dd)))
        ),
        "drawdown_limit_pct": format_decimal(round_money(Decimal(str(drawdown_limit_pct)))),
        "probability_drawdown_limit_breach": format_decimal(round_money(Decimal(str(breach_prob)))),
        "probability_net_loss": format_decimal(round_money(Decimal(str(loss_prob)))),
        "loss_pct_distribution": _percentiles_dict(losses),
    }


def _compute_equity_fan(
    sample_paths: np.ndarray | None,
    initial_capital: float,
    *,
    max_points: int = 24,
) -> list[dict[str, object]]:
    """Summarize simulated equity envelope quantiles along steps for visualization."""
    if sample_paths is None or sample_paths.ndim != 2 or sample_paths.shape[1] == 0:
        return []
    n_steps = sample_paths.shape[1]
    raw_idx = np.unique(np.linspace(0, n_steps - 1, num=min(max_points, n_steps), dtype=int))
    fan: list[dict[str, object]] = [
        {
            "step": 0,
            "p05": format_decimal(round_money(Decimal(str(initial_capital)))),
            "p25": format_decimal(round_money(Decimal(str(initial_capital)))),
            "p50": format_decimal(round_money(Decimal(str(initial_capital)))),
            "p75": format_decimal(round_money(Decimal(str(initial_capital)))),
            "p95": format_decimal(round_money(Decimal(str(initial_capital)))),
        }
    ]
    for col_idx in raw_idx:
        col = sample_paths[:, int(col_idx)]
        fan.append(
            {
                "step": int(col_idx) + 1,
                "p05": format_decimal(round_money(Decimal(str(float(np.percentile(col, 5)))))),
                "p25": format_decimal(round_money(Decimal(str(float(np.percentile(col, 25)))))),
                "p50": format_decimal(round_money(Decimal(str(float(np.percentile(col, 50)))))),
                "p75": format_decimal(round_money(Decimal(str(float(np.percentile(col, 75)))))),
                "p95": format_decimal(round_money(Decimal(str(float(np.percentile(col, 95)))))),
            }
        )
    return fan


def _compute_profit_concentration(
    trade_pnls: Sequence[float],
    *,
    trade_timestamps: Sequence[datetime] | None = None,
    initial_capital: float = 100_000.0,
) -> dict[str, object]:
    """Measure profit reliance on outlier trades and concentrated calendar periods."""
    n_trades = len(trade_pnls)
    if n_trades < 3:
        return {
            "status": "Unavailable",
            "reason": f"Profit concentration requires >= 3 closed trades (got {n_trades}).",
            "trades_count": n_trades,
            "profit_concentration_warning": False,
        }

    pnls_sorted = sorted((float(x) for x in trade_pnls), reverse=True)
    total_net = float(sum(pnls_sorted))
    wins = [x for x in pnls_sorted if x > 0.0]
    gross_profit = float(sum(wins))
    gross_loss = float(sum(-x for x in pnls_sorted if x < 0.0))

    if gross_profit <= 1e-12:
        return {
            "status": "Unavailable",
            "reason": "Zero positive winning trades observed; profit concentration undefined.",
            "trades_count": n_trades,
            "net_pnl": format_decimal(round_money(Decimal(str(total_net)))),
            "profit_concentration_warning": True,
        }

    denom = total_net if total_net > 1e-9 else gross_profit
    share_basis = "NET_PROFIT" if total_net > 1e-9 else "GROSS_WINNING_PROFIT"
    top_1 = pnls_sorted[0]
    top_3 = sum(pnls_sorted[:3])
    top_5 = sum(pnls_sorted[: min(5, n_trades)])
    k_10 = max(1, math.ceil(0.10 * n_trades))
    top_10pct = sum(pnls_sorted[:k_10])

    ex_1_net = total_net - top_1
    ex_3_net = total_net - top_3
    wins_shares = [w / gross_profit for w in wins]
    profit_hhi = float(sum(s * s for s in wins_shares))

    pf_ex_1: str = "Unavailable"
    if gross_loss > 1e-12:
        pf_ex_1 = format_decimal(
            round_money(Decimal(str(max(0.0, gross_profit - max(0.0, top_1)) / gross_loss)))
        )

    top_period_share: str = "Unavailable"
    positive_periods_frac: str = "Unavailable"
    if trade_timestamps and len(trade_timestamps) == n_trades:
        by_month: dict[str, float] = {}
        for ts, pnl_v in zip(trade_timestamps, trade_pnls, strict=True):
            mk = ts.strftime("%Y-%m")
            by_month[mk] = by_month.get(mk, 0.0) + float(pnl_v)
        if by_month:
            max_m = max(by_month.values())
            pos_m = sum(1 for v in by_month.values() if v > 0.0)
            positive_periods_frac = format_decimal(round_money(Decimal(str(pos_m / len(by_month)))))
            if total_net > 1e-9:
                top_period_share = format_decimal(
                    round_money(Decimal(str((max_m / total_net) * 100.0)))
                )

    top_1_pct = (top_1 / denom) * 100.0
    top_3_pct = (top_3 / denom) * 100.0
    top_5_pct = (top_5 / denom) * 100.0
    top_10_pct = (top_10pct / denom) * 100.0
    ret_ex_1_pct = (ex_1_net / initial_capital) * 100.0 if initial_capital > 0.0 else 0.0

    turns_neg_1 = total_net > 0.0 and ex_1_net <= 0.0
    turns_neg_3 = total_net > 0.0 and ex_3_net <= 0.0
    conc_warn = (
        turns_neg_1
        or (top_1_pct > 50.0 and total_net > 0.0)
        or (profit_hhi > 0.40 and len(wins) >= 3)
    )
    return {
        "status": "COMPUTED",
        "trades_count": n_trades,
        "winning_trades_count": len(wins),
        "share_denominator_basis": share_basis,
        "top_1_trade_profit_share_pct": format_decimal(round_money(Decimal(str(top_1_pct)))),
        "top_3_trades_profit_share_pct": format_decimal(round_money(Decimal(str(top_3_pct)))),
        "top_5_trades_profit_share_pct": format_decimal(round_money(Decimal(str(top_5_pct)))),
        "top_10pct_trades_profit_share_pct": format_decimal(round_money(Decimal(str(top_10_pct)))),
        "net_pnl_ex_top_1": format_decimal(round_money(Decimal(str(ex_1_net)))),
        "net_pnl_ex_top_3": format_decimal(round_money(Decimal(str(ex_3_net)))),
        "return_ex_top_1_pct": format_decimal(round_money(Decimal(str(ret_ex_1_pct)))),
        "profit_factor_ex_top_1": pf_ex_1,
        "strategy_turns_unprofitable_without_top_1": turns_neg_1,
        "strategy_turns_unprofitable_without_top_3": turns_neg_3,
        "profit_hhi": format_decimal(round_money(Decimal(str(profit_hhi)))),
        "top_period_profit_share_pct": top_period_share,
        "positive_periods_fraction": positive_periods_frac,
        "profit_concentration_warning": conc_warn,
    }


def _compute_multiple_testing_diagnostics(
    returns: np.ndarray,
    *,
    num_trials: int,
    periods_per_year: float | None,
    risk_free_rate: float = 0.0,
    trial_matrix: np.ndarray | None = None,
) -> dict[str, object]:
    """Estimate effective independent trials N_eff and multiple-testing Sharpe t-haircuts."""
    n_obs = len(returns)
    if n_obs < MIN_DSR_OBSERVATIONS or periods_per_year is None:
        return {
            "status": "Unavailable",
            "reason": (
                f"Requires >= {MIN_DSR_OBSERVATIONS} observations and verified annualization "
                f"(got obs={n_obs})."
            ),
            "effective_independent_trials": num_trials,
        }
    std = float(np.std(returns, ddof=1))
    if std <= DEFAULT_PBO_STD_TOLERANCE:
        return {
            "status": "Unavailable",
            "reason": "Near-zero return variance; Sharpe t-statistic undefined.",
            "effective_independent_trials": num_trials,
        }

    mean_r = float(np.mean(returns))
    rf_period = ((1.0 + risk_free_rate) ** (1.0 / periods_per_year)) - 1.0
    sr_non_ann = (mean_r - rf_period) / std
    raw_t_stat = sr_non_ann * math.sqrt(float(n_obs))
    raw_p_value = 2.0 * float(stats.norm.sf(abs(raw_t_stat)))

    avg_corr: float | None = None
    n_eff = max(1, int(num_trials))
    if trial_matrix is not None and trial_matrix.shape[0] >= 2 and trial_matrix.shape[1] >= 5:
        stds = np.std(trial_matrix, axis=1, ddof=1)
        valid_rows = np.flatnonzero(stds > DEFAULT_PBO_STD_TOLERANCE)
        if len(valid_rows) >= 2:
            sub = trial_matrix[valid_rows]
            with np.errstate(invalid="ignore", divide="ignore"):
                cmat = np.corrcoef(sub)
            k = len(valid_rows)
            mask_off = ~np.eye(k, dtype=bool)
            off_vals = cmat[mask_off]
            off_vals = off_vals[np.isfinite(off_vals)]
            if len(off_vals) > 0:
                avg_corr = float(np.mean(off_vals))
                rho_pos = max(0.0, min(0.9999, avg_corr))
                n_eff = max(
                    1, min(num_trials, round(num_trials / (1.0 + (num_trials - 1) * rho_pos)))
                )

    bonf_p = min(1.0, raw_p_value * float(max(1, n_eff)))
    bonf_z_threshold = float(stats.norm.ppf(1.0 - (0.05 / (2.0 * float(max(1, n_eff))))))
    passes_bonferroni_5pct = abs(raw_t_stat) >= bonf_z_threshold
    return {
        "status": "COMPUTED",
        "raw_trials_count": int(num_trials),
        "effective_independent_trials": int(n_eff),
        "avg_trial_pairwise_correlation": format_decimal(round_money(Decimal(str(avg_corr))))
        if avg_corr is not None
        else "Unavailable",
        "raw_sharpe_t_stat": format_decimal(round_money(Decimal(str(raw_t_stat)))),
        "raw_two_sided_p_value": format_decimal(round_money(Decimal(str(raw_p_value)))),
        "bonferroni_adjusted_p_value": format_decimal(round_money(Decimal(str(bonf_p)))),
        "bonferroni_two_sided_z_cutoff_5pct": format_decimal(
            round_money(Decimal(str(bonf_z_threshold)))
        ),
        "passes_multiple_testing_5pct": passes_bonferroni_5pct,
        "methodology_note": (
            "N_eff shrinks raw trial counts when tested parameter sets produce correlated returns "
            "(N / (1 + (N - 1) * max(0, mean_rho))); Bonferroni 5% cutoff controls family-wise "
            "false discoveries at alpha=0.05."
        ),
    }


def _compute_sample_size_diagnostics(
    *,
    bars_count: int,
    trades_count: int,
    free_params_count: int,
    effective_trials: int,
) -> dict[str, object]:
    """Assess sample-size adequacy and parameter degrees of freedom conservatively."""
    warnings: list[str] = []
    if trades_count < 30:
        warnings.append(
            f"Low closed trade count ({trades_count} < 30); performance ratios have wide "
            "sampling error."
        )
    if bars_count < 120:
        warnings.append(
            f"Short return history ({bars_count} < 120 observations); annualized Sharpe and "
            "regime estimates carry high estimation variance."
        )
    eff_p = max(1, free_params_count)
    trades_per_param = Decimal(trades_count) / Decimal(eff_p)
    bars_per_param = Decimal(bars_count) / Decimal(eff_p)
    if trades_per_param < Decimal("15"):
        warnings.append(
            f"Low degrees of freedom ({format_decimal(round_money(trades_per_param))} trades per "
            "tunable parameter < 15); high curve-fitting exposure."
        )
    if trades_count < 15 or bars_count < 30:
        tier = "INSUFFICIENT"
    elif trades_count < 30 or bars_count < 120 or trades_per_param < Decimal("15"):
        tier = "BORDERLINE"
    else:
        tier = "ADEQUATE"
    return {
        "bars_count": bars_count,
        "trades_count": trades_count,
        "free_parameters_count": eff_p,
        "effective_trials_tested": effective_trials,
        "trades_per_free_parameter": format_decimal(round_money(trades_per_param)),
        "bars_per_free_parameter": format_decimal(round_money(bars_per_param)),
        "min_recommended_trades": 30,
        "min_recommended_bars": 120,
        "sample_sufficiency_tier": tier,
        "warnings": warnings,
    }


def _compute_deflated_sharpe_ratio(
    returns: np.ndarray,
    *,
    num_trials: int,
    periods_per_year: float = 252.0,
    risk_free_rate: float = 0.0,
    trial_sharpe_ratios_ann: Sequence[float] | None = None,
) -> dict[str, object]:
    """Compute analytical Deflated Sharpe Ratio (Bailey & Lopez de Prado) conservatively."""
    n_obs = len(returns)
    obs_reqs = {
        "min_return_observations": MIN_DSR_OBSERVATIONS,
        "actual_return_observations": int(n_obs),
        "min_trials": 2,
        "actual_trials": int(num_trials),
        "min_return_std": DEFAULT_PBO_STD_TOLERANCE,
    }
    dsr_assumptions = {
        "null_hypothesis": "Zero true expected excess return across tested configurations.",
        "independent_trials_assumed": trial_sharpe_ratios_ann is None
        or len(trial_sharpe_ratios_ann) < 2,
        "stationarity_assumed": True,
        "moment_adjustment": "Non-normal sample skewness and kurtosis (Mertens / Opdyke).",
    }
    dsr_limitations = (
        "DSR is sensitive to serial correlation, regime shifts, and non-independent strategy "
        "trials (effective independent trials N may be smaller than raw trial count); an "
        "estimated probability cannot guarantee future out-of-sample profitability."
    )
    if n_obs < MIN_DSR_OBSERVATIONS or num_trials < 2:
        return {
            "status": "Unavailable",
            "reason": (
                f"Requires at least {MIN_DSR_OBSERVATIONS} return observations "
                f"(got {n_obs}) and num_trials >= 2 (got {num_trials})."
            ),
            "deflated_sharpe_ratio": "Unavailable",
            "observed_sharpe_annualized": "Unavailable",
            "expected_max_null_sharpe": "Unavailable",
            "observation_requirements": obs_reqs,
            "assumptions": dsr_assumptions,
            "limitations": dsr_limitations,
        }
    std = float(np.std(returns, ddof=1))
    if std <= DEFAULT_PBO_STD_TOLERANCE:
        return {
            "status": "Unavailable",
            "reason": "Return series has near-zero variance; Sharpe statistics undefined.",
            "deflated_sharpe_ratio": "Unavailable",
            "observed_sharpe_annualized": "Unavailable",
            "expected_max_null_sharpe": "Unavailable",
            "observation_requirements": obs_reqs,
            "assumptions": dsr_assumptions,
            "limitations": dsr_limitations,
        }

    mean_r = float(np.mean(returns))
    rf_period = ((1.0 + risk_free_rate) ** (1.0 / periods_per_year)) - 1.0
    sr_non_ann = (mean_r - rf_period) / std
    sr_ann = sr_non_ann * math.sqrt(periods_per_year)
    skew = float(stats.skew(returns, bias=False)) if n_obs > 3 else 0.0
    # Fisher excess kurtosis -> standard kurtosis = excess + 3
    excess_kurt = float(stats.kurtosis(returns, fisher=True, bias=False)) if n_obs > 4 else 0.0
    kurt = excess_kurt + 3.0

    sr_var_theoretical = max(1e-6, 1.0 / max(1, n_obs - 1))
    if trial_sharpe_ratios_ann and len(trial_sharpe_ratios_ann) >= 2:
        non_ann_trials = [sr / math.sqrt(periods_per_year) for sr in trial_sharpe_ratios_ann]
        empirical_var = float(np.var(np.asarray(non_ann_trials, dtype=float), ddof=1))
        sr_var_null = max(sr_var_theoretical, empirical_var)
        sr_var_source = "empirical_trial_sharpes_conservative_floor"
    else:
        sr_var_null = sr_var_theoretical
        sr_var_source = "theoretical_iid_null_approximation"

    euler_gamma = 0.5772156649015329
    z1 = float(stats.norm.ppf(1.0 - (1.0 / num_trials)))
    z2 = float(stats.norm.ppf(1.0 - (1.0 / (num_trials * math.e))))
    expected_max_sr = math.sqrt(sr_var_null) * ((1.0 - euler_gamma) * z1 + euler_gamma * z2)

    denom_inner = 1.0 - (skew * sr_non_ann) + (((kurt - 1.0) / 4.0) * (sr_non_ann**2))
    if not math.isfinite(denom_inner) or denom_inner <= 1e-12:
        return {
            "status": "Unavailable",
            "reason": (
                "Sample skewness/kurtosis produced non-positive DSR variance denominator; "
                "refusing to inflate test statistic."
            ),
            "deflated_sharpe_ratio": "Unavailable",
            "observed_sharpe_non_annualized": format_decimal(round_money(Decimal(str(sr_non_ann)))),
            "observed_sharpe_annualized": format_decimal(round_money(Decimal(str(sr_ann)))),
            "expected_max_null_sharpe": format_decimal(round_money(Decimal(str(expected_max_sr)))),
            "observation_requirements": obs_reqs,
            "assumptions": dsr_assumptions,
            "limitations": dsr_limitations,
        }
    z_dsr = ((sr_non_ann - expected_max_sr) * math.sqrt(max(1, n_obs - 1))) / math.sqrt(denom_inner)
    dsr_prob = float(stats.norm.cdf(z_dsr))

    return {
        "status": "COMPUTED",
        "deflated_sharpe_ratio": format_decimal(round_money(Decimal(str(dsr_prob)))),
        "observed_sharpe_non_annualized": format_decimal(round_money(Decimal(str(sr_non_ann)))),
        "observed_sharpe_annualized": format_decimal(round_money(Decimal(str(sr_ann)))),
        "expected_max_null_sharpe": format_decimal(round_money(Decimal(str(expected_max_sr)))),
        "expected_max_null_sharpe_non_annualized": format_decimal(
            round_money(Decimal(str(expected_max_sr)))
        ),
        "expected_max_null_sharpe_annualized": format_decimal(
            round_money(Decimal(str(expected_max_sr * math.sqrt(periods_per_year))))
        ),
        "dsr_unit_note": (
            "z_dsr compares non-annualized observed Sharpe against non-annualized expected max "
            "null Sharpe; annualized equivalents are provided separately for clarity."
        ),
        "sample_skewness": format_decimal(round_money(Decimal(str(skew)))),
        "sample_kurtosis": format_decimal(round_money(Decimal(str(kurt)))),
        "periods_per_year": periods_per_year,
        "sr_variance_source": sr_var_source,
        "num_trials_considered": num_trials,
        "return_observations": n_obs,
        "observation_requirements": obs_reqs,
        "assumptions": dsr_assumptions,
        "limitations": dsr_limitations,
        "disclaimer": (
            "DSR is a statistical diagnostic assuming approximate stationarity and independent "
            "trials; high DSR does not guarantee future out-of-sample profitability."
        ),
    }


def _compute_cscv_pbo(
    trial_return_matrix: np.ndarray,
    *,
    num_partitions: int | None = None,
    std_tolerance: float = DEFAULT_PBO_STD_TOLERANCE,
) -> dict[str, object]:
    """Compute CSCV Probability of Backtest Overfitting with strict trial eligibility."""
    if std_tolerance <= 0.0 or not math.isfinite(std_tolerance):
        raise DomainValidationError("std_tolerance must be finite and strictly positive.")
    if trial_return_matrix.ndim != 2:
        raise DomainValidationError(
            "trial_return_matrix must be a 2D (trials x observations) matrix."
        )
    n_trials, n_obs = trial_return_matrix.shape
    if not np.all(np.isfinite(trial_return_matrix)):
        raise DomainValidationError("trial_return_matrix contains non-finite values.")

    pbo_obs_reqs = {
        "min_eligible_trials": MIN_PBO_ELIGIBLE_TRIALS,
        "actual_input_trials": int(n_trials),
        "min_observations": MIN_PBO_OBSERVATIONS,
        "actual_observations": int(n_obs),
        "min_blocks": 4,
        "min_observations_per_block": 4,
        "std_tolerance": std_tolerance,
    }
    pbo_assumptions = {
        "eligibility_policy": (
            "Strict partition symmetry: a trial is eligible in CSCV split c iff BOTH its "
            "in-sample and out-of-sample sample return standard deviations exceed std_tolerance "
            f"({std_tolerance:.1e}); undefined Sharpe ratios are never replaced with 0."
        ),
        "is_selection_rule": (
            "Maximize non-annualized Sharpe (mean / std_ddof1) over eligible trials."
        ),
        "tie_handling": (
            "Deterministic index-order argmax for equal IS Sharpes; average midpoint rank "
            "in [1, N_eligible] scaled by 1/(N_eligible + 1) for OOS percentile omega_c."
        ),
        "pbo_threshold": "omega_c <= 0.5 (equivalently logit <= 0.0).",
        "block_stationarity_assumed": True,
    }
    pbo_limitations = (
        "CSCV assumes approximate block stationarity and equal block comparability. Excluding "
        "zero-variance partitions avoids undefined-Sharpe distortion, while shrinking eligible "
        "sample size N reduces rank granularity (especially near N=2..4)."
    )

    if n_trials < MIN_PBO_ELIGIBLE_TRIALS or n_obs < MIN_PBO_OBSERVATIONS:
        return {
            "status": "Unavailable",
            "reason": (
                f"CSCV PBO requires >= {MIN_PBO_ELIGIBLE_TRIALS} trials (got {n_trials}) "
                f"and >= {MIN_PBO_OBSERVATIONS} aligned return observations (got {n_obs})."
            ),
            "pbo": "Unavailable",
            "observation_requirements": pbo_obs_reqs,
            "assumptions": pbo_assumptions,
            "limitations": pbo_limitations,
            "eligibility_summary": {
                "total_input_trials": int(n_trials),
                "excluded_trials_count": 0,
                "excluded_trial_reasons": {},
            },
        }

    if num_partitions is not None:
        if num_partitions < 4 or num_partitions > 12 or num_partitions % 2 != 0:
            raise DomainValidationError(
                "cscv_partitions must be an even integer in [4, 12] to bound combinatorics."
            )
        if n_obs // num_partitions < 4:
            return {
                "status": "Unavailable",
                "reason": (
                    f"Insufficient observations ({n_obs}) for {num_partitions} CSCV partitions "
                    "(need >= 4 observations per block)."
                ),
                "pbo": "Unavailable",
                "observation_requirements": pbo_obs_reqs,
                "assumptions": pbo_assumptions,
                "limitations": pbo_limitations,
                "eligibility_summary": {
                    "total_input_trials": int(n_trials),
                    "excluded_trials_count": 0,
                    "excluded_trial_reasons": {},
                },
            }
        s_parts = num_partitions
    else:
        s_parts = 8 if n_obs >= 48 else (6 if n_obs >= 30 else 4)

    rem = n_obs % s_parts
    eff_mat = trial_return_matrix[:, rem:]
    block_len = eff_mat.shape[1] // s_parts
    blocks = [eff_mat[:, b_idx * block_len : (b_idx + 1) * block_len] for b_idx in range(s_parts)]

    omegas: list[float] = []
    logits: list[float] = []
    rank_corrs: list[float] = []

    excluded_reasons_by_trial: dict[int, set[str]] = {}
    is_zero_events = 0
    is_near_zero_events = 0
    oos_zero_events = 0
    oos_near_zero_events = 0
    eligible_counts_per_split: list[int] = []

    for split_idx, is_indices in enumerate(itertools.combinations(range(s_parts), s_parts // 2)):
        is_set = set(is_indices)
        oos_indices = [k for k in range(s_parts) if k not in is_set]
        is_slice = np.concatenate([blocks[k] for k in is_indices], axis=1)
        oos_slice = np.concatenate([blocks[k] for k in oos_indices], axis=1)

        is_stds = np.std(is_slice, axis=1, ddof=1)
        oos_stds = np.std(oos_slice, axis=1, ddof=1)

        is_zero_mask = is_stds == 0.0
        is_near_mask = (is_stds > 0.0) & (is_stds <= std_tolerance)
        oos_zero_mask = oos_stds == 0.0
        oos_near_mask = (oos_stds > 0.0) & (oos_stds <= std_tolerance)

        is_zero_events += int(np.sum(is_zero_mask))
        is_near_zero_events += int(np.sum(is_near_mask))
        oos_zero_events += int(np.sum(oos_zero_mask))
        oos_near_zero_events += int(np.sum(oos_near_mask))

        for t_idx in range(n_trials):
            reasons = excluded_reasons_by_trial.setdefault(t_idx, set())
            if is_zero_mask[t_idx]:
                reasons.add("zero_variance_in_is")
            elif is_near_mask[t_idx]:
                reasons.add("near_zero_variance_in_is")
            if oos_zero_mask[t_idx]:
                reasons.add("zero_variance_in_oos")
            elif oos_near_mask[t_idx]:
                reasons.add("near_zero_variance_in_oos")

        eligible_mask = (is_stds > std_tolerance) & (oos_stds > std_tolerance)
        eligible_indices = np.flatnonzero(eligible_mask)
        n_elig = len(eligible_indices)
        eligible_counts_per_split.append(n_elig)

        if n_elig < MIN_PBO_ELIGIBLE_TRIALS:
            excl_detail = {
                str(t_idx): sorted(rs) for t_idx, rs in excluded_reasons_by_trial.items() if rs
            }
            return {
                "status": "Unavailable",
                "reason": (
                    f"Insufficient eligible trials ({n_elig} < {MIN_PBO_ELIGIBLE_TRIALS}) in "
                    f"CSCV partition #{split_idx + 1} after excluding zero/near-zero variance "
                    f"trials (zero_is={int(np.sum(is_zero_mask))}, "
                    f"near_zero_is={int(np.sum(is_near_mask))}, "
                    f"zero_oos={int(np.sum(oos_zero_mask))}, "
                    f"near_zero_oos={int(np.sum(oos_near_mask))})."
                ),
                "pbo": "Unavailable",
                "observation_requirements": pbo_obs_reqs,
                "assumptions": pbo_assumptions,
                "limitations": pbo_limitations,
                "eligibility_summary": {
                    "total_input_trials": int(n_trials),
                    "excluded_trials_count": len(excl_detail),
                    "excluded_trial_reasons": excl_detail,
                    "is_zero_variance_partition_hits": is_zero_events,
                    "is_near_zero_variance_partition_hits": is_near_zero_events,
                    "oos_zero_variance_partition_hits": oos_zero_events,
                    "oos_near_zero_variance_partition_hits": oos_near_zero_events,
                    "min_eligible_trials_in_partition": int(n_elig),
                },
            }

        is_means_elig = np.mean(is_slice[eligible_indices], axis=1)
        oos_means_elig = np.mean(oos_slice[eligible_indices], axis=1)
        sr_is_elig = is_means_elig / is_stds[eligible_indices]
        sr_oos_elig = oos_means_elig / oos_stds[eligible_indices]

        winner_pos = int(np.argmax(sr_is_elig))
        ranks_oos_elig = stats.rankdata(sr_oos_elig, method="average")
        omega_c = float(ranks_oos_elig[winner_pos]) / float(n_elig + 1)
        logit_c = math.log(omega_c / (1.0 - omega_c))
        omegas.append(omega_c)
        logits.append(logit_c)

        if float(np.std(sr_is_elig)) > 1e-12 and float(np.std(sr_oos_elig)) > 1e-12:
            sp = stats.spearmanr(sr_is_elig, sr_oos_elig)
            rho = float(getattr(sp, "statistic", sp[0]))
            if math.isfinite(rho):
                rank_corrs.append(rho)

    omega_arr = np.asarray(omegas, dtype=float)
    logit_arr = np.asarray(logits, dtype=float)
    pbo_val = float(np.mean(omega_arr <= 0.5))
    mean_rho = float(np.mean(rank_corrs)) if rank_corrs else None
    excl_detail = {str(t_idx): sorted(rs) for t_idx, rs in excluded_reasons_by_trial.items() if rs}

    return {
        "status": "COMPUTED",
        "pbo": format_decimal(round_money(Decimal(str(pbo_val)))),
        "pbo_pct": format_decimal(round_money(Decimal(str(pbo_val * 100.0)))),
        "partitions_s": s_parts,
        "cscv_combinations": len(omegas),
        "effective_observations": int(eff_mat.shape[1]),
        "excluded_leading_remainder_bars": int(rem),
        "trials_count": int(n_trials),
        "consistently_eligible_trials_count": int(n_trials - len(excl_detail)),
        "min_eligible_trials_per_split": int(min(eligible_counts_per_split)),
        "max_eligible_trials_per_split": int(max(eligible_counts_per_split)),
        "excluded_trials_count": len(excl_detail),
        "excluded_trial_reasons": excl_detail,
        "eligibility_summary": {
            "total_input_trials": int(n_trials),
            "consistently_eligible_trials_count": int(n_trials - len(excl_detail)),
            "excluded_trials_count": len(excl_detail),
            "excluded_trial_reasons": excl_detail,
            "is_zero_variance_partition_hits": is_zero_events,
            "is_near_zero_variance_partition_hits": is_near_zero_events,
            "oos_zero_variance_partition_hits": oos_zero_events,
            "oos_near_zero_variance_partition_hits": oos_near_zero_events,
            "min_eligible_trials_per_split": int(min(eligible_counts_per_split)),
            "max_eligible_trials_per_split": int(max(eligible_counts_per_split)),
        },
        "median_oos_relative_rank": format_decimal(
            round_money(Decimal(str(float(np.median(omega_arr)))))
        ),
        "median_logit": format_decimal(round_money(Decimal(str(float(np.median(logit_arr)))))),
        "mean_is_oos_rank_correlation": format_decimal(round_money(Decimal(str(mean_rho))))
        if mean_rho is not None
        else "Unavailable",
        "observation_requirements": pbo_obs_reqs,
        "assumptions": pbo_assumptions,
        "limitations": pbo_limitations,
        "disclaimer": (
            "CSCV PBO measures in-sample selection rank inversion probability across disjoint "
            "block halves under approximate block stationarity."
        ),
    }


class RobustnessAnalysisService:
    """Runs Monte Carlo, Bootstrap CI, Sensitivity, and Overfitting diagnostics."""

    def __init__(
        self,
        *,
        backtesting_engine: BacktestingEngine | None = None,
        audit_service: AuditService | None = None,
        settings: Settings | None = None,
    ) -> None:
        self._engine = backtesting_engine or BacktestingEngine()
        self._audit = audit_service or AuditService()
        self._settings = settings or get_settings()

    def _load_backtest_series(
        self,
        session: Session,
        backtest_run_id: uuid.UUID,
    ) -> tuple[BacktestRunModel, list[float], list[float]]:
        """Load persisted net trade PnLs and bar-to-bar equity returns for a backtest run."""
        run = session.get(BacktestRunModel, backtest_run_id)
        if run is None:
            raise ResourceNotFoundError(f"Backtest run '{backtest_run_id}' not found.")

        trades = list(
            session.execute(
                select(BacktestTradeModel)
                .where(BacktestTradeModel.backtest_run_id == run.id)
                .order_by(BacktestTradeModel.exit_bar_index.asc())
            )
            .scalars()
            .all()
        )
        eq_points = list(
            session.execute(
                select(BacktestEquityPointModel)
                .where(BacktestEquityPointModel.backtest_run_id == run.id)
                .order_by(BacktestEquityPointModel.bar_index.asc())
            )
            .scalars()
            .all()
        )

        trade_pnls = [float(t.net_pnl) for t in trades]
        bar_returns: list[float] = []
        for idx in range(1, len(eq_points)):
            prev_eq = float(eq_points[idx - 1].equity)
            cur_eq = float(eq_points[idx].equity)
            if prev_eq > 0.0:
                bar_returns.append((cur_eq - prev_eq) / prev_eq)
        return run, trade_pnls, bar_returns

    def _load_wf_oos_series(
        self,
        session: Session,
        source_experiment_id: uuid.UUID,
    ) -> tuple[ResearchExperimentModel, list[float], list[float], Decimal | None]:
        """Load stitched non-overlapping OOS trade PnLs and bar returns from Walk-Forward."""
        exp = session.get(ResearchExperimentModel, source_experiment_id)
        if exp is None:
            raise ResourceNotFoundError(
                f"Source research experiment '{source_experiment_id}' not found."
            )
        summary = dict(exp.summary_json or {})
        raw_pnls = summary.get("oos_stitched_trade_pnls") or []
        raw_rets = summary.get("oos_stitched_bar_returns") or []
        pnls = [float(str(x)) for x in raw_pnls] if isinstance(raw_pnls, list) else []
        rets = [float(str(x)) for x in raw_rets] if isinstance(raw_rets, list) else []
        cap_raw = (exp.config_json or {}).get("initial_capital")
        cap = Decimal(str(cap_raw)) if cap_raw is not None else None
        return exp, pnls, rets, cap

    def run_monte_carlo(
        self,
        session: Session,
        *,
        name: str,
        backtest_run_id: uuid.UUID | None = None,
        source_experiment_id: uuid.UUID | None = None,
        trade_pnls: Sequence[Decimal] | None = None,
        bar_returns: Sequence[Decimal] | None = None,
        initial_capital: Decimal | None = None,
        simulations: int = 500,
        random_seed: int = 42,
        ruin_drawdown_threshold_pct: Decimal = Decimal("40"),
        drawdown_limit_pct: Decimal = Decimal("20"),
        resample_mode: str = "BOTH",
        block_size: int = 1,
        idempotency_key: str | None = None,
        request_id: str = "monte-carlo",
        _internal_substep: bool = False,
    ) -> tuple[ResearchExperimentModel, RobustnessResultModel]:
        """Run reproducible Monte Carlo resampling on trades and/or bar returns."""
        if simulations < 50 or simulations > 10_000:
            raise DomainValidationError("simulations must be in [50, 10000].")
        if block_size < 1 or block_size > 60:
            raise DomainValidationError("block_size must be in [1, 60].")
        if ruin_drawdown_threshold_pct <= ZERO or ruin_drawdown_threshold_pct >= Decimal("100"):
            raise DomainValidationError("ruin_drawdown_threshold_pct must be in (0, 100).")
        if drawdown_limit_pct <= ZERO or drawdown_limit_pct >= Decimal("100"):
            raise DomainValidationError("drawdown_limit_pct must be in (0, 100).")
        if random_seed < 0:
            raise DomainValidationError("random_seed must be non-negative (>= 0).")
        clean_mode = resample_mode.strip().upper()
        if clean_mode not in {"TRADES", "RETURNS", "BOTH"}:
            raise DomainValidationError("resample_mode must be 'TRADES', 'RETURNS', or 'BOTH'.")

        if idempotency_key:
            existing = session.execute(
                select(ResearchExperimentModel).where(
                    ResearchExperimentModel.idempotency_key == idempotency_key
                )
            ).scalar_one_or_none()
            if existing is not None:
                if existing.experiment_type != "ROBUSTNESS":
                    raise ConflictError(
                        f"idempotency_key '{idempotency_key}' belongs to a "
                        f"'{existing.experiment_type}' experiment, not 'ROBUSTNESS'."
                    )
                res = session.execute(
                    select(RobustnessResultModel).where(
                        RobustnessResultModel.experiment_id == existing.id
                    )
                ).scalar_one_or_none()
                if res is None:
                    raise ConflictError(
                        f"idempotency_key '{idempotency_key}' points to incomplete robustness run."
                    )
                return existing, res

        loaded_run: BacktestRunModel | None = None
        src_exp: ResearchExperimentModel | None = None
        pnls: list[float]
        rets: list[float]
        cap_dec: Decimal
        if backtest_run_id is not None:
            loaded_run, pnls, rets = self._load_backtest_series(session, backtest_run_id)
            cap_dec = initial_capital or loaded_run.initial_capital
        elif source_experiment_id is not None:
            src_exp, pnls, rets, src_cap = self._load_wf_oos_series(session, source_experiment_id)
            cap_dec = initial_capital or src_cap or Decimal("100000.00")
        else:
            pnls = [float(x) for x in (trade_pnls or ())]
            rets = [float(x) for x in (bar_returns or ())]
            cap_dec = initial_capital or Decimal("100000.00")
        if not all(math.isfinite(x) for x in pnls):
            raise DomainValidationError("Trade PnLs contain non-finite values.")
        if not all(math.isfinite(x) for x in rets):
            raise DomainValidationError("Return series contains non-finite values.")

        if cap_dec <= ZERO:
            raise DomainValidationError("initial_capital must be strictly positive.")

        cap_f = float(cap_dec)
        ruin_floor = cap_f * (1.0 - float(ruin_drawdown_threshold_pct) / 100.0)
        rng = np.random.default_rng(random_seed)
        warnings: list[str] = []

        with ResearchConcurrencyGuard(
            self._settings.MAX_CONCURRENT_RESEARCH_JOBS,
            bypass=_internal_substep,
        ):
            return self._execute_monte_carlo_locked(
                session,
                name=name,
                loaded_run=loaded_run,
                src_exp=src_exp,
                pnls=pnls,
                rets=rets,
                cap_dec=cap_dec,
                cap_f=cap_f,
                ruin_floor=ruin_floor,
                simulations=simulations,
                random_seed=random_seed,
                ruin_drawdown_threshold_pct=ruin_drawdown_threshold_pct,
                drawdown_limit_pct=drawdown_limit_pct,
                clean_mode=clean_mode,
                block_size=block_size,
                rng=rng,
                warnings=warnings,
                idempotency_key=idempotency_key,
                request_id=request_id,
            )

    def _execute_monte_carlo_locked(
        self,
        session: Session,
        *,
        name: str,
        loaded_run: BacktestRunModel | None,
        src_exp: ResearchExperimentModel | None,
        pnls: list[float],
        rets: list[float],
        cap_dec: Decimal,
        cap_f: float,
        ruin_floor: float,
        simulations: int,
        random_seed: int,
        ruin_drawdown_threshold_pct: Decimal,
        drawdown_limit_pct: Decimal,
        clean_mode: str,
        block_size: int,
        rng: np.random.Generator,
        warnings: list[str],
        idempotency_key: str | None,
        request_id: str,
    ) -> tuple[ResearchExperimentModel, RobustnessResultModel]:
        dd_limit_f = float(drawdown_limit_pct)
        trade_res: dict[str, object]
        if clean_mode in {"TRADES", "BOTH"}:
            if len(pnls) < MIN_MONTE_CARLO_TRADES:
                warnings.append(
                    f"Trade sample size ({len(pnls)}) is below {MIN_MONTE_CARLO_TRADES}; "
                    "trade Monte Carlo metrics reported as Unavailable."
                )
                trade_res = {
                    "status": "Unavailable",
                    "sample_size": len(pnls),
                    "reason": f"Minimum {MIN_MONTE_CARLO_TRADES} closed trades required.",
                }
            else:
                arr = np.asarray(pnls, dtype=float)
                if not np.all(np.isfinite(arr)):
                    raise DomainValidationError("Trade PnLs contain non-finite values.")
                acf1_t = _compute_lag1_autocorr(arr)
                if (
                    block_size == 1
                    and acf1_t is not None
                    and abs(acf1_t) > (2.0 / math.sqrt(len(arr)))
                ):
                    warnings.append(
                        f"Significant trade PnL lag-1 autocorrelation ({acf1_t:.3f}); "
                        "IID block_size=1 may underestimate sequential drawdown clustering."
                    )
                chunk_sz = 500
                ret_chunks: list[np.ndarray] = []
                dd_chunks: list[np.ndarray] = []
                first_paths_t: np.ndarray | None = None
                ruin_cnt = 0
                for start_i in range(0, simulations, chunk_sz):
                    cur_draws = min(chunk_sz, simulations - start_i)
                    sampled = _resample_series_matrix(
                        arr, num_draws=cur_draws, block_size=block_size, rng=rng
                    )
                    paths = cap_f + np.cumsum(sampled, axis=1)
                    if first_paths_t is None:
                        first_paths_t = paths
                    r_ch, d_ch, rp_ch = _compute_path_drawdowns_and_ruin(paths, cap_f, ruin_floor)
                    ret_chunks.append(r_ch)
                    dd_chunks.append(d_ch)
                    ruin_cnt += int(round(rp_ch * cur_draws))
                ret_dist = np.concatenate(ret_chunks)
                dd_dist = np.concatenate(dd_chunks)
                ruin_p = float(ruin_cnt) / float(simulations)
                tail_t = _compute_tail_risk_summary(ret_dist, dd_dist, dd_limit_f)
                trade_res = {
                    "status": "COMPUTED",
                    "sample_size": len(pnls),
                    "lag1_autocorrelation": format_decimal(round_money(Decimal(str(acf1_t))))
                    if acf1_t is not None
                    else "Unavailable",
                    "return_pct_distribution": _percentiles_dict(ret_dist),
                    "max_drawdown_pct_distribution": _percentiles_dict(dd_dist),
                    "risk_of_ruin_probability": format_decimal(round_money(Decimal(str(ruin_p)))),
                    "probability_positive_return": format_decimal(
                        round_money(Decimal(str(float(np.mean(ret_dist > 0.0)))))
                    ),
                    "tail_risk": tail_t,
                    "equity_fan_series": _compute_equity_fan(first_paths_t, cap_f),
                }
        else:
            trade_res = {"status": "NOT_REQUESTED"}

        ret_res: dict[str, object]
        if clean_mode in {"RETURNS", "BOTH"}:
            if len(rets) < MIN_BOOTSTRAP_RETURNS:
                warnings.append(
                    f"Return series length ({len(rets)}) is below {MIN_BOOTSTRAP_RETURNS}; "
                    "return Monte Carlo metrics reported as Unavailable."
                )
                ret_res = {
                    "status": "Unavailable",
                    "sample_size": len(rets),
                    "reason": f"Minimum {MIN_BOOTSTRAP_RETURNS} bar returns required.",
                }
            else:
                arr_r = np.asarray(rets, dtype=float)
                if not np.all(np.isfinite(arr_r)):
                    raise DomainValidationError("Return series contains non-finite values.")
                acf1_r = _compute_lag1_autocorr(arr_r)
                if (
                    block_size == 1
                    and acf1_r is not None
                    and abs(acf1_r) > (2.0 / math.sqrt(len(arr_r)))
                ):
                    warnings.append(
                        f"Significant return lag-1 autocorrelation ({acf1_r:.3f}); "
                        "IID block_size=1 assumes independence — consider block_size > 1."
                    )
                chunk_sz = 500
                ret_chunks_r: list[np.ndarray] = []
                dd_chunks_r: list[np.ndarray] = []
                first_paths_r: np.ndarray | None = None
                ruin_cnt_r = 0
                for start_i in range(0, simulations, chunk_sz):
                    cur_draws = min(chunk_sz, simulations - start_i)
                    sampled_r_raw = _resample_series_matrix(
                        arr_r, num_draws=cur_draws, block_size=block_size, rng=rng
                    )
                    sampled_r = np.clip(1.0 + sampled_r_raw, 1e-6, None)
                    with np.errstate(over="ignore", invalid="ignore"):
                        paths_r = cap_f * np.cumprod(sampled_r, axis=1)
                    if not np.all(np.isfinite(paths_r)):
                        raise DomainValidationError(
                            "Return compounding overflowed finite float64 bounds under extreme "
                            "outliers."
                        )
                    if first_paths_r is None:
                        first_paths_r = paths_r
                    r_ch, d_ch, rp_ch = _compute_path_drawdowns_and_ruin(paths_r, cap_f, ruin_floor)
                    ret_chunks_r.append(r_ch)
                    dd_chunks_r.append(d_ch)
                    ruin_cnt_r += int(round(rp_ch * cur_draws))
                ret_dist_r = np.concatenate(ret_chunks_r)
                dd_dist_r = np.concatenate(dd_chunks_r)
                ruin_p_r = float(ruin_cnt_r) / float(simulations)
                tail_r = _compute_tail_risk_summary(ret_dist_r, dd_dist_r, dd_limit_f)
                ret_res = {
                    "status": "COMPUTED",
                    "sample_size": len(rets),
                    "lag1_autocorrelation": format_decimal(round_money(Decimal(str(acf1_r))))
                    if acf1_r is not None
                    else "Unavailable",
                    "return_pct_distribution": _percentiles_dict(ret_dist_r),
                    "max_drawdown_pct_distribution": _percentiles_dict(dd_dist_r),
                    "risk_of_ruin_probability": format_decimal(round_money(Decimal(str(ruin_p_r)))),
                    "probability_positive_return": format_decimal(
                        round_money(Decimal(str(float(np.mean(ret_dist_r > 0.0)))))
                    ),
                    "tail_risk": tail_r,
                    "equity_fan_series": _compute_equity_fan(first_paths_r, cap_f),
                }
        else:
            ret_res = {"status": "NOT_REQUESTED"}

        sufficient = (
            (clean_mode == "TRADES" and len(pnls) >= MIN_MONTE_CARLO_TRADES)
            or (clean_mode == "RETURNS" and len(rets) >= MIN_BOOTSTRAP_RETURNS)
            or (
                clean_mode == "BOTH"
                and (len(pnls) >= MIN_MONTE_CARLO_TRADES or len(rets) >= MIN_BOOTSTRAP_RETURNS)
            )
        )
        resamp_desc = (
            "IID with replacement (no serial autocorrelation preservation)"
            if block_size == 1
            else f"Circular moving-block with replacement (block_size={block_size})"
        )
        assumptions = {
            "simulations": simulations,
            "random_seed": random_seed,
            "block_size": block_size,
            "ruin_drawdown_threshold_pct": format_decimal(ruin_drawdown_threshold_pct),
            "drawdown_limit_pct": format_decimal(drawdown_limit_pct),
            "initial_capital": format_decimal(cap_dec),
            "resampling_method": resamp_desc,
            "trade_resampling_model": "FIXED_POSITION_ADDITIVE_PNL",
            "return_resampling_model": "GEOMETRIC_COMPOUNDED_RETURNS",
            "source_experiment_id": str(src_exp.id) if src_exp else None,
            "ca_adjustment_provenance": extract_ca_provenance_for_research(
                session, backtest_run=loaded_run, experiment=src_exp
            ),
            "disclaimer": (
                "Monte Carlo distributions reflect historical sample resampling and do NOT "
                "guarantee future returns or drawdown limits."
            ),
        }
        now_utc = datetime.now(UTC)
        meta_src = loaded_run or src_exp
        exp = ResearchExperimentModel(
            experiment_type="ROBUSTNESS",
            name=name.strip(),
            status="COMPLETED",
            strategy_id=meta_src.strategy_id if meta_src else None,
            strategy_version=meta_src.strategy_version if meta_src else None,
            dataset_id=meta_src.dataset_id if meta_src else None,
            dataset_version=meta_src.dataset_version if meta_src else None,
            dataset_checksum_sha256=meta_src.dataset_checksum_sha256 if meta_src else None,
            timeframe=meta_src.timeframe if meta_src else None,
            random_seed=random_seed,
            config_json={"analysis_type": "MONTE_CARLO", "resample_mode": clean_mode},
            assumptions_json=assumptions,
            summary_json={"trade_simulation": trade_res, "return_simulation": ret_res},
            warnings_json=warnings,
            progress_completed=1,
            progress_total=1,
            idempotency_key=idempotency_key,
            started_at=now_utc,
            completed_at=now_utc,
            created_at=now_utc,
        )
        session.add(exp)
        session.flush()

        rob = RobustnessResultModel(
            experiment_id=exp.id,
            backtest_run_id=loaded_run.id if loaded_run else None,
            analysis_type="MONTE_CARLO",
            sample_size=max(len(pnls), len(rets)),
            sufficient_sample=sufficient,
            assumptions_json=assumptions,
            results_json={"trade_simulation": trade_res, "return_simulation": ret_res},
            created_at=now_utc,
        )
        session.add(rob)
        session.flush()
        self._audit.record(
            session,
            request_id=request_id,
            event_type="RESEARCH_MONTE_CARLO_COMPLETED",
            entity_type="research_experiment",
            entity_id=str(exp.id),
            actor="robustness_service",
            payload={"simulations": simulations, "sufficient_sample": sufficient},
            occurred_at=now_utc,
        )
        return exp, rob

    def run_bootstrap(
        self,
        session: Session,
        *,
        name: str,
        backtest_run_id: uuid.UUID | None = None,
        source_experiment_id: uuid.UUID | None = None,
        trade_pnls: Sequence[Decimal] | None = None,
        bar_returns: Sequence[Decimal] | None = None,
        resamples: int = 1000,
        confidence_level: Decimal = Decimal("0.95"),
        block_size: int = 1,
        random_seed: int = 42,
        idempotency_key: str | None = None,
        request_id: str = "bootstrap",
    ) -> tuple[ResearchExperimentModel, RobustnessResultModel]:
        """Compute percentile bootstrap confidence intervals with dependence diagnostics."""
        if idempotency_key:
            existing = session.execute(
                select(ResearchExperimentModel).where(
                    ResearchExperimentModel.idempotency_key == idempotency_key
                )
            ).scalar_one_or_none()
            if existing is not None:
                rob_ex = session.execute(
                    select(RobustnessResultModel).where(
                        RobustnessResultModel.experiment_id == existing.id
                    )
                ).scalar_one_or_none()
                if rob_ex is None:
                    raise ConflictError(
                        f"idempotency_key '{idempotency_key}' points to incomplete bootstrap run."
                    )
                return existing, rob_ex
        if random_seed < 0:
            raise DomainValidationError("random_seed must be non-negative (>= 0).")
        if resamples < 100 or resamples > 10_000:
            raise DomainValidationError("resamples must be in [100, 10000].")
        if block_size < 1 or block_size > 60:
            raise DomainValidationError("block_size must be in [1, 60].")
        if confidence_level <= Decimal("0.50") or confidence_level >= Decimal("1.00"):
            raise DomainValidationError("confidence_level must be in (0.50, 1.00).")

        loaded_run: BacktestRunModel | None = None
        src_exp: ResearchExperimentModel | None = None
        if backtest_run_id is not None:
            loaded_run, pnls, rets = self._load_backtest_series(session, backtest_run_id)
        elif source_experiment_id is not None:
            src_exp, pnls, rets, _ = self._load_wf_oos_series(session, source_experiment_id)
        else:
            pnls = [float(x) for x in (trade_pnls or ())]
            rets = [float(x) for x in (bar_returns or ())]
        if not all(math.isfinite(x) for x in pnls):
            raise DomainValidationError("Trade PnLs contain non-finite values.")
        if not all(math.isfinite(x) for x in rets):
            raise DomainValidationError("Return series contains non-finite values.")

        alpha = float(Decimal("1") - confidence_level)
        lo_q = (alpha / 2.0) * 100.0
        hi_q = (1.0 - alpha / 2.0) * 100.0
        rng = np.random.default_rng(random_seed)
        warnings: list[str] = []
        intervals: dict[str, object] = {}

        if len(pnls) >= MIN_BOOTSTRAP_TRADES:
            arr_t = np.asarray(pnls, dtype=float)
            if not np.all(np.isfinite(arr_t)):
                raise DomainValidationError("Trade PnLs contain non-finite values.")
            acf1_t = _compute_lag1_autocorr(arr_t)
            if (
                block_size == 1
                and acf1_t is not None
                and abs(acf1_t) > (2.0 / math.sqrt(len(arr_t)))
            ):
                warnings.append(
                    f"Trade PnLs exhibit lag-1 autocorrelation ({acf1_t:.3f}); "
                    "IID block_size=1 assumes exchangeability — consider block_size > 1."
                )
            chunk_sz = 500
            mean_chunks_t: list[np.ndarray] = []
            win_chunks_t: list[np.ndarray] = []
            for start_i in range(0, resamples, chunk_sz):
                cur_draws = min(chunk_sz, resamples - start_i)
                samp_t = _resample_series_matrix(
                    arr_t, num_draws=cur_draws, block_size=block_size, rng=rng
                )
                mean_chunks_t.append(np.mean(samp_t, axis=1))
                win_chunks_t.append(np.mean(samp_t > 0.0, axis=1) * 100.0)
            mean_pnls = np.concatenate(mean_chunks_t)
            win_rates = np.concatenate(win_chunks_t)
            intervals["mean_trade_pnl"] = {
                "status": "COMPUTED",
                "sample_size": len(pnls),
                "lag1_autocorrelation": format_decimal(round_money(Decimal(str(acf1_t))))
                if acf1_t is not None
                else "Unavailable",
                "point_estimate": format_decimal(round_money(Decimal(str(float(np.mean(arr_t)))))),
                "ci_low": format_decimal(
                    round_money(Decimal(str(float(np.percentile(mean_pnls, lo_q)))))
                ),
                "ci_high": format_decimal(
                    round_money(Decimal(str(float(np.percentile(mean_pnls, hi_q)))))
                ),
            }
            intervals["win_rate_pct"] = {
                "status": "COMPUTED",
                "sample_size": len(pnls),
                "point_estimate": format_decimal(
                    round_money(Decimal(str(float(np.mean(arr_t > 0.0) * 100.0))))
                ),
                "ci_low": format_decimal(
                    round_money(Decimal(str(float(np.percentile(win_rates, lo_q)))))
                ),
                "ci_high": format_decimal(
                    round_money(Decimal(str(float(np.percentile(win_rates, hi_q)))))
                ),
            }
        else:
            warnings.append(
                f"Trade sample ({len(pnls)}) < {MIN_BOOTSTRAP_TRADES}; "
                "trade bootstrap CIs marked Unavailable."
            )
            intervals["mean_trade_pnl"] = {"status": "Unavailable", "sample_size": len(pnls)}
            intervals["win_rate_pct"] = {"status": "Unavailable", "sample_size": len(pnls)}

        if len(rets) >= MIN_BOOTSTRAP_RETURNS:
            arr_r = np.asarray(rets, dtype=float)
            if not np.all(np.isfinite(arr_r)):
                raise DomainValidationError("Return series contains non-finite values.")
            acf1_r = _compute_lag1_autocorr(arr_r)
            if (
                block_size == 1
                and acf1_r is not None
                and abs(acf1_r) > (2.0 / math.sqrt(len(arr_r)))
            ):
                warnings.append(
                    f"Return series exhibits lag-1 autocorrelation ({acf1_r:.3f}); "
                    "IID block_size=1 underestimates persistence — consider block_size > 1."
                )
            chunk_sz = 500
            mean_chunks_r: list[np.ndarray] = []
            std_chunks_r: list[np.ndarray] = []
            for start_i in range(0, resamples, chunk_sz):
                cur_draws = min(chunk_sz, resamples - start_i)
                samp_r = _resample_series_matrix(
                    arr_r, num_draws=cur_draws, block_size=block_size, rng=rng
                )
                mean_chunks_r.append(np.mean(samp_r, axis=1))
                std_chunks_r.append(np.std(samp_r, axis=1, ddof=1))
            means_r = np.concatenate(mean_chunks_r)
            stds_r = np.concatenate(std_chunks_r)
            valid_mask = stds_r > 1e-12
            intervals["mean_bar_return_pct"] = {
                "status": "COMPUTED",
                "sample_size": len(rets),
                "lag1_autocorrelation": format_decimal(round_money(Decimal(str(acf1_r))))
                if acf1_r is not None
                else "Unavailable",
                "point_estimate": format_decimal(
                    round_money(Decimal(str(float(np.mean(arr_r) * 100.0))))
                ),
                "ci_low": format_decimal(
                    round_money(Decimal(str(float(np.percentile(means_r * 100.0, lo_q)))))
                ),
                "ci_high": format_decimal(
                    round_money(Decimal(str(float(np.percentile(means_r * 100.0, hi_q)))))
                ),
            }
            if np.all(valid_mask):
                periods_per_year: float | None = 252.0
                rf_annual = 0.0
                if loaded_run is not None:
                    rf_annual = float(loaded_run.risk_free_rate)
                    ppy_pair = compute_periods_per_year(
                        loaded_run.timeframe,
                        session_minutes_per_day=loaded_run.session_minutes_per_day,
                    )
                    periods_per_year = float(ppy_pair[0]) if ppy_pair is not None else None
                if periods_per_year is None:
                    intervals["annualized_sharpe"] = {
                        "status": "Unavailable",
                        "reason": (
                            f"Annualization frequency unverified for timeframe "
                            f"'{loaded_run.timeframe if loaded_run else ''}'."
                        ),
                    }
                else:
                    rf_period = ((1.0 + rf_annual) ** (1.0 / periods_per_year)) - 1.0
                    ann_sharpes = ((means_r - rf_period) / stds_r) * math.sqrt(periods_per_year)
                    pt_std = float(np.std(arr_r, ddof=1))
                    if pt_std > 1e-12:
                        pt_sr = ((float(np.mean(arr_r)) - rf_period) / pt_std) * math.sqrt(
                            periods_per_year
                        )
                        intervals["annualized_sharpe"] = {
                            "status": "COMPUTED",
                            "sample_size": len(rets),
                            "point_estimate": format_decimal(round_money(Decimal(str(pt_sr)))),
                            "ci_low": format_decimal(
                                round_money(Decimal(str(float(np.percentile(ann_sharpes, lo_q)))))
                            ),
                            "ci_high": format_decimal(
                                round_money(Decimal(str(float(np.percentile(ann_sharpes, hi_q)))))
                            ),
                        }
                    else:
                        intervals["annualized_sharpe"] = {
                            "status": "Unavailable",
                            "reason": "Near-zero sample variance in original return series.",
                        }
            else:
                intervals["annualized_sharpe"] = {
                    "status": "Unavailable",
                    "reason": "Zero variance in bootstrap resample(s).",
                }
        else:
            warnings.append(
                f"Return sample ({len(rets)}) < {MIN_BOOTSTRAP_RETURNS}; "
                "return bootstrap CIs marked Unavailable."
            )
            intervals["mean_bar_return_pct"] = {"status": "Unavailable", "sample_size": len(rets)}
            intervals["annualized_sharpe"] = {"status": "Unavailable", "sample_size": len(rets)}

        sufficient = (len(pnls) >= MIN_BOOTSTRAP_TRADES) or (len(rets) >= MIN_BOOTSTRAP_RETURNS)
        resamp_desc = (
            "IID percentile bootstrap with replacement (assumes exchangeability)"
            if block_size == 1
            else f"Circular moving-block bootstrap with replacement (block_size={block_size})"
        )
        assumptions = {
            "resamples": resamples,
            "confidence_level": format_decimal(confidence_level),
            "block_size": block_size,
            "resampling_method": resamp_desc,
            "random_seed": random_seed,
            "min_trades_threshold": MIN_BOOTSTRAP_TRADES,
            "min_returns_threshold": MIN_BOOTSTRAP_RETURNS,
            "ca_adjustment_provenance": extract_ca_provenance_for_research(
                session, backtest_run=loaded_run, experiment=src_exp
            ),
            "disclaimer": (
                "Bootstrap percentile CIs depend on stationarity assumptions and do not "
                "guarantee future bounds."
            ),
        }
        now_utc = datetime.now(UTC)
        meta_src = loaded_run or src_exp
        exp = ResearchExperimentModel(
            experiment_type="ROBUSTNESS",
            name=name.strip(),
            status="COMPLETED",
            strategy_id=meta_src.strategy_id if meta_src else None,
            strategy_version=meta_src.strategy_version if meta_src else None,
            dataset_id=meta_src.dataset_id if meta_src else None,
            dataset_version=meta_src.dataset_version if meta_src else None,
            dataset_checksum_sha256=meta_src.dataset_checksum_sha256 if meta_src else None,
            timeframe=meta_src.timeframe if meta_src else None,
            random_seed=random_seed,
            config_json={
                "analysis_type": "BOOTSTRAP",
                "source_experiment_id": str(src_exp.id) if src_exp else None,
            },
            assumptions_json=assumptions,
            summary_json={"confidence_intervals": intervals},
            warnings_json=warnings,
            progress_completed=1,
            progress_total=1,
            idempotency_key=idempotency_key,
            started_at=now_utc,
            completed_at=now_utc,
            created_at=now_utc,
        )
        session.add(exp)
        session.flush()
        rob = RobustnessResultModel(
            experiment_id=exp.id,
            backtest_run_id=loaded_run.id if loaded_run else None,
            analysis_type="BOOTSTRAP",
            sample_size=max(len(pnls), len(rets)),
            sufficient_sample=sufficient,
            assumptions_json=assumptions,
            results_json={"confidence_intervals": intervals},
            created_at=now_utc,
        )
        session.add(rob)
        session.flush()
        return exp, rob

    def run_sensitivity(
        self,
        session: Session,
        *,
        name: str,
        dataset_id: uuid.UUID,
        strategy_id: str,
        base_params: dict[str, object],
        parameter_name: str,
        candidate_values: Sequence[int | Decimal | str],
        secondary_parameter_name: str | None = None,
        secondary_candidate_values: Sequence[int | Decimal | str] | None = None,
        objective: str = "NET_RETURN_PCT",
        evaluation_scope: str = "FULL_DATASET",
        train_val_ratio: Decimal = Decimal("0.75"),
        initial_capital: Decimal = Decimal("100000.00"),
        slippage_bps: Decimal = Decimal("5"),
        gap_policy: str = "REJECT_INCOMPLETE",
        fee_schedule_code: str | None = None,
        corporate_actions: Sequence[CorporateActionSpec] = (),
        risk_config: BacktestRiskConfig | None = None,
        request_id: str = "sensitivity",
        _internal_substep: bool = False,
    ) -> tuple[ResearchExperimentModel, RobustnessResultModel]:
        """Evaluate 1D or 2D parameter sensitivity, neighbor retention, plateaus, and peaks."""
        if (
            not candidate_values
            or len(candidate_values) > self._settings.MAX_OPTIMIZATION_TRIALS_CAP
        ):
            raise DomainValidationError(
                f"candidate_values length must be in "
                f"[1, {self._settings.MAX_OPTIMIZATION_TRIALS_CAP}]."
            )
        clean_scope = evaluation_scope.strip().upper()
        if clean_scope not in {"FULL_DATASET", "TRAIN_VAL_ONLY"}:
            raise DomainValidationError(
                "evaluation_scope must be 'FULL_DATASET' or 'TRAIN_VAL_ONLY'."
            )
        if train_val_ratio <= Decimal("0.10") or train_val_ratio > Decimal("1.00"):
            raise DomainValidationError("train_val_ratio must be in (0.10, 1.00].")

        sec_vals: list[int | Decimal | str] | None = None
        if secondary_parameter_name is not None:
            if secondary_parameter_name == parameter_name:
                raise DomainValidationError(
                    "secondary_parameter_name must differ from parameter_name."
                )
            if not secondary_candidate_values:
                raise DomainValidationError(
                    "secondary_candidate_values is required when secondary_parameter_name is set."
                )
            sec_vals = list(secondary_candidate_values)
            total_cells = len(candidate_values) * len(sec_vals)
            if total_cells > self._settings.MAX_OPTIMIZATION_TRIALS_CAP:
                raise DomainValidationError(
                    f"2D sensitivity grid ({total_cells} cells) exceeds cap "
                    f"({self._settings.MAX_OPTIMIZATION_TRIALS_CAP})."
                )
        elif secondary_candidate_values:
            raise DomainValidationError(
                "secondary_parameter_name is required when secondary_candidate_values is supplied."
            )

        clean_obj = objective.strip().upper()
        if clean_obj not in OBJECTIVE_METRICS:
            raise DomainValidationError(f"Unsupported objective '{objective}'.")

        ctx = load_simulation_context(
            session,
            dataset_id=dataset_id,
            gap_policy=gap_policy,
            fee_schedule_code=fee_schedule_code,
            corporate_actions=corporate_actions,
        )
        strategy_meta = StrategyRegistry.get_metadata(strategy_id)
        spec_names = {p.name for p in strategy_meta.parameters}
        if parameter_name not in spec_names:
            raise DomainValidationError(
                f"Parameter '{parameter_name}' is invalid for strategy '{strategy_id}'."
            )
        if secondary_parameter_name is not None and secondary_parameter_name not in spec_names:
            raise DomainValidationError(
                f"Parameter '{secondary_parameter_name}' is invalid for strategy '{strategy_id}'."
            )

        base_strat = StrategyRegistry.create(strategy_id, params=dict(base_params))
        base_strat.validate_compatibility(ctx.spec, ctx.dataset.timeframe)
        base_hash = canonical_params_hash(base_strat.params)

        bars_eval = ctx.bars
        if clean_scope == "TRAIN_VAL_ONLY":
            cutoff = max(10, int(len(ctx.bars) * float(train_val_ratio)))
            bars_eval = ctx.bars[:cutoff]

        points: list[dict[str, object]] = []
        valid_scores: list[Decimal] = []
        baseline_score: Decimal | None = None
        baseline_coords: tuple[int, int] | None = None
        grid_scores: dict[tuple[int, int], Decimal | None] = {}
        grid_points: dict[tuple[int, int], dict[str, object]] = {}

        y_vals_loop: list[int | Decimal | str | None] = (
            list(sec_vals) if sec_vals is not None else [None]
        )

        with ResearchConcurrencyGuard(
            self._settings.MAX_CONCURRENT_RESEARCH_JOBS,
            bypass=_internal_substep,
        ):
            for x_idx, val_x in enumerate(candidate_values):
                for y_idx, val_y in enumerate(y_vals_loop):
                    cand_params = dict(base_strat.params)
                    cand_params[parameter_name] = val_x
                    if secondary_parameter_name is not None and val_y is not None:
                        cand_params[secondary_parameter_name] = val_y
                    try:
                        inst = StrategyRegistry.create(strategy_id, params=cand_params)
                    except DomainValidationError as exc:
                        pt_err: dict[str, object] = {
                            "parameter_value": str(val_x),
                            "grid_index": [x_idx, y_idx],
                            "status": "INVALID_CONSTRAINT",
                            "reason": str(exc),
                            "score": None,
                        }
                        if secondary_parameter_name is not None and val_y is not None:
                            pt_err["secondary_value"] = str(val_y)
                        points.append(pt_err)
                        grid_scores[(x_idx, y_idx)] = None
                        grid_points[(x_idx, y_idx)] = pt_err
                        continue

                    sim = self._engine.simulate_in_memory(
                        spec=ctx.spec,
                        timeframe=ctx.dataset.timeframe,
                        bars=bars_eval,
                        fee_schedule=ctx.fee_schedule,
                        session_minutes=ctx.session_minutes,
                        strategy_id=strategy_id,
                        strategy_params=inst.params,
                        initial_capital=initial_capital,
                        slippage_bps=slippage_bps,
                        risk_config=risk_config,
                        gap_policy=ctx.gap_policy,
                        corporate_actions=ctx.corporate_actions,
                        point_in_time_ca_events=ctx.point_in_time_ca_events,
                        dataset_checksum_sha256=ctx.dataset.checksum_sha256,
                        dataset_status=ctx.dataset.status,
                    )
                    score = extract_objective_score(sim.metrics, clean_obj)
                    if score is not None:
                        valid_scores.append(score)
                    is_base = canonical_params_hash(inst.params) == base_hash
                    if is_base:
                        baseline_score = score
                        baseline_coords = (x_idx, y_idx)
                    ser_m = serialize_metrics(sim.metrics)
                    pt_ok: dict[str, object] = {
                        "parameter_value": str(inst.params[parameter_name]),
                        "grid_index": [x_idx, y_idx],
                        "is_baseline": is_base,
                        "status": "COMPLETED",
                        "score": format_decimal(score) if score is not None else "Unavailable",
                        "total_return_pct": ser_m.get("total_return_pct"),
                        "sharpe_ratio": ser_m.get("sharpe_ratio"),
                        "max_drawdown_pct": ser_m.get("max_drawdown_pct"),
                        "trades_count": len(sim.trades),
                    }
                    if secondary_parameter_name is not None and val_y is not None:
                        pt_ok["secondary_value"] = str(inst.params[secondary_parameter_name])
                    points.append(pt_ok)
                    grid_scores[(x_idx, y_idx)] = score
                    grid_points[(x_idx, y_idx)] = pt_ok

        if not valid_scores:
            raise DomainValidationError(
                "Zero valid sensitivity points produced a defined objective score."
            )

        mean_score = round_money(sum(valid_scores, ZERO) / Decimal(len(valid_scores)))
        min_score = min(valid_scores)
        max_score = max(valid_scores)
        positive_frac = Decimal(sum(1 for s in valid_scores if s > ZERO)) / Decimal(
            len(valid_scores)
        )

        # True adjacent-neighbor comparison and isolated peak vs plateau classification
        nx = len(candidate_values)
        ny = len(y_vals_loop)
        best_coord = max(
            (c for c, s in grid_scores.items() if s is not None),
            key=lambda c: grid_scores[c] or Decimal("-999999"),
        )
        best_score_val = grid_scores[best_coord] or ZERO
        target_coord = baseline_coords if baseline_coords is not None else best_coord
        target_score = grid_scores.get(target_coord)

        def _adj_neighbor_scores(cx: int, cy: int) -> list[Decimal]:
            out_n: list[Decimal] = []
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    if dx == 0 and dy == 0:
                        continue
                    nb = (cx + dx, cy + dy)
                    if 0 <= nb[0] < nx and 0 <= nb[1] < ny:
                        sv = grid_scores.get(nb)
                        if sv is not None:
                            out_n.append(sv)
            return out_n

        plateau_threshold = max(ZERO, best_score_val * Decimal("0.70"))
        plateau_coords: set[tuple[int, int]] = set()
        for cx in range(nx):
            for cy in range(ny):
                sc = grid_scores.get((cx, cy))
                pt_ref = grid_points[(cx, cy)]
                nbs = _adj_neighbor_scores(cx, cy)
                if sc is not None and nbs:
                    nb_mean = round_money(sum(nbs, ZERO) / Decimal(len(nbs)))
                    nb_min = min(nbs)
                    pt_ref["neighbor_mean_score"] = format_decimal(nb_mean)
                    pt_ref["neighbor_min_score"] = format_decimal(nb_min)
                    if abs(sc) > ZERO:
                        pt_ref["local_retention_ratio"] = format_decimal(
                            round_money(nb_mean / abs(sc) if sc > ZERO else ZERO)
                        )
                        pt_ref["cliff_drop_pct"] = format_decimal(
                            round_money(max(ZERO, ((sc - nb_min) / abs(sc)) * Decimal("100")))
                        )
                in_plateau = sc is not None and sc > ZERO and sc >= plateau_threshold
                pt_ref["in_stable_plateau"] = in_plateau
                if in_plateau:
                    plateau_coords.add((cx, cy))

        # Inspect connected plateau clusters (BFS) and immediate neighbor retention at best/base
        visited: set[tuple[int, int]] = set()
        stable_regions: list[dict[str, object]] = []
        for coord in sorted(plateau_coords):
            if coord in visited:
                continue
            comp: list[tuple[int, int]] = []
            queue = [coord]
            visited.add(coord)
            while queue:
                cur = queue.pop(0)
                comp.append(cur)
                for dx, dy in ((-1, 0), (1, 0), (0, -1), (0, 1)):
                    nxt = (cur[0] + dx, cur[1] + dy)
                    if nxt in plateau_coords and nxt not in visited:
                        visited.add(nxt)
                        queue.append(nxt)
            comp_scores: list[Decimal] = [
                sc_v for c in comp if (sc_v := grid_scores.get(c)) is not None
            ]
            stable_regions.append(
                {
                    "cells_count": len(comp),
                    "x_range": [
                        str(candidate_values[min(c[0] for c in comp)]),
                        str(candidate_values[max(c[0] for c in comp)]),
                    ],
                    "y_range": (
                        [
                            str(y_vals_loop[min(c[1] for c in comp)]),
                            str(y_vals_loop[max(c[1] for c in comp)]),
                        ]
                        if secondary_parameter_name is not None
                        else None
                    ),
                    "mean_score": format_decimal(
                        round_money(sum(comp_scores, ZERO) / Decimal(len(comp_scores)))
                    )
                    if comp_scores
                    else "Unavailable",
                }
            )

        plateau_fraction = round_money(
            Decimal(len(plateau_coords)) / Decimal(max(1, len(valid_scores)))
        )
        best_nbs = _adj_neighbor_scores(best_coord[0], best_coord[1])
        best_nb_mean = (
            round_money(sum(best_nbs, ZERO) / Decimal(len(best_nbs))) if best_nbs else None
        )
        best_local_retention = (
            round_money(best_nb_mean / best_score_val)
            if best_nb_mean is not None and best_score_val > ZERO
            else None
        )

        target_nbs = _adj_neighbor_scores(target_coord[0], target_coord[1])
        target_nb_mean = (
            round_money(sum(target_nbs, ZERO) / Decimal(len(target_nbs))) if target_nbs else None
        )

        isolated_peak_detected = False
        if best_score_val > ZERO and best_local_retention is not None:
            if best_local_retention < Decimal("0.50"):
                isolated_peak_detected = True
        if (
            target_score is not None
            and target_nb_mean is not None
            and target_score > ZERO
            and (
                (target_nb_mean > ZERO and target_score > target_nb_mean * Decimal("2"))
                or target_nb_mean <= ZERO
            )
        ):
            isolated_peak_detected = True

        # Fragility detection: backward compatible + neighbor isolation
        fragile = False
        fragility_reasons: list[str] = []
        if positive_frac < Decimal("0.50"):
            fragile = True
            fragility_reasons.append(
                "Fewer than 50% of valid neighboring parameter settings produced positive scores."
            )
        if (
            baseline_score is not None
            and mean_score > ZERO
            and baseline_score > (mean_score * Decimal("2"))
        ):
            fragile = True
            fragility_reasons.append(
                "Baseline score exceeds neighborhood mean by >2x (sharp peak fragility)."
            )
        if isolated_peak_detected:
            fragile = True
            fragility_reasons.append(
                "Isolated optimization peak detected: immediate parameter neighbors drop sharply."
            )
        if baseline_score is not None and min_score < ZERO < baseline_score:
            fragility_reasons.append(
                "At least one valid neighboring setting produced negative performance."
            )

        if isolated_peak_detected:
            plateau_classification = "ISOLATED_PEAK"
        elif fragile:
            plateau_classification = "FRAGILE_SLOPE"
        elif plateau_fraction >= Decimal("0.50"):
            plateau_classification = "BROAD_PLATEAU"
        else:
            plateau_classification = "MODERATE_REGION"

        # Heatmap-ready 2D matrix representation (works for both 1D [ny=1] and 2D grids)
        score_matrix: list[list[str | None]] = []
        return_matrix: list[list[object]] = []
        sharpe_matrix: list[list[object]] = []
        drawdown_matrix: list[list[object]] = []
        trades_matrix: list[list[int | None]] = []
        plateau_mask: list[list[bool]] = []
        for y_i in range(ny):
            s_row: list[str | None] = []
            r_row: list[object] = []
            sh_row: list[object] = []
            d_row: list[object] = []
            t_row: list[int | None] = []
            p_row: list[bool] = []
            for x_i in range(nx):
                pt_c = grid_points[(x_i, y_i)]
                cell_score = pt_c.get("score")
                s_row.append(str(cell_score) if cell_score is not None else None)
                r_row.append(pt_c.get("total_return_pct"))
                sh_row.append(pt_c.get("sharpe_ratio"))
                d_row.append(pt_c.get("max_drawdown_pct"))
                tr_c = pt_c.get("trades_count")
                t_row.append(int(tr_c) if isinstance(tr_c, int) else None)
                p_row.append(bool(pt_c.get("in_stable_plateau", False)))
            score_matrix.append(s_row)
            return_matrix.append(r_row)
            sharpe_matrix.append(sh_row)
            drawdown_matrix.append(d_row)
            trades_matrix.append(t_row)
            plateau_mask.append(p_row)

        heatmap_payload = {
            "x_param": parameter_name,
            "y_param": secondary_parameter_name or "__single_axis__",
            "x_values": [str(v) for v in candidate_values],
            "y_values": [str(v) for v in y_vals_loop]
            if secondary_parameter_name is not None
            else [parameter_name],
            "score_matrix": score_matrix,
            "return_matrix": return_matrix,
            "sharpe_matrix": sharpe_matrix,
            "max_drawdown_matrix": drawdown_matrix,
            "trades_matrix": trades_matrix,
            "plateau_mask": plateau_mask,
            "best_cell": [best_coord[0], best_coord[1]],
        }

        assumptions = {
            "parameter_name": parameter_name,
            "secondary_parameter_name": secondary_parameter_name,
            "objective": clean_obj,
            "evaluation_scope": clean_scope,
            "bars_evaluated": len(bars_eval),
            "gap_policy": ctx.gap_policy,
            "slippage_bps": format_decimal(slippage_bps),
            "fee_schedule_id": ctx.fee_schedule.schedule_id,
            "ca_adjustment_provenance": ctx.ca_adjustment_provenance,
        }
        summary = {
            "baseline_params": serialize_json_value(base_strat.params),
            "is_2d_grid": secondary_parameter_name is not None,
            "valid_points_count": len(valid_scores),
            "baseline_score": format_decimal(baseline_score)
            if baseline_score is not None
            else "Unavailable",
            "best_score": format_decimal(best_score_val),
            "best_neighbor_mean_score": format_decimal(best_nb_mean)
            if best_nb_mean is not None
            else "Unavailable",
            "best_local_retention_ratio": format_decimal(best_local_retention)
            if best_local_retention is not None
            else "Unavailable",
            "neighborhood_mean_score": format_decimal(mean_score),
            "neighborhood_min_score": format_decimal(min_score),
            "neighborhood_max_score": format_decimal(max_score),
            "positive_fraction": format_decimal(round_money(positive_frac)),
            "plateau_fraction": format_decimal(plateau_fraction),
            "plateau_classification": plateau_classification,
            "isolated_peak_detected": isolated_peak_detected,
            "stable_regions": stable_regions,
            "fragile": fragile,
            "fragility_reasons": fragility_reasons,
            "heatmap": heatmap_payload,
            "points": points,
        }
        now_utc = datetime.now(UTC)
        exp = ResearchExperimentModel(
            experiment_type="ROBUSTNESS",
            name=name.strip(),
            status="COMPLETED",
            strategy_id=strategy_id,
            strategy_version=strategy_meta.version,
            dataset_id=ctx.dataset.id,
            dataset_version=ctx.dataset.version,
            dataset_checksum_sha256=ctx.dataset.checksum_sha256,
            timeframe=ctx.dataset.timeframe,
            config_json={
                "analysis_type": "SENSITIVITY",
                "parameter_name": parameter_name,
                "secondary_parameter_name": secondary_parameter_name,
                "evaluation_scope": clean_scope,
            },
            assumptions_json=assumptions,
            summary_json=summary,
            warnings_json=fragility_reasons,
            progress_completed=len(points),
            progress_total=len(points),
            started_at=now_utc,
            completed_at=now_utc,
            created_at=now_utc,
        )
        session.add(exp)
        session.flush()
        rob = RobustnessResultModel(
            experiment_id=exp.id,
            analysis_type="SENSITIVITY",
            sample_size=len(valid_scores),
            sufficient_sample=len(valid_scores) >= 3,
            assumptions_json=assumptions,
            results_json=summary,
            created_at=now_utc,
        )
        session.add(rob)
        session.flush()
        return exp, rob

    def run_overfitting_diagnostics(
        self,
        session: Session,
        *,
        name: str,
        source_experiment_id: uuid.UUID | None = None,
        backtest_run_id: uuid.UUID | None = None,
        num_trials_tested: int = 1,
        in_sample_return_pct: Decimal | None = None,
        out_of_sample_return_pct: Decimal | None = None,
        trial_return_matrix: Sequence[Sequence[Decimal]] | None = None,
        cscv_partitions: int | None = None,
        trade_pnls: Sequence[Decimal] | None = None,
        strategy_params_count: int | None = None,
        request_id: str = "overfitting-diagnostics",
    ) -> tuple[ResearchExperimentModel, RobustnessResultModel]:
        """Compute IS/OOS decay, profit concentration, multiple-testing, DSR, and CSCV PBO."""
        is_ret = in_sample_return_pct
        oos_ret = out_of_sample_return_pct
        param_stability: Decimal | None = None
        effective_trials = num_trials_tested
        returns_arr: np.ndarray = np.asarray([], dtype=float)
        src_strategy: str | None = None
        src_dataset: uuid.UUID | None = None
        warnings: list[str] = []

        trials_sharpes: list[float] = []
        is_sharpe_dec: Decimal | None = None
        oos_sharpe_dec: Decimal | None = None
        is_dd_dec: Decimal | None = None
        oos_dd_dec: Decimal | None = None
        selection_bias_pct: Decimal | None = None
        wf_oos_pnls: list[float] = []
        wf_oos_rets: list[float] = []
        periods_per_year: float | None = 252.0
        annualization_basis = "daily_equivalent_default"
        pbo_matrix: np.ndarray | None = None
        pbo_skip_reason: str | None = None
        if trial_return_matrix is not None:
            if len(trial_return_matrix) < 2:
                raise DomainValidationError(
                    "trial_return_matrix must contain at least 2 trial rows."
                )
            if len(trial_return_matrix) > 200:
                raise DomainValidationError("trial_return_matrix exceeds maximum 200 trials limit.")
            row_lens = {len(row) for row in trial_return_matrix}
            if len(row_lens) != 1:
                raise DomainValidationError(
                    "All rows in trial_return_matrix must have equal observation lengths."
                )
            pbo_matrix = np.asarray(
                [[float(v) for v in row] for row in trial_return_matrix],
                dtype=float,
            )
            if int(pbo_matrix.size) > 25_000:
                raise DomainValidationError(
                    f"trial_return_matrix size ({int(pbo_matrix.size)}) exceeds 25000 cap."
                )
            effective_trials = max(effective_trials, int(pbo_matrix.shape[0]))
        if source_experiment_id is not None:
            src_exp = session.get(ResearchExperimentModel, source_experiment_id)
            if src_exp is None:
                raise ResourceNotFoundError(
                    f"Source research experiment '{source_experiment_id}' not found."
                )
            src_strategy = src_exp.strategy_id
            src_dataset = src_exp.dataset_id
            if src_exp.experiment_type == "WALK_FORWARD":
                windows = list(
                    session.execute(
                        select(WalkForwardWindowModel)
                        .where(WalkForwardWindowModel.experiment_id == src_exp.id)
                        .order_by(WalkForwardWindowModel.window_index.asc())
                    )
                    .scalars()
                    .all()
                )
                val_rets = [
                    Decimal(str(w.val_metrics_json["total_return_pct"]))
                    for w in windows
                    if w.val_metrics_json.get("total_return_pct") is not None
                    and str(w.val_metrics_json.get("total_return_pct")) != "Unavailable"
                ]
                oos_rets = [
                    w.oos_net_return_pct for w in windows if w.oos_net_return_pct is not None
                ]
                val_shs = [
                    Decimal(str(w.val_metrics_json["sharpe_ratio"]))
                    for w in windows
                    if w.val_metrics_json.get("sharpe_ratio") is not None
                    and str(w.val_metrics_json.get("sharpe_ratio")) != "Unavailable"
                ]
                oos_shs = [
                    Decimal(str(w.oos_metrics_json["sharpe_ratio"]))
                    for w in windows
                    if w.oos_metrics_json.get("sharpe_ratio") is not None
                    and str(w.oos_metrics_json.get("sharpe_ratio")) != "Unavailable"
                ]
                val_dds = [
                    Decimal(str(w.val_metrics_json["max_drawdown_pct"]))
                    for w in windows
                    if w.val_metrics_json.get("max_drawdown_pct") is not None
                    and str(w.val_metrics_json.get("max_drawdown_pct")) != "Unavailable"
                ]
                oos_dds = [
                    Decimal(str(w.oos_metrics_json["max_drawdown_pct"]))
                    for w in windows
                    if w.oos_metrics_json.get("max_drawdown_pct") is not None
                    and str(w.oos_metrics_json.get("max_drawdown_pct")) != "Unavailable"
                ]
                if val_rets:
                    is_ret = round_money(sum(val_rets, ZERO) / Decimal(len(val_rets)))
                if oos_rets:
                    oos_ret = round_money(sum(oos_rets, ZERO) / Decimal(len(oos_rets)))
                if val_shs:
                    is_sharpe_dec = round_money(sum(val_shs, ZERO) / Decimal(len(val_shs)))
                if oos_shs:
                    oos_sharpe_dec = round_money(sum(oos_shs, ZERO) / Decimal(len(oos_shs)))
                if val_dds:
                    is_dd_dec = round_money(sum(val_dds, ZERO) / Decimal(len(val_dds)))
                if oos_dds:
                    oos_dd_dec = round_money(sum(oos_dds, ZERO) / Decimal(len(oos_dds)))
                hashes = {canonical_params_hash(w.selected_params_json) for w in windows}
                if len(windows) > 1:
                    param_stability = round_money(
                        Decimal("1") - (Decimal(len(hashes) - 1) / Decimal(len(windows)))
                    )
                else:
                    param_stability = Decimal("1.00")
                cand_cnt = src_exp.config_json.get("candidate_count")
                if isinstance(cand_cnt, int) and cand_cnt > effective_trials:
                    effective_trials = cand_cnt
                src_sum = dict(src_exp.summary_json or {})
                raw_st_pnls = src_sum.get("oos_stitched_trade_pnls")
                if isinstance(raw_st_pnls, list):
                    wf_oos_pnls = [float(str(x)) for x in raw_st_pnls]
                raw_st_rets = src_sum.get("oos_stitched_bar_returns")
                if isinstance(raw_st_rets, list):
                    wf_oos_rets = [float(str(x)) for x in raw_st_rets]
            elif src_exp.experiment_type == "OPTIMIZATION":
                trials = list(
                    session.execute(
                        select(OptimizationTrialModel).where(
                            OptimizationTrialModel.experiment_id == src_exp.id
                        )
                    )
                    .scalars()
                    .all()
                )
                effective_trials = max(effective_trials, len(trials))
                trial_val_rets: list[Decimal] = []
                for t in trials:
                    if t.val_metrics_json:
                        raw_sr = t.val_metrics_json.get("sharpe_ratio")
                        if raw_sr is not None and str(raw_sr).strip() != "Unavailable":
                            trials_sharpes.append(float(str(raw_sr)))
                        raw_tr = t.val_metrics_json.get("total_return_pct")
                        if raw_tr is not None and str(raw_tr).strip() != "Unavailable":
                            trial_val_rets.append(Decimal(str(raw_tr)))
                sel = next((t for t in trials if t.is_selected), None)
                if sel and sel.val_metrics_json:
                    raw_val_ret = sel.val_metrics_json.get("total_return_pct")
                    if raw_val_ret is not None and str(raw_val_ret).strip() != "Unavailable":
                        is_ret = Decimal(str(raw_val_ret))
                        if trial_val_rets:
                            med_ret = Decimal(
                                str(float(np.median([float(r) for r in trial_val_rets])))
                            )
                            selection_bias_pct = round_money(is_ret - med_ret)
                    raw_vsh = sel.val_metrics_json.get("sharpe_ratio")
                    if raw_vsh is not None and str(raw_vsh).strip() != "Unavailable":
                        is_sharpe_dec = Decimal(str(raw_vsh))
                final_oos = (src_exp.summary_json or {}).get("final_oos_evaluation")
                if isinstance(final_oos, dict):
                    oos_m = final_oos.get("metrics")
                    if isinstance(oos_m, dict):
                        raw_oos_ret = oos_m.get("total_return_pct")
                        if raw_oos_ret is not None and str(raw_oos_ret).strip() != "Unavailable":
                            oos_ret = Decimal(str(raw_oos_ret))
                        raw_osh = oos_m.get("sharpe_ratio")
                        if raw_osh is not None and str(raw_osh).strip() != "Unavailable":
                            oos_sharpe_dec = Decimal(str(raw_osh))
                if pbo_matrix is None and src_exp.dataset_id is not None and src_exp.strategy_id:
                    completed_trials = [t for t in trials if t.status == "COMPLETED"]
                    cfg = src_exp.config_json or {}
                    tr_b = int(str(cfg.get("train_bars", 0)))
                    va_b = int(str(cfg.get("val_bars", 0)))
                    pg_b = int(str(cfg.get("purge_bars", 0)))
                    is_bar_count = tr_b + pg_b + va_b
                    if len(completed_trials) < 2 or is_bar_count < 21:
                        pbo_skip_reason = (
                            "Optimization experiment needs >= 2 completed trials and >= 21 "
                            "in-sample bars for CSCV PBO."
                        )
                    elif len(completed_trials) > self._settings.MAX_OPTIMIZATION_TRIALS_CAP:
                        pbo_skip_reason = (
                            f"Optimization experiment has {len(completed_trials)} completed trials "
                            f"(> {self._settings.MAX_OPTIMIZATION_TRIALS_CAP} automatic CSCV "
                            "replay limit); supply trial_return_matrix."
                        )
                    else:
                        try:
                            assump = src_exp.assumptions_json or {}
                            raw_st = assump.get("start_timestamp")
                            raw_et = assump.get("end_timestamp")
                            opt_st = (
                                datetime.fromisoformat(str(raw_st).replace("Z", "+00:00"))
                                if raw_st
                                else None
                            )
                            opt_et = (
                                datetime.fromisoformat(str(raw_et).replace("Z", "+00:00"))
                                if raw_et
                                else None
                            )
                            raw_rc = assump.get("risk_config")
                            opt_rc: BacktestRiskConfig | None = None
                            if isinstance(raw_rc, dict) and raw_rc:
                                opt_rc = BacktestRiskConfig(
                                    max_position_pct=Decimal(
                                        str(raw_rc.get("max_position_pct", "0.95"))
                                    ),
                                    max_order_notional=Decimal(
                                        str(raw_rc.get("max_order_notional", "10000000.00"))
                                    ),
                                    max_daily_loss=Decimal(
                                        str(raw_rc.get("max_daily_loss", "10000000.00"))
                                    ),
                                    max_drawdown_pct=Decimal(
                                        str(raw_rc.get("max_drawdown_pct", "0.95"))
                                    ),
                                )
                            opt_ca_prov = assump.get("ca_adjustment_provenance")
                            opt_adj_mode = (
                                str(opt_ca_prov.get("adjustment_mode", "DATASET_DEFAULT"))
                                if isinstance(opt_ca_prov, dict)
                                else "DATASET_DEFAULT"
                            )
                            opt_ca_pol = (
                                str(opt_ca_prov.get("eligibility_policy", "VERIFIED_ONLY"))
                                if isinstance(opt_ca_prov, dict)
                                else "VERIFIED_ONLY"
                            )
                            opt_inc_div = (
                                bool(opt_ca_prov.get("include_dividends", False))
                                if isinstance(opt_ca_prov, dict)
                                else False
                            )
                            opt_r_pol = (
                                str(opt_ca_prov["rights_entitlement_policy"])
                                if isinstance(opt_ca_prov, dict)
                                and opt_ca_prov.get("rights_entitlement_policy")
                                else None
                            )
                            opt_r_px = (
                                Decimal(str(opt_ca_prov["rights_entitlement_sale_price"]))
                                if isinstance(opt_ca_prov, dict)
                                and opt_ca_prov.get("rights_entitlement_sale_price") is not None
                                else None
                            )
                            sim_ctx = load_simulation_context(
                                session,
                                dataset_id=src_exp.dataset_id,
                                start_timestamp=opt_st,
                                end_timestamp=opt_et,
                                gap_policy=str(assump.get("gap_policy", "REJECT_INCOMPLETE")),
                                fee_schedule_code=str(assump.get("fee_schedule_id"))
                                if assump.get("fee_schedule_id")
                                else None,
                                adjustment_mode=opt_adj_mode,
                                ca_eligibility_policy=opt_ca_pol,
                                include_dividend_adjustments=opt_inc_div,
                                rights_entitlement_policy=opt_r_pol,
                                rights_entitlement_sale_price=opt_r_px,
                            )
                            # Evaluate train & val separately across purge_bars (matches optimizer)
                            wu_b = int(str(cfg.get("warmup_bars", 0)))
                            tr_slice = sim_ctx.bars[: min(len(sim_ctx.bars), tr_b)]
                            val_start_idx = tr_b + pg_b
                            val_end_idx = min(len(sim_ctx.bars), tr_b + pg_b + va_b)
                            val_ctx_start = max(0, val_start_idx - wu_b)
                            val_slice = sim_ctx.bars[val_ctx_start:val_end_idx]
                            init_cap = Decimal(str(assump.get("initial_capital", "100000.00")))
                            slip = Decimal(str(assump.get("slippage_bps", "5")))
                            vol_imp = Decimal(str(assump.get("volume_impact_bps", "0")))
                            sprd = Decimal(str(assump.get("spread_bps", "0")))
                            delay_b = int(str(assump.get("execution_delay_bars", 0) or 0))
                            part_rate = Decimal(str(assump.get("max_participation_rate", "0.10")))
                            if len(tr_slice) >= 5 and (val_end_idx - val_start_idx) >= 3:
                                mat_rows: list[list[float]] = []
                                for t in completed_trials:
                                    sim_tr = self._engine.simulate_in_memory(
                                        spec=sim_ctx.spec,
                                        timeframe=sim_ctx.timeframe,
                                        bars=tr_slice,
                                        fee_schedule=sim_ctx.fee_schedule,
                                        session_minutes=sim_ctx.session_minutes,
                                        strategy_id=src_exp.strategy_id,
                                        strategy_params=dict(t.params_json),
                                        initial_capital=init_cap,
                                        slippage_bps=slip,
                                        volume_impact_bps=vol_imp,
                                        spread_bps=sprd,
                                        execution_delay_bars=delay_b,
                                        max_participation_rate=part_rate,
                                        risk_config=opt_rc,
                                        gap_policy=sim_ctx.gap_policy,
                                        corporate_actions=sim_ctx.corporate_actions,
                                        point_in_time_ca_events=sim_ctx.point_in_time_ca_events,
                                        rights_entitlement_policy=sim_ctx.rights_entitlement_policy,
                                        rights_entitlement_sale_price=(
                                            sim_ctx.rights_entitlement_sale_price
                                        ),
                                        eval_start_bar_index=0,
                                    )
                                    sim_val = self._engine.simulate_in_memory(
                                        spec=sim_ctx.spec,
                                        timeframe=sim_ctx.timeframe,
                                        bars=val_slice,
                                        fee_schedule=sim_ctx.fee_schedule,
                                        session_minutes=sim_ctx.session_minutes,
                                        strategy_id=src_exp.strategy_id,
                                        strategy_params=dict(t.params_json),
                                        initial_capital=init_cap,
                                        slippage_bps=slip,
                                        volume_impact_bps=vol_imp,
                                        spread_bps=sprd,
                                        execution_delay_bars=delay_b,
                                        max_participation_rate=part_rate,
                                        risk_config=opt_rc,
                                        gap_policy=sim_ctx.gap_policy,
                                        corporate_actions=sim_ctx.corporate_actions,
                                        point_in_time_ca_events=sim_ctx.point_in_time_ca_events,
                                        rights_entitlement_policy=sim_ctx.rights_entitlement_policy,
                                        rights_entitlement_sale_price=(
                                            sim_ctx.rights_entitlement_sale_price
                                        ),
                                        eval_start_bar_index=val_start_idx - val_ctx_start,
                                    )
                                    t_rets: list[float] = []
                                    for seg_pts in (sim_tr.equity_points, sim_val.equity_points):
                                        for b_idx in range(1, len(seg_pts)):
                                            p_eq = float(seg_pts[b_idx - 1].equity)
                                            c_eq = float(seg_pts[b_idx].equity)
                                            t_rets.append(
                                                (c_eq - p_eq) / p_eq if p_eq > 0.0 else 0.0
                                            )
                                    mat_rows.append(t_rets)
                                if (
                                    mat_rows
                                    and len({len(r) for r in mat_rows}) == 1
                                    and len(mat_rows[0]) >= MIN_PBO_OBSERVATIONS
                                ):
                                    pbo_matrix = np.asarray(mat_rows, dtype=float)
                        except DomainValidationError as exc:
                            pbo_skip_reason = f"CSCV IS trial matrix unavailable: {exc}"

        loaded_run: BacktestRunModel | None = None
        src_strategy_ver: str | None = None
        src_dataset_ver: int | None = None
        src_dataset_checksum: str | None = None
        src_timeframe: str | None = None
        conc_trade_pnls: list[float] = [float(x) for x in trade_pnls] if trade_pnls else []
        conc_trade_ts: list[datetime] | None = None
        conc_cap = 100_000.0
        src_exp_meta: ResearchExperimentModel | None = None
        if source_experiment_id is not None:
            src_exp_meta = session.get(ResearchExperimentModel, source_experiment_id)
            if src_exp_meta is not None:
                src_strategy_ver = src_exp_meta.strategy_version
                src_dataset_ver = src_exp_meta.dataset_version
                src_dataset_checksum = src_exp_meta.dataset_checksum_sha256
                src_timeframe = src_exp_meta.timeframe
        if backtest_run_id is not None:
            loaded_run, bt_pnls, bar_rets = self._load_backtest_series(session, backtest_run_id)
            returns_arr = np.asarray(bar_rets, dtype=float)
            if not conc_trade_pnls:
                conc_trade_pnls = bt_pnls
                conc_cap = float(loaded_run.initial_capital)
                bt_trades = list(
                    session.execute(
                        select(BacktestTradeModel)
                        .where(BacktestTradeModel.backtest_run_id == loaded_run.id)
                        .order_by(BacktestTradeModel.exit_bar_index.asc())
                    )
                    .scalars()
                    .all()
                )
                conc_trade_ts = [t.exit_timestamp for t in bt_trades]
            src_strategy = src_strategy or loaded_run.strategy_id
            src_strategy_ver = src_strategy_ver or loaded_run.strategy_version
            src_dataset = src_dataset or loaded_run.dataset_id
            src_dataset_ver = src_dataset_ver or loaded_run.dataset_version
            src_dataset_checksum = src_dataset_checksum or loaded_run.dataset_checksum_sha256
            src_timeframe = src_timeframe or loaded_run.timeframe
            ppy_pair = compute_periods_per_year(
                loaded_run.timeframe,
                session_minutes_per_day=loaded_run.session_minutes_per_day,
            )
            if ppy_pair is not None:
                periods_per_year = float(ppy_pair[0])
                annualization_basis = (
                    f"run_{loaded_run.timeframe}_session_{loaded_run.session_minutes_per_day}m"
                )
            else:
                periods_per_year = None
                annualization_basis = "UNAVAILABLE"
        elif wf_oos_rets:
            returns_arr = np.asarray(wf_oos_rets, dtype=float)
            if not conc_trade_pnls and wf_oos_pnls:
                conc_trade_pnls = wf_oos_pnls

        free_params_cnt = strategy_params_count
        if free_params_cnt is None and src_strategy is not None:
            try:
                free_params_cnt = max(
                    1, len(StrategyRegistry.get_metadata(src_strategy).parameters)
                )
            except Exception:
                free_params_cnt = 1
        if free_params_cnt is None:
            free_params_cnt = 1

        decay_pct: str = "Unavailable"
        overfitting_risk_flag = False
        if is_ret is not None and oos_ret is not None:
            if is_ret > ZERO:
                decay_val = round_money(((is_ret - oos_ret) / abs(is_ret)) * Decimal("100"))
                decay_pct = format_decimal(decay_val)
                if decay_val > Decimal("50") or oos_ret < ZERO:
                    overfitting_risk_flag = True
                    warnings.append(
                        f"Severe IS->OOS return degradation ({decay_pct}% decay); "
                        "potential overfitting."
                    )
            elif oos_ret < is_ret and oos_ret < ZERO:
                overfitting_risk_flag = True
                warnings.append(
                    f"Non-positive IS return ({format_decimal(round_money(is_ret))}%) deteriorated "
                    f"further out-of-sample ({format_decimal(round_money(oos_ret))}%)."
                )

        sharpe_decay_pct: str = "Unavailable"
        if is_sharpe_dec is not None and oos_sharpe_dec is not None and is_sharpe_dec > ZERO:
            sharpe_decay_val = round_money(
                ((is_sharpe_dec - oos_sharpe_dec) / abs(is_sharpe_dec)) * Decimal("100")
            )
            sharpe_decay_pct = format_decimal(sharpe_decay_val)
            if sharpe_decay_val > Decimal("50"):
                overfitting_risk_flag = True
                warnings.append(f"Sharpe ratio decayed by {sharpe_decay_pct}% out-of-sample.")

        dd_expansion_ratio: str = "Unavailable"
        if is_dd_dec is not None and oos_dd_dec is not None and is_dd_dec > ZERO:
            dd_exp_val = round_money(oos_dd_dec / is_dd_dec)
            dd_expansion_ratio = format_decimal(dd_exp_val)
            if dd_exp_val > Decimal("2.0"):
                overfitting_risk_flag = True
                warnings.append(
                    f"Out-of-sample drawdown expanded by {dd_expansion_ratio}x vs validation."
                )

        if periods_per_year is None:
            dsr_report: dict[str, object] = {
                "status": "Unavailable",
                "reason": (
                    f"Annualization frequency unverified for timeframe '{src_timeframe or ''}'."
                ),
                "deflated_sharpe_ratio": "Unavailable",
                "observed_sharpe_annualized": "Unavailable",
                "expected_max_null_sharpe": "Unavailable",
            }
        else:
            dsr_rf = float(loaded_run.risk_free_rate) if loaded_run is not None else 0.0
            dsr_report = _compute_deflated_sharpe_ratio(
                returns_arr,
                num_trials=effective_trials,
                periods_per_year=periods_per_year,
                risk_free_rate=dsr_rf,
                trial_sharpe_ratios_ann=trials_sharpes or None,
            )
        if dsr_report.get("status") == "Unavailable":
            warnings.append(str(dsr_report.get("reason", "DSR unavailable.")))

        if param_stability is not None and param_stability < Decimal("0.50"):
            overfitting_risk_flag = True
            warnings.append(
                f"Low walk-forward parameter stability ({format_decimal(param_stability)})."
            )

        if pbo_matrix is not None:
            pbo_report = _compute_cscv_pbo(pbo_matrix, num_partitions=cscv_partitions)
            if pbo_report.get("status") == "COMPUTED" and Decimal(str(pbo_report["pbo"])) > Decimal(
                "0.50"
            ):
                overfitting_risk_flag = True
                warnings.append(
                    f"High CSCV Probability of Backtest Overfitting (PBO={pbo_report['pbo']}); "
                    "majority of CSCV halves inverted IS rank OOS."
                )
        else:
            pbo_report = {
                "status": "Unavailable",
                "reason": pbo_skip_reason
                or (
                    "Probability of Backtest Overfitting (PBO) requires an aligned "
                    "trial-by-period return matrix across Combinatorially Symmetric "
                    "Cross-Validation (CSCV) slices; single-run summary records are insufficient."
                ),
                "pbo": "Unavailable",
                "observation_requirements": {
                    "min_eligible_trials": MIN_PBO_ELIGIBLE_TRIALS,
                    "min_observations": MIN_PBO_OBSERVATIONS,
                    "min_blocks": 4,
                    "min_observations_per_block": 4,
                    "std_tolerance": DEFAULT_PBO_STD_TOLERANCE,
                },
                "assumptions": {
                    "eligibility_policy": (
                        "IS and OOS partition return std > std_tolerance; no zero substitution."
                    ),
                },
                "limitations": (
                    "Without aligned per-period trial return vectors, PBO cannot be computed and "
                    "is never fabricated from scalar optimization summaries."
                ),
            }

        profit_conc = _compute_profit_concentration(
            conc_trade_pnls,
            trade_timestamps=conc_trade_ts,
            initial_capital=conc_cap,
        )
        if profit_conc.get("profit_concentration_warning") is True:
            overfitting_risk_flag = True
            warnings.append(
                "Profit concentration risk: performance depends heavily on top outlier trade(s)."
            )

        multi_test_rf = float(loaded_run.risk_free_rate) if loaded_run is not None else 0.0
        multiple_testing = _compute_multiple_testing_diagnostics(
            returns_arr,
            num_trials=effective_trials,
            periods_per_year=periods_per_year,
            risk_free_rate=multi_test_rf,
            trial_matrix=pbo_matrix,
        )
        if (
            multiple_testing.get("status") == "COMPUTED"
            and effective_trials > 1
            and multiple_testing.get("passes_multiple_testing_5pct") is False
        ):
            warnings.append(
                f"Observed Sharpe does not clear Bonferroni 5% multiple-testing cutoff "
                f"(N_eff={multiple_testing.get('effective_independent_trials')})."
            )

        sample_diag = _compute_sample_size_diagnostics(
            bars_count=len(returns_arr),
            trades_count=len(conc_trade_pnls),
            free_params_count=free_params_cnt,
            effective_trials=effective_trials,
        )
        raw_sample_warnings = sample_diag.get("warnings")
        if isinstance(raw_sample_warnings, list):
            for sw in raw_sample_warnings:
                if isinstance(sw, str):
                    warnings.append(sw)

        sufficient = (
            dsr_report.get("status") == "COMPUTED"
            or pbo_report.get("status") == "COMPUTED"
            or (is_ret is not None and oos_ret is not None)
        )
        results: dict[str, object] = {
            "in_sample_return_pct": format_decimal(round_money(is_ret))
            if is_ret is not None
            else "Unavailable",
            "out_of_sample_return_pct": format_decimal(round_money(oos_ret))
            if oos_ret is not None
            else "Unavailable",
            "is_vs_oos_decay_pct": decay_pct,
            "is_sharpe_ratio": format_decimal(round_money(is_sharpe_dec))
            if is_sharpe_dec is not None
            else "Unavailable",
            "oos_sharpe_ratio": format_decimal(round_money(oos_sharpe_dec))
            if oos_sharpe_dec is not None
            else "Unavailable",
            "sharpe_degradation_pct": sharpe_decay_pct,
            "drawdown_expansion_ratio": dd_expansion_ratio,
            "selection_bias_estimate_pct": format_decimal(selection_bias_pct)
            if selection_bias_pct is not None
            else "Unavailable",
            "parameter_stability_ratio": format_decimal(param_stability)
            if param_stability is not None
            else "Unavailable",
            "effective_trials_tested": effective_trials,
            "deflated_sharpe_analysis": dsr_report,
            "pbo_analysis": pbo_report,
            "profit_concentration": profit_conc,
            "multiple_testing_diagnostics": multiple_testing,
            "sample_size_diagnostics": sample_diag,
            "overfitting_warning_triggered": overfitting_risk_flag,
        }
        assumptions: dict[str, object] = {
            "min_dsr_observations": MIN_DSR_OBSERVATIONS,
            "periods_per_year": periods_per_year,
            "risk_free_rate": format_decimal(round_money(loaded_run.risk_free_rate))
            if loaded_run is not None
            else "0",
            "annualization_basis": annualization_basis,
            "effective_trials_tested": effective_trials,
            "multiple_testing_awareness": f"Evaluated against {effective_trials} trial(s).",
            "ca_adjustment_provenance": extract_ca_provenance_for_research(
                session, backtest_run=loaded_run, experiment=src_exp_meta
            ),
            "disclaimer": "Statistical overfitting diagnostics cannot prove future OOS edge.",
        }
        if pbo_matrix is not None and int(pbo_matrix.size) <= 25_000:
            mat_list = [[round(float(val), 12) for val in row] for row in pbo_matrix.tolist()]
            mat_bytes = json.dumps(mat_list, separators=(",", ":")).encode("utf-8")
            assumptions["cscv_source_matrix"] = mat_list
            assumptions["cscv_source_matrix_sha256"] = hashlib.sha256(mat_bytes).hexdigest()
            assumptions["cscv_partitions"] = pbo_report.get("partitions_s", cscv_partitions)
            assumptions["cscv_std_tolerance"] = DEFAULT_PBO_STD_TOLERANCE
        now_utc = datetime.now(UTC)
        exp = ResearchExperimentModel(
            experiment_type="ROBUSTNESS",
            name=name.strip(),
            status="COMPLETED",
            strategy_id=src_strategy,
            strategy_version=src_strategy_ver,
            dataset_id=src_dataset,
            dataset_version=src_dataset_ver,
            dataset_checksum_sha256=src_dataset_checksum,
            timeframe=src_timeframe,
            config_json={
                "analysis_type": "OVERFITTING",
                "source_experiment_id": str(source_experiment_id) if source_experiment_id else None,
            },
            assumptions_json=assumptions,
            summary_json=results,
            warnings_json=warnings,
            progress_completed=1,
            progress_total=1,
            started_at=now_utc,
            completed_at=now_utc,
            created_at=now_utc,
        )
        session.add(exp)
        session.flush()
        rob = RobustnessResultModel(
            experiment_id=exp.id,
            backtest_run_id=loaded_run.id if loaded_run else None,
            analysis_type="OVERFITTING",
            sample_size=len(returns_arr),
            sufficient_sample=sufficient,
            assumptions_json=assumptions,
            results_json=results,
            created_at=now_utc,
        )
        session.add(rob)
        session.flush()
        return exp, rob
