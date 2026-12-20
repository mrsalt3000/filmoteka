import logging
import time as _time
import uuid
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.orm import Session
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from filmoteka.api.admin import router as admin_router
from filmoteka.api.auth import router as auth_router
from filmoteka.api.catalog import router as catalog_router
from filmoteka.api.health import router as health_router
from filmoteka.api.media import router as media_router
from filmoteka.api.posters import router as posters_router
from filmoteka.api.series import router as series_router
from filmoteka.api.users import router as users_router
from filmoteka.domain.access.models import User
from filmoteka.domain.access.policy import password_policy_error
from filmoteka.domain.access.service import hash_password
from filmoteka.domain.tasks import (
    models as _tasks_models,  # noqa: F401 — register models for Alembic
)
from filmoteka.infrastructure.audit import audit_event
from filmoteka.infrastructure.database import SessionLocal
from filmoteka.infrastructure.library_config import load_library_config
from filmoteka.infrastructure.logging_config import (
    sanitize_query_string,
    setup_json_logging,
)
from filmoteka.infrastructure.security import (
    CsrfMiddleware,
    SecurityHeadersMiddleware,
)
from filmoteka.infrastructure.settings import settings

# ── Structured JSON logging ────────────────────────────────────
setup_json_logging("INFO")


class RequestLogMiddleware:
    """ASGI middleware that logs HTTP requests as JSON."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(
        self, scope: Scope, receive: Receive, send: Send
    ) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        start = _time.time()
        response_status = [200]
        request_id = uuid.uuid4().hex
        state = scope.setdefault("state", {})
        state["request_id"] = request_id

        async def _send(message: Message) -> None:
            if message["type"] == "http.response.start":
                response_status[0] = message["status"]
                headers = list(message.get("headers", []))
                headers.append((b"x-request-id", request_id.encode("ascii")))
                message["headers"] = headers
            await send(message)

        try:
            await self.app(scope, receive, _send)
        except Exception:
            _log_request(scope, 500, start, request_id)
            raise

        _log_request(scope, response_status[0], start, request_id)


def _log_request(
    scope: Scope, status: int, start: float, request_id: str
) -> None:
    duration = _time.time() - start
    method = scope.get("method", "?")
    path = scope.get("path", "?")
    raw_query = scope.get("query_string", b"").decode("latin-1", errors="replace")
    query = sanitize_query_string(raw_query)
    full_path = f"{path}?{query}" if query else path
    client = scope.get("client")
    client_ip = client[0] if client else None
    actor_id = (scope.get("state") or {}).get("user_id")
    logger = logging.getLogger("filmoteka.access")
    logger.info(
        "request",
        extra={
            "extra_fields": {
                "request_id": request_id,
                "method": method,
                "path": full_path,
                "status": status,
                "duration_ms": round(duration * 1000, 1),
                "client_ip": client_ip,
                "actor_id": actor_id,
            }
        },
    )


def seed_dev_admin() -> None:
    """Create default admin user ``mrsalt3000`` / ``dev`` if not present.

    Intended for local development — idempotent, safe to call on every startup.
    Never runs in production: the dev password must not exist on a public host.
    """
    if settings.is_production:
        return
    db = SessionLocal()
    try:
        existing = db.query(User).filter(User.username == "mrsalt3000").first()
        if existing is not None:
            return

        user = User(
            username="mrsalt3000",
            hashed_password=hash_password("dev"),
            role="admin",
        )
        db.add(user)
        db.commit()
    finally:
        db.close()


def ensure_bootstrap_admin(db: Session) -> User | None:
    """Create the first production administrator from bootstrap secrets.

    Only runs when the database has no users at all. Missing or weak
    bootstrap credentials fail startup loudly instead of leaving an
    unusable production instance.
    """
    if not settings.is_production:
        return None
    if db.query(User).first() is not None:
        return None

    username = (settings.bootstrap_admin_username or "").strip()
    password = settings.bootstrap_admin_password or ""
    if not username or not password:
        raise RuntimeError(
            "Production database has no users. Set BOOTSTRAP_ADMIN_USERNAME "
            "and BOOTSTRAP_ADMIN_PASSWORD_FILE to create the first administrator."
        )
    error = password_policy_error(password)
    if error is not None:
        raise RuntimeError(f"BOOTSTRAP_ADMIN_PASSWORD rejected: {error}")

    user = User(
        username=username,
        hashed_password=hash_password(password),
        role="admin",
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    audit_event(
        "bootstrap_admin",
        "create_admin",
        actor_id=user.id,
        target_type="user",
        target_id=user.id,
        details={"username": user.username},
    )
    return user


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Load library config and bootstrap/seed the initial administrator."""

    spec_path = settings.library_spec_path
    if not spec_path.is_absolute():
        spec_path = Path.cwd() / spec_path

    config = load_library_config(spec_path)
    config = config.with_overrides(
        downloads_root=settings.downloads_root,
        library_root=settings.library_root,
    )
    app.state.library_config = config

    if settings.is_production:
        db = SessionLocal()
        try:
            ensure_bootstrap_admin(db)
        finally:
            db.close()
    else:
        seed_dev_admin()

    yield


_RESERVED_SPA_PREFIXES = (
    "api/",
    "auth/",
    "admin/",
    "films",
    "series",
    "media/",
    "posters/",
    "me/",
    "health",
    "docs",
    "redoc",
    "openapi.json",
)


def create_app() -> FastAPI:
    docs_enabled = settings.docs_enabled_effective
    app = FastAPI(
        title="Filmoteka",
        version=settings.version,
        lifespan=_lifespan,
        docs_url="/docs" if docs_enabled else None,
        redoc_url="/redoc" if docs_enabled else None,
        openapi_url="/openapi.json" if docs_enabled else None,
    )
    # Order matters: add_middleware puts each new middleware outside the
    # previous ones, so SecurityHeaders ends up outermost and RequestLog wraps
    # CSRF rejections too (they get a request_id and an access log record).
    app.add_middleware(
        TrustedHostMiddleware,
        allowed_hosts=settings.allowed_hosts_list,
        www_redirect=False,
    )
    app.add_middleware(CsrfMiddleware)
    app.add_middleware(RequestLogMiddleware)
    app.add_middleware(SecurityHeadersMiddleware)
    app.include_router(health_router)
    app.include_router(auth_router)
    app.include_router(admin_router)
    app.include_router(catalog_router)
    app.include_router(media_router)
    app.include_router(posters_router)
    app.include_router(series_router)
    app.include_router(users_router)

    static_dir = Path(__file__).resolve().parent / "static"
    if static_dir.is_dir():
        index = static_dir / "index.html"
        app.mount(
            "/static",
            StaticFiles(directory=str(static_dir)),
            name="static",
        )

        # Serve index.html for root and SPA catch-all
        @app.get("/")
        async def serve_root() -> FileResponse:
            return FileResponse(str(index))

        @app.get("/{full_path:path}")
        async def serve_spa(full_path: str) -> FileResponse:
            if full_path.startswith(_RESERVED_SPA_PREFIXES) or full_path in {
                "api",
                "auth",
                "admin",
                "films",
                "series",
                "media",
                "posters",
                "me",
                "health",
                "docs",
                "redoc",
                "openapi.json",
            }:
                raise HTTPException(status_code=404, detail="Not found")
            return FileResponse(str(index))

    return app


app = create_app()
