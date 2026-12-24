"""Fail-closed database safety guards and temporary test database isolation."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
import os
import re
from urllib.parse import urlparse, urlunparse
import uuid

from sqlalchemy import create_engine, text
from sqlalchemy.exc import ProgrammingError

_SAFE_DB_NAME_RE = re.compile(r"^[A-Za-z0-9_]+$")
_ALLOWED_TEST_TOKENS: tuple[str, ...] = ("test", "ci", "scratch", "drill")
_FORBIDDEN_DB_NAMES: frozenset[str] = frozenset(
    {"quant_trading", "postgres", "template0", "template1", "prod", "production", "main", "live"}
)


class UnsafeTestDatabaseError(RuntimeError):
    """Raised when destructive integration tests target a non-test or unverified database."""


@dataclass(frozen=True, slots=True)
class IsolatedTestDatabase:
    """Resolved dedicated test database target."""

    url: str
    database_name: str
    created_ephemeral: bool


def _normalized_target(db_url: str) -> tuple[str, int, str]:
    parsed = urlparse(db_url.strip())
    host = (parsed.hostname or "127.0.0.1").lower()
    if host == "localhost":
        host = "127.0.0.1"
    port = parsed.port or 5432
    db_name = parsed.path.lstrip("/")
    return host, port, db_name


def _replace_database_name(db_url: str, new_db_name: str) -> str:
    parsed = urlparse(db_url.strip())
    return urlunparse(parsed._replace(path=f"/{new_db_name}"))


def validate_test_database_target(
    test_db_url: str | None,
    *,
    app_db_url: str | None = None,
    ci_mode: bool | None = None,
) -> str:
    """Strictly verify that a URL points to a dedicated non-production test database."""
    if test_db_url is None or not test_db_url.strip():
        raise UnsafeTestDatabaseError(
            "TEST_DATABASE_URL is not configured; refusing destructive database tests."
        )
    cleaned = test_db_url.strip()
    parsed = urlparse(cleaned)
    if not parsed.scheme.startswith("postgresql"):
        raise UnsafeTestDatabaseError(
            f"TEST_DATABASE_URL must use a PostgreSQL scheme (got '{parsed.scheme}')."
        )

    db_name = parsed.path.lstrip("/")
    if not db_name or not _SAFE_DB_NAME_RE.fullmatch(db_name):
        raise UnsafeTestDatabaseError(
            f"Invalid test database name '{db_name}'; expected ^[A-Za-z0-9_]+$."
        )

    lowered = db_name.lower()
    if lowered in _FORBIDDEN_DB_NAMES or "prod" in lowered or "live" in lowered:
        raise UnsafeTestDatabaseError(
            f"Refusing destructive integration tests against protected database '{db_name}'."
        )

    if not any(tok in lowered for tok in _ALLOWED_TEST_TOKENS):
        raise UnsafeTestDatabaseError(
            f"Database name '{db_name}' must clearly identify a test database "
            f"(containing one of {_ALLOWED_TEST_TOKENS}); refusing destructive tests."
        )

    in_ci = ci_mode if ci_mode is not None else os.getenv("CI", "").lower() == "true"
    if app_db_url and app_db_url.strip() and not in_ci:
        app_target = _normalized_target(app_db_url)
        test_target = _normalized_target(cleaned)
        if app_target == test_target:
            raise UnsafeTestDatabaseError(
                "TEST_DATABASE_URL resolves to the same target as DATABASE_URL; "
                "refusing destructive integration tests outside CI."
            )

    return cleaned


def resolve_safe_test_database_url() -> str | None:
    """Return validated TEST_DATABASE_URL only (never falling back to DATABASE_URL)."""
    raw_test_url = os.getenv("TEST_DATABASE_URL")
    if not raw_test_url or not raw_test_url.strip():
        return None
    return validate_test_database_target(
        raw_test_url,
        app_db_url=os.getenv("DATABASE_URL"),
    )


@contextmanager
def isolated_test_database(base_test_url: str) -> Iterator[IsolatedTestDatabase]:
    """Create and clean up an isolated temporary test database when CREATE DATABASE is permitted."""
    validated_url = validate_test_database_target(
        base_test_url,
        app_db_url=os.getenv("DATABASE_URL"),
    )
    _, _, base_db = _normalized_target(validated_url)
    ephemeral_db = f"{base_db}_iso_{uuid.uuid4().hex[:8]}"
    admin_engine = create_engine(validated_url, isolation_level="AUTOCOMMIT", pool_pre_ping=True)
    created = False
    try:
        try:
            with admin_engine.connect() as conn:
                conn.execute(text(f'CREATE DATABASE "{ephemeral_db}"'))
                conn.execute(text(f"ALTER DATABASE \"{ephemeral_db}\" SET timezone TO 'UTC'"))
            created = True
        except ProgrammingError:
            created = False

        if created:
            iso_url = _replace_database_name(validated_url, ephemeral_db)
            yield IsolatedTestDatabase(
                url=iso_url, database_name=ephemeral_db, created_ephemeral=True
            )
        else:
            yield IsolatedTestDatabase(
                url=validated_url, database_name=base_db, created_ephemeral=False
            )
    finally:
        if created:
            try:
                with admin_engine.connect() as conn:
                    conn.execute(text(f'DROP DATABASE IF EXISTS "{ephemeral_db}" WITH (FORCE)'))
            finally:
                admin_engine.dispose()
        else:
            admin_engine.dispose()
