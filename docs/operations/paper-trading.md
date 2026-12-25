# Phase 3: Paper Trading, Execution Recovery & Reconciliation

## 1. Execution Isolation Guarantees
- `LIVE_TRADING_ENABLED` is permanently `false` at configuration, validator, engine, and adapter boundaries. Any attempt to submit live orders raises `LiveTradingDisabledError` (`HTTP 403`).
- `TRADING_MODE` must be `"paper"` to create/start paper sessions or process market bars.
- Paper execution (`backend/execution/paper_engine.py`, `oms.py`, `paper_adapter.py`) is strictly isolated from historical backtesting (`backend/backtesting/engine.py`) and operates solely on persisted `ohlcv_bars` rows — never fabricating prices.

## 2. Order Lifecycle State Machine
Supported OMS states (`backend/execution/state_machine.py`):
`CREATED` -> `VALIDATED` -> `PENDING_RISK` -> (`RISK_REJECTED` | `APPROVED` -> `SUBMITTED` -> `ACKNOWLEDGED` -> (`PARTIALLY_FILLED` | `FILLED` | `CANCEL_REQUESTED` -> (`CANCELLED` | `FILLED` | `EXPIRED`) | `EXPIRED` | `FAILED`)).

Key controls:
- **Zero-lookahead eligibility (`eligible_after_ts`):** Resting orders and automated strategy signals generated on bar `t` set `eligible_after_ts = bar_t.bar_timestamp` and evaluate ONLY on strictly later bars (`bar_timestamp > eligible_after_ts`).
- **Pre-execution Risk Re-validation:** Every resting order passes `PreTradeRiskValidator.revalidate_resting_order` on the bar where it becomes eligible before any fill simulation executes. Unverified calendars (`SAMPLE_DEFAULT` / `USER_ATTESTED`) fail closed when `enforce_market_hours=True`.
- **Inclusive Exchange-Calendar `DAY` Expiry (`expires_at_utc`):** Computed via `MarketCalendarService.compute_day_order_expiry_utc` using the instrument's exchange calendar, IANA timezone (DST-aware), and early-close overrides. All engine, OMS fill, and reconciliation checks apply the exact inclusive boundary `[submitted, expires_at_utc)`: orders cannot fill **at or after** `expires_at_utc` (`at_utc >= expires_at_utc` expires), and partial-fill `DAY` expiry releases only remaining `reserved_cash_amount`.
- **Persistent Multi-Bar `STOP_LIMIT` Triggering (`stop_triggered`):** Triggered stops remain armed across subsequent bars until limit price fills, cancels, or expires; ambiguous intrabar OHLC paths record `AMBIGUOUS_PATH` conservatively without fabricating fills.
- **Cancel-vs-Fill Concurrency:** PostgreSQL row locks (`SELECT ... FOR UPDATE`) serialize fill settlement, partial fill completion, and cancellation cleanly, releasing only remaining unexecuted reserved cash.

## 3. Persistent Paper Trading Sessions & Gap Safety
- States: `CREATED -> RUNNING <-> PAUSED -> STOPPED`.
- `PAUSED` and `STOPPED` sessions refuse market-bar event execution; `STOPPED` sessions reject new order submissions.
- **Fail-Closed Gap Policy (`gap_policy`):**
  - `REJECT_INCOMPLETE` (**default**): Calendar-aware interval checks distinguish ordinary weekends, closed holidays, and early-close overrides from genuine missing expected bars or unknown calendar coverage (`coverage_start_date`/`coverage_end_date` out of bounds). When a gap violates `REJECT_INCOMPLETE`, the engine expires overdue `DAY` orders cleanly, preserves active pending orders untouched, suppresses all new fills and strategy signals, keeps `last_processed_bar_ts` un-advanced, and logs `BAR_GAP_BLOCKED` with full gap details, affected order IDs, policy, and `execution_decision="BLOCKED"`.
  - `ALLOW_GAPS_EXPLICIT`: Must be explicitly configured per session; logs `execution_decision="ALLOWED_EXPLICIT_GAP"` and gap metadata on `BAR_PROCESSED`.
- Bar events are recorded in immutable `paper_session_events` with `UniqueConstraint("paper_session_id", "idempotency_key")` (`BAR:{bar_id}:{timestamp_utc}`) preventing duplicate execution and out-of-order replay.

## 4. Corporate-Action-Aware Recovery & Reconciliation
`POST /api/v1/paper-trading/reconciliation/{account_id}` audits:
1. Double-entry trial balance (`total_debits == total_credits`).
2. `ASSET:CASH + ASSET:RESERVED_CASH` ledger net vs. `portfolio_accounts.cash_balance` and `ASSET:RESERVED_CASH` vs. `account.reserved_cash`.
3. Active order `reserved_cash_amount` sum vs. `account.reserved_cash`, and terminal orders with non-zero reserves.
4. `OrderFillModel` sum vs. `OrderModel.filled_quantity` and `ORDER_OVERFILLED` guards.
5. Orphaned fills or fills lacking `FILL_BUY` / `FILL_SELL` journal entries.
6. **Chronological Position & Corporate-Action Replay:** Replays ordinary fills (`BUY`/`SELL`) and persisted `corporate_actions` (`SPLIT` with explicit rounding rules `ROUND_DOWN`/`ROUND_HALF_UP`/`EXACT` keeping total inventory cost basis invariant; `DIVIDEND` verified separately via `CORPORATE_ACTION_DIVIDEND` / `INCOME:DIVIDEND` journal entries) to verify `positions`, `ASSET:INVENTORY:*` ledger postings, and manual corporate-action provenance (`UNVERIFIED_MANUAL`). Detects missing/unapplied, duplicate, orphaned, or mis-computed corporate actions without silently mutating historical ledger records.
7. Stuck intermediate orders and overdue active `DAY` orders (`now_utc >= expires_at_utc`).

