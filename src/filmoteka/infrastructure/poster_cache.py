"""Local poster cache — best-effort download and lookup of poster images.

Posters are stored under ``settings.posters_dir`` with a deterministic
filename derived from the entity kind and id (``film_<id>.<ext>`` or
``series_<id>.<ext>``), so no schema change is required.  Downloads are
strictly best-effort: every failure is logged and swallowed so catalog
saving and imports never break when the external CDN is unavailable.
"""

from __future__ import annotations

import contextlib
import logging
import os
import tempfile
from pathlib import Path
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


def cache_poster(kind: str, entity_id: int, url: str | None) -> Path | None:
    """Download *url* into the local poster cache.

    Best-effort: returns the saved path on success, or ``None`` on any
    failure (bad scheme, network error, unsupported content type,
    oversized payload, wrong kind/id).  Never raises.
    """
    stem = _stem(kind, entity_id)
    if stem is None or not url:
        return None

    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        _logger.warning("Poster cache: unsupported URL for %s: %r", stem, url)
        return None

    tmp_path: Path | None = None
    destination: Path | None = None
    try:
        request = Request(url, headers={"User-Agent": "Filmoteka/0.1"})
        with urlopen(request, timeout=DOWNLOAD_TIMEOUT_SECONDS) as resp:  # noqa: S310
            content_type = _normalise_content_type(resp.headers.get("Content-Type"))
            suffix = ALLOWED_CONTENT_TYPES.get(content_type)
            if suffix is None:
                _logger.warning(
                    "Poster cache: unsupported Content-Type %r for %s",
                    content_type, stem,
                )
                return None

            raw_length = resp.headers.get("Content-Length")
            if raw_length is not None:
                try:
                    declared = int(raw_length)
                except ValueError:
                    declared = 0
                if declared > MAX_POSTER_BYTES:
                    _logger.warning(
                        "Poster cache: %s is too large (%d bytes)", stem, declared,
                    )
                    return None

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
                        _logger.warning(
                            "Poster cache: %s exceeds %d bytes",
                            stem, MAX_POSTER_BYTES,
                        )
                        return None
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
    except Exception as exc:  # noqa: BLE001 — best-effort cache must never raise
        _logger.warning("Poster cache: download failed for %s (%s): %s", stem, url, exc)
        return None
    finally:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)
