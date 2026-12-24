"""FastAPI dependencies and typed Annotated aliases for clean route signatures."""

from collections.abc import Generator
from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy.orm import Session, sessionmaker

from backend.core.config import Settings
from backend.core.exceptions import DependencyUnavailableError
from backend.storage.database import DatabaseManager


def get_app_settings(request: Request) -> Settings:
    """Return runtime Settings attached to FastAPI app state."""
    settings: Settings = request.app.state.settings
    return settings


def get_request_id(request: Request) -> str:
    """Return validated X-Request-ID bound to current request state."""
    return str(getattr(request.state, "request_id", "unknown"))


def get_db_session_factory(request: Request) -> sessionmaker[Session]:
    """Return the configured sessionmaker for independent job transactions."""
    db_manager: DatabaseManager = request.app.state.db_manager
    if not db_manager.is_configured:
        raise DependencyUnavailableError("DATABASE_URL is not configured.")
    return db_manager.get_session_factory()


def get_db(request: Request) -> Generator[Session, None, None]:
    """Provide a transactional SQLAlchemy session with commit/rollback guarantees."""
    db_manager: DatabaseManager = request.app.state.db_manager
    if not db_manager.is_configured:
        raise DependencyUnavailableError("DATABASE_URL is not configured.")

    session = db_manager.get_session_factory()()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


DbSession = Annotated[Session, Depends(get_db, scope="function")]
DbSessionFactory = Annotated[sessionmaker[Session], Depends(get_db_session_factory)]
AppSettings = Annotated[Settings, Depends(get_app_settings)]
RequestId = Annotated[str, Depends(get_request_id)]
