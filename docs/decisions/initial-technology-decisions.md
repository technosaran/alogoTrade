# Initial Technology Decisions (Phase 0)

All technologies were selected under the **strict zero-cost, local-first, open-source, no-vendor-lock-in** mandate.

## Backend Stack

- **Python (`>=3.12`, targeting `3.13` in Docker):** Standard ecosystem for quantitative research and low-latency prototyping. Local development verified on Python 3.12.10; Docker runtime targets Python 3.13-slim.
- **FastAPI + Uvicorn:** Typed async/sync ASGI API framework with automatic OpenAPI schema generation (disabled in `production`).
- **Pydantic v2 + `pydantic-settings`:** Strict startup validation for environment variables, secret masking (`SecretStr`), and deterministic JSON response envelopes.
- **NumPy, Pandas, SciPy:** Free open-source numerical and statistical foundation for upcoming Phase 1–2 research and backtesting.
- **SQLAlchemy 2.x + Alembic + `psycopg` (v3 binary):** Industry-standard ORM/Core toolkit and migration engine targeting local PostgreSQL without managed cloud dependencies.
- **Pytest + HTTPX + Ruff + Mypy:** Fast unit/integration testing, unified formatting/linting, and static type checking.

## Frontend Stack

- **Next.js (App Router) + TypeScript:** Clean modular UI foundation with strict compile-time typing.
- **Tailwind CSS + shadcn/ui pattern:** Local source-owned UI primitives (`Card`, `Badge`, `Button`) with CSS variable theming (dark and light mode) and zero runtime vendor lock-in.
- **Vitest + React Testing Library:** Fast local component and API-connectivity testing.

## Infrastructure & Zero-Cost Notes

- **PostgreSQL 16 (Local / Docker):** Replaces paid or cloud-hosted databases (no Supabase, Neon, or RDS).
- **Redis:** Deferred until an actual caching, pub/sub, or queue requirement exists.
- **Zero-Cost Market Data & Broker Caveat:** Free historical/delayed feeds (e.g., NSE public endpoints, Yahoo Finance/Stooq for research) have rate limits and latency constraints; real-time tick data and live order routing in Phase 3+ depend on a user-held free broker API (e.g., broker-provided API keys without paid data subscriptions). These integrations are intentionally deferred to Phase 1+.
