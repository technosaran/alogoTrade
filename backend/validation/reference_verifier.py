"""Independent quant validation service verifying persisted research artifacts fail-closed.

ISOLATION GUARANTEE:
This module intentionally imports ZERO calculation functions from `backend.backtesting.*`
or `backend.research.*`. All metric, return, drawdown, risk-adjusted ratio, reconciliation,
trade ledger, walk-forward, Monte Carlo, Bootstrap, DSR, CSCV PBO, and portfolio checks are
independently recomputed via isolated stdlib + NumPy/SciPy math and golden reference fixtures.
"""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
import hashlib
import itertools
import json
import math
import statistics
import uuid
from zoneinfo import ZoneInfo

import numpy as np
from scipy import stats
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.core.exceptions import ConflictError, DomainValidationError, ResourceNotFoundError
from backend.core.money import ZERO, format_decimal
from backend.monitoring.audit import AuditService
from backend.storage.models.calendars import CalendarOverrideModel, TradingCalendarModel
from backend.storage.models.governance import StrategyVersionModel, ValidationRunModel
from backend.storage.models.instruments import InstrumentModel
from backend.storage.models.phase5_research import (
    OptimizationTrialModel,
    PortfolioResearchRunModel,
    ResearchExperimentModel,
    RobustnessResultModel,
    WalkForwardWindowModel,
)
from backend.storage.models.research import (
    BacktestEquityPointModel,
    BacktestRunModel,
    BacktestTradeModel,
    HistoricalDatasetBarModel,
    HistoricalDatasetModel,
)

REFERENCE_VALIDATION_VERSION = "phase54-ref-2.1.0"
TEST_SUITE_ID = "phase54_independent_reference_suite"
APPROVED_TOLERANCE_PROFILE_ID = "phase54-strict-v1"
MACHINE_VALIDATOR_IDENTITY = "system:independent_verifier"

# Portfolio scale-aware verification tolerances:
# Producer serializes matrix cells, weights, vol%, and RC% via round_money(..., 1e-8)
# (max quantization error 5e-9 per entry) and applies PSD clipping / 1e-10 ridge.
_PORTFOLIO_COV_RTOL = 1e-4
_PORTFOLIO_COV_ATOL = 1e-6
_PORTFOLIO_CORR_RTOL = 1e-4
_PORTFOLIO_CORR_ATOL = 1e-5
_PORTFOLIO_VOL_PCT_RTOL = 1e-4
_PORTFOLIO_VOL_PCT_ATOL = 0.002
_PORTFOLIO_RC_PCT_RTOL = 1e-4
_PORTFOLIO_RC_PCT_ATOL = 0.01

APPROVED_TOLERANCE_PROFILE: dict[str, object] = {
    "profile_id": APPROVED_TOLERANCE_PROFILE_ID,
    "money_abs_tol": "0.01",
    "return_pct_abs_tol": "0.001",
    "cagr_pct_abs_tol": "0.01",
    "drawdown_pct_abs_tol": "0.001",
    "volatility_pct_abs_tol": "0.01",
    "ratio_abs_tol": "0.01",
    "trade_stat_abs_tol": "0.01",
    "portfolio_weight_abs_tol": "0.0001",
    "portfolio_metric_abs_tol": "0.01",
    "portfolio_cov_rel_tol": "0.0001",
    "portfolio_cov_abs_tol": "0.000001",
    "portfolio_corr_rel_tol": "0.0001",
    "portfolio_corr_abs_tol": "0.00001",
    "portfolio_vol_pct_rel_tol": "0.0001",
    "portfolio_vol_pct_abs_tol": "0.002",
    "portfolio_rc_pct_rel_tol": "0.0001",
    "portfolio_rc_pct_abs_tol": "0.01",
    "robustness_abs_tol": "0.01",
}

REQUIRED_CORE_CHECKS: tuple[str, ...] = (
    "strategy_dependency_hashes",
    "config_fingerprint_integrity",
    "dataset_and_backtest_integrity",
    "independent_metrics_parity",
    "fees_cash_equity_reconciliation",
    "long_only_cash_settled_invariants",
    "trade_ledger_parity",
    "independent_reference_fixtures",
)

_TIMEFRAME_MINUTES: dict[str, int | None] = {
    "1d": None,
    "1h": 60,
    "15m": 15,
    "5m": 5,
    "1m": 1,
}


def _canonical_sha256(payload: dict[str, object]) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _indep_periods_per_year(timeframe: str, session_minutes: int) -> float | None:
    tf = timeframe.strip()
    if tf not in _TIMEFRAME_MINUTES:
        return None
    mins = _TIMEFRAME_MINUTES[tf]
    if mins is None:
        return 252.0
    if session_minutes <= 0:
        return None
    return 252.0 * (float(session_minutes) / float(mins))


def _opt_float(val: object) -> float | None:
    if val is None or str(val).strip() in {"", "Unavailable", "None"}:
        return None
    try:
        f = float(str(val))
        return f if math.isfinite(f) else None
    except Exception:
        return None


def _opt_dec(val: object) -> Decimal | None:
    if val is None or str(val).strip() in {"", "Unavailable", "None"}:
        return None
    try:
        d = Decimal(str(val).strip())
        return d if d.is_finite() else None
    except Exception:
        return None


def _norm_cdf_erf(z: float) -> float:
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def _indep_lag1_autocorr(vals: list[float]) -> float | None:
    if len(vals) < 10:
        return None
    arr = np.asarray(vals, dtype=np.float64)
    x0 = arr[:-1]
    x1 = arr[1:]
    if float(np.std(x0, ddof=1)) <= 1e-12 or float(np.std(x1, ddof=1)) <= 1e-12:
        return None
    corr = float(np.corrcoef(x0, x1)[0, 1])
    return corr if math.isfinite(corr) else None


def _indep_resample_matrix(
    arr: np.ndarray,
    *,
    num_draws: int,
    block_size: int,
    rng: np.random.Generator,
) -> np.ndarray:
    """Independent IID or circular block resampling using NumPy Generator."""
    n = len(arr)
    if block_size <= 1:
        idx = rng.integers(0, n, size=(num_draws, n))
        return arr[idx]
    if block_size > n:
        raise ValueError(f"block_size ({block_size}) exceeds sample length ({n}).")
    num_blocks = math.ceil(n / block_size)
    starts = rng.integers(0, n, size=(num_draws, num_blocks))
    offsets = np.arange(block_size)
    indices = (starts[:, :, None] + offsets[None, None, :]) % n
    return arr[indices.reshape(num_draws, num_blocks * block_size)[:, :n]]


def _indep_path_stats(
    paths: np.ndarray, initial_capital: float, ruin_floor: float
) -> tuple[np.ndarray, np.ndarray, float]:
    """Independent terminal return %, max drawdown %, and ruin fraction."""
    init_col = np.full((paths.shape[0], 1), initial_capital, dtype=np.float64)
    full = np.concatenate([init_col, paths], axis=1)
    peaks = np.maximum.accumulate(full, axis=1)
    dds = np.where(peaks > 0.0, np.clip((peaks - full) / peaks, 0.0, 1.0), 1.0)
    max_dd_pct = np.max(dds, axis=1) * 100.0
    ret_pct = ((full[:, -1] - initial_capital) / initial_capital) * 100.0
    ruin_prob = float(np.mean(np.any(full <= ruin_floor, axis=1)))
    return ret_pct, max_dd_pct, ruin_prob


def _indep_quantiles(arr: np.ndarray) -> dict[str, float]:
    return {
        "p05": float(np.percentile(arr, 5)),
        "p25": float(np.percentile(arr, 25)),
        "p50": float(np.percentile(arr, 50)),
        "p75": float(np.percentile(arr, 75)),
        "p95": float(np.percentile(arr, 95)),
        "mean": float(np.mean(arr)),
    }


def validate_approved_tolerance_profile(profile: object) -> tuple[bool, str]:
    """Ensure persisted tolerance profile matches the approved server-side bounds."""
    if not isinstance(profile, dict):
        return False, "tolerance_profile is missing or not a JSON object."
    if profile.get("profile_id") != APPROVED_TOLERANCE_PROFILE_ID:
        return (
            False,
            f"Unsupported tolerance profile_id '{profile.get('profile_id')}' "
            f"(expected '{APPROVED_TOLERANCE_PROFILE_ID}').",
        )
    for key, max_raw in APPROVED_TOLERANCE_PROFILE.items():
        if key == "profile_id":
            continue
        if key not in profile:
            return False, f"Missing required tolerance bound '{key}'."
        try:
            cand = Decimal(str(profile[key]))
            cap = Decimal(str(max_raw))
        except Exception:
            return False, f"Malformed tolerance value for '{key}'."
        if not cand.is_finite() or cand <= ZERO or cand > cap:
            return False, f"Tolerance '{key}' ({cand}) exceeds approved cap ({cap})."
    return True, "Approved tolerance profile verified."


def _expected_dependency_fingerprints(
    version: StrategyVersionModel,
    backtest: BacktestRunModel,
    dataset: HistoricalDatasetModel,
    portfolio_experiment_id: uuid.UUID | None = None,
) -> dict[str, object]:
    raw_port = portfolio_experiment_id or (version.risk_config_json or {}).get(
        "portfolio_experiment_id"
    )
    return {
        "strategy_id": version.strategy_id,
        "strategy_source_ref": version.strategy_source_ref,
        "strategy_code_version": version.strategy_code_version,
        "version_number": version.version_number,
        "config_hash_sha256": version.config_hash_sha256,
        "backtest_run_id": str(backtest.id),
        "quant_engine_version": backtest.engine_version,
        "dataset_id": str(dataset.id),
        "dataset_version": dataset.version,
        "dataset_checksum_sha256": dataset.checksum_sha256,
        "calendar_code": version.calendar_code,
        "fee_schedule_code": version.fee_schedule_code,
        "walk_forward_experiment_id": (
            str(version.walk_forward_experiment_id)
            if version.walk_forward_experiment_id is not None
            else None
        ),
        "monte_carlo_experiment_id": (
            str(version.monte_carlo_experiment_id)
            if version.monte_carlo_experiment_id is not None
            else None
        ),
        "bootstrap_experiment_id": (
            str(version.bootstrap_experiment_id)
            if version.bootstrap_experiment_id is not None
            else None
        ),
        "overfitting_experiment_id": (
            str(version.overfitting_experiment_id)
            if version.overfitting_experiment_id is not None
            else None
        ),
        "sensitivity_experiment_id": (
            str(version.sensitivity_experiment_id)
            if version.sensitivity_experiment_id is not None
            else None
        ),
        "portfolio_experiment_id": str(raw_port) if raw_port else None,
    }


def verify_persisted_validation_evidence(
    val_run: ValidationRunModel | None,
    *,
    version: StrategyVersionModel,
    backtest: BacktestRunModel,
    dataset: HistoricalDatasetModel,
    now_utc: datetime,
    max_age_hours: int,
    require_portfolio_research: bool = False,
) -> list[str]:
    """Fail-closed inspection of persisted ValidationRunModel identity, summary, and checks."""
    reasons: list[str] = []
    if val_run is None:
        return ["No persisted ValidationRunModel exists for this StrategyVersion."]

    if val_run.validation_status != "PASSED":
        reasons.append(f"Validation status is '{val_run.validation_status}' (must be PASSED).")
    if val_run.validated_by != MACHINE_VALIDATOR_IDENTITY:
        reasons.append(
            f"ValidationRun validated_by='{val_run.validated_by}' is not the trusted "
            f"machine verifier '{MACHINE_VALIDATOR_IDENTITY}'."
        )
    if val_run.strategy_version_id != version.id:
        reasons.append("ValidationRun belongs to a different strategy_version_id.")
    if (
        val_run.strategy_id != version.strategy_id
        or val_run.version_number != version.version_number
    ):
        reasons.append("ValidationRun strategy_id or version_number mismatch.")
    if val_run.config_hash_sha256 != version.config_hash_sha256:
        reasons.append("Strategy config fingerprint mismatch.")
    if val_run.backtest_run_id != version.backtest_run_id or backtest.id != version.backtest_run_id:
        reasons.append("Backtest run ID mismatch.")
    if val_run.dataset_id != version.dataset_id or dataset.id != version.dataset_id:
        reasons.append("Dataset ID mismatch.")
    if dataset.status != "VALID":
        reasons.append(f"Dataset status is '{dataset.status}' (must be 'VALID').")
    if (
        val_run.dataset_checksum_sha256 != version.dataset_checksum_sha256
        or dataset.checksum_sha256 != version.dataset_checksum_sha256
        or backtest.dataset_checksum_sha256 != version.dataset_checksum_sha256
    ):
        reasons.append("Dataset SHA-256 checksum mismatch.")
    if val_run.quant_engine_version != backtest.engine_version:
        reasons.append("Quant engine version mismatch.")
    if val_run.reference_validation_version != REFERENCE_VALIDATION_VERSION:
        reasons.append(
            f"Unsupported reference_validation_version '{val_run.reference_validation_version}' "
            f"(expected '{REFERENCE_VALIDATION_VERSION}')."
        )
    if val_run.test_suite_id != TEST_SUITE_ID:
        reasons.append(
            f"Unsupported test_suite_id '{val_run.test_suite_id}' (expected '{TEST_SUITE_ID}')."
        )

    tol_ok, tol_msg = validate_approved_tolerance_profile(val_run.tolerance_profile_json)
    if not tol_ok:
        reasons.append(tol_msg)

    raw_linked_port = (version.risk_config_json or {}).get("portfolio_experiment_id")
    if require_portfolio_research and not raw_linked_port:
        reasons.append(
            "Portfolio research is required by policy but no portfolio_experiment_id is linked."
        )

    summary = val_run.results_summary_json
    if not isinstance(summary, dict):
        reasons.append("Persisted results_summary is malformed.")
    else:
        if summary.get("reference_validation_version") != REFERENCE_VALIDATION_VERSION:
            reasons.append("results_summary reference_validation_version mismatch.")
        if summary.get("test_suite_id") != TEST_SUITE_ID:
            reasons.append("results_summary test_suite_id mismatch.")
        if summary.get("tolerance_profile_id") != APPROVED_TOLERANCE_PROFILE_ID:
            reasons.append("results_summary tolerance_profile_id mismatch.")

        exec_ctx = summary.get("execution_context")
        if (
            not isinstance(exec_ctx, dict)
            or exec_ctx.get("execution_mode") != "MACHINE_AUTOMATED_REFERENCE_VERIFIER"
            or exec_ctx.get("isolation_mode") != "ZERO_PRODUCTION_QUANT_IMPORTS"
        ):
            reasons.append("Validation execution_context missing or non-machine execution mode.")

        dep_fp = summary.get("dependency_fingerprints")
        expected_fp = _expected_dependency_fingerprints(version, backtest, dataset)
        if not isinstance(dep_fp, dict) or dep_fp != expected_fp:
            reasons.append("Dependency fingerprint drift detected since validation ran.")

        raw_checks = summary.get("checks")
        if not isinstance(raw_checks, list) or not raw_checks:
            reasons.append("Persisted validation checks array is missing or empty.")
        else:
            parsed_checks: dict[str, bool] = {}
            failed_entries = 0
            malformed = False
            for item in raw_checks:
                if not isinstance(item, dict) or not isinstance(item.get("check"), str):
                    malformed = True
                    break
                passed_val = item.get("passed")
                if not isinstance(passed_val, bool):
                    malformed = True
                    break
                parsed_checks[item["check"]] = passed_val
                if not passed_val:
                    failed_entries += 1
            if malformed:
                reasons.append("Persisted validation check entries are malformed.")
            else:
                if len(raw_checks) != val_run.total_check_count:
                    reasons.append(
                        f"Check count mismatch: summary={len(raw_checks)} vs "
                        f"total_check_count={val_run.total_check_count}."
                    )
                if val_run.failed_check_count != 0 or failed_entries != 0:
                    reasons.append(
                        f"Validation contains failed checks (count={val_run.failed_check_count}, "
                        f"summary_failures={failed_entries})."
                    )
                required_checks = list(REQUIRED_CORE_CHECKS)
                if version.walk_forward_experiment_id is not None:
                    required_checks.append("walk_forward_zero_leakage")
                if version.monte_carlo_experiment_id is not None:
                    required_checks.append("monte_carlo_verification")
                if version.bootstrap_experiment_id is not None:
                    required_checks.append("bootstrap_verification")
                if version.overfitting_experiment_id is not None:
                    required_checks.append("overfitting_dsr_pbo_verification")
                if version.sensitivity_experiment_id is not None:
                    required_checks.append("sensitivity_verification")
                if require_portfolio_research or raw_linked_port is not None:
                    required_checks.append("portfolio_math_verification")
                missing_req = [rk for rk in required_checks if rk not in parsed_checks]
                failed_req = [rk for rk in required_checks if parsed_checks.get(rk) is False]
                if missing_req:
                    reasons.append(f"Incomplete validation suite; missing checks: {missing_req}.")
                if failed_req:
                    reasons.append(f"Required validation checks did not pass: {failed_req}.")

    val_ts = val_run.validation_timestamp
    if val_ts.tzinfo is None:
        val_ts = val_ts.replace(tzinfo=UTC)
    else:
        val_ts = val_ts.astimezone(UTC)
    if val_ts > (now_utc + timedelta(seconds=5)):
        reasons.append("Validation timestamp cannot be in the future.")
    if (now_utc - val_ts) > timedelta(hours=max_age_hours):
        reasons.append(f"Validation evidence is stale (> {max_age_hours}h old).")

    return reasons


