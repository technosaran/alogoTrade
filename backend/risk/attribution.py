"""Phase 9 portfolio risk attribution (volatility MRC/CC, drawdown, sector, correlation)."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
import math
import uuid

import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.core.config import Settings
from backend.core.exceptions import ResourceNotFoundError
from backend.core.money import ZERO, format_decimal, round_money
from backend.risk.advanced_metrics import AdvancedRiskMetricsService
from backend.risk.correlation import CorrelationDiversificationService
from backend.risk.portfolio_intelligence import PortfolioIntelligenceService
from backend.storage.models.market_data import OhlcvBarModel
from backend.storage.models.portfolio import PortfolioAccountModel
from backend.storage.models.portfolio_risk import StressScenarioRunModel

_PCT_HUNDRED = Decimal("100")


def _ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _dec_str(val: float | None) -> str | None:
    if val is None or not math.isfinite(val) or abs(val) > 1e11:
        return None
    return format_decimal(round_money(Decimal(f"{val:.12g}")))


class RiskAttributionService:
    """Computes component volatility, drawdown, sector concentration, & correlation attribution."""

    def __init__(self, *, settings: Settings) -> None:
        self._settings = settings
        self._intel = PortfolioIntelligenceService(settings=settings)
        self._metrics = AdvancedRiskMetricsService(settings=settings)
        self._corr = CorrelationDiversificationService(settings=settings)

    def analyze_attribution(
        self,
        session: Session,
        account_id: uuid.UUID,
        *,
        as_of_utc: datetime | None = None,
        lookback_bars: int = 90,
        min_observations: int = 20,
    ) -> dict[str, object]:
        """Compute full Euler risk decomposition, drawdown drivers, & correlation benefit."""
        eval_now = _ensure_utc(as_of_utc) if as_of_utc is not None else datetime.now(UTC)
        account = session.get(PortfolioAccountModel, account_id)
        if account is None:
            raise ResourceNotFoundError(f"Portfolio account '{account_id}' not found.")

        intel = self._intel.analyze_portfolio(session, account_id, as_of_utc=eval_now)
        metrics = self._metrics.evaluate_account_risk_metrics(
            session,
            account_id,
            as_of_utc=eval_now,
            lookback_bars=lookback_bars,
            min_observations=min_observations,
        )
        corr = self._corr.analyze_portfolio_correlations(
            session,
            account_id,
            as_of_utc=eval_now,
            lookback_bars=lookback_bars,
            min_observations=min_observations,
        )

        raw_pos = intel.get("positions")
        positions = raw_pos if isinstance(raw_pos, list) else []
        warnings: list[str] = []

        # 1. Marginal & Component Volatility Attribution (Euler decomposition over invested weights)
        volatility_attribution: list[dict[str, object]] = []
        correlation_impact: dict[str, object] = {
            "status": "UNAVAILABLE",
            "standalone_weighted_volatility_pct": None,
            "correlated_portfolio_volatility_pct": None,
            "uncorrelated_diagonal_volatility_pct": None,
            "diversification_benefit_pct": None,
        }

        cov_raw_list = corr.get("covariance_matrix_annualized")
        symbols_list = corr.get("symbols")
        if (
            isinstance(cov_raw_list, list)
            and cov_raw_list
            and isinstance(symbols_list, list)
            and len(cov_raw_list) == len(positions)
            and intel["valuation_complete"]
        ):
            cov_ann = np.asarray(
                [[float(cell) for cell in row] for row in cov_raw_list if isinstance(row, list)],
                dtype=float,
            )
            w_inv = np.asarray(
                [
                    float(p.get("weight_pct_invested") or "0") / 100.0
                    for p in positions
                    if isinstance(p, dict)
                ],
                dtype=float,
            )
            w_sum = float(np.sum(w_inv))
            if w_sum > 0 and cov_ann.shape == (len(positions), len(positions)):
                w_inv = w_inv / w_sum
                port_var = max(0.0, float(w_inv @ cov_ann @ w_inv))
                port_vol = math.sqrt(port_var)
                ind_vols = np.sqrt(np.maximum(0.0, np.diag(cov_ann)))
                standalone_vol = float(np.sum(w_inv * ind_vols))
                uncorr_vol = math.sqrt(max(0.0, float(np.sum((w_inv * ind_vols) ** 2))))

                if port_vol > 1e-12:
                    mrc = (cov_ann @ w_inv) / port_vol
                    cc = w_inv * mrc
                    div_benefit = (
                        ((standalone_vol - port_vol) / standalone_vol) * 100.0
                        if standalone_vol > 1e-12
                        else 0.0
                    )
                    correlation_impact = {
                        "status": "AVAILABLE",
                        "standalone_weighted_volatility_pct": _dec_str(standalone_vol * 100.0),
                        "correlated_portfolio_volatility_pct": _dec_str(port_vol * 100.0),
                        "uncorrelated_diagonal_volatility_pct": _dec_str(uncorr_vol * 100.0),
                        "diversification_benefit_pct": _dec_str(div_benefit),
                    }
                    for i, p in enumerate(positions):
                        if not isinstance(p, dict):
                            continue
                        volatility_attribution.append(
                            {
                                "instrument_id": str(p["instrument_id"]),
                                "symbol": f"{p['exchange']}:{p['symbol']}",
                                "weight_pct_invested": p.get("weight_pct_invested"),
                                "standalone_volatility_pct": _dec_str(float(ind_vols[i]) * 100.0),
                                "marginal_risk_contribution_pct": _dec_str(float(mrc[i]) * 100.0),
                                "component_volatility_pct": _dec_str(float(cc[i]) * 100.0),
                                "volatility_contribution_share_pct": _dec_str(
                                    (float(cc[i]) / port_vol) * 100.0
                                ),
                            }
                        )
                    volatility_attribution.sort(
                        key=lambda r: float(str(r["component_volatility_pct"] or "0")),
                        reverse=True,
                    )
        elif len(positions) == 1 and intel["valuation_complete"]:
            # Single holding: component volatility equals 100% of invested volatility
            ann_vol_str = metrics.get("annualized_volatility_pct")
            p0 = positions[0]
            if isinstance(p0, dict) and isinstance(ann_vol_str, str):
                volatility_attribution.append(
                    {
                        "instrument_id": str(p0["instrument_id"]),
                        "symbol": f"{p0['exchange']}:{p0['symbol']}",
                        "weight_pct_invested": p0.get("weight_pct_invested"),
                        "standalone_volatility_pct": ann_vol_str,
                        "marginal_risk_contribution_pct": ann_vol_str,
                        "component_volatility_pct": ann_vol_str,
                        "volatility_contribution_share_pct": "100.00000000",
                    }
                )
        elif len(positions) > 0:
            warnings.append(
                "Component volatility attribution unavailable (insufficient synchronized return "
                "overlap or incompatible calendars across held instruments)."
            )

        # 2. Sector concentration attribution (share of equity & HHI contribution)
        sector_attribution: list[dict[str, object]] = []
        raw_sectors = intel.get("allocation_by_sector")
        sector_rows = raw_sectors if isinstance(raw_sectors, list) else []
        sec_weights = [
            Decimal(str(r["weight_pct_invested"] or "0")) / _PCT_HUNDRED
            for r in sector_rows
            if isinstance(r, dict) and isinstance(r.get("weight_pct_invested"), str)
        ]
        sec_hhi = sum((w * w for w in sec_weights), ZERO)
        for r in sector_rows:
            if not isinstance(r, dict):
                continue
            w_inv_s = r.get("weight_pct_invested")
            hhi_share = (
                round_money(
                    (((Decimal(str(w_inv_s)) / _PCT_HUNDRED) ** 2) / sec_hhi) * _PCT_HUNDRED
                )
                if isinstance(w_inv_s, str) and sec_hhi > ZERO
                else None
            )
            sector_attribution.append(
                {
                    "sector": r.get("group"),
                    "instruments_count": r.get("instruments_count"),
                    "weight_pct_equity": r.get("weight_pct_equity"),
                    "weight_pct_invested": w_inv_s,
                    "concentration_hhi_share_pct": (
                        format_decimal(hhi_share) if hhi_share is not None else None
                    ),
                }
            )

        # 3. Drawdown attribution (held positions move between portfolio peak and trough timestamps)
        drawdown_attribution: list[dict[str, object]] = []
        peak_ts_str = metrics.get("peak_timestamp")
        trough_ts_str = metrics.get("trough_timestamp")
        if (
            isinstance(peak_ts_str, str)
            and isinstance(trough_ts_str, str)
            and intel["valuation_complete"]
        ):
            peak_ts = _ensure_utc(datetime.fromisoformat(peak_ts_str))
            trough_ts = _ensure_utc(datetime.fromisoformat(trough_ts_str))
            for p in positions:
                if not isinstance(p, dict):
                    continue
                iid = uuid.UUID(str(p["instrument_id"]))
                qty = Decimal(str(p["quantity"]))
                bar_at_peak = (
                    session.execute(
                        select(OhlcvBarModel)
                        .where(
                            OhlcvBarModel.instrument_id == iid,
                            OhlcvBarModel.bar_timestamp <= peak_ts,
                        )
                        .order_by(OhlcvBarModel.bar_timestamp.desc())
                        .limit(1)
                    )
                    .scalars()
                    .first()
                )
                bar_at_trough = (
                    session.execute(
                        select(OhlcvBarModel)
                        .where(
                            OhlcvBarModel.instrument_id == iid,
                            OhlcvBarModel.bar_timestamp <= trough_ts,
                        )
                        .order_by(OhlcvBarModel.bar_timestamp.desc())
                        .limit(1)
                    )
                    .scalars()
                    .first()
                )
                if (
                    bar_at_peak is not None
                    and bar_at_trough is not None
                    and bar_at_peak.close > ZERO
                ):
                    move_pct = round_money(
                        ((bar_at_trough.close - bar_at_peak.close) / bar_at_peak.close)
                        * _PCT_HUNDRED
                    )
                    est_dd_pnl = round_money(qty * (bar_at_trough.close - bar_at_peak.close))
                    drawdown_attribution.append(
                        {
                            "instrument_id": str(iid),
                            "symbol": f"{p['exchange']}:{p['symbol']}",
                            "peak_price": format_decimal(bar_at_peak.close),
                            "trough_price": format_decimal(bar_at_trough.close),
                            "peak_to_trough_move_pct": format_decimal(move_pct),
                            "estimated_drawdown_pnl": format_decimal(est_dd_pnl),
                        }
                    )
            drawdown_attribution.sort(
                key=lambda item: float(str(item["estimated_drawdown_pnl"] or "0"))
            )

        # 4. Latest Stress Scenario Loss Attribution (if a scenario run exists)
        latest_scen = (
            session.execute(
                select(StressScenarioRunModel)
                .where(StressScenarioRunModel.account_id == account_id)
                .order_by(StressScenarioRunModel.created_at.desc())
                .limit(1)
            )
            .scalars()
            .first()
        )
        scenario_loss_attribution: dict[str, object] | None = None
        if latest_scen is not None and isinstance(latest_scen.result_json, dict):
            scenario_loss_attribution = {
                "run_id": str(latest_scen.id),
                "scenario_name": latest_scen.scenario_name,
                "scenario_kind": latest_scen.scenario_kind,
                "estimated_pnl_impact": (
                    format_decimal(latest_scen.estimated_pnl_impact)
                    if latest_scen.estimated_pnl_impact is not None
                    else None
                ),
                "instrument_contributions": latest_scen.result_json.get(
                    "instrument_contributions", []
                ),
            }

        return {
            "account_id": str(account_id),
            "as_of_utc": eval_now.isoformat(),
            "volatility_attribution": volatility_attribution,
            "drawdown_attribution": drawdown_attribution,
            "sector_concentration_attribution": sector_attribution,
            "scenario_loss_attribution": scenario_loss_attribution,
            "correlation_impact": correlation_impact,
            "rolling_risk_trends": metrics.get("rolling_metrics", []),
            "limitations": [
                "Euler marginal/component volatility assumes linear return covariance over "
                "synchronized timestamps and omits non-linear option gamma or tail dependence.",
                "Drawdown attribution approximates contribution using current holding quantities "
                "across observed peak-to-trough bars and may omit intraday intra-bar turnover.",
                "Unclassified instruments without explicit sector metadata are grouped as "
                "UNCLASSIFIED rather than inferred.",
            ],
            "warnings": warnings,
        }
