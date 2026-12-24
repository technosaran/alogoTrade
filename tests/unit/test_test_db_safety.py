"""Regression tests for fail-closed integration test database safety guards."""

from __future__ import annotations

import pytest

from tests.integration.db_safety import (
    UnsafeTestDatabaseError,
    resolve_safe_test_database_url,
    validate_test_database_target,
)


def test_never_falls_back_to_application_database_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """When TEST_DATABASE_URL is unset, DATABASE_URL must NEVER be selected."""
    monkeypatch.delenv("TEST_DATABASE_URL", raising=False)
    monkeypatch.setenv(
        "DATABASE_URL",
        "postgresql+psycopg://quant_user:secret@127.0.0.1:5432/quant_trading",
    )
    assert resolve_safe_test_database_url() is None


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "sqlite:///test.db",
        "postgresql+psycopg://quant_user:pw@127.0.0.1:5432/quant_trading",
        "postgresql+psycopg://quant_user:pw@127.0.0.1:5432/postgres",
        "postgresql+psycopg://quant_user:pw@127.0.0.1:5432/prod_db",
        "postgresql+psycopg://quant_user:pw@127.0.0.1:5432/live_trading_test",
        "postgresql+psycopg://quant_user:pw@127.0.0.1:5432/alogotrade",
        "postgresql+psycopg://quant_user:pw@127.0.0.1:5432/bad;db",
    ],
)
def test_rejects_production_or_ambiguous_database_targets(bad_url: str) -> None:
    """Safety guard must fail closed on non-test, protected, or malformed database targets."""
    with pytest.raises(UnsafeTestDatabaseError):
        validate_test_database_target(bad_url, ci_mode=False)


def test_rejects_matching_application_database_url_locally() -> None:
    """Refuses destructive tests if TEST_DATABASE_URL points to the same target as DATABASE_URL."""
    shared = "postgresql+psycopg://quant_user:pw@localhost:5432/quant_test"
    same_target_app = "postgresql+psycopg://quant_user:pw@127.0.0.1:5432/quant_test"
    with pytest.raises(UnsafeTestDatabaseError, match="same target"):
        validate_test_database_target(shared, app_db_url=same_target_app, ci_mode=False)


def test_accepts_explicit_dedicated_test_database() -> None:
    """Accepts dedicated test database distinct from application DATABASE_URL."""
    test_url = "postgresql+psycopg://quant_test:pw@127.0.0.1:5433/quant_test"
    app_url = "postgresql+psycopg://quant_user:pw@127.0.0.1:5432/quant_trading"
    assert validate_test_database_target(test_url, app_db_url=app_url, ci_mode=False) == test_url
