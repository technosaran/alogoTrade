"""Regression tests for fail-closed integration test database safety guards."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import psycopg.errors as pg_errors
import pytest
from sqlalchemy.exc import OperationalError, ProgrammingError

import tests.integration.db_safety as db_safety
from tests.integration.db_safety import (
    UnsafeTestDatabaseError,
    isolated_test_database,
    resolve_safe_test_database_url,
    validate_test_database_target,
)


def test_never_falls_back_to_application_database_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """When TEST_DATABASE_URL is unset or blank, DATABASE_URL must NEVER be selected."""
    monkeypatch.setenv(
        "DATABASE_URL",
        "postgresql+psycopg://quant_user:secret@127.0.0.1:5432/quant_trading",
    )
    monkeypatch.delenv("TEST_DATABASE_URL", raising=False)
    assert resolve_safe_test_database_url() is None

    monkeypatch.setenv("TEST_DATABASE_URL", "   ")
    assert resolve_safe_test_database_url() is None

    with pytest.raises(UnsafeTestDatabaseError, match="TEST_DATABASE_URL is not configured"):
        validate_test_database_target(None)


@pytest.mark.parametrize(
    "valid_db",
    [
        "quant_test",
        "quant_trading_ci",
        "algo_scratch",
        "restore_drill",
        "test",
        "ci_01",
        "pqts_test_2",
        "CI_DB",
    ],
)
def test_accepts_strict_delimited_valid_test_database_names(valid_db: str) -> None:
    """Explicit underscore-delimited test/ci/scratch/drill names are accepted."""
    test_url = f"postgresql+psycopg://quant_test:pw@127.0.0.1:5433/{valid_db}"
    app_url = "postgresql+psycopg://quant_user:pw@127.0.0.1:5432/quant_trading"
    assert validate_test_database_target(test_url, app_db_url=app_url, ci_mode=False) == test_url


@pytest.mark.parametrize(
    "ambiguous_db",
    [
        "backtest",
        "my_backtest_db",
        "latest",
        "contest",
        "attest",
        "protest_db",
        "testament",
        "financial",
        "financial_data",
        "official_app",
        "social_db",
        "scientific",
        "commercial",
        "special",
        "artificial",
        "scratchpad",
        "backscratch",
        "drilldown",
        "firedrill",
        "quanttest",
        "mytestdb",
        "citest",
        "testdb",
        "scratchdb",
        "drilldb",
        "quant__test",
        "_test",
        "test_",
    ],
)
def test_rejects_ambiguous_substring_or_malformed_token_names(ambiguous_db: str) -> None:
    """Ambiguous words containing test/ci/scratch/drill as substrings must fail closed."""
    url = f"postgresql+psycopg://quant_user:pw@127.0.0.1:5433/{ambiguous_db}"
    with pytest.raises(UnsafeTestDatabaseError):
        validate_test_database_target(url, ci_mode=False)


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "   ",
        "sqlite:///test.db",
        "mysql://quant_user:pw@127.0.0.1:3306/quant_test",
        "postgresql+psycopg://quant_user:pw@127.0.0.1:5432/quant_trading",
        "postgresql+psycopg://quant_user:pw@127.0.0.1:5432/postgres",
        "postgresql+psycopg://quant_user:pw@127.0.0.1:5432/template0",
        "postgresql+psycopg://quant_user:pw@127.0.0.1:5432/template1",
        "postgresql+psycopg://quant_user:pw@127.0.0.1:5432/prod",
        "postgresql+psycopg://quant_user:pw@127.0.0.1:5432/production",
        "postgresql+psycopg://quant_user:pw@127.0.0.1:5432/main",
        "postgresql+psycopg://quant_user:pw@127.0.0.1:5432/live",
        "postgresql+psycopg://quant_user:pw@127.0.0.1:5432/primary",
        "postgresql+psycopg://quant_user:pw@127.0.0.1:5432/defaultdb",
        "postgresql+psycopg://quant_user:pw@127.0.0.1:5432/prod_db",
        "postgresql+psycopg://quant_user:pw@127.0.0.1:5432/prod_test",
        "postgresql+psycopg://quant_user:pw@127.0.0.1:5432/live_trading_test",
        "postgresql+psycopg://quant_user:pw@127.0.0.1:5432/quant_staging_test",
        "postgresql+psycopg://quant_user:pw@127.0.0.1:5432/real_money_ci",
        "postgresql+psycopg://quant_user:pw@127.0.0.1:5432/broker_test",
        "postgresql+psycopg://quant_user:pw@127.0.0.1:5432/main_test",
        "postgresql+psycopg://quant_user:pw@127.0.0.1:5432/alogotrade",
        "postgresql+psycopg://quant_user:pw@127.0.0.1:5432/bad;db",
        "postgresql+psycopg://quant_user:pw@127.0.0.1:5432/bad-test",
        f"postgresql+psycopg://quant_user:pw@127.0.0.1:5432/test_{'x' * 60}",
    ],
)
def test_rejects_forbidden_or_invalid_database_targets(bad_url: str) -> None:
    """Safety guard must reject protected, forbidden-token, and malformed DB targets."""
    with pytest.raises(UnsafeTestDatabaseError):
        validate_test_database_target(bad_url, ci_mode=False)


def test_rejects_matching_application_database_url_locally() -> None:
    """Refuses destructive tests if TEST_DATABASE_URL points to the same target as DATABASE_URL."""
    shared = "postgresql+psycopg://quant_user:pw@localhost/quant_test"
    same_target_app = "postgresql+psycopg://other_user:other@127.0.0.1:5432/quant_test"
    with pytest.raises(UnsafeTestDatabaseError, match="same target"):
        validate_test_database_target(shared, app_db_url=same_target_app, ci_mode=False)

    # In CI, sharing an ephemeral test DB name is allowed ONLY when strictly named as test/ci
    assert validate_test_database_target(shared, app_db_url=same_target_app, ci_mode=True) == shared
    with pytest.raises(UnsafeTestDatabaseError, match="protected"):
        validate_test_database_target(
            "postgresql+psycopg://u:pw@127.0.0.1:5432/quant_trading",
            app_db_url="postgresql+psycopg://u:pw@127.0.0.1:5432/quant_trading",
            ci_mode=True,
        )


class _FakeConn:
    def __init__(
        self,
        sql_log: list[str],
        *,
        create_exc: BaseException | None = None,
        fail_alter: bool = False,
    ) -> None:
        self._sql_log = sql_log
        self._create_exc = create_exc
        self._fail_alter = fail_alter

    def execute(self, statement: Any) -> None:
        sql = str(statement)
        self._sql_log.append(sql)
        if sql.startswith("CREATE DATABASE") and self._create_exc is not None:
            raise self._create_exc
        if sql.startswith("ALTER DATABASE") and self._fail_alter:
            raise ProgrammingError(sql, {}, pg_errors.SyntaxError("alter database failed"))


class _FakeEngine:
    def __init__(
        self,
        *,
        create_exc: BaseException | None = None,
        fail_alter: bool = False,
    ) -> None:
        self.sql_log: list[str] = []
        self.disposed = False
        self._create_exc = create_exc
        self._fail_alter = fail_alter

    @contextmanager
    def connect(self) -> Iterator[_FakeConn]:
        yield _FakeConn(
            self.sql_log,
            create_exc=self._create_exc,
            fail_alter=self._fail_alter,
        )

    def dispose(self) -> None:
        self.disposed = True


def test_isolated_test_database_cleans_up_on_success_and_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ephemeral test DB must be dropped WITH (FORCE) and engine disposed on success & error."""
    monkeypatch.setenv(
        "DATABASE_URL", "postgresql+psycopg://quant_user:pw@127.0.0.1:5432/quant_trading"
    )
    test_url = "postgresql+psycopg://quant_test:pw@127.0.0.1:5433/quant_test"

    eng_ok = _FakeEngine()
    monkeypatch.setattr(db_safety, "create_engine", lambda *a, **kw: eng_ok)
    with isolated_test_database(test_url) as iso_ok:
        assert iso_ok.created_ephemeral is True
        assert iso_ok.database_name.startswith("quant_test_iso_")
        assert iso_ok.url.endswith(f"/{iso_ok.database_name}")
    assert any(s.startswith("CREATE DATABASE ") for s in eng_ok.sql_log)
    assert any(
        s.startswith(f'DROP DATABASE IF EXISTS "{iso_ok.database_name}" WITH (FORCE)')
        for s in eng_ok.sql_log
    )
    assert eng_ok.disposed is True

    eng_err = _FakeEngine()
    monkeypatch.setattr(db_safety, "create_engine", lambda *a, **kw: eng_err)
    leaked_name: str | None = None
    with pytest.raises(RuntimeError, match="boom"):
        with isolated_test_database(test_url) as iso_err:
            leaked_name = iso_err.database_name
            raise RuntimeError("boom")
    assert leaked_name is not None
    assert any(
        s.startswith(f'DROP DATABASE IF EXISTS "{leaked_name}" WITH (FORCE)')
        for s in eng_err.sql_log
    )
    assert eng_err.disposed is True

    # Failure in ALTER DATABASE after CREATE DATABASE must still drop the created DB
    eng_alter_fail = _FakeEngine(fail_alter=True)
    monkeypatch.setattr(db_safety, "create_engine", lambda *a, **kw: eng_alter_fail)
    with pytest.raises(ProgrammingError):
        with isolated_test_database(test_url):
            pass
    assert any(s.startswith("CREATE DATABASE ") for s in eng_alter_fail.sql_log)
    assert any(
        s.startswith("DROP DATABASE IF EXISTS ") and "WITH (FORCE)" in s
        for s in eng_alter_fail.sql_log
    )
    assert eng_alter_fail.disposed is True


