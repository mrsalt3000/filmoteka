"""External metadata provider layer — OMDB poster search.

V1 scope: poster search via OMDB API (www.omdbapi.com).
External data is unreliable; always store source and confidence
for later review (V1-005).
"""

from __future__ import annotations

import http.client
import json
import logging
import random
import re
import threading
import time
from dataclasses import dataclass
from typing import cast
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

logger = logging.getLogger(__name__)

OMDB_API_BASE = "http://www.omdbapi.com"

# HTTP request settings.  Transient failures (network errors, timeouts,
# HTTP 429/5xx) are retried a few times with a short exponential backoff;
# quota errors and client errors (401 invalid key, 4xx, not found) are never
# retried.  Tests may set ``OMDB_RETRY_BASE_DELAY`` to ``0.0`` to skip sleeps
# and/or lower ``OMDB_MAX_ATTEMPTS``.
OMDB_REQUEST_TIMEOUT = 10
OMDB_MAX_ATTEMPTS = 3
OMDB_RETRY_BASE_DELAY = 0.3
OMDB_RETRY_MAX_DELAY = 1.0


class OmdbQuotaExceeded(Exception):  # noqa: N818
    """OMDB reported that the daily request quota is exhausted.

    Raised on ``HTTP 401`` with ``"Error": "Request limit reached!"`` (or a
    ``200``/``429``/``5xx`` body carrying the same error).  Callers should
    stop querying OMDB for the remainder of the current job instead of
    retrying.
    """


class OmdbSearchCancelled(Exception):  # noqa: N818
    """OMDB lookup was cancelled by the job's cancel signal.

    Raised before the first attempt, between retry attempts and while
    waiting for the retry backoff when the job's cancel event is set.  It is
    deliberately distinct from :class:`OmdbQuotaExceeded` and network
    failures: no result is cached and no further network calls are made.
    """


class OmdbSearchContext:
    """Per-job OMDB state: result cache, quota breaker and cancel signal.

    Create one instance per import/poster job and pass it to
    :func:`omdb_search_poster_v2`.  Nothing is shared between jobs, so a
    quota hit or cached miss never leaks across independent runs.  When
    *cancel_event* is supplied, retries and backoff waits stop promptly once
    it is set.
    """

    def __init__(self, cancel_event: threading.Event | None = None) -> None:
        self._lock = threading.Lock()
        self._cache: dict[
            tuple[str, int | None, str | None, bool],
            tuple[str, str] | None,
        ] = {}
        self._quota_exhausted = False
        self._cancel_event = cancel_event

    @property
    def cancel_event(self) -> threading.Event | None:
        return self._cancel_event

    def is_cancelled(self) -> bool:
        event = self._cancel_event
        return event is not None and event.is_set()

    @staticmethod
    def cache_key(
        title: str,
        year: int | None,
        type_: str | None,
        family_safe: bool = False,
    ) -> tuple[str, int | None, str | None, bool]:
        normalized = " ".join(title.casefold().split())
        return (normalized, year, type_, family_safe)

    @property
    def quota_exhausted(self) -> bool:
        with self._lock:
            return self._quota_exhausted

    def mark_quota_exhausted(self) -> None:
        with self._lock:
            self._quota_exhausted = True

    def get_cached(
        self,
        key: tuple[str, int | None, str | None, bool],
    ) -> tuple[bool, tuple[str, str] | None]:
        with self._lock:
            if key in self._cache:
                return True, self._cache[key]
            return False, None

    def set_cached(
        self,
        key: tuple[str, int | None, str | None, bool],
        value: tuple[str, str] | None,
    ) -> None:
        with self._lock:
            self._cache[key] = value


# ---------------------------------------------------------------------------
# Title normalisation for OMDB queries
# ---------------------------------------------------------------------------


@dataclass
class CleanedTitle:
    """Result of cleaning a raw title for OMDB search."""

    title: str
    year: int | None


# Leading zero-padded episode number such as "05 Зеленые моря".  Requiring a
# leading zero keeps ordinary titles like "12 стульев" and "9 рота" intact.
_LEADING_EPISODE_NUMBER = re.compile(r"^0[1-9]\d?\s+(?=[^\d])")


def normalize_title_for_match(title: str) -> str:
    """Normalise a title for strict comparison against OMDB responses.

    Casefolds, folds ``ё`` to ``е``, replaces punctuation with spaces and
    collapses whitespace.
    """
    text = title.casefold().replace("ё", "е")
    text = re.sub(r"[^\w\s]+", " ", text, flags=re.UNICODE)
    text = text.replace("_", " ")
    return " ".join(text.split())


def _strip_episode_prefix(normalized: str) -> str:
    """Drop a leading zero-padded episode number from a normalised title."""
    match = _LEADING_EPISODE_NUMBER.match(normalized)
    if match:
        remainder = normalized[match.end():].strip()
        if remainder:
            return remainder
    return normalized


def canonical_title(title: str) -> str:
    """Return the canonical form used for title matching and collisions."""
    return _strip_episode_prefix(normalize_title_for_match(title))


