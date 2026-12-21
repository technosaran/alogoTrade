"""Causal, zero-lookahead technical indicators with explicit warm-up & NaN safety."""

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
import math
from typing import Any

import numpy as np
import pandas as pd

from backend.core.domain import MarketBar
from backend.core.exceptions import DomainValidationError
from backend.core.money import ZERO, round_money


@dataclass(frozen=True, slots=True)
class MacdSeries:
    """Aligned MACD line, signal line, and histogram series."""

    macd_line: tuple[Decimal | None, ...]
    signal_line: tuple[Decimal | None, ...]
    histogram: tuple[Decimal | None, ...]


@dataclass(frozen=True, slots=True)
class BollingerBandsSeries:
    """Aligned Bollinger upper, middle (SMA), and lower bands."""

    upper: tuple[Decimal | None, ...]
    middle: tuple[Decimal | None, ...]
    lower: tuple[Decimal | None, ...]


def _float_to_decimal_or_none(val: float) -> Decimal | None:
    if not math.isfinite(val):
        return None
    return round_money(Decimal(f"{val:.12g}"))


def _validate_period(period: int, name: str, *, minimum: int = 1) -> None:
    if period < minimum:
        raise DomainValidationError(f"{name} must be >= {minimum}; got {period}.")


def sma(values: Sequence[Decimal], period: int) -> tuple[Decimal | None, ...]:
    """Simple Moving Average with exact warm-up (`None` for indices < period - 1)."""
    _validate_period(period, "period", minimum=1)
    n = len(values)
    out: list[Decimal | None] = [None] * n
    if n < period:
        return tuple(out)

    running = ZERO
    period_dec = Decimal(period)
    for idx, val in enumerate(values):
        running += val
        if idx >= period:
            running -= values[idx - period]
        if idx >= period - 1:
            out[idx] = round_money(running / period_dec)
    return tuple(out)


def ema(values: Sequence[Decimal], period: int) -> tuple[Decimal | None, ...]:
    """Exponential Moving Average seeded with initial SMA at index `period - 1`."""
    _validate_period(period, "period", minimum=1)
    n = len(values)
    out: list[Decimal | None] = [None] * n
    if n < period:
        return tuple(out)

    seed = sum(values[:period], ZERO) / Decimal(period)
    out[period - 1] = round_money(seed)
    alpha = Decimal("2") / Decimal(period + 1)
    one_minus_alpha = Decimal("1") - alpha

    prev_raw = seed
    for idx in range(period, n):
        cur_raw = alpha * values[idx] + one_minus_alpha * prev_raw
        out[idx] = round_money(cur_raw)
        prev_raw = cur_raw
    return tuple(out)


def rsi(closes: Sequence[Decimal], period: int = 14) -> tuple[Decimal | None, ...]:
    """Wilder's Relative Strength Index; warm-up is `period` bars (`None` for < period)."""
    _validate_period(period, "rsi_period", minimum=2)
    n = len(closes)
    out: list[Decimal | None] = [None] * n
    if n <= period:
        return tuple(out)

    gains: list[Decimal] = [ZERO] * n
    losses: list[Decimal] = [ZERO] * n
    for i in range(1, n):
        delta = closes[i] - closes[i - 1]
        if delta > ZERO:
            gains[i] = delta
        elif delta < ZERO:
            losses[i] = abs(delta)

    period_dec = Decimal(period)
    avg_gain = sum(gains[1 : period + 1], ZERO) / period_dec
    avg_loss = sum(losses[1 : period + 1], ZERO) / period_dec

    def _calc_rsi(ag: Decimal, al: Decimal) -> Decimal:
        if al == ZERO:
            return Decimal("100.00000000") if ag > ZERO else Decimal("50.00000000")
        rs = ag / al
        return round_money(Decimal("100") - (Decimal("100") / (Decimal("1") + rs)))

    out[period] = _calc_rsi(avg_gain, avg_loss)
    smooth = Decimal(period - 1)
    for i in range(period + 1, n):
        avg_gain = (avg_gain * smooth + gains[i]) / period_dec
        avg_loss = (avg_loss * smooth + losses[i]) / period_dec
        out[i] = _calc_rsi(avg_gain, avg_loss)
    return tuple(out)


