"""PostgreSQL connection management and SQLAlchemy session lifecycle."""

from collections.abc import Generator
from dataclasses import dataclass
import logging

from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from backend.core.config import Settings, get_settings

logger = logging.getLogger(__name__)


class DatabaseManager:
    """Manages the SQLAlchemy Engine and Session factory lifecycle."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._engine: Engine | None = None
        self._session_factory: sessionmaker[Session] | None = None

    @property
    def is_configured(self) -> bool:
        """Return True if a database URL is present in settings."""
        return self._settings.DATABASE_URL is not None

    def get_engine(self) -> Engine:
        """Lazily initialize and return the SQLAlchemy Engine with UTC session defaults."""
        if self._engine is None:
            if self._settings.DATABASE_URL is None:
                raise RuntimeError("DATABASE_URL is not configured.")
            self._engine = create_engine(
                self._settings.DATABASE_URL.get_secret_value(),
                pool_size=self._settings.DB_POOL_SIZE,
                max_overflow=self._settings.DB_MAX_OVERFLOW,
                pool_timeout=self._settings.DB_POOL_TIMEOUT_SECONDS,
                pool_pre_ping=True,
                echo=self._settings.DB_ECHO,
                hide_parameters=not self._settings.DB_ECHO,
                connect_args={"options": "-c timezone=utc"},
            )
        return self._engine

    def get_session_factory(self) -> sessionmaker[Session]:
        """Return or initialize the SQLAlchemy sessionmaker."""
        if self._session_factory is None:
            self._session_factory = sessionmaker(
                bind=self.get_engine(),
                autocommit=False,
                autoflush=False,
                expire_on_commit=False,
            )
        return self._session_factory

    def check_connectivity(self) -> bool:
        """Execute a lightweight SELECT 1 probe against PostgreSQL."""
        if not self.is_configured:
            return False
        try:
            engine = self.get_engine()
            with engine.connect() as connection:
                connection.execute(text("SELECT 1"))
            return True
        except SQLAlchemyError as exc:
            logger.warning(
                "PostgreSQL connectivity check failed",
                extra={"error_type": type(exc).__name__},
            )
            return False

    def dispose(self) -> None:
        """Close pooled database connections on application shutdown."""
        if self._engine is not None:
            self._engine.dispose()
            self._engine = None
            self._session_factory = None


def check_database_connection(settings: Settings | None = None) -> bool:
    """One-shot connectivity check helper for CLI scripts and readiness probes."""
    resolved_settings = settings or get_settings()
    manager = DatabaseManager(resolved_settings)
    try:
        return manager.check_connectivity()
    finally:
        manager.dispose()


@dataclass(frozen=True, slots=True)
class DatabasePrivilegeStatus:
    """Least-privilege posture report for the configured PostgreSQL runtime role."""

    current_user: str
    is_superuser: bool
    owns_governance_tables: bool
    governance_table_exists: bool
    least_privilege_compliant: bool


def check_database_privileges(settings: Settings | None = None) -> DatabasePrivilegeStatus | None:
    """Inspect whether DATABASE_URL runs as a non-superuser, non-table-owner role."""
    resolved_settings = settings or get_settings()
    manager = DatabaseManager(resolved_settings)
    try:
        engine = manager.get_engine()
        if engine.dialect.name != "postgresql":
            return None
        with engine.connect() as connection:
            row = connection.execute(
                text(
                    "SELECT current_user AS usr, "
                    "r.rolsuper AS is_super, "
                    "EXISTS ("
                    "    SELECT 1 FROM pg_class c "
                    "    JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "    WHERE n.nspname = 'public' "
                    "      AND c.relname IN ("
                    "        'strategy_promotions', 'strategy_versions', "
                    "        'validation_runs', 'paper_deployment_snapshots', "
                    "        'promotion_audit_events', 'audit_events'"
                    "      )"
                    ") AS gov_exists, "
                    "EXISTS ("
                    "    SELECT 1 FROM pg_class c "
                    "    JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "    WHERE n.nspname = 'public' "
                    "      AND c.relname IN ("
                    "        'strategy_promotions', 'strategy_versions', "
                    "        'validation_runs', 'paper_deployment_snapshots', "
                    "        'promotion_audit_events', 'audit_events'"
                    "      ) "
                    "      AND pg_get_userbyid(c.relowner) = current_user"
                    ") AS owns_gov "
                    "FROM pg_roles r WHERE r.rolname = current_user"
                )
            ).one()
        usr = str(row[0])
        is_super = bool(row[1])
        gov_exists = bool(row[2])
        owns_gov = bool(row[3])
        return DatabasePrivilegeStatus(
            current_user=usr,
            is_superuser=is_super,
            owns_governance_tables=owns_gov,
            governance_table_exists=gov_exists,
            least_privilege_compliant=bool((not is_super) and (not owns_gov)),
        )
    finally:
        manager.dispose()


def get_db_session(manager: DatabaseManager) -> Generator[Session, None, None]:
    """Yield a scoped SQLAlchemy session and guarantee cleanup."""
    session = manager.get_session_factory()()
    try:
        yield session
    finally:
        session.close()
