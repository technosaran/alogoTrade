# Backtesting Methodology, Performance Metrics & Known Limitations

## Signal & Execution Timing (Zero Look-Ahead)

For each chronological bar `bar[t]`:
1. **Pending Order Execution First:** Only orders emitted at bar `t - 1` or earlier (`signal_bar_index < t`) are eligible to fill on `bar[t]`. Same-bar signal-to-fill execution is **disabled**.
2. **`MARKET` Orders:** Execute at **`bar[t].open`** (the first tradable price after `bar[t - 1]` closed) plus adverse tick-quantized slippage (`ROUND_UP` on `BUY`, `ROUND_DOWN` on `SELL`).
3. **`LIMIT` / `STOP` / `STOP_LIMIT` Orders:** Use conservative OHLC fill rules consistent with [Paper Execution Limits](../operations/paper-execution.md). `LIMIT` never violates `limit_price`; `STOP_LIMIT` tracks `stop_triggered` state across bars once triggered and logs `AMBIGUOUS_PATH` unfilled whenever intrabar OHLC ordering cannot prove post-trigger intersection with `limit_price`.
4. **Logical Order Lifecycle & Partial Fills:** Every simulated order event (`PARTIALLY_FILLED`, `FILLED`, `AMBIGUOUS_PATH`, `CANCELLED`, `EXPIRED`, `REJECTED`, `RISK_REJECTED`, `UNFILLED_END_OF_DATA`) is linked by `logical_order_id` with monotonic `event_sequence`, `event_fill_quantity`, cumulative `filled_quantity`, and `remaining_quantity`.
5. **Mark-to-Market Valuation:** Computed at `bar[t].close` (`cash_balance + position_qty * bar[t].close`).
6. **Strategy Signal Evaluation Last:** `StrategyContext.bars_up_to_now` exposes strictly `bars[:t + 1]`; signals on the final bar have no `bar[t + 1]` and never execute.
7. **Affordability & Risk Enforcement:** During simulation, `max_position_pct`, `max_capital_allocation_pct`, `max_order_notional`, `max_daily_loss`, `max_drawdown_pct`, and cash availability (clamping lot size or rejecting `RISK_REJECTED` / `REJECTED_FUNDS`) are enforced prior to every fill.

## Open Positions & End-of-Backtest Accounting Reconciliation

- **No Synthetic Exits:** Positions remaining open at `bars[-1]` are **never** artificially closed to inflate trade count or win rate.
- **Separate Reporting:** Closed-trade metrics (`number_of_trades`, `win_rate_pct`, `profit_factor`, `expectancy`) cover strictly closed round-trip exits (`BacktestTradeModel`). Ending inventory is reported separately via `finished_with_open_position` and `open_position` (`quantity`, `average_entry_price`, `cost_basis`, `final_mark_price`, `market_value`, `unrealized_gross_pnl`, `unrealized_net_pnl`, `entry_fees_and_taxes`, `exposure_pct_of_equity`).
- **Accounting Invariants:** `final_cash_balance + final_position_value == final_equity` and `initial_capital + realized_net_pnl + unrealized_net_pnl == final_equity` (`reconciliation_diff == "0"`).

## Performance Metrics, Supported Timeframes & Precision Boundary

- **Supported Annualization Timeframes & Exchange Session Scaling (No Silent Fallback):**
  - `1d`: `252` sessions/year.
  - `1h`, `15m`, `5m`, `1m`: Dynamically scaled using `252 * (session_minutes_per_day / timeframe_minutes)` derived directly from the instrument's `TradingCalendarModel` open/close times (e.g., `NSE_CASH` `09:15..15:30` = `375` min -> `1h: 1575`, `15m: 6300`, `5m: 18900`, `1m: 94500`; `NASDAQ_CASH` `09:30..16:00` = `390` min -> `1h: 1638`, `15m: 6552`, `5m: 19656`, `1m: 98280`).
  - Any other timeframe explicitly sets `annualization_supported=false`, emits an explicit `annualization_error`, and returns `null` for `annualized_return_pct`, `cagr_pct`, `annualized_volatility_pct`, `sharpe_ratio`, `sortino_ratio`, and `calmar_ratio`.
- **Sub-Bar Execution Replay & Volume Market Impact:**
  - Supplying an optional finer-timeframe `execution_dataset_id` (e.g., `15m` or `1m` bars alongside a `1d` signal dataset) replays pending `LIMIT`/`STOP`/`STOP_LIMIT` orders chronologically across each primary bar's sub-bars `(prev_bar.timestamp, bar.timestamp]` instead of collapsing the bar to 4 OHLC points.
  - Primary-bar OHLC fallback is **strictly disabled** whenever `execution_dataset_id` is configured: missing sub-bar windows fail upfront under `REJECT_INCOMPLETE`, and under `ALLOW_GAPS_EXPLICIT` orders skip execution with an explicit `MISSING_SUBBARS` audit event (never mixing sub-bar and primary-OHLC fills in the same run).
  - Optional `volume_impact_bps` adds participation-scaled slippage `volume_impact_bps * (exec_qty / max_liquid_qty)` on top of base `slippage_bps`.
