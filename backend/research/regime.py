"""Strictly causal Phase 7 market regime classification and strategy attribution."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
import math
import uuid

import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.backtesting.engine import BacktestingEngine, BacktestRiskConfig, CorporateActionSpec
from backend.backtesting.metrics import compute_periods_per_year
from backend.core.config import Settings, get_settings
from backend.core.domain import MarketBar
from backend.core.exceptions import DomainValidationError, ResourceNotFoundError
from backend.core.money import format_decimal, round_money
from backend.monitoring.audit import AuditService
from backend.research.context_loader import (
    ResearchConcurrencyGuard,
    load_simulation_context,
    serialize_json_value,
)
from backend.research.indicators import rolling_volatility
from backend.storage.models.phase5_research import ResearchExperimentModel, RobustnessResultModel
from backend.storage.models.research import (
    BacktestEquityPointModel,
    BacktestRunModel,
    BacktestTradeModel,
)
from backend.strategies.registry import StrategyRegistry

MIN_REGIME_SAMPLE_BARS = 15


@dataclass(frozen=True, slots=True)
class CausalRegimeBarLabel:
    """Point-in-time market regime classifications computed strictly from bars [0..t]."""

    bar_index: int
    timestamp: datetime
    trend_regime: str  # WARMUP | TRENDING_UP | TRENDING_DOWN | SIDEWAYS
    trend_bucket: str  # WARMUP | TRENDING | SIDEWAYS
    volatility_regime: str  # WARMUP | HIGH_VOLATILITY | LOW_VOLATILITY
    composite_regime: str
    adx: float | None
    efficiency_ratio: float | None
    realized_vol: float | None


def classify_market_regimes(
    bars: Sequence[MarketBar],
    *,
    trend_window: int = 14,
    vol_window: int = 14,
    vol_lookback: int = 60,
    adx_threshold: float = 22.0,
    efficiency_threshold: float = 0.35,
) -> list[CausalRegimeBarLabel]:
    """Classify each bar causally into trend and volatility regimes using only bars [0..t]."""
    if trend_window < 3 or trend_window > 100:
        raise DomainValidationError("trend_window must be in [3, 100].")
    if vol_window < 3 or vol_window > 100:
        raise DomainValidationError("vol_window must be in [3, 100].")
    if vol_lookback < vol_window or vol_lookback > 1000:
        raise DomainValidationError("vol_lookback must be in [vol_window, 1000].")
    if not (5.0 <= adx_threshold <= 60.0):
        raise DomainValidationError("adx_threshold must be in [5, 60].")
    if not (0.05 <= efficiency_threshold <= 0.95):
        raise DomainValidationError("efficiency_threshold must be in [0.05, 0.95].")

    n = len(bars)
    if n == 0:
        return []

    closes = [b.close for b in bars]
    closes_f = [float(b.close) for b in bars]
    highs_f = [float(b.high) for b in bars]
    lows_f = [float(b.low) for b in bars]

    vol_series = rolling_volatility(closes, vol_window)
    vols_f = [float(v) if v is not None else None for v in vol_series]

    # Causal Wilder DM/TR -> +DI, -DI, ADX (strictly recursive up to bar t)
    tr_list = [0.0] * n
    plus_dm = [0.0] * n
    minus_dm = [0.0] * n
    for t in range(1, n):
        up_move = highs_f[t] - highs_f[t - 1]
        down_move = lows_f[t - 1] - lows_f[t]
        plus_dm[t] = up_move if (up_move > down_move and up_move > 0.0) else 0.0
        minus_dm[t] = down_move if (down_move > up_move and down_move > 0.0) else 0.0
        tr_list[t] = max(
            highs_f[t] - lows_f[t],
            abs(highs_f[t] - closes_f[t - 1]),
            abs(lows_f[t] - closes_f[t - 1]),
        )

    adx_vals: list[float | None] = [None] * n
    plus_di_vals: list[float | None] = [None] * n
    minus_di_vals: list[float | None] = [None] * n
    if n > trend_window * 2:
        tr_s = sum(tr_list[1 : trend_window + 1])
        pdm_s = sum(plus_dm[1 : trend_window + 1])
        mdm_s = sum(minus_dm[1 : trend_window + 1])
        dx_history: list[float] = []
        w_f = float(trend_window)
        for t in range(trend_window, n):
            if t > trend_window:
                tr_s = tr_s - (tr_s / w_f) + tr_list[t]
                pdm_s = pdm_s - (pdm_s / w_f) + plus_dm[t]
                mdm_s = mdm_s - (mdm_s / w_f) + minus_dm[t]
            if tr_s > 1e-12:
                pdi = 100.0 * (pdm_s / tr_s)
                mdi = 100.0 * (mdm_s / tr_s)
            else:
                pdi = 0.0
                mdi = 0.0
            plus_di_vals[t] = pdi
            minus_di_vals[t] = mdi
            di_sum = pdi + mdi
            dx = 100.0 * abs(pdi - mdi) / di_sum if di_sum > 1e-12 else 0.0
            dx_history.append(dx)
            if len(dx_history) == trend_window:
                adx_vals[t] = sum(dx_history) / w_f
            elif len(dx_history) > trend_window and adx_vals[t - 1] is not None:
                prev_adx = adx_vals[t - 1]
                if prev_adx is not None:
                    adx_vals[t] = ((prev_adx * (w_f - 1.0)) + dx) / w_f

    min_vol_hist = max(5, vol_window // 2)
    labels: list[CausalRegimeBarLabel] = []
    valid_vol_history: list[float] = []

    for t in range(n):
        er_t: float | None = None
        if t >= trend_window:
            net_move = abs(closes_f[t] - closes_f[t - trend_window])
            path_len = sum(
                abs(closes_f[k] - closes_f[k - 1]) for k in range(t - trend_window + 1, t + 1)
            )
            er_t = (net_move / path_len) if path_len > 1e-12 else 0.0

        adx_t = adx_vals[t]
        pdi_t = plus_di_vals[t]
        mdi_t = minus_di_vals[t]
        if er_t is None or (adx_t is None and t < trend_window * 2):
            trend_regime = "WARMUP"
            trend_bucket = "WARMUP"
        else:
            is_trending = (adx_t is not None and adx_t >= adx_threshold) or (
                er_t >= efficiency_threshold
            )
            if is_trending:
                if pdi_t is not None and mdi_t is not None and abs(pdi_t - mdi_t) > 1e-9:
                    trend_regime = "TRENDING_UP" if pdi_t > mdi_t else "TRENDING_DOWN"
                else:
                    slope_up = closes_f[t] >= closes_f[max(0, t - trend_window)]
                    trend_regime = "TRENDING_UP" if slope_up else "TRENDING_DOWN"
                trend_bucket = "TRENDING"
            else:
                trend_regime = "SIDEWAYS"
                trend_bucket = "SIDEWAYS"

        vol_t = vols_f[t]
        if vol_t is not None and math.isfinite(vol_t):
            valid_vol_history.append(vol_t)
        if vol_t is None or len(valid_vol_history) < min_vol_hist:
            vol_regime = "WARMUP"
        else:
            trailing_vols = valid_vol_history[-vol_lookback:]
            causal_median_vol = float(np.median(np.asarray(trailing_vols, dtype=float)))
            vol_regime = "HIGH_VOLATILITY" if vol_t > causal_median_vol else "LOW_VOLATILITY"

        if trend_bucket == "WARMUP" or vol_regime == "WARMUP":
            composite = "WARMUP"
        else:
            vol_short = "HIGH_VOL" if vol_regime == "HIGH_VOLATILITY" else "LOW_VOL"
            composite = f"{trend_bucket}_{vol_short}"

        labels.append(
            CausalRegimeBarLabel(
                bar_index=t,
                timestamp=bars[t].timestamp,
                trend_regime=trend_regime,
                trend_bucket=trend_bucket,
                volatility_regime=vol_regime,
                composite_regime=composite,
                adx=adx_t,
                efficiency_ratio=er_t,
                realized_vol=vol_t,
            )
        )
    return labels


def _compute_regime_bucket_stats(
    *,
    regime_name: str,
    bar_indices: list[int],
    total_bars: int,
    bar_returns_by_idx: dict[int, float],
    trades_in_regime: list[float],
    total_net_pnl: float,
    periods_per_year: float | None,
) -> dict[str, object]:
    """Compute exact return, Sharpe, drawdown, trade stats, and sample warnings per regime."""
    cnt = len(bar_indices)
    time_share = (float(cnt) / float(total_bars)) * 100.0 if total_bars > 0 else 0.0
    rets = [bar_returns_by_idx[idx] for idx in bar_indices if idx in bar_returns_by_idx]

    if rets:
        arr = np.asarray(rets, dtype=float)
        clipped = np.clip(1.0 + arr, 1e-6, None)
        eq_curve = np.concatenate([np.array([1.0]), np.cumprod(clipped)])
        cum_ret_pct = (eq_curve[-1] - 1.0) * 100.0
        mean_bar_ret_pct = float(np.mean(arr)) * 100.0
        peaks = np.maximum.accumulate(eq_curve)
        dds = np.where(peaks > 0.0, (peaks - eq_curve) / peaks, 0.0)
        max_dd_pct = float(np.max(dds)) * 100.0
    else:
        cum_ret_pct = 0.0
        mean_bar_ret_pct = 0.0
        max_dd_pct = 0.0

    ann_ret_str = "Unavailable"
    sharpe_str = "Unavailable"
    if len(rets) >= 5 and periods_per_year is not None and periods_per_year > 0.0:
        arr = np.asarray(rets, dtype=float)
        std = float(np.std(arr, ddof=1))
        if std > 1e-12:
            sharpe_v = (float(np.mean(arr)) / std) * math.sqrt(periods_per_year)
            sharpe_str = format_decimal(round_money(Decimal(str(sharpe_v))))
        comp_growth = float(np.prod(np.clip(1.0 + arr, 1e-6, None)))
        if comp_growth > 0.0:
            years = float(len(rets)) / periods_per_year
            if years >= (5.0 / periods_per_year):
                ann_ret = (comp_growth ** (1.0 / years)) - 1.0
                if math.isfinite(ann_ret) and abs(ann_ret) < 1e6:
                    ann_ret_str = format_decimal(round_money(Decimal(str(ann_ret * 100.0))))

    n_trades = len(trades_in_regime)
    net_pnl = float(sum(trades_in_regime))
    wins = [x for x in trades_in_regime if x > 0.0]
    losses = [-x for x in trades_in_regime if x < 0.0]
    win_rate_str = (
        format_decimal(round_money(Decimal(str((len(wins) / n_trades) * 100.0))))
        if n_trades > 0
        else "Unavailable"
    )
    if losses:
        pf_str = format_decimal(round_money(Decimal(str(sum(wins) / sum(losses)))))
    else:
        pf_str = "Unavailable"
    profit_share_str = (
        format_decimal(round_money(Decimal(str((net_pnl / total_net_pnl) * 100.0))))
        if abs(total_net_pnl) > 1e-9
        else "Unavailable"
    )

    sufficient = cnt >= MIN_REGIME_SAMPLE_BARS
    bucket_warnings: list[str] = []
    if not sufficient:
        bucket_warnings.append(
            f"Regime '{regime_name}' has only {cnt} bars (< {MIN_REGIME_SAMPLE_BARS} minimum "
            "recommended); statistics carry high sampling uncertainty."
        )
    if cnt >= MIN_REGIME_SAMPLE_BARS and n_trades == 0:
        bucket_warnings.append(
            f"Zero closed trades initiated during '{regime_name}' across {cnt} bars."
        )

    return {
        "regime": regime_name,
        "bars_count": cnt,
        "return_observations": len(rets),
        "time_share_pct": format_decimal(round_money(Decimal(str(time_share)))),
        "cumulative_return_pct": format_decimal(round_money(Decimal(str(cum_ret_pct))))
        if rets
        else "Unavailable",
        "mean_bar_return_pct": format_decimal(round_money(Decimal(str(mean_bar_ret_pct))))
        if rets
        else "Unavailable",
        "annualized_return_pct": ann_ret_str,
        "sharpe_ratio": sharpe_str,
        "max_drawdown_pct": format_decimal(round_money(Decimal(str(max_dd_pct))))
        if rets
        else "Unavailable",
        "trades_count": n_trades,
        "win_rate_pct": win_rate_str,
        "profit_factor": pf_str,
        "net_pnl": format_decimal(round_money(Decimal(str(net_pnl)))),
        "profit_share_pct": profit_share_str,
        "sufficient_sample": sufficient,
        "warnings": bucket_warnings,
    }


def _compute_transition_summary(seq: list[str]) -> dict[str, object]:
    """Compute regime episode counts, mean duration, and transition probabilities."""
    if not seq:
        return {"episodes_count": 0, "average_episode_bars": "Unavailable", "transitions": {}}
    transitions: dict[str, dict[str, int]] = {}
    episodes = 1
    for i in range(1, len(seq)):
        prev_s = seq[i - 1]
        cur_s = seq[i]
        if cur_s != prev_s:
            episodes += 1
        row = transitions.setdefault(prev_s, {})
        row[cur_s] = row.get(cur_s, 0) + 1
    return {
        "episodes_count": episodes,
        "average_episode_bars": format_decimal(
            round_money(Decimal(str(float(len(seq)) / float(episodes))))
        ),
        "transition_counts": transitions,
    }


class MarketRegimeService:
    """Computes causal market regime attribution and persists diagnostic experiments."""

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

    def analyze_regimes(
        self,
        session: Session,
        *,
        name: str,
        backtest_run_id: uuid.UUID | None = None,
        dataset_id: uuid.UUID | None = None,
        strategy_id: str | None = None,
        strategy_params: dict[str, object] | None = None,
        trend_window: int = 14,
        vol_window: int = 14,
        vol_lookback: int = 60,
        adx_threshold: Decimal = Decimal("22"),
        efficiency_threshold: Decimal = Decimal("0.35"),
        initial_capital: Decimal = Decimal("100000.00"),
        slippage_bps: Decimal = Decimal("5"),
        gap_policy: str = "REJECT_INCOMPLETE",
        fee_schedule_code: str | None = None,
        corporate_actions: Sequence[CorporateActionSpec] = (),
        risk_config: BacktestRiskConfig | None = None,
        request_id: str = "regime-analysis",
        _internal_substep: bool = False,
    ) -> tuple[ResearchExperimentModel, RobustnessResultModel]:
        """Run causal market regime analysis from a backtest run or dataset+strategy."""
        loaded_run: BacktestRunModel | None = None
        run_adj_mode = "DATASET_DEFAULT"
        run_ca_policy = "VERIFIED_ONLY"
        run_inc_div = False
        run_cutoff_mode = "POINT_IN_TIME"
        run_cutoff_date: date | None = None
        run_rights_pol: str | None = None
        run_rights_sale_px: Decimal | None = None
        if backtest_run_id is not None:
            loaded_run = session.get(BacktestRunModel, backtest_run_id)
            if loaded_run is None:
                raise ResourceNotFoundError(f"Backtest run '{backtest_run_id}' not found.")
            target_dataset_id = loaded_run.dataset_id
            target_strategy_id = loaded_run.strategy_id
            target_strategy_ver = loaded_run.strategy_version
            eff_gap_policy = loaded_run.gap_policy
            eff_start = loaded_run.start_timestamp
            eff_end = loaded_run.end_timestamp
            raw_prov = (loaded_run.assumptions or {}).get("ca_adjustment_provenance")
            if isinstance(raw_prov, dict):
                run_adj_mode = str(raw_prov.get("adjustment_mode", "DATASET_DEFAULT"))
                run_ca_policy = str(raw_prov.get("eligibility_policy", "VERIFIED_ONLY"))
                run_inc_div = bool(raw_prov.get("include_dividends", False))
                run_cutoff_mode = str(raw_prov.get("ca_cutoff_mode", "POINT_IN_TIME"))
                raw_cd = raw_prov.get("ca_cutoff_date")
                if raw_cd:
                    run_cutoff_date = date.fromisoformat(str(raw_cd))
                raw_rp = raw_prov.get("rights_entitlement_policy")
                if isinstance(raw_rp, str) and raw_rp:
                    run_rights_pol = raw_rp
                raw_sp = raw_prov.get("rights_entitlement_sale_price")
                if raw_sp is not None:
                    run_rights_sale_px = Decimal(str(raw_sp))
        elif dataset_id is not None and strategy_id is not None:
            target_dataset_id = dataset_id
            target_strategy_id = strategy_id
            target_strategy_ver = StrategyRegistry.get_metadata(strategy_id).version
            eff_gap_policy = gap_policy
            eff_start = None
            eff_end = None
        else:
            raise DomainValidationError(
                "Supply either backtest_run_id or both dataset_id and strategy_id."
            )

        ctx = load_simulation_context(
            session,
            dataset_id=target_dataset_id,
            start_timestamp=eff_start,
            end_timestamp=eff_end,
            gap_policy=eff_gap_policy,
            fee_schedule_code=fee_schedule_code,
            corporate_actions=corporate_actions,
            adjustment_mode=run_adj_mode,
            ca_eligibility_policy=run_ca_policy,
            include_dividend_adjustments=run_inc_div,
            ca_cutoff_mode=run_cutoff_mode,
            ca_cutoff_date=run_cutoff_date,
            rights_entitlement_policy=run_rights_pol,
            rights_entitlement_sale_price=run_rights_sale_px,
        )

        with ResearchConcurrencyGuard(
            self._settings.MAX_CONCURRENT_RESEARCH_JOBS,
            bypass=_internal_substep,
        ):
            labels = classify_market_regimes(
                ctx.bars,
                trend_window=trend_window,
                vol_window=vol_window,
                vol_lookback=vol_lookback,
                adx_threshold=float(adx_threshold),
                efficiency_threshold=float(efficiency_threshold),
            )

            bar_returns_by_idx: dict[int, float] = {}
            trade_entries: list[tuple[int, float]] = []
            session_minutes = ctx.session_minutes

            if loaded_run is not None:
                eq_pts = list(
                    session.execute(
                        select(BacktestEquityPointModel)
                        .where(BacktestEquityPointModel.backtest_run_id == loaded_run.id)
                        .order_by(BacktestEquityPointModel.bar_index.asc())
                    )
                    .scalars()
                    .all()
                )
                bt_trades = list(
                    session.execute(
                        select(BacktestTradeModel)
                        .where(BacktestTradeModel.backtest_run_id == loaded_run.id)
                        .order_by(BacktestTradeModel.exit_bar_index.asc())
                    )
                    .scalars()
                    .all()
                )
                ts_to_bar_idx = {b.timestamp: idx for idx, b in enumerate(ctx.bars)}
                eq_bar_pairs: list[tuple[int, float]] = []
                for pt in eq_pts:
                    mapped_idx = ts_to_bar_idx.get(pt.bar_timestamp, pt.bar_index)
                    eq_bar_pairs.append((mapped_idx, float(pt.equity)))
                for i in range(1, len(eq_bar_pairs)):
                    prev_eq = eq_bar_pairs[i - 1][1]
                    cur_idx, cur_eq = eq_bar_pairs[i]
                    if prev_eq > 0.0:
                        bar_returns_by_idx[cur_idx] = (cur_eq - prev_eq) / prev_eq
                for tr in bt_trades:
                    e_idx = ts_to_bar_idx.get(tr.entry_timestamp, tr.entry_bar_index)
                    trade_entries.append((e_idx, float(tr.net_pnl)))
                session_minutes = loaded_run.session_minutes_per_day
            else:
                strat = StrategyRegistry.create(target_strategy_id, params=strategy_params)
                strat.validate_compatibility(ctx.spec, ctx.timeframe)
                sim = self._engine.simulate_in_memory(
                    spec=ctx.spec,
                    timeframe=ctx.timeframe,
                    bars=ctx.bars,
                    fee_schedule=ctx.fee_schedule,
                    session_minutes=ctx.session_minutes,
                    strategy_id=target_strategy_id,
                    strategy_params=strat.params,
                    initial_capital=initial_capital,
                    slippage_bps=slippage_bps,
                    risk_config=risk_config,
                    gap_policy=ctx.gap_policy,
                    corporate_actions=ctx.corporate_actions,
                    point_in_time_ca_events=ctx.point_in_time_ca_events,
                    rights_entitlement_policy=ctx.rights_entitlement_policy,
                    rights_entitlement_sale_price=ctx.rights_entitlement_sale_price,
                    dataset_checksum_sha256=ctx.dataset_checksum_sha256,
                    dataset_status=ctx.dataset_status,
                )
                for i in range(1, len(sim.equity_points)):
                    prev_eq = float(sim.equity_points[i - 1].equity)
                    cur_eq = float(sim.equity_points[i].equity)
                    cur_idx = sim.equity_points[i].bar_index
                    if prev_eq > 0.0:
                        bar_returns_by_idx[cur_idx] = (cur_eq - prev_eq) / prev_eq
                for tr_mem in sim.trades:
                    trade_entries.append((tr_mem.entry_bar_index, float(tr_mem.net_pnl)))

        ppy_pair = compute_periods_per_year(ctx.timeframe, session_minutes_per_day=session_minutes)
        periods_per_year = float(ppy_pair[0]) if ppy_pair is not None else None
        total_bars = len(ctx.bars)
        total_net_pnl = float(sum(p for _, p in trade_entries))
        label_by_idx = {lbl.bar_index: lbl for lbl in labels}

        def _collect_group(
            attr_fn: Callable[[CausalRegimeBarLabel], str],
        ) -> dict[str, dict[str, object]]:
            # Helper expects callable mapping CausalRegimeBarLabel -> bucket name
            idx_map: dict[str, list[int]] = {}
            tr_map: dict[str, list[float]] = {}
            for lbl in labels:
                key = attr_fn(lbl)
                idx_map.setdefault(key, []).append(lbl.bar_index)
                tr_map.setdefault(key, [])
            for entry_i, pnl_v in trade_entries:
                lbl_t = label_by_idx.get(entry_i)
                if lbl_t is not None:
                    key = attr_fn(lbl_t)
                    tr_map.setdefault(key, []).append(pnl_v)
            out: dict[str, dict[str, object]] = {}
            for key, idxs in sorted(idx_map.items()):
                out[key] = _compute_regime_bucket_stats(
                    regime_name=key,
                    bar_indices=idxs,
                    total_bars=total_bars,
                    bar_returns_by_idx=bar_returns_by_idx,
                    trades_in_regime=tr_map.get(key, []),
                    total_net_pnl=total_net_pnl,
                    periods_per_year=periods_per_year,
                )
            return out

        trend_buckets = _collect_group(lambda lb: lb.trend_bucket)
        trend_directional = _collect_group(lambda lb: lb.trend_regime)
        vol_buckets = _collect_group(lambda lb: lb.volatility_regime)
        composite_buckets = _collect_group(lambda lb: lb.composite_regime)

        warnings: list[str] = []
        single_regime_dependency = False
        dominant_regime: str | None = None
        for bucket_map in (trend_buckets, vol_buckets, composite_buckets):
            for r_name, stats_d in bucket_map.items():
                if r_name == "WARMUP":
                    continue
                if stats_d.get("sufficient_sample") is False:
                    raw_w_list = stats_d.get("warnings")
                    if isinstance(raw_w_list, list):
                        for w_msg in raw_w_list:
                            if isinstance(w_msg, str):
                                warnings.append(w_msg)
                share_raw = stats_d.get("profit_share_pct")
                if share_raw is not None and share_raw != "Unavailable" and total_net_pnl > 0.0:
                    share_f = float(str(share_raw))
                    time_f = float(str(stats_d.get("time_share_pct", "0")))
                    if share_f > 75.0 and time_f < 55.0:
                        single_regime_dependency = True
                        dominant_regime = r_name
                        warnings.append(
                            f"Regime dependency: '{r_name}' generated {share_raw}% of net profit "
                            f"across {stats_d.get('time_share_pct')}% of market bars."
                        )

        if len(labels) < MIN_REGIME_SAMPLE_BARS * 2:
            warnings.append(
                f"Dataset has only {len(labels)} bars; multi-regime coverage may be incomplete."
            )

        summary = {
            "total_bars": total_bars,
            "total_trades": len(trade_entries),
            "timestamp_safe_causal": True,
            "trend_regimes": trend_buckets,
            "directional_trend_regimes": trend_directional,
            "volatility_regimes": vol_buckets,
            "composite_regimes": composite_buckets,
            "trend_transitions": _compute_transition_summary([lb.trend_bucket for lb in labels]),
            "volatility_transitions": _compute_transition_summary(
                [lb.volatility_regime for lb in labels]
            ),
            "single_regime_dependency_warning": single_regime_dependency,
            "dominant_profit_regime": dominant_regime,
            "sample_timeline_tail": [
                {
                    "bar_index": lb.bar_index,
                    "timestamp": lb.timestamp.isoformat(),
                    "trend_regime": lb.trend_regime,
                    "volatility_regime": lb.volatility_regime,
                    "composite_regime": lb.composite_regime,
                    "adx": f"{lb.adx:.2f}" if lb.adx is not None else "Unavailable",
                    "efficiency_ratio": f"{lb.efficiency_ratio:.3f}"
                    if lb.efficiency_ratio is not None
                    else "Unavailable",
                }
                for lb in labels[-100:]
            ],
        }
        assumptions = {
            "trend_window": trend_window,
            "vol_window": vol_window,
            "vol_lookback": vol_lookback,
            "adx_threshold": format_decimal(adx_threshold),
            "efficiency_threshold": format_decimal(efficiency_threshold),
            "causality_guarantee": (
                "Every regime label at bar index t uses strictly bars [0..t]; future observations "
                "never influence past regime classification."
            ),
            "trade_attribution_rule": (
                "Trades are attributed to the causal regime active at entry_bar_index."
            ),
            "ca_adjustment_provenance": ctx.ca_adjustment_provenance,
        }
        now_utc = datetime.now(UTC)
        exp = ResearchExperimentModel(
            experiment_type="MARKET_REGIME",
            name=name.strip(),
            status="COMPLETED",
            strategy_id=target_strategy_id,
            strategy_version=target_strategy_ver,
            dataset_id=ctx.dataset_id,
            dataset_version=ctx.dataset_version,
            dataset_checksum_sha256=ctx.dataset_checksum_sha256,
            timeframe=ctx.timeframe,
            config_json=serialize_json_value(
                {
                    "analysis_type": "MARKET_REGIME",
                    "backtest_run_id": str(loaded_run.id) if loaded_run else None,
                    "trend_window": trend_window,
                    "vol_window": vol_window,
                    "vol_lookback": vol_lookback,
                }
            ),
            assumptions_json=assumptions,
            summary_json=summary,
            warnings_json=list(dict.fromkeys(warnings)),
            progress_completed=total_bars,
            progress_total=total_bars,
            started_at=now_utc,
            completed_at=now_utc,
            created_at=now_utc,
        )
        session.add(exp)
        session.flush()
        rob = RobustnessResultModel(
            experiment_id=exp.id,
            backtest_run_id=loaded_run.id if loaded_run else None,
            analysis_type="MARKET_REGIME",
            sample_size=total_bars,
            sufficient_sample=total_bars >= (MIN_REGIME_SAMPLE_BARS * 2),
            assumptions_json=assumptions,
            results_json=summary,
            created_at=now_utc,
        )
        session.add(rob)
        session.flush()
        self._audit.record(
            session,
            request_id=request_id,
            event_type="RESEARCH_MARKET_REGIME_COMPLETED",
            entity_type="research_experiment",
            entity_id=str(exp.id),
            actor="market_regime_service",
            payload={
                "total_bars": total_bars,
                "single_regime_dependency_warning": single_regime_dependency,
            },
            occurred_at=now_utc,
        )
        return exp, rob
