# Conservative Paper Execution & OHLC Simulation Limits

## Deterministic Rules (`PaperExecutionAdapter`)

All paper fills are deterministic and reproducible from `(ValidatedOrder, OhlcvBarModel, FeeSchedule, Settings)` using exact `Decimal` quantization (`quantize_to_step`) and deterministic SHA-256 receipt/fill identifiers.

| Order Type | Reference Price & Slippage Rule | Limit Bound Guarantee |
|---|---|---|
| `MARKET` | `bar.close` with adverse slippage (`BUY` rounded UP by tick; `SELL` rounded DOWN by tick). | N/A |
| `LIMIT` | Never assumes best-of-bar extremes (`bar.low`/`bar.high`). If `bar.open` gaps favorably past `limit_price`, uses `bar.open` + adverse slippage, capped/floored at `limit_price`; otherwise fills conservatively at `limit_price` only when range crosses it. | `BUY <= limit_price`; `SELL >= limit_price` |
| `STOP` | Triggers only when `bar.high >= stop_price` (`BUY`) or `bar.low <= stop_price` (`SELL`). Gap-through-stop uses `bar.open` (guaranteed first print) + adverse slippage; otherwise `stop_price` + adverse slippage. | Slippage is always adverse |
| `STOP_LIMIT` | Triggers as `STOP`, then checks limit feasibility using conservative OHLC ordering (see below). If post-trigger return to `limit_price` cannot be proven, leaves order unfilled (`AMBIGUOUS_PATH` / `RESTING`). | `BUY <= limit_price`; `SELL >= limit_price` |

## Limits of OHLC-Only Simulation & Ambiguous Intrabar Ordering

1. **No Sub-Bar Tick Sequence:** An OHLCV candle records `(Open, High, Low, Close, Volume)` without revealing whether `High` occurred before `Low` or vice versa.
2. **No Favorable Path Assumptions:**
   - Pure `LIMIT` orders never assume fills at `bar.low` / `bar.high` unless `bar.open` itself gapped through the limit.
   - `STOP_LIMIT` orders requiring a post-trigger pullback (`stop_price > limit_price` or gap open past `limit_price` for `BUY`; symmetric for `SELL`) only fill when the OHLC sequence **mathematically guarantees** post-trigger limit intersection:
     1. Triggered at the opening print (`bar.open` satisfies the stop) AND `bar.low`/`bar.high` reached `limit_price`, **OR**
     2. `bar.close` (the guaranteed final price of the bar) ended inside `limit_price`.
   - When `bar.open` did not trigger the stop and `bar.close` ended outside `limit_price` while the bar's `low`/`high` spanned both `stop_price` and `limit_price`, the path could have been `Open -> Limit -> Stop -> Close` without revisiting `limit_price`. `PaperExecutionAdapter` refuses to assume a favorable pullback and leaves the order `ACKNOWLEDGED` (`AMBIGUOUS_PATH`).
3. **Volume Participation Cap & Stale/EOD Guards:** Fills cannot exceed `bar.volume * PAPER_MAX_PARTICIPATION_RATE`; future-dated bars, malformed bars, stale intraday bars (`> PAPER_MAX_INTRADAY_BAR_AGE_MINUTES`), and prior-day or disallowed EOD bars (`PAPER_ALLOW_EOD_FILLS=false`) are rejected without fabricating prices.
4. **Daily Loss Policy Scope:** Pre-trade daily realized-loss limits (`max_daily_loss`) are enforced **account-wide** (`daily_loss_scope="ACCOUNT"`) in `account.reporting_timezone` (`[00:00:00, +1 day 00:00:00)` local midnight boundary), independent of which instrument timezone is submitted.
