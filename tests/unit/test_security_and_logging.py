"""Unit tests for request ID sanitization, log redaction, and safe HTTP error handling."""

import json
import logging
from pathlib import Path
import shutil
import subprocess

from fastapi import HTTPException
from fastapi.testclient import TestClient
import pytest

from backend.api.main import create_app, resolve_request_id
from backend.core.config import Settings
from backend.monitoring.logging import StructuredJsonFormatter, sanitize_sensitive_text


def test_resolve_request_id_accepts_safe_identifiers() -> None:
    """Alphanumeric, dot, underscore, and hyphen IDs up to 64 chars are preserved."""
    assert resolve_request_id("req-2026_12.alpha") == "req-2026_12.alpha"


@pytest.mark.parametrize(
    "unsafe_header",
    [
        None,
        "",
        "   ",
        "bad header with spaces",
        "header\ninjected",
        "<script>alert(1)</script>",
        "a" * 65,
    ],
)
def test_resolve_request_id_rejects_unsafe_headers(unsafe_header: str | None) -> None:
    """Unsafe or oversized X-Request-ID headers are replaced by a fresh 32-char hex UUID."""
    resolved = resolve_request_id(unsafe_header)
    assert len(resolved) == 32
    int(resolved, 16)


def test_http_middleware_replaces_unsafe_request_id_header() -> None:
    """HTTP responses never reflect unvalidated X-Request-ID headers."""
    app = create_app(Settings(_env_file=None, APP_ENV="test"))
    with TestClient(app) as client:
        response = client.get("/api/v1/health", headers={"X-Request-ID": "bad <header> value"})

    assert response.status_code == 200
    returned_id = response.headers["X-Request-ID"]
    assert returned_id != "bad <header> value"
    assert len(returned_id) == 32
    assert response.json()["meta"]["request_id"] == returned_id


def test_sanitize_sensitive_text_masks_dsn_bearer_and_kv_secrets() -> None:
    """Log sanitizer masks DB DSN passwords, Bearer tokens, and secret assignments."""
    raw = (
        "Failed connecting postgresql+psycopg://quant_user:MySecretPw!@127.0.0.1:5432/"
        "quant_trading with Authorization: Bearer abc.def.ghi and password=top_secret"
    )
    sanitized = sanitize_sensitive_text(raw)
    assert "MySecretPw!" not in sanitized
    assert "abc.def.ghi" not in sanitized
    assert "top_secret" not in sanitized
    assert "postgresql+psycopg://quant_user:***@127.0.0.1:5432/quant_trading" in sanitized


def test_structured_json_formatter_redacts_extra_and_traceback() -> None:
    """JSON formatter redacts credentials in message, extra fields, and exception info."""
    formatter = StructuredJsonFormatter()
    try:
        raise RuntimeError("postgresql+psycopg://user:super_secret_99@localhost:5432/db")
    except RuntimeError as exc:
        record = logging.LogRecord(
            name="test.logger",
            level=logging.ERROR,
            pathname=__file__,
            lineno=1,
            msg="Connection error for postgresql+psycopg://user:super_secret_99@localhost:5432/db",
            args=(),
            exc_info=(type(exc), exc, exc.__traceback__),
        )
        record.dsn_note = "token=hidden_token_value"

    formatted = formatter.format(record)
    assert "super_secret_99" not in formatted
    assert "hidden_token_value" not in formatted
    parsed = json.loads(formatted)
    assert "***" in parsed["message"]
    assert "***" in parsed["exception"]
    assert parsed["dsn_note"] == "token=***"


def test_5xx_http_exception_does_not_leak_internal_detail() -> None:
    """HTTPException with status >= 500 masks detail message from API callers."""
    app = create_app(Settings(_env_file=None, APP_ENV="test"))

    @app.get("/api/v1/_test-502")
    async def trigger_502() -> None:
        raise HTTPException(status_code=502, detail="internal upstream socket secret")

    with TestClient(app) as client:
        response = client.get("/api/v1/_test-502")

    assert response.status_code == 502
    assert "internal upstream socket secret" not in response.text
    assert response.json()["error"]["message"] == "An internal server error occurred."


def test_no_env_or_dump_files_exist_in_repository_root() -> None:
    """Verify no .env, dump, or key secrets are Git-tracked and no dumps clutter repo root."""
    repo_root = Path(__file__).resolve().parents[2]
    assert list(repo_root.glob("*.dump")) == []

    gitignore = (repo_root / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert ".env" in gitignore
    assert "*.dump" in gitignore

    if (repo_root / ".git").exists():
        git_exe = shutil.which("git")
        assert git_exe is not None
        tracked = subprocess.run(  # noqa: S603
            [git_exe, "ls-files"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.splitlines()
        forbidden = [
            path
            for path in tracked
            if Path(path).name == ".env"
            or (Path(path).name.startswith(".env.") and Path(path).name != ".env.example")
            or path.endswith((".dump", ".pem", ".key"))
        ]
        assert forbidden == []