def test_create_database_permission_denied_fallback_and_strict_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only SQLSTATE 42501 permits fallback to TEST_DATABASE_URL (never DATABASE_URL)."""
    app_url = "postgresql+psycopg://quant_user:pw@127.0.0.1:5432/quant_trading"
    test_url = "postgresql+psycopg://quant_test:pw@127.0.0.1:5433/quant_test"
    monkeypatch.setenv("DATABASE_URL", app_url)
    monkeypatch.delenv("REQUIRE_EPHEMERAL_TEST_DB", raising=False)

    err_42501 = ProgrammingError(
        "CREATE DATABASE",
        {},
        pg_errors.InsufficientPrivilege("permission denied to create database"),
    )
    eng_denied = _FakeEngine(create_exc=err_42501)
    monkeypatch.setattr(db_safety, "create_engine", lambda *a, **kw: eng_denied)

    with isolated_test_database(test_url) as fallback_db:
        assert fallback_db.created_ephemeral is False
        assert fallback_db.database_name == "quant_test"
        assert fallback_db.url == test_url
        assert fallback_db.url != app_url
    assert not any(s.startswith("DROP DATABASE ") for s in eng_denied.sql_log)
    assert eng_denied.disposed is True

    eng_denied_strict = _FakeEngine(create_exc=err_42501)
    monkeypatch.setattr(db_safety, "create_engine", lambda *a, **kw: eng_denied_strict)
    with pytest.raises(UnsafeTestDatabaseError, match="SQLSTATE 42501"):
        with isolated_test_database(test_url, allow_dedicated_fallback=False):
            pass
    assert eng_denied_strict.disposed is True

    monkeypatch.setenv("REQUIRE_EPHEMERAL_TEST_DB", "1")
    eng_denied_env = _FakeEngine(create_exc=err_42501)
    monkeypatch.setattr(db_safety, "create_engine", lambda *a, **kw: eng_denied_env)
    with pytest.raises(UnsafeTestDatabaseError, match="dedicated test-DB fallback is disabled"):
        with isolated_test_database(test_url):
            pass
    assert eng_denied_env.disposed is True


@pytest.mark.parametrize(
    "create_exc",
    [
        ProgrammingError(
            "CREATE DATABASE",
            {},
            pg_errors.DuplicateDatabase('database "quant_test_iso_dup" already exists'),
        ),
        ProgrammingError(
            "CREATE DATABASE",
            {},
            pg_errors.SyntaxError("syntax error at or near CREATE"),
        ),
        ProgrammingError("CREATE DATABASE", {}, Exception("uncoded SQL failure")),
        OperationalError("CREATE DATABASE", {}, pg_errors.ConnectionException("conn refused")),
    ],
)
def test_non_privilege_create_database_errors_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
    create_exc: BaseException,
) -> None:
    """Non-42501 errors (42P04 duplicate DB, 42601 syntax, uncoded, conn) must never fallback."""
    monkeypatch.delenv("REQUIRE_EPHEMERAL_TEST_DB", raising=False)
    test_url = "postgresql+psycopg://quant_test:pw@127.0.0.1:5433/quant_test"
    eng = _FakeEngine(create_exc=create_exc)
    monkeypatch.setattr(db_safety, "create_engine", lambda *a, **kw: eng)

    with pytest.raises(type(create_exc)):
        with isolated_test_database(test_url, allow_dedicated_fallback=True):
            pass
    assert not any(s.startswith("DROP DATABASE ") for s in eng.sql_log)
    assert eng.disposed is True


def test_long_database_name_ephemeral_suffix_preserves_valid_test_token() -> None:
    """Long validated DB names (>50 chars) retain a valid test token after truncation."""
    long_base = f"{'a' * 48}_test"
    ephemeral = db_safety._build_ephemeral_db_name(long_base)
    assert len(ephemeral) <= 63
    ephemeral_url = f"postgresql+psycopg://u:p@127.0.0.1:5433/{ephemeral}"
    assert (
        db_safety.validate_test_database_target(
            ephemeral_url,
            app_db_url="postgresql+psycopg://u:p@127.0.0.1:5432/quant_trading",
        )
        == ephemeral_url
    )
    host1, port1, db1 = db_safety._normalized_target(
        "postgresql+psycopg://u:p@localhost:5433/Quant_Test"
    )
    host2, port2, db2 = db_safety._normalized_target(
        "postgresql+psycopg://u:p@127.0.0.1:5433/quant_test"
    )
    assert (host1, port1, db1) == (host2, port2, db2)