def _is_searchable_title(title: str) -> bool:
    """Return ``False`` for empty, purely numeric or very short titles."""
    canonical = canonical_title(title)
    if not canonical:
        return False
    letters = sum(1 for ch in canonical if ch.isalpha())
    alnum = sum(1 for ch in canonical if ch.isalnum())
    return letters >= 2 and alnum >= 2


# Tech markers to strip from titles before sending to OMDB.
_TECH_MARKERS: list[re.Pattern[str]] = [
    # Release types
    re.compile(r"WEB[\s._-]*DL(?:Rip)?", re.IGNORECASE),
    re.compile(r"WEB[\s._-]*Rip", re.IGNORECASE),
    re.compile(r"HDTV(?:Rip)?", re.IGNORECASE),
    re.compile(r"\bHDRip\b", re.IGNORECASE),
    re.compile(r"Blu[\s._-]*Ray", re.IGNORECASE),
    re.compile(r"BDRip", re.IGNORECASE),
    re.compile(r"DVD(?:Rip|[5-9])", re.IGNORECASE),
    re.compile(r"SAT[\s._-]*Rip", re.IGNORECASE),
    re.compile(r"TV[\s._-]*Rip", re.IGNORECASE),
    re.compile(r"Tele[\s._-]*Sync", re.IGNORECASE),
    re.compile(r"Cam[\s._-]*Rip", re.IGNORECASE),
    re.compile(r"Pay[\s._-]*Per[\s._-]*View", re.IGNORECASE),
    re.compile(r"PPV", re.IGNORECASE),
    # Resolutions
    re.compile(r"\d+[\s._-]*[pK](?:60)?", re.IGNORECASE),  # 1080p, 2160p, 4K, 720p60
    re.compile(r"Ultra[\s._-]*HD", re.IGNORECASE),
    re.compile(r"UHD", re.IGNORECASE),
    re.compile(r"Full[\s._-]*HD", re.IGNORECASE),
    re.compile(r"FHD", re.IGNORECASE),
    # HDR / colour
    re.compile(r"HDR\d*", re.IGNORECASE),
    re.compile(r"Dolby[\s._-]*Vision", re.IGNORECASE),
    re.compile(r"10[\s._-]*bit", re.IGNORECASE),
    re.compile(r"8[\s._-]*bit", re.IGNORECASE),
    re.compile(r"SDR", re.IGNORECASE),
    re.compile(r"BT[.\s]*2020", re.IGNORECASE),
    re.compile(r"BT[.\s]*709", re.IGNORECASE),
    # Video codecs
    re.compile(r"[HX][.\s]*26[45]", re.IGNORECASE),
    re.compile(r"\bAVC\b", re.IGNORECASE),
    re.compile(r"\bHEVC\b", re.IGNORECASE),
    re.compile(r"\bVP[89]\b", re.IGNORECASE),
    re.compile(r"\bAV1\b", re.IGNORECASE),
    re.compile(r"\bMPEG[\s._-]*2\b", re.IGNORECASE),
    re.compile(r"\bDivX\b", re.IGNORECASE),
    re.compile(r"\bXvid\b", re.IGNORECASE),
    # Audio codecs / formats
    re.compile(r"\bAC3\b", re.IGNORECASE),
    re.compile(r"\bAAC(?:LC)?\b", re.IGNORECASE),
    re.compile(r"\bDTS(?:[\s._-]*HD)?\b", re.IGNORECASE),
    re.compile(r"\bTrueHD\b", re.IGNORECASE),
    re.compile(r"\bE[\s._-]*AC3\b", re.IGNORECASE),
    re.compile(r"\bFLAC\b", re.IGNORECASE),
    re.compile(r"\bMP3\b", re.IGNORECASE),
    re.compile(r"\bPCM\b", re.IGNORECASE),
    re.compile(r"Dolby[\s._-]*Digital", re.IGNORECASE),
    # Languages
    re.compile(r"(?<![a-zA-Zа-яё])RUS(?:SIAN)?(?![a-zA-Zа-яё])", re.IGNORECASE),
    re.compile(r"(?<![a-zA-Zа-яё])DUB(?:bed|lyazh)?(?![a-zA-Zа-яё])", re.IGNORECASE),
    re.compile(r"(?<![a-zA-Zа-яё])SUB(?:titles?|bed)?(?![a-zA-Zа-яё])", re.IGNORECASE),
    re.compile(r"(?<![a-zA-Zа-яё])Original(?![a-zA-Zа-яё])", re.IGNORECASE),
    re.compile(r"(?<![a-zA-Zа-яё])ENG(?:lish)?(?![a-zA-Zа-яё])", re.IGNORECASE),
    re.compile(r"(?<![a-zA-Zа-яё])PУС\b", re.IGNORECASE),
    re.compile(r"(?<![a-zA-Zа-яё])Multi(?![a-zA-Zа-яё])", re.IGNORECASE),
    re.compile(r"(?<![a-zA-Zа-яё])JPN(?:anese)?(?![a-zA-Zа-яё])", re.IGNORECASE),
    re.compile(r"(?<![a-zA-Zа-яё])FR(?:ench)?(?![a-zA-Zа-яё])", re.IGNORECASE),
    re.compile(r"(?<![a-zA-Zа-яё])GER(?:man)?(?![a-zA-Zа-яё])", re.IGNORECASE),
    re.compile(r"(?<![a-zA-Zа-яё])ITA(?:lian)?(?![a-zA-Zа-яё])", re.IGNORECASE),
    re.compile(r"(?<![a-zA-Zа-яё])SPA(?:nish)?(?![a-zA-Zа-яё])", re.IGNORECASE),
    # Edition markers
    re.compile(r"Director'?s?[\s._-]*Cut", re.IGNORECASE),
    re.compile(r"Extended[\s._-]*Cut", re.IGNORECASE),
    re.compile(r"Theatrical[\s._-]*Cut", re.IGNORECASE),
    re.compile(r"Remaster(?:ed)?", re.IGNORECASE),
    re.compile(r"Criterion", re.IGNORECASE),
    re.compile(r"IMAX", re.IGNORECASE),
    re.compile(r"Open[\s._-]*Matte", re.IGNORECASE),
]

