"""Independent quantitative reference implementation for Phase 5.4 validation.

CRITICAL ISOLATION INVARIANT:
This module intentionally imports ZERO modules from `backend.*`. Every metric,
portfolio estimator, statistical overfitting diagnostic, and hand-calculated reference
dataset is implemented independently using Python standard library, NumPy, and SciPy
so production calculations can be cross-checked without shared-code bias.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal
import itertools
import math
import statistics

import numpy as np
from scipy import optimize, stats

_TIMEFRAME_MINUTES: dict[str, int | None] = {
    "1d": None,
    "1h": 60,
    "15m": 15,
    "5m": 5,
    "1m": 1,
}


def ref_norm_cdf(z: float) -> float:
    """Standard normal CDF via exact math.erf."""
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def ref_periods_per_year(
    timeframe: str,
    *,
    session_minutes_per_day: int = 390,
    trading_sessions_per_year: int = 252,
) -> float | None:
    """Independent periods/year calculation matching exchange calendar definitions."""
    tf = timeframe.strip()
    if tf not in _TIMEFRAME_MINUTES:
        return None
    mins = _TIMEFRAME_MINUTES[tf]
    if mins is None:
        return float(trading_sessions_per_year)
    return float(trading_sessions_per_year) * (float(session_minutes_per_day) / float(mins))


@dataclass(frozen=True)
class RefEquityPoint:
    timestamp: datetime
    equity: Decimal


@dataclass(frozen=True)
class RefTrade:
    net_pnl: Decimal


def reference_backtest_metrics(
    *,
    initial_capital: Decimal,
    equity_points: Sequence[RefEquityPoint],
    trades: Sequence[RefTrade],
    timeframe: str = "1d",
    risk_free_rate: Decimal = Decimal("0"),
    session_minutes_per_day: int = 390,
    trading_sessions_per_year: int = 252,
) -> dict[str, float | int | None]:
    """Compute full performance metrics from scratch using independent loops & math."""
    if not initial_capital.is_finite() or initial_capital <= Decimal("0"):
        raise ValueError("initial_capital must be finite and strictly positive.")
    if not equity_points:
        return {
            "total_return_pct": 0.0,
            "cagr_pct": None,
            "annualized_return_pct": None,
            "annualized_volatility_pct": None,
            "sharpe_ratio": None,
            "sortino_ratio": None,
            "calmar_ratio": None,
            "recovery_factor": None,
            "max_drawdown_pct": 0.0,
            "max_drawdown_amount": 0.0,
            "max_drawdown_duration_bars": 0,
            "max_drawdown_duration_hours": 0.0,
            "win_rate_pct": None,
            "profit_factor": None,
            "expectancy": None,
        }

    for pt in equity_points:
        if not pt.equity.is_finite():
            raise ValueError("equity_points contains non-finite equity.")

    final_eq = equity_points[-1].equity
    net_pnl = final_eq - initial_capital
    total_ret_pct = float((net_pnl / initial_capital) * Decimal("100"))

    periods_yr = ref_periods_per_year(
        timeframe,
        session_minutes_per_day=session_minutes_per_day,
        trading_sessions_per_year=trading_sessions_per_year,
    )

    span_days = (equity_points[-1].timestamp - equity_points[0].timestamp).total_seconds() / 86400.0
    cagr_pct: float | None = None
    if (
        periods_yr is not None
        and len(equity_points) >= 2
        and span_days >= 1.0
        and final_eq > Decimal("0")
    ):
        try:
            cagr_pct = (
                math.pow(float(final_eq / initial_capital), 365.25 / span_days) - 1.0
            ) * 100.0
            if not math.isfinite(cagr_pct) or abs(cagr_pct) > 1e11:
                cagr_pct = None
        except OverflowError:
            cagr_pct = None

    bar_rets: list[float] = []
    truncated = False
    for prev, cur in zip(equity_points, equity_points[1:], strict=False):
        if prev.equity > Decimal("0"):
            bar_rets.append(float((cur.equity - prev.equity) / prev.equity))
        else:
            truncated = True

    ann_ret_pct: float | None = None
    ann_vol_pct: float | None = None
    sharpe: float | None = None
    sortino: float | None = None
    if periods_yr is not None:
        if len(bar_rets) >= 1 and not truncated and final_eq > Decimal("0"):
            try:
                ann_ret_pct = (
                    math.pow(float(final_eq / initial_capital), periods_yr / len(bar_rets)) - 1.0
                ) * 100.0
                if not math.isfinite(ann_ret_pct) or abs(ann_ret_pct) > 1e11:
                    ann_ret_pct = None
            except OverflowError:
                ann_ret_pct = None
        if len(bar_rets) >= 2:
            rf_per = math.pow(1.0 + float(risk_free_rate), 1.0 / periods_yr) - 1.0
            excess = [r - rf_per for r in bar_rets]
            mean_ex = math.fsum(excess) / len(excess)
            mean_r = math.fsum(bar_rets) / len(bar_rets)
            var_r = math.fsum((r - mean_r) ** 2 for r in bar_rets) / (len(bar_rets) - 1)
            std_r = math.sqrt(var_r)
            ann_vol_pct = std_r * math.sqrt(periods_yr) * 100.0
            if std_r > 1e-12:
                sharpe = (mean_ex / std_r) * math.sqrt(periods_yr)
            downside_sq = math.fsum(min(ex, 0.0) ** 2 for ex in excess) / len(excess)
            down_dev = math.sqrt(downside_sq)
            if down_dev > 1e-12:
                sortino = (mean_ex / down_dev) * math.sqrt(periods_yr)

    peak = initial_capital
    peak_idx = 0
    dd_start: int | None = None
    max_dd_amt = Decimal("0")
    max_dd_pct = Decimal("0")
    max_dd_bars = 0
    max_dd_secs = 0.0
    for idx, pt in enumerate(equity_points):
        if pt.equity >= peak:
            peak = pt.equity
            peak_idx = idx
            dd_start = None
        else:
            if dd_start is None:
                dd_start = peak_idx
            amt = peak - pt.equity
            pct = (amt / peak) * Decimal("100") if peak > Decimal("0") else Decimal("0")
            if amt > max_dd_amt:
                max_dd_amt = amt
            if pct > max_dd_pct:
                max_dd_pct = pct
            bars_dur = max(1, idx - dd_start)
            secs_dur = (pt.timestamp - equity_points[dd_start].timestamp).total_seconds()
            max_dd_bars = max(max_dd_bars, bars_dur)
            max_dd_secs = max(max_dd_secs, secs_dur)

    calmar: float | None = None
    if cagr_pct is not None and max_dd_pct > Decimal("0"):
        calmar = cagr_pct / float(max_dd_pct)
    rec_factor = float(net_pnl / max_dd_amt) if max_dd_amt > Decimal("0") else None

    win_rate: float | None = None
    profit_factor: float | None = None
    expectancy: float | None = None
    if trades:
        wins = [t.net_pnl for t in trades if t.net_pnl > Decimal("0")]
        losses = [t.net_pnl for t in trades if t.net_pnl < Decimal("0")]
        win_rate = float((Decimal(len(wins)) / Decimal(len(trades))) * Decimal("100"))
        expectancy = float(sum((t.net_pnl for t in trades), Decimal("0")) / Decimal(len(trades)))
        loss_abs = abs(sum(losses, Decimal("0")))
        if loss_abs > Decimal("0"):
            profit_factor = float(sum(wins, Decimal("0")) / loss_abs)

    return {
        "total_return_pct": total_ret_pct,
        "cagr_pct": cagr_pct,
        "annualized_return_pct": ann_ret_pct,
        "annualized_volatility_pct": ann_vol_pct,
        "sharpe_ratio": sharpe,
        "sortino_ratio": sortino,
        "calmar_ratio": calmar,
        "recovery_factor": rec_factor,
        "max_drawdown_pct": float(max_dd_pct),
        "max_drawdown_amount": float(max_dd_amt),
        "max_drawdown_duration_bars": max_dd_bars,
        "max_drawdown_duration_hours": max_dd_secs / 3600.0,
        "win_rate_pct": win_rate,
        "profit_factor": profit_factor,
        "expectancy": expectancy,
    }


def reference_portfolio_analytics(
    returns_matrix: np.ndarray,
    weights: np.ndarray,
    *,
    periods_per_year: float = 252.0,
    risk_free_rate: float = 0.0,
) -> dict[str, object]:
    """Independent covariance, correlation, PSD conditioning, risk contribution, and metrics."""
    n_obs, n_assets = returns_matrix.shape
    means = np.sum(returns_matrix, axis=0) / float(n_obs)
    centered = returns_matrix - means[None, :]
    cov_sample = (centered.T @ centered) / float(n_obs - 1)
    cov_sym = 0.5 * (cov_sample + cov_sample.T)
    eigs, vecs = np.linalg.eigh(cov_sym)
    cov_psd = (vecs * np.maximum(eigs, 0.0)) @ vecs.T
    cov_ann = cov_psd * periods_per_year
    if float(np.min(np.linalg.eigvalsh(cov_ann))) < 1e-10:
        cov_ann = cov_ann + (np.eye(n_assets) * 1e-10)

    stds = np.sqrt(np.diag(cov_ann))
    corr = np.eye(n_assets, dtype=float)
    stds_raw = np.sqrt(np.maximum(np.diag(cov_sym), 0.0))
    for i in range(n_assets):
        for j in range(i + 1, n_assets):
            if stds_raw[i] > 1e-12 and stds_raw[j] > 1e-12:
                c = cov_sym[i, j] / (stds_raw[i] * stds_raw[j])
                corr[i, j] = c
                corr[j, i] = c

    port_var = float(weights @ cov_ann @ weights)
    port_vol = math.sqrt(max(1e-15, port_var))
    weighted_vols = float(weights @ stds)
    div_ratio = weighted_vols / port_vol
    hhi = float(np.sum(weights**2))
    eff_n = 1.0 / hhi
    mrc = (cov_ann @ weights) / port_vol
    rc_abs = weights * mrc
    rc_pct = (rc_abs / float(np.sum(rc_abs))) * 100.0

    port_rets = returns_matrix @ weights
    eq = np.cumprod(1.0 + port_rets)
    tot_ret_pct = (float(eq[-1]) - 1.0) * 100.0
    rf_per = ((1.0 + risk_free_rate) ** (1.0 / periods_per_year)) - 1.0
    mean_p = float(np.mean(port_rets))
    std_p = float(np.std(port_rets, ddof=1))
    sharpe_p = ((mean_p - rf_per) / std_p) * math.sqrt(periods_per_year) if std_p > 1e-12 else None

    return {
        "covariance": cov_ann,
        "correlation": corr,
        "portfolio_volatility_ann": port_vol,
        "diversification_ratio": div_ratio,
        "hhi": hhi,
        "effective_n": eff_n,
        "risk_contributions_pct": rc_pct,
        "total_return_pct": tot_ret_pct,
        "sharpe_ratio": sharpe_p,
    }


def reference_min_variance_weights(
    cov_ann: np.ndarray,
    *,
    min_w: float,
    max_w: float,
) -> np.ndarray:
    """Independent SLSQP minimum-variance solver verification."""
    n = cov_ann.shape[0]
    scale = max(1e-12, float(np.mean(np.diag(cov_ann))))
    res = optimize.minimize(
        lambda w: float(w @ cov_ann @ w) / scale,
        np.full(n, 1.0 / n),
        method="SLSQP",
        bounds=[(min_w, max_w)] * n,
        constraints=[{"type": "eq", "fun": lambda w: float(np.sum(w) - 1.0)}],
        options={"ftol": 1e-12, "maxiter": 500},
    )
    return np.asarray(res.x, dtype=float)


def reference_risk_parity_weights(
    cov_ann: np.ndarray,
    *,
    min_w: float,
    max_w: float,
) -> np.ndarray:
    """Independent SLSQP Equal-Risk-Contribution solver verification."""
    n = cov_ann.shape[0]

    def _obj(w: np.ndarray) -> float:
        pvar = max(1e-15, float(w @ cov_ann @ w))
        rc = (w * (cov_ann @ w)) / pvar
        return float(np.sum((rc - (1.0 / n)) ** 2))

    res = optimize.minimize(
        _obj,
        np.full(n, 1.0 / n),
        method="SLSQP",
        bounds=[(min_w, max_w)] * n,
        constraints=[{"type": "eq", "fun": lambda w: float(np.sum(w) - 1.0)}],
        options={"ftol": 1e-12, "maxiter": 500},
    )
    return np.asarray(res.x, dtype=float)


def reference_max_sharpe_weights(
    returns_matrix: np.ndarray,
    cov_ann: np.ndarray,
    *,
    min_w: float,
    max_w: float,
    periods_per_year: float = 252.0,
    risk_free_rate: float = 0.0,
) -> np.ndarray:
    """Independent SLSQP Maximum-Sharpe solver verification."""
    n = cov_ann.shape[0]
    mean_ann = np.mean(returns_matrix, axis=0) * periods_per_year
    scale = max(
        1.0,
        float(np.max(np.abs(mean_ann - risk_free_rate)))
        / math.sqrt(max(1e-12, float(np.mean(np.diag(cov_ann))))),
    )

    def _obj(w: np.ndarray) -> float:
        p_ret = float(w @ mean_ann)
        p_vol = math.sqrt(max(1e-12, float(w @ cov_ann @ w)))
        return -((p_ret - risk_free_rate) / p_vol) / scale

    def _jac(w: np.ndarray) -> np.ndarray:
        p_var = float(w @ cov_ann @ w)
        p_vol = math.sqrt(max(1e-12, p_var))
        excess = float(w @ mean_ann) - risk_free_rate
        cov_w = (cov_ann @ w) if p_var > 1e-12 else np.zeros(n, dtype=float)
        grad = -((mean_ann * p_vol) - (excess * (cov_w / p_vol))) / (p_vol * p_vol)
        return np.asarray(grad / scale, dtype=float)

    res = optimize.minimize(
        _obj,
        np.full(n, 1.0 / n),
        jac=_jac,
        method="SLSQP",
        bounds=[(min_w, max_w)] * n,
        constraints=[
            {
                "type": "eq",
                "fun": lambda w: float(np.sum(w) - 1.0),
                "jac": lambda _w: np.ones(n, dtype=float),
            }
        ],
        options={"ftol": 1e-9, "maxiter": 500},
    )
    return np.asarray(res.x, dtype=float)


def reference_effective_num_sleeves(weights: Sequence[float] | np.ndarray) -> float:
    """Independent Herfindahl inverse effective number of sleeves (1 / sum(w^2))."""
    w = np.asarray(weights, dtype=float)
    hhi = float(np.sum(w**2))
    return 1.0 / hhi


def reference_circular_block_resample(
    arr: Sequence[float] | np.ndarray,
    *,
    num_draws: int,
    block_size: int,
    seed: int,
) -> np.ndarray:
    """Pure-loop modular circular block resampling using identical Generator stream."""
    src = [float(x) for x in arr]
    n = len(src)
    rng = np.random.default_rng(seed)
    num_blocks = math.ceil(n / block_size)
    starts = rng.integers(0, n, size=(num_draws, num_blocks))
    out: list[list[float]] = []
    for r_idx in range(num_draws):
        row: list[float] = []
        for s in starts[r_idx]:
            start_i = int(s)
            for off in range(block_size):
                row.append(src[(start_i + off) % n])
                if len(row) == n:
                    break
            if len(row) == n:
                break
        out.append(row)
    return np.asarray(out, dtype=float)


def reference_sensitivity_fragile(
    *,
    baseline_score: float | None,
    valid_scores: Sequence[float],
) -> bool:
    """Independent neighborhood peak fragility rule."""
    if not valid_scores:
        raise ValueError("valid_scores must be non-empty.")
    pos_frac = sum(1 for v in valid_scores if v > 0.0) / len(valid_scores)
    mean_v = statistics.fmean(valid_scores)
    if pos_frac < 0.50:
        return True
    if baseline_score is not None and mean_v > 0.0 and baseline_score > 2.0 * mean_v:
        return True
    return False


def reference_walk_forward_oos_compounding(
    segment_returns_pct: Sequence[Decimal],
    *,
    initial_capital: Decimal,
) -> Decimal:
    """Independent sequential OOS segment equity compounding -> net return %."""
    scale = Decimal("0.00000001")
    eq = initial_capital
    for ret_pct in segment_returns_pct:
        eq = (eq * (Decimal("1") + (ret_pct / Decimal("100")))).quantize(
            scale, rounding=ROUND_HALF_EVEN
        )
    return (((eq - initial_capital) / initial_capital) * Decimal("100")).quantize(
        scale, rounding=ROUND_HALF_EVEN
    )


def reference_deflated_sharpe_ratio(
    returns: Sequence[float],
    *,
    num_trials: int,
    trial_non_ann_sharpes: Sequence[float] | None = None,
) -> float | None:
    """Independent Bailey & Lopez de Prado (2014) DSR using scipy/math."""
    arr = [float(x) for x in returns]
    n = len(arr)
    if n < 20 or num_trials < 2:
        return None
    mu = statistics.fmean(arr)
    sd = statistics.stdev(arr)
    if sd <= 1e-12:
        return None
    sr = mu / sd
    skew = float(stats.skew(arr, bias=False))
    kurt = float(stats.kurtosis(arr, fisher=True, bias=False)) + 3.0
    var_sr_th = max(1e-6, 1.0 / (n - 1))
    if trial_non_ann_sharpes and len(trial_non_ann_sharpes) >= 2:
        var_sr = max(var_sr_th, float(np.var(np.asarray(trial_non_ann_sharpes), ddof=1)))
    else:
        var_sr = var_sr_th
    gamma = 0.5772156649015329
    z1 = float(stats.norm.ppf(1.0 - 1.0 / num_trials))
    z2 = float(stats.norm.ppf(1.0 - 1.0 / (num_trials * math.e)))
    sr_max = math.sqrt(var_sr) * ((1.0 - gamma) * z1 + gamma * z2)
    denom = 1.0 - skew * sr + ((kurt - 1.0) / 4.0) * (sr**2)
    if not math.isfinite(denom) or denom <= 1e-12:
        return None
    z = ((sr - sr_max) * math.sqrt(n - 1)) / math.sqrt(denom)
    return ref_norm_cdf(z)


def reference_cscv_pbo(
    trial_return_matrix: np.ndarray,
    *,
    num_partitions: int = 4,
    std_tolerance: float = 1e-12,
) -> float | None:
    """Independent CSCV PBO reference with strict IS & OOS non-zero std eligibility."""
    n_trials, n_obs = trial_return_matrix.shape
    rem = n_obs % num_partitions
    eff = trial_return_matrix[:, rem:]
    blen = eff.shape[1] // num_partitions
    blocks = [eff[:, k * blen : (k + 1) * blen] for k in range(num_partitions)]
    omegas: list[float] = []
    for is_idx in itertools.combinations(range(num_partitions), num_partitions // 2):
        oos_idx = [k for k in range(num_partitions) if k not in set(is_idx)]
        is_m = np.concatenate([blocks[k] for k in is_idx], axis=1)
        oos_m = np.concatenate([blocks[k] for k in oos_idx], axis=1)
        is_sd = np.std(is_m, axis=1, ddof=1)
        oos_sd = np.std(oos_m, axis=1, ddof=1)
        elig = [
            i for i in range(n_trials) if is_sd[i] > std_tolerance and oos_sd[i] > std_tolerance
        ]
        if len(elig) < 2:
            return None
        sr_is = [float(np.mean(is_m[i]) / is_sd[i]) for i in elig]
        sr_oos = [float(np.mean(oos_m[i]) / oos_sd[i]) for i in elig]
        win_pos = max(range(len(elig)), key=lambda idx: (sr_is[idx], -idx))
        ranks_oos = stats.rankdata(np.asarray(sr_oos), method="average")
        omegas.append(float(ranks_oos[win_pos]) / float(len(elig) + 1))
    return sum(1 for w in omegas if w <= 0.5) / len(omegas)


def build_reference_datasets() -> dict[str, dict[str, object]]:
    """Construct manually verifiable reference datasets covering all Phase 5.4 cases."""
    t0 = datetime(2026, 3, 2, 9, 15, tzinfo=UTC)

    # 1. Profitable equity sequence: 100k -> 110k -> 121k -> 114.95k -> 126.445k
    prof_pts = [
        RefEquityPoint(t0 + timedelta(days=i), eq)
        for i, eq in enumerate(
            [
                Decimal("100000.00"),
                Decimal("110000.00"),
                Decimal("121000.00"),
                Decimal("114950.00"),
                Decimal("126445.00"),
            ]
        )
    ]
    prof_trades = [
        RefTrade(Decimal("10000.00")),
        RefTrade(Decimal("11000.00")),
        RefTrade(Decimal("-6050.00")),
        RefTrade(Decimal("11495.00")),
    ]

    # 2. Losing strategy: 100k -> 95k (-5%), 90.25k (-5%), 85.7375k (-5%), 80k
    loss_pts = [
        RefEquityPoint(t0 + timedelta(days=i), eq)
        for i, eq in enumerate(
            [
                Decimal("100000.00"),
                Decimal("95000.00"),
                Decimal("90250.00"),
                Decimal("85737.50"),
                Decimal("80000.00"),
            ]
        )
    ]
    loss_trades = [RefTrade(Decimal("-10000.00")), RefTrade(Decimal("-10000.00"))]

    # 3. Constant zero return & constant compounding positive return (+1%/day)
    const_zero_pts = [
        RefEquityPoint(t0 + timedelta(days=i), Decimal("100000.00")) for i in range(5)
    ]
    const_pos_pts = [
        RefEquityPoint(t0 + timedelta(days=i), Decimal("100000.00") * (Decimal("1.01") ** i))
        for i in range(5)
    ]

    # 4. Large drawdown strategy (-50% crash and partial recovery)
    dd_pts = [
        RefEquityPoint(t0 + timedelta(days=i), eq)
        for i, eq in enumerate(
            [
                Decimal("100000.00"),
                Decimal("120000.00"),
                Decimal("60000.00"),
                Decimal("72000.00"),
                Decimal("90000.00"),
            ]
        )
    ]

    # 5. Irregular observation spacing (0d, +1d, +10d, +12d, +30d)
    irreg_offsets = [0, 1, 10, 12, 30]
    irreg_pts = [
        RefEquityPoint(t0 + timedelta(days=off), eq)
        for off, eq in zip(
            irreg_offsets,
            [
                Decimal("100000.00"),
                Decimal("102000.00"),
                Decimal("104040.00"),
                Decimal("103000.00"),
                Decimal("108150.00"),
            ],
            strict=True,
        )
    ]

    # 6. Multi-asset 3-sleeve portfolio matrix (24 obs)
    r1 = [0.01 * math.sin(k * 0.5) + 0.002 for k in range(24)]
    r2 = [-0.008 * math.sin(k * 0.5) + 0.0015 for k in range(24)]
    r3 = [0.012 * math.cos(k * 0.35) + 0.001 for k in range(24)]
    multi_asset_mat = np.column_stack([r1, r2, r3])

    # 7. Perfectly correlated identical assets
    collinear_mat = np.column_stack([r1, r1, r3])

    return {
        "profitable": {"initial": Decimal("100000.00"), "points": prof_pts, "trades": prof_trades},
        "losing": {"initial": Decimal("100000.00"), "points": loss_pts, "trades": loss_trades},
        "constant_zero": {"initial": Decimal("100000.00"), "points": const_zero_pts, "trades": ()},
        "constant_positive": {
            "initial": Decimal("100000.00"),
            "points": const_pos_pts,
            "trades": (),
        },
        "large_drawdown": {"initial": Decimal("100000.00"), "points": dd_pts, "trades": ()},
        "irregular": {"initial": Decimal("100000.00"), "points": irreg_pts, "trades": ()},
        "multi_asset_matrix": {"matrix": multi_asset_mat},
        "collinear_matrix": {"matrix": collinear_mat},
    }


def build_phase553_hand_calculated_fixtures() -> dict[str, dict[str, object]]:
    """Fixed hand-calculated fixtures for Phase 5.5.3 independent verification tests."""
    # 1. Analytical 2-asset portfolio covariance, correlation, volatility & risk contributions
    # Series A: [+2%, -2%, +2%, -2%], Series B: [+1%, -1%, +1%, -1%] (n=4, ddof=1)
    # Var(A)= (4 * 0.0004)/3 = 0.00053333..., Var(B)= 0.00013333..., Cov(A,B)= 0.00026666...
    # Correlation(A, B) = +1.0; Equal weight [0.5, 0.5] -> sigma_bar = 0.015 * sqrt(4/3)
    s_a = [0.02, -0.02, 0.02, -0.02]
    s_b = [0.01, -0.01, 0.01, -0.01]
    port_mat = np.column_stack([s_a, s_b])
    port_w = np.asarray([0.5, 0.5], dtype=float)
    cov_bar_exact = (port_mat.T @ port_mat) / 3.0
    cov_ann_exact = cov_bar_exact * 252.0
    port_vol_ann_exact = math.sqrt(float(port_w @ cov_ann_exact @ port_w))
    rc_exact = (
        (port_w * ((cov_ann_exact @ port_w) / port_vol_ann_exact)) / port_vol_ann_exact * 100.0
    )

    # 2. Monte Carlo & Bootstrap fixed deterministic series (12 trades, 24 bar returns)
    mc_trades = [
        Decimal("500"),
        Decimal("-200"),
        Decimal("350"),
        Decimal("-150"),
        Decimal("400"),
        Decimal("250"),
        Decimal("-300"),
        Decimal("600"),
        Decimal("-100"),
        Decimal("450"),
        Decimal("150"),
        Decimal("-50"),
    ]
    mc_returns = [
        Decimal("0.012"),
        Decimal("-0.006"),
        Decimal("0.018"),
        Decimal("-0.004"),
        Decimal("0.009"),
        Decimal("0.015"),
        Decimal("-0.011"),
        Decimal("0.021"),
        Decimal("-0.005"),
        Decimal("0.007"),
        Decimal("0.014"),
        Decimal("-0.003"),
        Decimal("0.010"),
        Decimal("-0.008"),
        Decimal("0.019"),
        Decimal("-0.002"),
        Decimal("0.011"),
        Decimal("0.006"),
        Decimal("-0.009"),
        Decimal("0.016"),
        Decimal("0.004"),
        Decimal("-0.007"),
        Decimal("0.013"),
        Decimal("0.008"),
    ]

    # 3. CSCV PBO hand-verified 4x24 matrix containing 1 constant zero-variance trial + 3 active
    # Trial 0: strictly constant 0 (must be excluded in all partitions)
    # Trial 1: steady positive (+1%, +2% alternating)
    # Trial 2: strong first half, weak negative second half (overfitted IS winner that fails OOS)
    # Trial 3: moderate positive throughout
    t0 = [0.0] * 24
    t1 = [0.01 if i % 2 == 0 else 0.02 for i in range(24)]
    t2 = ([0.04, 0.05] * 6) + ([-0.03, -0.02] * 6)
    t3 = [0.008, 0.012] * 12
    pbo_mat_with_zero = np.asarray([t0, t1, t2, t3], dtype=float)

    # 4. Zero-variance / insufficient-sample fixture
    zero_var_returns = [0.0] * 25
    short_returns = [0.01, -0.01, 0.02]

    return {
        "portfolio": {
            "matrix": port_mat,
            "weights": port_w,
            "cov_ann": cov_ann_exact,
            "expected_corr_ab": 1.0,
            "expected_port_vol_ann": port_vol_ann_exact,
            "expected_rc_pct": rc_exact,
        },
        "mc_bootstrap": {
            "trades": mc_trades,
            "returns": mc_returns,
            "initial_capital": Decimal("100000.00"),
        },
        "dsr_pbo": {
            "pbo_matrix": pbo_mat_with_zero,
            "expected_pbo": reference_cscv_pbo(pbo_mat_with_zero, num_partitions=4),
            "expected_dsr": reference_deflated_sharpe_ratio(
                [float(r) for r in mc_returns],
                num_trials=4,
            ),
        },
        "unavailable_cases": {
            "zero_variance_returns": zero_var_returns,
            "short_returns": short_returns,
            "expected_zero_var_dsr": reference_deflated_sharpe_ratio(
                zero_var_returns, num_trials=3
            ),
            "expected_short_dsr": reference_deflated_sharpe_ratio(short_returns, num_trials=3),
            "expected_all_zero_pbo": reference_cscv_pbo(
                np.zeros((3, 24), dtype=float), num_partitions=4
            ),
        },
    }
