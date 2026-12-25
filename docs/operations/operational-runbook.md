# Local Operational Runbook — Phases 0–6 Paper Trading & Hardening

This runbook documents the verified, zero-cost, local-first operating procedures for `alogoTrade`.

> **Safety Invariant:** Live broker connectivity and real-money execution remain permanently disabled (`LIVE_TRADING_ENABLED=false`). Paper execution operates exclusively on persisted local PostgreSQL data.

---

## 1. Supported Local Architecture & Prerequisites

- **OS:** Windows 10/11 (PowerShell 5.1+ / Windows Terminal) or Linux/WSL2
- **Python:** 3.12+ (`3.13` in CI & Docker; install `.venv` with `pip install -e ".[dev]"`)
- **Node.js & npm:** Node.js `24+`, npm `11+`
- **PostgreSQL 16.8+** via either:
  - **Docker Desktop (verified local option):** runs `postgres:16.8-alpine` bound strictly to `127.0.0.1:5432` via `docker-compose.yml`, OR
  - **Native PostgreSQL 16:** `winget install PostgreSQL.PostgreSQL.16` (always match client/server major version `16.x`; PostgreSQL 17+ `pg_dump` emits `SET transaction_timeout = 0;` which PostgreSQL 16 servers reject on restore unless using `-ContainerName pqts-postgres`).

---

## 2. Environment Configuration (`.env`)

1. Copy the template:
   ```powershell
   Copy-Item .env.example .env
   ```
2. Edit `.env` with strong local-only credentials (**never commit `.env`**):
   - Set `POSTGRES_PASSWORD=<strong_local_password>`
   - Set matching `DATABASE_URL=postgresql+psycopg://quant_user:<strong_local_password>@127.0.0.1:5432/quant_trading`
   - To enable paper OMS/sessions locally, set `TRADING_MODE=paper` and keep `LIVE_TRADING_ENABLED=false` (setting `LIVE_TRADING_ENABLED=true` is rejected at startup by `Settings.validate_live_trading_disabled`).
   - Delayed-data execution defaults (`PAPER_ALLOW_EOD_FILLS=false`, `PAPER_ALLOW_DELAYED_EXECUTION=false`, `PAPER_MAX_INTRADAY_DELAY_MINUTES=0`, `PAPER_MAX_INTRADAY_BAR_AGE_MINUTES=60`) fail closed on delayed or EOD bars for intraday paper execution.
   - Keep `BACKEND_HOST=127.0.0.1` and `CORS_ORIGINS=["http://localhost:3000","http://127.0.0.1:3000"]`.

---

## 3. Database Initialization, Least-Privilege Role & Migrations

1. Ensure PostgreSQL is running (Docker Compose Postgres or native):
   ```powershell
   docker compose --env-file .env up -d postgres
   ```
2. Initialize UTC timezone (`init.sql` runs automatically on fresh Docker volume initialization; run manually on existing/native DBs):
   ```powershell
   Get-Content infrastructure\database\init.sql -Raw | docker exec -i pqts-postgres psql -U quant_user -d quant_trading -v ON_ERROR_STOP=1
   docker exec pqts-postgres psql -U quant_user -d quant_trading -tAc "SHOW TIMEZONE;"
   # Must return: UTC
   ```
3. Verify DB connectivity, apply all Alembic migrations (`0001` through `0016_phase55_5_complete_audit`), and verify offline downgrade SQL:
   ```powershell
   .\.venv\Scripts\python.exe scripts\check_db.py
   .\.venv\Scripts\python.exe -m alembic upgrade head
   .\.venv\Scripts\python.exe -m alembic current
   # Optional offline downgrade verification (never run downgrade against your populated app DB):
   .\.venv\Scripts\python.exe -m alembic downgrade head:0015_phase55_4_1_meta_guard --sql
   ```