def _run_internal_reference_fixtures() -> tuple[bool, str]:
    """Execute independent hand-calculated golden fixtures verifying verifier formulas."""
    # Fixture 1: Performance + trade statistics + zero-variance edge cases
    eq_vals = [
        Decimal("100000.00"),
        Decimal("110000.00"),
        Decimal("99000.00"),
        Decimal("118800.00"),
    ]
    init = eq_vals[0]
    tot_ret = float(((eq_vals[-1] - init) / init) * Decimal("100"))
    if abs(tot_ret - 18.8) > 1e-6:
        return False, f"Fixture1 total return failed: {tot_ret}"
    peak = init
    mdd_amt = ZERO
    mdd_pct = 0.0
    for e in eq_vals:
        peak = max(peak, e)
        da = peak - e
        mdd_amt = max(mdd_amt, da)
        mdd_pct = max(mdd_pct, float((da / peak) * Decimal("100")))
    if mdd_amt != Decimal("11000.00") or abs(mdd_pct - 10.0) > 1e-6:
        return False, f"Fixture1 drawdown failed: amt={mdd_amt}, pct={mdd_pct}"
    rec = float((eq_vals[-1] - init) / mdd_amt)
    if abs(rec - (18800.0 / 11000.0)) > 1e-6:
        return False, f"Fixture1 recovery factor failed: {rec}"
    tr_pnls = [Decimal("10000.00"), Decimal("-5000.00"), Decimal("13800.00")]
    wins = [p for p in tr_pnls if p > ZERO]
    losses = [p for p in tr_pnls if p < ZERO]
    pf = float(sum(wins, ZERO) / abs(sum(losses, ZERO)))
    exp_val = float(sum(tr_pnls, ZERO) / Decimal(len(tr_pnls)))
    if abs(pf - 4.76) > 1e-6 or abs(exp_val - (18800.0 / 3.0)) > 1e-6:
        return False, f"Fixture1 trade stats failed: pf={pf}, exp={exp_val}"

    # Fixture 2: Analytical CAGR, Sortino, Calmar & zero-variance handling
    cagr_365 = (math.pow(1.21, 365.25 / 730.5) - 1.0) * 100.0
    if abs(cagr_365 - 10.0) > 1e-6:
        return False, f"Fixture2 CAGR failed: {cagr_365}"
    flat_rets = [0.0, 0.0, 0.0, 0.0]
    if statistics.stdev(flat_rets) > 1e-12:
        return False, "Fixture2 zero-variance guard failed."
    sample_rets = [0.02, -0.01, 0.03, -0.005]
    downside_sq = math.fsum(min(r, 0.0) ** 2 for r in sample_rets) / len(sample_rets)
    down_dev = math.sqrt(downside_sq)
    sortino_ref = (statistics.fmean(sample_rets) / down_dev) * math.sqrt(252.0)
    expected_down_dev = math.sqrt((0.01**2 + 0.005**2) / 4.0)
    if abs(down_dev - expected_down_dev) > 1e-12 or not math.isfinite(sortino_ref):
        return False, f"Fixture2 Sortino failed: {sortino_ref}"

    # Fixture 3: Hand-calculated 2-asset covariance, correlation, volatility & risk contributions
    mat = np.array([[0.01, -0.01], [-0.01, 0.01], [0.02, -0.02], [-0.02, 0.02]], dtype=np.float64)
    w = np.array([0.5, 0.5], dtype=np.float64)
    centered = mat - np.mean(mat, axis=0, keepdims=True)
    cov_2 = ((centered.T @ centered) / float(len(mat) - 1)) * 252.0
    eigs_2, vecs_2 = np.linalg.eigh(0.5 * (cov_2 + cov_2.T))
    cov_psd = (vecs_2 * np.maximum(eigs_2, 0.0)) @ vecs_2.T
    if float(w @ cov_psd @ w) > 1e-12:
        return False, "Fixture3 negative-correlation hedge calibration failed."
    mat_pos = np.array([[0.01, 0.00], [0.02, 0.03], [-0.01, 0.01], [0.00, 0.02]], dtype=np.float64)
    c_pos = mat_pos - np.mean(mat_pos, axis=0, keepdims=True)
    cov_pos = ((c_pos.T @ c_pos) / float(len(mat_pos) - 1)) * 252.0
    p_vol = math.sqrt(float(w @ cov_pos @ w))
    rc_pct = (w * ((cov_pos @ w) / p_vol)) / p_vol * 100.0
    if abs(float(np.sum(rc_pct)) - 100.0) > 1e-6:
        return False, f"Fixture3 risk contribution sum != 100%: {np.sum(rc_pct)}"

    # Fixture 4: Seeded circular resampling, normal CDF & CSCV zero-variance calibration
    src_blk = np.array([1.0, 2.0, 3.0, 4.0], dtype=np.float64)
    rng_fix = np.random.default_rng(7)
    samp_blk = _indep_resample_matrix(src_blk, num_draws=4, block_size=2, rng=rng_fix)
    if samp_blk.shape != (4, 4) or not np.all(np.isin(samp_blk, src_blk)):
        return False, "Fixture4 circular block resampling calibration failed."
    if abs(_norm_cdf_erf(0.0) - 0.5) > 1e-12 or abs(_norm_cdf_erf(1.95996398454) - 0.975) > 1e-9:
        return False, "Fixture4 erf normal CDF calibration failed."

    return True, "All 4 independent hand-calculated reference fixtures passed."


