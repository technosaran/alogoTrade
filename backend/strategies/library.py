"""Five deterministic, zero-lookahead built-in research strategies (no eval/exec)."""

from collections.abc import Sequence
from decimal import Decimal
import json
from typing import Any

from backend.core.domain import AssetClass, MarketRegion
from backend.core.exceptions import DomainValidationError
from backend.core.money import ZERO, round_money
from backend.research.indicators import bollinger_bands, ema, macd, rsi, sma
from backend.strategies.base import (
    BaseResearchStrategy,
    StrategyContext,
    StrategyMetadata,
    StrategyParameterSpec,
    StrategySignalDecision,
)
from backend.strategies.dsl import (
    DEFAULT_CUSTOM_DSL,
    ParsedStrategyDsl,
    evaluate_dsl_rule,
    parse_strategy_dsl,
)

_ALL_REGIONS = (MarketRegion.INDIA, MarketRegion.GLOBAL)
_EQUITY_CLASSES = (AssetClass.EQUITY, AssetClass.ETF)
_TIMEFRAMES = ("1m", "5m", "15m", "1h", "1d")


class SmaCrossoverStrategy(BaseResearchStrategy):
    """Dual Simple Moving Average crossover trend-following example strategy."""

    METADATA = StrategyMetadata(
        strategy_id="sma_crossover",
        name="SMA Crossover",
        description=(
            "Long-only dual Simple Moving Average crossover: enters long when fast SMA "
            "crosses above slow SMA and exits when fast SMA crosses below slow SMA."
        ),
        version="1.0.0",
        supported_asset_classes=_EQUITY_CLASSES,
        supported_regions=_ALL_REGIONS,
        supported_timeframes=_TIMEFRAMES,
        parameters=(
            StrategyParameterSpec(
                name="fast_period",
                param_type="int",
                default=10,
                min_value=2,
                max_value=200,
                description="Fast SMA lookback period (bars).",
            ),
            StrategyParameterSpec(
                name="slow_period",
                param_type="int",
                default=30,
                min_value=3,
                max_value=400,
                description="Slow SMA lookback period (bars).",
            ),
            StrategyParameterSpec(
                name="allocation_pct",
                param_type="decimal",
                default="0.95",
                min_value=Decimal("0.05"),
                max_value=Decimal("1.00"),
                description="Fraction of available equity targeted on BUY signal.",
            ),
        ),
        entry_conditions="fast_sma[t-1] <= slow_sma[t-1] AND fast_sma[t] > slow_sma[t]",
        exit_conditions="fast_sma[t-1] >= slow_sma[t-1] AND fast_sma[t] < slow_sma[t]",
        position_sizing="Cash-settled 1x long allocation_pct of equity rounded down to lot_size.",
        risk_constraints="Long-only, no leverage, subject to backtest risk config & cash limits.",
    )

    def validate_cross_parameters(self, params: dict[str, Any]) -> None:
        if int(params["fast_period"]) >= int(params["slow_period"]):
            raise DomainValidationError("sma_crossover requires fast_period < slow_period.")

    def evaluate_bar(self, ctx: StrategyContext) -> StrategySignalDecision:
        fast_p = int(self._params["fast_period"])
        slow_p = int(self._params["slow_period"])
        alloc = Decimal(self._params["allocation_pct"])
        if len(ctx.bars_up_to_now) < 2:
            return StrategySignalDecision(
                action="HOLD", reason="Insufficient history for crossover."
            )
        tail_bars = ctx.bars_up_to_now[-(slow_p + 1) :]
        closes = [b.close for b in tail_bars]
        fast_s = sma(closes, fast_p)
        slow_s = sma(closes, slow_p)

        f_prev, f_cur = fast_s[-2], fast_s[-1]
        s_prev, s_cur = slow_s[-2], slow_s[-1]
        snap = {"fast_sma": f_cur, "slow_sma": s_cur}
        if f_prev is None or f_cur is None or s_prev is None or s_cur is None:
            return StrategySignalDecision(
                action="HOLD", reason="Indicator warm-up period active.", indicators=snap
            )

        if ctx.position_quantity == 0 and f_prev <= s_prev and f_cur > s_cur:
            return StrategySignalDecision(
                action="BUY",
                target_allocation_pct=alloc,
                reason=f"SMA({fast_p})={f_cur} crossed above SMA({slow_p})={s_cur}",
                indicators=snap,
            )
        if ctx.position_quantity > 0 and f_prev >= s_prev and f_cur < s_cur:
            return StrategySignalDecision(
                action="SELL",
                reason=f"SMA({fast_p})={f_cur} crossed below SMA({slow_p})={s_cur}",
                indicators=snap,
            )
        return StrategySignalDecision(action="HOLD", reason="No SMA crossover.", indicators=snap)


