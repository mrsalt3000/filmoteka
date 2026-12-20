"""Local poster cache — best-effort download and lookup of poster images.

Posters are stored under ``settings.posters_dir`` with a deterministic
filename derived from the entity kind and id (``film_<id>.<ext>`` or
``series_<id>.<ext>``), so no schema change is required.  Downloads are
strictly best-effort: every failure is logged and swallowed so catalog
saving and imports never break when the external CDN is unavailable.
"""

from __future__ import annotations

import contextlib
import http.client
import logging
import os
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from filmoteka.infrastructure.settings import settings

_logger = logging.getLogger(__name__)

ALLOWED_KINDS = frozenset({"film", "series"})

ALLOWED_CONTENT_TYPES: dict[str, str] = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
}

CONTENT_TYPE_BY_SUFFIX: dict[str, str] = {
    ".jpg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
}

POSTER_SUFFIXES: tuple[str, ...] = (".jpg", ".png", ".webp", ".gif")

MAX_POSTER_BYTES = 5 * 1024 * 1024
DOWNLOAD_TIMEOUT_SECONDS = 10
_CHUNK_SIZE = 64 * 1024

# Retries for transient download failures (timeouts, connection errors,
# malformed HTTP responses, HTTP 429/5xx).  Permanent failures — HTTP 404/410
# (dead link), other 4xx and invalid payloads — are never retried.  Tests may
# set ``RETRY_BACKOFF_SECONDS`` to ``0`` to skip sleeps and/or lower
# ``DOWNLOAD_ATTEMPTS``.
DOWNLOAD_ATTEMPTS = 3
RETRY_BACKOFF_SECONDS = 0.3
RETRY_MAX_BACKOFF_SECONDS = 1.0

# Outcome statuses returned by :func:`cache_poster_result`.
STATUS_CACHED = "cached"
STATUS_DEAD = "dead"            # HTTP 404/410 — the stored link is dead
STATUS_TRANSIENT = "transient"  # transient error after all retries
STATUS_PERMANENT = "permanent"  # non-retryable failure (4xx, bad payload…)

DEAD_HTTP_STATUSES = frozenset({404, 410})


@dataclass(frozen=True)
class PosterFetchResult:
    """Outcome of one poster download attempt sequence."""

    status: str
    path: Path | None = None
    error: str | None = None
    attempts: int = 0


class _PosterPayloadError(Exception):
    """Non-retryable failure while validating the downloaded payload."""


def _posters_root() -> Path:
    root = settings.posters_dir
    if not root.is_absolute():
        root = Path.cwd() / root
    return root


def _stem(kind: str, entity_id: int) -> str | None:
    if kind not in ALLOWED_KINDS or entity_id <= 0:
        return None
    return f"{kind}_{entity_id}"


def poster_path(kind: str, entity_id: int) -> Path | None:
    """Return the cached poster file for *kind*/*entity_id*, or ``None``."""
    stem = _stem(kind, entity_id)
    if stem is None:
        return None
    root = _posters_root()
    for suffix in POSTER_SUFFIXES:
        candidate = root / f"{stem}{suffix}"
        if candidate.is_file():
            return candidate
    return None


def _normalise_content_type(raw: str | None) -> str:
    if not raw:
        return ""
    return raw.split(";", 1)[0].strip().lower()


def _is_transient_http_status(status: int) -> bool:
    return status == 429 or 500 <= status <= 599


def _classify_error(exc: BaseException) -> str:
    """Map a download exception to a :data:`PosterFetchResult` status."""
    if isinstance(exc, HTTPError):
        if exc.code in DEAD_HTTP_STATUSES:
            return STATUS_DEAD
        if _is_transient_http_status(exc.code):
            return STATUS_TRANSIENT
        return STATUS_PERMANENT
    if isinstance(
        exc,
        (
            URLError,
            TimeoutError,
            ConnectionError,
            OSError,
            http.client.HTTPException,
        ),
    ):
        return STATUS_TRANSIENT
    return STATUS_PERMANENT


def _retry_delay(attempt: int) -> float:
    """Return the backoff before the next retry after failed *attempt*.

    Exponential from ``RETRY_BACKOFF_SECONDS`` capped at
    ``RETRY_MAX_BACKOFF_SECONDS``.  Returns ``0.0`` when the base delay is
    zero (used by tests to disable pauses).
    """
    base = RETRY_BACKOFF_SECONDS
    if base <= 0:
        return 0.0
    return min(RETRY_MAX_BACKOFF_SECONDS, base * (2 ** (attempt - 1)))


