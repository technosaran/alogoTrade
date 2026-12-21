"""Integration tests for PostgreSQL connectivity and Alembic configuration."""

import os

from alembic import command
from alembic.config import Config
import pytest
from sqlalchemy import text

from backend.core.config import Settings
from backend.storage.database import DatabaseManager, check_database_connection


def test_alembic_offline_sql_generation() -> None:
    """Alembic offline mode runs cleanly without requiring an active DB server."""
    alembic_cfg = Config("alembic.ini")
    alembic_cfg.set_main_option(
        "sqlalchemy.url",
        "postgresql+psycopg://quant_user:placeholder@127.0.0.1:5432/quant_trading",
    )
    command.heads(alembic_cfg)


def test_live_postgresql_connectivity() -> None:
    """Verify live PostgreSQL connection when TEST_DATABASE_URL or DATABASE_URL is configured."""
    db_url = os.getenv("TEST_DATABASE_URL") or os.getenv("DATABASE_URL")
    if not db_url:
        pytest.skip("PostgreSQL integration check skipped: DATABASE_URL/TEST_DATABASE_URL not set.")

    settings = Settings(_env_file=None, DATABASE_URL=db_url)
    assert check_database_connection(settings) is True, (
        "Configured PostgreSQL instance is unreachable."
    )

    manager = DatabaseManager(settings)
    try:
        with manager.get_engine().connect() as connection:
            tz = connection.execute(text("SHOW TIMEZONE")).scalar_one()
        assert str(tz).upper() == "UTC"
    finally:
        manager.dispose()
