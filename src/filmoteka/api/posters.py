"""Poster cache endpoints: serve locally cached poster images."""

# ruff: noqa: B008  FastAPI requires Depends() in function signatures

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from filmoteka.api.auth import require_content_user
from filmoteka.domain.access.age import age_rating_clause
from filmoteka.domain.access.models import User
from filmoteka.domain.catalog.models import Film
from filmoteka.infrastructure.database import get_db
from filmoteka.infrastructure.poster_cache import (
    ALLOWED_KINDS,
    CONTENT_TYPE_BY_SUFFIX,
    poster_path,
)

router = APIRouter(prefix="/posters", tags=["posters"])

_CACHE_CONTROL = "private, no-store, max-age=0"


@router.get("/{kind}/{entity_id}", response_model=None)
def get_poster(
    kind: str,
    entity_id: int,
    current_user: User | None = Depends(require_content_user),
    db: Session = Depends(get_db),
) -> FileResponse:
    """Serve a cached poster image for a film or series.

    Requires authentication when content access requires it (always in
    production).  Child accounts cannot fetch posters of age-restricted
    films/series by direct id.  File names are derived only from the
    whitelisted *kind* and integer *entity_id* — no client-supplied path is
    ever used.

    Film posters are fetched and cached by the import/poster jobs.  Series
    posters are not fetched automatically (``Series.poster_url`` is never
    populated by the application): this endpoint only serves a
    ``series_<id>.<ext>`` file if one exists in the local cache, and returns
    404 otherwise, so the frontend falls back to ``poster_url`` / placeholder.
    """
    if kind not in ALLOWED_KINDS:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Poster not found",
        )
    age_clause = age_rating_clause(Film.age_rating, current_user)
    if age_clause is not None:
        if kind == "film":
            allowed = (
                db.query(Film.id)
                .filter(Film.id == entity_id, age_clause)
                .first()
            )
        else:
            allowed = (
                db.query(Film.id)
                .filter(Film.series_id == entity_id, age_clause)
                .first()
            )
        if allowed is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Poster not found",
            )
    path = poster_path(kind, entity_id)
    if path is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Poster not found",
        )

    media_type = CONTENT_TYPE_BY_SUFFIX.get(
        path.suffix.lower(), "application/octet-stream",
    )
    return FileResponse(
        path=path,
        media_type=media_type,
        headers={"Cache-Control": _CACHE_CONTROL},
    )
