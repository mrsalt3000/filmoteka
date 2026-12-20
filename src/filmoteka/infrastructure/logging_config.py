"""Structured JSON logging configuration with secret redaction."""

from __future__ import annotations

import json
import logging
import re
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qsl

_SENSITIVE_KEY_RE = re.compile(
    r"(?i)(password|passwd|secret|token|api[_-]?key|authorization|cookie|"
    r"credential|dsn|database_url|redis_url)"
)
_KV_SECRET_RE = re.compile(
    r"(?i)\b(password|passwd|secret|token|api[_-]?key|apikey|authorization|cookie)"
    r"(\s*[:=]\s*)([^&\s;,\"']+)"
)
_BEARER_RE = re.compile(r"(?i)Bearer\s+[A-Za-z0-9._~+/=-]+")
_URL_CREDENTIALS_RE = re.compile(
    r"(?i)\b(postgresql(?:\+[a-z0-9]+)?|redis)://[^\s@]+@"
)

REDACTED = "[REDACTED]"


def is_sensitive_key(key: str) -> bool:
    return bool(_SENSITIVE_KEY_RE.search(key))


def redact_text(value: str) -> str:
    """Remove credentials/tokens from free-form log text."""
    text = _BEARER_RE.sub(f"Bearer {REDACTED}", value)
    text = _KV_SECRET_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}{REDACTED}", text)
    text = _URL_CREDENTIALS_RE.sub(lambda m: f"{m.group(1)}://{REDACTED}@", text)
    return text


def redact_mapping(value: Any) -> Any:
    """Recursively redact sensitive keys and text values in structured data."""
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            if is_sensitive_key(str(key)):
                result[str(key)] = REDACTED
            else:
                result[str(key)] = redact_mapping(item)
        return result
    if isinstance(value, (list, tuple)):
        return [redact_mapping(item) for item in value]
    if isinstance(value, str):
        return redact_text(value)
    return value


def sanitize_query_string(query: str) -> str:
    """Return a log-safe query string: sensitive values become [REDACTED]."""
    if not query:
        return ""
    pairs = parse_qsl(query, keep_blank_values=True, errors="replace")
    parts: list[str] = []
    for key, value in pairs:
        safe = REDACTED if is_sensitive_key(key) else redact_text(value)[:200]
        parts.append(f"{key}={safe}")
    return "&".join(parts)


class JsonFormatter(logging.Formatter):
    """Log formatter that outputs JSON records for structured logging.

    Fields: timestamp, level, logger, message, exception (if any).
    Sensitive keys and token-like values are redacted before serialisation.
    """

    def format(self, record: logging.LogRecord) -> str:
        now = datetime.fromtimestamp(record.created, tz=UTC)
        message = redact_text(record.getMessage())
        log_entry: dict[str, object] = {
            "timestamp": now.isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": message,
        }
        if record.exc_info and record.exc_info[0] is not None:
            log_entry["exception"] = redact_text(self.formatException(record.exc_info))
        if hasattr(record, "extra_fields"):
            extra = redact_mapping(record.extra_fields)
            if isinstance(extra, dict):
                log_entry.update(extra)
        return json.dumps(log_entry, default=str, ensure_ascii=False)


def setup_json_logging(level: str = "INFO") -> None:
    """Configure the root logger and uvicorn loggers to use JSON format.

    Call once at application startup.
    """
    formatter = JsonFormatter()

    # Root handler
    handler = logging.StreamHandler()
    handler.setFormatter(formatter)

    root_logger = logging.getLogger()
    root_logger.setLevel(level)
    # Remove any existing handlers and add our JSON handler
    for h in root_logger.handlers[:]:
        root_logger.removeHandler(h)
    root_logger.addHandler(handler)

    # Ensure uvicorn loggers also use JSON
    for name in ("uvicorn", "uvicorn.access", "uvicorn.error"):
        uvicorn_logger = logging.getLogger(name)
        uvicorn_logger.handlers[:] = [handler]
        uvicorn_logger.propagate = False
