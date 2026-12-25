"""Application configuration and environment variable validation."""

from datetime import UTC, datetime
from decimal import Decimal
from functools import lru_cache
import hashlib
import hmac
import secrets
from typing import Literal
from urllib.parse import urlparse

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

AppEnvironment = Literal["development", "test", "staging", "production"]
LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
TradingMode = Literal["disabled", "paper"]

ALLOWED_REVIEWER_ROLES: frozenset[str] = frozenset(
    {"PORTFOLIO_MANAGER", "RISK_REVIEWER", "RESEARCH_OWNER"}
)
FORBIDDEN_REVIEWER_IDS: frozenset[str] = frozenset(
    {"", "auto", "automation", "bot", "system", "scheduler", "cron", "anonymous"}
)

_MIN_PBKDF2_ITERATIONS = 100_000
_DEFAULT_PBKDF2_ITERATIONS = 210_000


def parse_reviewer_token_hash(encoded_hash: str) -> tuple[int, bytes, str]:
    """Parse and validate a pbkdf2_sha256$<iters>$<salt_hex>$<digest_hex> verifier string."""
    parts = encoded_hash.strip().split("$")
    if len(parts) != 4 or parts[0] != "pbkdf2_sha256":
        raise ValueError(
            "Reviewer token hash must use 'pbkdf2_sha256$<iterations>$<salt_hex>$<digest_hex>'."
        )
    try:
        iterations = int(parts[1])
    except ValueError as exc:
        raise ValueError("Reviewer token hash iteration count must be an integer.") from exc
    if iterations < _MIN_PBKDF2_ITERATIONS:
        raise ValueError(f"Reviewer token hash iterations must be >= {_MIN_PBKDF2_ITERATIONS}.")
    salt_hex = parts[2].lower()
    digest_hex = parts[3].lower()
    if len(salt_hex) < 16:
        raise ValueError("Reviewer token hash salt must be at least 16 hex characters.")
    try:
        salt = bytes.fromhex(salt_hex)
    except ValueError as exc:
        raise ValueError("Reviewer token hash salt must be valid hexadecimal.") from exc
    if len(digest_hex) != 64:
        raise ValueError("Reviewer token hash digest must be a 64-character SHA-256 hex digest.")
    try:
        bytes.fromhex(digest_hex)
    except ValueError as exc:
        raise ValueError("Reviewer token hash digest must be valid hexadecimal.") from exc
    return iterations, salt, digest_hex


def hash_reviewer_token(
    raw_token: str,
    *,
    iterations: int = _DEFAULT_PBKDF2_ITERATIONS,
    salt_hex: str | None = None,
) -> str:
    """Create a salted PBKDF2-HMAC-SHA256 verifier string for PROMOTION_REVIEWER_TOKEN_HASHES."""
    clean = raw_token.strip()
    if len(clean) < 12 or "change_me" in clean.lower():
        raise ValueError("Reviewer token must be at least 12 characters and not a placeholder.")
    if iterations < _MIN_PBKDF2_ITERATIONS:
        raise ValueError(f"PBKDF2 iterations must be >= {_MIN_PBKDF2_ITERATIONS}.")
    salt = bytes.fromhex(salt_hex) if salt_hex is not None else secrets.token_bytes(16)
    if len(salt) < 8:
        raise ValueError("Salt must be at least 8 bytes.")
    digest = hashlib.pbkdf2_hmac("sha256", clean.encode("utf-8"), salt, iterations).hex()
    return f"pbkdf2_sha256${iterations}${salt.hex()}${digest}"


