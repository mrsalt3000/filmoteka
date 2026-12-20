"""Integration tests for local poster cache endpoints and saving flow."""

from __future__ import annotations

from collections.abc import Generator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from filmoteka.app import create_app
from filmoteka.domain.catalog.models import Film
from filmoteka.infrastructure import poster_cache
from filmoteka.infrastructure.database import get_db
from filmoteka.infrastructure.poster_cache import cache_poster, poster_path
from filmoteka.infrastructure.settings import settings

pytestmark = pytest.mark.integration


@pytest.fixture
def client(db_session: Session) -> Generator[TestClient, None, None]:
    """TestClient with DB dependency overridden to the integration test DB."""
    app = create_app()
    app.dependency_overrides[get_db] = lambda: db_session
    with TestClient(app) as c:
        yield c


class _FakeResponse:
    def __init__(self, body: bytes, content_type: str = "image/jpeg") -> None:
        self._body = body
        self.headers = {"Content-Type": content_type}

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


class TestPosterEndpoint:
    """GET /posters/{kind}/{entity_id}."""

    def test_missing_file_returns_404(self, client: TestClient) -> None:
        resp = client.get("/posters/film/99999")
        assert resp.status_code == 404

    def test_invalid_kind_returns_404(self, client: TestClient) -> None:
        resp = client.get("/posters/bogus/1")
        assert resp.status_code == 404

    def test_invalid_id_returns_404(self, client: TestClient) -> None:
        assert client.get("/posters/film/0").status_code == 404
        assert client.get("/posters/film/-1").status_code == 404

    def test_serves_cached_jpeg(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            poster_cache,
            "urlopen",
            lambda *_a, **_kw: _FakeResponse(b"jpeg-data", "image/jpeg"),
        )
        saved = cache_poster("film", 42, "https://cdn.example/poster.jpg")
        assert saved is not None

        resp = client.get("/posters/film/42")
        assert resp.status_code == 200
        assert resp.headers["content-type"] == "image/jpeg"
        assert resp.content == b"jpeg-data"
        assert "max-age" in resp.headers["cache-control"]

    def test_serves_without_auth(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            poster_cache,
            "urlopen",
            lambda *_a, **_kw: _FakeResponse(b"png-data", "image/png"),
        )
        cache_poster("series", 5, "https://cdn.example/poster.png")

        resp = client.get("/posters/series/5")
        assert resp.status_code == 200
        assert resp.headers["content-type"] == "image/png"
        assert resp.content == b"png-data"


class TestFillMissingCachesPoster:
    """_run_fill_missing downloads the poster and the endpoint serves it."""

    @patch.object(settings, "omdb_api_key", "test_key")
    def test_fill_missing_creates_file_and_endpoint_serves_it(
        self,
        client: TestClient,
        db_session: Session,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from filmoteka.api.admin import _run_fill_missing

        film = Film(title="Cached Movie", year=2022)
        db_session.add(film)
        db_session.commit()
        db_session.refresh(film)
        film_id = film.id

        monkeypatch.setattr(
            poster_cache,
            "urlopen",
            lambda *_a, **_kw: _FakeResponse(b"jpg-bytes", "image/jpeg"),
        )
        with patch(
            "filmoteka.api.admin.omdb_search_poster_v2",
            return_value=("https://cdn.example/cached.jpg", "omdb"),
        ):
            result = _run_fill_missing(db=db_session)

        assert result is not None
        assert result["updated"] == 1
        db_session.refresh(film)
        assert film.poster_url == "https://cdn.example/cached.jpg"
        assert film.poster_source == "omdb"

        cached = poster_path("film", film_id)
        assert cached is not None
        assert cached == Path(settings.posters_dir).resolve() / f"film_{film_id}.jpg"
        assert cached.read_bytes() == b"jpg-bytes"

        resp = client.get(f"/posters/film/{film_id}")
        assert resp.status_code == 200
        assert resp.headers["content-type"] == "image/jpeg"
        assert resp.content == b"jpg-bytes"

    @patch.object(settings, "omdb_api_key", "test_key")
    def test_fill_missing_survives_download_failure(
        self,
        client: TestClient,
        db_session: Session,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from filmoteka.api.admin import _run_fill_missing

        film = Film(title="Offline Movie", year=2022)
        db_session.add(film)
        db_session.commit()
        db_session.refresh(film)
        film_id = film.id

        def fail(*_a: Any, **_kw: Any) -> _FakeResponse:
            raise OSError("CDN down")

        monkeypatch.setattr(poster_cache, "urlopen", fail)
        with patch(
            "filmoteka.api.admin.omdb_search_poster_v2",
            return_value=("https://cdn.example/offline.jpg", "omdb"),
        ):
            result = _run_fill_missing(db=db_session)

        assert result is not None
        assert result["updated"] == 1
        assert result["errors"] == []
        db_session.refresh(film)
        assert film.poster_url == "https://cdn.example/offline.jpg"
        assert poster_path("film", film_id) is None
        assert client.get(f"/posters/film/{film_id}").status_code == 404
