# Personal Quantitative Algorithmic Trading System

**Phase 0–8: Foundation, Core Engine, Strategy Research, Paper Trading Operations, Operational Readiness, Quantitative Optimization, Promotion Governance & Market Data Infrastructure** — Local-first, zero-cost, modular algorithmic trading platform targeting Indian (NSE/BSE) and global financial markets.

> **Safety Notice:** Live broker connectivity and real-money execution remain **strictly disabled** (`LIVE_TRADING_ENABLED=false`). Paper execution is isolated from both live trading and historical backtesting, operating deterministically on persisted OHLCV market data.

## Repository Structure

```text
personal-quant-trading-system/
├── apps/web/                 # Next.js + TypeScript + Tailwind UI (/, /research, /market-data, /paper, /governance)
├── backend/
│   ├── api/v1/               # FastAPI versioned endpoints (orders, paper-trading, research, market-data, governance)
│   ├── core/                 # Settings validation, Decimal money, domain models, Protocol ports
│   ├── storage/              # SQLAlchemy 2.x models, UTC sessions, Alembic migrations (0001–0018)
│   ├── monitoring/           # Structured JSON logging with redaction, audit log, health/readiness
│   ├── market_data/          # Offline CSV + Stooq adapters, versioned historical datasets, calendars
│   ├── research/             # Zero-lookahead indicators, walk-forward, optimizer, robustness, portfolio
│   ├── governance/           # Strategy versioning, multi-gate eligibility, reviewer auth & paper snapshots
│   ├── validation/           # Isolated independent quant verifier & tolerance enforcement
│   ├── strategies/           # Allowlisted deterministic strategy framework (no eval/exec)
│   ├── backtesting/          # Deterministic historical backtest simulation & strategy comparison
│   ├── portfolio/            # Immutable double-entry accounting ledger, reserves, dated realized P&L
│   ├── risk/                 # Fail-closed PreTradeRiskValidator & resting-order revalidation
│   └── execution/            # OMS state machine, PaperExecutionAdapter, PaperTradingEngine, Reconciliation
├── infrastructure/           # Dockerfiles, PostgreSQL init SQL, CI workflows
├── tests/                    # Unit, PostgreSQL integration/migration, and end-to-end API tests
├── scripts/                  # Local dev, backup/restore, and DB check utilities
└── docs/                     # Architecture, security baseline, research & paper trading guides
```

## Quick Start

See [Local Development Guide](docs/operations/local-development.md) for full Python, PostgreSQL, Docker Compose, and Next.js setup instructions.

### Key Endpoints & Pages
- `GET /api/v1/health` & `GET /api/v1/ready` — Liveness & PostgreSQL readiness checks
- `POST /api/v1/orders`, `POST /api/v1/orders/{id}/cancel`, `POST /api/v1/orders/{id}/expire` — Idempotent Paper OMS
- `POST /api/v1/paper-trading/sessions` (+ `/start`, `/pause`, `/resume`, `/stop`, `/process-bar`, `/process-pending`) & `GET /api/v1/paper-trading/accounts/{id}/operations-report` — Persistent Paper Trading Sessions, Equity/Drawdown Monitoring & Phase 6 Operational Reports
- `GET /api/v1/market-data/providers`, `GET /api/v1/market-data/dashboard`, `POST /api/v1/market-data/ingest`, `POST /api/v1/market-data/corporate-actions` — Phase 8 Providers, Quality Monitoring, Lineage, Calendars & Corporate Actions
- `POST /api/v1/paper-trading/reconciliation/{account_id}` (+ `/recover`) — Accounting & Execution Recovery
- `POST /api/v1/research/walk-forward`, `/optimize`, `/robustness/*`, `/portfolio-analysis`, `/execution-analysis`, `/compare-multi` — Phase 5/7 Quant Research & Optimization
- `POST /api/v1/governance/versions`, `/promotions/{id}/review`, `/deployments/{id}/activate` — Phase 5.5 Promotion Governance
- Frontend UI: `/` (Foundation Status), `/research` (Backtesting, Datasets & Phase 5/7 Quant Lab), `/market-data` (Phase 8 Providers, Coverage, Calendars & Corporate Actions), `/paper` (Paper Trading & Reconciliation Workspace), `/governance` (Strategy Promotion Governance)

### Documentation
- [System Overview](docs/architecture/system-overview.md)
- [Module Boundaries](docs/architecture/module-boundaries.md)
- [Paper Trading, Execution Recovery & Reconciliation](docs/operations/paper-trading.md)
- [OHLC Paper Execution Assumptions](docs/operations/paper-execution.md)
- [Backtesting Methodology](docs/research/backtesting-methodology.md)
- [Phase 5 Quantitative Research & Optimization](docs/research/phase5-quant-research.md)
- [Phase 5 Sign-Off & Readiness Report](docs/research/phase5-sign-off.md)
- [Initial Technology Decisions](docs/decisions/initial-technology-decisions.md)
- [Security Baseline](docs/security/security-baseline.md)
- [Operational Runbook (Phase 4 Setup, Trading, Recovery & DR)](docs/operations/operational-runbook.md)
- [Local Development](docs/operations/local-development.md)
- [Backup and Recovery](docs/operations/backup-and-recovery.md)
