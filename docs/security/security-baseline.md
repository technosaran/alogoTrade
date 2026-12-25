# Security Baseline (Phases 0–6)

## Implemented Controls

1. **No Hardcoded Secrets:** `DATABASE_URL` and credentials are never hardcoded in Python or TypeScript source files. `Settings.DATABASE_URL` uses `pydantic.SecretStr` to prevent accidental serialization in logs or representations.
2. **Environment Isolation:** `.env` and secret key extensions (`*.pem`, `*.key`, `*.dump`) are excluded in `.gitignore`. Only `.env.example` with explicit placeholder values is tracked. Tracked files and full Git commit history are periodically verified free of credentials.
3. **Permanent Live-Trading Kill-Switch:** `Settings` permanently rejects `LIVE_TRADING_ENABLED=true` and restricts `TRADING_MODE` to `"disabled"` or `"paper"`. Paper execution and pre-trade risk layers raise `LiveTradingDisabledError` (`HTTP 403`) on any `LIVE` environment request.
4. **Restricted CORS:** Wildcard `*` is rejected by `Settings.validate_cors_origins`. Only explicit local frontend origins (`http://localhost:3000`, `http://127.0.0.1:3000`) are permitted by default, with `allow_credentials=False`.
5. **Safe Error Handling & Log Redaction:** Global exception handlers sanitize `AppError`, `RequestValidationError`, `HTTPException` (including generic masking for `>= 500` errors), and unhandled `Exception` payloads. `StructuredJsonFormatter` automatically masks database DSN passwords, bearer tokens, and both unquoted and single/double-quoted `password=/secret=/api_key=/token=` patterns in logs, exception tracebacks, and cycle-runner outputs. Read-only `GET` endpoints perform no database mutations.
6. **HTTP Security Headers & Request ID Validation:** Every backend response includes `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, and `X-Request-ID` (strictly validated against `^[A-Za-z0-9._-]{1,64}$`; invalid headers are replaced with a fresh UUID). OpenAPI docs (`/docs`, `/redoc`, `/openapi.json`) are disabled when `APP_ENV=production`.
7. **Container & Network Hardening:**
   - Local backend defaults to `127.0.0.1:8000` (not `0.0.0.0`).
   - `docker-compose.yml` binds exposed ports strictly to `127.0.0.1`.
   - Dockerfiles run as non-root users (`appuser`, `nextjs`), enforce `cap_drop: [ALL]`, `read_only: true` on app containers, and `no-new-privileges:true`.
8. **PostgreSQL UTC, Least-Privilege Role, Immutability & Backup Safety:** SQLAlchemy enforces `timezone=utc` and parameter hiding (`hide_parameters=not DB_ECHO`). `init.sql` dynamically sets UTC for any `POSTGRES_DB` and pre-creates `quant_app_role`. Migrations `0002` through `0016_phase55_5_complete_audit` attach PostgreSQL `BEFORE INSERT/UPDATE/DELETE`, `BEFORE TRUNCATE`, and deferred `CONSTRAINT TRIGGER` MVCC audit-coupling protections (`governance_internal.tx_audit_marks`) across financial, governance, and audit tables (`journal_entries`, `ledger_postings`, `paper_session_events`, `execution_reconciliation_runs`, `audit_events`, `order_state_transitions`, `corporate_actions`, `order_fills`, `risk_evaluations`, `calendar_verification_history`, `historical_*`, `backtest_*`, `strategy_versions`, `validation_runs`, `strategy_promotions`, `promotion_audit_events`, `paper_deployment_snapshots`). Running the API via `scripts/provision_app_role.py` (`quant_app` verified with `scripts/check_db.py --require-least-privilege`) removes table ownership, `PUBLIC` schema/TEMP creation, and superuser privileges from runtime so PostgreSQL blocks `ALTER TABLE ... DISABLE TRIGGER`, `DROP TRIGGER`, `TRUNCATE`, `TEMP` table shadowing, and unauthorized `UPDATE`/`DELETE` on immutable and evidence tables. Backup/restore scripts require SHA-256 verification plus explicit double confirmation before overwriting any active database.

## Changing GitHub Repository Visibility to Private

To restrict access to this personal trading repository without modifying GitHub settings automatically:

1. **GitHub Web UI:**
   - Open `https://github.com/technosaran/alogoTrade/settings`.
   - Scroll to **Danger Zone** -> **Change repository visibility**.
   - Select **Change to private** and confirm by typing `technosaran/alogoTrade`.
2. **GitHub CLI (only when explicitly authorized by the repository owner):**
   ```bash
   gh repo edit technosaran/alogoTrade --visibility private --accept-visibility-change-consequences
   ```
3. **Verify post-change state:**
   - Run `gh repo view technosaran/alogoTrade --json visibility` and confirm it returns `{"visibility":"PRIVATE"}`.