def _get_immutable_backing(bars: Sequence[Any]) -> tuple[Any, ...] | None:
    """Return immutable tuple backing a causal bar sequence if guaranteed unmutated."""
    backing = getattr(bars, "_bars", None)
    if isinstance(backing, tuple):
        return backing
    if isinstance(bars, tuple):
        return bars
    return None


class EmaCrossoverStrategy(BaseResearchStrategy):
    """Dual Exponential Moving Average crossover example strategy."""

    METADATA = StrategyMetadata(
        strategy_id="ema_crossover",
        name="EMA Crossover",
        description=(
            "Long-only dual Exponential Moving Average crossover: enters long when fast EMA "
            "crosses above slow EMA and exits when fast EMA crosses below slow EMA."
        ),
        version="1.0.0",
        supported_asset_classes=_EQUITY_CLASSES,
        supported_regions=_ALL_REGIONS,
        supported_timeframes=_TIMEFRAMES,
        parameters=(
            StrategyParameterSpec(
                name="fast_period",
                param_type="int",
                default=12,
                min_value=2,
                max_value=200,
                description="Fast EMA lookback period (bars).",
            ),
            StrategyParameterSpec(
                name="slow_period",
                param_type="int",
                default=26,
                min_value=3,
                max_value=400,
                description="Slow EMA lookback period (bars).",
            ),
            StrategyParameterSpec(
                name="allocation_pct",
                param_type="decimal",
                default="0.95",
                min_value=Decimal("0.05"),
                max_value=Decimal("1.00"),
                description="Fraction of available equity targeted on BUY signal.",
            ),
        ),
        entry_conditions="fast_ema[t-1] <= slow_ema[t-1] AND fast_ema[t] > slow_ema[t]",
        exit_conditions="fast_ema[t-1] >= slow_ema[t-1] AND fast_ema[t] < slow_ema[t]",
        position_sizing="Cash-settled 1x long allocation_pct of equity rounded down to lot_size.",
        risk_constraints="Long-only, no leverage, subject to backtest risk config & cash limits.",
    )

    def validate_cross_parameters(self, params: dict[str, Any]) -> None:
        if int(params["fast_period"]) >= int(params["slow_period"]):
            raise DomainValidationError("ema_crossover requires fast_period < slow_period.")

    def evaluate_bar(self, ctx: StrategyContext) -> StrategySignalDecision:
        fast_p = int(self._params["fast_period"])
        slow_p = int(self._params["slow_period"])
        alloc = Decimal(self._params["allocation_pct"])
        bars = ctx.bars_up_to_now
        n = len(bars)
        if n < 2:
            return StrategySignalDecision(
                action="HOLD", reason="Insufficient history for crossover."
            )

        backing = _get_immutable_backing(bars)
        cache: dict[str, Any] | None = getattr(self, "_inc_cache", None)
        if (
            backing is not None
            and cache is not None
            and cache.get("backing") is backing
            and cache.get("len") == n - 1
            and cache.get("fast_p") == fast_p
            and cache.get("slow_p") == slow_p
        ):
            cur_close = bars[-1].close
            f_prev = cache["f_cur"]
            s_prev = cache["s_cur"]
            if n == fast_p:
                f_raw = sum((bars[k].close for k in range(fast_p)), ZERO) / Decimal(fast_p)
            elif n > fast_p:
                af = Decimal("2") / Decimal(fast_p + 1)
                f_raw = af * cur_close + (Decimal("1") - af) * cache["f_raw"]
            else:
                f_raw = None
            if n == slow_p:
                s_raw = sum((bars[k].close for k in range(slow_p)), ZERO) / Decimal(slow_p)
            elif n > slow_p:
                aslow = Decimal("2") / Decimal(slow_p + 1)
                s_raw = aslow * cur_close + (Decimal("1") - aslow) * cache["s_raw"]
            else:
                s_raw = None
            f_cur = round_money(f_raw) if f_raw is not None else None
            s_cur = round_money(s_raw) if s_raw is not None else None
            cache["len"] = n
            cache["f_raw"] = f_raw
            cache["s_raw"] = s_raw
            cache["f_cur"] = f_cur
            cache["s_cur"] = s_cur
        else:
            closes = [b.close for b in bars]
            fast_s = ema(closes, fast_p)
            slow_s = ema(closes, slow_p)
            f_prev, f_cur = fast_s[-2], fast_s[-1]
            s_prev, s_cur = slow_s[-2], slow_s[-1]
            if backing is not None:
                # Seed unrounded raw EMA accumulators matching indicators.ema exactly
                f_raw_seed: Decimal | None = None
                if n >= fast_p:
                    af = Decimal("2") / Decimal(fast_p + 1)
                    one_af = Decimal("1") - af
                    f_raw_seed = sum(closes[:fast_p], ZERO) / Decimal(fast_p)
                    for idx in range(fast_p, n):
                        f_raw_seed = af * closes[idx] + one_af * f_raw_seed
                s_raw_seed: Decimal | None = None
                if n >= slow_p:
                    aslow = Decimal("2") / Decimal(slow_p + 1)
                    one_as = Decimal("1") - aslow
                    s_raw_seed = sum(closes[:slow_p], ZERO) / Decimal(slow_p)
                    for idx in range(slow_p, n):
                        s_raw_seed = aslow * closes[idx] + one_as * s_raw_seed
                self._inc_cache = {
                    "backing": backing,
                    "len": n,
                    "fast_p": fast_p,
                    "slow_p": slow_p,
                    "f_raw": f_raw_seed,
                    "s_raw": s_raw_seed,
                    "f_cur": f_cur,
                    "s_cur": s_cur,
                }

        snap = {"fast_ema": f_cur, "slow_ema": s_cur}
        if f_prev is None or f_cur is None or s_prev is None or s_cur is None:
            return StrategySignalDecision(
                action="HOLD", reason="Indicator warm-up period active.", indicators=snap
            )

        if ctx.position_quantity == 0 and f_prev <= s_prev and f_cur > s_cur:
            return StrategySignalDecision(
                action="BUY",
                target_allocation_pct=alloc,
                reason=f"EMA({fast_p})={f_cur} crossed above EMA({slow_p})={s_cur}",
                indicators=snap,
            )
        if ctx.position_quantity > 0 and f_prev >= s_prev and f_cur < s_cur:
            return StrategySignalDecision(
                action="SELL",
                reason=f"EMA({fast_p})={f_cur} crossed below EMA({slow_p})={s_cur}",
                indicators=snap,
            )
        return StrategySignalDecision(action="HOLD", reason="No EMA crossover.", indicators=snap)


