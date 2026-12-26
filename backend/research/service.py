"""Research indicator calculation service bound to versioned historical datasets."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
import uuid

from sqlalchemy.orm import Session

from backend.core.domain import MarketBar
from backend.core.exceptions import DomainValidationError
from backend.market_data.datasets import HistoricalDatasetService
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

SUPPORTED_INDICATORS: frozenset[str] = frozenset(
    {"sma", "ema", "rsi", "macd", "bbands", "atr", "volatility", "volume_ma"}
)


@dataclass(frozen=True, slots=True)
class IndicatorCalculationResult:
    """Aligned indicator outputs for a historical dataset slice."""

    dataset_id: uuid.UUID
    dataset_version: int
    timeframe: str
    timestamps: tuple[datetime, ...]
    closes: tuple[Decimal, ...]
    series: dict[str, tuple[Decimal | None, ...]]
    adjustment_provenance: dict[str, object] | None = None


class ResearchIndicatorService:
    """Computes validated technical indicators over persisted HistoricalDatasetModel bars."""

    def __init__(self, dataset_service: HistoricalDatasetService | None = None) -> None:
        self._datasets = dataset_service or HistoricalDatasetService()

    def calculate_for_dataset(
        self,
        session: Session,
        *,
        dataset_id: uuid.UUID,
        indicators: Sequence[str],
        sma_period: int = 20,
        ema_period: int = 20,
        rsi_period: int = 14,
        macd_fast: int = 12,
        macd_slow: int = 26,
        macd_signal: int = 9,
        bb_period: int = 20,
        bb_std_dev: Decimal = Decimal("2"),
        atr_period: int = 14,
        volatility_period: int = 20,
        volume_ma_period: int = 20,
        start: datetime | None = None,
        end: datetime | None = None,
        adjustment_mode: str = "DATASET_DEFAULT",
        ca_eligibility_policy: str = "VERIFIED_ONLY",
        include_unverified_ca: bool = False,
        include_dividend_adjustments: bool = False,
        ca_cutoff_mode: str = "POINT_IN_TIME",
        ca_cutoff_date: date | None = None,
    ) -> IndicatorCalculationResult:
        """Compute requested indicators strictly from dataset OHLCV history."""
        if not indicators:
            raise DomainValidationError("At least one indicator name must be requested.")
        cleaned = [item.strip().lower() for item in indicators if item.strip()]
        unknown = [item for item in cleaned if item not in SUPPORTED_INDICATORS]
        if unknown:
            raise DomainValidationError(
                f"Unsupported indicator(s) {unknown}; valid: {sorted(SUPPORTED_INDICATORS)}."
            )

        dataset, _inst, bars, ca_prov = self._datasets.load_market_bars_with_ca_provenance(
            session,
            dataset_id,
            start=start,
            end=end,
            adjustment_mode=adjustment_mode,
            ca_eligibility_policy=ca_eligibility_policy,
            include_unverified_ca=include_unverified_ca,
            include_dividend_adjustments=include_dividend_adjustments,
            ca_cutoff_mode=ca_cutoff_mode,
            ca_cutoff_date=ca_cutoff_date,
        )
        series = self.compute_indicator_map(
            bars,
            indicators=cleaned,
            sma_period=sma_period,
            ema_period=ema_period,
            rsi_period=rsi_period,
            macd_fast=macd_fast,
            macd_slow=macd_slow,
            macd_signal=macd_signal,
            bb_period=bb_period,
            bb_std_dev=bb_std_dev,
            atr_period=atr_period,
            volatility_period=volatility_period,
            volume_ma_period=volume_ma_period,
        )
        return IndicatorCalculationResult(
            dataset_id=dataset.id,
            dataset_version=dataset.version,
            timeframe=dataset.timeframe,
            timestamps=tuple(b.timestamp for b in bars),
            closes=tuple(b.close for b in bars),
            series=series,
            adjustment_provenance=ca_prov,
        )

    @staticmethod
    def compute_indicator_map(
        bars: Sequence[MarketBar],
        *,
        indicators: Sequence[str],
        sma_period: int = 20,
        ema_period: int = 20,
        rsi_period: int = 14,
        macd_fast: int = 12,
        macd_slow: int = 26,
        macd_signal: int = 9,
        bb_period: int = 20,
        bb_std_dev: Decimal = Decimal("2"),
        atr_period: int = 14,
        volatility_period: int = 20,
        volume_ma_period: int = 20,
    ) -> dict[str, tuple[Decimal | None, ...]]:
        """Pure indicator calculation map aligned 1:1 with `bars`."""
        closes = [b.close for b in bars]
        annual_factor = 252
        out: dict[str, tuple[Decimal | None, ...]] = {}
        for name in indicators:
            if name == "sma":
                out[f"sma_{sma_period}"] = sma(closes, sma_period)
            elif name == "ema":
                out[f"ema_{ema_period}"] = ema(closes, ema_period)
            elif name == "rsi":
                out[f"rsi_{rsi_period}"] = rsi(closes, rsi_period)
            elif name == "macd":
                m = macd(closes, macd_fast, macd_slow, macd_signal)
                out["macd_line"] = m.macd_line
                out["macd_signal"] = m.signal_line
                out["macd_histogram"] = m.histogram
            elif name == "bbands":
                bb = bollinger_bands(closes, bb_period, bb_std_dev)
                out["bb_upper"] = bb.upper
                out["bb_middle"] = bb.middle
                out["bb_lower"] = bb.lower
            elif name == "atr":
                out[f"atr_{atr_period}"] = atr(bars, atr_period)
            elif name == "volatility":
                out[f"volatility_{volatility_period}"] = rolling_volatility(
                    closes, volatility_period, annual_factor
                )
            elif name == "volume_ma":
                out[f"volume_ma_{volume_ma_period}"] = volume_ma(bars, volume_ma_period)
        return out