# Tournament / broadcast tails.
_BROADCAST_TAILS: list[re.Pattern[str]] = [
    re.compile(r"Main[\s._-]*Card", re.IGNORECASE),
    re.compile(r"\bPrelims?\b", re.IGNORECASE),
    re.compile(r"Predvaritelnyj[\s._-]*Kard", re.IGNORECASE),
    re.compile(r"Preliminary[\s._-]*Card", re.IGNORECASE),
    re.compile(r"Early[\s._-]*Prelims?", re.IGNORECASE),
    re.compile(r"UFC[\s._-]*\d+", re.IGNORECASE),
    re.compile(r"Bellator[\s._-]*\d+", re.IGNORECASE),
    re.compile(r"PFL[\s._-]*\d+", re.IGNORECASE),
    re.compile(r"\b(Season|Episode|Series)\b", re.IGNORECASE),
]

# Patterns for bracketed groups: [New_team], (AVP), {group}
# NOTE: do NOT match `(1994)` — those are years, not group tags.
_BRACKETED_GROUPS = re.compile(r"[\[{][^\]}]*[\}\]}]")

# Scene group markers: "by_GroupName" or "by Group Name" after cleanup.
_SCENE_GROUP = re.compile(r"\bby[\s._-]+[A-Za-z][A-Za-z0-9_.\s-]*\b")


def _remove_patterns(text: str, patterns: list[re.Pattern[str]]) -> str:
    """Remove all occurrences of *patterns* from *text*."""
    for pat in patterns:
        text = pat.sub(" ", text)
    return text


def clean_title_for_omdb(raw: str) -> CleanedTitle:
    """Clean a raw title for OMDB search queries.

    Strips tech markers (HDTVRip, 1080p, WEB-DL, x264, RUS, DUB, etc.),
    broadcast tails (Main Card, Prelims), bracketed group tags, normalises
    separators, and extracts the year.

    Returns ``CleanedTitle`` with a clean title string and optionally the
    extracted year.
    """
    text = raw

    # 1. Remove bracketed groups first (most aggressive)
    text = _BRACKETED_GROUPS.sub(" ", text)
    text = re.sub(r"\s+", " ", text).strip()

    # 2. Replace separators with spaces for uniform matching
    text = re.sub(r"[\s._\-]+", " ", text)

    # 3. Remove tech markers
    text = _remove_patterns(text, _TECH_MARKERS)
    text = re.sub(r"\s+", " ", text).strip()

    # 4. Remove scene group markers (by_GroupName)
    text = _SCENE_GROUP.sub(" ", text)
    text = re.sub(r"\s+", " ", text).strip()

    # 5. Remove broadcast tails
    text = _remove_patterns(text, _BROADCAST_TAILS)
    text = re.sub(r"\s+", " ", text).strip()

    # 6. Extract year — look for (1999) or 1999 surrounded by spaces/end
    year: int | None = None
    year_match = re.search(r"\((\d{4})\)", text)
    if year_match:
        year = int(year_match.group(1))
        text = text[:year_match.start()] + " " + text[year_match.end():]
    else:
        year_match = re.search(r"(?:^|\s)((?:19\d\d|20[0-2]\d))(?:\s|$)", text)
        if year_match:
            year = int(year_match.group(1))
            text = text[:year_match.start()] + " " + text[year_match.end():]

    # 7. Normalise dashes, colons, multiple spaces
    text = re.sub(r"[–—−]", "-", text)
    text = re.sub(r"\s*:\s*", ": ", text)
    text = re.sub(r"\s+", " ", text).strip()
    text = re.sub(r"\s*-\s*", " - ", text)
    text = re.sub(r"\s+", " ", text).strip()

    # 8. Strip leading/trailing non-alphanumeric
    text = re.sub(r"^[^a-zA-Zа-яёА-ЯЁ0-9]+", "", text)
    text = re.sub(r"[^a-zA-Zа-яёА-ЯЁ0-9)]+$", "", text)

    # 9. Strip a leading zero-padded episode number ("05 Зеленые моря").
    text = _LEADING_EPISODE_NUMBER.sub("", text, count=1)

    return CleanedTitle(title=text.strip(), year=year)


