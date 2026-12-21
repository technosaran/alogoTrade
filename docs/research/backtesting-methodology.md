# Backtesting Methodology, Performance Metrics & Known Limitations

## Signal & Execution Timing (Zero Look-Ahead)

For each chronological bar `bar[t]`:
1. **Pending Order Execution First:** Only orders emitted at bar `t - 1` or earlier (`signal_bar_index < t`) are eligible to fill on `bar[t]`. Same-bar signal-to-fill execution is **disabled**.
2. **`MARKET` Orders:** Execute at **`bar[t].open`** (the first tradable price after `bar[t - 1]` closed) plus adverse tick-quantized slippage (`ROUND_UP` on `BUY`, `ROUND_DOWN` on `SELL`).
3. **`LIMIT` / `STOP` / `STOP_LIMIT` Orders:** Use exact conservative OHLC fill rules consistent with [Paper Execution Limits](../operations/paper-execution.md). `LIMIT` never violates `limit_price`; `STOP_LIMIT` returns `AMBIGUOUS_PATH` and stays unfilled whenever OHLC cannot prove a post-trigger intersection with `limit_price`.
4. **Mark-to-Market Valuation:** Computed at `bar[t].close` (`cash_balance + position_qty * bar[t].close`).
5. **Strategy Signal Evaluation Last:** `StrategyContext.bars_up_to_now` exposes strictly `bars[:t + 1]`; signals on the final bar have no `bar[t + 1]` and never execute.
6. **Affordability & Risk Enforcement:** During simulation, `max_position_pct`, `max_capital_allocation_pct`, `max_order_notional`, `max_daily_loss`, `max_drawdown_pct`, and cash availability (clamping lot size or rejecting `RISK_REJECTED` / `REJECTED_FUNDS`) are enforced prior to every fill. `cash_balance` never goes negative.

## Performance & Risk Metrics (`backend/backtesting/metrics.py`)

- **Return & Risk-Adjusted:** `total_return_pct`, `cagr_pct` (requires span `>= 1` day & positive equity), `annualized_volatility_pct` (`ddof=1`, `>= 2` return bars), `sharpe_ratio`, and `sortino_ratio` (emitted as `null` when volatility/downside deviation is zero or history is insufficient).
- **Drawdown:** `max_drawdown_pct`, `max_drawdown_amount`, `max_drawdown_duration_bars`, `max_drawdown_duration_hours`.
- **Trade Analytics:** `number_of_trades`, `win_rate_pct`, `loss_rate_pct`, `profit_factor` (`null` when 0 losses so JSON never returns `Infinity`), `average_win`, `average_loss`, `expectancy`, `risk_reward_ratio`, `average_holding_bars`, `average_holding_hours`, `exposure_pct`, `total_transaction_costs`, `total_slippage_cost`, `max_position_exposure_pct`, `max_consecutive_losses`, `worst_daily_realized_pnl`.

## Candle-Based Backtesting Limitations vs. Tick Simulation

- **No Sub-Bar Path Visibility:** OHLCV bars reveal only Open, High, Low, Close, and total Volume. Ambiguous `STOP_LIMIT` paths fail closed (`AMBIGUOUS_PATH`) rather than guessing optimistic ordering.
- **Volume Participation Approximation:** Partial fills cap single-bar volume at `bar.volume * max_participation_rate`; this approximates liquidity without modeling order-book depth, queue position, or market impact on real resting quotes.
- **No Shorting / Margin / Dividends / Splits Engine:** Phase 2 preserves 1x long-only cash settlement and relies on the dataset's `is_adjusted` flag for corporate-action alignment.

## Testing Guide (Phase 2)

```bash
# Unit & E2E checks (SQLite isolated)
.\.venv\Scripts\python.exe -m pytest tests/unit tests/end_to_end -v

# Live PostgreSQL migrations (0001..0004), triggers, and integration tests
.\.venv\Scripts\python.exe -m pytest tests/integration -v

# Frontend tests, lint, typecheck, production build
cd apps/web && npm test && npm run lint && npm run typecheck && npm run build
```