def verify_reviewer_token_hash(candidate_token: str, encoded_hash: str) -> bool:
    """Verify a plaintext reviewer credential against a stored PBKDF2-HMAC-SHA256 hash."""
    iterations, salt, expected_hex = parse_reviewer_token_hash(encoded_hash)
    computed_hex = hashlib.pbkdf2_hmac(
        "sha256", candidate_token.encode("utf-8"), salt, iterations
    ).hex()
    return hmac.compare_digest(computed_hex, expected_hex)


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
    PAPER_MAX_INTRADAY_DELAY_MINUTES: int = Field(default=0, ge=0, le=60)
    PAPER_ALLOW_EOD_FILLS: bool = False
    PAPER_ALLOW_DELAYED_EXECUTION: bool = False
    MAX_CONCURRENT_RESEARCH_JOBS: int = Field(default=2, ge=1, le=8)
    MAX_OPTIMIZATION_TRIALS_CAP: int = Field(default=200, ge=1, le=1000)
    PROMOTION_REVIEWER_TOKEN: SecretStr | None = Field(default=None)
    PROMOTION_AUTHORIZED_REVIEWERS: list[str] = Field(default_factory=list)
    PROMOTION_REVIEWER_TOKENS: dict[str, SecretStr] = Field(default_factory=dict)
    PROMOTION_REVIEWER_TOKEN_HASHES: dict[str, SecretStr] = Field(default_factory=dict)
    PROMOTION_REVIEWER_ROLES: dict[str, list[str]] = Field(default_factory=dict)
    PROMOTION_DISABLED_REVIEWERS: list[str] = Field(default_factory=list)
    PROMOTION_REVIEWER_TOKEN_EXPIRES_AT: dict[str, datetime] = Field(default_factory=dict)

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

    @field_validator("PROMOTION_REVIEWER_TOKEN")
    @classmethod
    def validate_promotion_reviewer_token(cls, value: SecretStr | None) -> SecretStr | None:
        if value is None:
            return None
        raw = value.get_secret_value().strip()
        if not raw:
            return None
        if len(raw) < 12 or "change_me" in raw.lower():
            raise ValueError(
                "PROMOTION_REVIEWER_TOKEN must be at least 12 characters and not a placeholder."
            )
        return SecretStr(raw)

    @field_validator("PROMOTION_REVIEWER_TOKENS")
    @classmethod
    def validate_promotion_reviewer_tokens(
        cls, value: dict[str, SecretStr]
    ) -> dict[str, SecretStr]:
        cleaned: dict[str, SecretStr] = {}
        seen_lower: set[str] = set()
        for reviewer_id, secret in value.items():
            clean_id = reviewer_id.strip()
            raw_tok = secret.get_secret_value().strip()
            if len(clean_id) < 2 or clean_id.lower() in FORBIDDEN_REVIEWER_IDS:
                raise ValueError("PROMOTION_REVIEWER_TOKENS keys must be valid reviewer IDs.")
            if clean_id.lower() in seen_lower:
                raise ValueError(
                    f"Ambiguous duplicate reviewer ID '{clean_id}' in PROMOTION_REVIEWER_TOKENS."
                )
            seen_lower.add(clean_id.lower())
            if len(raw_tok) < 12 or "change_me" in raw_tok.lower():
                raise ValueError(
                    "Each PROMOTION_REVIEWER_TOKENS secret must be >= 12 chars and non-placeholder."
                )
            cleaned[clean_id] = SecretStr(raw_tok)
        return cleaned

    @field_validator("PROMOTION_REVIEWER_TOKEN_HASHES")
    @classmethod
    def validate_promotion_reviewer_token_hashes(
        cls, value: dict[str, SecretStr]
    ) -> dict[str, SecretStr]:
        cleaned: dict[str, SecretStr] = {}
        seen_lower: set[str] = set()
        for reviewer_id, secret in value.items():
            clean_id = reviewer_id.strip()
            raw_hash = secret.get_secret_value().strip()
            if len(clean_id) < 2 or clean_id.lower() in FORBIDDEN_REVIEWER_IDS:
                raise ValueError("PROMOTION_REVIEWER_TOKEN_HASHES keys must be valid reviewer IDs.")
            if clean_id.lower() in seen_lower:
                raise ValueError(
                    f"Ambiguous duplicate reviewer ID '{clean_id}' in "
                    "PROMOTION_REVIEWER_TOKEN_HASHES."
                )
            seen_lower.add(clean_id.lower())
            parse_reviewer_token_hash(raw_hash)
            cleaned[clean_id] = SecretStr(raw_hash)
        return cleaned

    @field_validator("PROMOTION_REVIEWER_ROLES", mode="before")
    @classmethod
    def validate_promotion_reviewer_roles(cls, value: object) -> dict[str, list[str]]:
        if value is None or value == "":
            return {}
        if not isinstance(value, dict):
            raise ValueError(
                "PROMOTION_REVIEWER_ROLES must be a JSON object mapping id -> role(s)."
            )
        cleaned: dict[str, list[str]] = {}
        seen_lower: set[str] = set()
        for raw_id, raw_roles in value.items():
            clean_id = str(raw_id).strip()
            if len(clean_id) < 2 or clean_id.lower() in FORBIDDEN_REVIEWER_IDS:
                raise ValueError(f"Invalid reviewer ID '{clean_id}' in PROMOTION_REVIEWER_ROLES.")
            if clean_id.lower() in seen_lower:
                raise ValueError(
                    f"Ambiguous duplicate reviewer ID '{clean_id}' in PROMOTION_REVIEWER_ROLES."
                )
            seen_lower.add(clean_id.lower())
            role_items = [raw_roles] if isinstance(raw_roles, str) else list(raw_roles)
            norm_roles: list[str] = []
            for r in role_items:
                clean_role = str(r).strip().upper()
                if clean_role not in ALLOWED_REVIEWER_ROLES:
                    raise ValueError(
                        f"Unsupported reviewer role '{clean_role}' for '{clean_id}'; "
                        f"must be one of {sorted(ALLOWED_REVIEWER_ROLES)}."
                    )
                if clean_role not in norm_roles:
                    norm_roles.append(clean_role)
            if not norm_roles:
                raise ValueError(
                    f"Reviewer '{clean_id}' in PROMOTION_REVIEWER_ROLES must define >= 1 role."
                )
            cleaned[clean_id] = norm_roles
        return cleaned

    @field_validator("PROMOTION_DISABLED_REVIEWERS")
    @classmethod
    def validate_disabled_reviewers(cls, value: list[str]) -> list[str]:
        return [str(v).strip() for v in value if str(v).strip()]

    @field_validator("PROMOTION_REVIEWER_TOKEN_EXPIRES_AT", mode="before")
    @classmethod
    def validate_reviewer_token_expiries(cls, value: object) -> dict[str, datetime]:
        if value is None or value == "":
            return {}
        if not isinstance(value, dict):
            raise ValueError(
                "PROMOTION_REVIEWER_TOKEN_EXPIRES_AT must map reviewer IDs to "
                "ISO-8601 UTC datetimes."
            )
        cleaned: dict[str, datetime] = {}
        seen_lower: set[str] = set()
        for raw_id, raw_dt in value.items():
            clean_id = str(raw_id).strip()
            if len(clean_id) < 2 or clean_id.lower() in FORBIDDEN_REVIEWER_IDS:
                raise ValueError(
                    f"Invalid reviewer ID '{clean_id}' in PROMOTION_REVIEWER_TOKEN_EXPIRES_AT."
                )
            if clean_id.lower() in seen_lower:
                raise ValueError(
                    f"Duplicate reviewer ID '{clean_id}' in PROMOTION_REVIEWER_TOKEN_EXPIRES_AT."
                )
            seen_lower.add(clean_id.lower())
            if isinstance(raw_dt, datetime):
                dt = raw_dt
            elif isinstance(raw_dt, str) and raw_dt.strip():
                dt = datetime.fromisoformat(raw_dt.strip().replace("Z", "+00:00"))
            else:
                raise ValueError(f"Invalid expiration timestamp for reviewer '{clean_id}'.")
            if dt.tzinfo is None:
                raise ValueError(f"Expiration timestamp for '{clean_id}' must be timezone-aware.")
            cleaned[clean_id] = dt.astimezone(UTC)
        return cleaned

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
