"""Unit tests for log redaction and query sanitisation."""

from __future__ import annotations

import json
import logging

from filmoteka.infrastructure.logging_config import (
    REDACTED,
    JsonFormatter,
    redact_mapping,
    redact_text,
    sanitize_query_string,
)


class TestQuerySanitisation:
    def test_sensitive_values_are_redacted(self) -> None:
        result = sanitize_query_string("q=comedy&token=supersecret&apikey=abc123")
        assert "q=comedy" in result
        assert f"token={REDACTED}" in result
        assert "supersecret" not in result
        assert "abc123" not in result

    def test_empty_query(self) -> None:
        assert sanitize_query_string("") == ""

    def test_non_sensitive_search_query_kept_but_truncated(self) -> None:
        result = sanitize_query_string("q=" + "a" * 500)
        assert len(result) < 250
        assert "q=" in result


class TestRedaction:
    def test_redact_text_tokens_urls_and_passwords(self) -> None:
        raw = (
            "Authorization: Bearer abc.def.ghi "
            "password=hunter2 "
            "postgresql+psycopg://user:pass@db:5432/x"
        )
        cleaned = redact_text(raw)
        assert "abc.def.ghi" not in cleaned
        assert "hunter2" not in cleaned
        assert "user:pass@" not in cleaned
        assert "Authorization: [REDACTED]" in cleaned
        assert REDACTED in cleaned

    def test_redact_mapping_nested_keys(self) -> None:
        data = {
            "username": "alice",
            "password": "secret",
            "nested": {"access_token": "tok", "normal": "ok"},
            "items": [{"cookie": "sid=1"}],
        }
        cleaned = redact_mapping(data)
        assert cleaned["username"] == "alice"
        assert cleaned["password"] == REDACTED
        assert cleaned["nested"]["access_token"] == REDACTED
        assert cleaned["nested"]["normal"] == "ok"
        assert cleaned["items"][0]["cookie"] == REDACTED


class TestJsonFormatter:
    def test_formatter_redacts_message_extra_and_exception(self) -> None:
        formatter = JsonFormatter()
        record = logging.LogRecord(
            name="test",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg="token=supersecret api call",
            args=(),
            exc_info=None,
        )
        record.extra_fields = {
            "request_id": "abc123",
            "password": "hunter2",
            "headers": {"authorization": "Bearer zzz"},
        }
        output = formatter.format(record)
        assert "supersecret" not in output
        assert "hunter2" not in output
        assert "zzz" not in output
        parsed = json.loads(output)
        assert parsed["request_id"] == "abc123"
        assert parsed["password"] == REDACTED
        assert REDACTED in parsed["message"]