- **Corporate Actions (`SPLIT` & `DIVIDEND`) & Provenance:** For unadjusted (`is_adjusted=false`) primary and execution datasets, manually supplied `SPLIT` and `DIVIDEND` events on `ex_date` adjust `position_qty` / pending orders (preserving cost basis) and credit cash dividends (`dividends_received`) with exact equity reconciliation (`reconciliation_diff == "0"`). Every event requires non-empty `source`, forces `is_manual_override=true`, `verification_status="UNVERIFIED_MANUAL"`, and `is_verified=false`, prevents duplicate `(ex_date, action_type)` adjustments, leaves historical dataset bars unchanged, and persists verbatim on `BacktestRunModel.corporate_actions` for exact reproduction. Rejects `corporate_actions` if `is_adjusted=true` to prevent double adjustment.
- **Risk-Free-Rate Assumption:** Configurable annualized decimal `risk_free_rate` in `[0, 1]` (default `"0"`), converted per bar via `rf_period = (1 + rf_annual)^(1 / periods_per_year) - 1`. Excess returns `r - rf_period` drive `sharpe_ratio` (divided by `std(r, ddof=1)`) and `sortino_ratio` (downside deviation relative to `rf_period`).
- **Gross vs Net & Precision:** All monetary/P&L/cost values use `Decimal` quantized to 8 decimal places (`round_money`). IEEE-754 `float64` is used only for fractional powers/square roots (`cagr_pct`, `annualized_return_pct`, `annualized_volatility_pct`, `sharpe_ratio`, `sortino_ratio`, `calmar_ratio`), with `NaN`/`Infinity` guarded cleanly to `null`.
- **Drawdown:** `max_drawdown_pct`, `max_drawdown_amount`, `max_drawdown_duration_bars`, `max_drawdown_duration_hours`, `calmar_ratio`.

## Reproducibility & Strategy Comparison Rules

- Every run persists `dataset_id`, `dataset_version`, `dataset_checksum_sha256`, `strategy_id`, `strategy_version`, `strategy_params`, `instrument_id`, `timeframe`, `start_timestamp`, `end_timestamp`, `initial_capital`, `fee_schedule_code`, `fee_schedule_snapshot`, `slippage_bps`, `volume_impact_bps`, `max_participation_rate`, `execution_dataset_id`, `session_minutes_per_day`, `corporate_actions`, `risk_config`, `gap_policy`, `execution_model`, `risk_free_rate`, and `engine_version` under immutable PostgreSQL `BEFORE UPDATE` triggers.
- `compare_backtests` enforces identical values across **all** of those inputs (`dataset_version`, `checksum`, `instrument`, `timeframe`, date range, `initial_capital`, `fee_schedule_snapshot`, `slippage`, `volume_impact_bps`, `participation`, `execution_dataset_id`, `session_minutes_per_day`, `corporate_actions`, `risk_config`, `gap_policy`, `execution_model`, `engine_version`, `risk_free_rate`), rejecting mismatched comparisons with `422`.

## Candle-Based Backtesting & Reproducibility Limitations

- **OHLC Path Ambiguity When Single-Timeframe Only:** When no lower-timeframe `execution_dataset_id` is supplied, OHLCV bars reveal only Open, High, Low, Close, and Volume; ambiguous `STOP_LIMIT` paths fail closed (`AMBIGUOUS_PATH`) rather than guessing optimistic intrabar ordering.
- **Volume Participation Approximation:** Without Level-2 order-book depth feeds, fills are capped at `bar.volume * max_participation_rate` with optional linear `volume_impact_bps` impact.
- **Long-Only 1x Exposure Boundary:** Phase 2 intentionally disables short selling and margin/leverage per architecture safety rules (`1x` cash-settled long-only).
- **No Unverified Holiday Fabrication:** Default seeded calendars (`SAMPLE_DEFAULT`) contain 2026 baseline holidays only (no official exchange holiday schedule is bundled unless independently sourced and verified). Manual imports (`POST /api/v1/calendars/{code}/import`) always remain `USER_ATTESTED`; caller-supplied checksums or URLs cannot grant `VERIFIED` status in Phase 2.

## Testing Guide (Phase 2)

```bash
# Unit & E2E checks (SQLite isolated)
.\.venv\Scripts\python.exe -m pytest tests/unit tests/end_to_end -v

# Live PostgreSQL migrations (0001..0016), triggers, concurrency, and integration tests
$env:TEST_DATABASE_URL = "postgresql+psycopg://quant_test:<test_pw>@127.0.0.1:5433/quant_test"
.\.venv\Scripts\python.exe -m pytest tests/integration -v

# Frontend tests, lint, typecheck, production build
cd apps/web && npm test && npm run lint && npm run typecheck && npm run build
```
