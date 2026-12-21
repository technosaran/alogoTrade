# Personal Quantitative Algorithmic Trading System

**Phase 0: Foundation** — Local-first, zero-cost, modular foundation for a personal algorithmic trading platform targeting Indian and global markets.

> **Safety Notice:** Phase 0 implements only the core application, database, frontend shell, architecture boundaries, and verification tooling. Live trading, broker connectivity, and automated order routing are **disabled** (`TRADING_MODE=disabled`, `LIVE_TRADING_ENABLED=false`).

## Repository Structure

```text
personal-quant-trading-system/
├── apps/web/                 # Next.js + TypeScript + Tailwind + shadcn/ui shell
├── backend/
│   ├── api/                  # FastAPI entry point, middleware, v1 endpoints
│   ├── core/                 # Settings validation, domain models, Protocol ports, errors
│   ├── storage/              # SQLAlchemy 2.x engine/session lifecycle + Alembic migrations
│   ├── monitoring/           # Structured JSON logging + health/readiness probes
│   ├── market_data/          # MarketDataProvider boundary (Phase 1+)
│   ├── research/             # Quantitative research boundary (Phase 1+)
│   ├── strategies/           # Strategy boundary (Phase 1+)
│   ├── backtesting/          # BacktestEngine boundary (Phase 1+)
│   ├── portfolio/            # PortfolioLedger boundary (Phase 2+)
│   ├── risk/                 # RiskValidator pre-trade gate boundary (Phase 2+)
│   ├── execution/            # Paper & Live ExecutionAdapter boundary (Phase 3+)
│   └── notifications/        # NotificationChannel boundary (Phase 2+)
├── infrastructure/           # Dockerfiles, PostgreSQL init SQL, deployment notes
├── tests/                    # Unit, integration, and end-to-end tests
├── scripts/                  # Local dev and DB check utilities
└── docs/                     # Architecture, ADRs, security baseline, operations
```

## Quick Start

See [Local Development Guide](docs/operations/local-development.md) for full setup instructions.

### Key Endpoints
- `GET /api/v1/health` — Application liveness check
- `GET /api/v1/ready` — Dependency readiness check (verifies PostgreSQL when configured)

### Documentation
- [System Overview](docs/architecture/system-overview.md)
- [Module Boundaries](docs/architecture/module-boundaries.md)
- [Initial Technology Decisions](docs/decisions/initial-technology-decisions.md)
- [Security Baseline](docs/security/security-baseline.md)
- [Local Development](docs/operations/local-development.md)
