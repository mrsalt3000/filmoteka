"""Health endpoints.

* ``GET /health/live`` — trivial liveness probe (always 200, public).
* ``GET /health`` — readiness probe (DB, Redis; no external network call).
  In production only an authenticated administrator may read it.
"""

# ruff: noqa: B008  FastAPI requires Depends() in function signatures

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, status
from redis import Redis as RedisClient
from redis.exceptions import RedisError
from sqlalchemy import text
from sqlalchemy.orm import Session

from filmoteka.api.auth import get_optional_current_user
from filmoteka.api.schemas.watch import ComponentStatus, HealthResponse
from filmoteka.domain.access.models import User
from filmoteka.infrastructure.database import SessionLocal
from filmoteka.infrastructure.settings import settings

_logger = logging.getLogger(__name__)

router = APIRouter(tags=["health"])


@router.get("/health/live")
def health_live() -> dict[str, str]:
    """Trivial liveness probe — always returns 200 while the process is alive."""
    return {"status": "ok"}


@router.get("/health", response_model=HealthResponse)
def health(
    current_user: User | None = Depends(get_optional_current_user),
) -> HealthResponse:
    """Return overall service readiness — checks DB and Redis only."""
    if settings.is_production:
        if current_user is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Not authenticated",
            )
        if current_user.role != "admin":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Insufficient permissions",
            )
    # ── Database ──
    db_status = "ok"
    db: Session | None = None
    try:
        db = SessionLocal()
        db.execute(text("SELECT 1"))
    except Exception as exc:
        _logger.warning("Health check — database: %s", exc)
        db_status = "degraded"
    finally:
        if db is not None:
            db.close()

    # ── Redis ──
    redis_status = "ok"
    try:
        client = RedisClient.from_url(str(settings.redis_url))
        client.ping()
        client.close()
    except (RedisError, Exception) as exc:
        _logger.warning("Health check — redis: %s", exc)
        redis_status = "degraded"

    # External providers are intentionally not probed here: no outgoing
    # network call (and no API key in a health URL) on every readiness check.
    ext_status = "ok"

    overall = "ok" if db_status == "ok" else "degraded"

    return HealthResponse(
        status=overall,
        database=ComponentStatus(status=db_status),
        redis=ComponentStatus(status=redis_status),
        external=ComponentStatus(status=ext_status),
        version="2.0.0",
    )