4. **Hardened Least-Privilege Runtime Role (`NOSUPERUSER`, non-table-owner):** `infrastructure/database/init.sql` pre-creates `quant_app_role` and revokes `TEMP` on the database from `PUBLIC`; Alembic migration `0016` installs `governance_internal.tx_audit_marks` (`SECURITY DEFINER SET search_path = pg_catalog` audit-mark verification removing GUC spoofing risks), locks down `SET search_path = pg_catalog` on all ledger/audit/governance PL/pgSQL functions, enforces `validation_runs` `PENDING` initialization and snapshot status transitions, and updates `public.grant_quant_runtime_privileges(target_role)` so a non-owner runtime role cannot `ALTER TABLE ... DISABLE TRIGGER`, `DROP TRIGGER`, `CREATE TEMP TABLE`, `TRUNCATE`, or `UPDATE`/`DELETE` append-only audit/ledger tables. Provision and verify the runtime role directly:
   ```powershell
   $env:APP_DB_PASSWORD = "<strong_min_12char_app_password>"
   .\.venv\Scripts\python.exe scripts\provision_app_role.py --app-user quant_app
   # Then set DATABASE_URL in .env to quant_app (and BACKEND_DB_USER / BACKEND_DB_PASSWORD for Docker):
   .\.venv\Scripts\python.exe scripts\check_db.py --require-least-privilege
   ```
   > **Running Future Migrations Under `quant_app`:** When `.env` uses `quant_app`, temporarily override `DATABASE_URL` in your PowerShell session with owner credentials (`quant_user`) before running `alembic upgrade head`, then clear the session variable (`Remove-Item Env:DATABASE_URL`) and re-run `scripts\provision_app_role.py --app-user quant_app`.

---

## 4. Starting and Stopping the Application

### Option A — Local Python + Next.js Processes
Start backend and frontend in separate terminals (or use `.\scripts\dev.ps1` for dev):
```powershell
# Terminal 1 (Backend API on 127.0.0.1:8000)
.\.venv\Scripts\python.exe -m uvicorn backend.api.main:app --host 127.0.0.1 --port 8000

# Terminal 2 (Frontend Web UI on 127.0.0.1:3000)
cd apps\web
npm ci
npm run build
npm run start
```
(`apps/web/package.json` already configures `next start --hostname 127.0.0.1 --port 3000`.)
Verify:
- `http://127.0.0.1:8000/api/v1/health` -> HTTP `200`, `live_trading_enabled: false`
- `http://127.0.0.1:8000/api/v1/ready` -> HTTP `200`, `database.status: "healthy"`
- UI routes: `http://127.0.0.1:3000/`, `http://127.0.0.1:3000/paper`, `http://127.0.0.1:3000/research`, `http://127.0.0.1:3000/governance`

Stop gracefully with `Ctrl+C`.

### Option B — Full Docker Compose Stack
```powershell
docker compose --env-file .env up -d --build --wait
# Stop cleanly (preserves pgdata volume):
docker compose --env-file .env down
```
> Note: `docker-compose.yml` defaults `TRADING_MODE=disabled` and `LIVE_TRADING_ENABLED=false`; update `TRADING_MODE=paper` via `.env` / environment override when running paper sessions inside containers, and never delete the `pqts_postgres_data` volume unless intending to destroy local data.

---

## 5. Importing Historical CSV Data

- **Paper Execution Bars (`ohlcv_bars`):** Use `/paper` UI ("Market Data Ingestion") or `POST /api/v1/market-data/ingest` (`provider="csv"` or free delayed EOD `provider="stooq_eod"` with valid `stooq_symbol` on `timeframe="1d"` only; `delay_minutes=1440`). Every bar persists `source`, UTC `bar_timestamp`, `timeframe`, `is_delayed`, `delay_minutes`, `is_adjusted`, and `license_note`, deduplicated by `(instrument_id, timeframe, bar_timestamp)`.
- **Research Backtest Datasets (`historical_datasets`):** Use `/research` UI or `POST /api/v1/research/datasets/import`. Invalid OHLC (`low > high`), negative volume, or duplicate timestamps are rejected cleanly; missing trading intervals are flagged `INCOMPLETE_GAPS` (never fabricated).
- **Important EOD vs Intraday & Delayed Guard:** `PAPER_ALLOW_EOD_FILLS=false` and `PAPER_ALLOW_DELAYED_EXECUTION=false` by default block delayed `1d` / `stooq_eod` bars and vendor-delayed intraday bars (`delay_minutes > PAPER_MAX_INTRADAY_DELAY_MINUTES`) from simulating real-time paper fills. Intraday fills require bars within `PAPER_MAX_INTRADAY_BAR_AGE_MINUTES` (default `60`).

