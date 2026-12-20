"""Media endpoints: stream video files for playback."""

# ruff: noqa: B008  FastAPI requires Depends() in function signatures

from __future__ import annotations

import logging
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import FileResponse
from sqlalchemy import false as sa_false
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from filmoteka.api.auth import _get_current_user, require_content_user
from filmoteka.api.dependencies import get_library_config
from filmoteka.api.schemas.catalog import AdjacentEpisodeOut
from filmoteka.api.schemas.watch import (
    ContinueWatchingItem,
    ContinueWatchingResponse,
    FilmWatchState,
    FilmWatchStatesRequest,
    FilmWatchStatesResponse,
    WatchProgressRequest,
    WatchStartResponse,
    WatchStateResponse,
)
from filmoteka.domain.access.age import age_rating_clause, is_age_allowed
from filmoteka.domain.access.models import User
from filmoteka.domain.catalog.models import Film, MediaFile, MovieEdition
from filmoteka.domain.watching.models import WatchEvent
from filmoteka.infrastructure.database import get_db
from filmoteka.infrastructure.library_config import LibraryConfig

_logger = logging.getLogger(__name__)

router = APIRouter(prefix="/media", tags=["media"])

# ---------------------------------------------------------------------------
# MIME type helpers
# ---------------------------------------------------------------------------

_MIME_MAP: dict[str, str] = {
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mkv": "video/x-matroska",
    ".avi": "video/x-msvideo",
    ".mov": "video/quicktime",
    ".m4v": "video/mp4",
    ".ogv": "video/ogg",
    ".ts": "video/mp2t",
}


def _mime_type(suffix: str) -> str:
    """Return the MIME type for a given file extension suffix."""
    return _MIME_MAP.get(suffix.lower(), "application/octet-stream")


def _load_media_film(db: Session, media: MediaFile) -> Film | None:
    edition = db.get(MovieEdition, media.edition_id)
    if edition is None:
        return None
    return db.get(Film, edition.film_id)


def _ensure_media_allowed(
    db: Session, media: MediaFile, current_user: User | None
) -> None:
    """Hide media belonging to a film the child account may not see."""
    film = _load_media_film(db, media)
    if film is not None and not is_age_allowed(film.age_rating, current_user):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Media file not found",
        )


# ---------------------------------------------------------------------------
# Path re-resolution helper
# ---------------------------------------------------------------------------


def _resolve_media_path(stored_path: str, library_root: Path) -> Path | None:
    """Try to find a media file under *library_root* when *stored_path* fails.

    Strategy:
    1. Extract the filename (basename) from the stored path.
    2. Search recursively under *library_root* for a file with that name.
    3. If exactly one match is found, return it.
    4. If multiple matches, try to disambiguate by matching the last 2 path
       components (parent-dir + filename) of the stored path.
    """
    name = Path(stored_path).name
    if not name:
        return None

    if not library_root.is_dir():
        return None

    matches = list(library_root.rglob(name))
    if len(matches) == 1:
        return matches[0]

    # Multiple matches — try to disambiguate by matching parent-dir + filename.
    if len(matches) > 1:
        stored = Path(stored_path)
        # Use the last 2 parts (e.g. "Action/movie.mp4")
        tail_parts = stored.parts[-2:] if len(stored.parts) >= 2 else stored.parts
        tail = "/".join(tail_parts)
        for m in matches:
            try:
                if str(m.relative_to(library_root)) == tail:
                    return m
            except ValueError:
                continue

    return None


# ---------------------------------------------------------------------------
# Stream endpoint
# ---------------------------------------------------------------------------


