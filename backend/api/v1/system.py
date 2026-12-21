"""System health and dependency readiness endpoints."""

from fastapi import APIRouter, Request, status
from fastapi.responses import JSONResponse

from backend.core.config import Settings
from backend.core.responses import ApiResponse, ErrorDetail, ResponseMeta, build_success_response
from backend.monitoring.health import (
    HealthReport,
    ReadinessReport,
    build_health_report,
    evaluate_readiness,
)
from backend.storage.database import DatabaseManager

router = APIRouter()


@router.get(
    "/health",
    response_model=ApiResponse[HealthReport],
    status_code=status.HTTP_200_OK,
    summary="Application liveness check",
)
async def get_health(request: Request) -> ApiResponse[HealthReport]:
    """Return application liveness without checking downstream dependencies."""
    settings: Settings = request.app.state.settings
    request_id = getattr(request.state, "request_id", "unknown")
    report = build_health_report(settings)
    return build_success_response(
        data=report,
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.get(
    "/ready",
    response_model=ApiResponse[ReadinessReport],
    status_code=status.HTTP_200_OK,
    responses={
        status.HTTP_503_SERVICE_UNAVAILABLE: {
            "model": ApiResponse[ReadinessReport],
            "description": "One or more required dependencies are unconfigured or unavailable.",
        }
    },
    summary="Application dependency readiness check",
)
async def get_readiness(request: Request) -> JSONResponse:
    """Verify configured runtime dependencies (e.g., PostgreSQL) safely."""
    settings: Settings = request.app.state.settings
    db_manager: DatabaseManager = request.app.state.db_manager
    request_id = getattr(request.state, "request_id", "unknown")

    report = evaluate_readiness(settings, db_manager.check_connectivity)
    if report.status == "ready":
        payload = build_success_response(
            data=report,
            request_id=request_id,
            version=settings.APP_VERSION,
        )
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=payload.model_dump(mode="json"),
        )

    not_ready_payload = ApiResponse[ReadinessReport](
        success=False,
        data=report,
        error=ErrorDetail(
            code="DEPENDENCY_NOT_READY",
            message="One or more required dependencies are not ready.",
        ),
        meta=ResponseMeta(request_id=request_id, version=settings.APP_VERSION),
    )
    return JSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        content=not_ready_payload.model_dump(mode="json"),
    )
