"""Unit tests for the local poster cache."""

from __future__ import annotations

import ipaddress
import socket
from http.client import BadStatusLine, RemoteDisconnected
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request

import pytest

from filmoteka.infrastructure import poster_cache
from filmoteka.infrastructure.poster_cache import (
    cache_poster,
    cache_poster_result,
    poster_path,
)
from filmoteka.infrastructure.settings import settings


class _FakeResponse:
    def __init__(
        self,
        body: bytes = b"",
        content_type: str | None = "image/jpeg",
        content_length: int | None = None,
    ) -> None:
        self._body = body
        self.headers: dict[str, str] = {}
        if content_type is not None:
            self.headers["Content-Type"] = content_type
        if content_length is not None:
            self.headers["Content-Length"] = str(content_length)

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *exc: object) -> bool:
        return False

    def read(self, n: int = -1) -> bytes:
        if not self._body:
            return b""
        if n < 0:
            chunk, self._body = self._body, b""
            return chunk
        chunk, self._body = self._body[:n], self._body[n:]
        return chunk


def _fake_getaddrinfo(
    host: str, port: object, *args: object, **kwargs: object
) -> list[tuple[Any, ...]]:
    """Deterministic resolver: literal IPs as-is, names -> public test IP."""
    try:
        ipaddress.ip_address(host)
        address = host
    except ValueError:
        address = "93.184.216.34"
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    sockaddr = (address, 0, 0, 0) if family == socket.AF_INET6 else (address, 0)
    return [(family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", sockaddr)]


@pytest.fixture(autouse=True)
def _posters_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "posters"
    monkeypatch.setattr(settings, "posters_dir", root)
    # Keep retry tests fast: no real backoff sleeps.
    monkeypatch.setattr(poster_cache, "RETRY_BACKOFF_SECONDS", 0.0)
    # Never resolve poster hostnames against real DNS in unit tests.
    monkeypatch.setattr(poster_cache.socket, "getaddrinfo", _fake_getaddrinfo)
    return root


def _http_error(code: int, url: str = "https://cdn.example/x.jpg") -> HTTPError:
    return HTTPError(url, code, "error", None, None)


class _FailingReadResponse(_FakeResponse):
    """Response whose body read raises a transient network error."""

    def __init__(self, exc: BaseException) -> None:
        super().__init__(b"partial", "image/jpeg")
        self._exc = exc

    def read(self, n: int = -1) -> bytes:
        raise self._exc


def test_downloads_and_saves_jpeg(
    _posters_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[Request, float]] = []

    def fake_urlopen(req: Any, timeout: float = 0) -> _FakeResponse:
        calls.append((req, timeout))
        return _FakeResponse(b"jpeg-bytes", "image/jpeg; charset=binary")

    monkeypatch.setattr(poster_cache, "urlopen", fake_urlopen)

    result = cache_poster("film", 7, "https://cdn.example/poster.jpg")

    assert result == _posters_dir / "film_7.jpg"
    assert result.read_bytes() == b"jpeg-bytes"
    assert poster_path("film", 7) == result
    assert calls[0][0].full_url == "https://cdn.example/poster.jpg"
    assert calls[0][1] == poster_cache.DOWNLOAD_TIMEOUT_SECONDS


def test_http_scheme_is_allowed(
    _posters_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        poster_cache,
        "urlopen",
        lambda *_a, **_kw: _FakeResponse(b"png", "image/png"),
    )
    result = cache_poster("series", 3, "http://cdn.example/poster.png")
    assert result == _posters_dir / "series_3.png"


def test_overwrite_replaces_file_and_drops_old_extension(
    _posters_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        poster_cache,
        "urlopen",
        lambda *_a, **_kw: _FakeResponse(b"old", "image/jpeg"),
    )
    first = cache_poster("film", 5, "https://cdn.example/a.jpg")
    assert first is not None and first.exists()

    monkeypatch.setattr(
        poster_cache,
        "urlopen",
        lambda *_a, **_kw: _FakeResponse(b"new", "image/webp"),
    )
    second = cache_poster("film", 5, "https://cdn.example/b.webp")

    assert second == _posters_dir / "film_5.webp"
    assert second.read_bytes() == b"new"
    assert not (_posters_dir / "film_5.jpg").exists()
    assert poster_path("film", 5) == second


def test_overwrite_same_extension(
    _posters_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        poster_cache,
        "urlopen",
        lambda *_a, **_kw: _FakeResponse(b"one", "image/jpeg"),
    )
    cache_poster("film", 9, "https://cdn.example/one.jpg")
    monkeypatch.setattr(
        poster_cache,
        "urlopen",
        lambda *_a, **_kw: _FakeResponse(b"two", "image/jpeg"),
    )
    result = cache_poster("film", 9, "https://cdn.example/two.jpg")
    assert result is not None
    assert result.read_bytes() == b"two"
    assert [p.name for p in _posters_dir.iterdir()] == ["film_9.jpg"]


def test_rejects_unsupported_scheme(monkeypatch: pytest.MonkeyPatch) -> None:
    called = False

    def fake_urlopen(*_a: Any, **_kw: Any) -> _FakeResponse:
        nonlocal called
        called = True
        return _FakeResponse(b"x", "image/jpeg")

    monkeypatch.setattr(poster_cache, "urlopen", fake_urlopen)

    assert cache_poster("film", 1, "file:///etc/passwd") is None
    assert cache_poster("film", 1, "ftp://cdn.example/x.jpg") is None
    assert cache_poster("film", 1, "not-a-url") is None
    assert not called


def test_rejects_non_image_content_type(
    _posters_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        poster_cache,
        "urlopen",
        lambda *_a, **_kw: _FakeResponse(b"<html>", "text/html"),
    )
    assert cache_poster("film", 1, "https://cdn.example/x.jpg") is None
    assert not _posters_dir.exists() or list(_posters_dir.iterdir()) == []


def test_rejects_missing_content_type(
    _posters_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        poster_cache,
        "urlopen",
        lambda *_a, **_kw: _FakeResponse(b"bytes", None),
    )
    assert cache_poster("film", 1, "https://cdn.example/x.jpg") is None


def test_rejects_oversized_declared_length(
    _posters_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        poster_cache,
        "urlopen",
        lambda *_a, **_kw: _FakeResponse(
            b"x", "image/jpeg", content_length=poster_cache.MAX_POSTER_BYTES + 1,
        ),
    )
    assert cache_poster("film", 1, "https://cdn.example/x.jpg") is None
    assert not _posters_dir.exists() or list(_posters_dir.iterdir()) == []


def test_rejects_oversized_stream_without_content_length(
    _posters_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(poster_cache, "MAX_POSTER_BYTES", 10)
    monkeypatch.setattr(
        poster_cache,
        "urlopen",
        lambda *_a, **_kw: _FakeResponse(b"x" * 11, "image/jpeg"),
    )
    assert cache_poster("film", 1, "https://cdn.example/x.jpg") is None
    assert not _posters_dir.exists() or list(_posters_dir.iterdir()) == []


def test_network_error_returns_none(
    _posters_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*_a: Any, **_kw: Any) -> _FakeResponse:
        raise URLError("CDN unreachable")

    monkeypatch.setattr(poster_cache, "urlopen", fail)
    assert cache_poster("film", 1, "https://cdn.example/x.jpg") is None


def test_rejects_invalid_kind_and_id(
    _posters_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        poster_cache,
        "urlopen",
        lambda *_a, **_kw: _FakeResponse(b"x", "image/jpeg"),
    )
    assert cache_poster("../etc", 1, "https://cdn.example/x.jpg") is None
    assert cache_poster("film", 0, "https://cdn.example/x.jpg") is None
    assert cache_poster("film", -1, "https://cdn.example/x.jpg") is None
    assert cache_poster("film", 1, None) is None
    assert poster_path("../etc", 1) is None


def test_poster_path_missing_returns_none(_posters_dir: Path) -> None:
    assert poster_path("film", 42) is None


# ---------------------------------------------------------------------------
# POSTER-013 — transient retries and dead-link classification
# ---------------------------------------------------------------------------


def _fail_then_succeed(
    exc_factory: Any,
    *,
    failures: int,
    body: bytes = b"ok-bytes",
) -> Any:
    calls: list[str] = []

    def fake_urlopen(req: Request, timeout: float = 0) -> _FakeResponse:
        calls.append(req.full_url)
        if len(calls) <= failures:
            raise exc_factory()
        return _FakeResponse(body, "image/jpeg")

    return fake_urlopen, calls


@pytest.mark.parametrize(
    "exc_factory",
    [
        pytest.param(lambda: TimeoutError("read timed out"), id="timeout"),
        pytest.param(lambda: ConnectionResetError("reset"), id="connection-reset"),
        pytest.param(lambda: URLError("connection refused"), id="urlerror"),
        pytest.param(lambda: OSError("network unreachable"), id="oserror"),
        pytest.param(lambda: BadStatusLine("bad status"), id="bad-status-line"),
        pytest.param(lambda: RemoteDisconnected("closed"), id="remote-disconnected"),
        pytest.param(lambda: _http_error(500), id="http-500"),
        pytest.param(lambda: _http_error(503), id="http-503"),
        pytest.param(lambda: _http_error(429), id="http-429"),
    ],
)
def test_transient_error_is_retried_then_succeeds(
    _posters_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    exc_factory: Any,
) -> None:
    fake, calls = _fail_then_succeed(exc_factory, failures=1)
    monkeypatch.setattr(poster_cache, "urlopen", fake)

    result = cache_poster_result("film", 1, "https://cdn.example/x.jpg")

    assert result.status == poster_cache.STATUS_CACHED
    assert result.attempts == 2
    assert len(calls) == 2
    assert result.path == _posters_dir / "film_1.jpg"
    assert result.path.read_bytes() == b"ok-bytes"


def test_succeeds_on_last_attempt_after_two_timeouts(
    _posters_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, calls = _fail_then_succeed(
        lambda: TimeoutError("timed out"), failures=2,
    )
    monkeypatch.setattr(poster_cache, "urlopen", fake)

    result = cache_poster_result("film", 2, "https://cdn.example/x.jpg")

    assert result.status == poster_cache.STATUS_CACHED
    assert result.attempts == poster_cache.DOWNLOAD_ATTEMPTS == 3
    assert len(calls) == 3
    assert result.path is not None and result.path.exists()


def test_cache_poster_wrapper_retries_transient_and_returns_path(
    _posters_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, calls = _fail_then_succeed(lambda: TimeoutError("slow"), failures=1)
    monkeypatch.setattr(poster_cache, "urlopen", fake)

    saved = cache_poster("film", 3, "https://cdn.example/x.jpg")

    assert saved == _posters_dir / "film_3.jpg"
    assert len(calls) == 2


def test_read_timeout_mid_stream_is_retried_and_tmp_is_cleaned(
    _posters_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0

    def fake_urlopen(req: Request, timeout: float = 0) -> _FakeResponse:
        nonlocal calls
        calls += 1
        if calls == 1:
            return _FailingReadResponse(TimeoutError("read timed out"))
        return _FakeResponse(b"complete", "image/jpeg")

    monkeypatch.setattr(poster_cache, "urlopen", fake_urlopen)

    result = cache_poster_result("film", 4, "https://cdn.example/x.jpg")

    assert result.status == poster_cache.STATUS_CACHED
    assert result.attempts == 2
    assert calls == 2
    assert [p.name for p in _posters_dir.iterdir()] == ["film_4.jpg"]
    assert (_posters_dir / "film_4.jpg").read_bytes() == b"complete"


@pytest.mark.parametrize("code", [404, 410])
def test_dead_http_status_is_not_retried(
    _posters_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    code: int,
) -> None:
    calls: list[str] = []

    def fake_urlopen(req: Request, timeout: float = 0) -> _FakeResponse:
        calls.append(req.full_url)
        raise _http_error(code, req.full_url)

    monkeypatch.setattr(poster_cache, "urlopen", fake_urlopen)

    result = cache_poster_result("film", 5, "https://cdn.example/dead.jpg")

    assert result.status == poster_cache.STATUS_DEAD
    assert result.path is None
    assert result.attempts == 1
    assert len(calls) == 1
    assert not _posters_dir.exists() or list(_posters_dir.iterdir()) == []


@pytest.mark.parametrize("code", [400, 401, 403])
def test_permanent_4xx_is_not_retried(
    _posters_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    code: int,
) -> None:
    calls: list[str] = []

    def fake_urlopen(req: Request, timeout: float = 0) -> _FakeResponse:
        calls.append(req.full_url)
        raise _http_error(code, req.full_url)

    monkeypatch.setattr(poster_cache, "urlopen", fake_urlopen)

    result = cache_poster_result("film", 6, "https://cdn.example/denied.jpg")

    assert result.status == poster_cache.STATUS_PERMANENT
    assert result.path is None
    assert result.attempts == 1
    assert len(calls) == 1


def test_transient_errors_exhaust_attempts(
    _posters_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def fake_urlopen(req: Request, timeout: float = 0) -> _FakeResponse:
        calls.append(req.full_url)
        raise TimeoutError("still timing out")

    monkeypatch.setattr(poster_cache, "urlopen", fake_urlopen)

    result = cache_poster_result("film", 7, "https://cdn.example/x.jpg")

    assert result.status == poster_cache.STATUS_TRANSIENT
    assert result.path is None
    assert result.attempts == poster_cache.DOWNLOAD_ATTEMPTS
    assert len(calls) == poster_cache.DOWNLOAD_ATTEMPTS
    assert poster_path("film", 7) is None
    assert not _posters_dir.exists() or list(_posters_dir.iterdir()) == []


def test_transient_retry_does_not_bypass_content_type_check(
    _posters_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0

    def fake_urlopen(req: Request, timeout: float = 0) -> _FakeResponse:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise TimeoutError("first attempt timed out")
        return _FakeResponse(b"<html>", "text/html")

    monkeypatch.setattr(poster_cache, "urlopen", fake_urlopen)

    result = cache_poster_result("film", 8, "https://cdn.example/x.jpg")

    assert result.status == poster_cache.STATUS_PERMANENT
    assert result.path is None
    assert result.attempts == 2
    assert calls == 2
    assert not _posters_dir.exists() or list(_posters_dir.iterdir()) == []


def test_invalid_payload_is_permanent_without_retry(
    _posters_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def fake_urlopen(req: Request, timeout: float = 0) -> _FakeResponse:
        calls.append(req.full_url)
        return _FakeResponse(
            b"x", "image/jpeg", content_length=poster_cache.MAX_POSTER_BYTES + 1,
        )

    monkeypatch.setattr(poster_cache, "urlopen", fake_urlopen)

    result = cache_poster_result("film", 9, "https://cdn.example/x.jpg")

    assert result.status == poster_cache.STATUS_PERMANENT
    assert result.attempts == 1
    assert len(calls) == 1
    assert not _posters_dir.exists() or list(_posters_dir.iterdir()) == []


def test_backoff_sleeps_between_attempts(
    _posters_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(poster_cache, "RETRY_BACKOFF_SECONDS", 0.5)
    monkeypatch.setattr(poster_cache.time, "sleep", sleeps.append)
    monkeypatch.setattr(
        poster_cache,
        "urlopen",
        lambda *_a, **_kw: (_ for _ in ()).throw(TimeoutError("slow")),
    )

    result = cache_poster_result("film", 10, "https://cdn.example/x.jpg")

    assert result.status == poster_cache.STATUS_TRANSIENT
    # Two retries after three attempts: 0.5s then 1.0s (capped).
    assert sleeps == [0.5, 1.0]


# ---------------------------------------------------------------------------
# POSTER-008 — SSRF hardening: URL/IP validation and redirect checks
# ---------------------------------------------------------------------------


def _patch_resolver(
    monkeypatch: pytest.MonkeyPatch,
    mapping: dict[str, list[str]],
    *,
    default: str | None = "93.184.216.34",
) -> None:
    """Install a fake ``socket.getaddrinfo`` with a per-host mapping."""

    def fake_getaddrinfo(
        host: str, port: object, *args: object, **kwargs: object
    ) -> list[tuple[Any, ...]]:
        if host in mapping:
            addresses = mapping[host]
        else:
            try:
                ipaddress.ip_address(host)
                addresses = [host]
            except ValueError:
                if default is None:
                    raise socket.gaierror(
                        socket.EAI_NONAME, "Name or service not known",
                    ) from None
                addresses = [default]
        results: list[tuple[Any, ...]] = []
        for address in addresses:
            family = socket.AF_INET6 if ":" in address else socket.AF_INET
            sockaddr = (
                (address, 0, 0, 0) if family == socket.AF_INET6 else (address, 0)
            )
            results.append(
                (family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", sockaddr),
            )
        return results

    monkeypatch.setattr(poster_cache.socket, "getaddrinfo", fake_getaddrinfo)


def _forbidden_urlopen(*_args: Any, **_kwargs: Any) -> _FakeResponse:
    raise AssertionError("network request must not be attempted")


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/poster.jpg",
        "http://10.0.0.1/poster.jpg",
        "http://172.16.0.1/poster.jpg",
        "http://192.168.1.1/poster.jpg",
        "http://169.254.169.254/latest/meta-data/",
        "http://0.0.0.0/poster.jpg",
        "http://224.0.0.1/poster.jpg",
        "http://[::1]/poster.jpg",
        "http://[fc00::1]/poster.jpg",
        "http://[fe80::1]/poster.jpg",
        "http://[::ffff:127.0.0.1]/poster.jpg",
    ],
)
def test_rejects_non_public_literal_ip_without_network(
    url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(poster_cache, "urlopen", _forbidden_urlopen)

    result = cache_poster_result("film", 1, url)

    assert result.status == poster_cache.STATUS_PERMANENT
    assert result.path is None
    assert result.attempts == 0
    assert result.error is not None
    assert "non-public address" in result.error


def test_rejects_localhost_via_resolver(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_resolver(monkeypatch, {"localhost": ["127.0.0.1"]})
    monkeypatch.setattr(poster_cache, "urlopen", _forbidden_urlopen)

    result = cache_poster_result("film", 1, "http://localhost/poster.jpg")

    assert result.status == poster_cache.STATUS_PERMANENT
    assert result.attempts == 0
    assert result.error is not None
    assert "non-public address 127.0.0.1" in result.error


def test_rejects_domain_resolving_to_private_ip(
    monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_resolver(monkeypatch, {"internal.example": ["10.1.2.3"]})
    monkeypatch.setattr(poster_cache, "urlopen", _forbidden_urlopen)

    result = cache_poster_result(
        "film", 1, "https://internal.example/poster.jpg",
    )

    assert result.status == poster_cache.STATUS_PERMANENT
    assert result.path is None
    assert result.attempts == 0
    assert result.error is not None
    assert "non-public address 10.1.2.3" in result.error


def test_rejects_host_with_any_non_public_address(
    monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_resolver(
        monkeypatch,
        {"mixed.example": ["93.184.216.34", "10.0.0.5"]},
    )
    monkeypatch.setattr(poster_cache, "urlopen", _forbidden_urlopen)

    result = cache_poster_result("film", 1, "https://mixed.example/poster.jpg")

    assert result.status == poster_cache.STATUS_PERMANENT
    assert result.attempts == 0
    assert result.error is not None
    assert "non-public address 10.0.0.5" in result.error


def test_rejects_unresolvable_host(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_resolver(monkeypatch, {}, default=None)
    monkeypatch.setattr(poster_cache, "urlopen", _forbidden_urlopen)

    result = cache_poster_result(
        "film", 1, "https://nowhere.invalid/poster.jpg",
    )

    assert result.status == poster_cache.STATUS_PERMANENT
    assert result.attempts == 0
    assert result.error is not None
    assert "cannot resolve host" in result.error


def test_allows_public_domain_and_public_literal_ip(
    _posters_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_resolver(
        monkeypatch,
        {"public.example": ["93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946"]},
    )
    calls: list[str] = []

    def fake_urlopen(req: Request, timeout: float = 0) -> _FakeResponse:
        calls.append(req.full_url)
        return _FakeResponse(b"public-bytes", "image/jpeg")

    monkeypatch.setattr(poster_cache, "urlopen", fake_urlopen)

    domain_result = cache_poster_result(
        "film", 1, "https://public.example/poster.jpg",
    )
    ip_result = cache_poster_result("film", 2, "http://93.184.216.34/2.jpg")

    assert domain_result.status == poster_cache.STATUS_CACHED
    assert ip_result.status == poster_cache.STATUS_CACHED
    assert calls == [
        "https://public.example/poster.jpg",
        "http://93.184.216.34/2.jpg",
    ]
    assert (_posters_dir / "film_1.jpg").exists()
    assert (_posters_dir / "film_2.jpg").exists()


def _redirect_error(
    location: str | None,
    *,
    code: int = 302,
    url: str = "https://cdn.example/start.jpg",
) -> HTTPError:
    headers = {"Location": location} if location is not None else None
    return HTTPError(url, code, "Found", headers, None)


def test_follows_http_to_https_redirect_on_public_host(
    _posters_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def fake_urlopen(req: Request, timeout: float = 0) -> _FakeResponse:
        calls.append(req.full_url)
        if len(calls) == 1:
            raise _redirect_error(
                "https://cdn.example/final.jpg", url=req.full_url,
            )
        return _FakeResponse(b"redirected-bytes", "image/jpeg")

    monkeypatch.setattr(poster_cache, "urlopen", fake_urlopen)

    result = cache_poster_result(
        "film", 1, "http://cdn.example/start.jpg",
    )

    assert result.status == poster_cache.STATUS_CACHED
    assert result.attempts == 1
    assert result.path == _posters_dir / "film_1.jpg"
    assert result.path.read_bytes() == b"redirected-bytes"
    assert calls == [
        "http://cdn.example/start.jpg",
        "https://cdn.example/final.jpg",
    ]


def test_follows_relative_redirect(
    _posters_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def fake_urlopen(req: Request, timeout: float = 0) -> _FakeResponse:
        calls.append(req.full_url)
        if len(calls) == 1:
            raise _redirect_error("/assets/final.jpg", code=301, url=req.full_url)
        return _FakeResponse(b"relative-bytes", "image/jpeg")

    monkeypatch.setattr(poster_cache, "urlopen", fake_urlopen)

    result = cache_poster_result(
        "film", 1, "https://cdn.example/start.jpg",
    )

    assert result.status == poster_cache.STATUS_CACHED
    assert calls == [
        "https://cdn.example/start.jpg",
        "https://cdn.example/assets/final.jpg",
    ]


@pytest.mark.parametrize(
    ("target", "error_part"),
    [
        ("file:///etc/passwd", "unsupported URL"),
        ("ftp://cdn.example/poster.jpg", "unsupported URL"),
        ("http://127.0.0.1/poster.jpg", "non-public address 127.0.0.1"),
        ("http://[::1]/poster.jpg", "non-public address ::1"),
        ("http://169.254.169.254/latest/meta-data/", "non-public address"),
    ],
)
def test_rejects_unsafe_redirect_targets(
    monkeypatch: pytest.MonkeyPatch,
    target: str,
    error_part: str,
) -> None:
    calls: list[str] = []

    def fake_urlopen(req: Request, timeout: float = 0) -> _FakeResponse:
        calls.append(req.full_url)
        raise _redirect_error(target, url=req.full_url)

    monkeypatch.setattr(poster_cache, "urlopen", fake_urlopen)

    result = cache_poster_result(
        "film", 1, "https://cdn.example/start.jpg",
    )

    assert result.status == poster_cache.STATUS_PERMANENT
    assert result.path is None
    assert result.attempts == 1
    # Only the initial request happened; the unsafe hop was never requested.
    assert calls == ["https://cdn.example/start.jpg"]
    assert result.error is not None
    assert "unsafe redirect" in result.error
    assert error_part in result.error


def test_rejects_redirect_to_domain_resolving_to_private_ip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_resolver(monkeypatch, {"internal.example": ["192.168.10.20"]})
    calls: list[str] = []

    def fake_urlopen(req: Request, timeout: float = 0) -> _FakeResponse:
        calls.append(req.full_url)
        raise _redirect_error(
            "http://internal.example/secret.jpg", url=req.full_url,
        )

    monkeypatch.setattr(poster_cache, "urlopen", fake_urlopen)

    result = cache_poster_result(
        "film", 1, "https://cdn.example/start.jpg",
    )

    assert result.status == poster_cache.STATUS_PERMANENT
    assert result.attempts == 1
    assert calls == ["https://cdn.example/start.jpg"]
    assert result.error is not None
    assert "non-public address 192.168.10.20" in result.error


def test_redirect_loop_is_bounded_and_permanent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    def fake_urlopen(req: Request, timeout: float = 0) -> _FakeResponse:
        calls.append(req.full_url)
        raise _redirect_error("/next.jpg", url=req.full_url)

    monkeypatch.setattr(poster_cache, "urlopen", fake_urlopen)

    result = cache_poster_result(
        "film", 1, "https://cdn.example/start.jpg",
    )

    assert result.status == poster_cache.STATUS_PERMANENT
    assert result.attempts == 1
    assert result.error is not None
    assert "too many redirects" in result.error
    assert len(calls) == poster_cache.MAX_REDIRECTS + 1


def test_redirect_without_location_is_permanent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    def fake_urlopen(req: Request, timeout: float = 0) -> _FakeResponse:
        calls.append(req.full_url)
        raise _redirect_error(None, url=req.full_url)

    monkeypatch.setattr(poster_cache, "urlopen", fake_urlopen)

    result = cache_poster_result(
        "film", 1, "https://cdn.example/start.jpg",
    )

    assert result.status == poster_cache.STATUS_PERMANENT
    assert result.attempts == 1
    assert len(calls) == 1
