"""Unit tests for architectural boundaries and SQLAlchemy storage lifecycle."""

from unittest.mock import MagicMock

from alembic.config import Config
from alembic.script import ScriptDirectory
import pytest
from sqlalchemy.exc import OperationalError

from backend import (
    backtesting,
    execution,
    market_data,
    monitoring,
    notifications,
    portfolio,
    risk,
    strategies,
)
from backend.core.config import Settings
from backend.core.interfaces import (
    BacktestEngine,
    ExecutionAdapter,
    MarketDataProvider,
    NotificationChannel,
    PortfolioLedger,
    RiskValidator,
    Strategy,
)
from backend.storage.base import POSTGRES_NAMING_CONVENTION, Base
from backend.storage.database import DatabaseManager, get_db_session


def test_boundary_packages_export_expected_interfaces() -> None:
    """Domain boundary modules expose dependency-inversion Protocol interfaces."""
    assert market_data.MarketDataProvider is MarketDataProvider
    assert strategies.Strategy is Strategy
    assert backtesting.BacktestEngine is BacktestEngine
    assert risk.RiskValidator is RiskValidator
    assert portfolio.PortfolioLedger is PortfolioLedger
    assert execution.ExecutionAdapter is ExecutionAdapter
    assert notifications.NotificationChannel is NotificationChannel
    assert hasattr(monitoring, "configure_logging")


def test_database_manager_unconfigured_behavior() -> None:
    """DatabaseManager refuses engine creation and returns False on probe if unconfigured."""
    manager = DatabaseManager(Settings(_env_file=None, DATABASE_URL=None))
    assert manager.is_configured is False
    assert manager.check_connectivity() is False
    with pytest.raises(RuntimeError, match="DATABASE_URL is not configured"):
        manager.get_engine()


def test_database_manager_handles_sqlalchemy_connection_errors() -> None:
    """Connectivity check returns False when SQLAlchemy raises an OperationalError."""
    manager = DatabaseManager(
        Settings(
            _env_file=None,
            DATABASE_URL="postgresql+psycopg://quant_user:pass@127.0.0.1:5432/quant_trading",
        )
    )
    failing_engine = MagicMock()
    failing_engine.connect.side_effect = OperationalError("SELECT 1", {}, Exception("refused"))
    manager._engine = failing_engine

    assert manager.check_connectivity() is False
    manager.dispose()
    failing_engine.dispose.assert_called_once()


def test_get_db_session_closes_session_on_exit() -> None:
    """get_db_session guarantees session closure after generator exits."""
    manager = DatabaseManager(Settings(_env_file=None))
    mock_session = MagicMock()
    manager._session_factory = MagicMock(return_value=mock_session)

    gen = get_db_session(manager)
    yielded = next(gen)
    assert yielded is mock_session

    with pytest.raises(StopIteration):
        next(gen)
    mock_session.close.assert_called_once()


def test_sqlalchemy_base_uses_postgresql_naming_conventions() -> None:
    """Shared Base metadata enforces deterministic PostgreSQL constraint names."""
    assert Base.metadata.naming_convention == POSTGRES_NAMING_CONVENTION


def test_alembic_script_directory_loads_cleanly() -> None:
    """Alembic configuration resolves the migration script directory."""
    alembic_cfg = Config("alembic.ini")
    script_dir = ScriptDirectory.from_config(alembic_cfg)
    assert script_dir.dir.endswith("migrations")
