"""Integration tests for local poster cache endpoints and saving flow."""

from __future__ import annotations

import threading
import time
from collections.abc import Generator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch
from urllib.error import HTTPError

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from filmoteka.app import create_app
from filmoteka.domain.catalog.models import Film
from filmoteka.domain.tasks.models import BackgroundJob
from filmoteka.infrastructure import poster_cache
from filmoteka.infrastructure.database import SessionLocal, get_db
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
        assert "private" in resp.headers["cache-control"]
        assert "no-store" in resp.headers["cache-control"]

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


class TestSeriesPostersNotSupported:
    """Series posters are documented as not fetched/cached automatically."""

    def test_series_poster_url_is_null_and_endpoint_404_without_file(
        self, client: TestClient, db_session: Session
    ) -> None:
        from filmoteka.domain.catalog.models import Series

        series = Series(title="No Poster Series")
        db_session.add(series)
        db_session.commit()
        db_session.refresh(series)

        assert series.poster_url is None
        detail = client.get(f"/series/{series.id}")
        assert detail.status_code == 200
        assert detail.json()["poster_url"] is None
        assert client.get(f"/posters/series/{series.id}").status_code == 404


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


# ---------------------------------------------------------------------------
# POSTER-010 — local poster cache backfill (POST /admin/posters/cache-local)
# ---------------------------------------------------------------------------


def _create_admin_token(
    client: TestClient, db_session: Session, username: str
) -> str:
    """Register a user, promote them to admin, return the access token."""
    resp = client.post(
        "/auth/register",
        json={"username": username, "password": "pass"},
    )
    assert resp.status_code == 201
    token: str = resp.json()["access_token"]
    db_session.execute(
        text("UPDATE users SET role = 'admin' WHERE username = :name"),
        {"name": username},
    )
    db_session.commit()
    return token


def _delete_job(job_id: int) -> None:
    """Remove a background job created outside the test transaction."""
    db = SessionLocal()
    try:
        job = db.get(BackgroundJob, job_id)
        if job is not None:
            db.delete(job)
            db.commit()
    finally:
        db.close()


