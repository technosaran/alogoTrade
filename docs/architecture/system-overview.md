# System Overview (Phases 0–6)

## Purpose
The **Personal Quantitative Algorithmic Trading System** is a local-first, zero-cost, modular trading platform supporting Indian (NSE/BSE) and global financial markets.

## Implemented vs. Planned Capabilities

| Capability | Status | Phase |
|---|---|---|
| FastAPI shell, config validation, structured JSON logging with redaction | **Implemented** | Phase 0 |
| Health (`/api/v1/health`) and Readiness (`/api/v1/ready`) endpoints | **Implemented** | Phase 0 |
| Deterministic `Decimal` monetary math & string-encoded DTO contracts | **Implemented** | Phase 1 |
| PostgreSQL schema & Alembic migrations `0001`–`0016` (ledger triggers, Phase 2 research, Phase 3 paper sessions, Phase 5 quant research, Phase 5.5 immutable governance & `governance_internal.tx_audit_marks`) | **Implemented** | Phase 1–5.5 |
| Instrument master & maintainable exchange calendars (2026 sample vs. importable 2027+ fail-closed coverage) | **Implemented** | Phase 1–2 |
| Offline CSV baseline + versioned Phase 2 historical datasets & gap reports ([Market Data Docs](../operations/market-data.md)) | **Implemented** | Phase 1–2 |
| Genuine immutable double-entry portfolio ledger (cash reservations, weighted avg cost, dated P&L) | **Implemented** | Phase 1 |
| Fail-closed auditable Pre-Trade Risk Validator, resting-order revalidation, & daily loss circuit breaker | **Implemented** | Phase 1–3 |
| OMS state machine (`CREATED` -> `VALIDATED` -> `PENDING_RISK` -> `APPROVED` -> `SUBMITTED` -> `ACKNOWLEDGED` -> fills/cancel/expire), idempotency keys & Paper Adapter ([OHLC Limits](../operations/paper-execution.md)) | **Implemented** | Phase 1–3 |
| 8 zero-lookahead technical indicators & allowlisted 5-strategy framework ([Strategy & Indicator Guide](../research/strategies-and-indicators.md)) | **Implemented** | Phase 2 |
| Deterministic event-driven backtesting engine, risk gates & 19 metrics ([Backtesting Methodology](../research/backtesting-methodology.md)) | **Implemented** | Phase 2 |
| Persistent event-driven paper trading sessions (`CREATED`/`RUNNING`/`PAUSED`/`STOPPED`), multi-bar `STOP_LIMIT` tracking, DST/calendar `DAY` expiry, and execution reconciliation/recovery ([Paper Trading Guide](../operations/paper-trading.md)) | **Implemented** | Phase 3 |
| Walk-forward validation, parameter optimization, Monte Carlo, block bootstrap, DSR/PBO, portfolio analytics & independent reference verification | **Implemented** | Phase 5–5.5 |
| Promotion governance state machine, PBKDF2 reviewer auth & immutable deployment snapshots | **Implemented** | Phase 5.5 |
| Phase 6 read-only paper operations reporting, delayed/EOD bar execution guards, quality diagnostics & isolated `scripts/run_paper_cycle.py` runner | **Implemented** | Phase 6 |
| Next.js Engine (`/`), Research (`/research`), Governance (`/governance`), & Paper Trading (`/paper`) workspaces | **Implemented** | Phase 0–6 |
| Live broker execution adapters | **Permanently Disabled (`LIVE_TRADING_ENABLED=false`)** | Out of Scope |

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