---

## 6. Creating & Funding a Paper Account

1. Open `http://127.0.0.1:3000/paper` or call `POST /api/v1/portfolio/accounts`:
   - Specify `name`, `base_currency` (`INR` / `USD`), explicit `initial_cash` (e.g. `"100000.00"`), and `reporting_timezone` (e.g. `"Asia/Kolkata"` or `"America/New_York"`).
2. Double-entry opening posting creates `DEBIT ASSET:CASH` and `CREDIT LIABILITY:OWNER_EQUITY`.
3. Verify balanced accounting anytime via `GET /api/v1/portfolio/accounts/{account_id}/trial-balance`.

---

## 7. Running Paper Trading Sessions & Monitoring Orders/Positions

1. Register target instrument (`POST /api/v1/instruments` or UI).
2. Review Risk Policy (`PUT /api/v1/risk/policy`):
   - `enforce_market_hours=true` **fails closed** on bundled `SAMPLE_DEFAULT` and `USER_ATTESTED` calendars because no independent official exchange holiday verification provider is enabled. Only set `enforce_market_hours=false` when knowingly replaying manual offline CSV simulations.
3. Create & start a session (`POST /api/v1/paper-trading/sessions` -> `/start` with default `gap_policy="REJECT_INCOMPLETE"`).
4. Submit orders with unique `Idempotency-Key` headers (`POST /api/v1/orders` with `simulate_fill=false` and `paper_session_id`).
5. Process incoming bars chronologically (`/process-bar` or `/process-pending`).
6. Inspect `/paper` (and `GET /api/v1/paper-trading/accounts/{account_id}/operations-report` + `GET /api/v1/market-data/quality`):
   - **Balances, Equity Curve & Risk Limits:** Cash, Reserved Cash, Available Cash, Equity Curve, Drawdown, Gross Exposure %, and Daily Loss Headroom (`today_realized_pnl` vs `max_daily_loss` in `reporting_timezone`). Any position without a stored `ohlcv_bars` mark shows `"Unavailable"` rather than fabricated equity.
   - **Market Data Ingestion & Quality Panel:** Ingest CSV or optional delayed daily Stooq EOD bars directly on `/paper` and verify `missing_interval_count`, delay flags, and `execution_ready` status before firing bars.
   - **Phase 6 Operational Reports:** Switch between Daily Summary, Strategy Performance, Execution Quality & Slippage (`avg_realized_slippage_bps`, itemized fee estimates), Risk Breaches, and Data-Quality Warnings.
   - **Order Lifecycle Inspector:** View immutable `OrderStateTransitionModel` records, `OrderFillModel` fee/slippage receipts, and `RiskEvaluationModel` decisions.
   - **Corporate Actions (`POST /api/v1/portfolio/accounts/{account_id}/corporate-actions`):** Record manual `SPLIT` / `DIVIDEND` adjustments chronologically (`effective_at` must not predate already-settled fills).

---

## 8. Handling Missing Market Data & Recovering Blocked Sessions

- **Why a bar returns `GAP_BLOCKED`:** Under default `gap_policy="REJECT_INCOMPLETE"`, `PaperTradingEngine` detects skipped expected bars (distinct from normal weekends, holidays, and early closes within declared calendar coverage) or bars outside calendar coverage dates. It expires overdue `DAY` orders, preserves pending orders safely without fabricating fills, suppresses strategy signals, and leaves `last_processed_bar_ts` unchanged.
- **Recovery Steps:**
  1. Inspect the `BAR_GAP_BLOCKED` event in `/paper` ("Session Event & Bar Execution Log") to identify missing timestamps or uncovered calendar dates.
  2. **Preferred:** Ingest the missing CSV bars into `ohlcv_bars` (or import extended calendar overrides via `POST /api/v1/calendars/{code}/import` for out-of-coverage dates), then run `/process-pending`.
  3. **Explicit Fallback Only:** If upstream data is permanently unavailable and you accept simulated gap risk, create/continue trading in a new session configured explicitly with `gap_policy="ALLOW_GAPS_EXPLICIT"` (gap metadata and `execution_decision="ALLOWED_EXPLICIT_GAP"` are permanently recorded).

