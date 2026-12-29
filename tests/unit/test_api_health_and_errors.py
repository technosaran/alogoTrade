"""Unit tests for FastAPI health, readiness, CORS, and safe error handling."""

from fastapi.testclient import TestClient

from backend.api.main import create_app
from backend.core.config import Settings


def test_health_endpoint_returns_standard_envelope_and_security_headers() -> None:
    """GET /api/v1/health reports healthy liveness without exposing secrets."""
    settings = Settings(_env_file=None, APP_ENV="test")
    app = create_app(settings)

    with TestClient(app) as client:
        response = client.get("/api/v1/health", headers={"X-Request-ID": "req-health-1"})

    assert response.status_code == 200
    assert response.headers["X-Request-ID"] == "req-health-1"
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["X-Frame-Options"] == "DENY"

    body = response.json()
    assert body["success"] is True
    assert body["error"] is None
    assert body["meta"]["request_id"] == "req-health-1"
    assert body["data"] == {
        "status": "healthy",
        "service": "personal-quant-trading-system",
        "environment": "test",
        "trading_mode": "disabled",
        "live_trading_enabled": False,
    }


def test_readiness_endpoint_returns_503_when_database_unconfigured() -> None:
    """GET /api/v1/ready reports 503 when DATABASE_URL is not configured."""
    settings = Settings(_env_file=None, APP_ENV="test", DATABASE_URL=None)
    app = create_app(settings)

    with TestClient(app) as client:
        response = client.get("/api/v1/ready")

    assert response.status_code == 503
    body = response.json()
    assert body["success"] is False
    assert body["error"]["code"] == "DEPENDENCY_NOT_READY"
    assert body["data"]["status"] == "not_ready"
    assert body["data"]["dependencies"]["database"]["status"] == "unconfigured"


def test_readiness_endpoint_returns_200_when_database_probe_succeeds() -> None:
    """GET /api/v1/ready returns 200 when configured PostgreSQL check succeeds."""
    settings = Settings(
        _env_file=None,
        APP_ENV="test",
        DATABASE_URL="postgresql+psycopg://quant_user:secret_pass@127.0.0.1:5432/quant_trading",
    )
    app = create_app(settings)

    with TestClient(app) as client:
        app.state.db_manager.check_connectivity = lambda: True
        response = client.get("/api/v1/ready")

    assert response.status_code == 200
    body = response.json()
    assert body["success"] is True
    assert body["data"]["status"] == "ready"
    assert body["data"]["dependencies"]["database"]["status"] == "healthy"


def test_readiness_endpoint_returns_503_without_leaking_credentials() -> None:
    """GET /api/v1/ready returns 503 on DB failure and never exposes DSN secrets."""
    secret_pw = "ultra_secret_password_123"
    settings = Settings(
        _env_file=None,
        APP_ENV="test",
        DATABASE_URL=f"postgresql+psycopg://quant_user:{secret_pw}@127.0.0.1:5432/quant_trading",
    )
    app = create_app(settings)

    with TestClient(app) as client:
        app.state.db_manager.check_connectivity = lambda: False
        response = client.get("/api/v1/ready")

    assert response.status_code == 503
    assert secret_pw not in response.text
    body = response.json()
    assert body["success"] is False
    assert body["data"]["dependencies"]["database"]["status"] == "unavailable"


def test_unknown_route_returns_standardized_404_error() -> None:
    """Missing endpoints return sanitized ApiResponse error payloads."""
    app = create_app(Settings(_env_file=None, APP_ENV="test"))

    with TestClient(app) as client:
        response = client.get("/api/v1/does-not-exist")

    assert response.status_code == 404
    body = response.json()
    assert body["success"] is False
    assert body["data"] is None
    assert body["error"]["code"] == "HTTP_404"


def test_unhandled_exception_does_not_leak_stack_trace() -> None:
    """Unexpected server exceptions return generic 500 response without tracebacks."""
    app = create_app(Settings(_env_file=None, APP_ENV="test"))

    @app.get("/api/v1/_test-boom")
    async def trigger_boom() -> None:
        raise RuntimeError("sensitive internal connection detail")

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/api/v1/_test-boom")

    assert response.status_code == 500
    assert "sensitive internal connection detail" not in response.text
    assert "Traceback" not in response.text
    body = response.json()
    assert body["success"] is False
    assert body["error"]["code"] == "INTERNAL_SERVER_ERROR"
    assert body["error"]["message"] == "An internal server error occurred."


