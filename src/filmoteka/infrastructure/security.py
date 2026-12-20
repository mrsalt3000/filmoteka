"""ASGI security middleware: CSRF double-submit and response hardening headers."""

from __future__ import annotations

import hmac

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from filmoteka.infrastructure.settings import settings

_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})
_CSRF_EXEMPT_PATHS = frozenset({"/auth/login", "/auth/register", "/auth/csrf"})

_CSP = (
    "default-src 'self'; "
    "img-src 'self' data: https:; "
    "media-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "script-src 'self' 'unsafe-inline'; "
    "frame-ancestors 'none'; "
    "base-uri 'self'; "
    "form-action 'self'"
)

_STATIC_SECURITY_HEADERS: tuple[tuple[bytes, bytes], ...] = (
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"strict-origin-when-cross-origin"),
    (b"permissions-policy", b"camera=(), microphone=(), geolocation=()"),
    (b"content-security-policy", _CSP.encode("latin-1")),
)

_NO_STORE_PREFIXES = ("/auth", "/me", "/admin")


def _cookie_value(scope: Scope, name: str) -> str | None:
    target = name.encode("latin-1")
    for key, value in scope.get("headers", []):
        if key.lower() != b"cookie":
            continue
        for part in value.decode("latin-1").split(";"):
            raw_key, _, raw_value = part.strip().partition("=")
            if raw_key.encode("latin-1") == target:
                return str(raw_value)
    return None


def _has_bearer_auth(scope: Scope) -> bool:
    """True only for a real ``Authorization: Bearer ...`` request header.

    Other Authorization schemes (e.g. Basic from an outer proxy) must not
    disable CSRF checks for a cookie-authenticated browser request.
    """
    for key, value in scope.get("headers", []):
        if key.lower() == b"authorization":
            raw = value.decode("latin-1").strip()
            scheme, _, token = raw.partition(" ")
            return scheme.lower() == "bearer" and bool(token.strip())
    return False


def _path_without_slash(path: str) -> str:
    return path.rstrip("/") or "/"


class CsrfMiddleware:
    """Require a matching X-CSRF-Token for cookie-authenticated unsafe requests.

    Bearer-token clients are exempt (the browser does not attach them
    automatically). Double-submit cookie comparison is intentionally cheap;
    SameSite=Lax on both cookies is the second layer.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not settings.csrf_protection_enabled_effective:
            await self.app(scope, receive, send)
            return

        method = scope.get("method", "").upper()
        path = _path_without_slash(scope.get("path", ""))
        if method in _SAFE_METHODS or path in _CSRF_EXEMPT_PATHS:
            await self.app(scope, receive, send)
            return
        if _has_bearer_auth(scope):
            await self.app(scope, receive, send)
            return

        session_cookie = _cookie_value(scope, settings.session_cookie_name)
        csrf_cookie = _cookie_value(scope, settings.csrf_cookie_name)
        if session_cookie is None and csrf_cookie is None:
            await self.app(scope, receive, send)
            return

        header_value: str | None = None
        for key, value in scope.get("headers", []):
            if key.lower() == b"x-csrf-token":
                header_value = value.decode("latin-1")
                break
        if not csrf_cookie or not header_value or not hmac.compare_digest(
            csrf_cookie.encode("latin-1", errors="replace"),
            header_value.encode("latin-1", errors="replace"),
        ):
            body = b'{"detail":"CSRF token missing or invalid"}'
            await send(
                {
                    "type": "http.response.start",
                    "status": 403,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode("ascii")),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})
            return

        await self.app(scope, receive, send)


class SecurityHeadersMiddleware:
    """Attach baseline security headers and strip the Server header."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        no_store = path.startswith(_NO_STORE_PREFIXES)

        async def _send(message: Message) -> None:
            if message["type"] == "http.response.start":
                raw_headers: list[tuple[bytes, bytes]] = [
                    (k, v)
                    for k, v in message.get("headers", [])
                    if k.lower() != b"server"
                ]
                existing = {k.lower() for k, _ in raw_headers}

                for key, value in _STATIC_SECURITY_HEADERS:
                    if key not in existing:
                        raw_headers.append((key, value))
                if settings.is_production and b"strict-transport-security" not in existing:
                    raw_headers.append(
                        (b"strict-transport-security", b"max-age=15552000")
                    )
                if no_store:
                    raw_headers = [
                        (k, v) for k, v in raw_headers if k.lower() != b"cache-control"
                    ]
                    raw_headers.append((b"cache-control", b"no-store"))
                message["headers"] = raw_headers
            await send(message)

        await self.app(scope, receive, _send)


def allowed_hosts_for_app() -> list[str]:
    return settings.allowed_hosts_list
