"""Deterministic performance and risk analytics calculator for historical backtests.

Precision boundary:
- Cash, equity, P&L (gross/net, realized/unrealized), slippage, fees, win/loss averages,
  expectancy, profit factor, drawdown amounts, and exposure percentages are computed using
  exact `Decimal` arithmetic quantized to 8 decimal places (`round_money`).
- Statistical power/root metrics (`cagr_pct`, `annualized_return_pct`,
  `annualized_volatility_pct`, `sharpe_ratio`, `sortino_ratio`, `calmar_ratio`) convert
  return ratios to IEEE-754 `float64` for `sqrt`/fractional exponents and convert finite
  results back to 8-decimal strings via `_dec_or_none`, guarding against NaN/Infinity.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
import math

import numpy as np

from backend.core.exceptions import DomainValidationError
from backend.core.money import ZERO, format_decimal, round_money

SUPPORTED_TIMEFRAME_MINUTES: dict[str, int | None] = {
    "1d": None,
    "1h": 60,
    "15m": 15,
    "5m": 5,
    "1m": 1,
}


def compute_periods_per_year(
    timeframe: str,
    *,
    session_minutes_per_day: int = 390,
    trading_sessions_per_year: int = 252,
) -> tuple[float, str] | None:
    """Compute annualization periods/year from exchange session minutes and timeframe."""
    clean_tf = timeframe.strip()
    if clean_tf not in SUPPORTED_TIMEFRAME_MINUTES:
        return None
    if session_minutes_per_day <= 0 or trading_sessions_per_year <= 0:
        raise DomainValidationError(
            "session_minutes_per_day and trading_sessions_per_year must be positive."
        )
    tf_mins = SUPPORTED_TIMEFRAME_MINUTES[clean_tf]
    if tf_mins is None:
        return (
            float(trading_sessions_per_year),
            f"{trading_sessions_per_year} exchange sessions/year (daily bars).",
        )
    bars_per_day = float(session_minutes_per_day) / float(tf_mins)
    periods = float(trading_sessions_per_year) * bars_per_day
    return (
        periods,
        f"{trading_sessions_per_year} sessions/year * ({session_minutes_per_day}m session / "
        f"{tf_mins}m = {bars_per_day:g} bars/session).",
    )


@dataclass(frozen=True, slots=True)
class EquityBarRecord:
    """In-memory per-bar valuation point passed into metrics computation."""

    bar_index: int
    bar_timestamp: datetime
    position_quantity: Decimal
    cash_balance: Decimal
    market_value: Decimal
    equity: Decimal
    drawdown_amount: Decimal
    drawdown_pct: Decimal
    daily_realized_pnl: Decimal


@dataclass(frozen=True, slots=True)
class ClosedTradeRecord:
    """Completed round-trip exit record used for trade performance statistics."""

    entry_bar_index: int
    exit_bar_index: int
    entry_timestamp: datetime
    exit_timestamp: datetime
    quantity: Decimal
    entry_price: Decimal
    exit_price: Decimal
    gross_pnl: Decimal
    fees_and_taxes: Decimal
    slippage_cost: Decimal
    net_pnl: Decimal
    return_pct: Decimal
    holding_bars: int
    holding_seconds: int
    entry_reason: str
    exit_reason: str


def _dec_or_none(val: float | None) -> str | None:
    if val is None or not math.isfinite(val):
        return None
    if abs(val) > 1e11:
        return None
    try:
        return format_decimal(round_money(Decimal(f"{val:.12g}")))
    except (InvalidOperation, ValueError):
        return None


def compute_backtest_metrics(
    *,
    initial_capital: Decimal,
    timeframe: str,
    equity_points: Sequence[EquityBarRecord],
    trades: Sequence[ClosedTradeRecord],
    total_transaction_costs: Decimal,
    total_slippage_cost: Decimal,
    risk_rejections_count: int,
    ambiguous_ohlc_count: int,
    partial_fills_count: int,
    daily_realized_pnls: Sequence[Decimal],
    risk_free_rate: Decimal = ZERO,
    open_position: dict[str, object] | None = None,
    realized_gross_pnl: Decimal | None = None,
    realized_net_pnl: Decimal | None = None,
    unrealized_gross_pnl: Decimal = ZERO,
    unrealized_net_pnl: Decimal = ZERO,
    session_minutes_per_day: int = 390,
    trading_sessions_per_year: int = 252,
    dividends_received: Decimal = ZERO,
    splits_applied_count: int = 0,
    rights_sale_proceeds: Decimal = ZERO,
    rights_subscription_cost: Decimal = ZERO,
    rights_subscribed_shares: Decimal = ZERO,
    rights_events_count: int = 0,
    total_traded_notional: Decimal = ZERO,
    extra_notes: Sequence[str] = (),
) -> dict[str, object]:
    """Compute comprehensive performance, reconciliation, and risk metrics safely."""
    if not initial_capital.is_finite() or initial_capital <= ZERO:
        raise DomainValidationError("initial_capital must be finite and strictly positive.")
    if not risk_free_rate.is_finite() or risk_free_rate < ZERO or risk_free_rate > Decimal("1"):
        raise DomainValidationError("risk_free_rate must be between 0 and 1 (annualized).")

    for pt in equity_points:
        if not (
            pt.equity.is_finite()
            and pt.cash_balance.is_finite()
            and pt.market_value.is_finite()
            and pt.drawdown_amount.is_finite()
            and pt.drawdown_pct.is_finite()
        ):
            raise DomainValidationError("equity_points contains non-finite Decimal values.")
    for tr in trades:
        if not (
            tr.gross_pnl.is_finite()
            and tr.net_pnl.is_finite()
            and tr.return_pct.is_finite()
            and tr.fees_and_taxes.is_finite()
            and tr.slippage_cost.is_finite()
        ):
            raise DomainValidationError("trades contains non-finite Decimal values.")

    notes: list[str] = list(extra_notes)
    clean_tf = timeframe.strip()
    annual_spec = compute_periods_per_year(
        clean_tf,
        session_minutes_per_day=session_minutes_per_day,
        trading_sessions_per_year=trading_sessions_per_year,
    )
    annualization_supported = annual_spec is not None
    periods_per_year = annual_spec[0] if annual_spec is not None else None
    annual_assumption = annual_spec[1] if annual_spec is not None else None
    annual_error: str | None = None
    if not annualization_supported:
        annual_error = (
            f"Unsupported timeframe '{timeframe}' for annualization; expected one of "
            f"{sorted(SUPPORTED_TIMEFRAME_MINUTES)}. Annualized return, CAGR, volatility, "
            "Sharpe, Sortino, and Calmar are marked unavailable."
        )
        notes.append(annual_error)

    closed_gross = (
        round_money(realized_gross_pnl)
        if realized_gross_pnl is not None
        else round_money(sum((t.gross_pnl for t in trades), ZERO))
    )
    closed_net = (
        round_money(realized_net_pnl)
        if realized_net_pnl is not None
        else round_money(sum((t.net_pnl for t in trades), ZERO))
    )
    unr_gross = round_money(unrealized_gross_pnl)
    unr_net = round_money(unrealized_net_pnl)
    tot_gross_pnl = round_money(closed_gross + unr_gross)
    tot_net_pnl = round_money(closed_net + unr_net)

    if not equity_points:
        return {
            "initial_capital": format_decimal(round_money(initial_capital)),
            "final_equity": format_decimal(round_money(initial_capital)),
            "final_cash_balance": format_decimal(round_money(initial_capital)),
            "final_position_value": "0",
            "reconciliation_diff": "0",
            "gross_pnl": "0",
            "net_pnl": "0",
            "realized_gross_pnl": "0",
            "realized_net_pnl": "0",
            "unrealized_gross_pnl": "0",
            "unrealized_net_pnl": "0",
            "gross_total_return_pct": "0",
            "net_total_return_pct": "0",
            "total_return_pct": "0",
            "annualized_return_pct": None,
            "cagr_pct": None,
            "annualized_volatility_pct": None,
            "sharpe_ratio": None,
            "sortino_ratio": None,
            "calmar_ratio": None,
            "recovery_factor": None,
            "risk_free_rate": format_decimal(risk_free_rate),
            "annualization_supported": annualization_supported,
            "annualization_session_minutes": session_minutes_per_day,
            "annualization_periods_per_year": periods_per_year,
            "annualization_assumption": annual_assumption,
            "annualization_error": annual_error,
            "max_drawdown_pct": "0",
            "max_drawdown_amount": "0",
            "max_drawdown_duration_bars": 0,
            "max_drawdown_duration_hours": "0",
            "win_rate_pct": None,
            "loss_rate_pct": None,
            "profit_factor": None,
            "average_win": None,
            "average_loss": None,
            "expectancy": None,
            "number_of_trades": 0,
            "winning_trades": 0,
            "losing_trades": 0,
            "breakeven_trades": 0,
            "average_holding_bars": None,
            "average_holding_hours": None,
            "average_trade_return_pct": None,
            "turnover_pct": "0",
            "exposure_pct": None,
            "total_transaction_costs": format_decimal(round_money(total_transaction_costs)),
            "total_slippage_cost": format_decimal(round_money(total_slippage_cost)),
            "dividends_received": format_decimal(round_money(dividends_received)),
            "splits_applied_count": splits_applied_count,
            "rights_sale_proceeds": format_decimal(round_money(rights_sale_proceeds)),
            "rights_subscription_cost": format_decimal(round_money(rights_subscription_cost)),
            "rights_subscribed_shares": format_decimal(rights_subscribed_shares),
            "rights_events_count": rights_events_count,
            "max_position_exposure_pct": "0",
            "max_consecutive_losses": 0,
            "risk_reward_ratio": None,
            "worst_daily_realized_pnl": "0",
            "risk_rejections_count": risk_rejections_count,
            "ambiguous_ohlc_count": ambiguous_ohlc_count,
            "partial_fills_count": partial_fills_count,
            "finished_with_open_position": open_position is not None,
            "open_position": open_position,
            "insufficient_data_notes": [*notes, "No market bars evaluated."],
        }

    final_pt = equity_points[-1]
    final_equity = final_pt.equity
    final_cash = final_pt.cash_balance
    final_pos_val = final_pt.market_value
    reconcile_diff = round_money(final_equity - (round_money(initial_capital) + tot_net_pnl))

    net_total_return_pct = (
        round_money(((final_equity - initial_capital) / initial_capital) * Decimal("100"))
        if initial_capital > ZERO
        else ZERO
    )
    gross_total_return_pct = (
        round_money((tot_gross_pnl / initial_capital) * Decimal("100"))
        if initial_capital > ZERO
        else ZERO
    )

    # CAGR calculation (requires supported timeframe, >= 1 day span, positive equity)
    span_seconds = (final_pt.bar_timestamp - equity_points[0].bar_timestamp).total_seconds()
    span_days = span_seconds / 86400.0
    cagr_val: float | None = None
    cagr_str: str | None = None
    if annualization_supported:
        if (
            len(equity_points) >= 2
            and span_days >= 1.0
            and initial_capital > ZERO
            and final_equity > ZERO
        ):
            ratio = float(final_equity / initial_capital)
            exponent = 365.25 / span_days
            try:
                cagr_val = (math.pow(ratio, exponent) - 1.0) * 100.0
                cagr_str = _dec_or_none(cagr_val)
            except (OverflowError, ValueError):
                cagr_val = None
                cagr_str = None
                notes.append("CAGR overflowed float64 range due to extreme return over short span.")
            if cagr_str is None and cagr_val is not None:
                cagr_val = None
                notes.append("CAGR outside representable precision bounds and marked unavailable.")
        else:
            notes.append("CAGR unavailable (requires >= 1 day span and positive ending equity).")

    # Return series over bar closes + timestamp ordering & regularity checks
    bar_returns: list[float] = []
    truncated_zero_eq = False
    interval_secs: list[float] = []
    for prev_pt, cur_pt in zip(equity_points, equity_points[1:], strict=False):
        dt_sec = (cur_pt.bar_timestamp - prev_pt.bar_timestamp).total_seconds()
        if dt_sec <= 0.0:
            raise DomainValidationError(
                "equity_points timestamps must be strictly increasing chronologically."
            )
        interval_secs.append(dt_sec)
        if prev_pt.equity > ZERO:
            bar_returns.append(float((cur_pt.equity - prev_pt.equity) / prev_pt.equity))
        else:
            truncated_zero_eq = True
    if truncated_zero_eq:
        notes.append(
            "One or more intermediate bars had equity <= 0; those bar returns were excluded."
        )
    if len(interval_secs) >= 2:
        min_dt = min(interval_secs)
        max_dt = max(interval_secs)
        if min_dt > 0.0 and (max_dt / min_dt) > 5.0:
            notes.append(
                f"Irregular observation intervals detected (min={min_dt:.0f}s, "
                f"max={max_dt:.0f}s); period-count annualization assumes uniform spacing "
                "whereas cagr_pct uses elapsed calendar days."
            )

    ann_return_str: str | None = None
    ann_vol_str: str | None = None
    sharpe_str: str | None = None
    sortino_str: str | None = None
    if periods_per_year is not None:
        if (
            len(bar_returns) >= 1
            and not truncated_zero_eq
            and initial_capital > ZERO
            and final_equity > ZERO
        ):
            try:
                ann_ret_val = (
                    math.pow(
                        float(final_equity / initial_capital), periods_per_year / len(bar_returns)
                    )
                    - 1.0
                ) * 100.0
                ann_return_str = _dec_or_none(ann_ret_val)
            except (OverflowError, ValueError):
                ann_return_str = None
                notes.append("Annualized return overflowed representable range.")

        if len(bar_returns) >= 2:
            arr = np.asarray(bar_returns, dtype=np.float64)
            rf_annual = float(risk_free_rate)
            rf_period = ((1.0 + rf_annual) ** (1.0 / periods_per_year)) - 1.0
            excess = arr - rf_period
            mean_excess = float(np.mean(excess))
            std_ret = float(np.std(arr, ddof=1))
            ann_vol = std_ret * math.sqrt(periods_per_year) * 100.0
            ann_vol_str = _dec_or_none(ann_vol)

            if std_ret > 1e-12:
                sharpe_str = _dec_or_none((mean_excess / std_ret) * math.sqrt(periods_per_year))
            else:
                notes.append("Sharpe ratio undefined (zero return volatility).")

            downside = np.minimum(excess, 0.0)
            downside_dev = float(np.sqrt(np.mean(downside**2)))
            if downside_dev > 1e-12:
                sortino_str = _dec_or_none(
                    (mean_excess / downside_dev) * math.sqrt(periods_per_year)
                )
            else:
                notes.append("Sortino ratio undefined (zero downside volatility).")
        else:
            notes.append(
                "Volatility, Sharpe, and Sortino unavailable (need >= 3 equity observations)."
            )

    # Drawdown analytics & peak exposure
    max_dd_amt = ZERO
    max_dd_pct = ZERO
    max_dd_duration_bars = 0
    max_dd_duration_secs = 0.0
    peak_idx = 0
    peak_equity = initial_capital
    in_drawdown_start: int | None = None
    max_pos_exposure_pct = ZERO
    bars_with_exposure = 0

    for idx, pt in enumerate(equity_points):
        if pt.position_quantity > ZERO:
            bars_with_exposure += 1
        if pt.equity > ZERO:
            pos_pct = round_money((pt.market_value / pt.equity) * Decimal("100"))
            if pos_pct > max_pos_exposure_pct:
                max_pos_exposure_pct = pos_pct

        if pt.drawdown_amount > max_dd_amt:
            max_dd_amt = pt.drawdown_amount
        if pt.drawdown_pct > max_dd_pct:
            max_dd_pct = pt.drawdown_pct

        if pt.equity >= peak_equity:
            peak_equity = pt.equity
            peak_idx = idx
            in_drawdown_start = None
        else:
            if in_drawdown_start is None:
                in_drawdown_start = peak_idx
            dur_bars = max(1, idx - in_drawdown_start)
            dur_secs = (
                pt.bar_timestamp - equity_points[in_drawdown_start].bar_timestamp
            ).total_seconds()
            if dur_bars > max_dd_duration_bars:
                max_dd_duration_bars = dur_bars
            if dur_secs > max_dd_duration_secs:
                max_dd_duration_secs = dur_secs

    calmar_str: str | None = None
    if annualization_supported and cagr_val is not None:
        if max_dd_pct > ZERO:
            calmar_str = _dec_or_none(cagr_val / float(max_dd_pct))
        else:
            notes.append("Calmar ratio undefined (zero maximum drawdown).")

    recovery_factor_str: str | None = None
    if max_dd_amt > ZERO:
        equity_net_pnl = round_money(final_equity - initial_capital)
        recovery_factor_str = format_decimal(round_money(equity_net_pnl / max_dd_amt))
    else:
        notes.append("Recovery factor undefined (zero maximum drawdown).")

    exposure_pct = round_money(
        (Decimal(bars_with_exposure) / Decimal(len(equity_points))) * Decimal("100")
    )

    # Closed trade & Risk/Reward analytics (strictly closed round-trip exits; never open inventory)
    num_trades = len(trades)
    wins = [t for t in trades if t.net_pnl > ZERO]
    losses = [t for t in trades if t.net_pnl < ZERO]
    breakeven = [t for t in trades if t.net_pnl == ZERO]

    win_rate_str: str | None = None
    loss_rate_str: str | None = None
    profit_factor_str: str | None = None
    avg_win_str: str | None = None
    avg_loss_str: str | None = None
    expectancy_str: str | None = None
    avg_hold_bars_str: str | None = None
    avg_hold_hours_str: str | None = None
    avg_trade_return_str: str | None = None
    risk_reward_str: str | None = None

    max_consecutive_losses = 0
    cur_loss_streak = 0
    for tr in trades:
        if tr.net_pnl < ZERO:
            cur_loss_streak += 1
            if cur_loss_streak > max_consecutive_losses:
                max_consecutive_losses = cur_loss_streak
        else:
            cur_loss_streak = 0

    if num_trades > 0:
        win_rate_str = format_decimal(
            round_money((Decimal(len(wins)) / Decimal(num_trades)) * Decimal("100"))
        )
        loss_rate_str = format_decimal(
            round_money((Decimal(len(losses)) / Decimal(num_trades)) * Decimal("100"))
        )
        total_net_trades = sum((t.net_pnl for t in trades), ZERO)
        expectancy_str = format_decimal(round_money(total_net_trades / Decimal(num_trades)))
        total_trade_ret_pct = sum((t.return_pct for t in trades), ZERO)
        avg_trade_return_str = format_decimal(
            round_money(total_trade_ret_pct / Decimal(num_trades))
        )
        total_hold_bars = sum((t.holding_bars for t in trades), 0)
        total_hold_secs = sum((t.holding_seconds for t in trades), 0)
        avg_hold_bars_str = format_decimal(
            round_money(Decimal(total_hold_bars) / Decimal(num_trades))
        )
        avg_hold_hours_str = format_decimal(
            round_money((Decimal(total_hold_secs) / Decimal("3600")) / Decimal(num_trades))
        )

        sum_wins = sum((t.net_pnl for t in wins), ZERO)
        sum_losses_abs = abs(sum((t.net_pnl for t in losses), ZERO))
        avg_win_dec = ZERO
        avg_loss_dec = ZERO
        if wins:
            avg_win_dec = round_money(sum_wins / Decimal(len(wins)))
            avg_win_str = format_decimal(avg_win_dec)
        if losses:
            avg_loss_dec = round_money(
                sum((t.net_pnl for t in losses), ZERO) / Decimal(len(losses))
            )
            avg_loss_str = format_decimal(avg_loss_dec)
        if sum_losses_abs > ZERO:
            profit_factor_str = format_decimal(round_money(sum_wins / sum_losses_abs))
        else:
            notes.append("Profit factor undefined (zero losing trades).")
        if wins and losses and abs(avg_loss_dec) > ZERO:
            risk_reward_str = format_decimal(round_money(avg_win_dec / abs(avg_loss_dec)))
    else:
        notes.append("Closed-trade statistics unavailable (zero closed trades executed).")

    if open_position is not None:
        notes.append(
            "Backtest ended with an open mark-to-market position; open position is included in "
            "final equity & unrealized P&L but excluded from closed-trade counts and win rate."
        )

    worst_daily = min(daily_realized_pnls) if daily_realized_pnls else ZERO
    if worst_daily > ZERO:
        worst_daily = ZERO

    return {
        "initial_capital": format_decimal(round_money(initial_capital)),
        "final_equity": format_decimal(round_money(final_equity)),
        "final_cash_balance": format_decimal(round_money(final_cash)),
        "final_position_value": format_decimal(round_money(final_pos_val)),
        "reconciliation_diff": format_decimal(reconcile_diff),
        "gross_pnl": format_decimal(tot_gross_pnl),
        "net_pnl": format_decimal(tot_net_pnl),
        "realized_gross_pnl": format_decimal(closed_gross),
        "realized_net_pnl": format_decimal(closed_net),
        "unrealized_gross_pnl": format_decimal(unr_gross),
        "unrealized_net_pnl": format_decimal(unr_net),
        "gross_total_return_pct": format_decimal(gross_total_return_pct),
        "net_total_return_pct": format_decimal(net_total_return_pct),
        "total_return_pct": format_decimal(net_total_return_pct),
        "annualized_return_pct": ann_return_str,
        "cagr_pct": cagr_str,
        "annualized_volatility_pct": ann_vol_str,
        "sharpe_ratio": sharpe_str,
        "sortino_ratio": sortino_str,
        "calmar_ratio": calmar_str,
        "recovery_factor": recovery_factor_str,
        "risk_free_rate": format_decimal(risk_free_rate),
        "annualization_supported": annualization_supported,
        "annualization_session_minutes": session_minutes_per_day,
        "annualization_periods_per_year": periods_per_year,
        "annualization_assumption": annual_assumption,
        "annualization_error": annual_error,
        "max_drawdown_pct": format_decimal(round_money(max_dd_pct)),
        "max_drawdown_amount": format_decimal(round_money(max_dd_amt)),
        "max_drawdown_duration_bars": max_dd_duration_bars,
        "max_drawdown_duration_hours": format_decimal(
            round_money(Decimal(f"{max_dd_duration_secs / 3600.0:.6f}"))
        ),
        "win_rate_pct": win_rate_str,
        "loss_rate_pct": loss_rate_str,
        "profit_factor": profit_factor_str,
        "average_win": avg_win_str,
        "average_loss": avg_loss_str,
        "expectancy": expectancy_str,
        "number_of_trades": num_trades,
        "winning_trades": len(wins),
        "losing_trades": len(losses),
        "breakeven_trades": len(breakeven),
        "average_holding_bars": avg_hold_bars_str,
        "average_holding_hours": avg_hold_hours_str,
        "average_trade_return_pct": avg_trade_return_str,
        "turnover_pct": format_decimal(
            round_money((total_traded_notional / initial_capital) * Decimal("100"))
            if initial_capital > ZERO
            else ZERO
        ),
        "exposure_pct": format_decimal(exposure_pct),
        "total_transaction_costs": format_decimal(round_money(total_transaction_costs)),
        "total_slippage_cost": format_decimal(round_money(total_slippage_cost)),
        "dividends_received": format_decimal(round_money(dividends_received)),
        "splits_applied_count": splits_applied_count,
        "rights_sale_proceeds": format_decimal(round_money(rights_sale_proceeds)),
        "rights_subscription_cost": format_decimal(round_money(rights_subscription_cost)),
        "rights_subscribed_shares": format_decimal(rights_subscribed_shares),
        "rights_events_count": rights_events_count,
        "max_position_exposure_pct": format_decimal(max_pos_exposure_pct),
        "max_consecutive_losses": max_consecutive_losses,
        "risk_reward_ratio": risk_reward_str,
        "worst_daily_realized_pnl": format_decimal(round_money(worst_daily)),
        "risk_rejections_count": risk_rejections_count,
        "ambiguous_ohlc_count": ambiguous_ohlc_count,
        "partial_fills_count": partial_fills_count,
        "finished_with_open_position": open_position is not None,
        "open_position": open_position,
        "insufficient_data_notes": notes,
    }
