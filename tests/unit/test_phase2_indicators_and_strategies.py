"""Unit tests for Phase 2 technical indicators and deterministic research strategies."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
import math

import pytest

from backend.core.domain import AssetClass, InstrumentId, InstrumentSpec, MarketBar, MarketRegion
from backend.core.exceptions import DomainValidationError, ResourceNotFoundError
from backend.research.indicators import (
    atr,
    bollinger_bands,
    ema,
    macd,
    rolling_volatility,
    rsi,
    sma,
    volume_ma,
)
from backend.strategies.base import StrategyContext
from backend.strategies.registry import StrategyRegistry


def _make_bars(
    closes: list[str],
    *,
    volumes: list[str] | None = None,
    spread: str = "2.00",
) -> list[MarketBar]:
    inst_id = InstrumentId("TEST", "NSE", MarketRegion.INDIA, AssetClass.EQUITY, "INR")
    start = datetime(2026, 1, 1, 10, 0, tzinfo=UTC)
    spr = Decimal(spread)
    bars: list[MarketBar] = []
    for idx, c_str in enumerate(closes):
        c = Decimal(c_str)
        vol = Decimal(volumes[idx]) if volumes is not None else Decimal("1000")
        bars.append(
            MarketBar(
                instrument=inst_id,
                timestamp=start + timedelta(days=idx),
                open=c - Decimal("0.50"),
                high=c + spr,
                low=c - spr,
                close=c,
                volume=vol,
            )
        )
    return bars


def _spec() -> InstrumentSpec:
    return InstrumentSpec(
        instrument_id=InstrumentId("TEST", "NSE", MarketRegion.INDIA, AssetClass.EQUITY, "INR"),
        tick_size=Decimal("0.05"),
        lot_size=Decimal("1"),
        calendar_code="NSE_CASH",
        timezone="Asia/Kolkata",
    )


def test_indicators_match_reference_values_and_warmup_periods() -> None:
    """Verify exact reference math and warm-up None handling for all 8 indicators."""
    closes = [Decimal(str(x)) for x in [10, 11, 12, 13, 14, 15]]

    # 1. SMA(3): warm-up = 2 -> [None, None, 11, 12, 13, 14]
    sma_3 = sma(closes, 3)
    assert sma_3 == (
        None,
        None,
        Decimal("11.00000000"),
        Decimal("12.00000000"),
        Decimal("13.00000000"),
        Decimal("14.00000000"),
    )

    # 2. EMA(3): seed=11, alpha=2/4=0.5 -> [None, None, 11, 12, 13, 14]
    # Because constant slope +1 with alpha=0.5 yields EMA(t) = (13+12)/2 = 12.5? Wait:
    # t=2: 11; t=3: 0.5*13 + 0.5*11 = 12; t=4: 0.5*14 + 0.5*12 = 13; t=5: 0.5*15 + 0.5*13 = 14!
    ema_3 = ema(closes, 3)
    assert ema_3[:2] == (None, None)
    assert ema_3[2] == Decimal("11.00000000")
    assert ema_3[3] == Decimal("12.00000000")
    assert ema_3[5] == Decimal("14.00000000")

    # 3. RSI(3) on strictly rising closes -> 100 after warm-up of 3 bars
    rsi_up = rsi(closes, 3)
    assert rsi_up[:3] == (None, None, None)
    assert rsi_up[3] == Decimal("100.00000000")

    # RSI mixed moves: gains=[1, 0, 2], losses=[0, 1, 0] -> avg_g=1, avg_l=1/3 -> RS=3 -> RSI=75
    mixed = [Decimal(str(x)) for x in [10, 11, 10, 12, 12]]
    rsi_mix = rsi(mixed, 3)
    assert rsi_mix[:3] == (None, None, None)
    assert rsi_mix[3] == Decimal("75.00000000")

    # 4. Bollinger Bands(3, k=2) on [10, 12, 14]: mean=12, pop std=sqrt((4+0+4)/3)=sqrt(8/3)
    bb_closes = [Decimal(str(x)) for x in [10, 12, 14, 16]]
    bb = bollinger_bands(bb_closes, 3, Decimal("2"))
    assert bb.middle[:2] == (None, None)
    assert bb.middle[2] == Decimal("12.00000000")
    expected_std = math.sqrt(8.0 / 3.0)
    assert abs(float(bb.upper[2] or 0) - (12.0 + 2.0 * expected_std)) < 1e-6
    assert abs(float(bb.lower[2] or 0) - (12.0 - 2.0 * expected_std)) < 1e-6

    # 5. MACD(2, 4, 2): macd starts at index 3 (slow-1=3), signal starts at index 4 (slow+sig-2=4)
    macd_res = macd([Decimal(str(x)) for x in [10, 11, 13, 16, 20, 25]], 2, 4, 2)
    assert macd_res.macd_line[:3] == (None, None, None)
    assert macd_res.macd_line[3] is not None
    assert macd_res.signal_line[:4] == (None, None, None, None)
    assert macd_res.signal_line[4] is not None
    assert macd_res.histogram[4] is not None

    # 6. ATR(3) & Volume MA(3)
    bars = _make_bars(["10", "11", "12", "13", "14"], volumes=["100", "200", "300", "400", "500"])
    atr_vals = atr(bars, 3)
    assert atr_vals[:2] == (None, None)
    # All TRs = H-L = (C+2)-(C-2) = 4 since C changes by +1 (< 2)
    assert atr_vals[2] == Decimal("4.00000000")
    assert atr_vals[4] == Decimal("4.00000000")

    vma = volume_ma(bars, 3)
    assert vma[:2] == (None, None)
    assert vma[2] == Decimal("200.00000000")
    assert vma[4] == Decimal("400.00000000")

    # 7. Rolling volatility(3, ann=252) on non-uniform returns
    vol_bars = _make_bars(["100", "110", "105", "115.5", "110"])
    rvol = rolling_volatility([b.close for b in vol_bars], period=3, annualization_factor=252)
    assert rvol[:3] == (None, None, None)
    rets = [0.10, (105.0 - 110.0) / 110.0, (115.5 - 105.0) / 105.0]
    mean_r = sum(rets) / 3.0
    sample_std = math.sqrt(sum((r - mean_r) ** 2 for r in rets) / 2.0)
    assert abs(float(rvol[3] or 0) - sample_std * math.sqrt(252.0)) < 1e-6


def test_all_indicators_have_zero_lookahead_causal_prefix_invariance() -> None:
    """Indicator values at bar `t` on full data MUST match values computed on `bars[:t+1]`."""
    bars = _make_bars(
        [
            "100",
            "102",
            "101",
            "104",
            "108",
            "107",
            "105",
            "103",
            "106",
            "110",
            "112",
            "111",
            "115",
            "114",
            "118",
            "120",
            "119",
            "121",
            "123",
            "122",
        ],
        volumes=[str(1000 + i * 50) for i in range(20)],
    )
    closes = [b.close for b in bars]

    full_sma = sma(closes, 5)
    full_ema = ema(closes, 5)
    full_rsi = rsi(closes, 5)
    full_macd = macd(closes, 3, 6, 3)
    full_bb = bollinger_bands(closes, 5, Decimal("2"))
    full_atr = atr(bars, 5)
    full_vol = rolling_volatility(closes, 5, 252)
    full_vma = volume_ma(bars, 5)

    for t in range(len(bars)):
        prefix_bars = bars[: t + 1]
        prefix_closes = [b.close for b in prefix_bars]
        assert sma(prefix_closes, 5)[-1] == full_sma[t]
        assert ema(prefix_closes, 5)[-1] == full_ema[t]
        assert rsi(prefix_closes, 5)[-1] == full_rsi[t]
        p_macd = macd(prefix_closes, 3, 6, 3)
        assert p_macd.macd_line[-1] == full_macd.macd_line[t]
        assert p_macd.signal_line[-1] == full_macd.signal_line[t]
        p_bb = bollinger_bands(prefix_closes, 5, Decimal("2"))
        assert p_bb.upper[-1] == full_bb.upper[t]
        assert p_bb.lower[-1] == full_bb.lower[t]
        assert atr(prefix_bars, 5)[-1] == full_atr[t]
        assert rolling_volatility(prefix_closes, 5, 252)[-1] == full_vol[t]
        assert volume_ma(prefix_bars, 5)[-1] == full_vma[t]


def test_strategy_registry_validation_and_signal_generation() -> None:
    """All 5 built-in strategies validate params strictly and generate deterministic signals."""
    metas = StrategyRegistry.list_metadata()
    assert {m.strategy_id for m in metas} == {
        "bollinger_mean_reversion",
        "ema_crossover",
        "macd_crossover",
        "rsi_threshold",
        "sma_crossover",
    }

    with pytest.raises(ResourceNotFoundError):
        StrategyRegistry.create("__import__('os').system('echo pwned')")

    with pytest.raises(DomainValidationError, match="Unknown parameter"):
        StrategyRegistry.create("sma_crossover", params={"fast_period": 5, "evil": "x"})

    with pytest.raises(DomainValidationError, match="fast_period < slow_period"):
        StrategyRegistry.create("sma_crossover", params={"fast_period": 20, "slow_period": 10})

    with pytest.raises(DomainValidationError, match="must be <= 49"):
        StrategyRegistry.create("rsi_threshold", params={"oversold": "75", "overbought": "65"})

    spec = _spec()
    # SMA crossover BUY signal when declining prices suddenly break upward
    sma_strat = StrategyRegistry.create(
        "sma_crossover", params={"fast_period": 2, "slow_period": 4, "allocation_pct": "0.90"}
    )
    up_bars = _make_bars(["100", "98", "96", "95", "110"])
    sig_buy = sma_strat.evaluate_bar(
        StrategyContext(
            instrument=spec,
            timeframe="1d",
            bars_up_to_now=up_bars,
            position_quantity=Decimal("0"),
            available_cash=Decimal("10000"),
            equity_value=Decimal("10000"),
        )
    )
    assert sig_buy.action == "BUY"
    assert sig_buy.target_allocation_pct == Decimal("0.90")

    # Bollinger Bands mean-reversion BUY when close dips <= lower band
    bb_strat = StrategyRegistry.create(
        "bollinger_mean_reversion", params={"period": 4, "std_dev": "1.5"}
    )
    dip_bars = _make_bars(["100", "100", "100", "85"])
    assert (
        bb_strat.evaluate_bar(
            StrategyContext(
                instrument=spec,
                timeframe="1d",
                bars_up_to_now=dip_bars,
                position_quantity=Decimal("0"),
                available_cash=Decimal("10000"),
                equity_value=Decimal("10000"),
            )
        ).action
        == "BUY"
    )
