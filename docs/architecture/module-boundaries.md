# Module Boundaries and Dependency Rules

## Core Architectural Principle
All trading subsystems communicate across **explicit `Protocol` interfaces** defined in `backend/core/interfaces.py` using immutable domain value objects in `backend/core/domain.py`. High-level domain logic never imports concrete infrastructure or broker SDKs.

## Subsystem Responsibilities

1. **`backend/api/` (Application & HTTP Layer)**
   - Owns FastAPI routing, request context (`X-Request-ID`), CORS, security headers, and standardized `ApiResponse` serialization.
   - Must not embed trading, risk, or broker business logic.

2. **`backend/core/` (Domain & Configuration Kernel)**
   - Owns validated environment configuration (`Settings`), standardized error/response envelopes, domain primitives (`InstrumentId`, `MarketBar`, `OrderIntent`, `ValidatedOrder`, `RiskDecision`, `ExecutionReceipt`, `PortfolioSnapshot`), and `Protocol` ports.
   - Has zero dependencies on `api/`, `storage/`, or broker adapters.

3. **`backend/market_data/`**
   - Implements `MarketDataProvider` in Phase 1+ to normalize Indian and global market feeds into `MarketBar` objects.

4. **`backend/research/`**
   - Quantitative notebooks/modules for statistical research, factor construction, and signal diagnostics using NumPy, Pandas, and SciPy.

5. **`backend/strategies/`**
   - Implements `Strategy.generate_intents(...) -> Sequence[OrderIntent]`.
   - **Hard Rule:** Strategies may never import `backend/execution/` or broker SDKs, and may never place orders directly.

6. **`backend/backtesting/`**
   - Implements `BacktestEngine` for deterministic historical simulation over `MarketBar` streams.

7. **`backend/risk/`**
   - Implements `RiskValidator.validate(intent, portfolio) -> RiskDecision`.
   - **Hard Rule:** Every `OrderIntent` must pass through independent risk validation to obtain a `ValidatedOrder` before reaching any `ExecutionAdapter`.

8. **`backend/portfolio/`**
   - Implements `PortfolioLedger` for cash, position, and valuation accounting.

9. **`backend/execution/`**
   - Implements `ExecutionAdapter.submit_order(order: ValidatedOrder) -> ExecutionReceipt`.
   - Supports independent `PAPER` and `LIVE` adapters sharing the same port contract.

10. **`backend/storage/`**
    - Owns SQLAlchemy `Engine`, session lifecycle (`DatabaseManager`, `get_db_session`), shared `Base` metadata with PostgreSQL naming conventions, and Alembic migrations.

11. **`backend/notifications/` & `backend/monitoring/`**
    - `monitoring` owns structured JSON logging and health/readiness evaluation (`implemented in Phase 0`).
    - `notifications` owns operational alerting channels (`interface defined in Phase 0`).