def detect_search_type(
    film_title: str,
    series_id: int | None = None,
) -> str | None:
    """Heuristically determine OMDB search type (movie / series / episode).

    Returns ``"series"``, ``"movie"``, or ``None`` when uncertain.
    """
    if series_id is not None:
        return "series"

    title_lower = film_title.lower()
    # Keywords that strongly suggest a series/show
    series_kw = r"\b(season|episode|series|mini[\s._-]*series|tv[\s._-]*series|s\d{1,2}e\d{1,2})\b"
    if re.search(series_kw, title_lower, re.IGNORECASE):
        return "series"

    return "movie"


# ---------------------------------------------------------------------------
# Poster search — v2 (type-aware, multi-step)
# ---------------------------------------------------------------------------


def omdb_search_poster_v2(
    cleaned: CleanedTitle,
    api_key: str,
    type_: str | None = None,
    context: OmdbSearchContext | None = None,
    family_safe: bool = False,
) -> tuple[str, str] | None:
    """Search OMDB for a poster using a compact type-aware strategy.

    1. Exact title match: ``?t=<title>&y=<year>&type=<type>``, strictly
       validated by normalised title, year (when known) and type (when known
       and present in the response).
    2. Fuzzy search: ``?s=<title>&y=<year>&type=<type>``, followed by
       ``?i=<imdbID>`` when the best candidate has no poster.
    3. Only when ``type_`` is ``None``: fallback ``?s=<title>`` without
       year/type.  A concrete type gets just exact → search.

    Empty, purely numeric or very short titles are never queried.  When
    *family_safe* is true, candidates rated R/NC-17/X/TV-MA or tagged Horror
    are rejected; in the search branch full details are fetched by IMDb ID
    before accepting a poster.

    When *context* is supplied, results (including misses) are cached by
    normalised ``(title, year, type, family_safe)`` and an exhausted OMDB
    quota raises :class:`OmdbQuotaExceeded` for the rest of the job.

    Returns ``(poster_url, "omdb")`` on success, or ``None``.
    """
    title = cleaned.title
    year = cleaned.year

    if context is None:
        context = OmdbSearchContext()

    if not _is_searchable_title(title):
        logger.info("OMDB lookup skipped for unsearchable title %r", title)
        return None

    if context.is_cancelled():
        raise OmdbSearchCancelled(f"OMDB lookup cancelled for {title!r}")

    if context.quota_exhausted:
        raise OmdbQuotaExceeded("OMDB quota already exhausted for this job")

    cache_key = context.cache_key(title, year, type_, family_safe)
    hit, cached = context.get_cached(cache_key)
    if hit:
        logger.debug("OMDB cache hit for %r (year=%s, type=%s)", title, year, type_)
        return cached

    try:
        result = _omdb_v2_lookup(
            title, year, api_key, type_, context=context,
            family_safe=family_safe,
        )
    except OmdbQuotaExceeded:
        context.mark_quota_exhausted()
        raise

    context.set_cached(cache_key, result)
    return result


def _omdb_v2_lookup(
    title: str,
    year: int | None,
    api_key: str,
    type_: str | None,
    context: OmdbSearchContext | None = None,
    family_safe: bool = False,
) -> tuple[str, str] | None:
    """Execute the compact OMDB v2 request chain for one query."""
    result = _omdb_v2_exact(
        title, year, api_key, type_, context=context, family_safe=family_safe,
    )
    if result is not None:
        return result

    result = _omdb_v2_search_fallback(
        title, year, api_key, type_, context=context,
        family_safe=family_safe,
    )
    if result is not None:
        return result

    if type_ is None:
        # Final fallback — legacy s= without year/type
        logger.info("OMDB v2 final fallback for %r — s= without year/type", title)
        results = _omdb_search(title, None, api_key, context=context)
        if results is not None:
            best = _pick_best_candidate(results, title, year)
            if best is not None:
                poster_url = _poster_for_candidate(
                    best, api_key, context=context,
                    title=title, year=year, family_safe=family_safe,
                )
                if poster_url is not None:
                    logger.info(
                        "OMDB poster found for %r (final fallback, match %s): %s",
                        title, best.get("Title", "?"), poster_url,
                    )
                    return (poster_url, "omdb")

    logger.info("OMDB poster not found for %r (year=%s)", title, year)
    return None


