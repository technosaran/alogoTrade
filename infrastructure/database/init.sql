-- Phase 0 PostgreSQL initialization script.
-- Schema tables are intentionally deferred to Phase 1+ Alembic migrations.
-- Dynamically apply UTC timezone to whatever database name POSTGRES_DB selects.
SET TIME ZONE 'UTC';

DO $$
BEGIN
    EXECUTE format(
        'ALTER DATABASE %I SET timezone TO %L',
        current_database(),
        'UTC'
    );
END
$$;