@router.api_route("/{media_id}/stream", methods=["GET", "HEAD"], response_model=None)
def stream_media(
    media_id: int,
    request: Request,
    current_user: User | None = Depends(require_content_user),
    db: Session = Depends(get_db),
    config: LibraryConfig = Depends(get_library_config),
) -> FileResponse | Response:
    """Stream a media file by its ID.

    Supports two HTTP methods:

    - **HEAD**: returns headers only (no body) for availability checks.
    - **GET**: returns the media content.

    All supported formats are served via ``FileResponse`` with native
    Range-header seek support.

    If the stored file path does not resolve, the function attempts to
    locate the file by name under the configured library root and updates
    the database record so subsequent requests find it immediately.
    """
    media = db.get(MediaFile, media_id)
    if media is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Media file not found",
        )
    _ensure_media_allowed(db, media, current_user)

    path = Path(media.file_path)

    # If the stored path doesn't resolve, try to find the file
    # under the current library root (handles env switches Docker ↔ native).
    if not path.is_file():
        resolved = _resolve_media_path(
            media.file_path, config.paths.target_root
        )
        if resolved is not None:
            _logger.info(
                "Re-indexed media %d: %s → %s",
                media.id,
                media.file_path,
                resolved,
            )
            media.file_path = str(resolved)
            db.commit()
            path = resolved
        else:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Media file not found on disk",
            )

    suffix = path.suffix.lower()
    mime = _mime_type(suffix)
    display_name = media.media_alias or path.name
    # Commit/end the read transaction before returning FileResponse so the
    # pooled DB connection is released instead of being held for the whole
    # stream (the FastAPI dependency finalizer runs after the response).
    db.commit()

    # HEAD — return minimal headers without body
    if request.method == "HEAD":
        return Response(
            headers={
                "Content-Type": mime,
                "Accept-Ranges": "bytes",
            },
        )

    # All formats — standard FileResponse with Range support
    return FileResponse(
        path=path,
        filename=display_name,
        media_type=mime,
    )


# ---------------------------------------------------------------------------
# Adjacent episode (prev/next) for series
# ---------------------------------------------------------------------------


@router.get("/{media_id}/adjacent", response_model=AdjacentEpisodeOut)
def adjacent_episode(
    media_id: int,
    current_user: User | None = Depends(require_content_user),
    db: Session = Depends(get_db),
) -> AdjacentEpisodeOut:
    """Return the previous / next episode in the same series for a media file.

    If the media file does not belong to a series, all series-related
    fields in the response are ``None``.

    Returns 404 if *media_id* does not exist.
    """
    media = db.get(MediaFile, media_id)
    if media is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Media file not found",
        )

    edition = db.get(MovieEdition, media.edition_id)
    if edition is None:
        return AdjacentEpisodeOut()

    film = db.get(Film, edition.film_id)
    if film is not None and not is_age_allowed(film.age_rating, current_user):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Media file not found",
        )
    if film is None or film.series_id is None:
        return AdjacentEpisodeOut()

    # Get series info
    series = film.series

    # Find all episode films in the same series + season, ordered
    episode_query = (
        db.query(Film)
        .options(
            joinedload(Film.editions).joinedload(MovieEdition.media_files),
        )
        .filter(
            Film.series_id == film.series_id,
            Film.season_number == film.season_number,
            Film.episode_number.isnot(None),
        )
    )
    age_clause = age_rating_clause(Film.age_rating, current_user)
    if age_clause is not None:
        episode_query = episode_query.filter(age_clause)
    episode_films = episode_query.order_by(Film.episode_number).all()

    # Find current position
    prev_film = None
    next_film = None
    for i, ef in enumerate(episode_films):
        if ef.id == film.id:
            if i > 0:
                prev_film = episode_films[i - 1]
            if i < len(episode_films) - 1:
                next_film = episode_films[i + 1]
            break

    def _first_media_id(f: Film) -> int | None:
        for ed in f.editions:
            for mf in ed.media_files:
                return mf.id
        return None

    def _episode_label(f: Film) -> str:
        parts = []
        if f.season_number is not None and f.episode_number is not None:
            parts.append(f"S{str(f.season_number).zfill(2)}E{str(f.episode_number).zfill(2)}")
        if f.episode_title:
            parts.append("—")
            parts.append(f.episode_title)
        return " ".join(parts) if parts else f.title

    prev_mid = _first_media_id(prev_film) if prev_film else None
    next_mid = _first_media_id(next_film) if next_film else None

    return AdjacentEpisodeOut(
        series_id=film.series_id,
        series_title=series.title if series else None,
        prev_media_id=prev_mid,
        next_media_id=next_mid,
        prev_title=_episode_label(prev_film) if prev_film else None,
        next_title=_episode_label(next_film) if next_film else None,
        season_number=film.season_number,
        episode_number=film.episode_number,
        episode_title=film.episode_title,
    )