def _omdb_v2_exact(
    title: str,
    year: int | None,
    api_key: str,
    type_: str | None,
    context: OmdbSearchContext | None = None,
    family_safe: bool = False,
) -> tuple[str, str] | None:
    """Step 1: exact ``?t=`` query with strict response validation."""
    result = _omdb_get(
        title, year, api_key, exact=True, type_=type_, context=context,
    )
    if result is None:
        return None

    if not _exact_response_matches(result, title, year, type_):
        logger.info(
            "OMDB exact response rejected for %r: got Title=%r Year=%r Type=%r",
            title, result.get("Title"), result.get("Year"), result.get("Type"),
        )
        return None

    if family_safe and not _is_family_safe_result(result):
        logger.info(
            "OMDB exact poster rejected for family-safe %r (Rated=%r Genre=%r)",
            title, result.get("Rated"), result.get("Genre"),
        )
        return None

    poster_url = _extract_poster(result)
    if poster_url is not None:
        type_tag = f" type={type_}" if type_ else ""
        logger.info(
            "OMDB poster found for %r (exact%s): %s",
            title, type_tag, poster_url,
        )
        return (poster_url, "omdb")
    return None


def _omdb_v2_search_fallback(
    title: str,
    year: int | None,
    api_key: str,
    type_: str | None,
    context: OmdbSearchContext | None = None,
    family_safe: bool = False,
) -> tuple[str, str] | None:
    """Steps 2–3: ``?s=`` search + ``?i=`` IMDb ID lookup."""
    results = _omdb_get(
        title, year, api_key, exact=False, type_=type_, context=context,
    )
    if results is None:
        return None

    raw_results: object = results.get("Search")
    if raw_results is None:
        return None

    candidates = cast(list[dict[str, object]], raw_results)
    if not candidates:
        return None

    best = _pick_best_candidate(candidates, title, year)
    if best is None:
        return None

    if family_safe:
        details = _family_safe_details(best, api_key, context, title, year)
        if details is None:
            logger.info(
                "OMDB family-safe candidate rejected for %r (match %s)",
                title, best.get("Title", "?"),
            )
            return None
        poster_url = _extract_poster(details) or _extract_poster(best)
        if poster_url is not None:
            type_tag = f" type={type_}" if type_ else ""
            logger.info(
                "OMDB poster found for %r (search%s, family-safe match %s): %s",
                title, type_tag, best.get("Title", "?"), poster_url,
            )
            return (poster_url, "omdb")
        return None

    # Step 2: best candidate already has a poster
    poster_url = _extract_poster(best)
    if poster_url is not None:
        type_tag = f" type={type_}" if type_ else ""
        logger.info(
            "OMDB poster found for %r (search%s, match %s): %s",
            title, type_tag, best.get("Title", "?"), poster_url,
        )
        return (poster_url, "omdb")

    # Step 3: IMDb ID lookup from best candidate
    imdb_id: object = best.get("imdbID")
    if imdb_id and isinstance(imdb_id, str) and imdb_id.startswith("tt"):
        imdb_result = _omdb_get_by_imdb_id(imdb_id, api_key, context=context)
        if imdb_result is not None:
            poster_url = _extract_poster(imdb_result)
            if poster_url is not None:
                logger.info(
                    "OMDB poster found for %r (imdb=%s): %s",
                    title, imdb_id, poster_url,
                )
                return (poster_url, "omdb")

    return None


def _poster_for_candidate(
    best: dict[str, object],
    api_key: str,
    *,
    context: OmdbSearchContext | None,
    title: str,
    year: int | None,
    family_safe: bool,
) -> str | None:
    """Return a validated poster URL for a search candidate."""
    if family_safe:
        details = _family_safe_details(best, api_key, context, title, year)
        if details is None:
            return None
        return _extract_poster(details) or _extract_poster(best)
    return _extract_poster(best)


def _family_safe_details(
    candidate: dict[str, object],
    api_key: str,
    context: OmdbSearchContext | None,
    title: str,
    year: int | None,
) -> dict[str, object] | None:
    """Fetch full details for *candidate* and verify family safety."""
    imdb_id: object = candidate.get("imdbID")
    if not isinstance(imdb_id, str) or not imdb_id.startswith("tt"):
        return None
    details = _omdb_get_by_imdb_id(imdb_id, api_key, context=context)
    if details is None:
        return None
    if not _is_family_safe_result(details):
        return None
    details_title: object = details.get("Title")
    if (
        isinstance(details_title, str)
        and details_title
        and _title_match_score(
            canonical_title(title), canonical_title(details_title),
        ) is None
    ):
        return None
    if year is not None and _year_matches(details.get("Year"), year) is False:
        return None
    return details


def _pick_best_candidate(
    candidates: list[dict[str, object]],
    title: str,
    year: int | None,
) -> dict[str, object] | None:
    """Pick the single best matching candidate from ``?s=`` search results.

    Requires a meaningful normalised-title match, enforces the year when the
    request year is known and rejects ambiguous ties (several equally good
    candidates).
    """
    if not candidates or not _is_searchable_title(title):
        return None

    query_canonical = canonical_title(title)
    scored: list[tuple[int, dict[str, object]]] = []

    for candidate in candidates:
        if year is not None and _year_matches(candidate.get("Year"), year) is not True:
            continue
        c_title: object = candidate.get("Title", "")
        if not isinstance(c_title, str):
            continue
        score = _title_match_score(query_canonical, canonical_title(c_title))
        if score is None:
            continue
        scored.append((score, candidate))

    if not scored:
        return None

    max_score = max(score for score, _ in scored)
    best = [candidate for score, candidate in scored if score == max_score]
    if len(best) != 1:
        return None
    return best[0]