---

## 9. Restarting After an Unexpected Crash

All session states, orders, fills, reservations, double-entry ledger postings, and `paper_session_events` are persisted atomically in PostgreSQL before HTTP responses commit.

If `uvicorn` or the machine terminates unexpectedly mid-session:
1. Restart PostgreSQL and `uvicorn`, and confirm `GET /api/v1/ready` returns `200`.
2. Open `/paper` -> click **Run Restart Recovery** (`POST /api/v1/paper-trading/reconciliation/{account_id}/recover`):
   - Transitions any interrupted pre-`ACKNOWLEDGED` orders cleanly, releases stale terminal reserves, expires overdue `DAY` orders (`now_utc >= expires_at_utc`), and inspects partial fills/events.
3. Replaying already-processed bar IDs (`BAR:{bar_id}:{ts}`) returns `idempotent_replay: true` (`0` duplicate fills or postings). For abandoned Phase 5 research jobs, run `POST /api/v1/research/experiments/recover`.
4. Click **Run Reconciliation** (`POST /api/v1/paper-trading/reconciliation/{account_id}`) and verify `status: "BALANCED"` and `discrepancy_count: 0`.

---

## 10. Running Reconciliation & Tolerances

- Reconciliation checks trial balance (`total_debits == total_credits`), `ASSET:CASH + ASSET:RESERVED_CASH == cash_balance`, active reserve sums, fill/order quantities, chronological `SPLIT`/`DIVIDEND` corporate actions, and `ASSET:INVENTORY:*` book cost.
- **Rounding Tolerance:** Position book-cost (`qty * avg_entry_price`) vs `ASSET:INVENTORY:*` ledger balance allows `max(0.01, 0.01 * (fills + corporate_actions))` due to cumulative `ROUND_HALF_UP` cent/paise rounding across fractional corporate-action splits and partial exits. Any critical/high discrepancy blocks operational readiness and must be investigated rather than suppressed.

---

## 11. Backups, Non-Destructive Restore & Workstation Loss Recovery

### Create & Verify Local Backup
```powershell
# Docker PostgreSQL:
.\scripts\backup_postgres.ps1 -ContainerName pqts-postgres

# Native PostgreSQL (requires pg_dump & pg_restore on PATH):
.\scripts\backup_postgres.ps1
```
Produces `backups/<db>_<UTC_TIMESTAMP>.dump` + BOM-free `<dump>.sha256`, verifies structure via `pg_restore --list`, and prunes dumps older than `14` days only while keeping at least `5` recent dumps (`-MinKeep 5`).

### Safe Restore Into a Separate Test Database
```powershell
# Optional if restoring to a fresh server where quant_app does not exist yet:
$env:APP_DB_PASSWORD = "<strong_min_12char_app_password>"
.\scripts\restore_postgres.ps1 -BackupFile .\backups\quant_trading_<TIMESTAMP>.dump -TargetDatabase quant_trading_restore_verify -ContainerName pqts-postgres
```
- Validates the BOM-free SHA-256 checksum and archive integrity (`pg_restore --list`) before touching any target database.
- Refuses to overwrite an existing database unless `-ConfirmOverwrite` AND interactive exact DB-name typing are supplied.
- Inspects referenced roles in the archive (`pg_restore --schema-only`) and pre-provisions `quant_app_role` (`NOLOGIN`) and non-superuser login roles (`quant_app` when `APP_DB_PASSWORD` is supplied, preserving existing password hashes if already present) before restoration.
- Restores with ownership, table/column/sequence/function ACLs, and `ALTER DEFAULT PRIVILEGES` preserved (`--exit-on-error`), enforces `ALTER DATABASE ... SET timezone TO 'UTC'` + `REVOKE TEMP ON DATABASE ... FROM PUBLIC, quant_app_role, <app_role>`, and verifies `alembic_version`, `PUBLIC`/`governance_internal` restrictions, and UTC post-restore.

