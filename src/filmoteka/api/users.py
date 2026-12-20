"""User-specific endpoints: profile, watch history, blacklist."""

# ruff: noqa: B008  FastAPI requires Depends() in function signatures

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy import false as sa_false
from sqlalchemy import func as sa_func
from sqlalchemy.orm import Session, joinedload

from filmoteka.api.auth import _get_current_user
from filmoteka.api.schemas.auth import UserOut
from filmoteka.api.schemas.watch import (
    MoodQueryRequest,
    RecommendationItem,
    RecommendationsResponse,
    WatchHistoryItem,
    WatchHistoryResponse,
)
from filmoteka.domain.access.age import age_rating_clause, is_age_allowed
from filmoteka.domain.access.models import User, UserFilmBlacklist
from filmoteka.domain.catalog.models import (
    Film,
    Genre,
    MediaFile,
    MovieEdition,
    film_genre,
    film_person,
)
from filmoteka.domain.watching.models import WatchEvent
from filmoteka.infrastructure.database import get_db
from filmoteka.infrastructure.rate_limit import enforce_rate_limit
from filmoteka.infrastructure.settings import settings

_logger = logging.getLogger(__name__)

router = APIRouter(prefix="/me", tags=["users"])


class BlacklistResponse(BaseModel):
    film_ids: list[int]


class IncognitoRequest(BaseModel):
    incognito: bool


class ExcludeFamilyRequest(BaseModel):
    exclude: bool


class ExcludeWatchedRequest(BaseModel):
    exclude: bool


class IncludeExternalRequest(BaseModel):
    include: bool


class FilterByLanguageRequest(BaseModel):
    filter: bool


@router.get("/blacklist", response_model=BlacklistResponse)
def list_blacklist(
    db: Session = Depends(get_db),
    current_user: User = Depends(_get_current_user),
) -> BlacklistResponse:
    """Return the list of film IDs the current user has blacklisted."""
    rows = (
        db.query(UserFilmBlacklist.film_id)
        .filter(UserFilmBlacklist.user_id == current_user.id)
        .all()
    )
    return BlacklistResponse(film_ids=[r[0] for r in rows])


@router.post("/blacklist/{film_id}", status_code=204)
def add_to_blacklist(
    film_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(_get_current_user),
) -> None:
    """Add a film to the current user's blacklist."""
    film = db.get(Film, film_id)
    if film is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Film not found",
        )

    existing = (
        db.query(UserFilmBlacklist)
        .filter(
            UserFilmBlacklist.user_id == current_user.id,
            UserFilmBlacklist.film_id == film_id,
        )
        .first()
    )
    if existing is not None:
        return  # already blacklisted — idempotent

    db.add(UserFilmBlacklist(user_id=current_user.id, film_id=film_id))
    db.commit()


@router.delete("/blacklist/{film_id}", status_code=204)
def remove_from_blacklist(
    film_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(_get_current_user),
) -> None:
    """Remove a film from the current user's blacklist."""
    entry = (
        db.query(UserFilmBlacklist)
        .filter(
            UserFilmBlacklist.user_id == current_user.id,
            UserFilmBlacklist.film_id == film_id,
        )
        .first()
    )
    if entry is None:
        return  # not blacklisted — idempotent

    db.delete(entry)
    db.commit()


@router.put("/incognito")
def set_incognito(
    body: IncognitoRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(_get_current_user),
) -> UserOut:
    """Enable or disable incognito mode for the current user."""
    current_user.incognito = body.incognito
    db.commit()
    db.refresh(current_user)
    return UserOut.model_validate(current_user)


@router.put("/exclude-family")
def set_exclude_family(
    body: ExcludeFamilyRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(_get_current_user),
) -> UserOut:
    """Set whether family videos are excluded from recommendations."""
    current_user.exclude_family_from_recommendations = body.exclude
    db.commit()
    db.refresh(current_user)
    return UserOut.model_validate(current_user)


@router.put("/exclude-watched")
def set_exclude_watched(
    body: ExcludeWatchedRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(_get_current_user),
) -> UserOut:
    """Set whether already-watched films are excluded from the catalog."""
    current_user.exclude_watched = body.exclude
    db.commit()
    db.refresh(current_user)
    return UserOut.model_validate(current_user)


