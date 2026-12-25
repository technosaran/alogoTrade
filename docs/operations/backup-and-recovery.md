# Backup and Recovery Runbook

## 1. Design Principles
- **Local-First & Zero-Cost:** Backups use PostgreSQL's native `pg_dump` (`--format=custom`) and `pg_restore` utilities with SHA-256 integrity checksums.
- **Never Tracked in Git:** `backups/`, `*.dump`, and `*.sha256` are excluded via `.gitignore`.
- **Non-Destructive by Default:** Restore scripts refuse to overwrite an existing/active database unless both `--confirm-overwrite` (`-ConfirmOverwrite`) and interactive exact database-name confirmation are provided.

## 2. Automated Local Backup

### Windows (PowerShell)
```powershell
# Native PostgreSQL backup (default retention: 14 days, minimum 5 recent backups kept)
.\scripts\backup_postgres.ps1

# Docker Compose PostgreSQL container backup
.\scripts\backup_postgres.ps1 -ContainerName pqts-postgres
```

### Linux / macOS / WSL
```bash
./scripts/backup_postgres.sh
# Or against Docker container:
CONTAINER_NAME=pqts-postgres ./scripts/backup_postgres.sh
```

Each run:
1. Dumps `POSTGRES_DB` in PostgreSQL custom compressed format (`backups/<db>_<UTC_TIMESTAMP>.dump`) **preserving ownership, table/column/sequence/function ACLs, and `ALTER DEFAULT PRIVILEGES`** while keeping cluster-global password hashes out of backups (`pg_dumpall --globals-only` is never embedded).
2. Verifies archive integrity with `pg_restore --list`.
3. Writes BOM-free `<dump>.sha256` with the SHA-256 hash.
4. Prunes backups older than `RetentionDays` (`14`) only after preserving at least `MinKeep` (`5`) recent dumps.

> **Scheduling:**
> - **Windows Task Scheduler (daily at 23:00):** `schtasks /Create /TN "PQTS-Daily-Backup" /SC DAILY /ST 23:00 /TR "powershell.exe -NoProfile -ExecutionPolicy Bypass -Command \"Set-Location 'C:\path\to\personal-quant-trading-system'; .\scripts\backup_postgres.ps1 -ContainerName pqts-postgres\""`
> - **Linux / WSL `cron` (daily at 23:00):** `0 23 * * * cd /path/to/personal-quant-trading-system && CONTAINER_NAME=pqts-postgres ./scripts/backup_postgres.sh >> /tmp/pqts-backup.log 2>&1`

## 3. Safe Restore Verification (Recommended Before Active Overwrite)
Restore scripts automatically load `.env` when present, validate checksums and `pg_restore --list`, pre-provision referenced least-privilege roles (`quant_app_role` `NOLOGIN`, plus non-superuser `LOGIN` roles such as `quant_app` when `APP_DB_PASSWORD` is supplied on a fresh cluster without altering existing password hashes), apply `ALTER DATABASE ... SET timezone TO 'UTC'` + `REVOKE TEMP ON DATABASE ... FROM PUBLIC, quant_app_role, <app_role>`, restore with `--clean --if-exists --exit-on-error` (preserving ownership/ACLs/sequences/default ACLs), and verify post-restore UTC timezone, `alembic_version`, and `PUBLIC`/`governance_internal` restrictions. Always test restoration into a **separate scratch database** first so the active database stays untouched:

```powershell
# Optional if restoring onto a fresh cluster where quant_app does not exist yet:
$env:APP_DB_PASSWORD = "<strong_min_12char_app_password>"
.\scripts\restore_postgres.ps1 -BackupFile .\backups\quant_trading_20261221T160000Z.dump -TargetDatabase quant_trading_restore_verify -ContainerName pqts-postgres
```

```bash
./scripts/restore_postgres.sh --backup-file ./backups/quant_trading_20261221T160000Z.dump --target-db quant_trading_restore_verify --container pqts-postgres
```

### Fresh Server Role Provisioning & Recovery Verification
On a brand-new PostgreSQL host before restoring an external encrypted dump:
1. Pre-create `quant_app_role` and `quant_app` without leaking plaintext passwords into dumps or Git:
   ```powershell
   $env:APP_DB_PASSWORD = "<strong_min_12char_app_password>"
   .\.venv\Scripts\python.exe scripts\provision_app_role.py --app-user quant_app --roles-only
   ```
2. Decrypt and verify checksums, then run `restore_postgres.ps1` / `.sh`.
3. Verify table counts, ACLs, default privileges, and least-privilege compliance:
   ```powershell
   .\.venv\Scripts\python.exe scripts\check_db.py --require-least-privilege
   ```

## 4. Restoring Over an Active Database (Explicit Confirmation Required)
If you intentionally need to overwrite an existing database:
```powershell
.\scripts\restore_postgres.ps1 -BackupFile .\backups\quant_trading_20261221T160000Z.dump -TargetDatabase quant_trading -ConfirmOverwrite
```
You will be prompted to type the exact database name (`quant_trading`) before any destructive operation runs.

## 5. External / Offsite Backup Recommendations (Zero-Cost)
Local disk backups do not protect against hardware failure or disk corruption. For Phase 1+ production data:
1. **Encrypt before copying offsite** using free open-source tools such as `age` or `gpg` (never store unencrypted database dumps on shared/cloud drives):
   ```bash
   age -p -o quant_trading_20261221T160000Z.dump.age backups/quant_trading_20261221T160000Z.dump
   ```
2. **3-2-1 Rule (Zero-Cost):** Keep 1 copy on the primary local workstation, 1 copy on an external encrypted USB/SSD drive, and 1 encrypted copy on a separate personal machine or free-tier personal encrypted archive.
3. **Monthly Restore Drill:** Restore the latest offsite backup into a temporary database (`quant_trading_restore_verify`) and run `alembic current` plus row-count sanity checks.