@router.post("/watch/states-by-film", response_model=FilmWatchStatesResponse)
def watch_states_by_film(
    body: FilmWatchStatesRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(_get_current_user),
) -> FilmWatchStatesResponse:
    """Return watch states for a batch of films (keyed by film_id).

    For each film_id, finds the first MediaFile (via editions) and
    returns the current user's watch state if an unfinished event exists.
    """
    if not body.film_ids:
        return FilmWatchStatesResponse(states={})

    # Fetch all films with their editions and media files in one query
    films_query = (
        db.query(Film)
        .options(
            joinedload(Film.editions).joinedload(MovieEdition.media_files),
        )
        .filter(Film.id.in_(body.film_ids))
    )
    age_clause = age_rating_clause(Film.age_rating, current_user)
    if age_clause is not None:
        films_query = films_query.filter(age_clause)
    films = films_query.all()

    # Collect media_file_id -> film_id mapping
    media_to_film: dict[int, int] = {}
    for f in films:
        for ed in f.editions:
            for mf in ed.media_files:
                if mf.id not in media_to_film:
                    media_to_film[mf.id] = f.id
                break  # first media file per edition is enough
            break  # first edition is enough

    if not media_to_film:
        # No media files found — all films have no state
        return FilmWatchStatesResponse(
            states={str(f.id): FilmWatchState(has_state=False) for f in films}
        )

    # Fetch all unfinished watch events for these media files in one query
    events = (
        db.query(WatchEvent)
        .filter(
            WatchEvent.media_file_id.in_(list(media_to_film.keys())),
            WatchEvent.user_id == current_user.id,
            WatchEvent.finished == False,  # noqa: E712
            WatchEvent.incognito == sa_false(),
        )
        .all()
    )

    # Build media_id -> WatchEvent mapping
    event_by_media: dict[int, WatchEvent] = {e.media_file_id: e for e in events}

    # Build result keyed by film_id (as string for JSON dict)
    states: dict[str, FilmWatchState] = {}
    for f in films:
        media_id = None
        duration_secs = None
        for ed in f.editions:
            for mf in ed.media_files:
                media_id = mf.id
                duration_secs = mf.duration_secs
                break
            if media_id is not None:
                break

        if media_id is None or media_id not in event_by_media:
            states[str(f.id)] = FilmWatchState(has_state=False)
        else:
            ev = event_by_media[media_id]
            states[str(f.id)] = FilmWatchState(
                has_state=True,
                last_position=ev.last_position,
                duration_secs=duration_secs,
                finished=ev.finished,
            )

    return FilmWatchStatesResponse(states=states)


@router.get("/watch/continue", response_model=ContinueWatchingResponse)
def watch_continue(
    db: Session = Depends(get_db),
    current_user: User = Depends(_get_current_user),
) -> ContinueWatchingResponse:
    """Return films with unfinished watch events (in progress).

    Returns films the current user has started but not finished,
    ordered by most recently started first.  Only non-incognito
    events with ``last_position > 0`` are included.
    """
    events = (
        db.query(WatchEvent)
        .options(
            joinedload(WatchEvent.media_file)
            .joinedload(MediaFile.edition)
            .joinedload(MovieEdition.film),
        )
        .filter(
            WatchEvent.user_id == current_user.id,
            WatchEvent.finished == False,  # noqa: E712
            WatchEvent.incognito == sa_false(),
            WatchEvent.last_position > 0,
        )
        .order_by(WatchEvent.started_at.desc())
        .all()
    )

    items: list[ContinueWatchingItem] = []
    seen_film_ids: set[int] = set()
    for ev in events:
        mf = ev.media_file
        if not mf or not mf.edition or not mf.edition.film:
            continue
        film = mf.edition.film
        if not is_age_allowed(film.age_rating, current_user):
            continue
        if film.id in seen_film_ids:
            continue
        seen_film_ids.add(film.id)
        items.append(
            ContinueWatchingItem(
                film_id=film.id,
                media_id=mf.id,
                title=film.title,
                year=film.year,
                poster_url=film.poster_url,
                last_position=ev.last_position,
                duration_secs=mf.duration_secs,
            )
        )

    return ContinueWatchingResponse(items=items)