class RsiThresholdStrategy(BaseResearchStrategy):
    """Wilder RSI oversold/overbought mean-reversion threshold example strategy."""

    METADATA = StrategyMetadata(
        strategy_id="rsi_threshold",
        name="RSI Threshold",
        description=(
            "Long-only Wilder RSI mean-reversion strategy: enters long when RSI falls "
            "to or below oversold and exits when RSI rises to or above overbought."
        ),
        version="1.0.0",
        supported_asset_classes=_EQUITY_CLASSES,
        supported_regions=_ALL_REGIONS,
        supported_timeframes=_TIMEFRAMES,
        parameters=(
            StrategyParameterSpec(
                name="rsi_period",
                param_type="int",
                default=14,
                min_value=2,
                max_value=100,
                description="Wilder RSI lookback period.",
            ),
            StrategyParameterSpec(
                name="oversold",
                param_type="decimal",
                default="30",
                min_value=Decimal("1"),
                max_value=Decimal("49"),
                description="Oversold RSI BUY trigger threshold.",
            ),
            StrategyParameterSpec(
                name="overbought",
                param_type="decimal",
                default="70",
                min_value=Decimal("51"),
                max_value=Decimal("99"),
                description="Overbought RSI SELL exit threshold.",
            ),
            StrategyParameterSpec(
                name="allocation_pct",
                param_type="decimal",
                default="0.95",
                min_value=Decimal("0.05"),
                max_value=Decimal("1.00"),
                description="Fraction of available equity targeted on BUY signal.",
            ),
        ),
        entry_conditions="rsi[t] <= oversold while flat",
        exit_conditions="rsi[t] >= overbought while holding long position",
        position_sizing="Cash-settled 1x long allocation_pct of equity rounded down to lot_size.",
        risk_constraints="Long-only, no leverage, subject to backtest risk config & cash limits.",
    )

    def validate_cross_parameters(self, params: dict[str, Any]) -> None:
        if Decimal(params["oversold"]) >= Decimal(params["overbought"]):
            raise DomainValidationError("rsi_threshold requires oversold < overbought.")

    def evaluate_bar(self, ctx: StrategyContext) -> StrategySignalDecision:
        period = int(self._params["rsi_period"])
        oversold = Decimal(self._params["oversold"])
        overbought = Decimal(self._params["overbought"])
        alloc = Decimal(self._params["allocation_pct"])
        bars = ctx.bars_up_to_now
        n = len(bars)
        backing = _get_immutable_backing(bars)
        cache: dict[str, Any] | None = getattr(self, "_rsi_cache", None)
        period_dec = Decimal(period)

        def _calc_rsi(ag: Decimal, al: Decimal) -> Decimal:
            if al == ZERO:
                return Decimal("100.00000000") if ag > ZERO else Decimal("50.00000000")
            rs = ag / al
            return round_money(Decimal("100") - (Decimal("100") / (Decimal("1") + rs)))

        if (
            backing is not None
            and cache is not None
            and cache.get("backing") is backing
            and cache.get("len") == n - 1
            and cache.get("period") == period
            and n >= 2
        ):
            delta = bars[-1].close - bars[-2].close
            gain = delta if delta > ZERO else ZERO
            loss = abs(delta) if delta < ZERO else ZERO
            if n <= period:
                cache["sum_gain"] += gain
                cache["sum_loss"] += loss
                cur_rsi = None
            elif n == period + 1:
                avg_gain = (cache["sum_gain"] + gain) / period_dec
                avg_loss = (cache["sum_loss"] + loss) / period_dec
                cache["avg_gain"] = avg_gain
                cache["avg_loss"] = avg_loss
                cur_rsi = _calc_rsi(avg_gain, avg_loss)
            else:
                smooth = Decimal(period - 1)
                avg_gain = (cache["avg_gain"] * smooth + gain) / period_dec
                avg_loss = (cache["avg_loss"] * smooth + loss) / period_dec
                cache["avg_gain"] = avg_gain
                cache["avg_loss"] = avg_loss
                cur_rsi = _calc_rsi(avg_gain, avg_loss)
            cache["len"] = n
        else:
            closes = [b.close for b in bars]
            rsi_vals = rsi(closes, period)
            cur_rsi = rsi_vals[-1] if rsi_vals else None
            if backing is not None:
                sum_g = ZERO
                sum_l = ZERO
                avg_g = ZERO
                avg_l = ZERO
                for i in range(1, min(n, period + 1)):
                    d = closes[i] - closes[i - 1]
                    if d > ZERO:
                        sum_g += d
                    elif d < ZERO:
                        sum_l += abs(d)
                if n > period:
                    avg_g = sum_g / period_dec
                    avg_l = sum_l / period_dec
                    smooth = Decimal(period - 1)
                    for i in range(period + 1, n):
                        d = closes[i] - closes[i - 1]
                        g_i = d if d > ZERO else ZERO
                        l_i = abs(d) if d < ZERO else ZERO
                        avg_g = (avg_g * smooth + g_i) / period_dec
                        avg_l = (avg_l * smooth + l_i) / period_dec
                self._rsi_cache = {
                    "backing": backing,
                    "len": n,
                    "period": period,
                    "sum_gain": sum_g,
                    "sum_loss": sum_l,
                    "avg_gain": avg_g,
                    "avg_loss": avg_l,
                }

        snap = {"rsi": cur_rsi}
        if cur_rsi is None:
            return StrategySignalDecision(
                action="HOLD", reason="RSI warm-up period active.", indicators=snap
            )

        if ctx.position_quantity == 0 and cur_rsi <= oversold:
            return StrategySignalDecision(
                action="BUY",
                target_allocation_pct=alloc,
                reason=f"RSI({period})={cur_rsi} <= oversold ({oversold})",
                indicators=snap,
            )
        if ctx.position_quantity > 0 and cur_rsi >= overbought:
            return StrategySignalDecision(
                action="SELL",
                reason=f"RSI({period})={cur_rsi} >= overbought ({overbought})",
                indicators=snap,
            )
        return StrategySignalDecision(
            action="HOLD", reason="RSI within thresholds.", indicators=snap
        )