def test_cors_restricts_origins_to_configured_allowlist() -> None:
    """CORS allows configured local frontend origin and omits unlisted origins."""
    app = create_app(
        Settings(
            _env_file=None,
            APP_ENV="test",
            CORS_ORIGINS=["http://localhost:3000"],
        )
    )

    with TestClient(app) as client:
        allowed = client.get("/api/v1/health", headers={"Origin": "http://localhost:3000"})
        blocked = client.get("/api/v1/health", headers={"Origin": "https://untrusted.example"})

    assert allowed.headers.get("access-control-allow-origin") == "http://localhost:3000"
    assert "access-control-allow-origin" not in blocked.headers


def test_db_session_commits_and_closes_before_http_response_is_sent() -> None:
    """DbSession must commit before response serialization so subsequent GETs never see stale DB."""
    from backend.api.deps import DbSession

    events: list[str] = []

    class _FakeSession:
        def commit(self) -> None:
            events.append("commit")

        def rollback(self) -> None:
            events.append("rollback")

        def close(self) -> None:
            events.append("close")

    class _FakeFactory:
        def __call__(self) -> _FakeSession:
            events.append("open")
            return _FakeSession()

    app = create_app(
        Settings(
            _env_file=None,
            APP_ENV="test",
            DATABASE_URL="postgresql+psycopg://quant_user:pw@127.0.0.1:5432/quant_trading",
        )
    )

    @app.get("/api/v1/_test-db-scope")
    def _route(session: DbSession) -> dict[str, bool]:
        events.append("route")
        return {"ok": True}

    @app.middleware("http")
    async def _probe_after_call_next(request, call_next):  # type: ignore[no-untyped-def]
        resp = await call_next(request)
        if request.url.path == "/api/v1/_test-db-scope":
            events.append("http_send")
        return resp

    with TestClient(app) as client:
        app.state.db_manager.get_session_factory = lambda: _FakeFactory()
        res = client.get("/api/v1/_test-db-scope")

    assert res.status_code == 200
    assert events == ["open", "route", "commit", "close", "http_send"]


def test_db_session_commit_failure_returns_500_before_sending_200() -> None:
    """If session.commit() fails at teardown, client receives 500 rather than false 200 OK."""
    from backend.api.deps import DbSession

    class _FailingCommitSession:
        def commit(self) -> None:
            raise RuntimeError("deferred commit failure")

        def rollback(self) -> None:
            pass

        def close(self) -> None:
            pass

    app = create_app(
        Settings(
            _env_file=None,
            APP_ENV="test",
            DATABASE_URL="postgresql+psycopg://quant_user:pw@127.0.0.1:5432/quant_trading",
        )
    )

    @app.get("/api/v1/_test-db-commit-fail")
    def _route(session: DbSession) -> dict[str, bool]:
        return {"ok": True}

    with TestClient(app, raise_server_exceptions=False) as client:
        app.state.db_manager.get_session_factory = lambda: lambda: _FailingCommitSession()
        res = client.get("/api/v1/_test-db-commit-fail")

    assert res.status_code == 500
    assert "deferred commit failure" not in res.text


def test_operational_error_returns_503_with_cors_headers() -> None:
    """SQLAlchemy OperationalError returns sanitized 503 JSON inside CORSMiddleware."""
    from sqlalchemy.exc import OperationalError

    app = create_app(
        Settings(
            _env_file=None,
            APP_ENV="test",
            CORS_ORIGINS=["http://127.0.0.1:3000"],
        )
    )

    @app.get("/api/v1/_test-db-down")
    def _route() -> dict[str, bool]:
        raise OperationalError("SELECT 1", {}, OSError("connection refused"))

    with TestClient(app) as client:
        res = client.get(
            "/api/v1/_test-db-down",
            headers={"Origin": "http://127.0.0.1:3000"},
        )

    assert res.status_code == 503
    assert res.headers.get("access-control-allow-origin") == "http://127.0.0.1:3000"
    body = res.json()
    assert body["success"] is False
    assert body["error"]["code"] == "DEPENDENCY_UNAVAILABLE"
    assert "connection refused" not in res.text
