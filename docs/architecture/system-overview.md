# System Overview (Phase 1: Core Trading Engine)

## Purpose
The **Personal Quantitative Algorithmic Trading System** is a local-first, zero-cost, modular trading platform supporting Indian (NSE/BSE) and global financial markets.

## Implemented vs. Planned Capabilities

| Capability | Status | Phase |
|---|---|---|
| FastAPI shell, config validation, structured JSON logging with redaction | **Implemented** | Phase 0 |
| Health (`/api/v1/health`) and Readiness (`/api/v1/ready`) endpoints | **Implemented** | Phase 0 |
| Deterministic `Decimal` monetary math & string-encoded DTO contracts | **Implemented** | Phase 1 |
| PostgreSQL schema & Alembic migrations `0001`–`0004` (ledger triggers, Phase 2 research tables) | **Implemented** | Phase 1–2 |
| Instrument master & maintainable exchange calendars (2026 sample vs. importable 2027+ fail-closed coverage) | **Implemented** | Phase 1 |
| Offline CSV baseline + versioned Phase 2 historical datasets & gap reports ([Market Data Docs](../operations/market-data.md)) | **Implemented** | Phase 1–2 |
| Genuine immutable double-entry portfolio ledger (cash reservations, weighted avg cost, dated P&L) | **Implemented** | Phase 1 |
| Fail-closed auditable Pre-Trade Risk Validator & account-timezone daily loss circuit breaker | **Implemented** | Phase 1 |
| OMS state machine, idempotency keys, validated fee schedules & Paper Adapter ([OHLC Limits](../operations/paper-execution.md)) | **Implemented** | Phase 1 |
| 8 zero-lookahead technical indicators & allowlisted 5-strategy framework ([Strategy & Indicator Guide](../research/strategies-and-indicators.md)) | **Implemented** | Phase 2 |
| Deterministic event-driven backtesting engine, risk gates & 19 metrics ([Backtesting Methodology](../research/backtesting-methodology.md)) | **Implemented** | Phase 2 |
| Next.js Research & Strategy Comparison workspace (`/research`) & Engine shell (`/`) | **Implemented** | Phase 0–2 |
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
