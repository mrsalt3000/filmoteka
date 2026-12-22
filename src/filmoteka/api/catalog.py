"""Catalog endpoints: film listing and card."""

# ruff: noqa: B008  FastAPI requires Depends() in function signatures

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import false as sa_false
from sqlalchemy import func, select
from sqlalchemy.orm import Session, joinedload

from filmoteka.api.auth import require_content_user
from filmoteka.api.schemas.catalog import (
    EditionOut,
    FilmDetailOut,
    FilmListResponse,
    FilmOut,
    GenreOut,
    MediaFileOut,
    PersonOut,
    SeriesOut,
)
from filmoteka.domain.access.age import (
    AGE_GROUP_MAX as _AGE_GROUP_MAX,
)
from filmoteka.domain.access.age import (
    AGE_RATING_VALUES as _AGE_RATING_VALUES,
)
from filmoteka.domain.access.age import age_rating_clause, is_age_allowed
from filmoteka.domain.access.models import User, UserFilmBlacklist
from filmoteka.domain.catalog.models import (
    Film,
    Genre,
    MediaFile,
    MovieEdition,
    Person,
    film_person,
)
from filmoteka.domain.watching.models import WatchEvent
from filmoteka.infrastructure.database import get_db
from filmoteka.infrastructure.settings import settings

router = APIRouter(prefix="/films", tags=["catalog"])


_RESOLUTION_MAP: dict[str, int] = {
    "4k": 2160,
    "2160": 2160,
    "2160p": 2160,
    "uhd": 2160,
    "1440": 1440,
    "1440p": 1440,
    "2k": 1440,
    "1080": 1080,
    "1080p": 1080,
    "hd": 1080,
    "720": 720,
    "720p": 720,
    "sd": 480,
    "480": 480,
    "480p": 480,
}


def _min_height(resolution: str) -> int | None:
    """Return the minimum pixel height for a resolution label, or ``None``
    if unrecognised."""
    return _RESOLUTION_MAP.get(resolution.strip().lower())


_AGE_GROUP_MAX = _AGE_GROUP_MAX  # re-exported for existing callers/tests
_AGE_RATING_VALUES = _AGE_RATING_VALUES


@router.get("", response_model=FilmListResponse)
def list_films(
    skip: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
    year: int | None = Query(None),
    year_from: int | None = Query(None),
    year_to: int | None = Query(None),
    genre: str | None = Query(None, min_length=1),
    q: str | None = Query(None, min_length=1),
    resolution: str | None = Query(None, min_length=1),
    codec: str | None = Query(None, min_length=1),
    audio_codec: str | None = Query(None, min_length=1),
    has_subtitles: bool | None = Query(None),
    audio_lang: str | None = Query(None, min_length=1),
    subtitle_lang: str | None = Query(None, min_length=1),
    include_family: bool = Query(False),
    current_user: User | None = Depends(require_content_user),
    db: Session = Depends(get_db),
) -> FilmListResponse:
    """Return a paginated list of films, optionally filtered by year range,
    genre slug, exact year, free-text search, or tech attributes (resolution,
    video codec, audio codec, subtitle presence, audio/subtitle language).

    Tech attributes are matched against ``MediaFile`` records reachable
    through ``Film → MovieEdition → MediaFile``.
    """
    query = db.query(Film)

    if q:
        fts_query = func.plainto_tsquery("russian", q)
        query = query.filter(Film.fts_vector.op("@@")(fts_query))

    if genre is not None:
        query = query.filter(Film.genres.any(Genre.slug == genre))

    if year is not None:
        query = query.filter(Film.year == year)
    else:
        if year_from is not None:
            query = query.filter(Film.year >= year_from)
        if year_to is not None:
            query = query.filter(Film.year <= year_to)

    # ── Tech attribute filters (via Film → MovieEdition → MediaFile) ──

    if resolution is not None:
        min_h = _min_height(resolution)
        if min_h is not None:
            query = query.filter(
                Film.id.in_(
                    db.query(MovieEdition.film_id)
                    .join(MediaFile)
                    .filter(MediaFile.height >= min_h)
                )
            )

    if codec is not None:
        query = query.filter(
            Film.id.in_(
                db.query(MovieEdition.film_id)
                .join(MediaFile)
                .filter(MediaFile.codec.ilike(f"%{codec}%"))
            )
        )

    if audio_codec is not None:
        query = query.filter(
            Film.id.in_(
                db.query(MovieEdition.film_id)
                .join(MediaFile)
                .filter(MediaFile.audio_codec.ilike(f"%{audio_codec}%"))
            )
        )

    if has_subtitles is True:
        query = query.filter(
            Film.id.in_(
                db.query(MovieEdition.film_id)
                .join(MediaFile)
                .filter(MediaFile.subtitle_languages.isnot(None))
            )
        )

    if audio_lang is not None:
        query = query.filter(
            Film.id.in_(
                db.query(MovieEdition.film_id)
                .join(MediaFile)
                .filter(MediaFile.audio_codec.ilike(f"%{audio_lang}%"))
            )
        )

    if subtitle_lang is not None:
        query = query.filter(
            Film.id.in_(
                db.query(MovieEdition.film_id)
                .join(MediaFile)
                .filter(MediaFile.subtitle_languages.ilike(f"%{subtitle_lang}%"))
            )
        )

    # ── Child-restriction: age-rating filter ──────────────────────

    age_clause = age_rating_clause(Film.age_rating, current_user)
    if age_clause is not None:
        query = query.filter(age_clause)

    # ── Blacklist: exclude films the user has blacklisted ────────

    if current_user is not None:
        blacklisted_ids = (
            db.query(UserFilmBlacklist.film_id)
            .filter(UserFilmBlacklist.user_id == current_user.id)
            .scalar_subquery()
        )
        query = query.filter(Film.id.notin_(blacklisted_ids))

    # ── Family video: exclude by default ─────────────────────────

    if not include_family:
        query = query.filter(Film.is_family_video == False)  # noqa: E712

    # ── Exclude watched: hide films the user has started ─────────

    if current_user is not None and current_user.exclude_watched:
        watched_ids = (
            db.query(MovieEdition.film_id)
            .join(MediaFile)
            .join(WatchEvent)
            .filter(
                WatchEvent.user_id == current_user.id,
                WatchEvent.incognito == sa_false(),
            )
            .distinct()
            .subquery()
        )
        query = query.filter(Film.id.notin_(watched_ids))

    total = query.count()

    if q:
        fts_query = func.plainto_tsquery("russian", q)
        items = (
            query
            .order_by(func.ts_rank(Film.fts_vector, fts_query).desc())
            .offset(skip).limit(limit).all()
        )
    else:
        items = query.order_by(Film.created_at.desc()).offset(skip).limit(limit).all()

    return FilmListResponse(
        items=[FilmOut.model_validate(f) for f in items],
        total=total,
    )


