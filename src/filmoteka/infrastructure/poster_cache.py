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
import ipaddress
import logging
import os
import socket
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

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

# Redirects are followed manually (see :func:`_open_with_safe_redirects`) so
# every hop is validated before a connection is made.  ``MAX_REDIRECTS`` bounds
# the chain; ordinary http->https CDN redirects are still allowed.
MAX_REDIRECTS = 5
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})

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


class _NoRedirectHandler(HTTPRedirectHandler):
    """Redirect handler that never follows redirects automatically.

    Automatic following would bypass URL validation for intermediate hops
    (for example a public URL redirecting to a private address or
    ``file://``).  :func:`_open_with_safe_redirects` handles redirects one
    hop at a time instead.
    """

    def redirect_request(
        self,
        req: Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        return None


_NO_REDIRECT_OPENER = build_opener(_NoRedirectHandler())


def urlopen(request: Request, timeout: float = DOWNLOAD_TIMEOUT_SECONDS) -> Any:
    """Open *request* without following redirects (single validated hop)."""
    return _NO_REDIRECT_OPENER.open(request, timeout=timeout)


def _resolve_host(host: str) -> list[str]:
    """Resolve *host* to IP address strings using the system resolver."""
    infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    addresses: list[str] = []
    for info in infos:
        address = str(info[4][0])
        if address not in addresses:
            addresses.append(address)
    return addresses


def _is_public_address(
    address: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> bool:
    """Return ``True`` only for globally routable unicast addresses."""
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return (
        address.is_global
        and not address.is_private
        and not address.is_loopback
        and not address.is_link_local
        and not address.is_multicast
        and not address.is_reserved
        and not address.is_unspecified
    )


def _validate_poster_url(url: str) -> str | None:
    """Return a reason string if *url* must not be fetched, else ``None``.

    Only ``http``/``https`` URLs whose host resolves exclusively to public
    addresses are allowed.  Private, loopback, link-local, multicast, reserved
    and unspecified addresses are rejected (SSRF hardening), as are empty or
    unresolvable hosts.  Literal IPs are resolved/checked the same way as
    domain names.
    """
    try:
        parsed = urlparse(url)
        host = parsed.hostname
    except ValueError:
        return "invalid URL"
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return "unsupported URL"
    if not host:
        return "missing host"
    try:
        addresses = _resolve_host(host)
    except (OSError, ValueError) as exc:
        return f"cannot resolve host {host!r}: {exc}"
    if not addresses:
        return f"host {host!r} resolved to no addresses"
    for raw_address in addresses:
        try:
            address = ipaddress.ip_address(raw_address)
        except ValueError:
            return f"invalid address {raw_address!r} for host {host!r}"
        if not _is_public_address(address):
            return f"non-public address {raw_address} for host {host!r}"
    return None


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


def _open_with_safe_redirects(url: str) -> Any:
    """Open *url*, following redirects manually with validation per hop.

    Each redirect target is checked with :func:`_validate_poster_url` before
    it is requested: only ``http``/``https`` to public addresses is allowed,
    and the chain is bounded by :data:`MAX_REDIRECTS`.  Unsafe or excessive
    redirects raise :class:`_PosterPayloadError` (permanent, not retried).
    """
    current_url = url
    for redirect_count in range(MAX_REDIRECTS + 1):
        request = Request(current_url, headers={"User-Agent": "Filmoteka/0.1"})
        try:
            return urlopen(request, timeout=DOWNLOAD_TIMEOUT_SECONDS)  # noqa: S310
        except HTTPError as exc:
            if exc.code not in _REDIRECT_STATUSES:
                raise
            location = (
                exc.headers.get("Location")
                if exc.headers is not None
                else None
            )
            with contextlib.suppress(Exception):
                exc.close()
            if not location:
                raise
            if redirect_count >= MAX_REDIRECTS:
                raise _PosterPayloadError(
                    f"too many redirects (limit {MAX_REDIRECTS})",
                ) from exc
            next_url = urljoin(current_url, location)
            reason = _validate_poster_url(next_url)
            if reason is not None:
                raise _PosterPayloadError(
                    f"unsafe redirect to {next_url!r}: {reason}",
                ) from exc
            current_url = next_url
    raise _PosterPayloadError(f"too many redirects (limit {MAX_REDIRECTS})")


def _download_once(stem: str, url: str) -> Path:
    """Fetch *url* once and atomically store it under *stem*.

    Returns the saved path.  Network errors propagate unchanged; invalid
    payloads and unsafe redirects raise :class:`_PosterPayloadError`.
    """
    tmp_path: Path | None = None
    try:
        with _open_with_safe_redirects(url) as resp:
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

    unsafe_reason = _validate_poster_url(url)
    if unsafe_reason is not None:
        _logger.warning(
            "Poster cache: rejected URL for %s (%s): %r",
            stem, unsafe_reason, url,
        )
        return PosterFetchResult(STATUS_PERMANENT, error=unsafe_reason)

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
