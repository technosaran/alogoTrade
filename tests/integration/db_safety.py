"""Fail-closed database safety guards and temporary test database isolation.

Naming & Isolation Policy
-------------------------
1. Explicit Configuration Only:
   Destructive integration tests read ``TEST_DATABASE_URL`` exclusively and NEVER fall back to
   ``DATABASE_URL`` when ``TEST_DATABASE_URL`` is unset or blank.
2. Strict Delimited Test Naming Rules:
   The target PostgreSQL database name must:
   - Match ``^[A-Za-z0-9]+(?:_[A-Za-z0-9]+)*$`` and be at most 63 characters.
   - Contain NO forbidden database names, tokens (``prod``, ``production``, ``live``, ``staging``,
     ``stage``, ``primary``, ``main``, ``real``, ``broker``), or substrings (``prod``, ``live``).
   - Contain at least one standalone underscore-delimited lowercase token from
     ``{"test", "ci", "scratch", "drill"}`` (e.g. ``quant_test``, ``quant_trading_ci``,
     ``algo_scratch``, ``restore_drill``). Ambiguous words where a marker only appears as a
     substring (such as ``backtest``, ``latest``, ``contest``, ``financial``, ``official``,
     ``social``, ``scratchpad``, ``drilldown``, or ``quanttest``) are rejected.
3. Application Database Separation:
   Outside CI (``CI != "true"``), ``TEST_DATABASE_URL`` must not resolve to the same host, port,
   and database name as ``DATABASE_URL``.
4. Ephemeral Database & Permission-Denied Fallback Policy:
   ``isolated_test_database`` attempts to create an ephemeral ``<base>_iso_<hex>`` database and
   guarantees ``DROP DATABASE ... WITH (FORCE)`` cleanup on both success and failure (including
   failures during ``ALTER DATABASE`` setup). If PostgreSQL denies ``CREATE DATABASE`` explicitly
   with SQLSTATE ``42501`` (insufficient privilege), fallback to the pre-validated dedicated
   ``TEST_DATABASE_URL`` database is permitted when fallback is enabled
   (``allow_dedicated_fallback=True``, or default while ``REQUIRE_EPHEMERAL_TEST_DB != "1"``)
   and rejected otherwise. All other errors (e.g. SQLSTATE ``42P04`` duplicate database, syntax
   errors, connection errors, unexpected SQL errors) fail closed without fallback, and it
   NEVER silently targets ``DATABASE_URL``.
"""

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

_INSUFFICIENT_PRIVILEGE_SQLSTATE = "42501"
_SAFE_DB_NAME_RE = re.compile(r"^[A-Za-z0-9]+(?:_[A-Za-z0-9]+)*$")
_MAX_PG_IDENT_LEN = 63
_ALLOWED_TEST_TOKENS: frozenset[str] = frozenset({"test", "ci", "scratch", "drill"})
_FORBIDDEN_DB_NAMES: frozenset[str] = frozenset(
    {
        "quant_trading",
        "postgres",
        "template0",
        "template1",
        "prod",
        "production",
        "main",
        "live",
        "primary",
        "defaultdb",
    }
)
_FORBIDDEN_TOKENS: frozenset[str] = frozenset(
    {
        "prod",
        "production",
        "live",
        "staging",
        "stage",
        "primary",
        "main",
        "real",
        "broker",
    }
)
_FORBIDDEN_SUBSTRINGS: tuple[str, ...] = ("prod", "live")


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
    if host in {"localhost", "::1"}:
        host = "127.0.0.1"
    port = parsed.port or 5432
    db_name = parsed.path.lstrip("/").lower()
    return host, port, db_name


def _replace_database_name(db_url: str, new_db_name: str) -> str:
    parsed = urlparse(db_url.strip())
    return urlunparse(parsed._replace(path=f"/{new_db_name}"))


def _build_ephemeral_db_name(base_db: str) -> str:
    suffix = f"_iso_{uuid.uuid4().hex[:8]}"
    max_prefix = _MAX_PG_IDENT_LEN - len(suffix)
    if len(base_db) <= max_prefix:
        return f"{base_db}{suffix}"
    tokens = [tok for tok in base_db.lower().split("_") if tok in _ALLOWED_TEST_TOKENS]
    marker = tokens[0] if tokens else "test"
    marker_suffix = f"_{marker}{suffix}"
    prefix_cap = _MAX_PG_IDENT_LEN - len(marker_suffix)
    trimmed = base_db[:prefix_cap].rstrip("_")
    return f"{trimmed or marker}{suffix}" if trimmed == marker else f"{trimmed}{marker_suffix}"