@router.put("/include-external")
def set_include_external(
    body: IncludeExternalRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(_get_current_user),
) -> UserOut:
    """Set whether external films (not in library) appear in recommendations."""
    current_user.include_external = body.include
    db.commit()
    db.refresh(current_user)
    return UserOut.model_validate(current_user)


@router.put("/filter-by-language")
def set_filter_by_language(
    body: FilterByLanguageRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(_get_current_user),
) -> UserOut:
    """Set whether recommendations are filtered by the user's most
    common watched audio language."""
    current_user.filter_by_language = body.filter
    db.commit()
    db.refresh(current_user)
    return UserOut.model_validate(current_user)


# ── Recommendations ─────────────────────────────────────────────


# Mood → genre keyword mapping (fallback when no LLM)
_MOOD_GENRES: dict[str, list[str]] = {
    "романтический": ["Romance", "Drama", "Comedy"],
    "романтика": ["Romance", "Drama", "Comedy"],
    "romance": ["Romance", "Drama", "Comedy"],
    "вечер": ["Romance", "Comedy", "Drama"],
    "боевик": ["Action", "Thriller"],
    "action": ["Action", "Thriller"],
    "экшн": ["Action", "Thriller"],
    "комедия": ["Comedy"],
    "comedy": ["Comedy"],
    "страшно": ["Horror", "Thriller", "Mystery"],
    "horror": ["Horror", "Thriller", "Mystery"],
    "ужасы": ["Horror", "Thriller", "Mystery"],
    "семья": ["Family", "Animation", "Adventure"],
    "family": ["Family", "Animation", "Adventure"],
    "семейный": ["Family", "Animation", "Adventure"],
    "научная фантастика": ["Sci-Fi", "Adventure"],
    "sci-fi": ["Sci-Fi", "Adventure"],
    "фантастика": ["Sci-Fi", "Adventure", "Fantasy"],
    "детектив": ["Mystery", "Thriller", "Crime"],
    "триллер": ["Thriller", "Mystery", "Crime"],
    "thriller": ["Thriller", "Mystery", "Crime"],
    "драма": ["Drama"],
    "drama": ["Drama"],
    "война": ["War", "Drama", "History"],
    "war": ["War", "Drama", "History"],
    "приключения": ["Adventure", "Action"],
    "adventure": ["Adventure", "Action"],
    "документальный": ["Documentary"],
    "документалка": ["Documentary"],
    "мультфильм": ["Animation", "Family"],
    "мультик": ["Animation", "Family"],
    "animation": ["Animation", "Family"],
    "аниме": ["Animation", "Fantasy"],
}


def _mood_to_genres(query: str) -> list[str]:
    """Map a mood/query string to genre slugs using keyword matching."""
    q = query.lower().strip()
    results: list[str] = []
    for keyword, genres in _MOOD_GENRES.items():
        if keyword in q:
            results.extend(genres)
    # Deduplicate preserving order
    seen: set[str] = set()
    return [g for g in results if not (g in seen or seen.add(g))]


@router.post("/recommendations/by-mood", response_model=RecommendationsResponse)
def recommend_by_mood(
    body: MoodQueryRequest,
    limit: int = Query(10, ge=1, le=50),
    db: Session = Depends(get_db),
    current_user: User = Depends(_get_current_user),
) -> RecommendationsResponse:
    """Return recommendations based on mood/query.

    Priority:
    1. DeepSeek (when ``DEEPSEEK_API_KEY`` is set).
    2. Local LLM (when ``LLM_API_URL`` is set, e.g. Ollama).
    3. Keyword-based mood→genre fallback.
    """
    enforce_rate_limit(
        "mood",
        str(current_user.id),
        limit=settings.rate_limit_mood_per_user,
        window_seconds=settings.rate_limit_mood_window_seconds,
    )
    # Priority 1 — DeepSeek
    if settings.deepseek_api_key:
        try:
            return _llm_mood_recommendations(
                body.query, limit, db, current_user,
                api_url="https://api.deepseek.com",
                api_key=settings.deepseek_api_key,
                model="deepseek-chat",
            )
        except Exception:
            _logger.exception("DeepSeek mood query failed — falling back")
            pass  # fall through

    # Priority 2 — local LLM (Ollama)
    if settings.llm_api_url:
        try:
            return _llm_mood_recommendations(
                body.query, limit, db, current_user,
                api_url=settings.llm_api_url,
                api_key=None,
                model="llama3.2",
            )
        except Exception:
            _logger.exception("Local LLM mood query failed — falling back to keywords")
            pass  # fall through

    # Priority 3 — keyword fallback
    return _keyword_mood_recommendations(body.query, limit, db, current_user)


