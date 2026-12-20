# ruff: noqa: B008  FastAPI requires Depends() in function signatures

"""Series API endpoints — list, detail, and episode browsing.

Series-level posters are not supported automatically: ``Series.poster_url``
is returned as-is and is never populated by the import pipeline (no OMDB
lookup / ``cache_poster("series", ...)`` call).  Clients should rely on the
placeholder fallback when it is ``null``.
"""

from __future__ import annotations

import logging
from collections import defaultdict

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import false as sa_false
from sqlalchemy import func
from sqlalchemy.orm import Session, joinedload

from filmoteka.api.auth import require_content_user
from filmoteka.api.schemas.catalog import (
    EpisodeOut,
    SeasonGroup,
    SeriesContinueOut,
    SeriesDetailOut,
    SeriesEpisodesResponse,
    SeriesListItem,
    SeriesListResponse,
)
from filmoteka.domain.access.age import age_rating_clause, is_age_allowed
from filmoteka.domain.access.models import User
from filmoteka.domain.catalog.models import Film, MediaFile, MovieEdition, Series
from filmoteka.domain.watching.models import WatchEvent
from filmoteka.infrastructure.database import get_db

_logger = logging.getLogger(__name__)

router = APIRouter(prefix="/series", tags=["series"])


# ---------------------------------------------------------------------------
# List
# ---------------------------------------------------------------------------


@router.get("", response_model=SeriesListResponse)
def list_series(
    skip: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
    current_user: User | None = Depends(require_content_user),
    db: Session = Depends(get_db),
) -> SeriesListResponse:
    """Return a paginated list of all series with episode counts."""
    age_clause = age_rating_clause(Film.age_rating, current_user)

    # Subquery: count films per series
    ep_query = db.query(Film.series_id, func.count(Film.id).label("cnt")).filter(
        Film.series_id.isnot(None)
    )
    if age_clause is not None:
        ep_query = ep_query.filter(age_clause)
    ep_count = ep_query.group_by(Film.series_id).subquery()

    total_query = db.query(Series)
    rows_query = db.query(Series, ep_count.c.cnt).outerjoin(
        ep_count, Series.id == ep_count.c.series_id
    )
    if age_clause is not None:
        visible_series = db.query(Film.series_id).filter(
            Film.series_id.isnot(None), age_clause
        )
        total_query = total_query.filter(Series.id.in_(visible_series))
        rows_query = rows_query.filter(Series.id.in_(visible_series))

    total: int = total_query.count()
    rows = (
        rows_query
        .order_by(Series.title)
        .offset(skip)
        .limit(limit)
        .all()
    )

    items = [
        SeriesListItem(
            id=s.id,
            title=s.title,
            poster_url=s.poster_url,
            year_start=s.year_start,
            year_end=s.year_end,
            episode_count=cnt or 0,
        )
        for s, cnt in rows
    ]

    return SeriesListResponse(items=items, total=total)


# ---------------------------------------------------------------------------
# Detail
# ---------------------------------------------------------------------------


@router.get("/{series_id}", response_model=SeriesDetailOut)
def get_series(
    series_id: int,
    current_user: User | None = Depends(require_content_user),
    db: Session = Depends(get_db),
) -> SeriesDetailOut:
    """Return series detail with episodes grouped by season."""
    series = (
        db.query(Series)
        .options(
            joinedload(Series.films)
            .joinedload(Film.editions)
            .joinedload(MovieEdition.media_files)
        )
        .filter(Series.id == series_id)
        .one_or_none()
    )
    if series is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Series not found",
        )

    visible_films = [
        f for f in series.films if is_age_allowed(f.age_rating, current_user)
    ]
    if not visible_films and series.films:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Series not found",
        )

    # Helper to extract the first media ID from a Film's editions
    def _first_media_id(f: Film) -> int | None:
        for ed in f.editions:
            for mf in ed.media_files:
                return mf.id
        return None

    # Group films by season_number (None → treat as season 0)
    by_season: dict[int, list[Film]] = defaultdict(list)
    for f in visible_films:
        season = f.season_number if f.season_number is not None else 0
        by_season[season].append(f)

    # Sort seasons by number, then episodes by episode_number within each
    seasons: list[SeasonGroup] = []
    for season_num in sorted(by_season):
        episodes = sorted(by_season[season_num], key=lambda f: f.episode_number or 0)
        seasons.append(
            SeasonGroup(
                season_number=season_num,
                episodes=[
                    EpisodeOut.model_validate(
                        f,
                        from_attributes=True,
                    )
                    for f in episodes
                ],
            )
        )

    # Populate media_id from the first MediaFile of each episode
    ep_by_id: dict[int, EpisodeOut] = {}
    for sg in seasons:
        for ep in sg.episodes:
            ep_by_id[ep.id] = ep

    for f in visible_films:
        ep_obj = ep_by_id.get(f.id)
        if ep_obj is not None:
            ep_obj.media_id = _first_media_id(f)

    return SeriesDetailOut(
        id=series.id,
        title=series.title,
        poster_url=series.poster_url,
        year_start=series.year_start,
        year_end=series.year_end,
        created_at=series.created_at,
        seasons=seasons,
        episode_count=len(visible_films),
    )