def _extract_pg_sqlstate(exc: ProgrammingError) -> str | None:
    """Extract the 5-character PostgreSQL SQLSTATE from an underlying DBAPI error."""
    orig = getattr(exc, "orig", None)
    if orig is None:
        return None
    diag = getattr(orig, "diag", None)
    sqlstate = (
        getattr(orig, "sqlstate", None)
        or getattr(orig, "pgcode", None)
        or (getattr(diag, "sqlstate", None) if diag is not None else None)
    )
    return str(sqlstate) if isinstance(sqlstate, str) and sqlstate else None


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
    if not db_name or len(db_name) > _MAX_PG_IDENT_LEN or not _SAFE_DB_NAME_RE.fullmatch(db_name):
        raise UnsafeTestDatabaseError(
            f"Invalid test database name '{db_name}'; expected ^[A-Za-z0-9]+(?:_[A-Za-z0-9]+)*$ "
            f"up to {_MAX_PG_IDENT_LEN} characters."
        )

    lowered = db_name.lower()
    tokens = lowered.split("_")
    token_set = set(tokens)

    if (
        lowered in _FORBIDDEN_DB_NAMES
        or bool(token_set & _FORBIDDEN_TOKENS)
        or any(sub in lowered for sub in _FORBIDDEN_SUBSTRINGS)
    ):
        raise UnsafeTestDatabaseError(
            f"Refusing destructive integration tests against protected database '{db_name}'."
        )

    if not any(tok in _ALLOWED_TEST_TOKENS for tok in tokens):
        raise UnsafeTestDatabaseError(
            f"Database name '{db_name}' must contain an exact underscore-delimited test token "
            f"from {sorted(_ALLOWED_TEST_TOKENS)}; ambiguous or untagged names are rejected."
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
def isolated_test_database(
    base_test_url: str,
    *,
    allow_dedicated_fallback: bool | None = None,
) -> Iterator[IsolatedTestDatabase]:
    """Create and clean up an isolated temporary test database when CREATE DATABASE is permitted.

    When ``CREATE DATABASE`` fails explicitly with PostgreSQL SQLSTATE ``42501``
    (``insufficient_privilege`` — e.g., a least-privilege role bound to a pre-created dedicated
    test database), fallback to the already-validated ``TEST_DATABASE_URL`` target is permitted
    only when fallback is enabled (``allow_dedicated_fallback=True``, or
    ``allow_dedicated_fallback is None`` while ``REQUIRE_EPHEMERAL_TEST_DB != "1"``).
    Non-``42501`` errors (such as ``42P04`` duplicate database, syntax errors, or connection
    failures) always fail closed without fallback, and this helper never falls back to
    ``DATABASE_URL``.
    """
    validated_url = validate_test_database_target(
        base_test_url,
        app_db_url=os.getenv("DATABASE_URL"),
    )
    fallback_allowed = (
        os.getenv("REQUIRE_EPHEMERAL_TEST_DB", "").strip() != "1"
        if allow_dedicated_fallback is None
        else allow_dedicated_fallback
    )
    _, _, base_db = _normalized_target(validated_url)
    ephemeral_db = _build_ephemeral_db_name(base_db)
    admin_engine = create_engine(validated_url, isolation_level="AUTOCOMMIT", pool_pre_ping=True)
    created = False
    try:
        try:
            with admin_engine.connect() as conn:
                conn.execute(text(f'CREATE DATABASE "{ephemeral_db}"'))
                created = True
                conn.execute(text(f"ALTER DATABASE \"{ephemeral_db}\" SET timezone TO 'UTC'"))
        except ProgrammingError as exc:
            if created:
                raise
            sqlstate = _extract_pg_sqlstate(exc)
            if sqlstate != _INSUFFICIENT_PRIVILEGE_SQLSTATE:
                raise
            if not fallback_allowed:
                raise UnsafeTestDatabaseError(
                    "CREATE DATABASE permission denied (SQLSTATE 42501) on TEST_DATABASE_URL "
                    "and dedicated test-DB fallback is disabled; refusing to run in shared test DB."
                ) from exc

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
        try:
            if created:
                with admin_engine.connect() as conn:
                    conn.execute(text(f'DROP DATABASE IF EXISTS "{ephemeral_db}" WITH (FORCE)'))
        finally:
            admin_engine.dispose()