def _llm_mood_recommendations(
    query: str,
    limit: int,
    db: Session,
    current_user: User,
    api_url: str,
    api_key: str | None,
    model: str,
) -> RecommendationsResponse:
    """Query any OpenAI-compatible LLM for mood-based film suggestions.

    *api_url* — base URL (e.g. ``"https://api.deepseek.com"`` or
    ``"http://localhost:11434"``).  The ``/v1/chat/completions``
    path is appended automatically.

    *api_key* — bearer token for authenticated providers (e.g. DeepSeek).
    Pass ``None`` for local models (Ollama).

    *model* — model name passed in the request body
    (e.g. ``"deepseek-chat"`` or ``"llama3.2"``).
    """
    import json as _json
    from urllib.request import Request, urlopen

    # Build film list from user's library (only films allowed for this user)
    age_clause = age_rating_clause(Film.age_rating, current_user)
    blacklisted = (
        db.query(UserFilmBlacklist.film_id)
        .filter(UserFilmBlacklist.user_id == current_user.id)
        .scalar_subquery()
    )
    films_query = db.query(Film.title, Film.year).filter(
        Film.id.notin_(blacklisted)
    )
    if age_clause is not None:
        films_query = films_query.filter(age_clause)
    all_films = films_query.all()
    film_list = "\n".join(f"- {f.title} ({f.year or '?'})" for f in all_films)

    prompt = (
        f"From the user's film library:\n{film_list}\n\n"
        f"Suggest up to {limit} films that match the mood '{query}'. "
        "Return ONLY film titles, one per line, no numbering, no explanation."
    )

    payload = _json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.3,
        "max_tokens": 200,
    }).encode()

    headers: dict[str, str] = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    req = Request(
        f"{api_url}/v1/chat/completions",
        data=payload,
        headers=headers,
    )
    resp = urlopen(req, timeout=settings.llm_timeout_seconds)
    body: dict = _json.loads(resp.read().decode())
    content: str = body["choices"][0]["message"]["content"]

    # Parse response — one title per line
    titles = [line.strip("- •*").strip() for line in content.split("\n") if line.strip()]

    # Look up each title in the library
    result: list[RecommendationItem] = []
    seen_ids: set[int] = set()
    for t in titles:
        film_query = db.query(Film).filter(Film.title.ilike(t)).filter(
            Film.id.notin_(blacklisted)
        )
        if age_clause is not None:
            film_query = film_query.filter(age_clause)
        film = film_query.first()
        if film and is_age_allowed(film.age_rating, current_user) and film.id not in seen_ids:
            seen_ids.add(film.id)
            result.append(RecommendationItem(
                film_id=film.id, title=film.title, year=film.year,
                poster_url=film.poster_url,
                score=1.0, match_reason=f"LLM: {query}",
            ))
            if len(result) >= limit:
                break

    return RecommendationsResponse(items=result[:limit], total=len(result))


def _keyword_mood_recommendations(
    query: str, limit: int, db: Session, current_user: User
) -> RecommendationsResponse:
    """Keyword-based mood→genre matching (fallback when no LLM)."""
    genres = _mood_to_genres(query)

    if not genres:
        return RecommendationsResponse(items=[], total=0)

    watched = (
        db.query(MovieEdition.film_id)
        .join(MediaFile).join(WatchEvent)
        .filter(WatchEvent.user_id == current_user.id, WatchEvent.incognito == sa_false())
        .distinct().subquery()
    )
    blacklisted = (
        db.query(UserFilmBlacklist.film_id)
        .filter(UserFilmBlacklist.user_id == current_user.id).subquery()
    )

    films_query = (
        db.query(Film)
        .options(joinedload(Film.genres))
        .filter(Film.genres.any(Genre.name.in_(genres)))
        .filter(Film.id.notin_(watched))
        .filter(Film.id.notin_(blacklisted))
    )
    age_clause = age_rating_clause(Film.age_rating, current_user)
    if age_clause is not None:
        films_query = films_query.filter(age_clause)
    films = films_query.limit(limit).all()

    items = [
        RecommendationItem(
            film_id=f.id, title=f.title, year=f.year,
            poster_url=f.poster_url, score=1.0,
            match_reason=f"mood: {query}",
        )
        for f in films
    ]

    return RecommendationsResponse(items=items, total=len(items))


