"""Poster cache endpoints: serve locally cached poster images."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, status
from fastapi.responses import FileResponse

from filmoteka.infrastructure.poster_cache import (
    ALLOWED_KINDS,
    CONTENT_TYPE_BY_SUFFIX,
    poster_path,
)

router = APIRouter(prefix="/posters", tags=["posters"])

_CACHE_CONTROL = "public, max-age=86400"


@router.get("/{kind}/{entity_id}", response_model=None)
def get_poster(kind: str, entity_id: int) -> FileResponse:
    """Serve a cached poster image for a film or series.

    Public (no auth), just like the other image/media endpoints.  File
    names are derived only from the whitelisted *kind* and integer
    *entity_id* — no client-supplied path is ever used.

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