def macd(
    closes: Sequence[Decimal],
    fast_period: int = 12,
    slow_period: int = 26,
    signal_period: int = 9,
) -> MacdSeries:
    """MACD line (`EMA(fast) - EMA(slow)`), signal (`EMA(signal)`), and histogram."""
    _validate_period(fast_period, "fast_period", minimum=1)
    _validate_period(slow_period, "slow_period", minimum=2)
    _validate_period(signal_period, "signal_period", minimum=1)
    if fast_period >= slow_period:
        raise DomainValidationError("MACD fast_period must be strictly less than slow_period.")

    n = len(closes)
    if n < slow_period:
        empty = tuple([None] * n)
        return MacdSeries(macd_line=empty, signal_line=empty, histogram=empty)

    # Keep unrounded internal EMA streams until signal/histogram output for precision.
    def _raw_ema(vals: Sequence[Decimal], period: int) -> list[Decimal | None]:
        res: list[Decimal | None] = [None] * len(vals)
        if len(vals) < period:
            return res
        cur = sum(vals[:period], ZERO) / Decimal(period)
        res[period - 1] = cur
        alpha = Decimal("2") / Decimal(period + 1)
        one_m = Decimal("1") - alpha
        for idx in range(period, len(vals)):
            cur = alpha * vals[idx] + one_m * cur
            res[idx] = cur
        return res

    fast_raw = _raw_ema(closes, fast_period)
    slow_raw = _raw_ema(closes, slow_period)
    macd_raw: list[Decimal | None] = [None] * n
    macd_non_null: list[Decimal] = []
    first_macd_idx: int | None = None
    for i in range(n):
        f_val = fast_raw[i]
        s_val = slow_raw[i]
        if f_val is not None and s_val is not None:
            diff = f_val - s_val
            macd_raw[i] = diff
            macd_non_null.append(diff)
            if first_macd_idx is None:
                first_macd_idx = i

    signal_raw: list[Decimal | None] = [None] * n
    if first_macd_idx is not None and len(macd_non_null) >= signal_period:
        sig_sub = _raw_ema(macd_non_null, signal_period)
        for offset, val in enumerate(sig_sub):
            signal_raw[first_macd_idx + offset] = val

    macd_out = tuple(round_money(v) if v is not None else None for v in macd_raw)
    sig_out = tuple(round_money(v) if v is not None else None for v in signal_raw)
    hist_out = tuple(
        round_money(m - s) if (m is not None and s is not None) else None
        for m, s in zip(macd_raw, signal_raw, strict=True)
    )
    return MacdSeries(macd_line=macd_out, signal_line=sig_out, histogram=hist_out)


def bollinger_bands(
    closes: Sequence[Decimal],
    period: int = 20,
    std_dev: Decimal = Decimal("2"),
) -> BollingerBandsSeries:
    """Bollinger Bands using SMA(period) and trailing population std (`ddof=0`)."""
    _validate_period(period, "period", minimum=2)
    if std_dev <= ZERO:
        raise DomainValidationError("Bollinger std_dev multiplier must be strictly positive.")

    n = len(closes)
    if n < period:
        empty = tuple([None] * n)
        return BollingerBandsSeries(upper=empty, middle=empty, lower=empty)

    series = pd.Series([float(c) for c in closes], dtype="float64")
    mid_s = series.rolling(window=period, min_periods=period).mean()
    std_s = series.rolling(window=period, min_periods=period).std(ddof=0)
    k = float(std_dev)
    upper_s = mid_s + k * std_s
    lower_s = mid_s - k * std_s

    upper_out = tuple(_float_to_decimal_or_none(float(x)) for x in upper_s.to_numpy())
    mid_out = tuple(_float_to_decimal_or_none(float(x)) for x in mid_s.to_numpy())
    lower_out = tuple(_float_to_decimal_or_none(float(x)) for x in lower_s.to_numpy())
    return BollingerBandsSeries(upper=upper_out, middle=mid_out, lower=lower_out)


def atr(bars: Sequence[MarketBar], period: int = 14) -> tuple[Decimal | None, ...]:
    """Wilder's Average True Range over OHLC bars; warm-up is `period - 1`."""
    _validate_period(period, "atr_period", minimum=1)
    n = len(bars)
    out: list[Decimal | None] = [None] * n
    if n < period:
        return tuple(out)

    trs: list[Decimal] = []
    for idx, bar in enumerate(bars):
        if idx == 0:
            tr = bar.high - bar.low
        else:
            prev_close = bars[idx - 1].close
            tr = max(
                bar.high - bar.low,
                abs(bar.high - prev_close),
                abs(bar.low - prev_close),
            )
        trs.append(tr)

    period_dec = Decimal(period)
    cur_atr = sum(trs[:period], ZERO) / period_dec
    out[period - 1] = round_money(cur_atr)
    smooth = Decimal(period - 1)
    for idx in range(period, n):
        cur_atr = (cur_atr * smooth + trs[idx]) / period_dec
        out[idx] = round_money(cur_atr)
    return tuple(out)


def rolling_volatility(
    closes: Sequence[Decimal],
    period: int = 20,
    annualization_factor: int = 252,
) -> tuple[Decimal | None, ...]:
    """Annualized sample volatility (`ddof=1`) of simple close-to-close returns."""
    _validate_period(period, "volatility_period", minimum=2)
    _validate_period(annualization_factor, "annualization_factor", minimum=1)
    n = len(closes)
    if n <= period:
        return tuple([None] * n)

    series = pd.Series([float(c) for c in closes], dtype="float64")
    returns = series.pct_change()
    vol = returns.rolling(window=period, min_periods=period).std(ddof=1) * math.sqrt(
        annualization_factor
    )
    arr: Any = np.asarray(vol.to_numpy(), dtype=np.float64)
    return tuple(_float_to_decimal_or_none(float(x)) for x in arr)


def volume_ma(bars: Sequence[MarketBar], period: int = 20) -> tuple[Decimal | None, ...]:
    """Simple Moving Average of bar volume with exact warm-up `period - 1`."""
    return sma([b.volume for b in bars], period)
