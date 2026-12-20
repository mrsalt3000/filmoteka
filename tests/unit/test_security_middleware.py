"""Unit tests for CSRF middleware edge cases at the ASGI level."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from filmoteka.infrastructure.security import CsrfMiddleware
from filmoteka.infrastructure.settings import settings


def _run_csrf(scope_headers: list[tuple[bytes, bytes]]) -> tuple[list[dict[str, Any]], bool]:
    called = {"inner": False}
    sent: list[dict[str, Any]] = []

    async def app(scope: Any, receive: Any, send: Any) -> None:
        called["inner"] = True
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b""}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/me/incognito",
        "headers": scope_headers,
        "scheme": "https",
        "server": ("testserver", 443),
        "client": ("127.0.0.1", 12345),
        "state": {},
    }
    middleware = CsrfMiddleware(app)
    asyncio.run(middleware(scope, receive, send))
    return sent, called["inner"]


class TestCsrfAsgiEdgeCases:
    def test_non_ascii_mismatched_token_returns_403_not_crash(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "csrf_protection_enabled", True)
        monkeypatch.setattr(settings, "environment", "development")
        sent, inner_called = _run_csrf(
            [
                (b"cookie", b"filmoteka_session=raw; filmoteka_csrf=\xe9"),
                (b"x-csrf-token", b"\xff"),
                (b"host", b"testserver"),
            ]
        )
        assert not inner_called
        assert sent[0]["status"] == 403

    def test_non_ascii_matching_token_does_not_crash(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "csrf_protection_enabled", True)
        monkeypatch.setattr(settings, "environment", "development")
        sent, inner_called = _run_csrf(
            [
                (b"cookie", b"filmoteka_session=raw; filmoteka_csrf=\xe9"),
                (b"x-csrf-token", b"\xe9"),
                (b"host", b"testserver"),
            ]
        )
        assert inner_called
        assert sent[0]["status"] == 200

    def test_basic_authorization_does_not_bypass_cookie_csrf(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "csrf_protection_enabled", True)
        monkeypatch.setattr(settings, "environment", "development")
        sent, inner_called = _run_csrf(
            [
                (b"cookie", b"filmoteka_session=raw; filmoteka_csrf=token"),
                (b"authorization", b"Basic dXNlcjpwYXNz"),
                (b"host", b"testserver"),
            ]
        )
        assert not inner_called
        assert sent[0]["status"] == 403

    def test_bearer_authorization_is_exempt(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "csrf_protection_enabled", True)
        monkeypatch.setattr(settings, "environment", "development")
        sent, inner_called = _run_csrf(
            [
                (b"cookie", b"filmoteka_session=raw; filmoteka_csrf=token"),
                (b"authorization", b"Bearer abc"),
                (b"host", b"testserver"),
            ]
        )
        assert inner_called
        assert sent[0]["status"] == 200