class BollingerMeanReversionStrategy(BaseResearchStrategy):
    """Bollinger Bands lower-band entry / middle-or-upper-band exit example strategy."""

    METADATA = StrategyMetadata(
        strategy_id="bollinger_mean_reversion",
        name="Bollinger Bands Mean Reversion",
        description=(
            "Long-only mean-reversion example: enters long when close <= lower band "
            "and exits when close reaches middle SMA or upper band."
        ),
        version="1.0.0",
        supported_asset_classes=_EQUITY_CLASSES,
        supported_regions=_ALL_REGIONS,
        supported_timeframes=_TIMEFRAMES,
        parameters=(
            StrategyParameterSpec(
                name="period",
                param_type="int",
                default=20,
                min_value=2,
                max_value=200,
                description="Bollinger rolling SMA period.",
            ),
            StrategyParameterSpec(
                name="std_dev",
                param_type="decimal",
                default="2",
                min_value=Decimal("0.5"),
                max_value=Decimal("5"),
                description="Standard deviation band multiplier (ddof=0).",
            ),
            StrategyParameterSpec(
                name="exit_target",
                param_type="choice",
                default="middle",
                choices=("middle", "upper"),
                description="Exit band target ('middle' SMA or 'upper' band).",
            ),
            StrategyParameterSpec(
                name="allocation_pct",
                param_type="decimal",
                default="0.95",
                min_value=Decimal("0.05"),
                max_value=Decimal("1.00"),
                description="Fraction of available equity targeted on BUY signal.",
            ),
        ),
        entry_conditions="close[t] <= lower_band[t] while flat",
        exit_conditions="close[t] >= target_band[t] (middle or upper) while long",
        position_sizing="Cash-settled 1x long allocation_pct of equity rounded down to lot_size.",
        risk_constraints="Long-only, no leverage, subject to backtest risk config & cash limits.",
    )

    def evaluate_bar(self, ctx: StrategyContext) -> StrategySignalDecision:
        period = int(self._params["period"])
        std_dev = Decimal(self._params["std_dev"])
        exit_target = str(self._params["exit_target"])
        alloc = Decimal(self._params["allocation_pct"])
        tail_bars = ctx.bars_up_to_now[-period:]
        closes = [b.close for b in tail_bars]
        bands = bollinger_bands(closes, period, std_dev)
        upper = bands.upper[-1] if bands.upper else None
        mid = bands.middle[-1] if bands.middle else None
        lower = bands.lower[-1] if bands.lower else None
        snap = {"bb_upper": upper, "bb_middle": mid, "bb_lower": lower}
        if upper is None or mid is None or lower is None:
            return StrategySignalDecision(
                action="HOLD", reason="Bollinger warm-up period active.", indicators=snap
            )

        close_px = closes[-1]
        if ctx.position_quantity == 0 and close_px <= lower:
            return StrategySignalDecision(
                action="BUY",
                target_allocation_pct=alloc,
                reason=f"Close {close_px} <= lower band {lower}",
                indicators=snap,
            )
        target_px = upper if exit_target == "upper" else mid
        if ctx.position_quantity > 0 and close_px >= target_px:
            return StrategySignalDecision(
                action="SELL",
                reason=f"Close {close_px} >= {exit_target} band {target_px}",
                indicators=snap,
            )
        return StrategySignalDecision(action="HOLD", reason="Price inside bands.", indicators=snap)


