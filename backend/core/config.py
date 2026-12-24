"""Application configuration and environment variable validation."""

from decimal import Decimal
from functools import lru_cache
from typing import Literal
from urllib.parse import urlparse

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

AppEnvironment = Literal["development", "test", "staging", "production"]
LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
TradingMode = Literal["disabled", "paper"]


class Settings(BaseSettings):
    """Validated runtime settings loaded from environment variables and optional .env file."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
    )

    APP_NAME: str = Field(default="personal-quant-trading-system", min_length=1, max_length=100)
    APP_ENV: AppEnvironment = "development"
    APP_VERSION: str = Field(default="0.1.0", min_length=1, max_length=32)
    LOG_LEVEL: LogLevel = "INFO"
    API_V1_PREFIX: str = Field(default="/api/v1", min_length=1)

    BACKEND_HOST: str = Field(default="127.0.0.1", min_length=1)
    BACKEND_PORT: int = Field(default=8000, ge=1, le=65535)

    CORS_ORIGINS: list[str] = Field(
        default_factory=lambda: ["http://localhost:3000", "http://127.0.0.1:3000"]
    )

    DATABASE_URL: SecretStr | None = Field(default=None)
    DB_POOL_SIZE: int = Field(default=5, ge=1, le=50)
    DB_MAX_OVERFLOW: int = Field(default=10, ge=0, le=50)
    DB_POOL_TIMEOUT_SECONDS: int = Field(default=10, ge=1, le=120)
    DB_ECHO: bool = False

    TRADING_MODE: TradingMode = "disabled"
    LIVE_TRADING_ENABLED: bool = False

    DEFAULT_BASE_CURRENCY: str = Field(default="INR", min_length=3, max_length=3)
    PAPER_SLIPPAGE_BPS: Decimal = Field(default=Decimal("5"), ge=Decimal("0"), le=Decimal("500"))
    PAPER_MAX_PARTICIPATION_RATE: Decimal = Field(
        default=Decimal("0.10"), gt=Decimal("0"), le=Decimal("1")
    )
    PAPER_MAX_BAR_AGE_HOURS: int = Field(default=72, ge=1, le=8760)
    PAPER_MAX_INTRADAY_BAR_AGE_MINUTES: int = Field(default=60, ge=1, le=1440)
    PAPER_ALLOW_EOD_FILLS: bool = False
    MAX_CONCURRENT_RESEARCH_JOBS: int = Field(default=2, ge=1, le=8)
    MAX_OPTIMIZATION_TRIALS_CAP: int = Field(default=200, ge=1, le=1000)
    PROMOTION_REVIEWER_TOKEN: SecretStr | None = Field(default=None)
    PROMOTION_AUTHORIZED_REVIEWERS: list[str] = Field(default_factory=list)

    @field_validator("API_V1_PREFIX")
    @classmethod
    def validate_api_prefix(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned.startswith("/"):
            raise ValueError("API_V1_PREFIX must start with '/'.")
        if len(cleaned) > 1 and cleaned.endswith("/"):
            raise ValueError("API_V1_PREFIX must not end with '/'.")
        return cleaned

    @field_validator("BACKEND_HOST")
    @classmethod
    def validate_backend_host(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned or any(ch.isspace() for ch in cleaned):
            raise ValueError("BACKEND_HOST must be a non-empty host without whitespace.")
        return cleaned

    @field_validator("CORS_ORIGINS")
    @classmethod
    def validate_cors_origins(cls, origins: list[str]) -> list[str]:
        if not origins:
            raise ValueError("CORS_ORIGINS must contain at least one explicit origin.")
        validated: list[str] = []
        for origin in origins:
            cleaned = origin.strip().rstrip("/")
            if cleaned == "*":
                raise ValueError("Wildcard '*' is forbidden in CORS_ORIGINS.")
            parsed = urlparse(cleaned)
            if (
                parsed.scheme not in {"http", "https"}
                or not parsed.netloc
                or parsed.path not in {"", "/"}
                or parsed.query
                or parsed.fragment
            ):
                raise ValueError(
                    f"Invalid CORS origin '{origin}'. Must be http(s)://host[:port] with no path."
                )
            validated.append(cleaned)
        return validated

    @field_validator("DATABASE_URL", mode="before")
    @classmethod
    def validate_database_url(cls, value: object) -> object:
        if value is None:
            return None
        raw = value.get_secret_value() if isinstance(value, SecretStr) else str(value)
        cleaned = raw.strip()
        if not cleaned:
            return None
        parsed = urlparse(cleaned)
        if not parsed.scheme.startswith("postgresql"):
            raise ValueError(
                "DATABASE_URL must use a PostgreSQL scheme (e.g., postgresql+psycopg://...)."
            )
        if not parsed.hostname or not parsed.path or parsed.path == "/":
            raise ValueError("DATABASE_URL must include a hostname and database name.")
        return cleaned

    @field_validator("LIVE_TRADING_ENABLED")
    @classmethod
    def validate_live_trading_disabled(cls, value: bool) -> bool:
        if value:
            raise ValueError("LIVE_TRADING_ENABLED must remain false.")
        return value

    @field_validator("DEFAULT_BASE_CURRENCY")
    @classmethod
    def validate_currency_code(cls, value: str) -> str:
        cleaned = value.strip().upper()
        if len(cleaned) != 3 or not cleaned.isalpha():
            raise ValueError("DEFAULT_BASE_CURRENCY must be a 3-letter ISO-4217 code.")
        return cleaned

    @property
    def is_database_configured(self) -> bool:
        """Return whether a PostgreSQL connection URL has been provided."""
        return self.DATABASE_URL is not None


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached validated application settings."""
    return Settings()


def clear_settings_cache() -> None:
    """Clear the cached Settings instance (primarily for testing)."""
    get_settings.cache_clear()