`POST /api/v1/paper-trading/reconciliation/{account_id}/recover` performs auditable restart recovery without silently mutating balanced ledger history.

## 5. Database-Level Audit Immutability & Engine Limitations
- **PostgreSQL:** `paper_session_events`, `execution_reconciliation_runs`, `audit_events`, `order_state_transitions`, and `corporate_actions` enforce immutability at the database engine level via `BEFORE UPDATE OR DELETE` row triggers, `BEFORE TRUNCATE` statement triggers (`prevent_phase3_audit_truncate`), and `REVOKE UPDATE, DELETE, TRUNCATE ... FROM PUBLIC`.
- **SQLite (Unit/E2E Test Dialect):** SQLite `after_create` `BEFORE UPDATE`/`BEFORE DELETE` `RAISE(ABORT, ...)` triggers protect test databases against direct SQL DML; note SQLite has no `TRUNCATE` statement or database role ACL system.
- **PostgreSQL Operational Limitation:** A database cluster superuser or table owner executing `ALTER TABLE ... DISABLE TRIGGER` can bypass row/statement triggers; production deployments should run the application under a least-privilege non-owner role (`quant_app` via `scripts/provision_app_role.py`).

## 6. Phase 6 & 6.1: Market-Data Quality, Delayed-Data Safety, Monitoring & Reporting
- **Delayed-Data Execution Policy:** Both `PreTradeRiskValidator` and `PaperExecutionAdapter`/`PaperTradingEngine` invoke `validate_execution_bar()`, blocking `DELAYED_DATA` (`delay_minutes > PAPER_MAX_INTRADAY_DELAY_MINUTES` on intraday or `delay_minutes > 0` on EOD when `PAPER_ALLOW_DELAYED_EXECUTION=false`), `EOD_DISALLOWED`, `STALE_DATA` (incorporating `delay_minutes` effective age), `FUTURE_DATA`, and `INVALID_DATA` (`stooq_eod` non-`1d`). `PaperTradingEngine` records `BAR_DELAYED` / `BLOCKED_DELAYED` without executing resting orders or signals.
- **Market Data Quality Inspection (`GET /api/v1/market-data/quality`):** Strictly read-only inspection of persisted `ohlcv_bars` using `detect_bar_interval_gap()` and `validate_execution_bar()` without inventing prices or mutating database state, reporting `bar_count`, timestamp span, `sources`, `has_delayed_data`, `max_delay_minutes`, `missing_interval_count`, `execution_ready`, `execution_status`, and operator warnings.
- **Read-Only Paper Operations Report (`GET /api/v1/paper-trading/accounts/{account_id}/operations-report`):** Implemented in `backend/execution/operations_report.py` (`PaperOperationsReportService`) strictly read-only over double-entry `journal_entries`/`ledger_postings`, `orders`, `order_fills`, `risk_evaluations`, `risk_policies`, `paper_trading_sessions`, `paper_session_events`, `ohlcv_bars`, and `execution_reconciliation_runs`, with full temporal consistency (`as_of_utc`), `BUY`-before-`SELL` tie-breaking, and cross-currency mismatch protection (`CURRENCY_MISMATCH`):
  - **Chronological Equity Curve & Drawdown:** Marks cash + real persisted bar closes (never synthesizing missing prices; flags `MISSING_MARKET_PRICE` if an open position lacks a bar).
  - **Risk & Exposure Monitoring:** Live daily realized P&L vs. `max_daily_loss` remaining headroom in `account.reporting_timezone`, gross exposure %, max single-position concentration %, open orders vs. cap, kill switch status, and `allow_short_selling=false`.
  - **Daily Summaries, Strategy Breakdown, Execution Quality, Risk Breaches & Data Warnings:** Daily stats in `account.reporting_timezone`, strategy-level P&L and fill counts, notional-weighted slippage bps, OHLC ambiguity (`ambiguous_path_events`) and liquidity rejection (`no_liquidity_events`) counters, fee estimates, full `RiskEvaluationModel(approved=False)` breach records, and session/data-quality alerts surfaced directly in `/paper`.
- **Isolated Paper Cycle Runner (`scripts/run_paper_cycle.py`):** Runs each CSV/Stooq import, `RUNNING` session bar replay, and account reconciliation inside its own independent database transaction so a failure in one session never rolls back healthy sessions, blocks reconciliation, or is silently dropped (non-zero exit code + structured `"errors"`). Supports one-shot scheduling or resilient `--watch` polling under `quant_app` (`LIVE_TRADING_ENABLED=false`).