class TestCacheLocalPosters:
    """POST /admin/posters/cache-local and _run_cache_local."""

    def test_without_token_gets_401(self, client: TestClient) -> None:
        resp = client.post("/admin/posters/cache-local")
        assert resp.status_code == 401

    def test_regular_user_gets_403(self, client: TestClient) -> None:
        resp = client.post(
            "/auth/register",
            json={"username": "regular_cache_local", "password": "pass"},
        )
        assert resp.status_code == 201
        token = resp.json()["access_token"]
        r = client.post(
            "/admin/posters/cache-local",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert r.status_code == 403

    def test_endpoint_runs_job_and_stores_result(
        self, client: TestClient, db_session: Session
    ) -> None:
        from filmoteka.api import admin as admin_module

        token = _create_admin_token(client, db_session, "admin_cache_local")
        headers = {"Authorization": f"Bearer {token}"}
        finished = threading.Event()
        fake_result = {
            "checked": 3,
            "cached": 2,
            "failed": 1,
            "already_cached": 4,
            "errors": [],
        }

        captured: list[dict[str, object]] = []

        def fake_run(*args: object, **_kwargs: object) -> dict[str, object]:
            # The runner passes the job-id holder positionally before the
            # thread starts; on_job_created must have populated it already.
            assert args and isinstance(args[0], dict)
            captured.append(args[0])
            finished.set()
            return fake_result

        job_id: int | None = None
        try:
            with patch.object(admin_module, "_run_cache_local", side_effect=fake_run):
                resp = client.post(
                    "/admin/posters/cache-local", headers=headers,
                )
            assert resp.status_code == 202
            body = resp.json()
            assert body["status"] == "pending"
            assert body["type"] == "poster_cache_local"
            assert isinstance(body["job_id"], int)
            job_id = body["job_id"]
            assert finished.wait(timeout=5)
            assert captured
            assert captured[0].get("job_id") == job_id

            deadline = time.time() + 5
            job: dict[str, Any] | None = None
            while time.time() < deadline:
                r = client.get(f"/admin/jobs/{job_id}", headers=headers)
                assert r.status_code == 200
                job = r.json()
                if job["status"] in ("completed", "failed"):
                    break
                time.sleep(0.05)
            assert job is not None
            assert job["status"] == "completed"
            assert job["result"] == fake_result
        finally:
            if job_id is not None:
                _delete_job(job_id)

    def test_processes_only_missing_local_files(
        self, db_session: Session, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from filmoteka.api.admin import _run_cache_local

        good = Film(title="Good", poster_url="https://cdn.example/good.jpg")
        bad = Film(title="Bad", poster_url="https://cdn.example/bad.jpg")
        no_url = Film(title="No URL")
        already = Film(
            title="Already", poster_url="https://cdn.example/already.jpg",
        )
        db_session.add_all([good, bad, no_url, already])
        db_session.commit()

        root = Path(settings.posters_dir)
        root.mkdir(parents=True, exist_ok=True)
        (root / f"film_{already.id}.jpg").write_bytes(b"existing")

        fetched: list[str] = []

        def fake_urlopen(req: Any, timeout: float = 0) -> _FakeResponse:
            url = req.full_url
            fetched.append(url)
            if url.endswith("/good.jpg"):
                return _FakeResponse(b"good-bytes", "image/jpeg")
            raise HTTPError(url, 403, "Forbidden", None, None)

        monkeypatch.setattr(poster_cache, "urlopen", fake_urlopen)

        with patch("filmoteka.api.admin.omdb_search_poster_v2") as mock_omdb:
            result = _run_cache_local(db=db_session)

        assert mock_omdb.call_count == 0
        assert result["checked"] == 2
        assert result["cached"] == 1
        assert result["failed"] == 1
        assert result["transient_failed"] == 0
        assert result["permanent_failed"] == 1
        assert result["dead"] == 0
        assert result["already_cached"] == 1
        assert result["checked"] == (
            result["cached"] + result["failed"] + result["dead"]
        )
        assert sorted(fetched) == [
            "https://cdn.example/bad.jpg",
            "https://cdn.example/good.jpg",
        ]
        # A non-dead permanent failure keeps the stored URL for a later run.
        assert bad.poster_url == "https://cdn.example/bad.jpg"

        good_path = poster_path("film", good.id)
        assert good_path is not None
        assert good_path == (root / f"film_{good.id}.jpg").resolve()
        assert good_path.read_bytes() == b"good-bytes"
        assert poster_path("film", bad.id) is None
        assert poster_path("film", no_url.id) is None
        already_path = poster_path("film", already.id)
        assert already_path is not None
        assert already_path.read_bytes() == b"existing"

    def test_repeat_run_is_idempotent(
        self, db_session: Session, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from filmoteka.api.admin import _run_cache_local

        film = Film(title="Once", poster_url="https://cdn.example/once.jpg")
        db_session.add(film)
        db_session.commit()

        calls: list[str] = []

        def fake_urlopen(req: Any, timeout: float = 0) -> _FakeResponse:
            calls.append(req.full_url)
            return _FakeResponse(b"jpg-bytes", "image/jpeg")

        monkeypatch.setattr(poster_cache, "urlopen", fake_urlopen)

        first = _run_cache_local(db=db_session)
        second = _run_cache_local(db=db_session)

        assert (first["checked"], first["cached"], first["failed"]) == (1, 1, 0)
        assert (second["checked"], second["cached"], second["failed"]) == (0, 0, 0)
        assert second["already_cached"] == 1
        assert calls == ["https://cdn.example/once.jpg"]
        saved = poster_path("film", film.id)
        assert saved is not None
        assert saved.read_bytes() == b"jpg-bytes"

    def test_no_missing_posters_reports_zero(
        self, db_session: Session, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from filmoteka.api.admin import _run_cache_local

        db_session.add(Film(title="No Poster"))
        db_session.commit()

        def fail_urlopen(*_a: Any, **_kw: Any) -> _FakeResponse:
            raise AssertionError("no network expected")

        monkeypatch.setattr(poster_cache, "urlopen", fail_urlopen)

        result = _run_cache_local(db=db_session)
        assert result["checked"] == 0
        assert result["cached"] == 0
        assert result["failed"] == 0
        assert result["already_cached"] == 0

    def test_cache_poster_exception_is_counted_not_raised(
        self, db_session: Session, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from filmoteka.api.admin import _run_cache_local

        film = Film(title="Boom", poster_url="https://cdn.example/boom.jpg")
        db_session.add(film)
        db_session.commit()

        def boom(*_a: Any, **_kw: Any) -> None:
            raise RuntimeError("boom")

        monkeypatch.setattr("filmoteka.api.admin.cache_poster_result", boom)

        result = _run_cache_local(db=db_session)
        assert result["checked"] == 1
        assert result["cached"] == 0
        assert result["failed"] == 1
        assert result["permanent_failed"] == 1
        assert result["dead"] == 0
        errors = result["errors"]
        assert isinstance(errors, list)
        assert len(errors) == 1
        assert "boom" in errors[0]
        assert poster_path("film", film.id) is None

    def test_respects_cancel_request(
        self, db_session: Session, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from filmoteka.api import admin as admin_module

        film = Film(
            title="Cancel Me", poster_url="https://cdn.example/cancel.jpg",
        )
        db_session.add(film)
        db_session.commit()

        class _CancelSession:
            def get(self, _model: object, _job_id: int) -> SimpleNamespace:
                return SimpleNamespace(cancel_requested=True, status="cancelled")

            def close(self) -> None:
                pass

        def fail_urlopen(*_a: Any, **_kw: Any) -> _FakeResponse:
            raise AssertionError("cancelled job must not download")

        monkeypatch.setattr(
            admin_module,
            "_background_session_factory",
            lambda: _CancelSession(),
        )
        monkeypatch.setattr(poster_cache, "urlopen", fail_urlopen)

        result = admin_module._run_cache_local(
            db=db_session, job_id_holder={"job_id": 777},
        )
        assert result["checked"] == 0
        assert result["cached"] == 0
        assert result["failed"] == 0
        assert result["dead"] == 0
        assert result["cancelled"] is True
        assert poster_path("film", film.id) is None

    # -- POSTER-013: transient retries and dead 404 links -------------------

    def test_transient_timeout_is_retried_and_cached(
        self, db_session: Session, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from filmoteka.api.admin import _run_cache_local

        film = Film(title="Slow", poster_url="https://cdn.example/slow.jpg")
        db_session.add(film)
        db_session.commit()

        calls: list[str] = []

        def fake_urlopen(req: Any, timeout: float = 0) -> _FakeResponse:
            calls.append(req.full_url)
            if len(calls) < 3:
                raise TimeoutError("read timed out")
            return _FakeResponse(b"slow-bytes", "image/jpeg")

        monkeypatch.setattr(poster_cache, "urlopen", fake_urlopen)

        result = _run_cache_local(db=db_session)

        assert result["checked"] == 1
        assert result["cached"] == 1
        assert result["failed"] == 0
        assert result["transient_failed"] == 0
        assert result["dead"] == 0
        assert len(calls) == 3
        saved = poster_path("film", film.id)
        assert saved is not None
        assert saved.read_bytes() == b"slow-bytes"

    def test_transient_timeout_exhausts_retries_and_stays_failed(
        self, db_session: Session, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from filmoteka.api.admin import _run_cache_local

        url = "https://cdn.example/timeout.jpg"
        film = Film(title="Timeouts", poster_url=url)
        db_session.add(film)
        db_session.commit()

        calls: list[str] = []

        def fake_urlopen(req: Any, timeout: float = 0) -> _FakeResponse:
            calls.append(req.full_url)
            raise TimeoutError("still timing out")

        monkeypatch.setattr(poster_cache, "urlopen", fake_urlopen)

        result = _run_cache_local(db=db_session)

        assert result["checked"] == 1
        assert result["cached"] == 0
        assert result["failed"] == 1
        assert result["transient_failed"] == 1
        assert result["permanent_failed"] == 0
        assert result["dead"] == 0
        assert len(calls) == poster_cache.DOWNLOAD_ATTEMPTS
        db_session.refresh(film)
        # A transient failure is not a dead link — the URL is kept for retry.
        assert film.poster_url == url
        assert poster_path("film", film.id) is None

    def test_dead_404_clears_poster_url_and_is_not_refetched(
        self, db_session: Session, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from filmoteka.api.admin import _run_cache_local

        dead_url = "https://cdn.example/dead.jpg"
        film = Film(
            title="Dead Link", poster_url=dead_url, poster_source="omdb",
        )
        db_session.add(film)
        db_session.commit()

        calls: list[str] = []

        def fake_urlopen(req: Any, timeout: float = 0) -> _FakeResponse:
            calls.append(req.full_url)
            raise HTTPError(req.full_url, 404, "Not Found", None, None)

        monkeypatch.setattr(poster_cache, "urlopen", fake_urlopen)

        first = _run_cache_local(db=db_session)

        assert first["checked"] == 1
        assert first["cached"] == 0
        assert first["failed"] == 0
        assert first["dead"] == 1
        assert first["already_cached"] == 0
        assert calls == [dead_url]
        db_session.refresh(film)
        assert film.poster_url is None
        assert film.poster_source is None
        assert poster_path("film", film.id) is None

        second = _run_cache_local(db=db_session)

        assert second["checked"] == 0
        assert second["cached"] == 0
        assert second["failed"] == 0
        assert second["dead"] == 0
        assert second["already_cached"] == 0
        # The dead URL is gone, so a repeated run does not request it again.
        assert calls == [dead_url]

    @patch.object(settings, "omdb_api_key", "test_key")
    def test_fill_missing_replaces_dead_poster_url(
        self, db_session: Session, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from filmoteka.api.admin import _run_cache_local, _run_fill_missing

        dead_url = "https://cdn.example/dead.jpg"
        fresh_url = "https://cdn.example/fresh.jpg"
        film = Film(
            title="Dead Movie",
            year=2020,
            poster_url=dead_url,
            poster_source="omdb",
        )
        db_session.add(film)
        db_session.commit()

        calls: list[str] = []

        def fake_urlopen(req: Any, timeout: float = 0) -> _FakeResponse:
            calls.append(req.full_url)
            if req.full_url == dead_url:
                raise HTTPError(req.full_url, 404, "Not Found", None, None)
            return _FakeResponse(b"fresh-bytes", "image/jpeg")

        monkeypatch.setattr(poster_cache, "urlopen", fake_urlopen)

        first = _run_cache_local(db=db_session)
        assert first["dead"] == 1
        assert first["cached"] == 0
        db_session.refresh(film)
        assert film.poster_url is None

        with patch(
            "filmoteka.api.admin.omdb_search_poster_v2",
            return_value=(fresh_url, "omdb"),
        ) as mock_omdb:
            result = _run_fill_missing(db=db_session)

        assert result is not None
        assert result["updated"] == 1
        assert mock_omdb.call_count >= 1
        db_session.refresh(film)
        assert film.poster_url == fresh_url
        assert film.poster_source == "omdb"
        saved = poster_path("film", film.id)
        assert saved is not None
        assert saved.read_bytes() == b"fresh-bytes"
        # The dead URL was requested exactly once (during cache-local).
        assert calls.count(dead_url) == 1
