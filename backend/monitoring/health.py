"""Health and readiness assessment models and checks."""

from collections.abc import Callable
from typing import Literal

from pydantic import BaseModel

from backend.core.config import Settings

DependencyState = Literal["healthy", "unavailable", "unconfigured"]


class DependencyStatus(BaseModel):
    """Sanitized status of an external or infrastructure dependency."""

    status: DependencyState
    detail: str


class HealthReport(BaseModel):
    """Liveness status for the application process."""

    status: Literal["healthy"]
    service: str
    environment: str
    trading_mode: str
    live_trading_enabled: bool


class ReadinessReport(BaseModel):
    """Readiness status verifying required runtime dependencies."""

    status: Literal["ready", "not_ready"]
    dependencies: dict[str, DependencyStatus]


def build_health_report(settings: Settings) -> HealthReport:
    """Build sanitized application liveness report."""
    return HealthReport(
        status="healthy",
        service=settings.APP_NAME,
        environment=settings.APP_ENV,
        trading_mode=settings.TRADING_MODE,
        live_trading_enabled=settings.LIVE_TRADING_ENABLED,
    )


def evaluate_readiness(
    settings: Settings,
    db_probe: Callable[[], bool],
) -> ReadinessReport:
    """Verify configured dependencies without exposing credentials or internals."""
    if not settings.is_database_configured:
        return ReadinessReport(
            status="not_ready",
            dependencies={
                "database": DependencyStatus(
                    status="unconfigured",
                    detail="DATABASE_URL is not configured.",
                )
            },
        )

    is_db_up = db_probe()
    if not is_db_up:
        return ReadinessReport(
            status="not_ready",
            dependencies={
                "database": DependencyStatus(
                    status="unavailable",
                    detail="PostgreSQL connection check failed.",
                )
            },
        )

    return ReadinessReport(
        status="ready",
        dependencies={
            "database": DependencyStatus(
                status="healthy",
                detail="PostgreSQL connection verified.",
            )
        },
    )