### External Encrypted SSD Backup Procedure (Zero-Cost)
> **Important:** Offsite/external backups are **not automatically configured or active** by default; you must perform and verify these manual steps:

1. Generate a verified local dump (`.\scripts\backup_postgres.ps1 -ContainerName pqts-postgres`).
2. Encrypt **both** the `.dump` and `.sha256` before copying off the workstation using free open-source [`age`](https://github.com/FiloSottile/age) or `gpg` (on Windows with Git for Windows, `gpg.exe` is bundled at `C:\Program Files\Git\usr\bin\gpg.exe`):
   ```powershell
   & "C:\Program Files\Git\usr\bin\gpg.exe" --symmetric --cipher-algo AES256 .\backups\quant_trading_<TIMESTAMP>.dump
   ```
3. Copy the `.dump.gpg` (or `.age`) and `.sha256` file to a dedicated external USB SSD drive stored offline in a separate physical location (and optionally copy `.env` secrets to an encrypted password manager — never in plain text or Git).
4. Quarterly, verify the SSD file by decrypting into a temporary folder and restoring into `quant_trading_restore_verify`.

### Recovering If Your Computer Is Lost or Damaged
1. Install Python, Node.js, Git, and PostgreSQL 16+ (or Docker Desktop) on the replacement computer.
2. Clone `https://github.com/technosaran/alogoTrade.git`.
3. Recreate `.env` using credentials from your encrypted password manager and start PostgreSQL.
4. Decrypt your latest SSD backup: `gpg --decrypt -o quant_trading.dump quant_trading_<TIMESTAMP>.dump.gpg`.
5. Pre-provision runtime roles safely (or export `$env:APP_DB_PASSWORD` before running `restore_postgres.ps1`):
   ```powershell
   $env:APP_DB_PASSWORD = "<strong_min_12char_app_password>"
   .\.venv\Scripts\python.exe scripts\provision_app_role.py --app-user quant_app --roles-only
   ```
6. Verify SHA-256 checksum matches `.sha256`, then restore `quant_trading` (with ownership, ACLs, sequences, function restrictions, and default privileges preserved):
   ```powershell
   .\scripts\restore_postgres.ps1 -BackupFile .\quant_trading.dump -TargetDatabase quant_trading -ContainerName pqts-postgres -AppUser quant_app
   ```
7. Apply any newer migrations (if code is ahead of the dump, temporarily using `quant_user` `DATABASE_URL`), re-verify least-privilege permissions (`.\.venv\Scripts\python.exe scripts\check_db.py --require-least-privilege`), start backend + web UI, and run `/reconciliation/{account_id}` to confirm `BALANCED`.

---

## 12. Common Failure Troubleshooting

| Error / Symptom | Likely Cause | Resolution |
|---|---|---|
| `POSTGRES_PASSWORD must be set` | `.env` missing or not copied from `.env.example` | Copy `.env.example` to `.env` and set credentials |
| `LIVE_TRADING_ENABLED must remain false` | `LIVE_TRADING_ENABLED=true` in `.env`/env | Permanently set `LIVE_TRADING_ENABLED=false`; live execution is forbidden |
| `RISK_REJECTED` citing calendar verification | `enforce_market_hours=true` with `SAMPLE_DEFAULT`/`USER_ATTESTED` | Keep `enforce_market_hours=false` only for offline simulation when no verified feed exists |
| `BAR_GAP_BLOCKED` (`REJECT_INCOMPLETE`) | Missing bar interval or date outside calendar coverage | Ingest missing CSV bars / import 2027+ calendar overrides, then run `/process-pending` |
| `STALE_DATA` / `EOD_DISALLOWED` / `BAR_DELAYED` on fill | `1d` bar with `PAPER_ALLOW_EOD_FILLS=false`, delayed feed with `PAPER_ALLOW_DELAYED_EXECUTION=false`, or bar older than `PAPER_MAX_INTRADAY_BAR_AGE_MINUTES` | Use fresh intraday bars within allowed delay, or explicitly opt in (`PAPER_ALLOW_EOD_FILLS=true` / `PAPER_ALLOW_DELAYED_EXECUTION=true`) for offline replay |
| `permission denied for schema public` on `alembic` | Running `alembic upgrade head` under least-privilege `quant_app` | Temporarily set owner `DATABASE_URL` (`quant_user`) for migration, then restore `quant_app` and run `provision_app_role.py` |
| `OUT_OF_ORDER_CORPORATE_ACTION` | `effective_at` predates already-settled fills | Supply chronological `effective_at` after the latest fill on that instrument |
| `permission denied` / trigger error on `UPDATE`/`DELETE` | Attempted mutation of immutable ledger/audit table | Expected; ledger, session event, audit, reconciliation, and corporate action tables are append-only |

---

## 13. Known Operational Limitations

1. **No Automated Broker or Real-Time Data Feed:** Free adapters are local CSV (`local_csv`) and optional delayed daily Stooq EOD (`stooq_eod`). Delayed daily data is never valid for intraday live execution.
2. **OHLC-Only Bar Simulation Limits:** Candles lack tick sequence; partial fills estimate liquidity using `bar.volume * max_participation_rate`, and ambiguous `STOP_LIMIT` bars stay resting (`AMBIGUOUS_PATH`) rather than assuming favorable intrabar pullbacks.
3. **Unverified Holiday Schedules & Corporate Actions:** Bundled 2026 calendars ship as `SAMPLE_DEFAULT`, and manual calendar imports remain `USER_ATTESTED`. Corporate actions are manual (`UNVERIFIED_MANUAL`).
4. **Database Role Assumption:** PostgreSQL cluster superusers or table owners can still alter triggers (`ALTER TABLE ... DISABLE TRIGGER`); run runtime API services under non-owner `quant_app` provisioned by `scripts/provision_app_role.py` (using `grant_quant_runtime_privileges`, which sets `ALTER DEFAULT PRIVILEGES`, revokes `PUBLIC`/`TEMP` creation, and restricts immutable/evidence tables). Note that default privileges apply only to tables subsequently created by the exact migration owner role that ran `grant_quant_runtime_privileges`.
5. **Automated Local Paper Cycle Runner (`scripts/run_paper_cycle.py`):** Operators can run isolated CSV/Stooq ingestion, pending bar replay, and double-entry reconciliation locally (as `quant_app`, with `LIVE_TRADING_ENABLED=false`) either one-shot or continuously:
   - **Flags:** `--csv EXCHANGE:SYMBOL@TIMEFRAME=path.csv` (repeatable), `--stooq EXCHANGE:SYMBOL=stooq_symbol` (`1d` only, repeatable), `--no-process`, `--no-reconcile`, `--watch`, `--interval-seconds N` (min `5`), `--max-cycles N`.
   - **Exit codes:** `0` = clean cycle with `0` errors and `0` reconciliation discrepancies; `1` = operational error or reconciliation discrepancy found; `2` = invalid CLI arguments/config or `LIVE_TRADING_ENABLED=true`.
   ```powershell
   # One-shot CSV/Stooq ingest + pending bar processing + reconciliation:
   .\.venv\Scripts\python.exe scripts\run_paper_cycle.py --csv NSE:INFY@15m=.\data\infy_15m.csv

   # Supervised continuous polling loop (--watch, Ctrl+C or SIGTERM stops cleanly):
   .\.venv\Scripts\python.exe scripts\run_paper_cycle.py --stooq NSE:INFY=infy.ns --watch --interval-seconds 60 --max-cycles 10
   ```
   **Windows Task Scheduler (one-shot every 15 min):**
   ```powershell
   $act = New-ScheduledTaskAction -Execute "C:\path\to\personal-quant-trading-system\.venv\Scripts\python.exe" -Argument "scripts\run_paper_cycle.py" -WorkingDirectory "C:\path\to\personal-quant-trading-system"
   $trg = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 15)
   Register-ScheduledTask -TaskName "PQTS-Paper-Cycle" -Action $act -Trigger $trg
   ```
   **Linux / WSL2 `cron` (one-shot every 15 min):**
   ```cron
   */15 * * * * cd /path/to/personal-quant-trading-system && ./.venv/bin/python scripts/run_paper_cycle.py >> /tmp/pqts-paper-cycle.log 2>&1
   ```

---

## 14. Verification Tiers, Test DB Configuration & User Actions Still Required

Keep the four verification tiers strictly distinct:

1. **Automated GitHub Actions CI (`ubuntu-latest`, `ubuntu-24.04`, `windows-latest`):**
   - Verifies Ruff formatting/lint, Mypy, backend unit/E2E tests (with `REQUIRE_BASH_TESTS=1`), dedicated **Windows** runner backup/restore script checks (`REQUIRE_POWERSHELL_TESTS=1`), frontend ESLint/TSC/Vitest/Next.js build, PostgreSQL 16.8 integration + Alembic lifecycle + crash/recovery + native Bash backup/restore integration against an ephemeral CI container, and Docker Compose build/health/readiness.
   - CI passing proves code and ephemeral container behavior; it does **not** prove your local workstation database, `.env`, or external backup media are configured.
2. **Dedicated Test Database Configuration & Safety Guard:**
   - Integration tests (`tests/integration/test_postgres_connectivity.py`, `tests/integration/test_crash_recovery_integration.py`) **never** read or fall back to `DATABASE_URL`.
   - You **must** set an explicit `TEST_DATABASE_URL` whose PostgreSQL database name matches `^[A-Za-z0-9]+(?:_[A-Za-z0-9]+)*$` (max 63 chars), contains an exact **underscore-delimited** token from `{"test", "ci", "scratch", "drill"}` (for example `quant_test`, `quant_trading_ci`, `algo_scratch`, `restore_drill`), contains no forbidden names/tokens/substrings (`quant_trading`, `postgres`, `template0`, `template1`, `prod`, `production`, `live`, `staging`, `stage`, `primary`, `main`, `real`, `broker`), and outside CI never resolves to the same target as `DATABASE_URL`. Ambiguous names where markers appear only inside words (such as `backtest`, `latest`, `contest`, `financial`, `official`, `social`, `scratchpad`, `drilldown`, or `quanttest`) are rejected fail-closed.
   - When `CREATE DATABASE` permission exists, `isolated_test_database` creates an isolated temporary `<base>_iso_<hex>` database and guarantees `DROP DATABASE ... WITH (FORCE)` cleanup on both success and failure. When `CREATE DATABASE` fails explicitly with PostgreSQL SQLSTATE `42501` (`insufficient_privilege`), falling back to the pre-validated dedicated `TEST_DATABASE_URL` database (`created_ephemeral=False`) is permitted by default (`allow_dedicated_fallback=True`) and can be disabled via `allow_dedicated_fallback=False` or `REQUIRE_EPHEMERAL_TEST_DB=1` (enabled in CI alongside a separate `quant_trading_ci_test` DB); all other errors (such as SQLSTATE `42P04` duplicate database, syntax errors, or connection failures) fail closed, and fallback **never** targets `DATABASE_URL`. Request-scoped write endpoints commit and close `DbSession` via `Depends(get_db, scope="function")` before HTTP responses are returned.
   - **Exact Windows PowerShell Integration Test Commands (using a separate PostgreSQL test port/instance such as `5433`, distinct from `docker-compose.yml` port `5432`, and never targeting `quant_trading`):**
     ```powershell
     $env:TEST_DATABASE_URL = "postgresql+psycopg://quant_test:<test_pw>@127.0.0.1:5433/quant_test"
     .\.venv\Scripts\python.exe -m pytest -v -rs tests\integration
     Remove-Item Env:TEST_DATABASE_URL
     ```
   - **Non-Destructive Restore Drill Commands (PowerShell):**
     ```powershell
     .\scripts\backup_postgres.ps1 -ContainerName pqts-postgres
     .\scripts\restore_postgres.ps1 -BackupFile .\backups\quant_trading_<TIMESTAMP>.dump -TargetDatabase quant_trading_restore_verify -ContainerName pqts-postgres
     ```
3. **Crash / Restart Scope & Local Operational Drills:**
   - Both `test_crash_recovery_integration.py` and local workstation drills kill an active `uvicorn` OS process (`SIGKILL` / `TerminateProcess`) while PostgreSQL persists state; this proves **process-crash recovery against a durable PostgreSQL server**, NOT immunity from physical workstation power loss or OS disk-write-cache loss.
   - Local drills on earlier revisions verified `quant_app_role` (`NOSUPERUSER`), PowerShell & Git Bash `pg_dump`/`pg_restore`, SHA-256 verification, explicit `-ConfirmOverwrite` on a scratch database, and direct `ExecutionReconciliationService` verification on restored databases; any subsequent migration/ACL updates require re-running `provision_app_role.py` and PG CI checks.
4. **User Actions Still Required Before Active Local Use:**
   - Rotate or issue your interactive UI reviewer credential via `.\.venv\Scripts\python.exe scripts/hash_reviewer_token.py --reviewer operator` whenever approving promotions in `/governance` (so `.env` keeps only the salted PBKDF2-SHA256 hash).
   - Once physical external USB SSD storage is connected, copy the AES-256 `.dump.gpg` and `.sha256` archive onto the external USB SSD (offsite physical copy cannot be automated without attached external hardware).

---

## Phase 5.5.1 Reviewer Authentication Setup & Recovery

Promotion approval, rejection, snapshot revision, deployment activation, pause, resume, and archive operations **fail closed** (`HTTP 403`) unless server-side reviewer authentication is explicitly configured via environment variables (never committed to Git).

1. **First-Time Single-User Local Setup (Salted Hash Recommended — Windows PowerShell):**
   Generate a random local token and salted `pbkdf2_sha256` verifier hash (keeps the raw secret out of `.env`):
   ```powershell
   .\.venv\Scripts\python.exe scripts/hash_reviewer_token.py --reviewer your_local_username
   ```
   Copy **only** the printed `PROMOTION_REVIEWER_TOKEN_HASHES={...}` and `PROMOTION_REVIEWER_ROLES={...}` lines into `.env`, and keep the printed raw token for entering into the Governance UI (`X-Reviewer-Token`). Roles are bound strictly server-side (`PORTFOLIO_MANAGER`, `RISK_REVIEWER`, `RESEARCH_OWNER`); client requests cannot elevate roles, and disabled reviewers (`PROMOTION_DISABLED_REVIEWERS`) or reviewers missing role bindings fail closed.

   *(Alternative plaintext mode for local scripts/tests: set `PROMOTION_AUTHORIZED_REVIEWERS=["your_local_username"]`, `PROMOTION_REVIEWER_TOKEN=<>=12-char-secret>`, and `PROMOTION_REVIEWER_ROLES={"your_local_username":["PORTFOLIO_MANAGER"]}`, or per-reviewer `PROMOTION_REVIEWER_TOKENS`, never containing `change_me`.)*
2. **Usage in UI / API:**
   Paste the token into the **Reviewer Token (`X-Reviewer-Token`)** input on `/governance`. The frontend keeps this token strictly in React component memory (`useState`) and never stores it in `localStorage`, `sessionStorage`, logs, or URL parameters. The backend binds `approved_by` / `reviewer_id` / `actor` strictly from the authenticated server credential.
3. **Token Recovery / Rotation:**
   If lost, run `scripts/hash_reviewer_token.py` again, update `PROMOTION_REVIEWER_TOKEN_HASHES` in `.env`, and restart the local FastAPI backend (`PROMOTION_REVIEWER_TOKEN_HASHES` / `PROMOTION_REVIEWER_TOKEN` updates take effect immediately on restart; prior immutable audit records preserve historical reviewer identities).
4. **Honest Security Limitation:**
   Even with `PROMOTION_REVIEWER_TOKEN_HASHES` protecting `.env` at rest, this zero-cost local design uses static shared bearer credentials over `localhost` (`X-Reviewer-Token`) rather than external IdP/OIDC SSO, MFA, or OS hardware-key signatures. Protect local `.env` permissions and terminate TLS before any non-loopback deployment.
