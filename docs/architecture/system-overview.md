# System Overview (Phase 1: Core Trading Engine)

## Purpose
The **Personal Quantitative Algorithmic Trading System** is a local-first, zero-cost, modular trading platform supporting Indian (NSE/BSE) and global financial markets.

## Implemented vs. Planned Capabilities

| Capability | Status | Phase |
|---|---|---|
| FastAPI shell, config validation, structured JSON logging with redaction | **Implemented** | Phase 0 |
| Health (`/api/v1/health`) and Readiness (`/api/v1/ready`) endpoints | **Implemented** | Phase 0 |
| Deterministic `Decimal` monetary math & string-encoded DTO contracts | **Implemented** | Phase 1 |
| PostgreSQL 16-table schema & Alembic migrations `0001`–`0003` (incl. ledger triggers & account timezone) | **Implemented** | Phase 1 |
| Instrument master & maintainable exchange calendars (2026 sample vs. importable 2027+ fail-closed coverage) | **Implemented** | Phase 1 |
| Offline CSV baseline + optional delayed Stooq EOD ingestion with deduplication ([Market Data Docs](../operations/market-data.md)) | **Implemented** | Phase 1 |
| Genuine immutable double-entry portfolio ledger (cash reservations, weighted avg cost, dated P&L) | **Implemented** | Phase 1 |
| Fail-closed auditable Pre-Trade Risk Validator & account-timezone daily loss circuit breaker | **Implemented** | Phase 1 |
| OMS state machine, idempotency keys, validated fee schedules & Paper Adapter ([OHLC Limits](../operations/paper-execution.md)) | **Implemented** | Phase 1 |
| Append-only `audit_events` & Next.js read-only inspection views | **Implemented** | Phase 1 |
| Automated strategy runners & historical backtesting suite | **Planned** | Phase 2 |
| Live broker execution adapters | **Planned (Locked Off)** | Phase 3+ |

## Phase 1 Order & Accounting Flow

```text
[Offline CSV / Delayed EOD] --> [ohlcv_bars (deduplicated)]
                                       |
[OrderIntent + Idempotency-Key]        v
        |                     [PreTradeRiskValidator] --(rejected)--> [RISK_REJECTED + AuditEvent]
        v                              | (approved)
   [OrderModel] <--(reserve cash)------+
        |
        v
[PaperExecutionAdapter] --(real stored bar + slippage + FeeSchedule)--> [OrderFill]
                                                                            |
                                                                            v
                                                  [Balanced Double-Entry JournalEntry & Position]
```

`LIVE_TRADING_ENABLED` remains strictly `false` and live execution raises `LiveTradingDisabledError` (`HTTP 403`).
