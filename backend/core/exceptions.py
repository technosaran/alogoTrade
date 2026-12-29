"""Domain exceptions and global FastAPI exception handlers."""

import logging
from typing import Any

from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import InterfaceError, OperationalError
from starlette.exceptions import HTTPException as StarletteHTTPException

from backend.core.money import MonetaryError
from backend.core.responses import build_error_response

logger = logging.getLogger(__name__)


class AppError(Exception):
    """Base application error mapped to a safe HTTP status code and error code."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "APPLICATION_ERROR",
        status_code: int = status.HTTP_500_INTERNAL_SERVER_ERROR,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.status_code = status_code


class ConfigurationError(AppError):
    """Raised when required application configuration is invalid or missing."""

    def __init__(self, message: str) -> None:
        super().__init__(
            message,
            code="CONFIGURATION_ERROR",
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )


class DependencyUnavailableError(AppError):
    """Raised when a required downstream dependency is unavailable."""

    def __init__(self, message: str) -> None:
        super().__init__(
            message,
            code="DEPENDENCY_UNAVAILABLE",
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        )


class DomainValidationError(AppError):
    """Raised when a domain invariant or financial rule fails."""

    def __init__(self, message: str, *, code: str = "DOMAIN_VALIDATION_ERROR") -> None:
        super().__init__(
            message,
            code=code,
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        )


class ResourceNotFoundError(AppError):
    """Raised when a requested domain entity does not exist."""

    def __init__(self, message: str) -> None:
        super().__init__(
            message,
            code="RESOURCE_NOT_FOUND",
            status_code=status.HTTP_404_NOT_FOUND,
        )


class ConflictError(AppError):
    """Raised on duplicate unique resource or idempotency payload mismatch."""

    def __init__(self, message: str, *, code: str = "CONFLICT") -> None:
        super().__init__(
            message,
            code=code,
            status_code=status.HTTP_409_CONFLICT,
        )


class LiveTradingDisabledError(AppError):
    """Raised whenever live execution or broker connectivity is attempted."""

    def __init__(self, message: str = "Live trading is disabled in Phase 1.") -> None:
        super().__init__(
            message,
            code="LIVE_TRADING_DISABLED",
            status_code=status.HTTP_403_FORBIDDEN,
        )


class AuthorizationError(AppError):
    """Raised when an operation lacks required reviewer authorization."""

    def __init__(
        self, message: str = "Reviewer authorization is required for this action."
    ) -> None:
        super().__init__(
            message,
            code="AUTHORIZATION_REQUIRED",
            status_code=status.HTTP_403_FORBIDDEN,
        )


def _request_context(request: Request) -> tuple[str, str]:
    request_id = getattr(request.state, "request_id", "unknown")
    version = getattr(request.app.state, "app_version", "0.1.0")
    return request_id, version


def register_exception_handlers(app: FastAPI) -> None:
    """Register global exception handlers that prevent leaking internal state."""

    @app.exception_handler(AppError)
    async def handle_app_error(request: Request, exc: AppError) -> JSONResponse:
        request_id, version = _request_context(request)
        logger.warning(
            "Application error handled",
            extra={
                "request_id": request_id,
                "error_code": exc.code,
                "status_code": exc.status_code,
            },
        )
        payload = build_error_response(
            code=exc.code,
            message=exc.message,
            request_id=request_id,
            version=version,
        )
        return JSONResponse(status_code=exc.status_code, content=payload.model_dump(mode="json"))

    @app.exception_handler(MonetaryError)
    async def handle_monetary_error(request: Request, exc: MonetaryError) -> JSONResponse:
        request_id, version = _request_context(request)
        payload = build_error_response(
            code="MONETARY_VALIDATION_ERROR",
            message=str(exc),
            request_id=request_id,
            version=version,
        )
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content=payload.model_dump(mode="json"),
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        request_id, version = _request_context(request)
        sanitized_errors: list[dict[str, Any]] = [
            {
                "loc": [str(part) for part in err.get("loc", ())],
                "msg": str(err.get("msg", "Invalid value")),
                "type": str(err.get("type", "validation_error")),
            }
            for err in exc.errors()
        ]
        payload = build_error_response(
            code="VALIDATION_ERROR",
            message="Request validation failed.",
            details=sanitized_errors,
            request_id=request_id,
            version=version,
        )
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content=payload.model_dump(mode="json"),
        )

    @app.exception_handler(OperationalError)
    @app.exception_handler(InterfaceError)
    async def handle_db_unavailable(request: Request, exc: Exception) -> JSONResponse:
        request_id, version = _request_context(request)
        logger.warning(
            "Database dependency unavailable",
            extra={
                "request_id": request_id,
                "error_type": type(exc).__name__,
                "path": request.url.path,
            },
        )
        payload = build_error_response(
            code="DEPENDENCY_UNAVAILABLE",
            message="PostgreSQL database is unconfigured or unavailable.",
            request_id=request_id,
            version=version,
        )
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content=payload.model_dump(mode="json"),
        )

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_exception(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        request_id, version = _request_context(request)
        safe_message = (
            "An internal server error occurred."
            if exc.status_code >= status.HTTP_500_INTERNAL_SERVER_ERROR
            else (str(exc.detail) if exc.detail else "HTTP request error.")
        )
        payload = build_error_response(
            code=f"HTTP_{exc.status_code}",
            message=safe_message,
            request_id=request_id,
            version=version,
        )
        return JSONResponse(status_code=exc.status_code, content=payload.model_dump(mode="json"))

    @app.exception_handler(Exception)
    async def handle_unexpected_exception(request: Request, exc: Exception) -> JSONResponse:
        request_id, version = _request_context(request)
        logger.exception(
            "Unhandled server exception",
            extra={"request_id": request_id, "path": request.url.path},
        )
        payload = build_error_response(
            code="INTERNAL_SERVER_ERROR",
            message="An internal server error occurred.",
            request_id=request_id,
            version=version,
        )
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content=payload.model_dump(mode="json"),
        )
