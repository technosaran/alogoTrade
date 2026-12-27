"""Pure mathematical engines for Phase 10 portfolio optimization, shrinkage & risk budgeting."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import ROUND_FLOOR, Decimal
import math
import uuid

import numpy as np
from scipy import optimize

from backend.core.exceptions import DomainValidationError
from backend.core.money import ZERO, format_decimal, round_money

OPTIMIZATION_METHODS: tuple[str, ...] = (
    "EQUAL_WEIGHT",
    "MINIMUM_VARIANCE",
    "MEAN_VARIANCE",
    "RISK_PARITY",
    "MAXIMUM_DIVERSIFICATION",
)
COVARIANCE_METHODS: tuple[str, ...] = ("SAMPLE", "LEDOIT_WOLF_SHRINKAGE")
EXPECTED_RETURN_METHODS: tuple[str, ...] = (
    "NONE",
    "HISTORICAL_MEAN",
    "USER_SUPPLIED",
    "JAMES_STEIN_SHRINKAGE",
)


@dataclass(frozen=True, slots=True)
class ConstituentSpec:
    """Normalized constituent specification (instrument + optional strategy sleeve)."""

    key: str
    label: str
    instrument_id: uuid.UUID
    symbol: str
    exchange: str
    sector: str
    strategy_id: str | None = None
    backtest_run_id: uuid.UUID | None = None
    min_weight: Decimal = ZERO
    max_weight: Decimal = Decimal("1")
    expected_return_override: Decimal | None = None
    target_risk_budget: Decimal | None = None


@dataclass(frozen=True, slots=True)
class CovarianceEstimate:
    """Conditioned annualized covariance matrix with full diagnostic provenance."""

    cov_ann: np.ndarray
    cov_bar_psd: np.ndarray
    method: str
    sample_size: int
    shrinkage_intensity: float
    min_eigenvalue_raw: float
    condition_number: float | None
    regularized: bool
    warnings: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ExpectedReturnEstimate:
    """Explicit expected return vector with uncertainty & methodology provenance."""

    mu_ann: np.ndarray | None
    se_ann: np.ndarray | None
    method: str
    sample_size: int
    shrinkage_factor: float | None
    classification: str
    assumptions: dict[str, object]
    warnings: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class SolverResult:
    """Result of portfolio optimization with explicit solver convergence & constraint status."""

    method: str
    solver_status: str  # ANALYTICAL | CONVERGED | FAILED_TO_CONVERGE | INFEASIBLE
    weights: np.ndarray | None
    decimal_weights: dict[str, str] | None
    cash_weight: str
    gross_exposure: str | None
    objective_value: float | None
    iterations: int
    max_constraint_violation: float | None
    diversification_ratio: float | None
    expected_return_sensitivity: list[dict[str, object]] | None
    solver_message: str
    warnings: tuple[str, ...]


def _safe_dec(val: float | None) -> str | None:
    if val is None or not math.isfinite(val) or abs(val) > 1e11:
        return None
    return format_decimal(round_money(Decimal(f"{val:.12g}")))


def _ledoit_wolf_constant_variance(est_mat: np.ndarray) -> tuple[np.ndarray, float]:
    """Analytical Ledoit-Wolf (2004) shrinkage toward scaled identity target F = mu_v * I."""
    t_obs, n_assets = est_mat.shape
    if t_obs < 2 or n_assets < 1:
        raise DomainValidationError("Insufficient observations for Ledoit-Wolf covariance.")
    centered = est_mat - np.mean(est_mat, axis=0, keepdims=True)
    sample_cov = (centered.T @ centered) / float(t_obs)
    sample_cov = 0.5 * (sample_cov + sample_cov.T)
    mu_v = float(np.trace(sample_cov)) / float(n_assets)
    target = np.eye(n_assets, dtype=float) * mu_v

    # Estimate asymptotic variance of sample covariance entries (pi_hat)
    x2 = centered**2
    phi_mat = (x2.T @ x2) / float(t_obs) - (sample_cov**2)
    pi_hat = float(np.sum(phi_mat))
    gamma_hat = float(np.sum((sample_cov - target) ** 2))
    if gamma_hat <= 1e-18:
        delta = 0.0
    else:
        kappa = pi_hat / gamma_hat
        delta = max(0.0, min(1.0, kappa / float(t_obs)))
    shrunk = (1.0 - delta) * sample_cov + delta * target
    shrunk = 0.5 * (shrunk + shrunk.T)
    # Rescale by t/(t-1) for unbiased scale consistency with ddof=1 sample cov
    if t_obs > 1:
        shrunk = shrunk * (float(t_obs) / float(t_obs - 1))
    return shrunk, float(delta)


def estimate_covariance_matrix(
    est_mat: np.ndarray,
    *,
    method: str = "LEDOIT_WOLF_SHRINKAGE",
    periods_per_year: float = 252.0,
) -> CovarianceEstimate:
    """Estimate conditioned annualized covariance matrix from validated aligned returns."""
    clean_method = method.strip().upper()
    if clean_method not in COVARIANCE_METHODS:
        raise DomainValidationError(
            f"Unsupported covariance_method '{method}'; expected one of {COVARIANCE_METHODS}."
        )
    if est_mat.ndim != 2 or est_mat.shape[0] < 2 or est_mat.shape[1] < 1:
        raise DomainValidationError("est_mat must be 2D with >= 2 observations and >= 1 asset.")
    if not np.all(np.isfinite(est_mat)):
        raise DomainValidationError("Return matrix contains non-finite values.")

    t_obs, n_assets = est_mat.shape
    warnings: list[str] = []
    if clean_method == "LEDOIT_WOLF_SHRINKAGE":
        cov_bar_raw, shrinkage_intensity = _ledoit_wolf_constant_variance(est_mat)
    else:
        cov_raw = np.cov(est_mat, rowvar=False, ddof=1)
        cov_bar_raw = np.asarray([[float(cov_raw)]], dtype=float) if n_assets == 1 else cov_raw
        cov_bar_raw = 0.5 * (cov_bar_raw + cov_bar_raw.T)
        shrinkage_intensity = 0.0

    eigvals_raw, eigvecs_raw = np.linalg.eigh(cov_bar_raw)
    min_eig_raw = float(np.min(eigvals_raw))
    if min_eig_raw < 0.0:
        clipped = np.maximum(eigvals_raw, 0.0)
        cov_bar_psd = (eigvecs_raw * clipped) @ eigvecs_raw.T
        cov_bar_psd = 0.5 * (cov_bar_psd + cov_bar_psd.T)
        if min_eig_raw < -1e-12:
            warnings.append(
                f"Sample covariance had negative eigenvalue ({min_eig_raw:.3e}); "
                "projected to PSD cone."
            )
    else:
        cov_bar_psd = cov_bar_raw

    cov_ann_unreg = cov_bar_psd * periods_per_year
    eig_ann_raw = np.linalg.eigvalsh(cov_ann_unreg)
    min_eig_ann = float(np.min(eig_ann_raw))
    max_eig_ann = float(np.max(eig_ann_raw))
    cond_raw = (max_eig_ann / min_eig_ann) if min_eig_ann > 1e-15 else float("inf")

    regularized = False
    cov_ann = cov_ann_unreg
    if min_eig_ann <= 1e-10 or not math.isfinite(cond_raw) or cond_raw > 1e8:
        ridge = max(1e-8, max_eig_ann * 1e-6)
        cov_ann = cov_ann_unreg + np.eye(n_assets, dtype=float) * ridge
        cov_ann = 0.5 * (cov_ann + cov_ann.T)
        regularized = True
        warnings.append(
            f"Singular or ill-conditioned covariance detected (min_eig={min_eig_ann:.3e}); "
            f"applied diagonal ridge ({ridge:.3e})."
        )

    eig_final = np.linalg.eigvalsh(cov_ann)
    min_final = float(np.min(eig_final))
    max_final = float(np.max(eig_final))
    cond_num = (max_final / min_final) if min_final > 1e-15 else None
    return CovarianceEstimate(
        cov_ann=cov_ann,
        cov_bar_psd=cov_bar_psd,
        method=clean_method,
        sample_size=t_obs,
        shrinkage_intensity=shrinkage_intensity,
        min_eigenvalue_raw=min_eig_raw,
        condition_number=cond_num,
        regularized=regularized,
        warnings=tuple(warnings),
    )


def estimate_expected_returns(
    est_mat: np.ndarray,
    cov_ann: np.ndarray,
    *,
    method: str = "NONE",
    periods_per_year: float = 252.0,
    user_overrides: Sequence[Decimal | None] | None = None,
) -> ExpectedReturnEstimate:
    """Compute explicit expected return assumptions without treating history as forecast."""
    clean_method = method.strip().upper()
    if clean_method not in EXPECTED_RETURN_METHODS:
        raise DomainValidationError(
            f"Unsupported expected_return_method '{method}'; "
            f"expected one of {EXPECTED_RETURN_METHODS}."
        )
    t_obs, n_assets = est_mat.shape
    warnings: list[str] = []

    if clean_method == "NONE":
        return ExpectedReturnEstimate(
            mu_ann=None,
            se_ann=None,
            method=clean_method,
            sample_size=t_obs,
            shrinkage_factor=None,
            classification="NOT_ESTIMATED_VARIANCE_RISK_ONLY",
            assumptions={"note": "No expected return vector used."},
            warnings=(),
        )

    sample_mean_ann = np.mean(est_mat, axis=0) * periods_per_year
    sample_stds_ann = np.sqrt(np.maximum(1e-12, np.diag(cov_ann)))
    se_ann = sample_stds_ann / math.sqrt(max(1, t_obs / periods_per_year))

    if clean_method == "USER_SUPPLIED":
        if user_overrides is None or len(user_overrides) != n_assets:
            raise DomainValidationError(
                "USER_SUPPLIED expected_return_method requires expected_return_override for "
                "every constituent."
            )
        if any(v is None for v in user_overrides):
            raise DomainValidationError(
                "USER_SUPPLIED expected_return_method requires non-null expected_return_override "
                "on every constituent."
            )
        mu_vec = np.asarray([float(v) for v in user_overrides if v is not None], dtype=float)
        if not np.all(np.isfinite(mu_vec)):
            raise DomainValidationError("User-supplied expected returns must be finite.")
        return ExpectedReturnEstimate(
            mu_ann=mu_vec,
            se_ann=se_ann,
            method=clean_method,
            sample_size=t_obs,
            shrinkage_factor=None,
            classification="USER_SUPPLIED_ASSUMPTION_NOT_GUARANTEED",
            assumptions={
                "source": "USER_SUPPLIED",
                "annualized_returns": [round(float(x), 8) for x in mu_vec],
                "disclaimer": "User-supplied assumptions are uncertain inputs, not forecasts.",
            },
            warnings=(),
        )

    if clean_method == "HISTORICAL_MEAN":
        warnings.append(
            "Historical arithmetic mean returns have high estimation error and are NOT "
            "guaranteed future returns."
        )
        return ExpectedReturnEstimate(
            mu_ann=sample_mean_ann,
            se_ann=se_ann,
            method=clean_method,
            sample_size=t_obs,
            shrinkage_factor=0.0,
            classification="HISTORICAL_SAMPLE_MEAN_ESTIMATE_NOT_FORECAST",
            assumptions={
                "source": "HISTORICAL_SAMPLE_MEAN",
                "annualized_returns": [round(float(x), 8) for x in sample_mean_ann],
                "standard_errors_ann": [round(float(x), 8) for x in se_ann],
                "sample_observations": t_obs,
            },
            warnings=tuple(warnings),
        )

    # JAMES_STEIN_SHRINKAGE (Bayes-Stein shrinkage toward cross-sectional grand mean)
    grand_mean = float(np.mean(sample_mean_ann))
    if n_assets <= 2:
        alpha = 0.5
        mu_shrunk = (1.0 - alpha) * sample_mean_ann + alpha * grand_mean
    else:
        diff = sample_mean_ann - grand_mean
        try:
            inv_cov = np.linalg.pinv(cov_ann)
            quad = float(diff @ inv_cov @ diff)
        except np.linalg.LinAlgError:
            quad = 0.0
        t_years = max(1e-6, float(t_obs) / periods_per_year)
        if quad <= 1e-12:
            alpha = 1.0
        else:
            alpha = max(0.0, min(1.0, float(n_assets - 2) / (t_years * quad)))
        mu_shrunk = (1.0 - alpha) * sample_mean_ann + alpha * grand_mean
    warnings.append(
        f"Applied James-Stein shrinkage (alpha={alpha:.3f}) toward grand mean ({grand_mean:.4f}) "
        "to mitigate historical mean estimation noise."
    )
    return ExpectedReturnEstimate(
        mu_ann=mu_shrunk,
        se_ann=se_ann,
        method=clean_method,
        sample_size=t_obs,
        shrinkage_factor=alpha,
        classification="JAMES_STEIN_SHRUNK_ESTIMATE_NOT_FORECAST",
        assumptions={
            "source": "JAMES_STEIN_SHRINKAGE",
            "grand_mean_ann": round(grand_mean, 8),
            "shrinkage_alpha": round(alpha, 8),
            "raw_sample_mean_ann": [round(float(x), 8) for x in sample_mean_ann],
            "shrunk_mean_ann": [round(float(x), 8) for x in mu_shrunk],
            "standard_errors_ann": [round(float(x), 8) for x in se_ann],
        },
        warnings=tuple(warnings),
    )


def _normalize_weights_exact_decimal(
    raw_weights: np.ndarray,
    keys: Sequence[str],
    lower_bounds: Sequence[float],
    upper_bounds: Sequence[float],
    target_risky_sum: Decimal,
) -> tuple[np.ndarray, dict[str, str]] | None:
    """Round continuous weights onto 10^-8 Decimal grid summing exactly to target_risky_sum."""
    scale = 100_000_000
    tick = Decimal("0.00000001")
    target_q = target_risky_sum.quantize(tick)
    target_ticks = int(target_q * scale)
    n = len(keys)
    min_ticks = [int((Decimal(f"{lb:.8f}").quantize(tick)) * scale) for lb in lower_bounds]
    max_ticks = [int((Decimal(f"{ub:.8f}").quantize(tick)) * scale) for ub in upper_bounds]
    if sum(min_ticks) > target_ticks or sum(max_ticks) < target_ticks:
        return None

    scaled = raw_weights * scale
    floors = [
        max(
            min_ticks[i],
            min(max_ticks[i], int(Decimal(str(scaled[i])).to_integral_value(rounding=ROUND_FLOOR))),
        )
        for i in range(n)
    ]
    residuals = [float(scaled[i]) - floors[i] for i in range(n)]
    rem = target_ticks - sum(floors)
    if rem > 0:
        for idx in sorted(range(n), key=lambda i: (-residuals[i], i)):
            if rem <= 0:
                break
            headroom = max_ticks[idx] - floors[idx]
            if headroom > 0:
                add = min(rem, headroom)
                floors[idx] += add
                rem -= add
    elif rem < 0:
        need = -rem
        for idx in sorted(range(n), key=lambda i: (residuals[i], i)):
            if need <= 0:
                break
            surplus = floors[idx] - min_ticks[idx]
            if surplus > 0:
                sub = min(need, surplus)
                floors[idx] -= sub
                need -= sub
        rem = -need

    if rem != 0:
        return None
    dec_weights = [Decimal(t) / Decimal(scale) for t in floors]
    exact_float = np.asarray([float(dw) for dw in dec_weights], dtype=float)
    return exact_float, {k: format_decimal(dw) for k, dw in zip(keys, dec_weights, strict=True)}


def solve_portfolio_weights(
    *,
    method: str,
    cov_ann: np.ndarray,
    mu_ann: np.ndarray | None,
    se_ann: np.ndarray | None,
    constituents: Sequence[ConstituentSpec],
    cash_reserve_pct: Decimal = ZERO,
    max_position_pct: Decimal = Decimal("1"),
    max_sector_pct: Decimal = Decimal("1"),
    sector_limits: dict[str, Decimal] | None = None,
    risk_free_rate: Decimal = ZERO,
    risk_aversion: Decimal | None = None,
    target_risk_budgets: Sequence[Decimal] | None = None,
) -> SolverResult:
    """Solve long-only constrained portfolio optimization; never fabricate success on failure."""
    clean_method = method.strip().upper()
    if clean_method not in OPTIMIZATION_METHODS:
        raise DomainValidationError(
            f"Unsupported optimization_method '{method}'; expected one of {OPTIMIZATION_METHODS}."
        )
    if cash_reserve_pct < ZERO or cash_reserve_pct >= Decimal("1"):
        raise DomainValidationError("cash_reserve_pct must be in [0, 1).")
    if max_position_pct <= ZERO or max_position_pct > Decimal("1"):
        raise DomainValidationError("max_position_pct must be in (0, 1].")
    if max_sector_pct <= ZERO or max_sector_pct > Decimal("1"):
        raise DomainValidationError("max_sector_pct must be in (0, 1].")
    n = len(constituents)
    if n < 1:
        raise DomainValidationError("At least 1 constituent is required.")
    if cov_ann.shape != (n, n):
        raise DomainValidationError("Covariance matrix shape mismatch.")
    if clean_method == "MEAN_VARIANCE" and mu_ann is None:
        raise DomainValidationError(
            "MEAN_VARIANCE optimization requires expected returns (HISTORICAL_MEAN, "
            "USER_SUPPLIED, or JAMES_STEIN_SHRINKAGE)."
        )

    target_risky_dec = Decimal("1") - cash_reserve_pct
    target_risky_f = float(target_risky_dec)
    keys = [c.key for c in constituents]
    lower_bounds = [float(max(ZERO, c.min_weight)) for c in constituents]
    upper_bounds = [
        float(min(Decimal("1"), c.max_weight, max_position_pct, target_risky_dec))
        for c in constituents
    ]

    norm_sector_caps: dict[str, float] = {}
    sector_indices: dict[str, list[int]] = {}
    raw_sec_map = {k.strip().upper(): v for k, v in (sector_limits or {}).items()}
    for idx, c in enumerate(constituents):
        sec = (c.sector or "UNCLASSIFIED").strip().upper()
        sector_indices.setdefault(sec, []).append(idx)
        cap_dec = min(max_sector_pct, raw_sec_map.get(sec, max_sector_pct))
        norm_sector_caps[sec] = float(cap_dec)

    # Feasibility checks (bounds + sector caps)
    infeasible_reasons: list[str] = []
    for idx, c in enumerate(constituents):
        if lower_bounds[idx] > upper_bounds[idx] + 1e-12:
            infeasible_reasons.append(
                f"Constituent '{c.label}' min_weight ({lower_bounds[idx]:.4f}) > "
                f"effective upper bound ({upper_bounds[idx]:.4f})."
            )
    if sum(lower_bounds) > target_risky_f + 1e-9:
        infeasible_reasons.append(
            f"Sum of min_weights ({sum(lower_bounds):.4f}) exceeds risky budget "
            f"({target_risky_f:.4f})."
        )
    if sum(upper_bounds) < target_risky_f - 1e-9:
        infeasible_reasons.append(
            f"Sum of effective max_weights ({sum(upper_bounds):.4f}) is below risky budget "
            f"({target_risky_f:.4f})."
        )
    sector_capacity = 0.0
    for sec, idxs in sector_indices.items():
        sec_cap = norm_sector_caps[sec]
        sec_min_sum = sum(lower_bounds[i] for i in idxs)
        sec_max_sum = sum(upper_bounds[i] for i in idxs)
        if sec_min_sum > sec_cap + 1e-9:
            infeasible_reasons.append(
                f"Sector '{sec}' min weights ({sec_min_sum:.4f}) exceed sector cap ({sec_cap:.4f})."
            )
        sector_capacity += min(sec_cap, sec_max_sum)
    if sector_capacity < target_risky_f - 1e-9:
        infeasible_reasons.append(
            f"Combined sector capacity ({sector_capacity:.4f}) is less than risky budget "
            f"({target_risky_f:.4f})."
        )

    if infeasible_reasons:
        return SolverResult(
            method=clean_method,
            solver_status="INFEASIBLE",
            weights=None,
            decimal_weights=None,
            cash_weight=format_decimal(cash_reserve_pct),
            gross_exposure=None,
            objective_value=None,
            iterations=0,
            max_constraint_violation=None,
            diversification_ratio=None,
            expected_return_sensitivity=None,
            solver_message=" ; ".join(infeasible_reasons),
            warnings=tuple(infeasible_reasons),
        )

    bounds = list(zip(lower_bounds, upper_bounds, strict=True))
    constraints: list[dict[str, object]] = [
        {"type": "eq", "fun": lambda w: float(np.sum(w) - target_risky_f)}
    ]
    for sec, idxs in sector_indices.items():
        sec_cap = norm_sector_caps[sec]
        constraints.append(
            {
                "type": "ineq",
                "fun": lambda w, s_idxs=idxs, s_cap=sec_cap: float(
                    s_cap - sum(w[i] for i in s_idxs)
                ),
            }
        )

    def _constraint_violation(w: np.ndarray) -> float:
        eq_viol = abs(float(np.sum(w) - target_risky_f))
        b_viol = max(
            [0.0]
            + [
                max(0.0, lower_bounds[i] - float(w[i]), float(w[i]) - upper_bounds[i])
                for i in range(n)
            ]
        )
        s_viol = max(
            [0.0]
            + [
                max(0.0, sum(float(w[i]) for i in idxs) - norm_sector_caps[sec])
                for sec, idxs in sector_indices.items()
            ]
        )
        return max(eq_viol, b_viol, s_viol)

    stds_ann = np.sqrt(np.maximum(1e-12, np.diag(cov_ann)))

    # Construct feasible starting point(s) via Euclidean projection onto constraints
    def _feasible_start(seed_w: np.ndarray) -> np.ndarray:
        res_p = optimize.minimize(
            lambda w: float(np.sum((w - seed_w) ** 2)),
            np.clip(seed_w, lower_bounds, upper_bounds),
            method="SLSQP",
            bounds=bounds,
            constraints=constraints,
            options={"ftol": 1e-12, "maxiter": 300},
        )
        if res_p.success and np.all(np.isfinite(res_p.x)):
            return np.asarray(res_p.x, dtype=float)
        return np.asarray(np.clip(seed_w, lower_bounds, upper_bounds), dtype=float)

    eq_seed = np.full(n, target_risky_f / float(n), dtype=float)
    inv_v = 1.0 / stds_ann
    inv_seed = (inv_v / float(np.sum(inv_v))) * target_risky_f

    if clean_method == "EQUAL_WEIGHT":
        is_eq_direct = _constraint_violation(eq_seed) <= 1e-7
        w_sol = eq_seed if is_eq_direct else _feasible_start(eq_seed)
        viol = _constraint_violation(w_sol)
        if viol > 1e-5:
            return SolverResult(
                method=clean_method,
                solver_status="FAILED_TO_CONVERGE",
                weights=None,
                decimal_weights=None,
                cash_weight=format_decimal(cash_reserve_pct),
                gross_exposure=None,
                objective_value=None,
                iterations=1,
                max_constraint_violation=viol,
                diversification_ratio=None,
                expected_return_sensitivity=None,
                solver_message="Equal-weight projection violated feasibility tolerance.",
                warnings=("Equal-weight projection failed constraints.",),
            )
        norm_out = _normalize_weights_exact_decimal(
            w_sol, keys, lower_bounds, upper_bounds, target_risky_dec
        )
        if norm_out is None:
            return SolverResult(
                method=clean_method,
                solver_status="FAILED_TO_CONVERGE",
                weights=None,
                decimal_weights=None,
                cash_weight=format_decimal(cash_reserve_pct),
                gross_exposure=None,
                objective_value=None,
                iterations=1,
                max_constraint_violation=viol,
                diversification_ratio=None,
                expected_return_sensitivity=None,
                solver_message="Decimal weight normalization failed bounds.",
                warnings=("Decimal weight normalization failed bounds.",),
            )
        w_exact, dec_map = norm_out
        port_vol = math.sqrt(max(0.0, float(w_exact @ cov_ann @ w_exact)))
        div_ratio = float(np.sum(w_exact * stds_ann)) / port_vol if port_vol > 1e-12 else None
        return SolverResult(
            method=clean_method,
            solver_status="ANALYTICAL" if is_eq_direct else "CONVERGED",
            weights=w_exact,
            decimal_weights=dec_map,
            cash_weight=format_decimal(cash_reserve_pct),
            gross_exposure=format_decimal(target_risky_dec),
            objective_value=port_vol,
            iterations=1,
            max_constraint_violation=viol,
            diversification_ratio=div_ratio,
            expected_return_sensitivity=None,
            solver_message=(
                "Analytical equal-weight allocation."
                if is_eq_direct
                else "Projected equal-weight allocation within bounds/sector limits."
            ),
            warnings=(),
        )

    # Objective functions for SLSQP optimizers
    cov_scale = max(1e-12, float(np.mean(np.diag(cov_ann))))
    rf_f = float(risk_free_rate)

    if target_risk_budgets is not None:
        if len(target_risk_budgets) != n:
            raise DomainValidationError("target_risk_budgets length must match constituents.")
        b_arr = np.asarray([float(b) for b in target_risk_budgets], dtype=float)
        if np.any(b_arr < 0) or float(np.sum(b_arr)) <= 0.0:
            raise DomainValidationError(
                "target_risk_budgets must be non-negative with positive sum."
            )
        b_norm = b_arr / float(np.sum(b_arr))
    else:
        b_norm = np.full(n, 1.0 / float(n), dtype=float)

    def _build_objective(mu_vec: np.ndarray | None) -> tuple[object, list[np.ndarray]]:
        if clean_method == "MINIMUM_VARIANCE":
            return (lambda w: float(w @ cov_ann @ w) / cov_scale), [
                _feasible_start(inv_seed),
                _feasible_start(eq_seed),
            ]
        if clean_method == "RISK_PARITY":

            def _rp(w: np.ndarray) -> float:
                p_var = max(1e-15, float(w @ cov_ann @ w))
                rc_share = (w * (cov_ann @ w)) / p_var
                return float(np.sum((rc_share - b_norm) ** 2)) * 100.0

            return _rp, [_feasible_start(inv_seed), _feasible_start(eq_seed)]
        if clean_method == "MAXIMUM_DIVERSIFICATION":

            def _md(w: np.ndarray) -> float:
                p_vol = math.sqrt(max(1e-15, float(w @ cov_ann @ w)))
                weighted_vol = float(np.sum(w * stds_ann))
                return -(weighted_vol / p_vol)

            return _md, [_feasible_start(inv_seed), _feasible_start(eq_seed)]

        # MEAN_VARIANCE
        if mu_vec is None:
            raise DomainValidationError("MEAN_VARIANCE optimization requires expected returns.")
        if risk_aversion is not None:
            gamma = float(risk_aversion)

            def _mv_util(w: np.ndarray) -> float:
                return float(0.5 * gamma * (w @ cov_ann @ w) - (w @ mu_vec))

            best_idx = int(np.argmax(mu_vec))
            tilt = eq_seed.copy()
            tilt[best_idx] = upper_bounds[best_idx]
            return _mv_util, [_feasible_start(eq_seed), _feasible_start(tilt)]

        def _mv_sharpe(w: np.ndarray) -> float:
            p_vol = math.sqrt(max(1e-15, float(w @ cov_ann @ w)))
            ret = float(w @ mu_vec) - rf_f * target_risky_f
            return -(ret / p_vol)

        best_idx = int(np.argmax(mu_vec - rf_f))
        tilt = eq_seed.copy()
        tilt[best_idx] = upper_bounds[best_idx]
        return _mv_sharpe, [_feasible_start(eq_seed), _feasible_start(tilt)]

    obj_fn, start_points = _build_objective(mu_ann)
    best_res: optimize.OptimizeResult | None = None
    best_obj = float("inf")
    total_iters = 0
    for s_pt in start_points:
        res = optimize.minimize(
            obj_fn,
            s_pt,
            method="SLSQP",
            bounds=bounds,
            constraints=constraints,
            options={"ftol": 1e-12, "maxiter": 600},
        )
        total_iters += int(getattr(res, "nit", 0))
        if (
            res.success
            and np.all(np.isfinite(res.x))
            and _constraint_violation(np.asarray(res.x, dtype=float)) <= 1e-5
            and float(res.fun) < best_obj
        ):
            best_res = res
            best_obj = float(res.fun)

    if best_res is None:
        return SolverResult(
            method=clean_method,
            solver_status="FAILED_TO_CONVERGE",
            weights=None,
            decimal_weights=None,
            cash_weight=format_decimal(cash_reserve_pct),
            gross_exposure=None,
            objective_value=None,
            iterations=total_iters,
            max_constraint_violation=None,
            diversification_ratio=None,
            expected_return_sensitivity=None,
            solver_message=f"SLSQP optimizer failed to converge for {clean_method}.",
            warnings=(
                f"{clean_method} SLSQP optimization failed to converge; no weights emitted.",
            ),
        )

    w_raw = np.asarray(best_res.x, dtype=float)
    viol = _constraint_violation(w_raw)
    norm_out = _normalize_weights_exact_decimal(
        w_raw, keys, lower_bounds, upper_bounds, target_risky_dec
    )
    if norm_out is None:
        return SolverResult(
            method=clean_method,
            solver_status="FAILED_TO_CONVERGE",
            weights=None,
            decimal_weights=None,
            cash_weight=format_decimal(cash_reserve_pct),
            gross_exposure=None,
            objective_value=None,
            iterations=total_iters,
            max_constraint_violation=viol,
            diversification_ratio=None,
            expected_return_sensitivity=None,
            solver_message="Decimal rounding could not satisfy bounded constraints.",
            warnings=("Decimal rounding could not satisfy bounded constraints.",),
        )

    w_exact, dec_map = norm_out
    port_vol = math.sqrt(max(0.0, float(w_exact @ cov_ann @ w_exact)))
    div_ratio = float(np.sum(w_exact * stds_ann)) / port_vol if port_vol > 1e-12 else None

    # Expected-return sensitivity analysis for MEAN_VARIANCE
    sensitivity: list[dict[str, object]] | None = None
    if clean_method == "MEAN_VARIANCE" and mu_ann is not None and se_ann is not None:
        sensitivity = []
        for tag, mu_pert in (("MINUS_1_SE", mu_ann - se_ann), ("PLUS_1_SE", mu_ann + se_ann)):
            p_fn, p_starts = _build_objective(mu_pert)
            p_best: np.ndarray | None = None
            p_val = float("inf")
            for sp in p_starts:
                pr = optimize.minimize(
                    p_fn,
                    sp,
                    method="SLSQP",
                    bounds=bounds,
                    constraints=constraints,
                    options={"ftol": 1e-10, "maxiter": 400},
                )
                if pr.success and np.all(np.isfinite(pr.x)) and float(pr.fun) < p_val:
                    p_best = np.asarray(pr.x, dtype=float)
                    p_val = float(pr.fun)
            if p_best is not None:
                max_shift = float(np.max(np.abs(p_best - w_exact))) * 100.0
                l1_shift = float(np.sum(np.abs(p_best - w_exact))) * 100.0
                sensitivity.append(
                    {
                        "scenario": tag,
                        "status": "CONVERGED",
                        "max_single_weight_shift_pct": _safe_dec(max_shift),
                        "total_l1_weight_shift_pct": _safe_dec(l1_shift),
                    }
                )
            else:
                sensitivity.append({"scenario": tag, "status": "FAILED_TO_CONVERGE"})

    return SolverResult(
        method=clean_method,
        solver_status="CONVERGED",
        weights=w_exact,
        decimal_weights=dec_map,
        cash_weight=format_decimal(cash_reserve_pct),
        gross_exposure=format_decimal(target_risky_dec),
        objective_value=float(best_res.fun),
        iterations=total_iters,
        max_constraint_violation=viol,
        diversification_ratio=div_ratio,
        expected_return_sensitivity=sensitivity,
        solver_message=f"SLSQP converged cleanly ({total_iters} iterations, viol={viol:.2e}).",
        warnings=(),
    )


def compute_risk_budget_decomposition(
    *,
    weights: np.ndarray,
    cov_ann: np.ndarray,
    constituents: Sequence[ConstituentSpec],
    target_risk_budgets: Sequence[Decimal] | None = None,
) -> dict[str, object]:
    """Compute Euler instrument & strategy risk contributions vs target risk budgets."""
    n = len(constituents)
    if target_risk_budgets is not None and len(target_risk_budgets) == n:
        b_arr = np.asarray([float(b) for b in target_risk_budgets], dtype=float)
        b_norm = (
            b_arr / float(np.sum(b_arr))
            if float(np.sum(b_arr)) > 0
            else (np.full(n, 1.0 / n) if n > 0 else np.zeros(0))
        )
    else:
        b_norm = np.full(n, 1.0 / float(n), dtype=float) if n > 0 else np.zeros(0)

    def _zero_vol_payload(
        *,
        status: str,
        weight_hhi: str | None,
        warning_msg: str,
    ) -> dict[str, object]:
        const_rows: list[dict[str, object]] = []
        inst_agg_zv: dict[str, dict[str, float | str]] = {}
        strat_agg_zv: dict[str, dict[str, float]] = {}
        for i, c in enumerate(constituents):
            w_i = float(weights[i]) if i < len(weights) else 0.0
            t_i = float(b_norm[i]) if i < len(b_norm) else 0.0
            const_rows.append(
                {
                    "key": c.key,
                    "label": c.label,
                    "instrument_id": str(c.instrument_id),
                    "symbol": f"{c.exchange}:{c.symbol}",
                    "strategy_id": c.strategy_id,
                    "sector": c.sector,
                    "weight_pct": _safe_dec(w_i * 100.0),
                    "marginal_risk_contribution_pct": "0.00000000"
                    if status == "ZERO_VARIANCE"
                    else None,
                    "component_risk_contribution_pct": "0.00000000",
                    "actual_risk_share_pct": None,
                    "target_risk_budget_pct": _safe_dec(t_i * 100.0),
                    "risk_budget_deviation_pct": None,
                }
            )
            iid_s = str(c.instrument_id)
            ib_z = inst_agg_zv.setdefault(
                iid_s,
                {"symbol": f"{c.exchange}:{c.symbol}", "weight": 0.0, "target": 0.0},
            )
            ib_z["weight"] = float(ib_z["weight"]) + w_i
            ib_z["target"] = float(ib_z["target"]) + t_i
            s_key = c.strategy_id or "UNASSIGNED_INSTRUMENT"
            sb_z = strat_agg_zv.setdefault(s_key, {"weight": 0.0, "target": 0.0})
            sb_z["weight"] += w_i
            sb_z["target"] += t_i

        inst_out = [
            {
                "instrument_id": iid_s,
                "symbol": d["symbol"],
                "weight_pct": _safe_dec(float(d["weight"]) * 100.0),
                "component_risk_contribution_pct": "0.00000000",
                "actual_risk_share_pct": None,
                "target_risk_budget_pct": _safe_dec(float(d["target"]) * 100.0),
                "risk_budget_deviation_pct": None,
            }
            for iid_s, d in sorted(inst_agg_zv.items())
        ]
        strat_out = [
            {
                "strategy_id": s_key,
                "weight_pct": _safe_dec(vals["weight"] * 100.0),
                "component_risk_contribution_pct": "0.00000000",
                "actual_risk_share_pct": None,
                "target_risk_budget_pct": _safe_dec(vals["target"] * 100.0),
                "risk_budget_deviation_pct": None,
            }
            for s_key, vals in sorted(strat_agg_zv.items())
        ]
        return {
            "status": status,
            "portfolio_volatility_ann_pct": "0.00000000",
            "constituent_risk_contributions": const_rows,
            "instrument_risk_contributions": inst_out,
            "instruments": inst_out,
            "strategy_risk_contributions": strat_out,
            "max_abs_risk_budget_deviation_pct": None,
            "concentration": {
                "weight_hhi": weight_hhi,
                "risk_hhi": None,
                "effective_bets": None,
            },
            "concentration_warnings": [warning_msg],
        }

    w_sum = float(np.sum(weights))
    if w_sum <= 1e-12:
        return _zero_vol_payload(
            status="EMPTY_OR_ALL_CASH",
            weight_hhi="0.00000000",
            warning_msg="100% cash portfolio has zero asset risk.",
        )

    port_var = max(0.0, float(weights @ cov_ann @ weights))
    port_vol = math.sqrt(port_var)
    if port_vol <= 1e-12:
        return _zero_vol_payload(
            status="ZERO_VARIANCE",
            weight_hhi=_safe_dec(float(np.sum((weights / w_sum) ** 2))),
            warning_msg=(
                "Zero covariance variance; risk shares unavailable without fabricating risk."
            ),
        )

    mrc = (cov_ann @ weights) / port_vol
    cc = weights * mrc
    rc_share = cc / port_vol

    inst_rows: list[dict[str, object]] = []
    strat_buckets: dict[str, dict[str, float]] = {}
    inst_agg: dict[str, dict[str, float | str]] = {}
    max_dev = 0.0
    warnings: list[str] = []

    for i, c in enumerate(constituents):
        actual_pct = float(rc_share[i]) * 100.0
        target_pct = float(b_norm[i]) * 100.0
        dev_pct = actual_pct - target_pct
        max_dev = max(max_dev, abs(dev_pct))

        row: dict[str, object] = {
            "key": c.key,
            "label": c.label,
            "instrument_id": str(c.instrument_id),
            "symbol": f"{c.exchange}:{c.symbol}",
            "strategy_id": c.strategy_id,
            "sector": c.sector,
            "weight_pct": _safe_dec(float(weights[i]) * 100.0),
            "marginal_risk_contribution_pct": _safe_dec(float(mrc[i]) * 100.0),
            "component_risk_contribution_pct": _safe_dec(float(cc[i]) * 100.0),
            "actual_risk_share_pct": _safe_dec(actual_pct),
            "target_risk_budget_pct": _safe_dec(target_pct),
            "risk_budget_deviation_pct": _safe_dec(dev_pct),
        }
        inst_rows.append(row)

        iid_str = str(c.instrument_id)
        ib = inst_agg.setdefault(
            iid_str,
            {
                "symbol": f"{c.exchange}:{c.symbol}",
                "weight": 0.0,
                "cc": 0.0,
                "rc": 0.0,
                "target": 0.0,
            },
        )
        ib["weight"] = float(ib["weight"]) + float(weights[i])
        ib["cc"] = float(ib["cc"]) + float(cc[i])
        ib["rc"] = float(ib["rc"]) + float(rc_share[i])
        ib["target"] = float(ib["target"]) + float(b_norm[i])

        s_key = c.strategy_id or "UNASSIGNED_INSTRUMENT"
        sb = strat_buckets.setdefault(s_key, {"weight": 0.0, "cc": 0.0, "rc": 0.0, "target": 0.0})
        sb["weight"] += float(weights[i])
        sb["cc"] += float(cc[i])
        sb["rc"] += float(rc_share[i])
        sb["target"] += float(b_norm[i])

    strat_rows = [
        {
            "strategy_id": s_key,
            "weight_pct": _safe_dec(vals["weight"] * 100.0),
            "component_risk_contribution_pct": _safe_dec(vals["cc"] * 100.0),
            "actual_risk_share_pct": _safe_dec(vals["rc"] * 100.0),
            "target_risk_budget_pct": _safe_dec(vals["target"] * 100.0),
            "risk_budget_deviation_pct": _safe_dec((vals["rc"] - vals["target"]) * 100.0),
        }
        for s_key, vals in sorted(strat_buckets.items())
    ]

    norm_w = weights / w_sum
    w_hhi = float(np.sum(norm_w**2))
    r_hhi = float(np.sum(rc_share**2))
    eff_bets = (1.0 / r_hhi) if r_hhi > 1e-12 else None
    max_rc_pct = float(np.max(rc_share)) * 100.0
    if max_rc_pct > 50.0:
        warnings.append(
            f"Risk concentration warning: single constituent contributes {max_rc_pct:.2f}% "
            "of total portfolio risk (> 50%)."
        )
    if eff_bets is not None and n >= 3 and eff_bets < 0.5 * n:
        warnings.append(
            f"Low effective risk diversification ({eff_bets:.2f} effective bets across {n} "
            "constituents)."
        )

    inst_agg_rows = [
        {
            "instrument_id": iid_s,
            "symbol": d["symbol"],
            "weight_pct": _safe_dec(float(d["weight"]) * 100.0),
            "component_risk_contribution_pct": _safe_dec(float(d["cc"]) * 100.0),
            "actual_risk_share_pct": _safe_dec(float(d["rc"]) * 100.0),
            "target_risk_budget_pct": _safe_dec(float(d["target"]) * 100.0),
            "risk_budget_deviation_pct": _safe_dec((float(d["rc"]) - float(d["target"])) * 100.0),
        }
        for iid_s, d in sorted(inst_agg.items())
    ]
    return {
        "status": "AVAILABLE",
        "portfolio_volatility_ann_pct": _safe_dec(port_vol * 100.0),
        "constituent_risk_contributions": inst_rows,
        "instrument_risk_contributions": inst_agg_rows,
        "instruments": inst_agg_rows,
        "strategy_risk_contributions": strat_rows,
        "max_abs_risk_budget_deviation_pct": _safe_dec(max_dev * 100.0),
        "concentration": {
            "weight_hhi": _safe_dec(w_hhi),
            "risk_hhi": _safe_dec(r_hhi),
            "effective_bets": _safe_dec(eff_bets),
        },
        "concentration_warnings": warnings,
    }


def compute_performance_summary(
    port_returns: np.ndarray,
    *,
    periods_per_year: float = 252.0,
    risk_free_rate: float = 0.0,
    confidence_level: float = 0.95,
) -> dict[str, object]:
    """Compute CAGR, Volatility, Sharpe, Sortino, Max Drawdown, VaR & CVaR on return series."""
    n = int(len(port_returns))
    if n < 2 or not np.all(np.isfinite(port_returns)):
        return {
            "observations_count": n,
            "cagr_pct": None,
            "total_return_pct": None,
            "annualized_volatility_pct": None,
            "sharpe_ratio": None,
            "sortino_ratio": None,
            "max_drawdown_pct": None,
            "historical_var_pct": None,
            "cvar_pct": None,
        }

    eq = np.cumprod(1.0 + port_returns)
    if not np.all(np.isfinite(eq)) or np.any(eq <= 0):
        return {
            "observations_count": n,
            "cagr_pct": None,
            "total_return_pct": None,
            "annualized_volatility_pct": None,
            "sharpe_ratio": None,
            "sortino_ratio": None,
            "max_drawdown_pct": None,
            "historical_var_pct": None,
            "cvar_pct": None,
        }

    total_ret_pct = (float(eq[-1]) - 1.0) * 100.0
    cagr_pct = (math.pow(float(eq[-1]), periods_per_year / float(n)) - 1.0) * 100.0
    mean_r = float(np.mean(port_returns))
    std_r = float(np.std(port_returns, ddof=1))
    ann_vol_pct = std_r * math.sqrt(periods_per_year) * 100.0
    rf_p = ((1.0 + risk_free_rate) ** (1.0 / periods_per_year)) - 1.0
    downside_dev = float(np.sqrt(np.mean(np.minimum(0.0, port_returns - rf_p) ** 2)))

    sharpe = ((mean_r - rf_p) / std_r) * math.sqrt(periods_per_year) if std_r > 1e-12 else None
    sortino = (
        ((mean_r - rf_p) / downside_dev) * math.sqrt(periods_per_year)
        if downside_dev > 1e-12
        else None
    )

    full_eq = np.concatenate([[1.0], eq])
    peaks = np.maximum.accumulate(full_eq)
    dd = float(np.max((peaks - full_eq) / peaks)) * 100.0

    alpha = 1.0 - confidence_level
    q_val = float(np.quantile(port_returns, alpha, method="lower"))
    h_var = max(0.0, -q_val)
    tail = port_returns[port_returns <= q_val]
    cvar = max(h_var, float(-np.mean(tail))) if len(tail) > 0 else h_var

    return {
        "observations_count": n,
        "cagr_pct": _safe_dec(cagr_pct),
        "total_return_pct": _safe_dec(total_ret_pct),
        "annualized_volatility_pct": _safe_dec(ann_vol_pct),
        "sharpe_ratio": _safe_dec(sharpe),
        "sortino_ratio": _safe_dec(sortino),
        "max_drawdown_pct": _safe_dec(dd),
        "historical_var_pct": _safe_dec(h_var * 100.0),
        "cvar_pct": _safe_dec(cvar * 100.0),
    }
