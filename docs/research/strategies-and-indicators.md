# Phase 2 Research Guide: Technical Indicators, Strategies & API

## Technical Indicator Definitions (`backend/research/indicators.py`)

All 8 indicators are **strictly causal** (output at bar index `t` depends exclusively on `bars[:t + 1]`) and emit `None` during warm-up periods (`NaN` is never leaked or coerced to `0`):

| Indicator | Mathematical Definition | Warm-up Period |
|---|---|---|
| `sma(period)` | Unweighted trailing mean of `period` closes | `period - 1` bars (`None` for `< period - 1`) |
| `ema(period)` | Seeded at index `period - 1` with `SMA(period)`, then `alpha = 2 / (period + 1)` | `period - 1` bars |
| `rsi(period=14)` | Wilder's smoothed RSI; handles flat / zero-loss edge cases (`100` or `50`) | `period` bars (`period` price changes) |
| `macd(fast=12, slow=26, signal=9)` | `MACD = EMA(fast) - EMA(slow)`; `Signal = EMA(signal)` over MACD; `Histogram = MACD - Signal` | `slow - 1` (`MACD`), `slow + signal - 2` (`Signal`) |
| `bollinger_bands(period=20, std_dev=2)` | `Middle = SMA(period)`; `Upper/Lower = Middle +/- std_dev * pop_std(ddof=0)` | `period - 1` bars |
| `atr(period=14)` | `TR_0 = H - L`; `TR_t = max(H-L, |H-C_{t-1}|, |L-C_{t-1}|)`; Wilder smoothed | `period - 1` bars |
| `rolling_volatility(period=20, ann=252)` | Sample std (`ddof=1`) of simple close returns `* sqrt(annualization_factor)` | `period` bars (`period` returns) |
| `volume_ma(period=20)` | `SMA(period)` of bar volume | `period - 1` bars |

## Strategy Framework & Allowlisted Library (`backend/strategies/`)

- Arbitrary Python code (`eval`/`exec`) is **never** permitted. Strategies subclass `BaseResearchStrategy` and register in `StrategyRegistry`.
- Parameter schemas enforce types (`int`, `decimal`, `choice`), bounds, cross-parameter checks (e.g. `fast_period < slow_period`, `oversold < overbought`), and asset-class / region / timeframe compatibility.
- **Included Research Examples** *(not investment recommendations)*:
  1. `sma_crossover`: Dual Simple Moving Average crossover (`fast_period`, `slow_period`, `allocation_pct`).
  2. `ema_crossover`: Dual Exponential Moving Average crossover (`fast_period`, `slow_period`, `allocation_pct`).
  3. `rsi_threshold`: Wilder RSI oversold entry / overbought exit (`rsi_period`, `oversold`, `overbought`, `allocation_pct`).
  4. `bollinger_mean_reversion`: Lower-band entry, middle or upper band exit (`period`, `std_dev`, `exit_target`, `allocation_pct`).
  5. `macd_crossover`: MACD vs. signal line crossover (`fast_period`, `slow_period`, `signal_period`, `allocation_pct`).

## Phase 2 Research API Endpoints (`/api/v1/research`)

- `POST /api/v1/research/datasets/import` — Import immutable versioned historical CSV (`v1`, `v2`, ...), generate validation report & missing candle gap count.
- `GET /api/v1/research/datasets` & `GET /api/v1/research/datasets/{id}` & `GET /api/v1/research/datasets/{id}/report` — Inspect versioned datasets and row-level diagnostics.
- `GET /api/v1/research/indicators` — Compute aligned indicator arrays (`null` warm-up, string `Decimal`).
- `GET /api/v1/research/strategies` & `POST /api/v1/research/strategies/validate` — Inspect rules & validate configuration parameters.
- `POST /api/v1/research/backtests` — Execute deterministic backtest isolated from Phase 1 accounts.
- `GET /api/v1/research/backtests` & `/{run_id}` & `/{run_id}/metrics` & `/{run_id}/trades` & `/{run_id}/orders` & `/{run_id}/equity-curve` — Paginated inspection of runs, fills, rejections, metrics, equity, and drawdown series.
- `POST /api/v1/research/backtests/{run_id}/reproduce` — Re-run from stored inputs and dataset checksum.
- `POST /api/v1/research/backtests/compare` — Compare 2–10 strategies sharing identical instrument, timeframe, start/end period, initial capital, fee schedule, slippage, and participation rate.