def _download_once(stem: str, url: str) -> Path:
    """Fetch *url* once and atomically store it under *stem*.

    Returns the saved path.  Network errors propagate unchanged; invalid
    payloads raise :class:`_PosterPayloadError`.
    """
    tmp_path: Path | None = None
    try:
        request = Request(url, headers={"User-Agent": "Filmoteka/0.1"})
        with urlopen(request, timeout=DOWNLOAD_TIMEOUT_SECONDS) as resp:  # noqa: S310
            content_type = _normalise_content_type(resp.headers.get("Content-Type"))
            suffix = ALLOWED_CONTENT_TYPES.get(content_type)
            if suffix is None:
                raise _PosterPayloadError(
                    f"unsupported Content-Type {content_type!r}",
                )

            raw_length = resp.headers.get("Content-Length")
            if raw_length is not None:
                try:
                    declared = int(raw_length)
                except ValueError:
                    declared = 0
                if declared > MAX_POSTER_BYTES:
                    raise _PosterPayloadError(
                        f"too large ({declared} bytes)",
                    )

            root = _posters_root()
            root.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                prefix=f".{stem}.", suffix=".tmp", dir=root,
            )
            tmp_path = Path(tmp_name)
            total = 0
            with os.fdopen(fd, "wb") as fh:
                while True:
                    chunk = resp.read(_CHUNK_SIZE)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_POSTER_BYTES:
                        raise _PosterPayloadError(
                            f"exceeds {MAX_POSTER_BYTES} bytes",
                        )
                    fh.write(chunk)
                fh.flush()
                os.fsync(fh.fileno())

        destination = root / f"{stem}{suffix}"
        os.replace(tmp_path, destination)
        tmp_path = None
        for other_suffix in POSTER_SUFFIXES:
            if other_suffix == suffix:
                continue
            old = root / f"{stem}{other_suffix}"
            if old.exists():
                old.unlink(missing_ok=True)
        return destination
    finally:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)


def cache_poster_result(
    kind: str, entity_id: int, url: str | None
) -> PosterFetchResult:
    """Download *url* into the local poster cache with retries.

    Transient failures (timeouts, connection errors, ``URLError``,
    ``http.client.HTTPException``, HTTP 429 and 5xx) are retried up to
    ``DOWNLOAD_ATTEMPTS`` times with a short backoff.  Permanent failures —
    HTTP 404/410 (``dead``), other 4xx (``permanent``) and invalid payloads —
    are not retried.  The outcome is returned as a :class:`PosterFetchResult`;
    this function never raises for network or payload errors.
    """
    stem = _stem(kind, entity_id)
    if stem is None or not url:
        return PosterFetchResult(
            STATUS_PERMANENT, error="invalid kind/id or empty URL",
        )

    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        _logger.warning("Poster cache: unsupported URL for %s: %r", stem, url)
        return PosterFetchResult(STATUS_PERMANENT, error="unsupported URL")

    max_attempts = max(1, DOWNLOAD_ATTEMPTS)
    for attempt in range(1, max_attempts + 1):
        is_last = attempt >= max_attempts
        try:
            path = _download_once(stem, url)
        except _PosterPayloadError as exc:
            _logger.warning(
                "Poster cache: %s for %s: %s", stem, exc, url,
            )
            return PosterFetchResult(
                STATUS_PERMANENT, error=str(exc), attempts=attempt,
            )
        except Exception as exc:  # noqa: BLE001 — best-effort cache never raises
            status = _classify_error(exc)
            if status == STATUS_TRANSIENT and not is_last:
                delay = _retry_delay(attempt)
                _logger.warning(
                    "Poster cache: %s attempt %d/%d failed for %s (%s); "
                    "retrying in %.2fs",
                    stem, attempt, max_attempts, url, exc, delay,
                )
                if delay > 0:
                    time.sleep(delay)
                continue
            _logger.warning(
                "Poster cache: download %s for %s (%s): %s",
                status, stem, url, exc,
            )
            return PosterFetchResult(
                status, error=str(exc), attempts=attempt,
            )
        else:
            return PosterFetchResult(
                STATUS_CACHED, path=path, attempts=attempt,
            )
    # The loop always returns on its last iteration; kept for completeness.
    return PosterFetchResult(
        STATUS_TRANSIENT, error="download failed", attempts=max_attempts,
    )


def cache_poster(kind: str, entity_id: int, url: str | None) -> Path | None:
    """Download *url* into the local poster cache.

    Best-effort wrapper around :func:`cache_poster_result`: returns the saved
    path on success, or ``None`` on any failure (bad scheme, network error,
    unsupported content type, oversized payload, wrong kind/id).  Never raises.
    """
    return cache_poster_result(kind, entity_id, url).path