@router.get("/{media_id}/watch/state", response_model=WatchStateResponse)
def watch_state(
    media_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(_get_current_user),
) -> WatchStateResponse:
    """Return the current watch state for a media file.

    If an unfinished ``WatchEvent`` exists, returns it with the last
    position so the client can offer resume.  No side effects.
    """
    media = db.get(MediaFile, media_id)
    if media is not None:
        _ensure_media_allowed(db, media, current_user)
    event = (
        db.query(WatchEvent)
        .filter(
            WatchEvent.media_file_id == media_id,
            WatchEvent.user_id == current_user.id,
            WatchEvent.finished == False,  # noqa: E712
        )
        .first()
    )
    if event is None:
        return WatchStateResponse(has_state=False)

    return WatchStateResponse(
        has_state=True,
        watch_event_id=event.id,
        media_file_id=event.media_file_id,
        started_at=event.started_at,
        last_position=event.last_position,
        finished=event.finished,
    )


@router.post("/{media_id}/watch/start", response_model=WatchStartResponse)
def start_watch(
    media_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(_get_current_user),
) -> WatchStartResponse:
    """Start or resume watching a media file.

    Creates a new ``WatchEvent`` if none exists for this user and media file.
    If an unfinished ``WatchEvent`` already exists, returns it so the client
    can resume from ``last_position``.
    """
    media = db.get(MediaFile, media_id)
    if media is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Media file not found",
        )
    _ensure_media_allowed(db, media, current_user)

    # Look for an existing unfinished watch event (resume).
    existing = (
        db.query(WatchEvent)
        .filter(
            WatchEvent.media_file_id == media_id,
            WatchEvent.user_id == current_user.id,
            WatchEvent.finished == False,  # noqa: E712
        )
        .first()
    )
    if existing is not None:
        return WatchStartResponse(
            watch_event_id=existing.id,
            media_file_id=existing.media_file_id,
            started_at=existing.started_at,
            last_position=existing.last_position,
            finished=existing.finished,
        )

    event = WatchEvent(
        media_file_id=media_id,
        user_id=current_user.id,
        incognito=current_user.incognito,
    )
    db.add(event)
    try:
        db.commit()
    except IntegrityError:
        # Another concurrent request created the active event first
        # (unique partial index on unfinished events); return that one.
        db.rollback()
        existing = (
            db.query(WatchEvent)
            .filter(
                WatchEvent.media_file_id == media_id,
                WatchEvent.user_id == current_user.id,
                WatchEvent.finished == False,  # noqa: E712
            )
            .first()
        )
        if existing is None:
            raise
        return WatchStartResponse(
            watch_event_id=existing.id,
            media_file_id=existing.media_file_id,
            started_at=existing.started_at,
            last_position=existing.last_position,
            finished=existing.finished,
        )
    db.refresh(event)

    return WatchStartResponse(
        watch_event_id=event.id,
        media_file_id=event.media_file_id,
        started_at=event.started_at,
        last_position=event.last_position,
        finished=event.finished,
    )


@router.patch("/{media_id}/watch/{watch_event_id}/progress")
def update_progress(
    media_id: int,
    watch_event_id: int,
    body: WatchProgressRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(_get_current_user),
) -> dict[str, str]:
    """Update playback position for a watch event."""
    event = db.get(WatchEvent, watch_event_id)
    if event is None or event.media_file_id != media_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Watch event not found",
        )
    if event.user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Watch event belongs to another user",
        )
    media = db.get(MediaFile, media_id)
    if media is not None:
        _ensure_media_allowed(db, media, current_user)

    event.last_position = body.position
    db.commit()

    return {"status": "ok"}