def _extract_years(value: object) -> list[int]:
    """Extract 4-digit years from an OMDB ``Year`` value."""
    return [int(y) for y in re.findall(r"(?:19|20)\d{2}", str(value or ""))]


def _year_matches(value: object, requested: int) -> bool | None:
    """Compare an OMDB year/range with *requested*.

    Returns ``None`` when the response carries no parseable year.
    """
    years = _extract_years(value)
    if not years:
        return None
    if len(years) >= 2 and years[0] <= requested <= years[-1]:
        return True
    return requested in years


def _exact_response_matches(
    result: dict[str, object],
    title: str,
    year: int | None,
    type_: str | None,
) -> bool:
    """Strictly validate an exact OMDB response against the query."""
    response_title: object = result.get("Title")
    if not isinstance(response_title, str) or not response_title:
        return False
    if canonical_title(title) != canonical_title(response_title):
        return False
    if year is not None and _year_matches(result.get("Year"), year) is False:
        return False
    if type_:
        response_type = str(result.get("Type", "") or "").strip().casefold()
        if response_type and response_type != type_.casefold():
            return False
    return True


_FAMILY_BLOCKED_RATINGS = frozenset({"R", "NC-17", "X", "TV-MA"})


def _is_family_safe_result(result: dict[str, object]) -> bool:
    """Return ``False`` for adult ratings or Horror genre."""
    rated = str(result.get("Rated", "") or "").strip().upper()
    if rated in _FAMILY_BLOCKED_RATINGS:
        return False
    genre = str(result.get("Genre", "") or "").casefold()
    return "horror" not in genre and "ужас" not in genre


def _title_match_score(query_canonical: str, candidate_canonical: str) -> int | None:
    """Score a normalised title match, or ``None`` when it is too loose."""
    if not query_canonical or not candidate_canonical:
        return None
    if query_canonical == candidate_canonical:
        return 100
    query_tokens = set(query_canonical.split())
    candidate_tokens = set(candidate_canonical.split())
    common = query_tokens & candidate_tokens
    significant = [
        token for token in common
        if len(token) >= 2 and any(ch.isalpha() for ch in token)
    ]
    if not significant:
        return None
    union = query_tokens | candidate_tokens
    jaccard = len(common) / len(union)
    if jaccard < 0.6:
        return None
    return int(jaccard * 90) + min(len(significant), 3)


# ---------------------------------------------------------------------------
# Poster search — legacy API
# ---------------------------------------------------------------------------


def omdb_search_poster(
    title: str,
    year: int | None,
    api_key: str,
) -> tuple[str, str] | None:
    """Search OMDB for a poster URL matching *title* and optional *year*.

    Returns ``(poster_url, source)`` on success, or ``None`` if no poster
    is found.  The source string is ``"omdb"``.

    Uses a two-level strategy:
    1. Exact title match via ``?t=title&y=year``.
    2. Fuzzy search via ``?s=title&y=year`` if exact match yields no poster.

    This is best-effort — network errors, missing results, or invalid API
    keys are logged and return ``None`` rather than raising.

    .. note::
       New code should prefer :func:`omdb_search_poster_v2` which supports
       ``type=`` filtering and ``i=`` (IMDb ID) fallback.
    """
    # Level 1 — exact title match
    result = _omdb_get(title, year, api_key, exact=True)
    if result is not None:
        poster_url = _extract_poster(result)
        if poster_url is not None:
            logger.info("OMDB poster found for %r (exact): %s", title, poster_url)
            return (poster_url, "omdb")

    # Level 2 — fuzzy search
    results = _omdb_search(title, year, api_key)
    if results is not None:
        for r in results:
            poster_url = _extract_poster(r)
            if poster_url is not None:
                movie_title = r.get("Title", "?")
                logger.info(
                    "OMDB poster found for %r (fuzzy match %r): %s",
                    title, movie_title, poster_url,
                )
                return (poster_url, "omdb")

    logger.info("OMDB poster not found for %r (year=%s)", title, year)
    return None


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _is_quota_error(err: str) -> bool:
    """Return ``True`` if an OMDB error message means quota exhaustion."""
    low = err.lower()
    return "request limit reached" in low or "limit reached" in low


def _is_invalid_api_key_error(err: str) -> bool:
    """Return ``True`` if an OMDB error message means an invalid API key."""
    low = err.lower()
    return "invalid api key" in low or "invalid key" in low


_MAX_ERROR_BODY_BYTES = 4096
_MAX_ERROR_TEXT_CHARS = 512


def _extract_error_message(raw: bytes | str) -> str | None:
    """Extract ``Error`` from an OMDB JSON error body, if present.

    Empty bodies return ``None``.  Non-JSON bodies (e.g. a proxy error page)
    are decoded up to a bounded length so known markers such as
    ``Request limit reached!`` / ``Invalid API key!`` can still be
    recognised; arbitrary HTML simply won't match either marker.
    """
    if isinstance(raw, bytes):
        text = raw.decode("utf-8", errors="replace")
    elif isinstance(raw, str):
        text = raw
    else:
        return None
    text = text.strip()
    if not text:
        return None
    try:
        data = json.loads(text)
    except Exception:
        return text[:_MAX_ERROR_TEXT_CHARS]
    if isinstance(data, dict):
        err = data.get("Error")
        if isinstance(err, str) and err:
            return err
    return None