class MacdCrossoverStrategy(BaseResearchStrategy):
    """MACD signal-line crossover momentum/trend example strategy."""

    METADATA = StrategyMetadata(
        strategy_id="macd_crossover",
        name="MACD Crossover",
        description=(
            "Long-only MACD crossover: enters long when MACD line crosses above signal line "
            "and exits when MACD line crosses below signal line."
        ),
        version="1.0.0",
        supported_asset_classes=_EQUITY_CLASSES,
        supported_regions=_ALL_REGIONS,
        supported_timeframes=_TIMEFRAMES,
        parameters=(
            StrategyParameterSpec(
                name="fast_period",
                param_type="int",
                default=12,
                min_value=2,
                max_value=100,
                description="Fast EMA period.",
            ),
            StrategyParameterSpec(
                name="slow_period",
                param_type="int",
                default=26,
                min_value=3,
                max_value=200,
                description="Slow EMA period.",
            ),
            StrategyParameterSpec(
                name="signal_period",
                param_type="int",
                default=9,
                min_value=2,
                max_value=100,
                description="MACD signal EMA period.",
            ),
            StrategyParameterSpec(
                name="allocation_pct",
                param_type="decimal",
                default="0.95",
                min_value=Decimal("0.05"),
                max_value=Decimal("1.00"),
                description="Fraction of available equity targeted on BUY signal.",
            ),
        ),
        entry_conditions="macd[t-1] <= signal[t-1] AND macd[t] > signal[t]",
        exit_conditions="macd[t-1] >= signal[t-1] AND macd[t] < signal[t]",
        position_sizing="Cash-settled 1x long allocation_pct of equity rounded down to lot_size.",
        risk_constraints="Long-only, no leverage, subject to backtest risk config & cash limits.",
    )

    def validate_cross_parameters(self, params: dict[str, Any]) -> None:
        if int(params["fast_period"]) >= int(params["slow_period"]):
            raise DomainValidationError("macd_crossover requires fast_period < slow_period.")

    def evaluate_bar(self, ctx: StrategyContext) -> StrategySignalDecision:
        fast_p = int(self._params["fast_period"])
        slow_p = int(self._params["slow_period"])
        sig_p = int(self._params["signal_period"])
        alloc = Decimal(self._params["allocation_pct"])
        bars = ctx.bars_up_to_now
        n = len(bars)
        if n < 2:
            return StrategySignalDecision(action="HOLD", reason="Insufficient history for MACD.")

        backing = _get_immutable_backing(bars)
        cache: dict[str, Any] | None = getattr(self, "_macd_cache", None)
        if (
            backing is not None
            and cache is not None
            and cache.get("backing") is backing
            and cache.get("len") == n - 1
            and cache.get("fast_p") == fast_p
            and cache.get("slow_p") == slow_p
            and cache.get("sig_p") == sig_p
        ):
            cur_close = bars[-1].close
            m_prev = cache["m_cur"]
            s_prev = cache["s_cur"]
            if n == fast_p:
                f_raw = sum((bars[k].close for k in range(fast_p)), ZERO) / Decimal(fast_p)
            elif n > fast_p:
                af = Decimal("2") / Decimal(fast_p + 1)
                f_raw = af * cur_close + (Decimal("1") - af) * cache["f_raw"]
            else:
                f_raw = None

            if n == slow_p:
                s_raw_slow = sum((bars[k].close for k in range(slow_p)), ZERO) / Decimal(slow_p)
            elif n > slow_p:
                aslow = Decimal("2") / Decimal(slow_p + 1)
                s_raw_slow = aslow * cur_close + (Decimal("1") - aslow) * cache["slow_raw"]
            else:
                s_raw_slow = None

            if f_raw is not None and s_raw_slow is not None:
                m_raw: Decimal | None = f_raw - s_raw_slow
                cache["macd_hist"].append(m_raw)
            else:
                m_raw = None

            macd_hist: list[Decimal] = cache["macd_hist"]
            if len(macd_hist) == sig_p and m_raw is not None:
                sig_raw: Decimal | None = sum(macd_hist, ZERO) / Decimal(sig_p)
            elif len(macd_hist) > sig_p and m_raw is not None:
                asig = Decimal("2") / Decimal(sig_p + 1)
                sig_raw = asig * m_raw + (Decimal("1") - asig) * cache["sig_raw"]
            else:
                sig_raw = None

            m_cur = round_money(m_raw) if m_raw is not None else None
            s_cur = round_money(sig_raw) if sig_raw is not None else None
            cache["len"] = n
            cache["f_raw"] = f_raw
            cache["slow_raw"] = s_raw_slow
            cache["sig_raw"] = sig_raw
            cache["m_cur"] = m_cur
            cache["s_cur"] = s_cur
        else:
            closes = [b.close for b in bars]
            series = macd(closes, fast_p, slow_p, sig_p)
            m_prev, m_cur = series.macd_line[-2], series.macd_line[-1]
            s_prev, s_cur = series.signal_line[-2], series.signal_line[-1]
            if backing is not None:
                f_seed: Decimal | None = None
                slow_seed: Decimal | None = None
                macd_non_null: list[Decimal] = []
                af = Decimal("2") / Decimal(fast_p + 1)
                one_af = Decimal("1") - af
                aslow = Decimal("2") / Decimal(slow_p + 1)
                one_as = Decimal("1") - aslow
                for i in range(n):
                    if i == fast_p - 1:
                        f_seed = sum(closes[:fast_p], ZERO) / Decimal(fast_p)
                    elif i >= fast_p and f_seed is not None:
                        f_seed = af * closes[i] + one_af * f_seed
                    if i == slow_p - 1:
                        slow_seed = sum(closes[:slow_p], ZERO) / Decimal(slow_p)
                    elif i >= slow_p and slow_seed is not None:
                        slow_seed = aslow * closes[i] + one_as * slow_seed
                    if f_seed is not None and slow_seed is not None:
                        macd_non_null.append(f_seed - slow_seed)
                sig_seed: Decimal | None = None
                if len(macd_non_null) >= sig_p:
                    asig = Decimal("2") / Decimal(sig_p + 1)
                    one_sig = Decimal("1") - asig
                    sig_seed = sum(macd_non_null[:sig_p], ZERO) / Decimal(sig_p)
                    for m_val in macd_non_null[sig_p:]:
                        sig_seed = asig * m_val + one_sig * sig_seed
                self._macd_cache = {
                    "backing": backing,
                    "len": n,
                    "fast_p": fast_p,
                    "slow_p": slow_p,
                    "sig_p": sig_p,
                    "f_raw": f_seed,
                    "slow_raw": slow_seed,
                    "sig_raw": sig_seed,
                    "macd_hist": macd_non_null,
                    "m_cur": m_cur,
                    "s_cur": s_cur,
                }

        snap = {"macd_line": m_cur, "macd_signal": s_cur}
        if m_prev is None or m_cur is None or s_prev is None or s_cur is None:
            return StrategySignalDecision(
                action="HOLD", reason="MACD warm-up period active.", indicators=snap
            )

        if ctx.position_quantity == 0 and m_prev <= s_prev and m_cur > s_cur:
            return StrategySignalDecision(
                action="BUY",
                target_allocation_pct=alloc,
                reason=f"MACD {m_cur} crossed above signal {s_cur}",
                indicators=snap,
            )
        if ctx.position_quantity > 0 and m_prev >= s_prev and m_cur < s_cur:
            return StrategySignalDecision(
                action="SELL",
                reason=f"MACD {m_cur} crossed below signal {s_cur}",
                indicators=snap,
            )
        return StrategySignalDecision(action="HOLD", reason="No MACD crossover.", indicators=snap)


