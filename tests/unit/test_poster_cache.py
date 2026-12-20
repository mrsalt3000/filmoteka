"""Unit tests for the local poster cache."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from urllib.error import URLError
from urllib.request import Request

import pytest

from filmoteka.infrastructure import poster_cache
from filmoteka.infrastructure.poster_cache import cache_poster, poster_path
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


@pytest.fixture(autouse=True)
def _posters_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "posters"
    monkeypatch.setattr(settings, "posters_dir", root)
    return root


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