def _read_response_fragment(resp: object, limit: int = _MAX_ERROR_BODY_BYTES) -> bytes:
    """Read at most *limit* bytes from a response/HTTPError body, safely."""
    try:
        raw = resp.read(limit)  # type: ignore[attr-defined]
    except Exception:
        return b""
    if isinstance(raw, bytes):
        return raw
    if isinstance(raw, str):
        return raw.encode("utf-8", errors="replace")
    return b""


def _raise_if_cancelled(
    cancel_event: threading.Event | None,
    label: str,
) -> None:
    if cancel_event is not None and cancel_event.is_set():
        logger.info("OMDB %s cancelled before next attempt", label)
        raise OmdbSearchCancelled(f"OMDB lookup cancelled for {label!r}")


def _wait_before_retry(
    delay: float,
    cancel_event: threading.Event | None,
    label: str,
) -> None:
    """Wait *delay* seconds unless cancelled; raise on cancellation."""
    if cancel_event is not None:
        _raise_if_cancelled(cancel_event, label)
        if delay > 0 and cancel_event.wait(delay):
            logger.info("OMDB %s cancelled during retry backoff", label)
            raise OmdbSearchCancelled(f"OMDB lookup cancelled for {label!r}")
        return
    if delay > 0:
        time.sleep(delay)


def _raise_if_quota_error(err: str, label: str) -> None:
    """Raise :class:`OmdbQuotaExceeded` (with one warning) on quota errors."""
    if _is_quota_error(err):
        logger.warning("OMDB quota exhausted for %r: %s", label, err)
        raise OmdbQuotaExceeded(err)


def _is_transient_http_status(status: int) -> bool:
    """Return ``True`` for HTTP statuses worth retrying (429, all 5xx)."""
    return status == 429 or 500 <= status <= 599


def _retry_delay(attempt: int) -> float:
    """Return the backoff before the next retry after failed *attempt*.

    Exponential from ``OMDB_RETRY_BASE_DELAY`` capped at
    ``OMDB_RETRY_MAX_DELAY``, with a small jitter.  Returns ``0.0`` when the
    base delay is zero (used by tests to disable pauses).
    """
    base = OMDB_RETRY_BASE_DELAY
    if base <= 0:
        return 0.0
    delay = min(OMDB_RETRY_MAX_DELAY, base * (2 ** (attempt - 1)))
    return min(OMDB_RETRY_MAX_DELAY, delay * random.uniform(1.0, 1.2))


def _log_retry(
    label: str,
    attempt: int,
    max_attempts: int,
    reason: str,
    delay: float,
) -> None:
    logger.warning(
        "OMDB %s attempt %d/%d — transient error (%s); retrying in %.2fs",
        label, attempt, max_attempts, reason, delay,
    )