@router.get("/recommendations", response_model=RecommendationsResponse)
def get_recommendations(
    limit: int = Query(10, ge=1, le=50),
    db: Session = Depends(get_db),
    current_user: User = Depends(_get_current_user),
) -> RecommendationsResponse:
    """Return personalized film recommendations based on watch history.

    Scoring: for each finished film, collect its genre and person IDs,
    then score unwatched films by shared genres/persons.
    Results exclude already watched, blacklisted, age-restricted,
    and (if enabled) family videos.
    """
    # 1. Find watched (finished) film IDs for this user
    watched_film_ids = (
        db.query(MovieEdition.film_id)
        .join(MediaFile)
        .join(WatchEvent)
        .filter(
            WatchEvent.user_id == current_user.id,
            WatchEvent.finished == True,  # noqa: E712
            WatchEvent.incognito == sa_false(),
        )
        .distinct()
        .subquery()
    )

    # 2. Get genre and person IDs from watched films
    watched_genre_rows = (
        db.query(film_genre.c.genre_id)
        .filter(film_genre.c.film_id.in_(watched_film_ids))
        .distinct()
        .all()
    )
    watched_genre_ids = {r[0] for r in watched_genre_rows}

    watched_person_rows = (
        db.query(film_person.c.person_id)
        .filter(film_person.c.film_id.in_(watched_film_ids))
        .distinct()
        .all()
    )
    watched_person_ids = {r[0] for r in watched_person_rows}

    if not watched_genre_ids and not watched_person_ids:
        return RecommendationsResponse(items=[], total=0)

    # 3. Build a query for candidate films
    #    Exclude: watched, blacklisted, family (if setting), age-restricted
    watched_all = (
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

    blacklisted = (
        db.query(UserFilmBlacklist.film_id)
        .filter(UserFilmBlacklist.user_id == current_user.id)
        .subquery()
    )

    candidates = (
        db.query(Film)
        .options(joinedload(Film.genres), joinedload(Film.persons))
        .filter(Film.id.notin_(watched_all))
        .filter(Film.id.notin_(blacklisted))
    )

    if current_user.exclude_family_from_recommendations:
        candidates = candidates.filter(Film.is_family_video == False)  # noqa: E712

    age_clause = age_rating_clause(Film.age_rating, current_user)
    if age_clause is not None:
        candidates = candidates.filter(age_clause)

    # ── Language filter ─────────────────────────────────────────
    if current_user.filter_by_language:
        top_lang = (
            db.query(MediaFile.audio_codec, sa_func.count(MediaFile.id).label("cnt"))
            .join(MovieEdition)
            .join(WatchEvent)
            .filter(
                WatchEvent.user_id == current_user.id,
                WatchEvent.incognito == sa_false(),
                MediaFile.audio_codec.isnot(None),
            )
            .group_by(MediaFile.audio_codec)
            .order_by(sa_func.count(MediaFile.id).desc())
            .first()
        )
        if top_lang is not None and top_lang[0]:
            lang_val = top_lang[0]
            matching = (
                db.query(MovieEdition.film_id)
                .join(MediaFile)
                .filter(MediaFile.audio_codec == lang_val)
                .distinct()
                .subquery()
            )
            candidates = candidates.filter(Film.id.in_(matching))

    candidates = candidates.all()

    # 4. Score candidates
    scored: list[tuple[Film, float, str]] = []
    for film in candidates:
        score = 0.0
        reasons: list[str] = []

        # Count matching genres
        film_genre_ids = {g.id for g in film.genres}
        match_genres = film_genre_ids & watched_genre_ids
        if match_genres:
            genre_score = len(match_genres) * 2.0
            score += genre_score
            reasons.append(f"genres ({len(match_genres)})")

        # Count matching persons
        film_person_ids = {p.id for p in film.persons}
        match_persons = film_person_ids & watched_person_ids
        if match_persons:
            person_score = len(match_persons) * 1.5
            score += person_score
            reasons.append(f"actors ({len(match_persons)})")

        if score > 0:
            scored.append((film, score, "; ".join(reasons)))

    # 5. Sort by score descending, return top N
    scored.sort(key=lambda x: -x[1])
    top = scored[:limit]

    items = [
        RecommendationItem(
            film_id=f.id,
            title=f.title,
            year=f.year,
            poster_url=f.poster_url,
            score=s,
            match_reason=r,
        )
        for f, s, r in top
    ]

    # 6. External suggestions via OMDB (if enabled)
    if current_user.include_external and settings.omdb_api_key and watched_genre_ids:
        try:
            import json as _json
            from urllib.parse import urlencode
            from urllib.request import Request, urlopen

            genre_names = (
                db.query(Genre.name)
                .filter(Genre.id.in_(watched_genre_ids))
                .all()
            )
            existing_titles = {f.title.lower() for f, in db.query(Film.title).all()}
            seen = {i.title.lower() for i in items}
            external_items: list[RecommendationItem] = []

            for (gname,) in genre_names[:2]:
                params = {"apikey": settings.omdb_api_key, "s": gname, "type": "movie"}
                url = f"http://www.omdbapi.com/?{urlencode(params)}"
                req = Request(url, headers={"Accept": "application/json"})
                resp = urlopen(req, timeout=10)
                if resp.status != 200:
                    continue
                body: dict = _json.loads(resp.read().decode("utf-8"))
                if body.get("Response") != "True":
                    continue
                for r in body.get("Search", []):
                    t = r.get("Title", "")
                    tl = t.lower()
                    if tl in existing_titles or tl in seen:
                        continue
                    seen.add(tl)
                    external_items.append(RecommendationItem(
                        film_id=0,
                        title=t,
                        year=r.get("Year", ""),
                        poster=r.get("Poster") if r.get("Poster") != "N/A" else None,
                        score=0.5,
                        match_reason=f"external — {gname}",
                    ))
                    if len(external_items) >= 5:
                        break

            items.extend(external_items[:5])
        except Exception:
            pass

    return RecommendationsResponse(items=items, total=len(items))


@router.delete("/watch/history", status_code=204)
def clear_watch_history(
    db: Session = Depends(get_db),
    current_user: User = Depends(_get_current_user),
) -> None:
    """Delete all non-incognito watch events for the current user."""
    db.query(WatchEvent).filter(
        WatchEvent.user_id == current_user.id,
        WatchEvent.incognito == sa_false(),
    ).delete(synchronize_session=False)
    db.commit()


@router.delete("/watch/history/{film_id}", status_code=204)
def clear_watch_history_for_film(
    film_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(_get_current_user),
) -> None:
    """Delete watch events for a specific film for the current user.

    Finds all ``MediaFile`` IDs belonging to the film (via
    ``MovieEdition``) and deletes matching non-incognito watch events.
    """
    media_ids = (
        db.query(MediaFile.id)
        .join(MovieEdition)
        .filter(MovieEdition.film_id == film_id)
        .scalar_subquery()
    )
    db.query(WatchEvent).filter(
        WatchEvent.media_file_id.in_(media_ids),
        WatchEvent.user_id == current_user.id,
        WatchEvent.incognito == sa_false(),
    ).delete(synchronize_session=False)
    db.commit()


@router.get("/watch/history", response_model=WatchHistoryResponse)
def watch_history(
    skip: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
    db: Session = Depends(get_db),
    current_user: User = Depends(_get_current_user),
) -> WatchHistoryResponse:
    """Return a paginated list of watch events for the current user."""
    query = (
        db.query(WatchEvent)
        .join(MediaFile, WatchEvent.media_file_id == MediaFile.id)
        .join(MovieEdition, MediaFile.edition_id == MovieEdition.id)
        .join(Film, MovieEdition.film_id == Film.id)
        .options(
            joinedload(WatchEvent.media_file)
            .joinedload(MediaFile.edition)
            .joinedload(MovieEdition.film)
        )
        .filter(
            WatchEvent.user_id == current_user.id,
            WatchEvent.incognito == sa_false(),
        )
    )
    age_clause = age_rating_clause(Film.age_rating, current_user)
    if age_clause is not None:
        query = query.filter(age_clause)

    total = query.count()
    events = (
        query.order_by(WatchEvent.started_at.desc())
        .offset(skip)
        .limit(limit)
        .all()
    )

    items = [
        WatchHistoryItem(
            watch_event_id=e.id,
            media_file_id=e.media_file_id,
            film_id=e.media_file.edition.film.id,
            film_title=e.media_file.edition.film.title,
            film_year=e.media_file.edition.film.year,
            started_at=e.started_at,
            last_position=e.last_position,
            finished=e.finished,
        )
        for e in events
    ]

    return WatchHistoryResponse(items=items, total=total)
