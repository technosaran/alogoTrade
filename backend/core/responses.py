"""Standardized API response envelope models."""

from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, Field


class ResponseMeta(BaseModel):
    """Metadata attached to every API response."""

    request_id: str
    timestamp: datetime = Field(default_factory=lambda: datetime.now(UTC))
    version: str


class ErrorDetail(BaseModel):
    """Sanitized error payload returned to API callers."""

    code: str
    message: str
    details: list[dict[str, Any]] | None = None


class ApiResponse[T](BaseModel):
    """Uniform response envelope across all backend endpoints."""

    success: bool
    data: T | None = None
    error: ErrorDetail | None = None
    meta: ResponseMeta


def build_success_response[T](
    *,
    data: T,
    request_id: str,
    version: str,
) -> ApiResponse[T]:
    """Build a standardized successful API response."""
    return ApiResponse[T](
        success=True,
        data=data,
        error=None,
        meta=ResponseMeta(request_id=request_id, version=version),
    )


def build_error_response(
    *,
    code: str,
    message: str,
    request_id: str,
    version: str,
    details: list[dict[str, Any]] | None = None,
) -> ApiResponse[None]:
    """Build a standardized error API response without leaking internal details."""
    return ApiResponse[None](
        success=False,
        data=None,
        error=ErrorDetail(code=code, message=message, details=details),
        meta=ResponseMeta(request_id=request_id, version=version),
    )