class TrendMomentumPullbackStrategy(BaseResearchStrategy):
    """Long-only EMA trend + RSI pullback entry + momentum/trend exit strategy."""

    METADATA = StrategyMetadata(
        strategy_id="trend_momentum_pullback",
        name="Trend + RSI Pullback",
        description=(
            "Long-only trend-pullback strategy: confirms an EMA uptrend (fast_ema > slow_ema), "
            "enters during a controlled RSI pullback with positive bar confirmation, and exits on "
            "EMA downtrend cross or overbought RSI exhaustion."
        ),
        version="1.0.0",
        supported_asset_classes=_EQUITY_CLASSES,
        supported_regions=_ALL_REGIONS,
        supported_timeframes=_TIMEFRAMES,
        parameters=(
            StrategyParameterSpec(
                name="fast_ema",
                param_type="int",
                default=8,
                min_value=2,
                max_value=100,
                description="Fast EMA trend-filter period (bars).",
            ),
            StrategyParameterSpec(
                name="slow_ema",
                param_type="int",
                default=21,
                min_value=4,
                max_value=300,
                description="Slow EMA baseline trend period (bars).",
            ),
            StrategyParameterSpec(
                name="rsi_period",
                param_type="int",
                default=10,
                min_value=2,
                max_value=100,
                description="Wilder RSI lookback period (bars).",
            ),
            StrategyParameterSpec(
                name="rsi_pullback_max",
                param_type="decimal",
                default="50.0",
                min_value=Decimal("20"),
                max_value=Decimal("68"),
                description="Maximum RSI allowed for pullback entry while trend is up.",
            ),
            StrategyParameterSpec(
                name="rsi_exit_min",
                param_type="decimal",
                default="68.0",
                min_value=Decimal("52"),
                max_value=Decimal("95"),
                description="Overbought RSI take-profit threshold for exit.",
            ),
            StrategyParameterSpec(
                name="allocation_pct",
                param_type="decimal",
                default="0.90",
                min_value=Decimal("0.05"),
                max_value=Decimal("1.00"),
                description="Fraction of available equity targeted on BUY signal.",
            ),
        ),
        entry_conditions=(
            "fast_ema[t] > slow_ema[t] AND rsi[t] <= rsi_pullback_max AND close[t] >= close[t-1]"
        ),
        exit_conditions="fast_ema[t] < slow_ema[t] OR rsi[t] >= rsi_exit_min",
        position_sizing="Cash-settled 1x long allocation_pct of equity rounded down to lot_size.",
        risk_constraints="Long-only, no leverage, requires fast_ema < slow_ema & pullback < exit.",
    )

    def validate_cross_parameters(self, params: dict[str, Any]) -> None:
        if int(params["fast_ema"]) >= int(params["slow_ema"]):
            raise DomainValidationError("trend_momentum_pullback requires fast_ema < slow_ema.")
        if Decimal(params["rsi_pullback_max"]) >= Decimal(params["rsi_exit_min"]):
            raise DomainValidationError(
                "trend_momentum_pullback requires rsi_pullback_max < rsi_exit_min."
            )

    def evaluate_bar(self, ctx: StrategyContext) -> StrategySignalDecision:
        fast_p = int(self._params["fast_ema"])
        slow_p = int(self._params["slow_ema"])
        rsi_p = int(self._params["rsi_period"])
        rsi_entry_max = Decimal(self._params["rsi_pullback_max"])
        rsi_exit_min = Decimal(self._params["rsi_exit_min"])
        alloc = Decimal(self._params["allocation_pct"])

        bars = ctx.bars_up_to_now
        if len(bars) < 2:
            return StrategySignalDecision(
                action="HOLD", reason="Insufficient history for trend-pullback evaluation."
            )

        window = max(slow_p + 2, rsi_p * 3 + 2)
        closes = [b.close for b in bars[-window:]]
        f_cur = ema(closes, fast_p)[-1]
        s_cur = ema(closes, slow_p)[-1]
        r_cur = rsi(closes, rsi_p)[-1]
        snap = {"fast_ema": f_cur, "slow_ema": s_cur, "rsi": r_cur}
        if f_cur is None or s_cur is None or r_cur is None:
            return StrategySignalDecision(
                action="HOLD",
                reason="EMA/RSI warm-up period active.",
                indicators=snap,
            )

        if ctx.position_quantity == 0:
            if f_cur > s_cur and r_cur <= rsi_entry_max and closes[-1] >= closes[-2]:
                return StrategySignalDecision(
                    action="BUY",
                    target_allocation_pct=alloc,
                    reason=(
                        f"Uptrend pullback: EMA({fast_p})={f_cur} > EMA({slow_p})={s_cur}, "
                        f"RSI({rsi_p})={r_cur} <= {rsi_entry_max} with close stabilization"
                    ),
                    indicators=snap,
                )
            return StrategySignalDecision(
                action="HOLD",
                reason="Waiting for EMA uptrend + RSI pullback entry.",
                indicators=snap,
            )

        if f_cur < s_cur:
            return StrategySignalDecision(
                action="SELL",
                reason=f"Trend exit: EMA({fast_p})={f_cur} fell below EMA({slow_p})={s_cur}",
                indicators=snap,
            )
        if r_cur >= rsi_exit_min:
            return StrategySignalDecision(
                action="SELL",
                reason=f"Momentum exit: RSI({rsi_p})={r_cur} reached >= {rsi_exit_min}",
                indicators=snap,
            )
        return StrategySignalDecision(
            action="HOLD", reason="Holding position inside active trend.", indicators=snap
        )