# ---------------------------------------------------------------------------
# Episodes by season
# ---------------------------------------------------------------------------


@router.get("/{series_id}/episodes", response_model=SeriesEpisodesResponse)
def list_episodes(
    series_id: int,
    season: int | None = Query(None, ge=1),
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    current_user: User | None = Depends(require_content_user),
    db: Session = Depends(get_db),
) -> SeriesEpisodesResponse:
    """Return paginated episodes for a series, optionally filtered by season."""
    # Verify series exists
    series_exists = db.query(Series.id).filter(Series.id == series_id).first()
    if series_exists is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Series not found",
        )

    query = db.query(Film).filter(Film.series_id == series_id)
    age_clause = age_rating_clause(Film.age_rating, current_user)
    if age_clause is not None:
        query = query.filter(age_clause)
        if db.query(Film.id).filter(Film.series_id == series_id, age_clause).first() is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Series not found",
            )
    if season is not None:
        query = query.filter(Film.season_number == season)

    total: int = query.count()
    films = (
        query
        .order_by(Film.season_number, Film.episode_number)
        .offset(skip)
        .limit(limit)
        .all()
    )

    return SeriesEpisodesResponse(
        series_id=series_id,
        season_number=season,
        items=[EpisodeOut.model_validate(f) for f in films],
        total=total,
    )


# ---------------------------------------------------------------------------
# Continue (resume latest unfinished episode)
# ---------------------------------------------------------------------------


@router.get("/{series_id}/continue", response_model=SeriesContinueOut)
def series_continue(
    series_id: int,
    db: Session = Depends(get_db),
    current_user: User | None = Depends(require_content_user),
) -> SeriesContinueOut:
    """Return the best episode to resume for the current user.

    Finds the most recent unfinished watch event across all episodes
    in the series and returns its position and episode info.
    Returns all-null fields if no unfinished watch exists or user
    is not authenticated.
    """
    if current_user is None:
        return SeriesContinueOut()

    # Get all media_file_ids for this series in one query
    media_query = (
        db.query(MediaFile.id)
        .join(MovieEdition, MediaFile.edition_id == MovieEdition.id)
        .join(Film, MovieEdition.film_id == Film.id)
        .filter(Film.series_id == series_id)
    )
    age_clause = age_rating_clause(Film.age_rating, current_user)
    if age_clause is not None:
        media_query = media_query.filter(age_clause)
    media_file_ids = media_query.scalar_subquery()

    # Find the latest unfinished watch event on any of these media files
    event = (
        db.query(WatchEvent)
        .options(joinedload(WatchEvent.media_file))
        .filter(
            WatchEvent.media_file_id.in_(media_file_ids),
            WatchEvent.user_id == current_user.id,
            WatchEvent.finished == sa_false(),
            WatchEvent.incognito == sa_false(),
        )
        .order_by(WatchEvent.started_at.desc())
        .first()
    )

    if event is None:
        return SeriesContinueOut()

    # Resolve the film (episode) through edition chain
    edition = db.get(MovieEdition, event.media_file.edition_id)
    if edition is None:
        return SeriesContinueOut()
    film = db.get(Film, edition.film_id)
    if (
        film is None
        or film.series_id != series_id
        or not is_age_allowed(film.age_rating, current_user)
    ):
        return SeriesContinueOut()

    return SeriesContinueOut(
        media_id=event.media_file_id,
        season_number=film.season_number,
        episode_number=film.episode_number,
        episode_title=film.episode_title,
        last_position=event.last_position,
        duration_secs=event.media_file.duration_secs,
    )
