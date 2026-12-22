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
- **Exchange-Calendar `DAY` Expiry (`expires_at_utc`):** Computed via `MarketCalendarService.compute_day_order_expiry_utc` using the instrument's exchange calendar, IANA timezone (DST-aware), and early-close overrides.
- **Persistent Multi-Bar `STOP_LIMIT` Triggering (`stop_triggered`):** Triggered stops remain armed across subsequent bars until limit price fills, cancels, or expires; ambiguous intrabar OHLC paths record `AMBIGUOUS_PATH` conservatively without fabricating fills.
- **Cancel-vs-Fill Concurrency:** PostgreSQL row locks (`SELECT ... FOR UPDATE`) serialize fill settlement, partial fill completion, and cancellation cleanly, releasing only remaining unexecuted reserved cash.

## 3. Persistent Paper Trading Sessions
- States: `CREATED -> RUNNING <-> PAUSED -> STOPPED`.
- `PAUSED` and `STOPPED` sessions refuse market-bar event execution; `STOPPED` sessions reject new order submissions.
- Bar events are recorded in immutable `paper_session_events` with `UniqueConstraint("paper_session_id", "idempotency_key")` (`BAR:{bar_id}:{timestamp_utc}`) preventing duplicate execution and out-of-order replay.
- Missing intervals emit explicit gap warnings without fabricating missing candles; stale bars record `BAR_STALE` with 0 fills; future-dated bars fail closed.

## 4. Recovery & Reconciliation (`ExecutionReconciliationService`)
`POST /api/v1/paper-trading/reconciliation/{account_id}` audits:
1. Double-entry trial balance (`total_debits == total_credits`).
2. `ASSET:CASH` and `ASSET:RESERVED_CASH` ledger postings vs. `portfolio_accounts`.
3. Active order `reserved_cash_amount` sum vs. `account.reserved_cash`.
4. Terminal orders holding non-zero `reserved_cash_amount`.
5. `OrderFillModel` sum vs. `OrderModel.filled_quantity` and `ORDER_OVERFILLED` guards.
6. Orphaned fills or fills lacking `FILL_BUY` / `FILL_SELL` journal entries.
7. Net fill quantities and `ASSET:INVENTORY:*` postings vs. `positions`.
8. Stuck intermediate orders and overdue active `DAY` orders.

`POST /api/v1/paper-trading/reconciliation/{account_id}/recover` performs auditable restart recovery without silently mutating balanced ledger history:
- Fails pre-risk interrupted orders (`CREATED`/`VALIDATED`/`PENDING_RISK -> FAILED`).
- Re-establishes pre-ack orders (`APPROVED`/`SUBMITTED -> ACKNOWLEDGED`).
- Finalizes interrupted `CANCEL_REQUESTED` orders (`-> CANCELLED` or `FILLED`) and releases unused cash reserves via balanced double-entry `JournalEntry` postings.
- Expires overdue `DAY` orders and persists immutable `execution_reconciliation_runs` audit reports.

## 5. Known Limitations
- Execution remains bar-level (OHLCV) rather than Level-2 order-book tick replay; fill participation is bounded by `bar.volume * max_participation_rate`.
- Automated market-data streaming daemon is not included in zero-cost local mode; new bars are persisted via `market-data/ingest` and evaluated deterministically via `process-bar` / `process-pending`.
- Bundled exchange calendars remain `SAMPLE_DEFAULT` until verified external calendar feeds are connected; enabling `enforce_market_hours=True` fails closed by design.
