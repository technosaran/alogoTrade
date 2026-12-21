# Security Baseline (Phase 0)

## Implemented Controls

1. **No Hardcoded Secrets:** `DATABASE_URL` and credentials are never hardcoded in Python or TypeScript source files. `Settings.DATABASE_URL` uses `pydantic.SecretStr` to prevent accidental serialization in logs or representations.
2. **Environment Isolation:** `.env` and secret key extensions (`*.pem`, `*.key`, `*.dump`) are excluded in `.gitignore`. Only `.env.example` with explicit placeholder values is tracked.
3. **Phase 0 Trading Kill-Switch:** `Settings` rejects `LIVE_TRADING_ENABLED=true` and restricts `TRADING_MODE` to `"disabled"`, preventing accidental live trading or broker authentication during foundation setup.
4. **Restricted CORS:** Wildcard `*` is rejected by `Settings.validate_cors_origins`. Only explicit local frontend origins (`http://localhost:3000`, `http://127.0.0.1:3000`) are permitted by default, with `allow_credentials=False`.
5. **Safe Error Handling & Log Redaction:** Global exception handlers sanitize `AppError`, `RequestValidationError`, `HTTPException` (including generic masking for `>= 500` errors), and unhandled `Exception` payloads. `StructuredJsonFormatter` automatically masks database DSN passwords, bearer tokens, and `password=/secret=/token=` patterns in logs and exception tracebacks.
6. **HTTP Security Headers & Request ID Validation:** Every backend response includes `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, and `X-Request-ID` (strictly validated against `^[A-Za-z0-9._-]{1,64}$`; invalid headers are replaced with a fresh UUID). OpenAPI docs (`/docs`, `/redoc`, `/openapi.json`) are disabled when `APP_ENV=production`.
7. **Container & Network Hardening:**
   - Local backend defaults to `127.0.0.1:8000` (not `0.0.0.0`).
   - `docker-compose.yml` binds exposed ports strictly to `127.0.0.1`.
   - Dockerfiles run as non-root users (`appuser`, `nextjs`), enforce `cap_drop: [ALL]`, `read_only: true` on app containers, and `no-new-privileges:true`.
8. **PostgreSQL UTC & Backup Safety:** SQLAlchemy enforces `timezone=utc` and parameter hiding (`hide_parameters=not DB_ECHO`), `init.sql` dynamically sets UTC for any `POSTGRES_DB`, and backup/restore scripts require SHA-256 verification plus explicit double confirmation before overwriting any active database.
