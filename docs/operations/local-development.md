# Local Development & Operations Guide

## Prerequisites

- **Python:** 3.12+ (3.13 recommended; native Windows install: `winget install Python.Python.3.13`)
- **Node.js & npm:** Node.js 24+ and npm 11+
- **Git:** Git 2.40+
- **PostgreSQL 16.8 (recommended) or Docker Desktop:**
  - Native PostgreSQL 16 (Windows): `winget install PostgreSQL.PostgreSQL.16` (match server/client major version `16.x`; PostgreSQL 17+ `pg_dump` emits `SET transaction_timeout = 0;` which PostgreSQL 16 servers reject on restore unless using `-ContainerName pqts-postgres`)
  - Or Docker Desktop (Windows): `winget install Docker.DockerDesktop`

## 1. Environment Setup

```powershell
Copy-Item .env.example .env
# Edit .env and set POSTGRES_PASSWORD and DATABASE_URL for your local PostgreSQL instance.
```

## 2. Backend Setup

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
```

Run the backend API server:

```powershell
.\.venv\Scripts\python.exe -m uvicorn backend.api.main:app --reload --host 127.0.0.1 --port 8000
```

Verify database connectivity and Alembic offline migration config:

```powershell
.\.venv\Scripts\python.exe scripts\check_db.py
.\.venv\Scripts\python.exe -m alembic upgrade head
.\.venv\Scripts\python.exe -m alembic upgrade head --sql
```

For full day-to-day setup, least-privilege PostgreSQL roles, CSV import, crash recovery, and disaster recovery procedures, see the [Operational Runbook](operational-runbook.md). For local PostgreSQL backups and non-destructive restores, see [Backup and Recovery](backup-and-recovery.md).

## 3. Frontend Setup

```powershell
cd apps\web
npm install
npm run dev
```

Open `http://127.0.0.1:3000`.

## 4. Docker Compose (When Docker Engine Is Available)

```powershell
docker compose --env-file .env up -d --build --wait
docker compose --env-file .env ps
```

## 5. Quality Checks

```powershell
# Backend tests, formatting, lint, and type checks
.\.venv\Scripts\python.exe -m pytest
.\.venv\Scripts\python.exe -m ruff format --check backend tests scripts
.\.venv\Scripts\python.exe -m ruff check backend tests scripts
.\.venv\Scripts\python.exe -m mypy backend tests scripts

# Frontend tests, lint, typecheck, and production build
cd apps\web
npm test
npm run lint
npm run typecheck
npm run build
```
