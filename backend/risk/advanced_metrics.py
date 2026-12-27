"""Phase 9 validated risk metrics (VaR, CVaR, drawdown duration/recovery, beta, rolling)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
import math
import uuid
from zoneinfo import ZoneInfo

import numpy as np
from scipy import stats
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.backtesting.metrics import compute_periods_per_year
from backend.core.config import Settings
from backend.core.exceptions import DomainValidationError, ResourceNotFoundError
from backend.core.money import ZERO, format_decimal, round_money
from backend.risk.portfolio_intelligence import PortfolioIntelligenceService
from backend.storage.models.instruments import InstrumentModel
from backend.storage.models.market_data import OhlcvBarModel
from backend.storage.models.portfolio import PortfolioAccountModel


def _ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _dec_str(val: float | None) -> str | None:
    if val is None or not math.isfinite(val) or abs(val) > 1e11:
        return None
    try:
        return format_decimal(round_money(Decimal(f"{val:.12g}")))
    except (InvalidOperation, ValueError):
        return None


def _drawdown_duration_and_recovery(
    timestamps: Sequence[datetime],
    equities: Sequence[float],
    *,
    has_internal_gap: bool = False,
    latest_is_verified: bool = True,
) -> dict[str, object]:
    """Compute exact peak-to-trough max drawdown, duration, and recovery status."""
    if len(equities) < 2:
        return {
            "max_drawdown_pct": None,
            "current_drawdown_pct": None,
            "max_drawdown_duration_bars": None,
            "max_drawdown_duration_days": None,
            "recovery_period_bars": None,
            "recovery_period_days": None,
            "recovery_status": "UNAVAILABLE",
            "peak_timestamp": None,
            "trough_timestamp": None,
            "recovery_timestamp": None,
        }

    peak_val = equities[0]
    peak_idx = 0
    best_dd = 0.0
    best_peak_idx = 0
    best_trough_idx = 0

    cur_dd = 0.0
    for idx, eq in enumerate(equities):
        if eq >= peak_val:
            peak_val = eq
            peak_idx = idx
            cur_dd = 0.0
        elif peak_val > 0:
            dd = (peak_val - eq) / peak_val
            cur_dd = dd
            if dd > best_dd:
                best_dd = dd
                best_peak_idx = peak_idx
                best_trough_idx = idx

    if best_dd == 0.0:
        return {
            "max_drawdown_pct": "0.00000000",
            "current_drawdown_pct": "0.00000000" if latest_is_verified else None,
            "max_drawdown_duration_bars": 0,
            "max_drawdown_duration_days": "0.00000000",
            "recovery_period_bars": 0 if not has_internal_gap else None,
            "recovery_period_days": "0.00000000" if not has_internal_gap else None,
            "recovery_status": "UNAVAILABLE" if has_internal_gap else "NO_DRAWDOWN",
            "peak_timestamp": None,
            "trough_timestamp": None,
            "recovery_timestamp": None,
        }

    peak_equity_at_best = equities[best_peak_idx]
    recovery_idx: int | None = None
    for idx in range(best_trough_idx + 1, len(equities)):
        if equities[idx] >= peak_equity_at_best:
            recovery_idx = idx
            break

    end_idx = recovery_idx if recovery_idx is not None else len(equities) - 1
    dd_duration_bars = max(0, end_idx - best_peak_idx)
    dd_duration_days = (timestamps[end_idx] - timestamps[best_peak_idx]).total_seconds() / 86400.0
    rec_bars = (recovery_idx - best_trough_idx) if recovery_idx is not None else None
    rec_days = (
        ((timestamps[recovery_idx] - timestamps[best_trough_idx]).total_seconds() / 86400.0)
        if recovery_idx is not None
        else None
    )

    if has_internal_gap:
        rec_status = "UNAVAILABLE"
        rec_bars = None
        rec_days = None
        rec_ts_out = None
    else:
        rec_status = "RECOVERED" if recovery_idx is not None else "UNRECOVERED"
        rec_ts_out = timestamps[recovery_idx].isoformat() if recovery_idx is not None else None

    return {
        "max_drawdown_pct": _dec_str(best_dd * 100.0),
        "current_drawdown_pct": _dec_str(cur_dd * 100.0) if latest_is_verified else None,
        "max_drawdown_duration_bars": dd_duration_bars if not has_internal_gap else None,
        "max_drawdown_duration_days": _dec_str(dd_duration_days) if not has_internal_gap else None,
        "recovery_period_bars": rec_bars,
        "recovery_period_days": _dec_str(rec_days),
        "recovery_status": rec_status,
        "peak_timestamp": timestamps[best_peak_idx].isoformat(),
        "trough_timestamp": timestamps[best_trough_idx].isoformat(),
        "recovery_timestamp": rec_ts_out,
    }


def compute_risk_metrics_from_equity_series(
    *,
    timestamps: Sequence[datetime],
    equities: Sequence[float | None],
    timeframe: str = "1d",
    session_minutes_per_day: int = 390,
    confidence_level: Decimal = Decimal("0.95"),
    risk_free_rate: Decimal = ZERO,
    lookback_bars: int | None = None,
    rolling_window: int = 20,
    min_observations: int = 20,
    benchmark_returns_by_ts: dict[datetime, float] | None = None,
    benchmark_symbol: str | None = None,
    benchmark_incompatible_reason: str | None = None,
    observation_statuses: Sequence[str] | None = None,
    breaks_return_continuity: Sequence[bool] | None = None,
    observation_dates: Sequence[date] | None = None,
) -> dict[str, object]:
    """Compute validated empirical & parametric risk metrics on equity timestamps."""
    if not confidence_level.is_finite() or not (Decimal("0.5") < confidence_level < Decimal("1")):
        raise DomainValidationError("confidence_level must satisfy 0.5 < confidence_level < 1.0.")
    if not risk_free_rate.is_finite() or risk_free_rate < ZERO or risk_free_rate > Decimal("1"):
        raise DomainValidationError("risk_free_rate must be within [0, 1].")
    if rolling_window < 5:
        raise DomainValidationError("rolling_window must be >= 5.")
    if min_observations < 5:
        raise DomainValidationError("min_observations must be >= 5.")

    n_in = len(timestamps)
    if len(equities) != n_in:
        raise DomainValidationError("timestamps and equities must have identical length.")
    if observation_statuses is not None and len(observation_statuses) != n_in:
        raise DomainValidationError("observation_statuses must match timestamps length.")
    if breaks_return_continuity is not None and len(breaks_return_continuity) != n_in:
        raise DomainValidationError("breaks_return_continuity must match timestamps length.")
    if observation_dates is not None and len(observation_dates) != n_in:
        raise DomainValidationError("observation_dates must match timestamps length.")

    raw_obs: list[tuple[datetime, float | None, str, bool, date]] = []
    for i in range(n_in):
        ts_val = _ensure_utc(timestamps[i])
        eq_raw = equities[i]
        eq_val = (
            float(eq_raw)
            if (eq_raw is not None and math.isfinite(eq_raw) and eq_raw > 0.0)
            else None
        )
        st_val = (
            observation_statuses[i]
            if observation_statuses is not None
            else ("VERIFIED_EOD" if eq_val is not None else "UNAVAILABLE")
        )
        brk_val = (
            bool(breaks_return_continuity[i])
            if breaks_return_continuity is not None
            else (st_val != "VERIFIED_EOD")
        )
        d_val = observation_dates[i] if observation_dates is not None else ts_val.date()
        raw_obs.append((ts_val, eq_val, st_val, brk_val, d_val))

    if lookback_bars is not None:
        if lookback_bars < 2:
            raise DomainValidationError("lookback_bars must be >= 2 when specified.")
        raw_obs = raw_obs[-(lookback_bars + 1) :]

    status_counts: dict[str, int] = {}
    for _, _, st_val, _, _ in raw_obs:
        status_counts[st_val] = status_counts.get(st_val, 0) + 1

    # Compute returns strictly across consecutive VERIFIED_EOD points without bridging gaps.
    returns_list: list[float] = []
    ret_timestamps: list[datetime] = []
    verified_segments: list[list[tuple[datetime, float]]] = []
    current_segment: list[tuple[datetime, float]] = []
    prev_verified: tuple[datetime, float] | None = None
    verified_eod_count = 0
    skipped_non_verified = 0

    for ts_val, eq_val, st_val, brk_val, _ in raw_obs:
        if st_val == "VERIFIED_EOD" and eq_val is not None:
            verified_eod_count += 1
            if prev_verified is not None:
                r = (eq_val - prev_verified[1]) / prev_verified[1]
                if math.isfinite(r):
                    returns_list.append(r)
                    ret_timestamps.append(ts_val)
            prev_verified = (ts_val, eq_val)
            current_segment.append((ts_val, eq_val))
        else:
            skipped_non_verified += 1
            if brk_val:
                prev_verified = None
                if current_segment:
                    verified_segments.append(current_segment)
                    current_segment = []

    if current_segment:
        verified_segments.append(current_segment)

    # An internal gap exists if there are >= 2 separate verified segments (i.e. a continuity
    # break occurred between verified observations, not solely at the trailing edge).
    has_internal_gap = len(verified_segments) > 1
    latest_is_verified = bool(
        raw_obs and raw_obs[-1][2] == "VERIFIED_EOD" and raw_obs[-1][1] is not None
    )
    norm_eq = [p[1] for seg in verified_segments for p in seg]

    # When internal missing-session gaps exist, drawdown must never bridge missing sessions;
    # evaluate drawdown on the latest contiguous verified segment (or worst contiguous segment)
    # and mark cross-gap recovery/duration UNAVAILABLE.
    dd_ts = verified_segments[-1] if verified_segments else []
    dd_info = _drawdown_duration_and_recovery(
        [p[0] for p in dd_ts],
        [p[1] for p in dd_ts],
        has_internal_gap=has_internal_gap,
        latest_is_verified=latest_is_verified,
    )
    if has_internal_gap and len(verified_segments) > 1:
        # Take max observed drawdown across any contiguous verified segment without bridging gaps.
        seg_max_dds = []
        for seg in verified_segments:
            seg_dd = _drawdown_duration_and_recovery(
                [p[0] for p in seg],
                [p[1] for p in seg],
                has_internal_gap=True,
                latest_is_verified=latest_is_verified,
            )
            if isinstance(seg_dd["max_drawdown_pct"], str):
                seg_max_dds.append(float(seg_dd["max_drawdown_pct"]))
        if seg_max_dds:
            dd_info["max_drawdown_pct"] = _dec_str(max(seg_max_dds))

    ret_arr = np.asarray(returns_list, dtype=float)
    n_obs = int(len(ret_arr))
    current_equity = norm_eq[-1] if (norm_eq and latest_is_verified) else None
    calendar_days_span = (raw_obs[-1][4] - raw_obs[0][4]).days if len(raw_obs) >= 2 else 0

    ppy_pair = compute_periods_per_year(
        timeframe.strip(), session_minutes_per_day=session_minutes_per_day
    )
    ppy: float | None = float(ppy_pair[0]) if ppy_pair is not None else None
    annualization_note = ppy_pair[1] if ppy_pair is not None else "UNAVAILABLE"

    warnings: list[str] = []
    if skipped_non_verified > 0:
        warnings.append(
            f"Excluded {skipped_non_verified} non-VERIFIED_EOD session(s) ({status_counts}) "
            "from daily returns without zero-filling or bridging missing sessions."
        )
    if has_internal_gap:
        warnings.append(
            "Missing or incomplete trading session(s) divide the evaluation window; "
            "drawdown duration/recovery marked UNAVAILABLE across missing-data boundaries."
        )
    if ppy is None:
        warnings.append(
            f"Timeframe '{timeframe}' cannot be annualized; annualized metrics marked Unavailable."
        )

    conf_f = float(confidence_level)
    alpha = 1.0 - conf_f
    rf_f = float(risk_free_rate)

    hist_vol_pct: str | None = None
    ann_vol_pct: str | None = None
    downside_dev_pct: str | None = None
    ann_downside_dev_pct: str | None = None
    sharpe_ratio: str | None = None
    sortino_ratio: str | None = None
    hist_var_pct: str | None = None
    hist_var_amount: str | None = None
    param_var_pct: str | None = None
    param_var_amount: str | None = None
    param_var_valid = False
    cvar_pct: str | None = None
    cvar_amount: str | None = None
    skewness_str: str | None = None
    excess_kurtosis_str: str | None = None
    normality_warning: str | None = None

    if n_obs < 2:
        warnings.append(
            f"Insufficient return observations ({n_obs}) to estimate volatility, VaR, or Sharpe."
        )
    else:
        mean_r = float(np.mean(ret_arr))
        std_r = float(np.std(ret_arr, ddof=1))
        hist_vol_pct = _dec_str(std_r * 100.0)
        rf_period = ((1.0 + rf_f) ** (1.0 / ppy) - 1.0) if (ppy is not None and ppy > 0) else 0.0
        downside_diff = np.minimum(0.0, ret_arr - rf_period)
        downside_dev = float(np.sqrt(np.mean(downside_diff**2)))
        downside_dev_pct = _dec_str(downside_dev * 100.0)

        if ppy is not None:
            sqrt_ppy = math.sqrt(ppy)
            ann_vol_pct = _dec_str(std_r * sqrt_ppy * 100.0)
            ann_downside_dev_pct = _dec_str(downside_dev * sqrt_ppy * 100.0)

        if n_obs < min_observations:
            warnings.append(
                f"Observation count ({n_obs}) is below recommended minimum ({min_observations}); "
                "Sharpe, Sortino, VaR, and CVaR require at least "
                f"{min_observations} return observations."
            )
        else:
            if ppy is not None and std_r > 1e-12:
                sharpe_ratio = _dec_str(((mean_r - rf_period) / std_r) * math.sqrt(ppy))
            elif std_r <= 1e-12:
                warnings.append("Zero return variance detected; Sharpe ratio marked Unavailable.")

            if ppy is not None and downside_dev > 1e-12:
                sortino_ratio = _dec_str(((mean_r - rf_period) / downside_dev) * math.sqrt(ppy))
            elif downside_dev <= 1e-12:
                warnings.append(
                    "Zero downside deviation relative to MAR; Sortino ratio marked Unavailable."
                )

            # Historical VaR & CVaR (Expected Shortfall): expressed as positive loss %.
            q_val = float(np.quantile(ret_arr, alpha, method="lower"))
            h_var = max(0.0, -q_val)
            tail = ret_arr[ret_arr <= q_val]
            cvar_val = max(h_var, float(-np.mean(tail))) if len(tail) > 0 else h_var

            hist_var_pct = _dec_str(h_var * 100.0)
            cvar_pct = _dec_str(cvar_val * 100.0)
            if current_equity is not None:
                hist_var_amount = _dec_str(h_var * current_equity)
                cvar_amount = _dec_str(cvar_val * current_equity)

            # Parametric Normal VaR — valid only if sample has non-zero std and >= min_observations
            if std_r > 1e-12:
                z_alpha = float(stats.norm.ppf(alpha))
                p_var = max(0.0, -(mean_r + z_alpha * std_r))
                param_var_pct = _dec_str(p_var * 100.0)
                if current_equity is not None:
                    param_var_amount = _dec_str(p_var * current_equity)
                param_var_valid = True
                skew_val = float(stats.skew(ret_arr, bias=False)) if n_obs >= 3 else 0.0
                kurt_val = (
                    float(stats.kurtosis(ret_arr, fisher=True, bias=False)) if n_obs >= 4 else 0.0
                )
                skewness_str = _dec_str(skew_val)
                excess_kurtosis_str = _dec_str(kurt_val)
                if abs(skew_val) > 0.5 or kurt_val > 1.0:
                    normality_warning = (
                        f"Empirical returns deviate from normality "
                        f"(skew={skew_val:.2f}, excess_kurtosis={kurt_val:.2f}); "
                        "Parametric Normal VaR may underestimate tail losses compared to CVaR."
                    )
                    warnings.append(normality_warning)
            else:
                warnings.append(
                    "Zero variance violates Parametric Normal VaR assumptions; marked Unavailable."
                )

    # Rolling Risk Metrics (strictly using trailing observations up to timestamp t)
    rolling_metrics: list[dict[str, object]] = []
    if n_obs >= rolling_window:
        rf_p = ((1.0 + rf_f) ** (1.0 / ppy) - 1.0) if (ppy is not None and ppy > 0) else 0.0
        for end_i in range(rolling_window, n_obs + 1):
            win = ret_arr[end_i - rolling_window : end_i]
            w_mean = float(np.mean(win))
            w_std = float(np.std(win, ddof=1))
            w_ann_vol = (w_std * math.sqrt(ppy) * 100.0) if ppy is not None else None
            w_sharpe = (
                ((w_mean - rf_p) / w_std) * math.sqrt(ppy)
                if (ppy is not None and w_std > 1e-12)
                else None
            )
            w_q = float(np.quantile(win, alpha, method="lower"))
            w_var = max(0.0, -w_q) * 100.0
            w_tail = win[win <= w_q]
            w_cvar = (max(w_var, float(-np.mean(w_tail)) * 100.0)) if len(w_tail) > 0 else w_var
            rolling_metrics.append(
                {
                    "timestamp": ret_timestamps[end_i - 1].isoformat(),
                    "annualized_volatility_pct": _dec_str(w_ann_vol),
                    "sharpe_ratio": _dec_str(w_sharpe),
                    "historical_var_pct": _dec_str(w_var),
                    "cvar_pct": _dec_str(w_cvar),
                }
            )

    # Benchmark Beta, Tracking Error & Information Ratio
    beta_str: str | None = None
    tracking_err_pct: str | None = None
    info_ratio_str: str | None = None
    benchmark_obs_count = 0
    benchmark_status = "NOT_CONFIGURED"
    if benchmark_incompatible_reason is not None:
        benchmark_status = "INCOMPATIBLE"
        warnings.append(benchmark_incompatible_reason)
    elif benchmark_returns_by_ts is not None:
        paired = [
            (r_p, benchmark_returns_by_ts[ts])
            for ts, r_p in zip(ret_timestamps, ret_arr, strict=True)
            if ts in benchmark_returns_by_ts and math.isfinite(benchmark_returns_by_ts[ts])
        ]
        benchmark_obs_count = len(paired)
        if benchmark_obs_count < min_observations:
            benchmark_status = "INSUFFICIENT_OVERLAP"
            warnings.append(
                f"Benchmark overlap has only {benchmark_obs_count} synchronized return(s); "
                f"need >= {min_observations} for Beta / Tracking Error / Information Ratio."
            )
        else:
            p_vec = np.asarray([x[0] for x in paired], dtype=float)
            b_vec = np.asarray([x[1] for x in paired], dtype=float)
            var_b = float(np.var(b_vec, ddof=1))
            if var_b <= 1e-15:
                benchmark_status = "ZERO_BENCHMARK_VARIANCE"
                warnings.append("Benchmark variance is zero; Beta marked Unavailable.")
            else:
                cov_pb = float(np.cov(p_vec, b_vec, ddof=1)[0, 1])
                beta_str = _dec_str(cov_pb / var_b)
                active = p_vec - b_vec
                te_period = float(np.std(active, ddof=1))
                if ppy is not None:
                    tracking_err_pct = _dec_str(te_period * math.sqrt(ppy) * 100.0)
                    if te_period > 1e-12:
                        info_ratio_str = _dec_str(
                            (float(np.mean(active)) / te_period) * math.sqrt(ppy)
                        )
                benchmark_status = "AVAILABLE"

    return {
        "estimate_classification": "HISTORICAL_EMPIRICAL_ESTIMATE",
        "is_forecast": False,
        "observations_count": n_obs,
        "verified_eod_observations_count": verified_eod_count,
        "trading_sessions_evaluated": len(raw_obs),
        "skipped_non_verified_sessions": skipped_non_verified,
        "calendar_days_span": calendar_days_span,
        "lookback_bars_requested": lookback_bars,
        "daily_status_counts": status_counts,
        "min_observations_required": min_observations,
        "confidence_level": format_decimal(confidence_level),
        "risk_free_rate": format_decimal(risk_free_rate),
        "timeframe": timeframe.strip(),
        "annualization_basis": annualization_note,
        "rolling_window": rolling_window,
        "historical_volatility_pct": hist_vol_pct,
        "annualized_volatility_pct": ann_vol_pct,
        "downside_deviation_pct": downside_dev_pct,
        "annualized_downside_deviation_pct": ann_downside_dev_pct,
        "sharpe_ratio": sharpe_ratio,
        "sortino_ratio": sortino_ratio,
        **dd_info,
        "historical_var_pct": hist_var_pct,
        "historical_var_amount": hist_var_amount,
        "parametric_var_pct": param_var_pct,
        "parametric_var_amount": param_var_amount,
        "parametric_var_valid": param_var_valid,
        "cvar_pct": cvar_pct,
        "cvar_amount": cvar_amount,
        "skewness": skewness_str,
        "excess_kurtosis": excess_kurtosis_str,
        "normality_warning": normality_warning,
        "benchmark": {
            "symbol": benchmark_symbol,
            "status": benchmark_status,
            "synchronized_observations": benchmark_obs_count,
            "beta": beta_str,
            "tracking_error_ann_pct": tracking_err_pct,
            "information_ratio": info_ratio_str,
        },
        "rolling_metrics": rolling_metrics[-250:],
        "assumptions": {
            "var_convention": "Positive loss magnitude at tail alpha = 1 - confidence_level.",
            "downside_deviation": (
                "Full-sample semi-deviation below period MAR (sqrt(mean(min(0, r - mar)^2)))."
            ),
            "parametric_var": (
                "Assumes i.i.d. normally distributed returns; check skewness/excess_kurtosis & "
                "compare against empirical CVaR."
            ),
        },
        "warnings": warnings,
    }


class AdvancedRiskMetricsService:
    """Computes validated portfolio & benchmark risk metrics for an account."""

    def __init__(self, *, settings: Settings) -> None:
        self._settings = settings
        self._intel = PortfolioIntelligenceService(settings=settings)

    def evaluate_account_risk_metrics(
        self,
        session: Session,
        account_id: uuid.UUID,
        *,
        as_of_utc: datetime | None = None,
        lookback_bars: int | None = None,
        confidence_level: Decimal = Decimal("0.95"),
        risk_free_rate: Decimal = ZERO,
        rolling_window: int = 20,
        min_observations: int = 20,
        benchmark_instrument_id: uuid.UUID | None = None,
    ) -> dict[str, object]:
        """Compute validated portfolio risk metrics strictly from observations <= as_of_utc."""
        eval_now = _ensure_utc(as_of_utc) if as_of_utc is not None else datetime.now(UTC)
        account = session.get(PortfolioAccountModel, account_id)
        if account is None:
            raise ResourceNotFoundError(f"Portfolio account '{account_id}' not found.")

        intel = self._intel.analyze_portfolio(session, account_id, as_of_utc=eval_now)
        raw_curve = intel.get("daily_equity_curve")
        eq_curve = raw_curve if isinstance(raw_curve, list) else []

        timestamps: list[datetime] = []
        equities: list[float | None] = []
        statuses: list[str] = []
        breaks_cont: list[bool] = []
        obs_dates: list[date] = []
        ts_by_local_date: dict[date, datetime] = {}
        for pt in eq_curve:
            if not isinstance(pt, dict):
                continue
            st_val = str(pt.get("status") or "UNAVAILABLE")
            d_str = pt.get("date")
            d_val = date.fromisoformat(d_str) if isinstance(d_str, str) else eval_now.date()
            ts_str = pt.get("timestamp")
            ts_val = (
                _ensure_utc(datetime.fromisoformat(ts_str))
                if isinstance(ts_str, str)
                else datetime(d_val.year, d_val.month, d_val.day, tzinfo=UTC)
            )
            eq_str = pt.get("equity")
            eq_val = (
                float(eq_str) if (st_val == "VERIFIED_EOD" and isinstance(eq_str, str)) else None
            )
            brk_val = bool(pt.get("breaks_continuity", st_val != "VERIFIED_EOD"))

            timestamps.append(ts_val)
            equities.append(eq_val)
            statuses.append(st_val)
            breaks_cont.append(brk_val)
            obs_dates.append(d_val)
            if st_val == "VERIFIED_EOD" and eq_val is not None:
                ts_by_local_date[d_val] = ts_val

        bench_rets: dict[datetime, float] | None = None
        bench_symbol: str | None = None
        bench_err: str | None = None
        if benchmark_instrument_id is not None:
            b_inst = session.get(InstrumentModel, benchmark_instrument_id)
            if b_inst is None:
                raise ResourceNotFoundError(
                    f"Benchmark instrument '{benchmark_instrument_id}' not found."
                )
            bench_symbol = f"{b_inst.exchange}:{b_inst.symbol}"
            if b_inst.currency.upper() != account.base_currency.upper():
                bench_err = (
                    f"Benchmark currency '{b_inst.currency}' differs from account base currency "
                    f"'{account.base_currency}'; Beta/Tracking Error omitted."
                )
            else:
                b_bars = list(
                    session.execute(
                        select(OhlcvBarModel)
                        .where(
                            OhlcvBarModel.instrument_id == b_inst.id,
                            OhlcvBarModel.timeframe == "1d",
                            OhlcvBarModel.bar_timestamp <= eval_now,
                        )
                        .order_by(OhlcvBarModel.bar_timestamp.asc())
                    )
                    .scalars()
                    .all()
                )
                if len(b_bars) < 2:
                    bench_err = (
                        f"Benchmark '{bench_symbol}' has fewer than 2 daily bars "
                        f"<= {eval_now.isoformat()}."
                    )
                else:
                    b_tz = ZoneInfo(b_inst.timezone)
                    bench_rets = {}
                    for i in range(1, len(b_bars)):
                        p0 = float(b_bars[i - 1].close)
                        p1 = float(b_bars[i].close)
                        if p0 > 0 and p1 > 0:
                            b_ts = _ensure_utc(b_bars[i].bar_timestamp)
                            ret = (p1 - p0) / p0
                            bench_rets[b_ts] = ret
                            b_local_date = b_ts.astimezone(b_tz).date()
                            aligned_ts = ts_by_local_date.get(b_local_date)
                            if aligned_ts is not None and aligned_ts not in bench_rets:
                                bench_rets[aligned_ts] = ret

        # If valuation_complete is False, equity-derived risk metrics fail closed.
        if not intel["valuation_complete"]:
            raw_warns = intel.get("warnings")
            intel_warns = [str(w) for w in raw_warns] if isinstance(raw_warns, list) else []
            return {
                **compute_risk_metrics_from_equity_series(
                    timestamps=[],
                    equities=[],
                    timeframe="1d",
                    confidence_level=confidence_level,
                    risk_free_rate=risk_free_rate,
                    rolling_window=rolling_window,
                    min_observations=min_observations,
                    benchmark_incompatible_reason=bench_err,
                ),
                "account_id": str(account_id),
                "as_of_utc": eval_now.isoformat(),
                "valuation_complete": False,
                "equity_series_granularity": "DAILY_END_OF_SESSION",
                "warnings": [
                    "Portfolio valuation incomplete (missing prices or foreign-currency mismatch); "
                    "risk metrics failed closed to Unavailable.",
                    *intel_warns,
                ],
            }

        metrics = compute_risk_metrics_from_equity_series(
            timestamps=timestamps,
            equities=equities,
            timeframe="1d",
            confidence_level=confidence_level,
            risk_free_rate=risk_free_rate,
            lookback_bars=lookback_bars,
            rolling_window=rolling_window,
            min_observations=min_observations,
            benchmark_returns_by_ts=bench_rets,
            benchmark_symbol=bench_symbol,
            benchmark_incompatible_reason=bench_err,
            observation_statuses=statuses,
            breaks_return_continuity=breaks_cont,
            observation_dates=obs_dates,
        )
        metrics["account_id"] = str(account_id)
        metrics["as_of_utc"] = eval_now.isoformat()
        metrics["valuation_complete"] = True
        metrics["equity_series_granularity"] = "DAILY_END_OF_SESSION"
        return metrics
