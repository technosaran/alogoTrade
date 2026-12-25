"""Centralized structured JSON logging configuration with credential redaction."""

from datetime import UTC, datetime
import json
import logging
import re
import sys
from typing import Any

_STANDARD_RECORD_ATTRS = frozenset(
    {
        "args",
        "asctime",
        "created",
        "exc_info",
        "exc_text",
        "filename",
        "funcName",
        "levelname",
        "levelno",
        "lineno",
        "module",
        "msecs",
        "message",
        "msg",
        "name",
        "pathname",
        "process",
        "processName",
        "relativeCreated",
        "stack_info",
        "thread",
        "threadName",
        "taskName",
    }
)

_DSN_CREDENTIAL_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://[^:/\s]+:)([^@\s]+)(@)")
_BEARER_TOKEN_RE = re.compile(r"(Bearer\s+)([A-Za-z0-9._~+/=-]+)", re.IGNORECASE)
_KV_SECRET_RE = re.compile(
    r"""((?:["']?(?:password|passwd|secret|api_key|token)["']?)\s*[=:]\s*)(?:'[^']*'|\"[^\"]*\"|[^\s,;'\"]+)""",
    re.IGNORECASE,
)


def sanitize_sensitive_text(text: str) -> str:
    """Mask database passwords, bearer tokens, and secret key-value pairs in log strings."""
    redacted = _DSN_CREDENTIAL_RE.sub(r"\1***\3", text)
    redacted = _BEARER_TOKEN_RE.sub(r"\1***", redacted)
    return _KV_SECRET_RE.sub(r"\1***", redacted)


class StructuredJsonFormatter(logging.Formatter):
    """Formats Python log records as single-line JSON objects with redaction."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": sanitize_sensitive_text(record.getMessage()),
        }

        for key, value in record.__dict__.items():
            if key not in _STANDARD_RECORD_ATTRS and not key.startswith("_"):
                if isinstance(value, str):
                    payload[key] = sanitize_sensitive_text(value)
                else:
                    payload[key] = value

        if record.exc_info:
            payload["exception"] = sanitize_sensitive_text(self.formatException(record.exc_info))

        return json.dumps(payload, default=str)


def configure_logging(log_level: str = "INFO") -> None:
    """Configure root and framework loggers with structured JSON output."""
    numeric_level = getattr(logging, log_level.upper(), logging.INFO)
    handler = logging.StreamHandler(stream=sys.stdout)
    handler.setFormatter(StructuredJsonFormatter())

    root_logger = logging.getLogger()
    root_logger.handlers.clear()
    root_logger.setLevel(numeric_level)
    root_logger.addHandler(handler)

    for logger_name in ("uvicorn", "uvicorn.error", "uvicorn.access", "sqlalchemy.engine"):
        framework_logger = logging.getLogger(logger_name)
        framework_logger.handlers.clear()
        framework_logger.propagate = True
