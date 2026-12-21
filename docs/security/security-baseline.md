# Security Baseline (Phase 0)

## Implemented Controls

1. **No Hardcoded Secrets:** `DATABASE_URL` and credentials are never hardcoded in Python or TypeScript source files. `Settings.DATABASE_URL` uses `pydantic.SecretStr` to prevent accidental serialization in logs or representations.
2. **Environment Isolation:** `.env` and secret key extensions (`*.pem`, `*.key`, `*.dump`) are excluded in `.gitignore`. Only `.env.example` with explicit placeholder values is tracked.
3. **Phase 0 Trading Kill-Switch:** `Settings` rejects `LIVE_TRADING_ENABLED=true` and restricts `TRADING_MODE` to `"disabled"`, preventing accidental live trading or broker authentication during foundation setup.
4. **Restricted CORS:** Wildcard `*` is rejected by `Settings.validate_cors_origins`. Only explicit local frontend origins (`http://localhost:3000`, `http://127.0.0.1:3000`) are permitted by default, with `allow_credentials=False`.
5. **Safe Error Handling:** Global exception handlers sanitize `AppError`, `RequestValidationError`, `HTTPException`, and unhandled `Exception` payloads. Stack traces, SQL connection strings, and internal paths are never returned in HTTP responses.
6. **HTTP Security Headers:** Every backend response includes `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, and `X-Request-ID`. OpenAPI docs (`/docs`, `/redoc`, `/openapi.json`) are disabled when `APP_ENV=production`.
7. **Container & Network Hardening:**
   - Local backend defaults to `127.0.0.1:8000` (not `0.0.0.0`).
   - `docker-compose.yml` binds exposed ports strictly to `127.0.0.1`.
   - Dockerfiles run as non-root users (`appuser`, `nextjs`) and use `no-new-privileges:true`.
