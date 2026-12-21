-- Phase 0 PostgreSQL initialization script.
-- Schema tables are intentionally deferred to Phase 1+ Alembic migrations.
-- Ensure UTC timezone defaults for deterministic financial timestamp handling.
ALTER DATABASE CURRENT SET timezone TO 'UTC';
