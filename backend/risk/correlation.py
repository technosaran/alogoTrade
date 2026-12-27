"""Phase 9 portfolio correlation, covariance, diversification, & hidden-concentration engine."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
import math
import uuid

import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.backtesting.metrics import compute_periods_per_year
from backend.core.config import Settings
from backend.core.exceptions import DomainValidationError, ResourceNotFoundError
from backend.core.money import ZERO, format_decimal, round_money
from backend.risk.portfolio_intelligence import PortfolioIntelligenceService
from backend.storage.models.market_data import OhlcvBarModel
from backend.storage.models.portfolio import PortfolioAccountModel


def _ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _dec_str(val: float | None) -> str | None:
    if val is None or not math.isfinite(val) or abs(val) > 1e11:
        return None
    return format_decimal(round_money(Decimal(f"{val:.12g}")))


class CorrelationDiversificationService:
    """Computes synchronized pairwise/rolling correlations, covariance, & diversification."""

    def __init__(self, *, settings: Settings) -> None:
        self._settings = settings
        self._intel = PortfolioIntelligenceService(settings=settings)

    def analyze_portfolio_correlations(
        self,
        session: Session,
        account_id: uuid.UUID,
        *,
        as_of_utc: datetime | None = None,
        timeframe: str = "1d",
        lookback_bars: int = 90,
        rolling_window: int = 20,
        min_observations: int = 20,
        correlation_threshold: Decimal = Decimal("0.70"),
    ) -> dict[str, object]:
        """Compute correlation/covariance matrices & diversification without fabrication."""
        if lookback_bars < 5 or rolling_window < 5 or min_observations < 5:
            raise DomainValidationError(
                "lookback_bars, rolling_window, and min_observations must each be >= 5."
            )
        if not (Decimal("0") < correlation_threshold < Decimal("1")):
            raise DomainValidationError("correlation_threshold must be strictly in (0, 1).")

        eval_now = _ensure_utc(as_of_utc) if as_of_utc is not None else datetime.now(UTC)
        account = session.get(PortfolioAccountModel, account_id)
        if account is None:
            raise ResourceNotFoundError(f"Portfolio account '{account_id}' not found.")

        intel = self._intel.analyze_portfolio(session, account_id, as_of_utc=eval_now)
        pos_obj = intel.get("positions")
        raw_positions = pos_obj if isinstance(pos_obj, list) else []

        if not raw_positions:
            return {
                "account_id": str(account_id),
                "as_of_utc": eval_now.isoformat(),
                "timeframe": timeframe,
                "holdings_count": 0,
                "status": "EMPTY_PORTFOLIO",
                "symbols": [],
                "instrument_ids": [],
                "correlation_matrix": [],
                "covariance_matrix_annualized": [],
                "pair_diagnostics": [],
                "high_correlation_pairs": [],
                "rolling_correlations": [],
                "correlated_exposure_pct_equity": "0.00000000",
                "diversification_ratio": None,
                "effective_uncorrelated_bets": None,
                "hidden_concentration_detected": False,
                "calendar_mismatch_pairs": [],
                "warnings": ["Portfolio has zero open positions."],
            }

        held_entries: list[dict[str, object]] = [p for p in raw_positions if isinstance(p, dict)]
        inst_ids = [uuid.UUID(str(p["instrument_id"])) for p in held_entries]
        symbols = [f"{p['exchange']}:{p['symbol']}" for p in held_entries]
        calendars = [str(p["calendar_code"]) for p in held_entries]
        timezones = [str(p["timezone"]) for p in held_entries]

        # Load historical OHLCV bars strictly <= eval_now and compute bar returns
        returns_by_inst: dict[uuid.UUID, dict[datetime, float]] = {}
        insufficient_symbols: list[str] = []
        for idx, iid in enumerate(inst_ids):
            bars = list(
                session.execute(
                    select(OhlcvBarModel)
                    .where(
                        OhlcvBarModel.instrument_id == iid,
                        OhlcvBarModel.timeframe == timeframe,
                        OhlcvBarModel.bar_timestamp <= eval_now,
                    )
                    .order_by(OhlcvBarModel.bar_timestamp.desc())
                    .limit(lookback_bars + 1)
                )
                .scalars()
                .all()
            )
            bars.reverse()
            r_map: dict[datetime, float] = {}
            for i in range(1, len(bars)):
                p0 = float(bars[i - 1].close)
                p1 = float(bars[i].close)
                if p0 > 0 and p1 > 0:
                    ret = (p1 - p0) / p0
                    if math.isfinite(ret):
                        r_map[_ensure_utc(bars[i].bar_timestamp)] = ret
            if len(r_map) < min_observations:
                insufficient_symbols.append(symbols[idx])
            returns_by_inst[iid] = r_map

        warnings: list[str] = []
        if insufficient_symbols:
            warnings.append(
                f"Holdings {insufficient_symbols} have fewer than {min_observations} return "
                f"observations ({timeframe}) <= {eval_now.isoformat()}."
            )

        n = len(inst_ids)
        corr_mat: list[list[str | None]] = [
            ["1.00000000" if i == j else None for j in range(n)] for i in range(n)
        ]
        pair_diagnostics: list[dict[str, object]] = []
        high_corr_pairs: list[dict[str, object]] = []
        rolling_corrs: list[dict[str, object]] = []
        calendar_mismatch_pairs: list[str] = []
        high_corr_indices: set[int] = set()
        thresh_f = float(correlation_threshold)

        for i in range(n):
            for j in range(i + 1, n):
                pair_label = f"{symbols[i]} / {symbols[j]}"
                cal_compatible = (calendars[i] == calendars[j]) and (timezones[i] == timezones[j])
                if not cal_compatible:
                    calendar_mismatch_pairs.append(
                        f"{pair_label} ({calendars[i]}/{timezones[i]} vs "
                        f"{calendars[j]}/{timezones[j]})"
                    )
                    pair_diagnostics.append(
                        {
                            "pair": pair_label,
                            "instrument_a": str(inst_ids[i]),
                            "instrument_b": str(inst_ids[j]),
                            "observation_count": 0,
                            "start_utc": None,
                            "end_utc": None,
                            "correlation": None,
                            "status": "CALENDAR_MISMATCH",
                        }
                    )
                    continue

                map_a = returns_by_inst[inst_ids[i]]
                map_b = returns_by_inst[inst_ids[j]]
                common_ts = sorted(set(map_a.keys()) & set(map_b.keys()))
                if len(common_ts) < min_observations:
                    pair_diagnostics.append(
                        {
                            "pair": pair_label,
                            "instrument_a": str(inst_ids[i]),
                            "instrument_b": str(inst_ids[j]),
                            "observation_count": len(common_ts),
                            "start_utc": common_ts[0].isoformat() if common_ts else None,
                            "end_utc": common_ts[-1].isoformat() if common_ts else None,
                            "correlation": None,
                            "status": "INSUFFICIENT_OBSERVATIONS",
                        }
                    )
                    continue

                vec_a = np.asarray([map_a[t] for t in common_ts], dtype=float)
                vec_b = np.asarray([map_b[t] for t in common_ts], dtype=float)
                std_a = float(np.std(vec_a, ddof=1))
                std_b = float(np.std(vec_b, ddof=1))
                if std_a <= 1e-12 or std_b <= 1e-12:
                    pair_diagnostics.append(
                        {
                            "pair": pair_label,
                            "instrument_a": str(inst_ids[i]),
                            "instrument_b": str(inst_ids[j]),
                            "observation_count": len(common_ts),
                            "start_utc": common_ts[0].isoformat(),
                            "end_utc": common_ts[-1].isoformat(),
                            "correlation": None,
                            "status": "ZERO_VARIANCE",
                        }
                    )
                    continue

                c_val = float(np.corrcoef(vec_a, vec_b)[0, 1])
                c_val = max(-1.0, min(1.0, c_val))
                c_str = _dec_str(c_val)
                corr_mat[i][j] = c_str
                corr_mat[j][i] = c_str
                pair_diagnostics.append(
                    {
                        "pair": pair_label,
                        "instrument_a": str(inst_ids[i]),
                        "instrument_b": str(inst_ids[j]),
                        "observation_count": len(common_ts),
                        "start_utc": common_ts[0].isoformat(),
                        "end_utc": common_ts[-1].isoformat(),
                        "correlation": c_str,
                        "status": "VALID",
                    }
                )
                if abs(c_val) >= thresh_f:
                    high_corr_indices.add(i)
                    high_corr_indices.add(j)
                    high_corr_pairs.append(
                        {
                            "pair": pair_label,
                            "correlation": c_str,
                            "observation_count": len(common_ts),
                        }
                    )

                if len(common_ts) >= rolling_window:
                    series_pts: list[dict[str, object]] = []
                    for end_k in range(rolling_window, len(common_ts) + 1):
                        wa = vec_a[end_k - rolling_window : end_k]
                        wb = vec_b[end_k - rolling_window : end_k]
                        sa = float(np.std(wa, ddof=1))
                        sb = float(np.std(wb, ddof=1))
                        rc = (
                            max(-1.0, min(1.0, float(np.corrcoef(wa, wb)[0, 1])))
                            if sa > 1e-12 and sb > 1e-12
                            else None
                        )
                        series_pts.append(
                            {
                                "timestamp": common_ts[end_k - 1].isoformat(),
                                "correlation": _dec_str(rc),
                            }
                        )
                    rolling_corrs.append({"pair": pair_label, "series": series_pts[-120:]})

        if calendar_mismatch_pairs:
            warnings.append(
                f"Skipped pairwise correlation across incompatible trading calendars/timezones: "
                f"{calendar_mismatch_pairs}."
            )

        # Synchronized covariance & diversification ratio (common intersection & >=2 holdings)
        cov_ann_mat: list[list[str | None]] = []
        div_ratio_str: str | None = None
        eff_bets_str: str | None = None
        hidden_concentration = False
        correlated_exp_pct: Decimal | None = ZERO

        if high_corr_indices:
            if intel["valuation_complete"]:
                corr_sum = sum(
                    (
                        Decimal(str(held_entries[idx]["weight_pct_equity"] or "0"))
                        for idx in high_corr_indices
                    ),
                    ZERO,
                )
                correlated_exp_pct = round_money(corr_sum)
            else:
                correlated_exp_pct = None
        elif not intel["valuation_complete"]:
            correlated_exp_pct = None

        common_all_ts = sorted(
            set.intersection(*(set(returns_by_inst[iid].keys()) for iid in inst_ids))
        )
        cal_all_same = len(set(zip(calendars, timezones, strict=True))) == 1
        ppy_pair = compute_periods_per_year(timeframe)
        cov_scale = float(ppy_pair[0]) if ppy_pair is not None else 1.0

        if (
            n >= 2
            and cal_all_same
            and len(common_all_ts) >= min_observations
            and intel["valuation_complete"]
        ):
            ret_mat = np.asarray(
                [[returns_by_inst[iid][t] for iid in inst_ids] for t in common_all_ts],
                dtype=float,
            )
            cov_raw = np.cov(ret_mat, rowvar=False, ddof=1)
            cov_sym = 0.5 * (cov_raw + cov_raw.T) * cov_scale
            cov_ann_mat = [[_dec_str(float(cov_sym[r, c])) for c in range(n)] for r in range(n)]
            weights_inv = np.asarray(
                [
                    float(str(held_entries[i].get("weight_pct_invested") or "0")) / 100.0
                    for i in range(n)
                ],
                dtype=np.float64,
            )
            w_sum = float(np.sum(weights_inv))
            if w_sum > 0.0:
                norm_w = weights_inv / w_sum
                ind_vols = np.sqrt(np.maximum(0.0, np.diag(cov_sym)))
                port_var = max(0.0, float(norm_w @ cov_sym @ norm_w))
                port_vol = math.sqrt(port_var)
                if port_vol > 1e-12:
                    weighted_vol = float(np.sum(norm_w * ind_vols))
                    div_ratio = weighted_vol / port_vol
                    div_ratio_str = _dec_str(div_ratio)
                    # PCA / eigen-entropy effective independent risk bets over correlation matrix
                    valid_stds = ind_vols > 1e-12
                    if np.all(valid_stds):
                        full_corr = np.corrcoef(ret_mat, rowvar=False)
                        eigs = np.maximum(0.0, np.linalg.eigvalsh(full_corr))
                        eig_sum = float(np.sum(eigs))
                        if eig_sum > 0:
                            p_eig = eigs / eig_sum
                            hhi_eig = float(np.sum(p_eig**2))
                            if hhi_eig > 0:
                                eff_bets = 1.0 / hhi_eig
                                eff_bets_str = _dec_str(eff_bets)
                                if n >= 3 and (div_ratio < 1.15 or eff_bets < (0.5 * n)):
                                    hidden_concentration = True
                                    warnings.append(
                                        f"Hidden correlation concentration: {n} nominal "
                                        f"holdings collapse to {eff_bets:.2f} effective "
                                        f"bets (diversification ratio={div_ratio:.2f})."
                                    )
        elif n == 1:
            warnings.append("Single held position; pairwise correlation requires >= 2 holdings.")

        status = "OK"
        if n == 1:
            status = "SINGLE_HOLDING"
        elif high_corr_pairs or hidden_concentration:
            status = "CONCENTRATED_CORRELATION"
        elif any(d["status"] != "VALID" for d in pair_diagnostics):
            status = "PARTIAL_OR_UNAVAILABLE"

        return {
            "account_id": str(account_id),
            "as_of_utc": eval_now.isoformat(),
            "timeframe": timeframe,
            "lookback_bars": lookback_bars,
            "rolling_window": rolling_window,
            "min_observations": min_observations,
            "correlation_threshold": format_decimal(correlation_threshold),
            "holdings_count": n,
            "synchronized_all_observations": len(common_all_ts),
            "evaluation_start_utc": common_all_ts[0].isoformat() if common_all_ts else None,
            "evaluation_end_utc": common_all_ts[-1].isoformat() if common_all_ts else None,
            "status": status,
            "symbols": symbols,
            "instrument_ids": [str(i) for i in inst_ids],
            "correlation_matrix": corr_mat,
            "covariance_matrix_annualized": cov_ann_mat,
            "pair_diagnostics": pair_diagnostics,
            "high_correlation_pairs": high_corr_pairs,
            "rolling_correlations": rolling_corrs,
            "correlated_exposure_pct_equity": (
                format_decimal(correlated_exp_pct) if correlated_exp_pct is not None else None
            ),
            "diversification_ratio": div_ratio_str,
            "effective_uncorrelated_bets": eff_bets_str,
            "hidden_concentration_detected": hidden_concentration,
            "calendar_mismatch_pairs": calendar_mismatch_pairs,
            "warnings": warnings,
        }
