"""End-to-end backend application lifecycle tests."""

from fastapi.testclient import TestClient

from backend.api.main import create_app
from backend.core.config import Settings


def test_end_to_end_app_lifecycle_and_production_docs_hardening() -> None:
    """Production mode disables OpenAPI docs while preserving health/ready endpoints."""
    prod_settings = Settings(
        _env_file=None,
        APP_ENV="production",
        CORS_ORIGINS=["http://localhost:3000"],
        DATABASE_URL=None,
    )
    app = create_app(prod_settings)

    with TestClient(app) as client:
        health_resp = client.get("/api/v1/health")
        ready_resp = client.get("/api/v1/ready")
        docs_resp = client.get("/docs")

    assert health_resp.status_code == 200
    assert health_resp.json()["data"]["environment"] == "production"
    assert ready_resp.status_code == 503
    assert docs_resp.status_code == 404
