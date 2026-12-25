-- Phase 0+ PostgreSQL initialization script.
-- Schema tables are intentionally deferred to Phase 1+ Alembic migrations.
-- Dynamically apply UTC timezone to whatever database name POSTGRES_DB selects,
-- and pre-create the non-superuser, non-owner runtime role group if absent.
SET TIME ZONE 'UTC';

DO $$
BEGIN
    EXECUTE format(
        'ALTER DATABASE %I SET timezone TO %L',
        current_database(),
        'UTC'
    );
    EXECUTE format(
        'REVOKE TEMP ON DATABASE %I FROM PUBLIC',
        current_database()
    );

    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'quant_app_role') THEN
        CREATE ROLE quant_app_role
            NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS;
    END IF;
    EXECUTE format(
        'REVOKE TEMP ON DATABASE %I FROM quant_app_role',
        current_database()
    );
END
$$;
