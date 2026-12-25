"""Unit tests for configuration and environment variable validation."""

from pydantic import ValidationError
import pytest

from backend.core.config import (
    Settings,
    clear_settings_cache,
    get_settings,
    hash_reviewer_token,
    verify_reviewer_token_hash,
)


def test_default_settings_are_safe_for_phase_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    """Default configuration disables trading and requires no secrets to boot."""
    monkeypatch.delenv("DATABASE_URL", raising=False)
    clear_settings_cache()

    settings = Settings(_env_file=None)
    assert settings.APP_NAME == "personal-quant-trading-system"
    assert settings.API_V1_PREFIX == "/api/v1"
    assert settings.TRADING_MODE == "disabled"
    assert settings.LIVE_TRADING_ENABLED is False
    assert settings.is_database_configured is False
    assert "http://localhost:3000" in settings.CORS_ORIGINS


def test_valid_postgresql_database_url_is_masked() -> None:
    """Configured PostgreSQL URLs are accepted and masked via SecretStr."""
    settings = Settings(
        _env_file=None,
        DATABASE_URL="postgresql+psycopg://quant_user:super_secret@127.0.0.1:5432/quant_trading",
    )
    assert settings.is_database_configured is True
    assert "super_secret" not in str(settings.DATABASE_URL)


@pytest.mark.parametrize(
    "bad_url",
    [
        "mysql://user:pass@localhost:3306/db",
        "sqlite:///local.db",
        "postgresql+psycopg://localhost",
        "not-a-url",
    ],
)
def test_invalid_database_url_raises_validation_error(bad_url: str) -> None:
    """Non-PostgreSQL or malformed database URLs must fail validation."""
    with pytest.raises(ValidationError):
        Settings(_env_file=None, DATABASE_URL=bad_url)


@pytest.mark.parametrize(
    "bad_origins",
    [
        [],
        ["*"],
        ["http://localhost:3000", "*"],
        ["ftp://localhost:3000"],
        ["localhost:3000"],
        ["http://localhost:3000/api"],
        ["http://localhost:3000?debug=1"],
    ],
)
def test_invalid_cors_origins_raises_validation_error(bad_origins: list[str]) -> None:
    """Wildcard, path-bearing, or malformed CORS origins must be rejected."""
    with pytest.raises(ValidationError):
        Settings(_env_file=None, CORS_ORIGINS=bad_origins)


def test_invalid_backend_host_raises_validation_error() -> None:
    """Empty or whitespace-containing BACKEND_HOST must fail validation."""
    with pytest.raises(ValidationError):
        Settings(_env_file=None, BACKEND_HOST="127.0.0.1 0.0.0.0")


def test_live_trading_cannot_be_enabled_in_phase_zero() -> None:
    """LIVE_TRADING_ENABLED=True must be rejected at configuration load time."""
    with pytest.raises(ValidationError):
        Settings(_env_file=None, LIVE_TRADING_ENABLED=True)


@pytest.mark.parametrize("bad_prefix", ["api/v1", "/api/v1/"])
def test_invalid_api_prefix_raises_validation_error(bad_prefix: str) -> None:
    """API prefix must start with '/' and not have a trailing '/'."""
    with pytest.raises(ValidationError):
        Settings(_env_file=None, API_V1_PREFIX=bad_prefix)


def test_get_settings_cache_returns_singleton_until_cleared() -> None:
    """get_settings caches validated configuration until explicitly cleared."""
    clear_settings_cache()
    first = get_settings()
    second = get_settings()
    assert first is second
    clear_settings_cache()


def test_reviewer_token_hash_generation_validation_and_rejection() -> None:
    """PBKDF2 reviewer token hashes validate securely and reject weak or malformed entries."""
    encoded = hash_reviewer_token("local-secret-token-32-chars", salt_hex="a1b2c3d4e5f60718")
    assert encoded.startswith("pbkdf2_sha256$210000$a1b2c3d4e5f60718$")
    assert verify_reviewer_token_hash("local-secret-token-32-chars", encoded) is True
    assert verify_reviewer_token_hash("wrong-secret-token", encoded) is False

    settings = Settings(
        _env_file=None,
        PROMOTION_REVIEWER_TOKEN_HASHES={"saran": encoded},
    )
    assert "saran" in settings.PROMOTION_REVIEWER_TOKEN_HASHES
    assert encoded not in str(settings.PROMOTION_REVIEWER_TOKEN_HASHES["saran"])

    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            PROMOTION_REVIEWER_TOKEN_HASHES={
                "saran": f"pbkdf2_sha256$1000$a1b2c3d4e5f60718${'0' * 64}"
            },
        )
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            PROMOTION_REVIEWER_TOKEN_HASHES={"saran": "sha256$not-pbkdf2"},
        )

    role_settings = Settings(
        _env_file=None,
        PROMOTION_REVIEWER_TOKEN_HASHES={"saran": encoded},
        PROMOTION_REVIEWER_ROLES={"saran": "PORTFOLIO_MANAGER", "alice": ["RISK_REVIEWER"]},
        PROMOTION_DISABLED_REVIEWERS=["alice"],
    )
    assert role_settings.PROMOTION_REVIEWER_ROLES == {
        "saran": ["PORTFOLIO_MANAGER"],
        "alice": ["RISK_REVIEWER"],
    }
    assert role_settings.PROMOTION_DISABLED_REVIEWERS == ["alice"]

    with pytest.raises(ValidationError):
        Settings(_env_file=None, PROMOTION_REVIEWER_ROLES={"saran": "SUPER_ADMIN"})
    with pytest.raises(ValidationError):
        Settings(_env_file=None, PROMOTION_REVIEWER_ROLES={"saran": []})
    with pytest.raises(ValidationError):
        Settings(_env_file=None, PROMOTION_REVIEWER_ROLES={"bot": "PORTFOLIO_MANAGER"})