def _omdb_request(
    params: dict[str, str],
    label: str,
    context: OmdbSearchContext | None = None,
    *,
    cancel_event: threading.Event | None = None,
) -> dict[str, object] | None:
    """Perform one OMDB request, translating errors to the public contract.

    Transient failures (network errors/timeouts, ``http.client.HTTPException``
    such as ``BadStatusLine``, and HTTP 429/5xx) are retried up to
    ``OMDB_MAX_ATTEMPTS`` times with a short backoff.  Quota exhaustion
    raises :class:`OmdbQuotaExceeded` immediately (no retry); invalid API
    keys, other 4xx responses, "not found" and other failures are logged and
    return ``None``.

    When *context* (or *cancel_event*) carries a cancel signal, the event is
    checked before the first attempt, between attempts and while waiting the
    backoff — cancellation raises :class:`OmdbSearchCancelled` without any
    further network call.  If the shared context reports the quota already
    exhausted, no new attempt is started either.
    """
    if cancel_event is None and context is not None:
        cancel_event = context.cancel_event

    url = f"{OMDB_API_BASE}/?{urlencode(params)}"
    req = Request(url, headers={"Accept": "application/json"})
    max_attempts = max(1, OMDB_MAX_ATTEMPTS)

    for attempt in range(1, max_attempts + 1):
        is_last = attempt >= max_attempts
        _raise_if_cancelled(cancel_event, label)
        if context is not None and context.quota_exhausted:
            raise OmdbQuotaExceeded("OMDB quota already exhausted for this job")
        try:
            resp = urlopen(req, timeout=OMDB_REQUEST_TIMEOUT)

            if resp.status != 200:
                status = int(resp.status)
                raw = _read_response_fragment(resp)
                err = _extract_error_message(raw)
                if err is not None:
                    _raise_if_quota_error(err, label)
                    if _is_invalid_api_key_error(err):
                        logger.warning(
                            "OMDB invalid API key for %r: %s", label, err,
                        )
                        return None
                if _is_transient_http_status(status) and not is_last:
                    delay = _retry_delay(attempt)
                    _log_retry(label, attempt, max_attempts, f"HTTP {status}", delay)
                    _wait_before_retry(delay, cancel_event, label)
                    continue
                logger.warning("OMDB %s returned %s", label, status)
                return None

            raw_body = resp.read().decode("utf-8")
            parsed: object = json.loads(raw_body)
            if not isinstance(parsed, dict):
                logger.warning("OMDB %s returned a non-object response", label)
                return None
            body = cast(dict[str, object], parsed)

            # OMDB returns {"Response": "False", "Error": "..."} on failure
            if body.get("Response") == "False":
                err = str(body.get("Error", "unknown error"))
                _raise_if_quota_error(err, label)
                if _is_invalid_api_key_error(err):
                    logger.warning("OMDB invalid API key for %r: %s", label, err)
                    return None
                logger.warning("OMDB %s — %s", label, err)
                return None

            return body
        except OmdbQuotaExceeded:
            raise
        except OmdbSearchCancelled:
            raise
        except HTTPError as exc:
            raw = _read_response_fragment(exc)
            err = _extract_error_message(raw)
            if err is not None:
                _raise_if_quota_error(err, label)
                if _is_invalid_api_key_error(err):
                    logger.warning("OMDB invalid API key for %r: %s", label, err)
                    return None
            if _is_transient_http_status(exc.code) and not is_last:
                delay = _retry_delay(attempt)
                _log_retry(label, attempt, max_attempts, f"HTTP {exc.code}", delay)
                _wait_before_retry(delay, cancel_event, label)
                continue
            logger.warning("OMDB %s returned HTTP %s", label, exc.code)
            return None
        except (
            URLError,
            TimeoutError,
            ConnectionError,
            OSError,
            http.client.HTTPException,
        ) as exc:
            if not is_last:
                delay = _retry_delay(attempt)
                reason = str(exc) or type(exc).__name__
                _log_retry(label, attempt, max_attempts, reason, delay)
                _wait_before_retry(delay, cancel_event, label)
                continue
            logger.exception(
                "OMDB request for %r — network error (check internet / proxy / firewall)",
                label,
            )
            return None
        except Exception:
            logger.exception("OMDB request for %r failed", label)
            return None

    return None


def _omdb_get(
    title: str,
    year: int | None,
    api_key: str,
    exact: bool = True,
    type_: str | None = None,
    context: OmdbSearchContext | None = None,
) -> dict[str, object] | None:
    """Query OMDB by title.

    If *exact* is ``True``, uses ``?t=`` parameter (single result).
    Otherwise uses ``?s=`` parameter (search, returns list).

    *type_* — optional OMDB ``type`` filter: ``"movie"``, ``"series"``,
    or ``"episode"``.  When ``None``, no type filter is sent.

    Returns the parsed JSON body on success, or ``None`` on error.
    Raises :class:`OmdbQuotaExceeded` when the OMDB quota is exhausted and
    :class:`OmdbSearchCancelled` when *context*'s cancel event is set.
    """
    params: dict[str, str] = {"apikey": api_key}
    if exact:
        params["t"] = title
    else:
        params["s"] = title
    if year is not None:
        params["y"] = str(year)
    if type_ is not None:
        params["type"] = type_
    return _omdb_request(params, title, context)


def _omdb_get_by_imdb_id(
    imdb_id: str,
    api_key: str,
    context: OmdbSearchContext | None = None,
) -> dict[str, object] | None:
    """Query OMDB by IMDb ID (``?i=`` parameter).

    Returns the parsed JSON body on success, or ``None`` on error.
    Raises :class:`OmdbQuotaExceeded` when the OMDB quota is exhausted and
    :class:`OmdbSearchCancelled` when *context*'s cancel event is set.
    """
    params: dict[str, str] = {"apikey": api_key, "i": imdb_id}
    return _omdb_request(params, imdb_id, context)


def _omdb_search(
    title: str,
    year: int | None,
    api_key: str,
    type_: str | None = None,
    context: OmdbSearchContext | None = None,
) -> list[dict[str, object]] | None:
    """Search OMDB for movies matching *title* and optional *year*.

    *type_* — optional OMDB ``type`` filter.

    Returns a list of result dicts (each containing at least ``Title``,
    ``Year``, ``imdbID``, ``Poster``), or ``None`` if no results.
    """
    body = _omdb_get(
        title, year, api_key, exact=False, type_=type_, context=context,
    )
    if body is None:
        return None

    raw_results: object = body.get("Search")
    if raw_results is None:
        return None

    results = cast(list[dict[str, object]], raw_results)
    return results if results else None


def _extract_poster(result: dict[str, object]) -> str | None:
    """Extract a poster URL from an OMDB result dict.

    OMDB returns ``"N/A"`` when no poster is available.
    """
    raw: object = result.get("Poster", "N/A")
    poster = cast(str, raw)
    if poster and poster != "N/A":
        return poster
    return None
