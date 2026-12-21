# System Overview (Phase 0)

## Purpose
The **Personal Quantitative Algorithmic Trading System** is a local-first, zero-cost, modular trading platform designed to support Indian (NSE/BSE) and global financial markets across quantitative research, historical backtesting, paper trading, and future live broker execution.

## Phase 0 Scope vs. Future Phases

| Capability | Phase 0 Status | Planned Phase |
|---|---|---|
| FastAPI application shell, config validation, structured logging | **Implemented** | Phase 0 |
| Health (`/api/v1/health`) and Readiness (`/api/v1/ready`) endpoints | **Implemented** | Phase 0 |
| Core domain primitives & dependency-inversion `Protocol` contracts | **Implemented** | Phase 0 |
| SQLAlchemy 2.x + Alembic PostgreSQL foundation | **Implemented** (schema deferred) | Phase 0 / Phase 1 |
| Next.js + TypeScript + Tailwind + shadcn/ui status shell | **Implemented** | Phase 0 |
| Docker Compose local stack definitions | **Implemented** | Phase 0 |
| Market data ingestion (India & Global feeds) | **Planned** | Phase 1 |
| Quantitative research & backtesting engine | **Planned** | Phase 1–2 |
| Pre-trade risk engine & portfolio ledger | **Planned** | Phase 2 |
| Paper trading & live broker execution adapters | **Planned** | Phase 3+ |

## High-Level Data & Control Flow (Target Architecture)

```text
[MarketDataProvider] --> [Research / Backtesting]
        |
        v
   [Strategy] --(OrderIntent)--> [RiskValidator] --(ValidatedOrder)--> [ExecutionAdapter (Paper | Live)]
                                        |                                         |
                                        v                                         v
                                [PortfolioLedger] <---(ExecutionReceipt)----------+
```

In Phase 0, live trading is locked off (`TRADING_MODE=disabled`, `LIVE_TRADING_ENABLED=false`) and enforced at configuration validation time.