_DEFAULT_DSL_JSON = json.dumps(DEFAULT_CUSTOM_DSL, sort_keys=True, separators=(",", ":"))


class CustomDslStrategy(BaseResearchStrategy):
    """Composable typed StrategyDSL rule engine across 10 causal technical indicators."""

    METADATA = StrategyMetadata(
        strategy_id="custom_dsl_v1",
        name="Custom DSL Rule Engine",
        description=(
            "Composable AND/OR technical rule strategy supporting RSI, EMA, SMA, MACD, "
            "Bollinger Bands, SuperTrend, ADX, Donchian Channels, Stochastic, and ATR "
            "with zero eval/exec and zero lookahead."
        ),
        version="1.0.0",
        supported_asset_classes=_EQUITY_CLASSES,
        supported_regions=_ALL_REGIONS,
        supported_timeframes=_TIMEFRAMES,
        parameters=(
            StrategyParameterSpec(
                name="dsl_json",
                param_type="json",
                default=_DEFAULT_DSL_JSON,
                description=(
                    "Typed StrategyDSL JSON with entry_logic/entry_rules and exit_logic/exit_rules."
                ),
            ),
            StrategyParameterSpec(
                name="allocation_pct",
                param_type="decimal",
                default="0.90",
                min_value=Decimal("0.05"),
                max_value=Decimal("1.00"),
                description="Target portfolio allocation percentage when entering long.",
            ),
        ),
        entry_conditions="Evaluates entry_rules combined with entry_logic (AND / OR) when flat.",
        exit_conditions="Evaluates exit_rules combined with exit_logic (AND / OR) when long.",
        position_sizing="Long-only target allocation percentage of account equity.",
        risk_constraints="No short selling, no leverage, strict causal warmup & bounds checks.",
    )

    _dsl: ParsedStrategyDsl

    def validate_cross_parameters(self, params: dict[str, Any]) -> None:
        self._dsl = parse_strategy_dsl(str(params["dsl_json"]))

    @staticmethod
    def _combine_rules(
        logic: str,
        outcomes: Sequence[tuple[bool | None, str]],
    ) -> tuple[bool, list[str]]:
        if logic == "AND":
            if any(m is None or not m for m, _ in outcomes):
                return False, [msg for m, msg in outcomes if not m]
            return True, [msg for _, msg in outcomes]
        matched_msgs = [msg for m, msg in outcomes if m is True]
        return len(matched_msgs) > 0, matched_msgs

    def evaluate_bar(self, ctx: StrategyContext) -> StrategySignalDecision:
        bars = ctx.bars_up_to_now
        closes = [b.close for b in bars]
        alloc = Decimal(self._params["allocation_pct"])

        if ctx.position_quantity == 0:
            outcomes = [evaluate_dsl_rule(r, bars, closes) for r in self._dsl.entry_rules]
            fired, reasons = self._combine_rules(self._dsl.entry_logic, outcomes)
            if fired:
                return StrategySignalDecision(
                    action="BUY",
                    target_allocation_pct=alloc,
                    reason=f"DSL BUY ({self._dsl.entry_logic}): " + "; ".join(reasons),
                )
            return StrategySignalDecision(
                action="HOLD",
                reason="Waiting for StrategyDSL entry rules.",
            )

        outcomes = [evaluate_dsl_rule(r, bars, closes) for r in self._dsl.exit_rules]
        fired, reasons = self._combine_rules(self._dsl.exit_logic, outcomes)
        if fired:
            return StrategySignalDecision(
                action="SELL",
                reason=f"DSL SELL ({self._dsl.exit_logic}): " + "; ".join(reasons),
            )
        return StrategySignalDecision(
            action="HOLD",
            reason="Holding long position inside StrategyDSL rules.",
        )