def _recompute_cscv_pbo_independent(
    mat: np.ndarray, *, num_partitions: int | None, std_tol: float
) -> dict[str, object]:
    """Independent CSCV PBO reference implementation enforcing IS/OOS non-zero std."""
    n_trials, n_obs = mat.shape
    if n_trials < 2 or n_obs < 20:
        return {"status": "Unavailable", "pbo": "Unavailable"}
    s_parts = (
        num_partitions
        if num_partitions is not None
        else (8 if n_obs >= 48 else (6 if n_obs >= 30 else 4))
    )
    if s_parts < 4 or s_parts % 2 != 0 or (n_obs // s_parts) < 4:
        return {"status": "Unavailable", "pbo": "Unavailable"}
    rem = n_obs % s_parts
    eff = mat[:, rem:]
    blen = eff.shape[1] // s_parts
    blocks = [eff[:, b * blen : (b + 1) * blen] for b in range(s_parts)]
    omegas: list[float] = []
    logits: list[float] = []
    excluded_trials: set[int] = set()

    for is_idx in itertools.combinations(range(s_parts), s_parts // 2):
        is_set = set(is_idx)
        oos_idx = [k for k in range(s_parts) if k not in is_set]
        is_m = np.concatenate([blocks[k] for k in is_idx], axis=1)
        oos_m = np.concatenate([blocks[k] for k in oos_idx], axis=1)
        is_sd = np.std(is_m, axis=1, ddof=1)
        oos_sd = np.std(oos_m, axis=1, ddof=1)
        elig: list[int] = []
        for t in range(n_trials):
            if float(is_sd[t]) > std_tol and float(oos_sd[t]) > std_tol:
                elig.append(t)
            else:
                excluded_trials.add(t)
        if len(elig) < 2:
            return {
                "status": "Unavailable",
                "pbo": "Unavailable",
                "excluded_trials_count": len(excluded_trials),
            }
        sr_is = np.asarray([float(np.mean(is_m[t]) / is_sd[t]) for t in elig], dtype=np.float64)
        sr_oos = np.asarray([float(np.mean(oos_m[t]) / oos_sd[t]) for t in elig], dtype=np.float64)
        winner_pos = int(np.argmax(sr_is))
        ranks_oos = stats.rankdata(sr_oos, method="average")
        omega_c = float(ranks_oos[winner_pos]) / float(len(elig) + 1)
        omegas.append(omega_c)
        logits.append(math.log(omega_c / (1.0 - omega_c)))

    return {
        "status": "COMPUTED",
        "pbo": float(np.mean(np.asarray(omegas, dtype=np.float64) <= 0.5)),
        "partitions_s": s_parts,
        "cscv_combinations": len(omegas),
        "excluded_trials_count": len(excluded_trials),
        "median_oos_relative_rank": float(np.median(np.asarray(omegas, dtype=np.float64))),
        "median_logit": float(np.median(np.asarray(logits, dtype=np.float64))),
    }


class IndependentValidationService:
    """Runs and persists independent verification runs against StrategyVersion artifacts."""

    def __init__(self, *, audit: AuditService | None = None) -> None:
        self._audit = audit or AuditService()

    def run_validation(
        self,
        session: Session,
        strategy_version_id: uuid.UUID,
        *,
        authenticated_trigger: str | None = None,
        untrusted_client_actor_claim: str | None = None,
        portfolio_experiment_id: uuid.UUID | None = None,
        idempotency_key: str | None = None,
        request_id: str = "independent-validation",
    ) -> ValidationRunModel:
        """Verify persisted StrategyVersion artifacts independently and save ValidationRunModel."""
        if idempotency_key:
            existing = session.execute(
                select(ValidationRunModel).where(
                    ValidationRunModel.idempotency_key == idempotency_key
                )
            ).scalar_one_or_none()
            if existing is not None:
                if existing.strategy_version_id != strategy_version_id:
                    raise ConflictError(
                        "Validation idempotency_key is already bound to a different "
                        "StrategyVersion."
                    )
                return existing

        sv = session.get(StrategyVersionModel, strategy_version_id)
        if sv is None:
            raise ResourceNotFoundError(f"StrategyVersion '{strategy_version_id}' not found.")
        backtest = session.get(BacktestRunModel, sv.backtest_run_id)
        dataset = session.get(HistoricalDatasetModel, sv.dataset_id)
        if backtest is None or dataset is None:
            raise ResourceNotFoundError("Linked backtest or dataset not found.")

        eff_port_id = portfolio_experiment_id
        if eff_port_id is None:
            raw_pid = (sv.risk_config_json or {}).get("portfolio_experiment_id")
            if raw_pid:
                eff_port_id = uuid.UUID(str(raw_pid))

        now_utc = datetime.now(UTC)
        dep_fingerprints = _expected_dependency_fingerprints(
            sv, backtest, dataset, portfolio_experiment_id=eff_port_id
        )
        exec_context: dict[str, object] = {
            "execution_mode": "MACHINE_AUTOMATED_REFERENCE_VERIFIER",
            "verifier_service": "IndependentValidationService",
            "reference_validation_version": REFERENCE_VALIDATION_VERSION,
            "test_suite_id": TEST_SUITE_ID,
            "tolerance_profile_id": APPROVED_TOLERANCE_PROFILE_ID,
            "trigger_authenticated": bool(authenticated_trigger),
            "authenticated_trigger_identity": authenticated_trigger,
            "untrusted_client_actor_claim": (
                untrusted_client_actor_claim.strip() if untrusted_client_actor_claim else None
            ),
            "isolation_mode": "ZERO_PRODUCTION_QUANT_IMPORTS",
            "request_id": request_id,
        }

        val_run = ValidationRunModel(
            strategy_version_id=sv.id,
            strategy_id=sv.strategy_id,
            version_number=sv.version_number,
            config_hash_sha256=sv.config_hash_sha256,
            backtest_run_id=backtest.id,
            dataset_id=dataset.id,
            dataset_checksum_sha256=dataset.checksum_sha256,
            quant_engine_version=backtest.engine_version,
            reference_validation_version=REFERENCE_VALIDATION_VERSION,
            test_suite_id=TEST_SUITE_ID,
            tolerance_profile_json=dict(APPROVED_TOLERANCE_PROFILE),
            validation_status="PENDING",
            failed_check_count=0,
            total_check_count=0,
            results_summary_json={"execution_context": exec_context},
            validated_by=MACHINE_VALIDATOR_IDENTITY,
            validation_timestamp=now_utc,
            idempotency_key=idempotency_key,
            created_at=now_utc,
        )
        session.add(val_run)
        session.flush()

        checks: list[dict[str, object]] = []
        failures: list[str] = []

        def record(name: str, passed: bool, detail: str) -> None:
            checks.append({"check": name, "passed": passed, "detail": detail})
            if not passed:
                failures.append(f"{name}: {detail}")

        # 1. Dependency consistency check
        universe = list(sv.instrument_universe_json or [])
        uni_inst_id = str(universe[0].get("instrument_id", "")) if universe else ""
        deps_ok = (
            sv.strategy_id == backtest.strategy_id
            and sv.strategy_code_version == backtest.strategy_version
            and sv.dataset_id == dataset.id
            and backtest.dataset_id == dataset.id
            and uni_inst_id == str(backtest.instrument_id)
            and sv.fee_schedule_code == backtest.fee_schedule_code
            and sv.slippage_bps == backtest.slippage_bps
        )
        record(
            "strategy_dependency_hashes",
            deps_ok,
            "Strategy, engine, universe, fee schedule, and dataset IDs aligned."
            if deps_ok
            else "StrategyVersion dependencies drifted from linked BacktestRun/Dataset.",
        )

        # 2. Config fingerprint integrity
        recomputed_cfg_hash = _canonical_sha256(
            {
                "strategy_id": sv.strategy_id,
                "version_number": sv.version_number,
                "source_ref": sv.strategy_source_ref,
                "parameters": dict(sv.parameters_json or {}),
                "universe": list(sv.instrument_universe_json or []),
                "timeframe": sv.timeframe,
                "risk_config": dict(sv.risk_config_json or {}),
                "backtest_run_id": str(sv.backtest_run_id),
                "dataset_checksum_sha256": sv.dataset_checksum_sha256,
                "fee_schedule_code": sv.fee_schedule_code,
                "slippage_bps": format_decimal(sv.slippage_bps),
            }
        )
        record(
            "config_fingerprint_integrity",
            recomputed_cfg_hash == sv.config_hash_sha256,
            "Canonical SHA-256 matches StrategyVersion."
            if recomputed_cfg_hash == sv.config_hash_sha256
            else f"Mismatch: stored={sv.config_hash_sha256}, recomputed={recomputed_cfg_hash}.",
        )

        # 3. Dataset & backtest checksum & completeness integrity
        ds_ok = (
            dataset.status == "VALID"
            and dataset.missing_bars_count == 0
            and dataset.checksum_sha256 == sv.dataset_checksum_sha256
            and backtest.dataset_checksum_sha256 == sv.dataset_checksum_sha256
            and backtest.status == "SUCCEEDED"
        )
        record(
            "dataset_and_backtest_integrity",
            ds_ok,
            "Dataset VALID with 0 missing bars, checksums aligned, backtest SUCCEEDED."
            if ds_ok
            else "Dataset invalid/incomplete, checksum mismatch, or backtest not SUCCEEDED.",
        )

        # 4. Load persisted equity & trade series
        eq_rows = list(
            session.execute(
                select(BacktestEquityPointModel)
                .where(BacktestEquityPointModel.backtest_run_id == backtest.id)
                .order_by(BacktestEquityPointModel.bar_index.asc())
            )
            .scalars()
            .all()
        )
        trade_rows = list(
            session.execute(
                select(BacktestTradeModel)
                .where(BacktestTradeModel.backtest_run_id == backtest.id)
                .order_by(BacktestTradeModel.exit_bar_index.asc(), BacktestTradeModel.id.asc())
            )
            .scalars()
            .all()
        )
        metrics = dict(backtest.metrics or {})

        bar_rets: list[float] = []
        if not eq_rows:
            record("independent_metrics_parity", False, "Backtest contains zero equity points.")
            record(
                "fees_cash_equity_reconciliation",
                False,
                "Cannot reconcile cash and equity without persisted equity points.",
            )
            record(
                "long_only_cash_settled_invariants",
                False,
                "Cannot verify non-negative cash/positions without equity points.",
            )
        else:
            init_cap = backtest.initial_capital
            final_pt = eq_rows[-1]
            final_eq = final_pt.equity
            ref_tot_ret = float(((final_eq - init_cap) / init_cap) * Decimal("100"))
            prod_tot_ret = _opt_float(metrics.get("total_return_pct"))

            peak = init_cap
            peak_idx = 0
            dd_start: int | None = None
            max_dd_amt = ZERO
            max_dd_pct = 0.0
            max_dd_bars = 0
            chronological_ok = True
            bar_eq_identity_ok = True
            non_negative_ok = True

            for idx, pt in enumerate(eq_rows):
                if pt.position_quantity < ZERO or pt.cash_balance < ZERO or pt.equity < ZERO:
                    non_negative_ok = False
                if abs((pt.cash_balance + pt.market_value) - pt.equity) > Decimal("0.01"):
                    bar_eq_identity_ok = False
                if idx > 0 and pt.bar_timestamp <= eq_rows[idx - 1].bar_timestamp:
                    chronological_ok = False
                if pt.equity >= peak:
                    peak = pt.equity
                    peak_idx = idx
                    dd_start = None
                else:
                    if dd_start is None:
                        dd_start = peak_idx
                    dd_a = peak - pt.equity
                    max_dd_amt = max(max_dd_amt, dd_a)
                    if peak > ZERO:
                        max_dd_pct = max(max_dd_pct, float((dd_a / peak) * Decimal("100")))
                    max_dd_bars = max(max_dd_bars, max(1, idx - dd_start))

            prod_dd_pct = _opt_float(metrics.get("max_drawdown_pct"))
            prod_dd_amt = _opt_float(metrics.get("max_drawdown_amount"))
            prod_dd_bars = metrics.get("max_drawdown_duration_bars")
            ret_ok = prod_tot_ret is not None and abs(prod_tot_ret - ref_tot_ret) <= 0.001
            dd_ok = (
                prod_dd_pct is not None
                and abs(prod_dd_pct - max_dd_pct) <= 0.001
                and prod_dd_amt is not None
                and abs(prod_dd_amt - float(max_dd_amt)) <= 0.01
                and prod_dd_bars == max_dd_bars
            )

            ppy = _indep_periods_per_year(backtest.timeframe, backtest.session_minutes_per_day)
            span_days = (
                final_pt.bar_timestamp - eq_rows[0].bar_timestamp
            ).total_seconds() / 86400.0
            cagr_ref: float | None = None
            if ppy is not None and len(eq_rows) >= 2 and span_days >= 1.0 and final_eq > ZERO:
                try:
                    cagr_ref = (
                        math.pow(float(final_eq / init_cap), 365.25 / span_days) - 1.0
                    ) * 100.0
                    if not math.isfinite(cagr_ref) or abs(cagr_ref) > 1e11:
                        cagr_ref = None
                except OverflowError:
                    cagr_ref = None
            prod_cagr = _opt_float(metrics.get("cagr_pct"))
            cagr_ok = (prod_cagr is None and cagr_ref is None) or (
                prod_cagr is not None and cagr_ref is not None and abs(prod_cagr - cagr_ref) <= 0.01
            )

            bar_rets = [
                float((eq_rows[i].equity - eq_rows[i - 1].equity) / eq_rows[i - 1].equity)
                for i in range(1, len(eq_rows))
                if eq_rows[i - 1].equity > ZERO
            ]
            ratios_ok = cagr_ok
            ratio_notes: list[str] = []
            if not cagr_ok:
                ratio_notes.append(f"CAGR mismatch (prod={prod_cagr}, ref={cagr_ref})")

            if ppy is not None and len(bar_rets) >= 2:
                sd_bar = statistics.stdev(bar_rets)
                ref_vol = sd_bar * math.sqrt(ppy) * 100.0
                prod_vol = _opt_float(metrics.get("annualized_volatility_pct"))
                if prod_vol is None or abs(prod_vol - ref_vol) > 0.01:
                    ratios_ok = False
                    ratio_notes.append(f"Vol mismatch (prod={prod_vol}, ref={ref_vol:.6f})")

                rf_ann = float(backtest.risk_free_rate)
                rf_bar = ((1.0 + rf_ann) ** (1.0 / ppy)) - 1.0
                excess = [r - rf_bar for r in bar_rets]
                mean_ex = math.fsum(excess) / len(excess)

                ref_sh = ((mean_ex / sd_bar) * math.sqrt(ppy)) if sd_bar > 1e-12 else None
                prod_sh = _opt_float(metrics.get("sharpe_ratio"))
                if (ref_sh is None) != (prod_sh is None) or (
                    ref_sh is not None and prod_sh is not None and abs(prod_sh - ref_sh) > 0.01
                ):
                    ratios_ok = False
                    ratio_notes.append(f"Sharpe mismatch (prod={prod_sh}, ref={ref_sh})")

                down_dev = math.sqrt(math.fsum(min(ex, 0.0) ** 2 for ex in excess) / len(excess))
                ref_sortino = (mean_ex / down_dev) * math.sqrt(ppy) if down_dev > 1e-12 else None
                prod_sortino = _opt_float(metrics.get("sortino_ratio"))
                if (ref_sortino is None) != (prod_sortino is None) or (
                    ref_sortino is not None
                    and prod_sortino is not None
                    and abs(prod_sortino - ref_sortino) > 0.01
                ):
                    ratios_ok = False
                    ratio_notes.append(f"Sortino mismatch (prod={prod_sortino}, ref={ref_sortino})")
            else:
                for unavail_k in ("annualized_volatility_pct", "sharpe_ratio", "sortino_ratio"):
                    if _opt_float(metrics.get(unavail_k)) is not None:
                        ratios_ok = False
                        ratio_notes.append(
                            f"{unavail_k} must be Unavailable when annualization/"
                            "<2 returns is undefined"
                        )

            ref_calmar = (
                (cagr_ref / max_dd_pct)
                if (ppy is not None and cagr_ref is not None and max_dd_pct > 0.0)
                else None
            )
            prod_calmar = _opt_float(metrics.get("calmar_ratio"))
            if (ref_calmar is None) != (prod_calmar is None) or (
                ref_calmar is not None
                and prod_calmar is not None
                and abs(prod_calmar - ref_calmar) > 0.01
            ):
                ratios_ok = False
                ratio_notes.append(f"Calmar mismatch (prod={prod_calmar}, ref={ref_calmar})")

            ref_rec = float((final_eq - init_cap) / max_dd_amt) if max_dd_amt > ZERO else None
            prod_rec = _opt_float(metrics.get("recovery_factor"))
            if (ref_rec is None) != (prod_rec is None) or (
                ref_rec is not None and prod_rec is not None and abs(prod_rec - ref_rec) > 0.01
            ):
                ratios_ok = False
                ratio_notes.append(f"Recovery factor mismatch (prod={prod_rec}, ref={ref_rec})")

            record(
                "independent_metrics_parity",
                ret_ok and dd_ok and ratios_ok and chronological_ok,
                (
                    "All return, CAGR, drawdown, volatility, Sharpe, Sortino, Calmar & "
                    "recovery checks passed."
                )
                if (ret_ok and dd_ok and ratios_ok and chronological_ok)
                else f"chron={chronological_ok} ret={ret_ok} dd={dd_ok}; {'; '.join(ratio_notes)}",
            )

            # 5. Fees, cash ledger, position quantities & equity reconciliation
            prod_rec_diff = _opt_dec(metrics.get("reconciliation_diff"))
            prod_net_pnl = _opt_dec(metrics.get("net_pnl"))
            prod_real_gross = _opt_dec(metrics.get("realized_gross_pnl"))
            prod_real_net = _opt_dec(metrics.get("realized_net_pnl"))
            prod_tx_costs = _opt_dec(metrics.get("total_transaction_costs"))
            div_amt = _opt_dec(metrics.get("dividends_received")) or ZERO
            rights_sale_amt = _opt_dec(metrics.get("rights_sale_proceeds")) or ZERO
            splits_cnt = int(str(metrics.get("splits_applied_count", 0) or 0))
            ref_real_gross = (
                sum((t.gross_pnl for t in trade_rows), ZERO) + div_amt + rights_sale_amt
            )
            ref_real_net = sum((t.net_pnl for t in trade_rows), ZERO) + div_amt + rights_sale_amt
            ref_trade_fees = sum((t.fees_and_taxes for t in trade_rows), ZERO)

            if backtest.finished_with_open_position:
                open_q = _opt_dec((backtest.open_position or {}).get("quantity"))
                open_qty_ok = open_q is not None and abs(
                    open_q - final_pt.position_quantity
                ) <= Decimal("0.0001")
            else:
                open_qty_ok = final_pt.position_quantity == ZERO

            realized_pnl_match_ok = (
                (
                    prod_real_gross is not None
                    and abs(prod_real_gross - ref_real_gross) <= Decimal("0.01")
                    and prod_real_net is not None
                    and abs(prod_real_net - ref_real_net) <= Decimal("0.01")
                )
                if splits_cnt == 0
                else (
                    prod_real_gross is not None
                    and prod_real_net is not None
                    and prod_real_gross >= ref_real_gross - Decimal("0.01")
                    and prod_real_net >= ref_real_net - Decimal("0.01")
                    and prod_real_net <= prod_real_gross + Decimal("0.01")
                )
            )

            recon_ok = (
                bar_eq_identity_ok
                and abs(final_eq - backtest.final_equity) <= Decimal("0.01")
                and prod_rec_diff is not None
                and abs(prod_rec_diff) <= Decimal("0.01")
                and prod_net_pnl is not None
                and abs((init_cap + prod_net_pnl) - final_eq) <= Decimal("0.01")
                and realized_pnl_match_ok
                and prod_tx_costs is not None
                and (
                    abs(prod_tx_costs - ref_trade_fees) <= Decimal("0.01")
                    if not backtest.finished_with_open_position
                    else prod_tx_costs + Decimal("0.01") >= ref_trade_fees
                )
                and open_qty_ok
            )
            record(
                "fees_cash_equity_reconciliation",
                recon_ok,
                "Equity-cash-position identity, closed-trade PnL sum, and fee ledger reconciled."
                if recon_ok
                else "Cash/position/fee/equity reconciliation mismatch detected.",
            )

            short_forbidden = not bool(
                (backtest.risk_config or {}).get("allow_short_selling", False)
            )
            record(
                "long_only_cash_settled_invariants",
                non_negative_ok and short_forbidden,
                "All equity/cash/position quantities >= 0 and allow_short_selling=False."
                if (non_negative_ok and short_forbidden)
                else "Negative balance/position or short selling flag detected.",
            )

        # 6. Full independent trade ledger & statistics parity
        prod_trades_cnt = int(str(metrics.get("number_of_trades", 0) or 0))
        trades_ok = len(trade_rows) == prod_trades_cnt
        trade_detail = f"Verified {len(trade_rows)} closed trade(s)."
        if trades_ok and trade_rows:
            wins = [t for t in trade_rows if t.net_pnl > ZERO]
            losses = [t for t in trade_rows if t.net_pnl < ZERO]
            evens = [t for t in trade_rows if t.net_pnl == ZERO]
            for tr in trade_rows:
                if abs((tr.gross_pnl - tr.fees_and_taxes) - tr.net_pnl) > Decimal("0.02"):
                    trades_ok = False
                    trade_detail = "Per-trade gross_pnl - fees_and_taxes != net_pnl."
                    break
            if trades_ok:
                ref_wr = (float(len(wins)) / float(len(trade_rows))) * 100.0
                ref_exp = float(
                    sum((t.net_pnl for t in trade_rows), ZERO) / Decimal(len(trade_rows))
                )
                loss_abs = abs(sum((t.net_pnl for t in losses), ZERO))
                ref_pf = (
                    float(sum((t.net_pnl for t in wins), ZERO) / loss_abs)
                    if loss_abs > ZERO
                    else None
                )
                prod_wr = _opt_float(metrics.get("win_rate_pct"))
                prod_exp = _opt_float(metrics.get("expectancy"))
                prod_pf = _opt_float(metrics.get("profit_factor"))
                max_streak = 0
                cur_streak = 0
                for tr in trade_rows:
                    if tr.net_pnl < ZERO:
                        cur_streak += 1
                        max_streak = max(max_streak, cur_streak)
                    else:
                        cur_streak = 0

                if (
                    metrics.get("winning_trades") != len(wins)
                    or metrics.get("losing_trades") != len(losses)
                    or metrics.get("breakeven_trades") != len(evens)
                    or metrics.get("max_consecutive_losses") != max_streak
                    or prod_wr is None
                    or abs(prod_wr - ref_wr) > 0.01
                    or prod_exp is None
                    or abs(prod_exp - ref_exp) > 0.01
                    or (ref_pf is None) != (prod_pf is None)
                    or (ref_pf is not None and prod_pf is not None and abs(prod_pf - ref_pf) > 0.01)
                ):
                    trades_ok = False
                    trade_detail = (
                        f"Trade summary mismatch (wr={prod_wr}/{ref_wr:.4f}, "
                        f"pf={prod_pf}/{ref_pf}, exp={prod_exp}/{ref_exp:.4f})."
                    )
        elif trades_ok and not trade_rows:
            if (
                metrics.get("win_rate_pct") is not None
                or metrics.get("profit_factor") is not None
                or metrics.get("expectancy") is not None
            ):
                trades_ok = False
                trade_detail = "Zero closed trades must mark trade stats Unavailable."

        record(
            "trade_ledger_parity",
            trades_ok,
            trade_detail if trades_ok else f"Mismatch: {trade_detail}",
        )

        # 7. Hand-calculated Phase 5.4 reference benchmark suite
        fix_ok, fix_msg = _run_internal_reference_fixtures()
        record("independent_reference_fixtures", fix_ok, fix_msg)

        # 8. Walk-forward chronological isolation & OOS compounding parity
        if sv.walk_forward_experiment_id is not None:
            wf_exp = session.get(ResearchExperimentModel, sv.walk_forward_experiment_id)
            wf_wins = list(
                session.execute(
                    select(WalkForwardWindowModel)
                    .where(WalkForwardWindowModel.experiment_id == sv.walk_forward_experiment_id)
                    .order_by(WalkForwardWindowModel.window_index.asc())
                )
                .scalars()
                .all()
            )
            wf_sum_pre = dict(wf_exp.summary_json or {}) if wf_exp is not None else {}
            wf_ds_start_u = self._parse_iso_utc(dataset.start_timestamp)
            wf_ds_end_u = self._parse_iso_utc(dataset.end_timestamp)
            wf_ok = (
                wf_exp is not None
                and wf_exp.experiment_type == "WALK_FORWARD"
                and wf_exp.status == "COMPLETED"
                and wf_exp.strategy_id == sv.strategy_id
                and wf_exp.dataset_id == sv.dataset_id
                and wf_exp.dataset_checksum_sha256 == sv.dataset_checksum_sha256
                and bool(wf_wins)
                and wf_sum_pre.get("windows_count") == len(wf_wins)
                and not bool(wf_sum_pre.get("selection_used_oos", True))
            )
            wf_detail = f"Verified {len(wf_wins)} chronological walk-forward OOS windows."
            if wf_ok and wf_exp is not None:
                overlap_dedup = bool(wf_sum_pre.get("overlap_double_counting_prevented"))
                raw_periods = wf_sum_pre.get("included_oos_periods")
                prev_oos_end: datetime | None = None
                comp_eq = 1.0
                oos_sharpes: list[float] = []
                for w in wf_wins:
                    w_tr_s = self._parse_iso_utc(w.train_start)
                    w_tr_e = self._parse_iso_utc(w.train_end)
                    w_va_s = self._parse_iso_utc(w.val_start)
                    w_va_e = self._parse_iso_utc(w.val_end)
                    w_oo_s = self._parse_iso_utc(w.oos_start)
                    w_oo_e = self._parse_iso_utc(w.oos_end)
                    if (
                        w_tr_s is None
                        or w_tr_e is None
                        or w_va_s is None
                        or w_va_e is None
                        or w_oo_s is None
                        or w_oo_e is None
                        or not (w_tr_s <= w_tr_e < w_va_s <= w_va_e < w_oo_s <= w_oo_e)
                    ):
                        wf_ok = False
                        wf_detail = f"Window {w.window_index} leaked across train/val/oos boundary."
                        break
                    if wf_ds_start_u is not None and w_tr_s < wf_ds_start_u:
                        wf_ok = False
                        wf_detail = f"Window {w.window_index} precedes dataset start timestamp."
                        break
                    if wf_ds_end_u is not None and w_oo_e > wf_ds_end_u:
                        wf_ok = False
                        wf_detail = f"Window {w.window_index} exceeds dataset end timestamp."
                        break
                    if (
                        w.oos_initial_equity is not None
                        and w.oos_final_equity is not None
                        and w.oos_net_return_pct is not None
                        and w.oos_initial_equity > ZERO
                    ):
                        exp_w_ret = float(
                            ((w.oos_final_equity - w.oos_initial_equity) / w.oos_initial_equity)
                            * Decimal("100")
                        )
                        if abs(exp_w_ret - float(w.oos_net_return_pct)) > 0.02:
                            wf_ok = False
                            wf_detail = (
                                f"Window {w.window_index} OOS return disagrees with equity delta."
                            )
                            break
                    if prev_oos_end is not None and w_oo_s <= prev_oos_end:
                        if not (overlap_dedup and isinstance(raw_periods, list)):
                            wf_ok = False
                            wf_detail = f"Window {w.window_index} overlaps prior OOS window."
                            break
                    prev_oos_end = w_oo_e
                    if not (overlap_dedup and isinstance(raw_periods, list)):
                        if w.oos_net_return_pct is not None:
                            comp_eq *= 1.0 + (float(w.oos_net_return_pct) / 100.0)
                        sh_w = _opt_float((w.oos_metrics_json or {}).get("sharpe_ratio"))
                        if sh_w is not None:
                            oos_sharpes.append(sh_w)
                if wf_ok and overlap_dedup and isinstance(raw_periods, list):
                    prev_seg_end: datetime | None = None
                    for seg in raw_periods:
                        if not isinstance(seg, dict):
                            wf_ok = False
                            wf_detail = "Malformed included_oos_periods entry."
                            break
                        s_dt = self._parse_iso_utc(seg.get("oos_start"))
                        e_dt = self._parse_iso_utc(seg.get("oos_end"))
                        if s_dt is None or e_dt is None or s_dt > e_dt:
                            wf_ok = False
                            wf_detail = "Invalid timestamps in included_oos_periods."
                            break
                        if prev_seg_end is not None and s_dt <= prev_seg_end:
                            wf_ok = False
                            wf_detail = "Deduplicated included_oos_periods still overlap."
                            break
                        prev_seg_end = e_dt
                        seg_ret = _opt_float(seg.get("segment_return_pct"))
                        if seg_ret is not None:
                            comp_eq *= 1.0 + (seg_ret / 100.0)
                if wf_ok:
                    prod_wf_ret = _opt_float(wf_sum_pre.get("oos_compounded_return_pct"))
                    ref_wf_ret = (comp_eq - 1.0) * 100.0
                    if prod_wf_ret is None or abs(prod_wf_ret - ref_wf_ret) > 0.05:
                        wf_ok = False
                        wf_detail = (
                            f"OOS compounded return mismatch: "
                            f"prod={prod_wf_ret}, ref={ref_wf_ret:.4f}."
                        )
                    prod_mean_sh = _opt_float(wf_sum_pre.get("mean_oos_sharpe"))
                    if oos_sharpes:
                        ref_mean_sh = statistics.fmean(oos_sharpes)
                        if prod_mean_sh is None or abs(prod_mean_sh - ref_mean_sh) > 0.02:
                            wf_ok = False
                            wf_detail = (
                                f"OOS mean Sharpe mismatch: "
                                f"prod={prod_mean_sh}, ref={ref_mean_sh:.4f}."
                            )
            else:
                wf_detail = "Walk-forward missing, incomplete, checksum-mismatched, or leaked OOS."
            record("walk_forward_zero_leakage", wf_ok, wf_detail)

        trade_pnls_f = [float(t.net_pnl) for t in trade_rows]

        # 9. Full independent Monte Carlo reproduction
        if sv.monte_carlo_experiment_id is not None:
            mc_exp = session.get(ResearchExperimentModel, sv.monte_carlo_experiment_id)
            mc_rob = session.execute(
                select(RobustnessResultModel).where(
                    RobustnessResultModel.experiment_id == sv.monte_carlo_experiment_id,
                    RobustnessResultModel.analysis_type == "MONTE_CARLO",
                )
            ).scalar_one_or_none()
            mc_ok, mc_detail = self._verify_monte_carlo(
                mc_exp=mc_exp,
                mc_rob=mc_rob,
                backtest=backtest,
                sv=sv,
                trade_pnls=trade_pnls_f,
                bar_returns=bar_rets,
            )
            record("monte_carlo_verification", mc_ok, mc_detail)

        # 10. Full independent Bootstrap & serial-dependence reproduction
        if sv.bootstrap_experiment_id is not None:
            bs_exp = session.get(ResearchExperimentModel, sv.bootstrap_experiment_id)
            bs_rob = session.execute(
                select(RobustnessResultModel).where(
                    RobustnessResultModel.experiment_id == sv.bootstrap_experiment_id,
                    RobustnessResultModel.analysis_type == "BOOTSTRAP",
                )
            ).scalar_one_or_none()
            bs_ok, bs_detail = self._verify_bootstrap(
                bs_exp=bs_exp,
                bs_rob=bs_rob,
                backtest=backtest,
                sv=sv,
                trade_pnls=trade_pnls_f,
                bar_returns=bar_rets,
            )
            record("bootstrap_verification", bs_ok, bs_detail)

        # 11. Independent DSR & CSCV PBO verification
        if sv.overfitting_experiment_id is not None:
            ov_exp = session.get(ResearchExperimentModel, sv.overfitting_experiment_id)
            ov_rob = session.execute(
                select(RobustnessResultModel).where(
                    RobustnessResultModel.experiment_id == sv.overfitting_experiment_id,
                    RobustnessResultModel.analysis_type == "OVERFITTING",
                )
            ).scalar_one_or_none()
            ov_ok, ov_detail = self._verify_overfitting(
                session=session,
                ov_exp=ov_exp,
                ov_rob=ov_rob,
                backtest=backtest,
                bar_returns=bar_rets,
            )
            record("overfitting_dsr_pbo_verification", ov_ok, ov_detail)

        # 11b. Parameter sensitivity check verification
        if sv.sensitivity_experiment_id is not None:
            sens_exp = session.get(ResearchExperimentModel, sv.sensitivity_experiment_id)
            sens_rob = session.execute(
                select(RobustnessResultModel).where(
                    RobustnessResultModel.experiment_id == sv.sensitivity_experiment_id,
                    RobustnessResultModel.analysis_type == "SENSITIVITY",
                )
            ).scalar_one_or_none()
            sens_sum = dict(sens_exp.summary_json or {}) if sens_exp else {}
            sens_base_ok = (
                sens_exp is not None
                and sens_exp.status == "COMPLETED"
                and sens_exp.experiment_type == "ROBUSTNESS"
                and sens_exp.strategy_id == sv.strategy_id
                and sens_exp.dataset_id == sv.dataset_id
                and sens_exp.dataset_checksum_sha256 == sv.dataset_checksum_sha256
                and sens_rob is not None
                and dict(sens_rob.results_json or {}) == sens_sum
            )
            sens_detail = (
                "Linked parameter sensitivity experiment verified against dataset and points."
            )
            sens_ok = sens_base_ok
            if sens_base_ok:
                raw_pts = sens_sum.get("points")
                if not isinstance(raw_pts, list) or not raw_pts:
                    sens_ok = False
                    sens_detail = "Sensitivity points array is missing or empty."
                else:
                    valid_scores_s: list[float] = []
                    base_scores_s: list[float] = []
                    for pt_s in raw_pts:
                        if not isinstance(pt_s, dict):
                            sens_ok = False
                            sens_detail = "Malformed sensitivity point entry."
                            break
                        if pt_s.get("status") == "COMPLETED":
                            sc_f = self._parse_strict_finite(pt_s.get("score"))
                            if sc_f is not None:
                                valid_scores_s.append(sc_f)
                                if bool(pt_s.get("is_baseline")):
                                    base_scores_s.append(sc_f)
                    if sens_ok:
                        if not valid_scores_s or sens_sum.get("valid_points_count") != len(
                            valid_scores_s
                        ):
                            sens_ok = False
                            sens_detail = (
                                "Sensitivity valid_points_count mismatches "
                                "persisted COMPLETED points."
                            )
                        else:
                            ref_mean_s = statistics.fmean(valid_scores_s)
                            ref_min_s = min(valid_scores_s)
                            ref_max_s = max(valid_scores_s)
                            ref_pos_frac = sum(1 for v in valid_scores_s if v > 0.0) / len(
                                valid_scores_s
                            )
                            ref_fragile = ref_pos_frac < 0.50 or (
                                bool(base_scores_s)
                                and ref_mean_s > 0.0
                                and base_scores_s[0] > (2.0 * ref_mean_s)
                            )
                            p_mean_s = _opt_float(sens_sum.get("neighborhood_mean_score"))
                            p_min_s = _opt_float(sens_sum.get("neighborhood_min_score"))
                            p_max_s = _opt_float(sens_sum.get("neighborhood_max_score"))
                            p_pos_s = _opt_float(sens_sum.get("positive_fraction"))
                            if (
                                p_mean_s is None
                                or p_min_s is None
                                or p_max_s is None
                                or p_pos_s is None
                                or abs(p_mean_s - ref_mean_s) > 0.01
                                or abs(p_min_s - ref_min_s) > 0.01
                                or abs(p_max_s - ref_max_s) > 0.01
                                or abs(p_pos_s - ref_pos_frac) > 0.01
                                or bool(sens_sum.get("fragile")) != ref_fragile
                            ):
                                sens_ok = False
                                sens_detail = (
                                    "Sensitivity summary statistics or fragile flag disagree "
                                    "with independent recomputation from points."
                                )
            else:
                sens_detail = (
                    "Linked sensitivity experiment missing, incomplete, or checksum-mismatched."
                )
            record("sensitivity_verification", sens_ok, sens_detail)

        # 12. Portfolio Research independent covariance, correlation, PSD, FX, & vol verification
        if eff_port_id is not None:
            pr_exp = session.get(ResearchExperimentModel, eff_port_id)
            pr_run = session.execute(
                select(PortfolioResearchRunModel).where(
                    PortfolioResearchRunModel.experiment_id == eff_port_id
                )
            ).scalar_one_or_none()
            pr_ok, pr_detail = self._verify_portfolio(
                session=session,
                pr_exp=pr_exp,
                pr_run=pr_run,
                sv=sv,
            )
            record("portfolio_math_verification", pr_ok, pr_detail)

        val_run.total_check_count = len(checks)
        val_run.failed_check_count = len(failures)
        val_run.validation_status = "PASSED" if not failures else "FAILED"
        val_run.failure_reason = "; ".join(failures)[:500] if failures else None
        val_run.results_summary_json = {
            "checks": checks,
            "execution_context": exec_context,
            "reference_validation_version": REFERENCE_VALIDATION_VERSION,
            "test_suite_id": TEST_SUITE_ID,
            "tolerance_profile_id": APPROVED_TOLERANCE_PROFILE_ID,
            "dependency_fingerprints": dep_fingerprints,
            "validated_at": now_utc.isoformat(),
        }
        self._audit.record(
            session,
            request_id=request_id,
            event_type="INDEPENDENT_VALIDATION_COMPLETED",
            entity_type="validation_run",
            entity_id=str(val_run.id),
            actor=MACHINE_VALIDATOR_IDENTITY,
            payload={
                "strategy_version_id": str(sv.id),
                "validation_status": val_run.validation_status,
                "failed_check_count": val_run.failed_check_count,
                "total_check_count": val_run.total_check_count,
                "reference_validation_version": REFERENCE_VALIDATION_VERSION,
                "tolerance_profile_id": APPROVED_TOLERANCE_PROFILE_ID,
                "trigger_authenticated": bool(authenticated_trigger),
                "authenticated_trigger_identity": authenticated_trigger,
                "untrusted_client_actor_claim": untrusted_client_actor_claim,
            },
            occurred_at=now_utc,
        )
        session.flush()
        return val_run

    def _verify_monte_carlo(
        self,
        *,
        mc_exp: ResearchExperimentModel | None,
        mc_rob: RobustnessResultModel | None,
        backtest: BacktestRunModel,
        sv: StrategyVersionModel,
        trade_pnls: list[float],
        bar_returns: list[float],
    ) -> tuple[bool, str]:
        if mc_exp is None or mc_exp.status != "COMPLETED" or mc_rob is None:
            return False, "Linked Monte Carlo experiment missing or incomplete."
        if mc_rob.backtest_run_id != backtest.id:
            return False, "Monte Carlo missing persisted backtest source link (cannot reproduce)."
        if mc_exp.dataset_checksum_sha256 not in {None, sv.dataset_checksum_sha256}:
            return False, "Monte Carlo dataset checksum mismatch."

        cfg = dict(mc_exp.config_json or {})
        assump = dict(mc_rob.assumptions_json or {})
        mode = str(cfg.get("resample_mode", "")).strip().upper()
        if mode not in {"TRADES", "RETURNS", "BOTH"}:
            return False, f"Unsupported Monte Carlo resample_mode '{mode}'."

        sims_raw = assump.get("simulations")
        seed_raw = assump.get("random_seed")
        blk_raw = assump.get("block_size")
        ruin_thr = _opt_float(assump.get("ruin_drawdown_threshold_pct"))
        init_cap = _opt_float(assump.get("initial_capital"))
        if (
            not isinstance(sims_raw, int)
            or isinstance(sims_raw, bool)
            or not (50 <= sims_raw <= 10_000)
            or not isinstance(seed_raw, int)
            or isinstance(seed_raw, bool)
            or not isinstance(blk_raw, int)
            or isinstance(blk_raw, bool)
            or not (1 <= blk_raw <= 60)
            or ruin_thr is None
            or not (0.0 < ruin_thr < 100.0)
            or init_cap is None
            or init_cap <= 0.0
        ):
            return False, "Monte Carlo assumptions invalid or missing required seed/parameters."

        method_txt = str(assump.get("resampling_method", ""))
        expected_meth_sub = "IID" if blk_raw == 1 else "Circular moving-block"
        if expected_meth_sub not in method_txt:
            return False, f"Inconsistent resampling_method '{method_txt}' for block_size={blk_raw}."

        res_mc = dict(mc_rob.results_json or {})
        ruin_floor = init_cap * (1.0 - ruin_thr / 100.0)
        rng = np.random.default_rng(seed_raw)
        tol = 0.02

        trade_blk = res_mc.get("trade_simulation")
        if mode in {"TRADES", "BOTH"}:
            if not isinstance(trade_blk, dict):
                return False, "Missing Monte Carlo trade_simulation."
            if len(trade_pnls) < 10:
                if trade_blk.get("status") != "Unavailable" or trade_blk.get("sample_size") != len(
                    trade_pnls
                ):
                    return False, "Expected Unavailable trade Monte Carlo for < 10 trades."
            else:
                if blk_raw > len(trade_pnls):
                    return False, f"block_size {blk_raw} > trade sample length {len(trade_pnls)}."
                if trade_blk.get("status") != "COMPUTED" or trade_blk.get("sample_size") != len(
                    trade_pnls
                ):
                    return False, "Trade Monte Carlo status/sample_size mismatch."
                arr_t = np.asarray(trade_pnls, dtype=np.float64)
                ret_chunks: list[np.ndarray] = []
                dd_chunks: list[np.ndarray] = []
                ruin_cnt = 0
                for start_i in range(0, sims_raw, 500):
                    draws = min(500, sims_raw - start_i)
                    samp = _indep_resample_matrix(
                        arr_t, num_draws=draws, block_size=blk_raw, rng=rng
                    )
                    paths = init_cap + np.cumsum(samp, axis=1)
                    rc, dc, rp = _indep_path_stats(paths, init_cap, ruin_floor)
                    ret_chunks.append(rc)
                    dd_chunks.append(dc)
                    ruin_cnt += int(round(rp * draws))
                ref_ret = _indep_quantiles(np.concatenate(ret_chunks))
                ref_dd = _indep_quantiles(np.concatenate(dd_chunks))
                ref_ruin = float(ruin_cnt) / float(sims_raw)
                ref_pos = float(np.mean(np.concatenate(ret_chunks) > 0.0))

                p_ret = trade_blk.get("return_pct_distribution")
                p_dd = trade_blk.get("max_drawdown_pct_distribution")
                if not isinstance(p_ret, dict) or not isinstance(p_dd, dict):
                    return False, "Missing Monte Carlo trade quantile distributions."
                for qk, rv in ref_ret.items():
                    pv = _opt_float(p_ret.get(qk))
                    if pv is None or abs(pv - rv) > tol:
                        return False, f"Trade MC return {qk} mismatch: prod={pv}, ref={rv:.6f}."
                for qk, rv in ref_dd.items():
                    pv = _opt_float(p_dd.get(qk))
                    if pv is None or abs(pv - rv) > tol:
                        return False, f"Trade MC drawdown {qk} mismatch: prod={pv}, ref={rv:.6f}."
                p_ruin = _opt_float(trade_blk.get("risk_of_ruin_probability"))
                p_pos = _opt_float(trade_blk.get("probability_positive_return"))
                if (
                    p_ruin is None
                    or abs(p_ruin - ref_ruin) > tol
                    or p_pos is None
                    or abs(p_pos - ref_pos) > tol
                ):
                    return False, "Trade MC probability mismatch against independent seed replay."
        elif isinstance(trade_blk, dict) and trade_blk.get("status") != "NOT_REQUESTED":
            return False, "Unexpected trade_simulation block when mode='RETURNS'."

        ret_blk = res_mc.get("return_simulation")
        if mode in {"RETURNS", "BOTH"}:
            if not isinstance(ret_blk, dict):
                return False, "Missing Monte Carlo return_simulation."
            if len(bar_returns) < 20:
                if ret_blk.get("status") != "Unavailable" or ret_blk.get("sample_size") != len(
                    bar_returns
                ):
                    return False, "Expected Unavailable return Monte Carlo for < 20 returns."
            else:
                if blk_raw > len(bar_returns):
                    return False, f"block_size {blk_raw} > return length {len(bar_returns)}."
                if ret_blk.get("status") != "COMPUTED" or ret_blk.get("sample_size") != len(
                    bar_returns
                ):
                    return False, "Return Monte Carlo status/sample_size mismatch."
                arr_r = np.asarray(bar_returns, dtype=np.float64)
                ret_chunks_r: list[np.ndarray] = []
                dd_chunks_r: list[np.ndarray] = []
                ruin_cnt_r = 0
                for start_i in range(0, sims_raw, 500):
                    draws = min(500, sims_raw - start_i)
                    samp_r = np.clip(
                        1.0
                        + _indep_resample_matrix(
                            arr_r, num_draws=draws, block_size=blk_raw, rng=rng
                        ),
                        1e-6,
                        None,
                    )
                    paths_r = init_cap * np.cumprod(samp_r, axis=1)
                    rc, dc, rp = _indep_path_stats(paths_r, init_cap, ruin_floor)
                    ret_chunks_r.append(rc)
                    dd_chunks_r.append(dc)
                    ruin_cnt_r += int(round(rp * draws))
                ref_ret_r = _indep_quantiles(np.concatenate(ret_chunks_r))
                ref_dd_r = _indep_quantiles(np.concatenate(dd_chunks_r))
                ref_ruin_r = float(ruin_cnt_r) / float(sims_raw)
                ref_pos_r = float(np.mean(np.concatenate(ret_chunks_r) > 0.0))

                p_ret_r = ret_blk.get("return_pct_distribution")
                p_dd_r = ret_blk.get("max_drawdown_pct_distribution")
                if not isinstance(p_ret_r, dict) or not isinstance(p_dd_r, dict):
                    return False, "Missing Monte Carlo return quantile distributions."
                for qk, rv in ref_ret_r.items():
                    pv = _opt_float(p_ret_r.get(qk))
                    if pv is None or abs(pv - rv) > tol:
                        return False, f"Return MC {qk} mismatch: prod={pv}, ref={rv:.6f}."
                for qk, rv in ref_dd_r.items():
                    pv = _opt_float(p_dd_r.get(qk))
                    if pv is None or abs(pv - rv) > tol:
                        return False, f"Return MC DD {qk} mismatch: prod={pv}, ref={rv:.6f}."
                p_ruin_r = _opt_float(ret_blk.get("risk_of_ruin_probability"))
                p_pos_r = _opt_float(ret_blk.get("probability_positive_return"))
                if (
                    p_ruin_r is None
                    or abs(p_ruin_r - ref_ruin_r) > tol
                    or p_pos_r is None
                    or abs(p_pos_r - ref_pos_r) > tol
                ):
                    return False, "Return MC probability mismatch against independent seed replay."
        elif isinstance(ret_blk, dict) and ret_blk.get("status") != "NOT_REQUESTED":
            return False, "Unexpected return_simulation block when mode='TRADES'."

        exp_suff = (
            (mode == "TRADES" and len(trade_pnls) >= 10)
            or (mode == "RETURNS" and len(bar_returns) >= 20)
            or (mode == "BOTH" and (len(trade_pnls) >= 10 or len(bar_returns) >= 20))
        )
        if mc_rob.sufficient_sample != exp_suff:
            return (
                False,
                f"Monte Carlo sufficient_sample mismatch (got {mc_rob.sufficient_sample}).",
            )

        return (
            True,
            f"Independently reproduced Monte Carlo (seed={seed_raw}, sims={sims_raw}, "
            f"block_size={blk_raw}, mode={mode}).",
        )

    def _verify_bootstrap(
        self,
        *,
        bs_exp: ResearchExperimentModel | None,
        bs_rob: RobustnessResultModel | None,
        backtest: BacktestRunModel,
        sv: StrategyVersionModel,
        trade_pnls: list[float],
        bar_returns: list[float],
    ) -> tuple[bool, str]:
        if bs_exp is None or bs_exp.status != "COMPLETED" or bs_rob is None:
            return False, "Linked Bootstrap experiment missing or incomplete."
        if bs_rob.backtest_run_id != backtest.id:
            return False, "Bootstrap missing persisted backtest source link (cannot reproduce)."
        if bs_exp.dataset_checksum_sha256 not in {None, sv.dataset_checksum_sha256}:
            return False, "Bootstrap dataset checksum mismatch."

        assump = dict(bs_rob.assumptions_json or {})
        res_raw = assump.get("resamples")
        seed_raw = assump.get("random_seed")
        blk_raw = assump.get("block_size")
        conf = _opt_float(assump.get("confidence_level"))
        if (
            not isinstance(res_raw, int)
            or isinstance(res_raw, bool)
            or not (100 <= res_raw <= 10_000)
            or not isinstance(seed_raw, int)
            or isinstance(seed_raw, bool)
            or not isinstance(blk_raw, int)
            or isinstance(blk_raw, bool)
            or not (1 <= blk_raw <= 60)
            or conf is None
            or not (0.50 < conf < 1.00)
        ):
            return False, "Bootstrap assumptions invalid or missing required seed/parameters."

        method_txt = str(assump.get("resampling_method", ""))
        expected_meth_sub = "IID" if blk_raw == 1 else "Circular moving-block"
        if expected_meth_sub not in method_txt:
            return False, f"Inconsistent bootstrap method '{method_txt}' for block_size={blk_raw}."

        raw_cis = (bs_rob.results_json or {}).get("confidence_intervals")
        cis = dict(raw_cis) if isinstance(raw_cis, dict) else {}
        if not cis:
            return False, "Bootstrap confidence_intervals missing."

        lo_q = ((1.0 - conf) / 2.0) * 100.0
        hi_q = (1.0 - (1.0 - conf) / 2.0) * 100.0
        rng = np.random.default_rng(seed_raw)
        tol = 0.02
        warnings_list = [str(w) for w in (bs_exp.warnings_json or [])]

        # Trade bootstrap verification
        m_pnl = cis.get("mean_trade_pnl")
        w_rate = cis.get("win_rate_pct")
        if not isinstance(m_pnl, dict) or not isinstance(w_rate, dict):
            return False, "Missing trade bootstrap CI entries."
        if len(trade_pnls) < 15:
            if m_pnl.get("status") != "Unavailable" or w_rate.get("status") != "Unavailable":
                return False, "Expected Unavailable trade bootstrap CIs for < 15 trades."
        else:
            if blk_raw > len(trade_pnls):
                return False, f"Bootstrap block_size {blk_raw} > trade length {len(trade_pnls)}."
            if m_pnl.get("status") != "COMPUTED" or m_pnl.get("sample_size") != len(trade_pnls):
                return False, "Trade bootstrap status or sample_size mismatch."
            arr_t = np.asarray(trade_pnls, dtype=np.float64)
            acf1_t = _indep_lag1_autocorr(trade_pnls)
            if blk_raw == 1 and acf1_t is not None and abs(acf1_t) > (2.0 / math.sqrt(len(arr_t))):
                if not any("autocorrelation" in w.lower() for w in warnings_list):
                    return (
                        False,
                        "Missing serial-dependence warning for autocorrelated IID trade bootstrap.",
                    )
            m_chunks: list[np.ndarray] = []
            w_chunks: list[np.ndarray] = []
            for start_i in range(0, res_raw, 500):
                draws = min(500, res_raw - start_i)
                samp = _indep_resample_matrix(arr_t, num_draws=draws, block_size=blk_raw, rng=rng)
                m_chunks.append(np.mean(samp, axis=1))
                w_chunks.append(np.mean(samp > 0.0, axis=1) * 100.0)
            m_arr = np.concatenate(m_chunks)
            w_arr = np.concatenate(w_chunks)
            for blk_d, ref_pt, ref_lo, ref_hi, lbl in (
                (
                    m_pnl,
                    float(np.mean(arr_t)),
                    float(np.percentile(m_arr, lo_q)),
                    float(np.percentile(m_arr, hi_q)),
                    "mean_trade_pnl",
                ),
                (
                    w_rate,
                    float(np.mean(arr_t > 0.0) * 100.0),
                    float(np.percentile(w_arr, lo_q)),
                    float(np.percentile(w_arr, hi_q)),
                    "win_rate_pct",
                ),
            ):
                p_pt = _opt_float(blk_d.get("point_estimate"))
                p_lo = _opt_float(blk_d.get("ci_low"))
                p_hi = _opt_float(blk_d.get("ci_high"))
                if (
                    p_pt is None
                    or p_lo is None
                    or p_hi is None
                    or abs(p_pt - ref_pt) > tol
                    or abs(p_lo - ref_lo) > tol
                    or abs(p_hi - ref_hi) > tol
                ):
                    return False, f"Bootstrap '{lbl}' CI mismatch against seed replay."

        # Return bootstrap verification
        m_ret = cis.get("mean_bar_return_pct")
        sh_ci = cis.get("annualized_sharpe")
        if not isinstance(m_ret, dict) or not isinstance(sh_ci, dict):
            return False, "Missing return bootstrap CI entries."
        if len(bar_returns) < 20:
            if m_ret.get("status") != "Unavailable" or sh_ci.get("status") != "Unavailable":
                return False, "Expected Unavailable return bootstrap CIs for < 20 returns."
        else:
            if blk_raw > len(bar_returns):
                return False, f"Bootstrap block_size {blk_raw} > return length {len(bar_returns)}."
            if m_ret.get("status") != "COMPUTED" or m_ret.get("sample_size") != len(bar_returns):
                return False, "Return bootstrap status or sample_size mismatch."
            arr_r = np.asarray(bar_returns, dtype=np.float64)
            acf1_r = _indep_lag1_autocorr(bar_returns)
            if blk_raw == 1 and acf1_r is not None and abs(acf1_r) > (2.0 / math.sqrt(len(arr_r))):
                if not any("autocorrelation" in w.lower() for w in warnings_list):
                    return (
                        False,
                        "Missing serial-dependence warning for autocorrelated return bootstrap.",
                    )
            mr_chunks: list[np.ndarray] = []
            sd_chunks: list[np.ndarray] = []
            for start_i in range(0, res_raw, 500):
                draws = min(500, res_raw - start_i)
                samp_r = _indep_resample_matrix(arr_r, num_draws=draws, block_size=blk_raw, rng=rng)
                mr_chunks.append(np.mean(samp_r, axis=1))
                sd_chunks.append(np.std(samp_r, axis=1, ddof=1))
            means_r = np.concatenate(mr_chunks)
            stds_r = np.concatenate(sd_chunks)
            p_pt_r = _opt_float(m_ret.get("point_estimate"))
            p_lo_r = _opt_float(m_ret.get("ci_low"))
            p_hi_r = _opt_float(m_ret.get("ci_high"))
            if (
                p_pt_r is None
                or p_lo_r is None
                or p_hi_r is None
                or abs(p_pt_r - float(np.mean(arr_r) * 100.0)) > tol
                or abs(p_lo_r - float(np.percentile(means_r * 100.0, lo_q))) > tol
                or abs(p_hi_r - float(np.percentile(means_r * 100.0, hi_q))) > tol
            ):
                return False, "Bootstrap 'mean_bar_return_pct' CI mismatch against seed replay."

            pt_std = float(np.std(arr_r, ddof=1))
            if not bool(np.all(stds_r > 1e-12)) or pt_std <= 1e-12:
                if sh_ci.get("status") != "Unavailable":
                    return False, "Zero-variance bootstrap Sharpe must be Unavailable."
            else:
                ppy = (
                    _indep_periods_per_year(backtest.timeframe, backtest.session_minutes_per_day)
                    or 252.0
                )
                rf_period = ((1.0 + float(backtest.risk_free_rate)) ** (1.0 / ppy)) - 1.0
                ann_sh = ((means_r - rf_period) / stds_r) * math.sqrt(ppy)
                pt_sh = ((float(np.mean(arr_r)) - rf_period) / pt_std) * math.sqrt(ppy)
                p_pt_s = _opt_float(sh_ci.get("point_estimate"))
                p_lo_s = _opt_float(sh_ci.get("ci_low"))
                p_hi_s = _opt_float(sh_ci.get("ci_high"))
                if (
                    sh_ci.get("status") != "COMPUTED"
                    or p_pt_s is None
                    or p_lo_s is None
                    or p_hi_s is None
                    or abs(p_pt_s - pt_sh) > tol
                    or abs(p_lo_s - float(np.percentile(ann_sh, lo_q))) > tol
                    or abs(p_hi_s - float(np.percentile(ann_sh, hi_q))) > tol
                ):
                    return False, "Bootstrap 'annualized_sharpe' CI mismatch against seed replay."

        exp_suff = len(trade_pnls) >= 15 or len(bar_returns) >= 20
        if bs_rob.sufficient_sample != exp_suff:
            return False, "Bootstrap sufficient_sample flag inconsistent."

        return (
            True,
            f"Independently reproduced Bootstrap CIs (seed={seed_raw}, resamples={res_raw}, "
            f"block_size={blk_raw}).",
        )

    def _verify_overfitting(
        self,
        *,
        session: Session,
        ov_exp: ResearchExperimentModel | None,
        ov_rob: RobustnessResultModel | None,
        backtest: BacktestRunModel,
        bar_returns: list[float],
    ) -> tuple[bool, str]:
        if (
            ov_exp is None
            or ov_exp.status != "COMPLETED"
            or ov_exp.experiment_type != "ROBUSTNESS"
            or ov_rob is None
        ):
            return False, "Linked Overfitting experiment missing or incomplete."
        if (
            ov_exp.dataset_checksum_sha256 is not None
            and ov_exp.dataset_checksum_sha256 != backtest.dataset_checksum_sha256
        ):
            return False, "Overfitting experiment dataset checksum mismatches backtest."

        res_ov = dict(ov_rob.results_json or {})
        assump = dict(ov_rob.assumptions_json or {})
        cfg = dict(ov_exp.config_json or {})
        raw_dsr = res_ov.get("deflated_sharpe_analysis")
        raw_pbo = res_ov.get("pbo_analysis")
        dsr_d = dict(raw_dsr) if isinstance(raw_dsr, dict) else {}
        pbo_d = dict(raw_pbo) if isinstance(raw_pbo, dict) else {}

        # Load persisted optimization trials if source experiment was OPTIMIZATION
        trial_sharpes_ann: list[float] = []
        src_id_str = cfg.get("source_experiment_id")
        if src_id_str:
            src_exp = session.get(ResearchExperimentModel, uuid.UUID(str(src_id_str)))
            if src_exp is None or src_exp.status != "COMPLETED":
                return False, "Overfitting source research experiment missing or incomplete."
            if (
                src_exp.dataset_checksum_sha256 is not None
                and src_exp.dataset_checksum_sha256 != backtest.dataset_checksum_sha256
            ):
                return False, "Overfitting source experiment dataset checksum mismatches backtest."
            if src_exp.experiment_type == "OPTIMIZATION":
                opt_trials = list(
                    session.execute(
                        select(OptimizationTrialModel).where(
                            OptimizationTrialModel.experiment_id == src_exp.id
                        )
                    )
                    .scalars()
                    .all()
                )
                for tr in opt_trials:
                    if tr.val_metrics_json:
                        sr_val = _opt_float(tr.val_metrics_json.get("sharpe_ratio"))
                        if sr_val is not None:
                            trial_sharpes_ann.append(sr_val)

        # Verify IS vs OOS decay & warning flag consistency if both returns present
        is_ret_p = _opt_float(res_ov.get("in_sample_return_pct"))
        oos_ret_p = _opt_float(res_ov.get("out_of_sample_return_pct"))
        if is_ret_p is not None and oos_ret_p is not None and is_ret_p > 0.0:
            ref_decay = ((is_ret_p - oos_ret_p) / abs(is_ret_p)) * 100.0
            prod_decay = _opt_float(res_ov.get("is_vs_oos_decay_pct"))
            if prod_decay is None or abs(prod_decay - ref_decay) > 0.05:
                return (
                    False,
                    f"IS->OOS decay mismatch (prod={prod_decay}, ref={ref_decay:.4f}).",
                )
            if (ref_decay > 50.0 or oos_ret_p < 0.0) and not bool(
                res_ov.get("overfitting_warning_triggered")
            ):
                return False, "Severe IS->OOS decay must trigger overfitting_warning_triggered."

        # 1. Independently recompute DSR
        eff_trials = int(str(res_ov.get("effective_trials_tested", 0) or 0))
        ppy_raw_dsr = assump.get("periods_per_year")
        ppy_dsr = (
            _opt_float(ppy_raw_dsr)
            if ppy_raw_dsr is not None
            else _indep_periods_per_year(backtest.timeframe, backtest.session_minutes_per_day)
        )
        rf_ann_dsr = _opt_float(assump.get("risk_free_rate"))
        if rf_ann_dsr is None:
            rf_ann_dsr = float(backtest.risk_free_rate)
        n_obs = len(bar_returns)
        if ppy_dsr is None or ov_rob.backtest_run_id != backtest.id or n_obs < 20 or eff_trials < 2:
            if dsr_d.get("status") != "Unavailable" or not str(dsr_d.get("reason", "")).strip():
                return (
                    False,
                    "DSR must be Unavailable with explicit reason when inputs insufficient.",
                )
        else:
            arr_r = np.asarray(bar_returns, dtype=np.float64)
            sd_r = float(np.std(arr_r, ddof=1))
            if sd_r <= 1e-12:
                if dsr_d.get("status") != "Unavailable":
                    return False, "Zero-variance DSR must be Unavailable."
            else:
                rf_period_dsr = ((1.0 + rf_ann_dsr) ** (1.0 / ppy_dsr)) - 1.0
                sr_non_ann = (float(np.mean(arr_r)) - rf_period_dsr) / sd_r
                sr_ann = sr_non_ann * math.sqrt(ppy_dsr)
                skew = float(stats.skew(arr_r, bias=False)) if n_obs > 3 else 0.0
                kurt = (
                    (float(stats.kurtosis(arr_r, fisher=True, bias=False)) + 3.0)
                    if n_obs > 4
                    else 3.0
                )
                var_th = max(1e-6, 1.0 / max(1, n_obs - 1))
                if len(trial_sharpes_ann) >= 2:
                    non_ann_trials = [s / math.sqrt(ppy_dsr) for s in trial_sharpes_ann]
                    var_null = max(var_th, float(np.var(np.asarray(non_ann_trials), ddof=1)))
                else:
                    var_null = var_th
                gamma = 0.5772156649015329
                z1 = float(stats.norm.ppf(1.0 - (1.0 / eff_trials)))
                z2 = float(stats.norm.ppf(1.0 - (1.0 / (eff_trials * math.e))))
                exp_max_sr = math.sqrt(var_null) * ((1.0 - gamma) * z1 + gamma * z2)
                denom = 1.0 - (skew * sr_non_ann) + (((kurt - 1.0) / 4.0) * (sr_non_ann**2))
                if not math.isfinite(denom) or denom <= 1e-12:
                    if dsr_d.get("status") != "Unavailable":
                        return False, "Non-positive DSR denominator must yield Unavailable."
                else:
                    z_dsr = ((sr_non_ann - exp_max_sr) * math.sqrt(max(1, n_obs - 1))) / math.sqrt(
                        denom
                    )
                    ref_dsr = _norm_cdf_erf(z_dsr)
                    p_dsr = _opt_float(dsr_d.get("deflated_sharpe_ratio"))
                    p_sr = _opt_float(dsr_d.get("observed_sharpe_annualized"))
                    p_emax = _opt_float(dsr_d.get("expected_max_null_sharpe"))
                    if (
                        dsr_d.get("status") != "COMPUTED"
                        or p_dsr is None
                        or p_sr is None
                        or p_emax is None
                        or abs(p_dsr - ref_dsr) > 0.01
                        or abs(p_sr - sr_ann) > 0.01
                        or abs(p_emax - exp_max_sr) > 0.01
                    ):
                        return (
                            False,
                            f"DSR recomputation mismatch (prod={p_dsr}, ref={ref_dsr:.4f}).",
                        )

        # 2. Independently recompute CSCV PBO if source matrix exists
        raw_mat = assump.get("cscv_source_matrix")
        mat_sha = assump.get("cscv_source_matrix_sha256")
        if raw_mat is None:
            if pbo_d.get("status") == "COMPUTED":
                return (
                    False,
                    "CSCV PBO claims COMPUTED without reproducible source trial return matrix.",
                )
            if pbo_d.get("status") != "Unavailable" or not str(pbo_d.get("reason", "")).strip():
                return False, "Unsupported or unexplained PBO status without source matrix."
        else:
            if not isinstance(raw_mat, list) or not isinstance(mat_sha, str):
                return False, "Malformed persisted CSCV source matrix metadata."
            expected_sha = hashlib.sha256(
                json.dumps(raw_mat, separators=(",", ":")).encode("utf-8")
            ).hexdigest()
            if expected_sha != mat_sha:
                return False, "CSCV source trial return matrix SHA-256 mismatch."
            pbo_mat = np.asarray(raw_mat, dtype=np.float64)
            raw_parts = assump.get("cscv_partitions")
            parts_arg = int(str(raw_parts)) if raw_parts is not None else None
            raw_std_tol = assump.get("cscv_std_tolerance")
            std_tol = _opt_float(raw_std_tol) if raw_std_tol is not None else 1e-12
            if std_tol is None or std_tol <= 0.0:
                return False, "Invalid negative or non-positive cscv_std_tolerance."
            ref_pbo_res = _recompute_cscv_pbo_independent(
                pbo_mat, num_partitions=parts_arg, std_tol=std_tol
            )
            if ref_pbo_res["status"] == "Unavailable":
                if pbo_d.get("status") != "Unavailable":
                    return (
                        False,
                        "Independent CSCV PBO is Unavailable, persisted claimed COMPUTED.",
                    )
            else:
                p_pbo = _opt_float(pbo_d.get("pbo"))
                r_pbo = float(str(ref_pbo_res["pbo"]))
                if (
                    pbo_d.get("status") != "COMPUTED"
                    or p_pbo is None
                    or abs(p_pbo - r_pbo) > 0.01
                    or pbo_d.get("partitions_s") != ref_pbo_res["partitions_s"]
                    or pbo_d.get("cscv_combinations") != ref_pbo_res["cscv_combinations"]
                    or pbo_d.get("excluded_trials_count") != ref_pbo_res["excluded_trials_count"]
                ):
                    return (
                        False,
                        f"CSCV PBO mismatch (prod={p_pbo}, ref={r_pbo:.4f}).",
                    )

        return True, "DSR and CSCV PBO independently recomputed and verified."

    @staticmethod
    def _parse_strict_finite(val: object) -> float | None:
        if val is None or isinstance(val, (bool, list, dict)):
            return None
        s = str(val).strip()
        if not s or s in {"Unavailable", "None", "nan", "NaN", "inf", "-inf", "Infinity"}:
            return None
        try:
            f = float(s)
        except Exception:
            return None
        return f if math.isfinite(f) else None

    @staticmethod
    def _parse_iso_utc(val: object) -> datetime | None:
        if isinstance(val, datetime):
            return (val if val.tzinfo else val.replace(tzinfo=UTC)).astimezone(UTC)
        if not isinstance(val, str) or not val.strip():
            return None
        try:
            dt = datetime.fromisoformat(val.strip().replace("Z", "+00:00"))
        except Exception:
            return None
        return (dt if dt.tzinfo else dt.replace(tzinfo=UTC)).astimezone(UTC)

    @staticmethod
    def _parse_strict_uuid(val: object) -> uuid.UUID | None:
        if not isinstance(val, str) or not val.strip():
            return None
        try:
            return uuid.UUID(val.strip())
        except Exception:
            return None

    def _verify_portfolio(
        self,
        *,
        session: Session,
        pr_exp: ResearchExperimentModel | None,
        pr_run: PortfolioResearchRunModel | None,
        sv: StrategyVersionModel,
    ) -> tuple[bool, str]:
        if (
            pr_exp is None
            or pr_exp.status != "COMPLETED"
            or pr_exp.experiment_type != "PORTFOLIO_RESEARCH"
            or pr_run is None
        ):
            return False, "Linked PortfolioResearchRun missing or incomplete."

        est_start_u = self._parse_iso_utc(pr_run.estimation_start)
        est_end_u = self._parse_iso_utc(pr_run.estimation_end)
        oos_start_u = self._parse_iso_utc(pr_run.oos_start)
        oos_end_u = self._parse_iso_utc(pr_run.oos_end)
        if (
            est_start_u is None
            or est_end_u is None
            or oos_start_u is None
            or oos_end_u is None
            or not (est_start_u <= est_end_u < oos_start_u <= oos_end_u)
        ):
            return False, "Portfolio estimation/OOS split overlaps or has invalid timestamps."

        if not isinstance(pr_run.constraints_json, dict):
            return False, "Portfolio constraints_json missing or malformed."
        cons = dict(pr_run.constraints_json)
        if cons.get("long_only") is not True:
            return False, "Portfolio long_only invariant violated."
        if cons.get("missing_observation_policy") != "INNER_JOIN_EXCLUDE_NEVER_ZERO_FILL":
            return False, "Portfolio missing observation policy invalid."

        if (
            not isinstance(pr_run.weights_json, dict)
            or not isinstance(pr_run.covariance_matrix_json, dict)
            or not isinstance(pr_run.correlation_matrix_json, dict)
            or not isinstance(pr_run.risk_contributions_json, dict)
        ):
            return False, "Portfolio weights, matrices, or risk contributions are malformed."

        weights_d = dict(pr_run.weights_json)
        cov_d = dict(pr_run.covariance_matrix_json)
        corr_d = dict(pr_run.correlation_matrix_json)
        rc_d = dict(pr_run.risk_contributions_json)
        labels = list(weights_d.keys())
        n_sleeves = len(labels)
        if n_sleeves < 2:
            return False, "Portfolio requires >= 2 sleeves."
        label_set = set(labels)
        if (
            set(cov_d.keys()) != label_set
            or set(corr_d.keys()) != label_set
            or set(rc_d.keys()) != label_set
        ):
            return (
                False,
                "Portfolio covariance/correlation/risk_contributions keys mismatch sleeves.",
            )

        w_vals: list[float] = []
        rc_vals: list[float] = []
        for lbl in labels:
            w_num = self._parse_strict_finite(weights_d.get(lbl))
            rc_num = self._parse_strict_finite(rc_d.get(lbl))
            if w_num is None or rc_num is None:
                return False, f"Missing or non-finite weight/risk contribution for '{lbl}'."
            w_vals.append(w_num)
            rc_vals.append(rc_num)

        cov_rows: list[list[float]] = []
        corr_rows: list[list[float]] = []
        for r_key in labels:
            c_row_obj = cov_d.get(r_key)
            r_row_obj = corr_d.get(r_key)
            if not isinstance(c_row_obj, dict) or not isinstance(r_row_obj, dict):
                return False, f"Missing covariance or correlation row for '{r_key}'."
            if set(c_row_obj.keys()) != label_set or set(r_row_obj.keys()) != label_set:
                return False, f"Missing or unexpected matrix cells in row '{r_key}'."
            cov_r: list[float] = []
            corr_r: list[float] = []
            for c_key in labels:
                cv = self._parse_strict_finite(c_row_obj.get(c_key))
                rv = self._parse_strict_finite(r_row_obj.get(c_key))
                if cv is None or rv is None:
                    return (
                        False,
                        f"Missing or non-finite covariance/correlation at ({r_key}, {c_key}).",
                    )
                cov_r.append(cv)
                corr_r.append(rv)
            cov_rows.append(cov_r)
            corr_rows.append(corr_r)

        w_vec = np.asarray(w_vals, dtype=np.float64)
        rc_vec = np.asarray(rc_vals, dtype=np.float64)
        cov_mat = np.asarray(cov_rows, dtype=np.float64)
        corr_mat = np.asarray(corr_rows, dtype=np.float64)
        if (
            w_vec.shape != (n_sleeves,)
            or rc_vec.shape != (n_sleeves,)
            or cov_mat.shape != (n_sleeves, n_sleeves)
            or corr_mat.shape != (n_sleeves, n_sleeves)
            or not bool(np.all(np.isfinite(w_vec)))
            or not bool(np.all(np.isfinite(rc_vec)))
            or not bool(np.all(np.isfinite(cov_mat)))
            or not bool(np.all(np.isfinite(corr_mat)))
        ):
            return False, "Portfolio vectors/matrices failed dimension or finiteness check."

        min_w = self._parse_strict_finite(cons.get("min_weight"))
        max_w = self._parse_strict_finite(cons.get("max_weight"))
        if (
            min_w is None
            or max_w is None
            or min_w < 0.0
            or max_w <= 0.0
            or max_w > 1.0
            or min_w > max_w
        ):
            return False, "Portfolio min_weight/max_weight constraints invalid or missing."
        if (
            abs(float(np.sum(w_vec)) - 1.0) > 0.0002
            or bool(np.any(w_vec < min_w - 0.0001))
            or bool(np.any(w_vec > max_w + 0.0001))
        ):
            return False, "Portfolio weights violate [min_weight, max_weight] or sum != 1.0."

        sym_cov = 0.5 * (cov_mat + cov_mat.T)
        if not bool(np.allclose(cov_mat, cov_mat.T, atol=1e-6)):
            return False, "Portfolio covariance matrix is not symmetric."
        if float(np.min(np.linalg.eigvalsh(sym_cov))) < -1e-7:
            return False, "Portfolio covariance matrix is not PSD."
        if not bool(np.allclose(np.diag(corr_mat), 1.0, atol=1e-4)):
            return False, "Portfolio correlation diagonal != 1.0."
        if (
            not bool(np.allclose(corr_mat, corr_mat.T, atol=1e-6))
            or float(np.min(corr_mat)) < -1.0001
            or float(np.max(corr_mat)) > 1.0001
        ):
            return False, "Portfolio correlation matrix violates symmetry or [-1, 1] bounds."
        if abs(float(np.sum(rc_vec)) - 100.0) > 0.05:
            return False, "Portfolio risk contributions do not sum to 100%."

        # Require persisted backtest_run_ids for every sleeve (no bypass)
        if not isinstance(pr_exp.config_json, dict):
            return False, "Portfolio config_json missing or malformed."
        cfg = dict(pr_exp.config_json)
        cfg_sleeves = cfg.get("sleeves")
        if cfg_sleeves is not None and (not isinstance(cfg_sleeves, list) or cfg_sleeves != labels):
            return False, "Portfolio config_json sleeves do not match persisted weights labels."

        raw_bt_ids = cfg.get("backtest_run_ids")
        if not isinstance(raw_bt_ids, list) or len(raw_bt_ids) != n_sleeves:
            return (
                False,
                "Portfolio config_json must contain backtest_run_ids matching every sleeve.",
            )
        bt_ids: list[uuid.UUID] = []
        for rid in raw_bt_ids:
            parsed_id = self._parse_strict_uuid(rid)
            if parsed_id is None:
                return False, f"Portfolio contains invalid sleeve backtest_run_id '{rid}'."
            bt_ids.append(parsed_id)
        if len(set(bt_ids)) != len(bt_ids):
            return False, "Portfolio contains duplicate sleeve backtest_run_ids."

        base_ccy = str(cons.get("currency", "")).strip().upper()
        common_tf = str(cons.get("timeframe", "")).strip()
        expected_cal = str(cons.get("calendar_code", "")).strip().upper()
        expected_tz = str(cons.get("timezone", "")).strip()
        est_ratio = self._parse_strict_finite(cons.get("estimation_ratio"))
        if not base_ccy or not common_tf or not expected_cal:
            return False, "Portfolio missing currency, timeframe, or calendar_code metadata."
        if est_ratio is None or not (0.20 < est_ratio < 0.90):
            return False, "Portfolio estimation_ratio missing or out of (0.20, 0.90)."

        raw_fx_used = cons.get("fx_datasets_used")
        if raw_fx_used is None:
            fx_used: list[object] = []
        elif isinstance(raw_fx_used, list):
            fx_used = raw_fx_used
        else:
            return False, "Portfolio fx_datasets_used metadata malformed."

        fx_bars_by_ccy: dict[str, dict[datetime, float]] = {}
        for fx_entry in fx_used:
            if not isinstance(fx_entry, dict):
                return False, "Malformed FX provenance entry."
            fx_ds_id = self._parse_strict_uuid(fx_entry.get("fx_dataset_id"))
            fx_sha = fx_entry.get("fx_checksum_sha256")
            src_ccy = str(fx_entry.get("from_currency", "")).strip().upper()
            to_ccy = str(fx_entry.get("to_currency", base_ccy)).strip().upper()
            if (
                fx_ds_id is None
                or not isinstance(fx_sha, str)
                or len(fx_sha) != 64
                or not src_ccy
                or to_ccy != base_ccy
            ):
                return False, "Malformed FX dataset provenance fields."
            fx_ds = session.get(HistoricalDatasetModel, fx_ds_id)
            if (
                fx_ds is None
                or fx_ds.status not in {"VALID", "INCOMPLETE_GAPS"}
                or fx_ds.checksum_sha256 != fx_sha
            ):
                return False, "FX dataset missing, invalid status, or checksum mismatch."
            fx_inst = session.get(InstrumentModel, fx_ds.instrument_id)
            if fx_inst is None or fx_inst.asset_class != "FX":
                return False, "FX provenance dataset does not reference an FX instrument."
            if (
                fx_ds.timeframe != common_tf
                or fx_inst.calendar_code.strip().upper() != expected_cal
                or (expected_tz and fx_inst.timezone.strip() != expected_tz)
                or (fx_inst.quote_currency or "").upper() != base_ccy
                or (fx_inst.base_currency or "").upper() != src_ccy
            ):
                return (
                    False,
                    "FX dataset direction/calendar/timeframe does not match portfolio provenance.",
                )
            fx_bars = list(
                session.execute(
                    select(HistoricalDatasetBarModel)
                    .where(HistoricalDatasetBarModel.dataset_id == fx_ds.id)
                    .order_by(HistoricalDatasetBarModel.bar_timestamp.asc())
                )
                .scalars()
                .all()
            )
            if len(fx_bars) < 2:
                return False, f"FX dataset '{fx_ds.id}' has fewer than 2 bars."
            fx_gap_before: set[datetime] = set()
            fx_gap_dates: list[date] = []
            fx_tz: ZoneInfo | None = None
            if fx_ds.missing_bars_count > 0:
                fx_cal = session.get(TradingCalendarModel, fx_inst.calendar_code)
                if fx_cal is not None:
                    fx_tz = ZoneInfo(fx_cal.timezone)
                    start_d = self._parse_iso_utc(fx_bars[0].bar_timestamp)
                    end_d = self._parse_iso_utc(fx_bars[-1].bar_timestamp)
                    if start_d is not None and end_d is not None:
                        s_loc = start_d.astimezone(fx_tz).date()
                        e_loc = end_d.astimezone(fx_tz).date()
                        ovs = list(
                            session.execute(
                                select(CalendarOverrideModel).where(
                                    CalendarOverrideModel.calendar_code == fx_cal.code,
                                    CalendarOverrideModel.session_date >= s_loc,
                                    CalendarOverrideModel.session_date <= e_loc,
                                )
                            )
                            .scalars()
                            .all()
                        )
                        closed_d = {ov.session_date for ov in ovs if ov.is_closed}
                        open_d = {ov.session_date for ov in ovs if not ov.is_closed}
                        wds = set(fx_cal.trading_weekdays)
                        if fx_ds.timeframe == "1d":
                            pres_d = {
                                (dt_u.astimezone(fx_tz).date())
                                for b_row in fx_bars
                                if (dt_u := self._parse_iso_utc(b_row.bar_timestamp)) is not None
                            }
                            cur_d = s_loc
                            while cur_d <= e_loc:
                                exp_d = (cur_d in open_d or cur_d.weekday() in wds) and (
                                    cur_d not in closed_d
                                )
                                if exp_d and cur_d not in pres_d:
                                    fx_gap_dates.append(cur_d)
                                cur_d += timedelta(days=1)
                        else:
                            mins = _TIMEFRAME_MINUTES.get(fx_ds.timeframe)
                            if mins is not None:
                                prev_u_g: datetime | None = None
                                for b_row in fx_bars:
                                    cur_u_g = self._parse_iso_utc(b_row.bar_timestamp)
                                    if cur_u_g is None:
                                        continue
                                    if prev_u_g is not None:
                                        p_loc = prev_u_g.astimezone(fx_tz).date()
                                        c_loc = cur_u_g.astimezone(fx_tz).date()
                                        if p_loc == c_loc:
                                            if (cur_u_g - prev_u_g).total_seconds() > (mins * 60):
                                                fx_gap_before.add(cur_u_g)
                                        elif c_loc > p_loc:
                                            cur_d = p_loc + timedelta(days=1)
                                            while cur_d < c_loc:
                                                exp_d = (
                                                    cur_d in open_d or cur_d.weekday() in wds
                                                ) and (cur_d not in closed_d)
                                                if exp_d:
                                                    fx_gap_dates.append(cur_d)
                                                cur_d += timedelta(days=1)
                                    prev_u_g = cur_u_g
            fx_map: dict[datetime, float] = {}
            prev_fx_ts: datetime | None = None
            prev_fx_close: float | None = None
            for cur_b in fx_bars:
                ts_u = self._parse_iso_utc(cur_b.bar_timestamp)
                close_f = self._parse_strict_finite(cur_b.close)
                if ts_u is None or close_f is None or close_f <= 0.0:
                    return False, "FX dataset contains invalid timestamp or non-positive close."
                if prev_fx_ts is not None and prev_fx_close is not None:
                    if ts_u <= prev_fx_ts:
                        return False, "FX dataset contains non-ascending/duplicate timestamps."
                    spans_gap = ts_u in fx_gap_before
                    if not spans_gap and fx_tz is not None and fx_gap_dates:
                        p_d = prev_fx_ts.astimezone(fx_tz).date()
                        c_d = ts_u.astimezone(fx_tz).date()
                        spans_gap = any(p_d < md < c_d for md in fx_gap_dates)
                    if not spans_gap:
                        fx_map[ts_u] = (close_f - prev_fx_close) / prev_fx_close
                prev_fx_ts = ts_u
                prev_fx_close = close_f
            fx_bars_by_ccy[src_ccy] = fx_map

        # Independent recomputation from all persisted sleeve backtest equity curves
        sleeve_maps: list[dict[datetime, float]] = []
        seen_datasets: set[uuid.UUID] = set()
        seen_tfs: set[str] = set()
        seen_cals: set[str] = set()
        for idx, r_id in enumerate(bt_ids):
            bt = session.get(BacktestRunModel, r_id)
            if bt is None or bt.status != "SUCCEEDED":
                return False, f"Portfolio sleeve backtest '{r_id}' missing or non-SUCCEEDED."
            inst = session.get(InstrumentModel, bt.instrument_id)
            if inst is None:
                return False, f"Portfolio sleeve instrument '{bt.instrument_id}' missing."
            ds = session.get(HistoricalDatasetModel, bt.dataset_id)
            allowed_ds_statuses = (
                {"VALID", "INCOMPLETE_GAPS"}
                if bt.gap_policy == "ALLOW_GAPS_EXPLICIT"
                else {"VALID"}
            )
            if (
                ds is None
                or ds.checksum_sha256 != bt.dataset_checksum_sha256
                or ds.status not in allowed_ds_statuses
            ):
                return (
                    False,
                    f"Portfolio sleeve dataset '{bt.dataset_id}' missing, invalid, or mismatched.",
                )
            seen_datasets.add(bt.dataset_id)
            seen_tfs.add(bt.timeframe.strip())
            seen_cals.add(inst.calendar_code.strip().upper())

            eqs = list(
                session.execute(
                    select(BacktestEquityPointModel)
                    .where(BacktestEquityPointModel.backtest_run_id == bt.id)
                    .order_by(BacktestEquityPointModel.bar_index.asc())
                )
                .scalars()
                .all()
            )
            if len(eqs) < 2:
                return False, f"Portfolio sleeve backtest '{r_id}' has fewer than 2 equity points."
            rmap: dict[datetime, float] = {}
            ccy = inst.currency.strip().upper()
            fx_m = fx_bars_by_ccy.get(ccy)
            if ccy != base_ccy and fx_m is None:
                return (
                    False,
                    f"Missing FX provenance for sleeve '{labels[idx]}' ({ccy}->{base_ccy}).",
                )
            prev_eq_ts: datetime | None = None
            prev_eq_f: float | None = None
            for pt in eqs:
                ts_u = self._parse_iso_utc(pt.bar_timestamp)
                eq_f = self._parse_strict_finite(pt.equity)
                if ts_u is None or eq_f is None or eq_f <= 0.0:
                    return (
                        False,
                        f"Portfolio sleeve '{r_id}' has invalid timestamp or non-positive equity.",
                    )
                if prev_eq_ts is not None and prev_eq_f is not None:
                    if ts_u <= prev_eq_ts:
                        return (
                            False,
                            f"Portfolio sleeve backtest '{r_id}' has non-ascending timestamps.",
                        )
                    r_loc = (eq_f - prev_eq_f) / prev_eq_f
                    if ccy != base_ccy:
                        if fx_m is not None and ts_u in fx_m:
                            rmap[ts_u] = ((1.0 + r_loc) * (1.0 + fx_m[ts_u])) - 1.0
                    else:
                        rmap[ts_u] = r_loc
                prev_eq_ts = ts_u
                prev_eq_f = eq_f
            if len(rmap) < 2:
                return False, f"Portfolio sleeve '{labels[idx]}' has insufficient valid returns."
            sleeve_maps.append(rmap)

        if seen_tfs != {common_tf} or seen_cals != {expected_cal}:
            return False, "Portfolio sleeve timeframe/calendar mismatch against constraints."
        if sv.dataset_id not in seen_datasets:
            return False, "StrategyVersion dataset missing from portfolio sleeves."

        common_ts = sorted(set.intersection(*(set(m.keys()) for m in sleeve_maps)))
        if len(common_ts) < 20:
            return False, "Independent portfolio join has < 20 overlapping timestamps."

        if "aligned_observations" in cons and cons.get("aligned_observations") != len(common_ts):
            return (
                False,
                f"Portfolio aligned_observations mismatch "
                f"(persisted={cons.get('aligned_observations')}, ref={len(common_ts)}).",
            )

        split_idx = max(10, int(len(common_ts) * est_ratio))
        if len(common_ts) - split_idx < 5:
            return False, "Portfolio OOS slice has < 5 aligned observations."

        if (
            abs((common_ts[0] - est_start_u).total_seconds()) > 1.0
            or abs((common_ts[split_idx - 1] - est_end_u).total_seconds()) > 1.0
            or abs((common_ts[split_idx] - oos_start_u).total_seconds()) > 1.0
            or abs((common_ts[-1] - oos_end_u).total_seconds()) > 1.0
        ):
            return (
                False,
                "Portfolio estimation/OOS timestamps disagree with joined common observations.",
            )

        obs_range = cons.get("common_observation_range")
        if obs_range is not None:
            if not isinstance(obs_range, dict):
                return False, "Portfolio common_observation_range metadata malformed."
            rng_s = self._parse_iso_utc(obs_range.get("start"))
            rng_e = self._parse_iso_utc(obs_range.get("end"))
            if (
                rng_s is None
                or rng_e is None
                or abs((common_ts[0] - rng_s).total_seconds()) > 1.0
                or abs((common_ts[-1] - rng_e).total_seconds()) > 1.0
            ):
                return False, "Portfolio common_observation_range disagrees with joined timestamps."

        est_mat = np.asarray(
            [[sleeve_maps[j][ts] for j in range(n_sleeves)] for ts in common_ts[:split_idx]],
            dtype=np.float64,
        )
        if not bool(np.all(np.isfinite(est_mat))):
            return False, "Recomputed estimation return matrix contains non-finite values."

        cov_raw = np.cov(est_mat, rowvar=False, ddof=1)
        cov_s = 0.5 * (cov_raw + cov_raw.T)
        eigs, vecs = np.linalg.eigh(cov_s)
        cov_p = (vecs * np.maximum(eigs, 0.0)) @ vecs.T
        cov_p = 0.5 * (cov_p + cov_p.T)
        cov_scale_flag = str(cons.get("covariance_scale", "")).strip().upper()
        raw_ppy = cons.get("periods_per_year")
        if cov_scale_flag == "PER_BAR_UNANNUALIZED" or raw_ppy == "Unavailable":
            ppy_p = 1.0
        else:
            parsed_ppy = self._parse_strict_finite(raw_ppy)
            if parsed_ppy is None or parsed_ppy <= 0.0:
                return (
                    False,
                    "Portfolio periods_per_year invalid or missing for annualized covariance.",
                )
            ppy_p = parsed_ppy
        cov_ref = cov_p * ppy_p
        min_eig_unreg = float(np.min(np.linalg.eigvalsh(cov_ref)))
        if min_eig_unreg < 1e-10:
            cov_ref = cov_ref + (np.eye(n_sleeves) * 1e-10)
        cov_ref = 0.5 * (cov_ref + cov_ref.T)

        cov_diag = cons.get("covariance_diagnostics")
        if isinstance(cov_diag, dict) and "ridge_epsilon_added" in cov_diag:
            ridge_rep = self._parse_strict_finite(cov_diag.get("ridge_epsilon_added"))
            if ridge_rep is None or ridge_rep < 0.0 or ridge_rep > 1e-8:
                return False, f"Portfolio covariance ridge_epsilon_added '{ridge_rep}' invalid."

        if not bool(
            np.allclose(
                cov_mat,
                cov_ref,
                rtol=_PORTFOLIO_COV_RTOL,
                atol=_PORTFOLIO_COV_ATOL,
            )
        ):
            max_diff = float(np.max(np.abs(cov_mat - cov_ref)))
            return (
                False,
                f"Portfolio covariance matrix differs from independent sleeve recomputation "
                f"(max_abs_diff={max_diff:.3e}, rtol={_PORTFOLIO_COV_RTOL}, "
                f"atol={_PORTFOLIO_COV_ATOL}).",
            )

        stds_ref = np.std(est_mat, axis=0, ddof=1)
        corr_ref = np.eye(n_sleeves, dtype=np.float64)
        nz_idx = [i for i in range(n_sleeves) if float(stds_ref[i]) > 1e-12]
        if len(nz_idx) >= 2:
            sub_corr = np.asarray(np.corrcoef(est_mat[:, nz_idx], rowvar=False), dtype=np.float64)
            for a_i, i in enumerate(nz_idx):
                for a_j, j in enumerate(nz_idx):
                    val = float(sub_corr[a_i, a_j])
                    corr_ref[i, j] = val if math.isfinite(val) else 0.0
        np.fill_diagonal(corr_ref, 1.0)
        if not bool(
            np.allclose(
                corr_mat,
                corr_ref,
                rtol=_PORTFOLIO_CORR_RTOL,
                atol=_PORTFOLIO_CORR_ATOL,
            )
        ):
            max_corr_diff = float(np.max(np.abs(corr_mat - corr_ref)))
            return (
                False,
                f"Portfolio correlation matrix differs from independent recomputation "
                f"(max_abs_diff={max_corr_diff:.3e}).",
            )

        p_vol_cov = math.sqrt(max(0.0, float(w_vec @ cov_mat @ w_vec)))
        p_vol_ref = math.sqrt(max(0.0, float(w_vec @ cov_ref @ w_vec)))
        vol_tol_pct = _PORTFOLIO_VOL_PCT_ATOL + (_PORTFOLIO_VOL_PCT_RTOL * (p_vol_ref * 100.0))
        prod_p_vol = self._parse_strict_finite(
            (pr_run.in_sample_metrics_json or {}).get("annualized_volatility_pct")
        )
        if cov_scale_flag != "PER_BAR_UNANNUALIZED" and raw_ppy != "Unavailable":
            if (
                prod_p_vol is None
                or abs((p_vol_cov * 100.0) - prod_p_vol) > vol_tol_pct
                or abs((p_vol_ref * 100.0) - prod_p_vol) > vol_tol_pct
            ):
                return (
                    False,
                    f"Portfolio volatility mismatch "
                    f"(prod={prod_p_vol}, ref={p_vol_ref * 100.0:.4f}, tol={vol_tol_pct:.4f}).",
                )
        elif prod_p_vol is not None:
            return (
                False,
                "Portfolio annualized_volatility_pct must be Unavailable when cov is unannualized.",
            )

        # Verify in-sample & OOS total return, drawdown, Sharpe, and equal-weight baseline
        oos_mat = np.asarray(
            [[sleeve_maps[j][ts] for j in range(n_sleeves)] for ts in common_ts[split_idx:]],
            dtype=np.float64,
        )
        rf_ann_p = self._parse_strict_finite(cons.get("risk_free_rate")) or 0.0
        ppy_f_p = self._parse_strict_finite(raw_ppy)
        eq_w_ref = np.full(n_sleeves, 1.0 / n_sleeves, dtype=np.float64)
        for win_mat, win_w, win_metrics_raw, win_label in (
            (est_mat, w_vec, pr_run.in_sample_metrics_json or {}, "in_sample"),
            (
                oos_mat,
                w_vec,
                (pr_run.oos_metrics_json or {}).get("optimized_portfolio") or {},
                "out_of_sample",
            ),
            (
                oos_mat,
                eq_w_ref,
                (pr_run.oos_metrics_json or {}).get("equal_weight_baseline") or {},
                "equal_weight_oos",
            ),
        ):
            if not isinstance(win_metrics_raw, dict):
                return False, f"Portfolio {win_label} metrics missing."
            p_rets_w = win_mat @ win_w
            eq_curve_w = np.cumprod(1.0 + p_rets_w)
            ref_ret_w = (float(eq_curve_w[-1]) - 1.0) * 100.0
            full_eq_w = np.concatenate([[1.0], eq_curve_w])
            peaks_w = np.maximum.accumulate(full_eq_w)
            ref_mdd_w = float(np.max((peaks_w - full_eq_w) / peaks_w)) * 100.0
            prod_ret_w = self._parse_strict_finite(win_metrics_raw.get("total_return_pct"))
            prod_mdd_w = self._parse_strict_finite(win_metrics_raw.get("max_drawdown_pct"))
            if (
                prod_ret_w is None
                or abs(prod_ret_w - ref_ret_w) > 0.02
                or prod_mdd_w is None
                or abs(prod_mdd_w - ref_mdd_w) > 0.02
            ):
                return (
                    False,
                    f"Portfolio {win_label} return/drawdown mismatch "
                    f"(ret={prod_ret_w}/{ref_ret_w:.4f}, dd={prod_mdd_w}/{ref_mdd_w:.4f}).",
                )
            if cov_scale_flag != "PER_BAR_UNANNUALIZED" and ppy_f_p is not None and ppy_f_p > 0.0:
                sd_w = float(np.std(p_rets_w, ddof=1))
                prod_sh_w = self._parse_strict_finite(win_metrics_raw.get("sharpe_ratio"))
                if sd_w > 1e-12:
                    rf_per_w = ((1.0 + rf_ann_p) ** (1.0 / ppy_f_p)) - 1.0
                    ref_sh_w = ((float(np.mean(p_rets_w)) - rf_per_w) / sd_w) * math.sqrt(ppy_f_p)
                    if prod_sh_w is None or abs(prod_sh_w - ref_sh_w) > 0.02:
                        return (
                            False,
                            f"Portfolio {win_label} Sharpe mismatch "
                            f"(prod={prod_sh_w}, ref={ref_sh_w:.4f}).",
                        )
                elif prod_sh_w is not None:
                    return False, f"Portfolio {win_label} zero-vol Sharpe must be Unavailable."

        # Verify concentration HHI, effective_num_sleeves, & diversification_ratio on cov_ref
        ref_hhi = float(np.sum(w_vec**2))
        ref_eff_n = (1.0 / ref_hhi) if ref_hhi > 0 else float(n_sleeves)
        stds_ref_vec = np.sqrt(np.clip(np.diag(cov_ref), 1e-12, None))
        ref_div_ratio = float(w_vec @ stds_ref_vec) / p_vol_ref if p_vol_ref > 1e-12 else 1.0
        prod_hhi = self._parse_strict_finite(
            (pr_run.in_sample_metrics_json or {}).get("concentration_hhi")
        )
        prod_eff_n = self._parse_strict_finite(
            (pr_run.in_sample_metrics_json or {}).get("effective_num_sleeves")
        )
        prod_div = self._parse_strict_finite(
            (pr_run.in_sample_metrics_json or {}).get("diversification_ratio")
        )
        if (
            prod_hhi is None
            or abs(prod_hhi - ref_hhi) > 0.01
            or prod_eff_n is None
            or abs(prod_eff_n - ref_eff_n) > 0.02
            or prod_div is None
            or abs(prod_div - ref_div_ratio) > 0.02
        ):
            return False, "Portfolio HHI, effective_num_sleeves, or diversification_ratio mismatch."

        if p_vol_ref > 1e-12:
            rc_abs_ref = w_vec * ((cov_ref @ w_vec) / p_vol_ref)
            rc_den_ref = float(np.sum(rc_abs_ref))
            if rc_den_ref > 1e-12:
                rc_pct_ref = (rc_abs_ref / rc_den_ref) * 100.0
                if not bool(
                    np.allclose(
                        rc_vec,
                        rc_pct_ref,
                        rtol=_PORTFOLIO_RC_PCT_RTOL,
                        atol=_PORTFOLIO_RC_PCT_ATOL,
                    )
                ):
                    return False, "Portfolio risk contributions mismatch independent recomputation."
            if p_vol_cov >= 1e-4:
                rc_abs_cov = w_vec * ((cov_mat @ w_vec) / p_vol_cov)
                rc_den_cov = float(np.sum(rc_abs_cov))
                if rc_den_cov > 1e-12:
                    rc_pct_cov = (rc_abs_cov / rc_den_cov) * 100.0
                    rc_cov_atol = min(
                        1.0,
                        _PORTFOLIO_RC_PCT_ATOL + (1e-6 / max(p_vol_cov**2, 1e-8)),
                    )
                    if not bool(
                        np.allclose(
                            rc_vec,
                            rc_pct_cov,
                            rtol=_PORTFOLIO_RC_PCT_RTOL,
                            atol=rc_cov_atol,
                        )
                    ):
                        return (
                            False,
                            "Portfolio risk contributions mismatch persisted covariance.",
                        )

        # Verify optimization_method mathematical optimality / consistency on cov_ref
        opt_m = str(pr_run.optimization_method).strip().upper()
        if opt_m == "EQUAL_WEIGHT":
            if min_w <= (1.0 / n_sleeves) + 1e-6 and (1.0 / n_sleeves) <= max_w + 1e-6:
                if not bool(np.allclose(w_vec, np.full(n_sleeves, 1.0 / n_sleeves), atol=0.002)):
                    return False, "EQUAL_WEIGHT weights deviate from 1/N."
        elif opt_m == "INVERSE_VOLATILITY":
            raw_inv = (1.0 / stds_ref_vec) / float(np.sum(1.0 / stds_ref_vec))
            lo_nu = float(np.min(raw_inv - max_w)) - 1.0
            hi_nu = float(np.max(raw_inv - min_w)) + 1.0
            for _ in range(100):
                mid = 0.5 * (lo_nu + hi_nu)
                if float(np.sum(np.clip(raw_inv - mid, min_w, max_w))) > 1.0:
                    lo_nu = mid
                else:
                    hi_nu = mid
            inv_proj = np.clip(raw_inv - 0.5 * (lo_nu + hi_nu), min_w, max_w)
            if not bool(np.allclose(w_vec, inv_proj, atol=0.005)):
                return False, "INVERSE_VOLATILITY weights deviate from inverse-volatility optimum."
        elif opt_m == "MAX_SHARPE":
            mean_ann_ref = np.mean(est_mat, axis=0) * ppy_p
            rf_eff_p = (
                ((((1.0 + rf_ann_p) ** (1.0 / ppy_f_p)) - 1.0) * ppy_f_p)
                if cov_scale_flag != "PER_BAR_UNANNUALIZED"
                and ppy_f_p is not None
                and ppy_f_p > 0.0
                else rf_ann_p
            )
            excess_ann = mean_ann_ref - rf_eff_p
            cur_sh = float(w_vec @ excess_ann) / max(p_vol_ref, 1e-12)
            for i in range(n_sleeves):
                for j in range(n_sleeves):
                    if i != j and w_vec[i] > min_w + 0.01 and w_vec[j] < max_w - 0.01:
                        step = min(0.01, float(w_vec[i] - min_w), float(max_w - w_vec[j]))
                        cand = w_vec.copy()
                        cand[i] -= step
                        cand[j] += step
                        c_vol = math.sqrt(max(1e-12, float(cand @ cov_ref @ cand)))
                        cand_sh = float(cand @ excess_ann) / c_vol
                        if cand_sh > cur_sh + 1e-3:
                            return False, "MAX_SHARPE weights fail feasible Sharpe optimality."
        elif opt_m == "RISK_PARITY":
            interior_rc = [
                float(rc_vec[i])
                for i in range(n_sleeves)
                if (min_w + 0.005) < float(w_vec[i]) < (max_w - 0.005)
            ]
            if len(interior_rc) >= 2 and (max(interior_rc) - min(interior_rc)) > 1.0:
                return False, "RISK_PARITY interior sleeve risk contributions are not balanced."
        elif opt_m == "MIN_VARIANCE":
            cur_var = float(w_vec @ cov_ref @ w_vec)
            # Check feasible pairwise gradient descent condition
            grad_v = 2.0 * (cov_ref @ w_vec)
            for i in range(n_sleeves):
                for j in range(n_sleeves):
                    if i != j and w_vec[i] > min_w + 0.01 and w_vec[j] < max_w - 0.01:
                        step = min(0.01, float(w_vec[i] - min_w), float(max_w - w_vec[j]))
                        cand = w_vec.copy()
                        cand[i] -= step
                        cand[j] += step
                        if (
                            float(cand @ cov_ref @ cand) + 1e-6 < cur_var
                            and (grad_v[i] - grad_v[j]) > 1e-3
                        ):
                            return False, "MIN_VARIANCE weights fail feasible variance optimality."

        return (
            True,
            f"Portfolio weights, PSD covariance, correlation, FX provenance, join bounds, "
            f"volatility, and risk contributions verified across {n_sleeves} sleeves.",
        )

    def invalidate_validation_run(
        self,
        session: Session,
        validation_run_id: uuid.UUID,
        *,
        reason: str,
        actor: str = "system",
        request_id: str = "invalidate-validation",
    ) -> ValidationRunModel:
        """Mark a previously PASSED validation run as INVALIDATED while preserving its history."""
        row = session.get(ValidationRunModel, validation_run_id)
        if row is None:
            raise ResourceNotFoundError(f"ValidationRun '{validation_run_id}' not found.")
        if row.validation_status == "INVALIDATED":
            return row
        if row.validation_status != "PASSED":
            raise ConflictError(
                "Only PASSED validation runs can be invalidated "
                f"(current: '{row.validation_status}')."
            )
        if not reason.strip():
            raise DomainValidationError("Invalidation reason cannot be empty.")
        now_utc = datetime.now(UTC)
        row.validation_status = "INVALIDATED"
        row.invalidated_reason = reason.strip()[:500]
        row.invalidated_at = now_utc
        self._audit.record(
            session,
            request_id=request_id,
            event_type="INDEPENDENT_VALIDATION_INVALIDATED",
            entity_type="validation_run",
            entity_id=str(row.id),
            actor=actor.strip() or "system",
            payload={
                "strategy_version_id": str(row.strategy_version_id),
                "reason": row.invalidated_reason,
            },
            occurred_at=now_utc,
        )
        session.flush()
        return row