def _dedup_tr_media(media_files: Sequence[MediaFile]) -> list[MediaFile]:
    """If both ``file.mkv`` and ``file.tr.mkv`` (or ``file.mp4`` and ``file.tr.mp4``)
    exist in the same edition, keep only the ``.tr.*`` version (hide the original).

    Files without a ``.tr`` counterpart are returned as-is.
    """
    tr_stems: set[str] = set()
    tr_by_stem: dict[str, MediaFile] = {}
    others: list[MediaFile] = []

    for m in media_files:
        p = Path(m.file_path)
        if ".tr" in p.suffixes[:-1]:
            base = p.stem[:-3]  # strip trailing ".tr" from stem
            tr_stems.add(base)
            tr_by_stem[base] = m
        else:
            others.append(m)

    result = list(tr_by_stem.values())
    for m in others:
        p = Path(m.file_path)
        if p.stem not in tr_stems:
            result.append(m)
    return result


@router.get("/{film_id}", response_model=FilmDetailOut)
def get_film(
    film_id: int,
    current_user: User | None = Depends(require_content_user),
    db: Session = Depends(get_db),
) -> FilmDetailOut:
    """Return detailed film card with genres, persons, editions, and media files."""
    film = (
        db.query(Film)
        .options(
            joinedload(Film.genres),
            joinedload(Film.editions).joinedload(MovieEdition.media_files),
            joinedload(Film.series),
        )
        .filter(Film.id == film_id)
        .one_or_none()
    )
    if film is None or not is_age_allowed(film.age_rating, current_user):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Film not found",
        )

    is_admin = current_user is not None and current_user.role == "admin"
    hide_internal = settings.is_production and not is_admin

    # Persons with roles from the association table.
    rows = (
        db.execute(
            select(film_person.c.role, Person).join(
                Person, film_person.c.person_id == Person.id
            ).where(film_person.c.film_id == film_id)
        )
        .all()
    )
    persons = [
        PersonOut(id=row.Person.id, name=row.Person.name, role=row.role)
        for row in rows
    ]

    return FilmDetailOut(
        id=film.id,
        title=film.title,
        year=film.year,
        description=film.description,
        poster_url=film.poster_url,
        age_rating=film.age_rating,
        is_family_video=film.is_family_video,
        country=film.country,
        needs_review=False if hide_internal else film.needs_review,
        series_id=film.series_id,
        season_number=film.season_number,
        episode_number=film.episode_number,
        episode_title=film.episode_title,
        series=SeriesOut.model_validate(film.series) if film.series else None,
        created_at=film.created_at,
        genres=[GenreOut.model_validate(g) for g in film.genres],
        persons=persons,
        editions=[
            EditionOut(
                id=e.id,
                edition_name=e.edition_name,
                quality=e.quality,
                language=e.language,
                media_files=[
                    MediaFileOut(
                        id=m.id,
                        file_path=(
                            Path(m.file_path).name
                            if hide_internal
                            else m.file_path
                        ),
                        media_alias=m.media_alias,
                        file_size=m.file_size,
                        duration_secs=m.duration_secs,
                        width=m.width,
                        height=m.height,
                        codec=m.codec,
                    )
                    for m in _dedup_tr_media(e.media_files)
                ],
            )
            for e in film.editions
        ],
    )
