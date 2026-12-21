"""Deterministic performance and risk analytics calculator for historical backtests."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
import math

import numpy as np

from backend.core.money import ZERO, format_decimal, round_money

_PERIODS_PER_YEAR: dict[str, float] = {
    "1d": 252.0,
    "1h": 1638.0,  # ~252 sessions * 6.5h
    "15m": 6552.0,
    "5m": 19656.0,
    "1m": 98280.0,
}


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
    return format_decimal(round_money(Decimal(f"{val:.12g}")))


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
) -> dict[str, object]:
    """Compute comprehensive performance and risk metrics with honest insufficient-data nulls."""
    notes: list[str] = []
    if not equity_points:
        return {
            "initial_capital": format_decimal(round_money(initial_capital)),
            "final_equity": format_decimal(round_money(initial_capital)),
            "total_return_pct": "0",
            "cagr_pct": None,
            "annualized_volatility_pct": None,
            "sharpe_ratio": None,
            "sortino_ratio": None,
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
            "exposure_pct": None,
            "total_transaction_costs": format_decimal(round_money(total_transaction_costs)),
            "total_slippage_cost": format_decimal(round_money(total_slippage_cost)),
            "max_position_exposure_pct": "0",
            "max_consecutive_losses": 0,
            "risk_reward_ratio": None,
            "worst_daily_realized_pnl": "0",
            "risk_rejections_count": risk_rejections_count,
            "ambiguous_ohlc_count": ambiguous_ohlc_count,
            "partial_fills_count": partial_fills_count,
            "insufficient_data_notes": ["No market bars evaluated."],
        }

    final_equity = equity_points[-1].equity
    total_return_pct = round_money(
        ((final_equity - initial_capital) / initial_capital) * Decimal("100")
    )

    # CAGR calculation (requires >= 1 day span and positive final equity)
    span_seconds = (
        equity_points[-1].bar_timestamp - equity_points[0].bar_timestamp
    ).total_seconds()
    span_days = span_seconds / 86400.0
    cagr_str: str | None = None
    if (
        len(equity_points) >= 2
        and span_days >= 1.0
        and initial_capital > ZERO
        and final_equity > ZERO
    ):
        ratio = float(final_equity / initial_capital)
        cagr_val = ((ratio ** (365.25 / span_days)) - 1.0) * 100.0
        cagr_str = _dec_or_none(cagr_val)
    else:
        notes.append("CAGR unavailable (requires >= 1 day span and positive ending equity).")

    # Return series over bar closes
    periods_per_year = _PERIODS_PER_YEAR.get(timeframe, 252.0)
    bar_returns: list[float] = []
    for prev_pt, cur_pt in zip(equity_points, equity_points[1:], strict=False):
        if prev_pt.equity > ZERO:
            bar_returns.append(float((cur_pt.equity - prev_pt.equity) / prev_pt.equity))

    ann_vol_str: str | None = None
    sharpe_str: str | None = None
    sortino_str: str | None = None
    if len(bar_returns) >= 2:
        arr = np.asarray(bar_returns, dtype=np.float64)
        mean_ret = float(np.mean(arr))
        std_ret = float(np.std(arr, ddof=1))
        ann_vol = std_ret * math.sqrt(periods_per_year) * 100.0
        ann_vol_str = _dec_or_none(ann_vol)

        if std_ret > 1e-12:
            sharpe_str = _dec_or_none((mean_ret / std_ret) * math.sqrt(periods_per_year))
        else:
            notes.append("Sharpe ratio undefined (zero return volatility).")

        downside = np.minimum(arr, 0.0)
        downside_dev = float(np.sqrt(np.mean(downside**2)))
        if downside_dev > 1e-12:
            sortino_str = _dec_or_none((mean_ret / downside_dev) * math.sqrt(periods_per_year))
        else:
            notes.append("Sortino ratio undefined (zero downside volatility).")
    else:
        notes.append("Volatility, Sharpe, and Sortino unavailable (need >= 3 equity observations).")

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
            dur_bars = idx - in_drawdown_start
            dur_secs = (
                pt.bar_timestamp - equity_points[in_drawdown_start].bar_timestamp
            ).total_seconds()
            if dur_bars > max_dd_duration_bars:
                max_dd_duration_bars = dur_bars
            if dur_secs > max_dd_duration_secs:
                max_dd_duration_secs = dur_secs

    exposure_pct = round_money(
        (Decimal(bars_with_exposure) / Decimal(len(equity_points))) * Decimal("100")
    )

    # Trade & Risk/Reward analytics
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
        total_net = sum((t.net_pnl for t in trades), ZERO)
        expectancy_str = format_decimal(round_money(total_net / Decimal(num_trades)))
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
        notes.append("Trade statistics unavailable (zero closed trades executed).")

    worst_daily = min(daily_realized_pnls) if daily_realized_pnls else ZERO
    if worst_daily > ZERO:
        worst_daily = ZERO

    return {
        "initial_capital": format_decimal(round_money(initial_capital)),
        "final_equity": format_decimal(round_money(final_equity)),
        "total_return_pct": format_decimal(total_return_pct),
        "cagr_pct": cagr_str,
        "annualized_volatility_pct": ann_vol_str,
        "sharpe_ratio": sharpe_str,
        "sortino_ratio": sortino_str,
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
        "exposure_pct": format_decimal(exposure_pct),
        "total_transaction_costs": format_decimal(round_money(total_transaction_costs)),
        "total_slippage_cost": format_decimal(round_money(total_slippage_cost)),
        "max_position_exposure_pct": format_decimal(max_pos_exposure_pct),
        "max_consecutive_losses": max_consecutive_losses,
        "risk_reward_ratio": risk_reward_str,
        "worst_daily_realized_pnl": format_decimal(round_money(worst_daily)),
        "risk_rejections_count": risk_rejections_count,
        "ambiguous_ohlc_count": ambiguous_ohlc_count,
        "partial_fills_count": partial_fills_count,
        "insufficient_data_notes": notes,
    }
