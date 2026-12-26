"""Phase 5 long-only, cash-settled multi-sleeve portfolio research and optimization."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import ROUND_FLOOR, Decimal
import math
import uuid
from zoneinfo import ZoneInfo

import numpy as np
from scipy import optimize
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.backtesting.engine import BacktestingEngine
from backend.backtesting.metrics import compute_periods_per_year
from backend.core.config import Settings, get_settings
from backend.core.domain import AssetClass
from backend.core.exceptions import ConflictError, DomainValidationError, ResourceNotFoundError
from backend.core.money import ZERO, format_decimal, round_money
from backend.market_data.calendars import MarketCalendarService
from backend.market_data.datasets import HistoricalDatasetService
from backend.monitoring.audit import AuditService
from backend.research.context_loader import (
    ResearchConcurrencyGuard,
    load_simulation_context,
    serialize_json_value,
)
from backend.storage.models.instruments import InstrumentModel
from backend.storage.models.phase5_research import (
    PortfolioResearchRunModel,
    ResearchExperimentModel,
)
from backend.storage.models.research import BacktestEquityPointModel, BacktestRunModel

PORTFOLIO_METHODS: tuple[str, ...] = (
    "EQUAL_WEIGHT",
    "INVERSE_VOLATILITY",
    "MIN_VARIANCE",
    "RISK_PARITY",
    "MAX_SHARPE",
)


@dataclass(frozen=True)
class PortfolioSleeveSpec:
    """In-memory strategy+dataset sleeve when researching portfolios directly from datasets."""

    label: str
    dataset_id: uuid.UUID
    strategy_id: str
    strategy_params: dict[str, object] | None = None
    initial_capital: Decimal = Decimal("100000.00")
    slippage_bps: Decimal = Decimal("5")
    gap_policy: str = "REJECT_INCOMPLETE"


@dataclass(frozen=True)
class _SleeveMetadata:
    """Validated metadata and return map for a single portfolio sleeve."""

    label: str
    timeframe: str
    currency: str
    calendar_code: str
    timezone: str
    session_minutes_per_day: int
    returns_by_timestamp: dict[datetime, float]


def _extract_validated_return_series(
    label: str,
    equity_points: Sequence[object],
) -> dict[datetime, float]:
    """Validate strictly ascending non-duplicate timestamps and finite returns."""
    if len(equity_points) < 2:
        raise DomainValidationError(f"Sleeve '{label}' has fewer than 2 equity observations.")

    returns_map: dict[datetime, float] = {}
    prev_ts: datetime | None = None
    prev_eq: float | None = None

    for pt in equity_points:
        raw_ts = pt.bar_timestamp  # type: ignore[attr-defined]
        ts_utc = (raw_ts if raw_ts.tzinfo else raw_ts.replace(tzinfo=UTC)).astimezone(UTC)
        cur_eq = float(pt.equity)  # type: ignore[attr-defined]
        if not math.isfinite(cur_eq) or cur_eq <= 0.0:
            raise DomainValidationError(
                f"Sleeve '{label}' contains invalid non-positive or non-finite equity at "
                f"{ts_utc.isoformat()}."
            )
        if prev_ts is not None and prev_eq is not None:
            if ts_utc == prev_ts:
                raise DomainValidationError(
                    f"Sleeve '{label}' contains duplicate timestamp {ts_utc.isoformat()}."
                )
            if ts_utc < prev_ts:
                raise DomainValidationError(
                    f"Sleeve '{label}' has non-chronological timestamps at {ts_utc.isoformat()}."
                )
            ret = (cur_eq - prev_eq) / prev_eq
            if not math.isfinite(ret):
                raise DomainValidationError(
                    f"Sleeve '{label}' produced non-finite return at {ts_utc.isoformat()}."
                )
            returns_map[ts_utc] = ret
        prev_ts = ts_utc
        prev_eq = cur_eq

    return returns_map


def _validate_portfolio_compatibility(
    sleeves_meta: Sequence[_SleeveMetadata],
    *,
    allow_mixed_currencies: bool = False,
) -> tuple[str, str, str, str, int]:
    """Enforce compatible currency (unless FX conversion configured), timeframe & calendar."""
    currencies = sorted({m.currency for m in sleeves_meta})
    if len(currencies) != 1 and not allow_mixed_currencies:
        raise DomainValidationError(
            "Unsupported mixed-currency portfolio configuration: sleeves span currencies "
            f"{currencies} without a configured FX conversion dataset (FX conversion unsupported)."
        )

    timeframes = sorted({m.timeframe for m in sleeves_meta})
    if len(timeframes) != 1:
        raise DomainValidationError(
            f"Incompatible portfolio sleeve timeframes: {timeframes}. "
            "All sleeves must share the same observation frequency."
        )

    calendars = sorted({m.calendar_code for m in sleeves_meta})
    timezones = sorted({m.timezone for m in sleeves_meta})
    if len(calendars) != 1 or len(timezones) != 1:
        raise DomainValidationError(
            f"Incompatible portfolio exchange calendars/timezones: calendars={calendars}, "
            f"timezones={timezones}. Calendar alignment cannot be mixed silently."
        )

    session_mins = sorted({m.session_minutes_per_day for m in sleeves_meta})
    if len(session_mins) != 1:
        raise DomainValidationError(
            f"Incompatible portfolio session_minutes_per_day assumptions: {session_mins}."
        )

    return currencies[0], timeframes[0], calendars[0], timezones[0], session_mins[0]


def _load_and_apply_fx_conversions(
    session: Session,
    sleeves_meta: Sequence[_SleeveMetadata],
    *,
    target_currency: str | None,
    fx_dataset_by_currency: dict[str, uuid.UUID] | None,
    common_timeframe: str,
    common_calendar_code: str,
    common_timezone: str,
) -> tuple[list[_SleeveMetadata], str, str, list[dict[str, object]], list[str]]:
    """Convert non-base sleeves strictly via persisted AssetClass.FX datasets; never invent FX."""
    currencies = sorted({m.currency for m in sleeves_meta})
    fx_map = {k.strip().upper(): v for k, v in (fx_dataset_by_currency or {}).items()}
    if target_currency is not None:
        base_ccy = target_currency.strip().upper()
        if len(base_ccy) != 3:
            raise DomainValidationError("target_currency must be a 3-letter ISO currency code.")
    else:
        base_ccy = currencies[0]

    needs_fx = any(m.currency != base_ccy for m in sleeves_meta)
    if not needs_fx:
        return (
            list(sleeves_meta),
            base_ccy,
            "COMMON_CURRENCY_REQUIRED_NO_SYNTHETIC_FX",
            [],
            [],
        )

    if not fx_map:
        raise DomainValidationError(
            "Unsupported mixed-currency portfolio configuration: sleeves span currencies "
            f"{currencies} targeting '{base_ccy}' without configured FX conversion datasets."
        )

    ds_svc = HistoricalDatasetService()
    fx_returns_cache: dict[str, tuple[dict[datetime, float], dict[str, object]]] = {}
    warnings: list[str] = []
    fx_provenance: list[dict[str, object]] = []
    converted: list[_SleeveMetadata] = []

    for m in sleeves_meta:
        if m.currency == base_ccy:
            converted.append(m)
            continue

        fx_ds_id = fx_map.get(m.currency)
        if fx_ds_id is None:
            raise DomainValidationError(
                f"Unsupported mixed-currency portfolio configuration: missing FX conversion "
                f"dataset for '{m.currency}->{base_ccy}'."
            )

        if m.currency not in fx_returns_cache:
            fx_ds, fx_inst, fx_bars = ds_svc.load_market_bars(session, fx_ds_id)
            if fx_ds.status not in {"VALID", "INCOMPLETE_GAPS"} or fx_ds.rejected_count > 0:
                raise DomainValidationError(
                    f"FX conversion dataset '{fx_ds.id}' has status '{fx_ds.status}' "
                    "and cannot be used."
                )
            if (
                fx_inst.calendar_code.strip().upper() != common_calendar_code
                or fx_inst.timezone.strip() != common_timezone
            ):
                raise DomainValidationError(
                    f"FX dataset '{fx_ds.id}' calendar/timezone "
                    f"({fx_inst.calendar_code}/{fx_inst.timezone}) does not match portfolio "
                    f"sleeves ({common_calendar_code}/{common_timezone})."
                )
            if fx_inst.asset_class.strip().upper() != AssetClass.FX.value:
                raise DomainValidationError(
                    f"FX conversion dataset '{fx_ds.id}' references non-FX instrument "
                    f"'{fx_inst.symbol}' ({fx_inst.asset_class})."
                )
            if not fx_inst.base_currency or not fx_inst.quote_currency:
                raise DomainValidationError(
                    f"FX instrument '{fx_inst.symbol}' ({fx_inst.id}) lacks explicit "
                    "base_currency/quote_currency metadata; cannot infer pair direction "
                    "from symbol."
                )
            fx_base = fx_inst.base_currency.strip().upper()
            fx_quote = fx_inst.quote_currency.strip().upper()
            if fx_base == fx_quote or len(fx_base) != 3 or len(fx_quote) != 3:
                raise DomainValidationError(
                    f"FX instrument '{fx_inst.symbol}' has invalid base/quote metadata "
                    f"({fx_base}/{fx_quote})."
                )
            if fx_base == base_ccy and fx_quote == m.currency:
                raise DomainValidationError(
                    f"Reversed FX currency pair '{fx_inst.symbol}' ({fx_base}/{fx_quote}) "
                    f"cannot be used for {m.currency}->{base_ccy} conversion; "
                    f"expected {m.currency}/{base_ccy}."
                )
            if fx_base != m.currency:
                raise DomainValidationError(
                    f"Incorrect FX base currency '{fx_base}' on '{fx_inst.symbol}' for "
                    f"{m.currency}->{base_ccy} conversion; expected '{m.currency}'."
                )
            if fx_quote != base_ccy or fx_inst.currency.strip().upper() != base_ccy:
                raise DomainValidationError(
                    f"Incorrect FX quote currency '{fx_quote}' on '{fx_inst.symbol}' for "
                    f"{m.currency}->{base_ccy} conversion; expected '{base_ccy}'."
                )
            if fx_ds.timeframe.strip() != common_timeframe:
                raise DomainValidationError(
                    f"FX dataset '{fx_ds.id}' timeframe '{fx_ds.timeframe}' does not match "
                    f"portfolio timeframe '{common_timeframe}'."
                )
            if len(fx_bars) < 2:
                raise DomainValidationError(
                    f"FX dataset '{fx_ds.id}' contains fewer than 2 chronological bars."
                )

            gap_before_ts_set: set[datetime] = set()
            gap_missing_dates: list[date] = []
            if fx_ds.missing_bars_count > 0:
                fx_cal = MarketCalendarService().get_calendar(session, fx_inst.calendar_code)
                fx_tz = ZoneInfo(fx_cal.timezone)
                fx_gaps = ds_svc._detect_missing_gaps(
                    session=session,
                    cal=fx_cal,
                    timeframe=fx_ds.timeframe,
                    bars=fx_bars,
                )
                for fg in fx_gaps:
                    if fg.get("type") == "intraday_gap" and "before" in fg:
                        gap_before_ts_set.add(
                            datetime.fromisoformat(str(fg["before"])).astimezone(UTC)
                        )
                    elif fg.get("type") == "missing_session" and "date" in fg:
                        gap_missing_dates.append(date.fromisoformat(str(fg["date"])))
            else:
                fx_tz = None

            fx_ret_map: dict[datetime, float] = {}
            prev_ts: datetime | None = None
            prev_close: float | None = None
            for bar in fx_bars:
                ts_utc = (
                    bar.timestamp if bar.timestamp.tzinfo else bar.timestamp.replace(tzinfo=UTC)
                ).astimezone(UTC)
                cur_close = float(bar.close)
                if not math.isfinite(cur_close) or cur_close <= 0.0:
                    raise DomainValidationError(
                        f"FX dataset '{fx_ds.id}' has invalid close price at {ts_utc.isoformat()}."
                    )
                if prev_ts is not None and prev_close is not None:
                    if ts_utc <= prev_ts:
                        raise DomainValidationError(
                            f"FX dataset '{fx_ds.id}' has non-ascending/duplicate timestamps."
                        )
                    spans_gap = ts_utc in gap_before_ts_set
                    if not spans_gap and fx_tz is not None and gap_missing_dates:
                        prev_d = prev_ts.astimezone(fx_tz).date()
                        cur_d = ts_utc.astimezone(fx_tz).date()
                        spans_gap = any(prev_d < md < cur_d for md in gap_missing_dates)
                    if not spans_gap:
                        fx_ret = (cur_close - prev_close) / prev_close
                        if not math.isfinite(fx_ret):
                            raise DomainValidationError(
                                f"FX dataset '{fx_ds.id}' produced non-finite FX return."
                            )
                        fx_ret_map[ts_utc] = fx_ret
                prev_ts = ts_utc
                prev_close = cur_close

            prov = {
                "from_currency": m.currency,
                "to_currency": base_ccy,
                "conversion_direction": f"{m.currency}->{base_ccy}",
                "fx_pair": f"{fx_base}/{fx_quote}",
                "fx_base_currency": fx_base,
                "fx_quote_currency": fx_quote,
                "fx_dataset_id": str(fx_ds.id),
                "fx_dataset_version": fx_ds.version,
                "fx_checksum_sha256": fx_ds.checksum_sha256,
                "fx_symbol": fx_inst.symbol,
                "fx_source": fx_ds.source,
            }
            fx_returns_cache[m.currency] = (fx_ret_map, prov)
            fx_provenance.append(prov)
            if fx_ds.missing_bars_count > 0:
                warnings.append(
                    f"FX dataset '{fx_inst.symbol}' has {fx_ds.missing_bars_count} missing bars; "
                    "non-overlapping timestamps are excluded without synthetic interpolation."
                )

        fx_ret_map, _ = fx_returns_cache[m.currency]
        aligned_conv: dict[datetime, float] = {}
        for ts, r_asset in m.returns_by_timestamp.items():
            if ts not in fx_ret_map:
                continue
            r_fx = fx_ret_map[ts]
            conv_ret = ((1.0 + r_asset) * (1.0 + r_fx)) - 1.0
            if not math.isfinite(conv_ret):
                raise DomainValidationError(
                    f"FX-converted return for '{m.label}' is non-finite at {ts.isoformat()}."
                )
            aligned_conv[ts] = conv_ret

        dropped_fx = len(m.returns_by_timestamp) - len(aligned_conv)
        if dropped_fx > 0:
            warnings.append(
                f"Sleeve '{m.label}' excluded {dropped_fx} return(s) lacking matching "
                f"persisted FX observations ({m.currency}->{base_ccy}); no FX rates fabricated."
            )
        converted.append(
            _SleeveMetadata(
                label=m.label,
                timeframe=m.timeframe,
                currency=base_ccy,
                calendar_code=m.calendar_code,
                timezone=m.timezone,
                session_minutes_per_day=m.session_minutes_per_day,
                returns_by_timestamp=aligned_conv,
            )
        )

    return (
        converted,
        base_ccy,
        f"PERSISTED_FX_DATASETS_TO_{base_ccy}",
        fx_provenance,
        warnings,
    )


def _safe_dec_str(val: float) -> str:
    """Convert finite scalar within Decimal storage bounds or return Unavailable."""
    if not math.isfinite(val) or abs(val) > 1e11:
        return "Unavailable"
    return format_decimal(round_money(Decimal(str(val))))


def _portfolio_window_metrics(
    port_returns: np.ndarray,
    periods_per_year: float | None,
    risk_free_rate: float = 0.0,
) -> dict[str, object]:
    """Compute realized return, volatility, Sharpe, and max drawdown on an equity return slice."""
    if len(port_returns) < 2 or not np.all(np.isfinite(port_returns)):
        return {
            "bars_count": len(port_returns),
            "total_return_pct": "Unavailable",
            "annualized_return_pct": "Unavailable",
            "annualized_volatility_pct": "Unavailable",
            "sharpe_ratio": "Unavailable",
            "max_drawdown_pct": "Unavailable",
            "annualization_status": "UNAVAILABLE",
        }
    with np.errstate(over="ignore", invalid="ignore"):
        equity = np.cumprod(1.0 + port_returns)
    if not np.all(np.isfinite(equity)):
        return {
            "bars_count": len(port_returns),
            "total_return_pct": "Unavailable",
            "annualized_return_pct": "Unavailable",
            "annualized_volatility_pct": "Unavailable",
            "sharpe_ratio": "Unavailable",
            "max_drawdown_pct": "Unavailable",
            "annualization_status": "UNAVAILABLE",
        }
    total_ret = (equity[-1] - 1.0) * 100.0
    mean_r = float(np.mean(port_returns))
    std_r = float(np.std(port_returns, ddof=1))
    full_eq = np.concatenate([[1.0], equity])
    peaks = np.maximum.accumulate(full_eq)
    raw_dd = np.where(peaks > 0, (peaks - full_eq) / peaks, 1.0)
    dd = min(100.0, max(0.0, float(np.max(raw_dd)) * 100.0))

    if periods_per_year is None:
        ann_ret_str = "Unavailable"
        ann_vol_str = "Unavailable"
        sharpe_str = "Unavailable"
        ann_status = "UNAVAILABLE"
    else:
        if equity[-1] > 0:
            try:
                ann_ret = (
                    math.pow(float(equity[-1]), periods_per_year / len(port_returns)) - 1.0
                ) * 100.0
                ann_ret_str = _safe_dec_str(ann_ret)
            except (OverflowError, ValueError):
                ann_ret_str = "Unavailable"
        else:
            ann_ret_str = "-100.00000000"
        rf_period = ((1.0 + risk_free_rate) ** (1.0 / periods_per_year)) - 1.0
        ann_vol = std_r * math.sqrt(periods_per_year) * 100.0
        sharpe = (
            ((mean_r - rf_period) / std_r) * math.sqrt(periods_per_year) if std_r > 1e-12 else None
        )
        ann_vol_str = _safe_dec_str(ann_vol)
        sharpe_str = _safe_dec_str(sharpe) if sharpe is not None else "Unavailable"
        ann_status = "AVAILABLE"

    return {
        "bars_count": len(port_returns),
        "total_return_pct": _safe_dec_str(float(total_ret)),
        "annualized_return_pct": ann_ret_str,
        "annualized_volatility_pct": ann_vol_str,
        "sharpe_ratio": sharpe_str,
        "max_drawdown_pct": _safe_dec_str(dd),
        "annualization_status": ann_status,
    }


def project_onto_bounded_simplex(
    raw_weights: np.ndarray,
    min_w: float,
    max_w: float,
) -> np.ndarray:
    """Euclidean projection onto {w : min_w <= w_i <= max_w, sum(w) == 1}."""
    n = len(raw_weights)
    if n == 0:
        raise DomainValidationError("Cannot project empty portfolio weights.")
    if not np.all(np.isfinite(raw_weights)):
        raise DomainValidationError("Portfolio optimizer produced non-finite weights.")
    if min_w * n > 1.0 + 1e-9 or max_w * n < 1.0 - 1e-9:
        raise DomainValidationError(
            f"Infeasible bounded simplex: n={n}, min_w={min_w}, max_w={max_w}."
        )
    if abs(min_w * n - 1.0) <= 1e-9:
        return np.full(n, min_w, dtype=float)
    if abs(max_w * n - 1.0) <= 1e-9:
        return np.full(n, max_w, dtype=float)

    lo_nu = float(np.min(raw_weights - max_w)) - 1.0
    hi_nu = float(np.max(raw_weights - min_w)) + 1.0
    for _ in range(120):
        mid = 0.5 * (lo_nu + hi_nu)
        s = float(np.sum(np.clip(raw_weights - mid, min_w, max_w)))
        if s > 1.0:
            lo_nu = mid
        else:
            hi_nu = mid
    proj = np.clip(raw_weights - 0.5 * (lo_nu + hi_nu), min_w, max_w)
    if not np.all(np.isfinite(proj)):
        raise DomainValidationError("Bounded-simplex projection produced non-finite weights.")
    return np.asarray(proj, dtype=float)


def _normalize_weights_decimal(
    raw_weights: np.ndarray,
    labels: list[str],
    min_w: Decimal,
    max_w: Decimal,
) -> tuple[np.ndarray, dict[str, str]]:
    """Project onto bounded simplex and round to exact 10^-8 Decimal weights within bounds."""
    scale = 100_000_000
    tick = Decimal("0.00000001")
    min_q = min_w.quantize(tick)
    max_q = max_w.quantize(tick)
    min_ticks = int(min_q * scale)
    max_ticks = int(max_q * scale)
    n = len(labels)
    if min_ticks * n > scale or max_ticks * n < scale:
        raise DomainValidationError(
            f"Infeasible rounded weight bounds: min_weight={min_w}, max_weight={max_w}, n={n}."
        )

    proj = project_onto_bounded_simplex(raw_weights, float(min_q), float(max_q))
    scaled = proj * scale
    floors = [
        max(
            min_ticks,
            min(max_ticks, int(Decimal(str(val)).to_integral_value(rounding=ROUND_FLOOR))),
        )
        for val in scaled
    ]
    residuals = [float(val) - fl for val, fl in zip(scaled, floors, strict=True)]
    rem = scale - sum(floors)

    if rem > 0:
        order = sorted(range(n), key=lambda i: (-residuals[i], i))
        for idx in order:
            if rem <= 0:
                break
            headroom = max_ticks - floors[idx]
            if headroom > 0:
                add = min(rem, headroom)
                floors[idx] += add
                rem -= add
    elif rem < 0:
        need = -rem
        order = sorted(range(n), key=lambda i: (residuals[i], i))
        for idx in order:
            if need <= 0:
                break
            surplus = floors[idx] - min_ticks
            if surplus > 0:
                sub = min(need, surplus)
                floors[idx] -= sub
                need -= sub
        rem = -need

    if rem != 0:
        raise DomainValidationError(
            "Unable to satisfy exact bounded-simplex Decimal weight allocation."
        )

    dec_weights = [Decimal(t) / Decimal(scale) for t in floors]
    if sum(dec_weights, ZERO) != Decimal("1.00000000"):
        raise DomainValidationError("Rounded portfolio weights do not sum to 1.00000000.")
    for lbl, dw in zip(labels, dec_weights, strict=True):
        if dw < min_q or dw > max_q or dw < ZERO or dw > Decimal("1"):
            raise DomainValidationError(
                f"Portfolio weight for '{lbl}' ({dw}) violates bounds [{min_q}, {max_q}]."
            )

    exact_float_w = np.asarray([float(dw) for dw in dec_weights], dtype=float)
    return exact_float_w, {
        label: format_decimal(val) for label, val in zip(labels, dec_weights, strict=True)
    }


class PortfolioResearchService:
    """Evaluates long-only, zero-leverage multi-strategy and multi-instrument portfolios."""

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

    def run_portfolio_research(
        self,
        session: Session,
        *,
        name: str,
        backtest_run_ids: Sequence[uuid.UUID] = (),
        sleeves: Sequence[PortfolioSleeveSpec] = (),
        optimization_method: str = "EQUAL_WEIGHT",
        estimation_ratio: Decimal = Decimal("0.60"),
        min_weight: Decimal = ZERO,
        max_weight: Decimal = Decimal("0.60"),
        risk_free_rate: Decimal = ZERO,
        target_currency: str | None = None,
        fx_dataset_by_currency: dict[str, uuid.UUID] | None = None,
        idempotency_key: str | None = None,
        request_id: str = "portfolio-research",
    ) -> tuple[ResearchExperimentModel, PortfolioResearchRunModel]:
        """Compute correlation/covariance on strict estimation slice and evaluate on OOS slice."""
        clean_method = optimization_method.strip().upper()
        if clean_method not in PORTFOLIO_METHODS:
            raise DomainValidationError(
                f"optimization_method must be one of {list(PORTFOLIO_METHODS)}."
            )
        if backtest_run_ids and sleeves:
            raise DomainValidationError("Supply either backtest_run_ids or sleeves, not both.")
        if estimation_ratio <= Decimal("0.20") or estimation_ratio >= Decimal("0.90"):
            raise DomainValidationError("estimation_ratio must be in (0.20, 0.90).")
        if (
            min_weight < ZERO
            or max_weight <= ZERO
            or max_weight > Decimal("1")
            or min_weight > max_weight
        ):
            raise DomainValidationError(
                "Weights must be long-only (0 <= min_weight <= max_weight <= 1, no shorting)."
            )
        if risk_free_rate < ZERO or risk_free_rate > Decimal("1"):
            raise DomainValidationError("risk_free_rate must be between 0 and 1 (annualized).")

        if idempotency_key:
            existing = session.execute(
                select(ResearchExperimentModel).where(
                    ResearchExperimentModel.idempotency_key == idempotency_key
                )
            ).scalar_one_or_none()
            if existing is not None:
                if existing.experiment_type != "PORTFOLIO_RESEARCH":
                    raise ConflictError(
                        f"idempotency_key '{idempotency_key}' belongs to a "
                        f"'{existing.experiment_type}' experiment, not 'PORTFOLIO_RESEARCH'."
                    )
                pr = session.execute(
                    select(PortfolioResearchRunModel).where(
                        PortfolioResearchRunModel.experiment_id == existing.id
                    )
                ).scalar_one_or_none()
                if pr is None:
                    raise ConflictError(
                        f"idempotency_key '{idempotency_key}' points to incomplete portfolio run."
                    )
                return existing, pr

        sleeves_meta: list[_SleeveMetadata] = []
        warnings: list[str] = []

        if backtest_run_ids:
            if len(backtest_run_ids) < 2 or len(backtest_run_ids) > 10:
                raise DomainValidationError("Provide between 2 and 10 backtest_run_ids.")
            with ResearchConcurrencyGuard(self._settings.MAX_CONCURRENT_RESEARCH_JOBS):
                for idx, run_id in enumerate(backtest_run_ids):
                    run = session.get(BacktestRunModel, run_id)
                    if run is None:
                        raise ResourceNotFoundError(f"Backtest run '{run_id}' not found.")
                    inst = session.get(InstrumentModel, run.instrument_id)
                    if inst is None:
                        raise ResourceNotFoundError(
                            f"Instrument '{run.instrument_id}' for backtest "
                            f"run '{run.id}' not found."
                        )
                    label = f"{run.strategy_id}#{idx + 1}({str(run.id)[:8]})"
                    eq_rows = list(
                        session.execute(
                            select(BacktestEquityPointModel)
                            .where(BacktestEquityPointModel.backtest_run_id == run.id)
                            .order_by(BacktestEquityPointModel.bar_index.asc())
                        )
                        .scalars()
                        .all()
                    )
                    ret_map = _extract_validated_return_series(label, eq_rows)
                    sleeves_meta.append(
                        _SleeveMetadata(
                            label=label,
                            timeframe=run.timeframe.strip(),
                            currency=inst.currency.strip().upper(),
                            calendar_code=inst.calendar_code.strip().upper(),
                            timezone=inst.timezone.strip(),
                            session_minutes_per_day=run.session_minutes_per_day,
                            returns_by_timestamp=ret_map,
                        )
                    )
        else:
            if len(sleeves) < 2 or len(sleeves) > 10:
                raise DomainValidationError("Provide between 2 and 10 portfolio sleeves.")
            seen_labels: set[str] = set()
            with ResearchConcurrencyGuard(self._settings.MAX_CONCURRENT_RESEARCH_JOBS):
                for sl in sleeves:
                    label = sl.label.strip()
                    if not label or label in seen_labels:
                        raise DomainValidationError(
                            f"Duplicate or blank sleeve label '{sl.label}'."
                        )
                    seen_labels.add(label)
                    ctx = load_simulation_context(
                        session,
                        dataset_id=sl.dataset_id,
                        gap_policy=sl.gap_policy,
                    )
                    sim = self._engine.simulate_in_memory(
                        spec=ctx.spec,
                        timeframe=ctx.timeframe,
                        bars=ctx.bars,
                        fee_schedule=ctx.fee_schedule,
                        session_minutes=ctx.session_minutes,
                        strategy_id=sl.strategy_id,
                        strategy_params=sl.strategy_params,
                        initial_capital=sl.initial_capital,
                        slippage_bps=sl.slippage_bps,
                        gap_policy=ctx.gap_policy,
                        corporate_actions=ctx.corporate_actions,
                        point_in_time_ca_events=ctx.point_in_time_ca_events,
                        dataset_checksum_sha256=ctx.dataset_checksum_sha256,
                        dataset_status=ctx.dataset_status,
                    )
                    ret_map = _extract_validated_return_series(label, sim.equity_points)
                    sleeves_meta.append(
                        _SleeveMetadata(
                            label=label,
                            timeframe=ctx.timeframe.strip(),
                            currency=ctx.instrument.currency.strip().upper(),
                            calendar_code=ctx.instrument.calendar_code.strip().upper(),
                            timezone=ctx.instrument.timezone.strip(),
                            session_minutes_per_day=ctx.session_minutes,
                            returns_by_timestamp=ret_map,
                        )
                    )

        (
            _,
            common_timeframe,
            common_calendar_code,
            common_timezone,
            common_session_minutes,
        ) = _validate_portfolio_compatibility(
            sleeves_meta,
            allow_mixed_currencies=bool(fx_dataset_by_currency),
        )

        (
            sleeves_meta,
            common_currency,
            fx_conversion_policy,
            fx_provenance,
            fx_warnings,
        ) = _load_and_apply_fx_conversions(
            session,
            sleeves_meta,
            target_currency=target_currency,
            fx_dataset_by_currency=fx_dataset_by_currency,
            common_timeframe=common_timeframe,
            common_calendar_code=common_calendar_code,
            common_timezone=common_timezone,
        )
        warnings.extend(fx_warnings)

        ppy_pair = compute_periods_per_year(
            common_timeframe, session_minutes_per_day=common_session_minutes
        )
        periods_per_year: float | None = float(ppy_pair[0]) if ppy_pair is not None else None
        annualization_basis = ppy_pair[1] if ppy_pair is not None else "UNAVAILABLE"
        if periods_per_year is None:
            warnings.append(
                f"Annualized portfolio metrics marked Unavailable: annualization frequency "
                f"unverified for timeframe '{common_timeframe}' / session={common_session_minutes}."
            )
            if clean_method == "MAX_SHARPE" and risk_free_rate != ZERO:
                raise DomainValidationError(
                    "MAX_SHARPE with non-zero risk_free_rate requires verified annualization."
                )

        labels = [m.label for m in sleeves_meta]
        sleeve_series = {m.label: m.returns_by_timestamp for m in sleeves_meta}

        n_assets = len(labels)
        min_w_f = float(min_weight)
        max_w_f = float(max_weight)
        if min_weight * Decimal(n_assets) > Decimal("1"):
            raise DomainValidationError(
                f"Infeasible constraints: min_weight ({min_weight}) * {n_assets} sleeves > 1.0."
            )
        if max_weight * Decimal(n_assets) < Decimal("1"):
            raise DomainValidationError(
                f"Infeasible constraints: max_weight ({max_weight}) * {n_assets} sleeves < 1.0."
            )

        # Inner-join aligned timestamps chronologically; never zero-fill missing observations
        union_ts = sorted({ts for m in sleeves_meta for ts in m.returns_by_timestamp})
        common_ts: set[datetime] | None = None
        for label in labels:
            keys = set(sleeve_series[label].keys())
            common_ts = keys if common_ts is None else (common_ts & keys)
        aligned_ts = sorted(common_ts or ())
        excluded_union_count = len(union_ts) - len(aligned_ts)
        excluded_by_sleeve = {
            m.label: {
                "total_observations": len(m.returns_by_timestamp),
                "excluded_non_common_observations": len(m.returns_by_timestamp) - len(aligned_ts),
                "missing_from_union_observations": len(union_ts) - len(m.returns_by_timestamp),
            }
            for m in sleeves_meta
        }
        if excluded_union_count > 0:
            warnings.append(
                f"{excluded_union_count} timestamp(s) across the union of sleeves did not align "
                "and were excluded via strict inner join without zero-filling missing returns."
            )
        if len(aligned_ts) < 20:
            raise DomainValidationError(
                f"Insufficient overlapping return observations ({len(aligned_ts)} < 20 required) "
                "across selected portfolio sleeves."
            )

        matrix = np.asarray(
            [[sleeve_series[label][ts] for label in labels] for ts in aligned_ts],
            dtype=float,
        )
        if not np.all(np.isfinite(matrix)):
            raise DomainValidationError(
                "Aligned portfolio return matrix contains non-finite values."
            )
        split_idx = max(10, int(len(aligned_ts) * float(estimation_ratio)))
        if len(aligned_ts) - split_idx < 5:
            raise DomainValidationError(
                "Out-of-sample evaluation slice must contain at least 5 aligned observations."
            )

        # Strictly zero future leakage: covariance and weights estimated ONLY on [:split_idx]
        est_mat = matrix[:split_idx, :]
        oos_mat = matrix[split_idx:, :]

        cov_bar_raw = np.cov(est_mat, rowvar=False, ddof=1)
        if cov_bar_raw.ndim == 0:
            cov_bar_raw = np.asarray([[float(cov_bar_raw)]], dtype=float)
        cov_bar_sym = 0.5 * (cov_bar_raw + cov_bar_raw.T)
        eigvals_raw, eigvecs_raw = np.linalg.eigh(cov_bar_sym)
        min_eig_raw = float(np.min(eigvals_raw))
        is_psd_raw = min_eig_raw >= -1e-12
        if min_eig_raw < 0.0:
            clipped_eigs = np.maximum(eigvals_raw, 0.0)
            cov_bar_psd = (eigvecs_raw * clipped_eigs) @ eigvecs_raw.T
            cov_bar_psd = 0.5 * (cov_bar_psd + cov_bar_psd.T)
            if not is_psd_raw:
                warnings.append(
                    f"Sample covariance had negative eigenvalue ({min_eig_raw:.3e}); "
                    "projected to positive semi-definite matrix."
                )
        else:
            cov_bar_psd = cov_bar_sym
        frobenius_repair_delta = float(np.linalg.norm(cov_bar_psd - cov_bar_sym, ord="fro"))

        cov_scale = periods_per_year if periods_per_year is not None else 1.0
        cov_ann_unreg = cov_bar_psd * cov_scale
        min_eig_ann_unreg = float(np.min(np.linalg.eigvalsh(cov_ann_unreg)))
        regularization_applied = min_eig_ann_unreg < 1e-10
        ridge_added = 1e-10 if regularization_applied else 0.0
        cov_ann = (
            cov_ann_unreg + (np.eye(n_assets) * ridge_added)
            if regularization_applied
            else cov_ann_unreg
        )
        eigvals_ann = np.linalg.eigvalsh(cov_ann)
        max_eig_ann = float(np.max(eigvals_ann))
        min_eig_ann = float(np.min(eigvals_ann))
        cond_num = (max_eig_ann / min_eig_ann) if min_eig_ann > 1e-15 else None

        diag_ann = np.diag(cov_ann)
        near_zero_var_sleeves = [
            labels[i] for i in range(n_assets) if float(np.diag(cov_bar_sym)[i]) <= 1e-12
        ]
        if near_zero_var_sleeves:
            warnings.append(
                f"Near-zero estimation variance on sleeve(s) {near_zero_var_sleeves}; "
                "pair correlations involving flat series are undefined and zero-fallback filled."
            )

        stds_bar_raw = np.std(est_mat, axis=0, ddof=1)
        corr = np.eye(n_assets, dtype=float)
        nonzero_idx = [i for i in range(n_assets) if float(stds_bar_raw[i]) > 1e-12]
        if len(nonzero_idx) >= 2:
            sub_corr = np.corrcoef(est_mat[:, nonzero_idx], rowvar=False)
            for a_i, i in enumerate(nonzero_idx):
                for a_j, j in enumerate(nonzero_idx):
                    val = float(sub_corr[a_i, a_j])
                    corr[i, j] = val if math.isfinite(val) else 0.0
        np.fill_diagonal(corr, 1.0)

        stds_ann = np.sqrt(np.clip(diag_ann, 1e-12, None))
        mean_ann = np.mean(est_mat, axis=0) * cov_scale
        rf_f = float(risk_free_rate)
        rf_opt_f = (
            ((((1.0 + rf_f) ** (1.0 / periods_per_year)) - 1.0) * periods_per_year)
            if periods_per_year is not None and periods_per_year > 0.0
            else rf_f
        )

        bounds = [(min_w_f, max_w_f) for _ in range(n_assets)]
        sum_constraint = {"type": "eq", "fun": lambda w: float(np.sum(w) - 1.0)}
        init_w = np.full(n_assets, 1.0 / n_assets, dtype=float)
        slsqp_opts = {"ftol": 1e-12, "maxiter": 500}

        if clean_method == "EQUAL_WEIGHT":
            opt_w = init_w
        elif clean_method == "INVERSE_VOLATILITY":
            inv_v = 1.0 / stds_ann
            raw_inv = inv_v / np.sum(inv_v)
            opt_w = project_onto_bounded_simplex(raw_inv, min_w_f, max_w_f)
        elif clean_method == "MIN_VARIANCE":
            cov_obj_scale = max(1e-12, float(np.mean(diag_ann)))
            res = optimize.minimize(
                lambda w: float(w @ cov_ann @ w) / cov_obj_scale,
                init_w,
                method="SLSQP",
                bounds=bounds,
                constraints=[sum_constraint],
                options=slsqp_opts,
            )
            if not res.success or not np.all(np.isfinite(res.x)):
                warnings.append(
                    "SLSQP MIN_VARIANCE did not fully converge; fell back to bounded equal weight."
                )
                opt_w = project_onto_bounded_simplex(init_w, min_w_f, max_w_f)
            else:
                opt_w = project_onto_bounded_simplex(
                    np.asarray(res.x, dtype=float), min_w_f, max_w_f
                )
        elif clean_method == "RISK_PARITY":

            def _rp_obj(w: np.ndarray) -> float:
                port_var = max(1e-15, float(w @ cov_ann @ w))
                rc_share = (w * (cov_ann @ w)) / port_var
                target = 1.0 / n_assets
                return float(np.sum((rc_share - target) ** 2))

            res = optimize.minimize(
                _rp_obj,
                init_w,
                method="SLSQP",
                bounds=bounds,
                constraints=[sum_constraint],
                options=slsqp_opts,
            )
            if not res.success or not np.all(np.isfinite(res.x)):
                warnings.append(
                    "SLSQP RISK_PARITY did not converge; fell back to bounded inverse volatility."
                )
                inv_v = 1.0 / stds_ann
                opt_w = project_onto_bounded_simplex(inv_v / np.sum(inv_v), min_w_f, max_w_f)
            else:
                opt_w = project_onto_bounded_simplex(
                    np.asarray(res.x, dtype=float), min_w_f, max_w_f
                )
        else:  # MAX_SHARPE
            sharpe_scale = max(
                1.0,
                float(np.max(np.abs(mean_ann - rf_opt_f)))
                / math.sqrt(max(1e-12, float(np.mean(diag_ann)))),
            )

            def _neg_sharpe(w: np.ndarray) -> float:
                p_ret = float(w @ mean_ann)
                p_vol = math.sqrt(max(1e-12, float(w @ cov_ann @ w)))
                return -((p_ret - rf_opt_f) / p_vol) / sharpe_scale

            def _neg_sharpe_jac(w: np.ndarray) -> np.ndarray:
                p_var = float(w @ cov_ann @ w)
                p_vol = math.sqrt(max(1e-12, p_var))
                excess = float(w @ mean_ann) - rf_opt_f
                cov_w = (cov_ann @ w) if p_var > 1e-12 else np.zeros(n_assets, dtype=float)
                grad = -((mean_ann * p_vol) - (excess * (cov_w / p_vol))) / (p_vol * p_vol)
                return np.asarray(grad / sharpe_scale, dtype=float)

            max_sharpe_constraint = {
                "type": "eq",
                "fun": lambda w: float(np.sum(w) - 1.0),
                "jac": lambda _w: np.ones(n_assets, dtype=float),
            }
            res = optimize.minimize(
                _neg_sharpe,
                init_w,
                jac=_neg_sharpe_jac,
                method="SLSQP",
                bounds=bounds,
                constraints=[max_sharpe_constraint],
                options={"ftol": 1e-9, "maxiter": 500},
            )
            if not res.success or not np.all(np.isfinite(res.x)):
                warnings.append(
                    "SLSQP MAX_SHARPE did not fully converge; fell back to bounded equal weight."
                )
                opt_w = project_onto_bounded_simplex(init_w, min_w_f, max_w_f)
            else:
                opt_w = project_onto_bounded_simplex(
                    np.asarray(res.x, dtype=float), min_w_f, max_w_f
                )

        opt_w, weights_dict = _normalize_weights_decimal(opt_w, labels, min_weight, max_weight)

        # Risk contributions & diversification metrics
        port_var = max(1e-12, float(opt_w @ cov_ann @ opt_w))
        port_vol = math.sqrt(port_var)
        weighted_vols = float(opt_w @ stds_ann)
        div_ratio = weighted_vols / port_vol if port_vol > 1e-12 else 1.0
        hhi = float(np.sum(opt_w**2))
        eff_n = (1.0 / hhi) if hhi > 0 else float(n_assets)
        rc_abs = opt_w * ((cov_ann @ opt_w) / port_vol)
        rc_pct = (rc_abs / np.sum(rc_abs)) * 100.0 if np.sum(rc_abs) > 0 else (opt_w * 100.0)
        risk_contrib_dict = {
            label: _safe_dec_str(float(val)) for label, val in zip(labels, rc_pct, strict=True)
        }

        corr_dict = {
            labels[i]: {labels[j]: _safe_dec_str(float(corr[i, j])) for j in range(n_assets)}
            for i in range(n_assets)
        }
        cov_dict = {
            labels[i]: {labels[j]: _safe_dec_str(float(cov_ann[i, j])) for j in range(n_assets)}
            for i in range(n_assets)
        }

        est_port_rets = est_mat @ opt_w
        oos_port_rets = oos_mat @ opt_w
        eq_w = np.full(n_assets, 1.0 / n_assets, dtype=float)
        oos_eq_rets = oos_mat @ eq_w

        in_sample_metrics = {
            **_portfolio_window_metrics(est_port_rets, periods_per_year, rf_f),
            "diversification_ratio": _safe_dec_str(div_ratio),
            "concentration_hhi": _safe_dec_str(hhi),
            "effective_num_sleeves": _safe_dec_str(eff_n),
        }
        oos_metrics = {
            "optimized_portfolio": _portfolio_window_metrics(oos_port_rets, periods_per_year, rf_f),
            "equal_weight_baseline": _portfolio_window_metrics(oos_eq_rets, periods_per_year, rf_f),
            "note": (
                "Out-of-sample evaluation uses fixed weights frozen at estimation_end; "
                "historical optimization does not guarantee future OOS outperformance."
            ),
        }
        constraints = {
            "long_only": True,
            "leverage": "1.0x (cash-settled, no margin/shorting)",
            "min_weight": format_decimal(min_weight),
            "max_weight": format_decimal(max_weight),
            "risk_free_rate": format_decimal(risk_free_rate),
            "estimation_ratio": format_decimal(estimation_ratio),
            "currency": common_currency,
            "fx_conversion_policy": fx_conversion_policy,
            "fx_datasets_used": fx_provenance,
            "timeframe": common_timeframe,
            "calendar_code": common_calendar_code,
            "timezone": common_timezone,
            "session_minutes_per_day": common_session_minutes,
            "periods_per_year": periods_per_year if periods_per_year is not None else "Unavailable",
            "annualization_basis": annualization_basis,
            "covariance_scale": "ANNUALIZED"
            if periods_per_year is not None
            else "PER_BAR_UNANNUALIZED",
            "covariance_diagnostics": {
                "is_psd_raw": is_psd_raw,
                "min_eigenvalue_raw": round(min_eig_raw, 12),
                "min_eigenvalue_regularized": round(min_eig_ann, 12),
                "frobenius_repair_delta": round(frobenius_repair_delta, 12),
                "ridge_epsilon_added": ridge_added,
                "condition_number": round(cond_num, 6) if cond_num is not None else "Unavailable",
                "regularization_applied": regularization_applied,
                "near_zero_variance_sleeves": near_zero_var_sleeves,
            },
            "aligned_observations": len(aligned_ts),
            "union_observations": len(union_ts),
            "excluded_observations_count": excluded_union_count,
            "common_observation_range": {
                "start": aligned_ts[0].isoformat(),
                "end": aligned_ts[-1].isoformat(),
            },
            "excluded_observations_by_sleeve": excluded_by_sleeve,
            "missing_observation_policy": "INNER_JOIN_EXCLUDE_NEVER_ZERO_FILL",
        }

        now_utc = datetime.now(UTC)
        exp = ResearchExperimentModel(
            experiment_type="PORTFOLIO_RESEARCH",
            name=name.strip(),
            status="COMPLETED",
            config_json={
                "optimization_method": clean_method,
                "sleeves": labels,
                "backtest_run_ids": [str(rid) for rid in backtest_run_ids],
            },
            assumptions_json={
                **constraints,
                "covariance_isolation_policy": (
                    "Correlation and covariance estimated strictly on chronological prefix "
                    f"[{aligned_ts[0].isoformat()} .. {aligned_ts[split_idx - 1].isoformat()}]; "
                    "OOS evaluation never enters covariance estimation."
                ),
            },
            summary_json={
                "weights": weights_dict,
                "in_sample_metrics": in_sample_metrics,
                "oos_metrics": oos_metrics,
                "risk_contributions_pct": risk_contrib_dict,
            },
            warnings_json=warnings,
            progress_completed=1,
            progress_total=1,
            idempotency_key=idempotency_key,
            started_at=now_utc,
            completed_at=now_utc,
            created_at=now_utc,
        )
        session.add(exp)
        session.flush()

        pr_run = PortfolioResearchRunModel(
            experiment_id=exp.id,
            optimization_method=clean_method,
            estimation_start=aligned_ts[0],
            estimation_end=aligned_ts[split_idx - 1],
            oos_start=aligned_ts[split_idx],
            oos_end=aligned_ts[-1],
            weights_json=weights_dict,
            correlation_matrix_json=serialize_json_value(corr_dict),
            covariance_matrix_json=serialize_json_value(cov_dict),
            risk_contributions_json=risk_contrib_dict,
            in_sample_metrics_json=in_sample_metrics,
            oos_metrics_json=oos_metrics,
            constraints_json=constraints,
            warnings_json=warnings,
            created_at=now_utc,
        )
        session.add(pr_run)
        session.flush()
        self._audit.record(
            session,
            request_id=request_id,
            event_type="RESEARCH_PORTFOLIO_COMPLETED",
            entity_type="research_experiment",
            entity_id=str(exp.id),
            actor="portfolio_research_service",
            payload={"method": clean_method, "sleeves": n_assets},
            occurred_at=now_utc,
        )
        return exp, pr_run
