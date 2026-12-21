"""FastAPI application factory, middleware, and lifespan management."""

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
import logging
import uuid

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware

from backend.api.v1.router import api_v1_router
from backend.core.config import Settings, get_settings
from backend.core.exceptions import register_exception_handlers
from backend.monitoring.logging import configure_logging
from backend.storage.database import DatabaseManager

logger = logging.getLogger(__name__)


def create_app(settings: Settings | None = None) -> FastAPI:
    """Create and configure a FastAPI application instance."""
    resolved_settings = settings or get_settings()
    configure_logging(resolved_settings.LOG_LEVEL)

    @asynccontextmanager
    async def lifespan(fastapi_app: FastAPI) -> AsyncIterator[None]:
        db_manager = DatabaseManager(resolved_settings)
        fastapi_app.state.settings = resolved_settings
        fastapi_app.state.app_version = resolved_settings.APP_VERSION
        fastapi_app.state.db_manager = db_manager
        logger.info(
            "Application startup complete",
            extra={
                "app_name": resolved_settings.APP_NAME,
                "environment": resolved_settings.APP_ENV,
                "trading_mode": resolved_settings.TRADING_MODE,
                "database_configured": resolved_settings.is_database_configured,
            },
        )
        try:
            yield
        finally:
            db_manager.dispose()
            logger.info("Application shutdown complete")

    fastapi_app = FastAPI(
        title=resolved_settings.APP_NAME,
        version=resolved_settings.APP_VERSION,
        docs_url="/docs" if resolved_settings.APP_ENV != "production" else None,
        redoc_url="/redoc" if resolved_settings.APP_ENV != "production" else None,
        openapi_url="/openapi.json" if resolved_settings.APP_ENV != "production" else None,
        lifespan=lifespan,
    )

    fastapi_app.state.settings = resolved_settings
    fastapi_app.state.app_version = resolved_settings.APP_VERSION

    fastapi_app.add_middleware(
        CORSMiddleware,
        allow_origins=resolved_settings.CORS_ORIGINS,
        allow_credentials=False,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-Request-ID"],
    )

    @fastapi_app.middleware("http")
    async def attach_request_context_and_security_headers(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        incoming_id = request.headers.get("X-Request-ID", "").strip()
        request_id = incoming_id if incoming_id and len(incoming_id) <= 64 else uuid.uuid4().hex
        request.state.request_id = request_id

        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    register_exception_handlers(fastapi_app)
    fastapi_app.include_router(api_v1_router, prefix=resolved_settings.API_V1_PREFIX)
    return fastapi_app


app = create_app()
