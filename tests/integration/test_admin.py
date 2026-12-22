"""Integration tests for admin-only endpoints and role enforcement."""

from __future__ import annotations

import json
import threading
from collections.abc import Generator
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from filmoteka.api.dependencies import get_library_config
from filmoteka.app import create_app
from filmoteka.domain.catalog.models import Film, MediaFile, MovieEdition
from filmoteka.infrastructure.database import get_db
from filmoteka.infrastructure.library_config import LibraryConfig
from filmoteka.infrastructure.settings import settings

from .conftest import TEST_DATABASE_URL

pytestmark = pytest.mark.integration


def _make_config(
    downloads_root: Path,
    target_root: str | None = None,
) -> LibraryConfig:
    return LibraryConfig.model_validate({
        "paths": {
            "downloads_root": str(downloads_root),
            "target_root": target_root or "/media/library",
        },
        "import": {"extensions": [".mp4", ".mkv"], "max_file_size_gb": 50},
        "organization": "by_year",
    })


@pytest.fixture
def client(db_session: Session, tmp_path: Path) -> Generator[TestClient, None, None]:
    """TestClient with DB + library_config dependencies overridden."""
    app = create_app()
    app.dependency_overrides[get_db] = lambda: db_session
    app.dependency_overrides[get_library_config] = lambda: _make_config(tmp_path)
    with TestClient(app) as c:
        yield c


def _create_user(
    client: TestClient, username: str, password: str
) -> str:
    """Register a user via the API and return the access token."""
    resp = client.post(
        "/auth/register",
        json={"username": username, "password": password},
    )
    assert resp.status_code == 201
    token: str = resp.json()["access_token"]
    return token


class TestAdminHealth:
    """GET /admin/health — role enforcement."""

    def test_admin_can_access(self, client: TestClient, db_session: Session) -> None:
        """Register as a user, then promote to admin via DB."""
        token = _create_user(client, "admin_promote", "somepass")
        user_id = _get_user_id(db_session, "admin_promote")
        db_session.execute(
            text("UPDATE users SET role = 'admin' WHERE id = :uid"),
            {"uid": user_id},
        )
        db_session.commit()

        resp = client.get(
            "/admin/health",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["role"] == "admin"
        assert body["username"] == "admin_promote"

    def test_regular_user_gets_403(
        self, client: TestClient
    ) -> None:
        token = _create_user(client, "regular_user", "userpass")
        resp = client.get(
            "/admin/health",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 403
        assert "Insufficient permissions" in resp.json()["detail"]

    def test_child_user_gets_403(
        self, client: TestClient, db_session: Session
    ) -> None:
        """Child user cannot access admin endpoints."""
        token = _create_user(client, "child_admin_test", "pass")
        user_id = _get_user_id(db_session, "child_admin_test")
        db_session.execute(
            text("UPDATE users SET role = 'child' WHERE id = :uid"),
            {"uid": user_id},
        )
        db_session.commit()

        resp = client.get(
            "/admin/health",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 403

    def test_without_token_gets_401(
        self, client: TestClient
    ) -> None:
        resp = client.get("/admin/health")
        assert resp.status_code == 401

    def test_with_invalid_token_gets_401(
        self, client: TestClient
    ) -> None:
        resp = client.get(
            "/admin/health",
            headers={"Authorization": "Bearer invalidtoken"},
        )
        assert resp.status_code == 401


class TestAdminImportScan:
    """POST /admin/import/scan — background scan, role enforcement."""

    def test_admin_can_trigger_scan(
        self, client: TestClient, db_session: Session, tmp_path: Path
    ) -> None:
        """POST triggers a background scan and returns 202 with job_id."""
        token = _create_user(client, "import_admin", "pass")
        user_id = _get_user_id(db_session, "import_admin")
        db_session.execute(
            text("UPDATE users SET role = 'admin' WHERE id = :uid"),
            {"uid": user_id},
        )
        db_session.commit()

        resp = client.post(
            "/admin/import/scan",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 202
        body = resp.json()
        assert body["status"] == "pending"
        assert "job_id" in body

    def test_admin_can_poll_job(
        self, client: TestClient, db_session: Session
    ) -> None:
        """GET /admin/jobs/{id} returns job state."""
        token = _create_admin_token(client, db_session, "import_admin2")

        # Create a job directly in the test DB
        from filmoteka.domain.tasks.models import BackgroundJob
        job = BackgroundJob(type="test", status="pending")
        db_session.add(job)
        db_session.commit()

        resp = client.get(
            f"/admin/jobs/{job.id}",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["id"] == job.id
        assert body["status"] == "pending"

        # Non-existent job
        resp = client.get(
            "/admin/jobs/999999",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 404

    def test_list_jobs(
        self, client: TestClient, db_session: Session
    ) -> None:
        """GET /admin/jobs returns a paginated list of jobs."""
        token = _create_admin_token(client, db_session, "admin_listjobs")

        from filmoteka.domain.tasks.models import BackgroundJob
        for i in range(3):
            db_session.add(BackgroundJob(type=f"test_{i}", status="completed"))
        db_session.commit()

        resp = client.get(
            "/admin/jobs",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["total"] >= 3
        assert len(body["items"]) >= 3

    def test_regular_user_gets_403(
        self, client: TestClient
    ) -> None:
        token = _create_user(client, "regular_scan", "pass")
        resp = client.post(
            "/admin/import/scan",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 403

    def test_without_token_gets_401(
        self, client: TestClient
    ) -> None:
        resp = client.post("/admin/import/scan")
        assert resp.status_code == 401


class TestAdminImportScanProgress:
    """GET /admin/jobs/{id} — scan progress attachment."""

    def test_job_status_returns_scan_progress(
        self, client: TestClient, db_session: Session
    ) -> None:
        from filmoteka.api import admin as admin_module
        from filmoteka.domain.importing.progress import ImportProgress
        from filmoteka.domain.tasks.models import BackgroundJob

        token = _create_admin_token(client, db_session, "scan_progress_admin")
        job = BackgroundJob(type="import_scan", status="running")
        db_session.add(job)
        db_session.commit()

        progress = ImportProgress()
        progress.start_scan()
        progress.scan_finished(4)
        progress.start_probe(4)
        progress.probe_progress(2, "/media/library/Test.Movie.2020.mkv")
        with admin_module._scan_progress_lock:
            admin_module._scan_progress[job.id] = progress

        headers = {"Authorization": f"Bearer {token}"}
        try:
            resp = client.get(f"/admin/jobs/{job.id}", headers=headers)
            assert resp.status_code == 200
            body = resp.json()
            assert body["progress"] == {
                "total_files": 4,
                "processed_files": 2,
                "current_phase": "probe",
                "current_file": "/media/library/Test.Movie.2020.mkv",
                "percent": 25,
            }

            progress.probe_progress(4, None)
            second = client.get(f"/admin/jobs/{job.id}", headers=headers).json()
            assert second["progress"]["processed_files"] == 4
            assert second["progress"]["percent"] == 50

            progress.finish(completed=True)
            final = client.get(f"/admin/jobs/{job.id}", headers=headers).json()
            assert final["progress"]["percent"] == 100
        finally:
            with admin_module._scan_progress_lock:
                admin_module._scan_progress.pop(job.id, None)

    def test_job_status_progress_null_without_tracker(
        self, client: TestClient, db_session: Session
    ) -> None:
        from filmoteka.domain.tasks.models import BackgroundJob

        token = _create_admin_token(client, db_session, "scan_progress_none")
        job = BackgroundJob(type="test", status="completed")
        db_session.add(job)
        db_session.commit()

        resp = client.get(
            f"/admin/jobs/{job.id}",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 200
        assert resp.json()["progress"] is None

    def test_scan_endpoint_registers_progress_entry(
        self, client: TestClient, db_session: Session
    ) -> None:
        import threading

        from filmoteka.api import admin as admin_module

        token = _create_admin_token(client, db_session, "scan_progress_reg")
        finished = threading.Event()

        def fake_run(*_args: object, **_kwargs: object) -> dict[str, object]:
            finished.set()
            return {"files_found": 0}

        with patch.object(admin_module, "_run_import_job", side_effect=fake_run):
            resp = client.post(
                "/admin/import/scan",
                headers={"Authorization": f"Bearer {token}"},
            )
        assert resp.status_code == 202
        assert finished.wait(timeout=5)
        job_id = resp.json()["job_id"]

        try:
            with admin_module._scan_progress_lock:
                tracker = admin_module._scan_progress.get(job_id)
            assert tracker is not None
            snap = tracker.snapshot()
            assert snap["current_phase"] == "scan"
            assert snap["total_files"] == 0
            assert 0 <= int(snap["percent"]) <= 100  # type: ignore[call-overload]
        finally:
            with admin_module._scan_progress_lock:
                admin_module._scan_progress.pop(job_id, None)
            if admin_module._active_scan_job_id == job_id:
                admin_module._active_scan_job_id = None


def _get_user_id(db_session: Session, username: str) -> int:
    result = db_session.execute(
        text("SELECT id FROM users WHERE username = :name"),
        {"name": username},
    )
    user_id: int = result.scalar_one()
    return user_id


def _create_admin_token(
    client: TestClient, db_session: Session, username: str, password: str = "pass"
) -> str:
    """Register a user and promote to admin, return the token."""
    token = _create_user(client, username, password)
    user_id = _get_user_id(db_session, username)
    db_session.execute(
        text("UPDATE users SET role = 'admin' WHERE id = :uid"),
        {"uid": user_id},
    )
    db_session.commit()
    return token


# ---------------------------------------------------------------------------
# Admin create user
# ---------------------------------------------------------------------------


class TestAdminCreateUser:
    """POST /admin/users — create user with role."""

    def test_without_token_gets_401(
        self, client: TestClient, db_session: Session
    ) -> None:
        resp = client.post(
            "/admin/users",
            json={"username": "newbie", "password": "pass", "role": "user"},
        )
        assert resp.status_code == 401

    def test_regular_user_gets_403(
        self, client: TestClient, db_session: Session
    ) -> None:
        token = _create_user(client, "regular_joe", "pass")
        resp = client.post(
            "/admin/users",
            headers={"Authorization": f"Bearer {token}"},
            json={"username": "newbie", "password": "pass", "role": "user"},
        )
        assert resp.status_code == 403

    def test_create_user(
        self, client: TestClient, db_session: Session
    ) -> None:
        token = _create_admin_token(client, db_session, "admin_cu")
        resp = client.post(
            "/admin/users",
            headers={"Authorization": f"Bearer {token}"},
            json={"username": "new_user", "password": "secret", "role": "user"},
        )
        assert resp.status_code == 201
        body = resp.json()
        assert body["username"] == "new_user"
        assert body["role"] == "user"
        assert body["is_active"] is True

    def test_create_child(
        self, client: TestClient, db_session: Session
    ) -> None:
        token = _create_admin_token(client, db_session, "admin_cc")
        resp = client.post(
            "/admin/users",
            headers={"Authorization": f"Bearer {token}"},
            json={"username": "kid", "password": "pass", "role": "child"},
        )
        # A child account without an age_group is rejected (fail closed).
        assert resp.status_code == 422
        assert "age_group" in resp.json()["detail"].lower()

    def test_create_user_duplicate(
        self, client: TestClient, db_session: Session
    ) -> None:
        token = _create_admin_token(client, db_session, "admin_dup")
        # First creation
        client.post(
            "/admin/users",
            headers={"Authorization": f"Bearer {token}"},
            json={"username": "dup_user", "password": "pass", "role": "user"},
        )
        # Duplicate
        resp = client.post(
            "/admin/users",
            headers={"Authorization": f"Bearer {token}"},
            json={"username": "dup_user", "password": "pass", "role": "user"},
        )
        assert resp.status_code == 409

    def test_create_user_invalid_role(
        self, client: TestClient, db_session: Session
    ) -> None:
        token = _create_admin_token(client, db_session, "admin_badrole")
        resp = client.post(
            "/admin/users",
            headers={"Authorization": f"Bearer {token}"},
            json={"username": "bad", "password": "pass", "role": "superadmin"},
        )
        assert resp.status_code == 422

    def test_create_child_with_age_group(
        self, client: TestClient, db_session: Session
    ) -> None:
        token = _create_admin_token(client, db_session, "admin_cag")
        resp = client.post(
            "/admin/users",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "username": "kid_with_age",
                "password": "pass",
                "role": "child",
                "age_group": "7_12",
            },
        )
        assert resp.status_code == 201
        body = resp.json()
        assert body["username"] == "kid_with_age"
        assert body["role"] == "child"
        assert body["age_group"] == "7_12"

    def test_create_user_invalid_age_group(
        self, client: TestClient, db_session: Session
    ) -> None:
        token = _create_admin_token(client, db_session, "admin_badag")
        resp = client.post(
            "/admin/users",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "username": "bad_age",
                "password": "pass",
                "role": "child",
                "age_group": "99_99",
            },
        )
        assert resp.status_code == 422

    def test_update_user_age_group(
        self, client: TestClient, db_session: Session
    ) -> None:
        """PUT /admin/users/{id} sets age_group."""
        admin_token = _create_admin_token(client, db_session, "admin_upd")

        # Create a child user first
        create_resp = client.post(
            "/admin/users",
            headers={"Authorization": f"Bearer {admin_token}"},
            json={
                "username": "updatable_kid",
                "password": "pass",
                "role": "child",
                "age_group": "0_6",
            },
        )
        assert create_resp.status_code == 201
        user_id = create_resp.json()["id"]

        # Update age_group
        resp = client.put(
            f"/admin/users/{user_id}",
            headers={"Authorization": f"Bearer {admin_token}"},
            json={"age_group": "13_17"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["age_group"] == "13_17"

    def test_update_user_nonexistent(
        self, client: TestClient, db_session: Session
    ) -> None:
        token = _create_admin_token(client, db_session, "admin_updne")
        resp = client.put(
            "/admin/users/999999",
            headers={"Authorization": f"Bearer {token}"},
            json={"age_group": "0_6"},
        )
        assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Poster management
# ---------------------------------------------------------------------------


class TestAdminPosters:
    """POST /admin/posters/fill-missing and /refresh-all."""

    def test_without_token_gets_401_fill(self, client: TestClient) -> None:
        resp = client.post("/admin/posters/fill-missing")
        assert resp.status_code == 401

    def test_without_token_gets_401_refresh(self, client: TestClient) -> None:
        resp = client.post("/admin/posters/refresh-all")
        assert resp.status_code == 401

    def test_regular_user_gets_403_fill(self, client: TestClient) -> None:
        token = _create_user(client, "regular_pf", "pass")
        resp = client.post(
            "/admin/posters/fill-missing",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 403

    def test_regular_user_gets_403_refresh(self, client: TestClient) -> None:
        token = _create_user(client, "regular_pr", "pass")
        resp = client.post(
            "/admin/posters/refresh-all",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 403

    @patch.object(settings, "omdb_api_key", None)
    def test_fill_missing_no_api_key(
        self, client: TestClient, db_session: Session
    ) -> None:
        token = _create_admin_token(client, db_session, "admin_nokey_f")
        resp = client.post(
            "/admin/posters/fill-missing",
            headers={"Authorization": f"Bearer {token}"},
        )
        body = resp.json()
        assert body["status"] == "error"
        assert "OMDB_API_KEY" in str(body.get("error", ""))

    @patch.object(settings, "omdb_api_key", None)
    def test_refresh_all_no_api_key(
        self, client: TestClient, db_session: Session
    ) -> None:
        token = _create_admin_token(client, db_session, "admin_nokey_r")
        resp = client.post(
            "/admin/posters/refresh-all",
            headers={"Authorization": f"Bearer {token}"},
        )
        body = resp.json()
        assert body["status"] == "error"
        assert "OMDB_API_KEY" in str(body.get("error", ""))

    @patch.object(settings, "omdb_api_key", "test_key")
    def test_fill_missing_updates_only_none(
        self, client: TestClient, db_session: Session
    ) -> None:
        """Fill missing only updates films without poster_url."""
        _create_admin_token(client, db_session, "admin_fill")

        # Create two films: one with poster, one without
        film_with = Film(
            title="Has Poster", year=2020,
            poster_url="http://old/poster.jpg", poster_source="old",
        )
        film_without = Film(title="No Poster", year=2021)
        db_session.add_all([film_with, film_without])
        db_session.commit()
        id_with, id_without = film_with.id, film_without.id

        with patch("filmoteka.api.admin.omdb_search_poster_v2") as mock_search:
            mock_search.return_value = ("http://new/poster.jpg", "omdb")
            # Call the job function directly with the test DB
            from filmoteka.api.admin import _run_fill_missing
            result = _run_fill_missing(db=db_session)

        assert result is not None
        assert result["total"] == 1
        assert result["updated"] == 1

        # Verify
        w = db_session.query(Film).filter(Film.id == id_with).first()
        wo = db_session.query(Film).filter(Film.id == id_without).first()
        assert w is not None and wo is not None
        assert w.poster_url == "http://old/poster.jpg"
        assert w.poster_source == "old"
        assert wo.poster_url == "http://new/poster.jpg"
        assert wo.poster_source == "omdb"

    @patch.object(settings, "omdb_api_key", "test_key")
    def test_refresh_all_updates_all(
        self, client: TestClient, db_session: Session
    ) -> None:
        """Refresh all updates all films regardless of existing poster."""
        _create_admin_token(client, db_session, "admin_refr")

        film_a = Film(
            title="Film A", year=2020,
            poster_url="http://old/a.jpg", poster_source="old",
        )
        film_b = Film(
            title="Film B", year=2021,
            poster_url="http://old/b.jpg", poster_source="old",
        )
        db_session.add_all([film_a, film_b])
        db_session.commit()
        id_a, id_b = film_a.id, film_b.id

        with patch("filmoteka.api.admin.omdb_search_poster_v2") as mock_search:
            def fake_lookup(
                cleaned: object, *_a: object, **_kw: object,
            ) -> tuple[str, str]:
                title = str(getattr(cleaned, "title", "x")).replace(" ", "_")
                return (f"http://new/{title}.jpg", "omdb")

            mock_search.side_effect = fake_lookup
            from filmoteka.api.admin import _run_refresh_all
            result = _run_refresh_all(db=db_session)

        assert result is not None
        assert result["total"] == 2
        assert result["updated"] == 2

        # Verify
        a = db_session.query(Film).filter(Film.id == id_a).first()
        b = db_session.query(Film).filter(Film.id == id_b).first()
        assert a is not None and b is not None
        assert a.poster_url == "http://new/Film_A.jpg"
        assert b.poster_url == "http://new/Film_B.jpg"


class TestAdminPosterSearchTitle:
    """Poster search uses the saved English ``search_title`` first."""

    def _create_film_with_media(
        self,
        db_session: Session,
        *,
        media_alias: str | None,
        search_title: str | None = None,
        file_path: str = "/media/library/1997/Брат.1997.mkv",
    ) -> Film:
        film = Film(title="Брат", year=1997)
        db_session.add(film)
        db_session.flush()
        edition = MovieEdition(film_id=film.id)
        db_session.add(edition)
        db_session.flush()
        db_session.add(MediaFile(
            edition_id=edition.id,
            file_path=file_path,
            media_alias=media_alias,
            search_title=search_title,
        ))
        db_session.commit()
        db_session.refresh(film)
        return film

    def test_poster_search_info_prefers_search_title(
        self, db_session: Session
    ) -> None:
        from filmoteka.api.admin import _poster_search_info

        film = self._create_film_with_media(
            db_session, media_alias="Брат (1997)", search_title="Brother",
        )
        title, type_, year = _poster_search_info(film, db_session)
        assert title == "Brother"
        assert type_ == "movie"
        assert year == 1997

    def test_poster_search_info_falls_back_to_media_alias(
        self, db_session: Session
    ) -> None:
        from filmoteka.api.admin import _poster_search_info

        film = self._create_film_with_media(
            db_session, media_alias="Брат (1997)",
        )
        title, _, _ = _poster_search_info(film, db_session)
        assert title == "Брат (1997)"

    @patch.object(settings, "omdb_api_key", "test_key")
    @patch("filmoteka.api.admin.omdb_search_poster_v2")
    def test_fill_missing_uses_saved_search_title(
        self,
        mock_search: MagicMock,
        db_session: Session,
    ) -> None:
        """Russian media_alias + English search_title → OMDB queried in English."""
        from filmoteka.api.admin import _run_fill_missing

        film = self._create_film_with_media(
            db_session, media_alias="Брат (1997)", search_title="Brother",
        )
        mock_search.return_value = ("http://new/brother.jpg", "omdb")

        result = _run_fill_missing(db=db_session)

        assert result is not None
        assert result["updated"] == 1
        mock_search.assert_called_once()
        assert mock_search.call_args.args[0].title == "Brother"
        db_session.refresh(film)
        assert film.poster_url == "http://new/brother.jpg"
        assert film.poster_source == "omdb"

    @patch.object(settings, "omdb_api_key", "test_key")
    @patch("filmoteka.api.admin.omdb_search_poster_v2")
    def test_fill_missing_uses_media_alias_without_search_title(
        self,
        mock_search: MagicMock,
        db_session: Session,
    ) -> None:
        """No search_title → old fallback (media_alias) is used."""
        from filmoteka.api.admin import _run_fill_missing

        self._create_film_with_media(
            db_session, media_alias="Брат (1997)",
        )
        mock_search.return_value = ("http://new/brat.jpg", "omdb")

        result = _run_fill_missing(db=db_session)

        assert result is not None
        assert result["updated"] == 1
        mock_search.assert_called_once()
        assert mock_search.call_args.args[0].title == "Брат (1997)"

    @patch.object(settings, "omdb_api_key", "test_key")
    @patch("filmoteka.api.admin.omdb_search_poster_v2")
    def test_fill_missing_falls_back_to_alias_when_english_fails(
        self,
        mock_search: MagicMock,
        db_session: Session,
    ) -> None:
        """OMDB miss on search_title → retry with Russian media_alias."""
        from filmoteka.api.admin import _run_fill_missing

        self._create_film_with_media(
            db_session, media_alias="Брат (1997)", search_title="Brother",
        )
        mock_search.side_effect = [
            None,
            ("http://new/brat.jpg", "omdb"),
        ]

        result = _run_fill_missing(db=db_session)

        assert result is not None
        assert result["updated"] == 1
        titles = [c.args[0].title for c in mock_search.call_args_list]
        assert titles == ["Brother", "Брат (1997)"]


class TestAdminPosterQuota:
    """Poster jobs stop querying OMDB after the quota is exhausted."""

    @patch.object(settings, "omdb_api_key", "test_key")
    def test_fill_missing_stops_on_quota(
        self, db_session: Session
    ) -> None:
        from filmoteka.api.admin import _run_fill_missing
        from filmoteka.infrastructure.metadata_providers import OmdbQuotaExceeded

        for i in range(3):
            db_session.add(Film(title=f"Quota Film {i}", year=2020 + i))
        db_session.commit()

        mock = MagicMock(side_effect=[
            ("http://new/ok.jpg", "omdb"),
            OmdbQuotaExceeded("Request limit reached!"),
        ])
        with patch(
            "filmoteka.api.admin.omdb_search_poster_v2", mock,
        ), patch(
            "filmoteka.api.admin.cache_poster",
        ):
            # Deterministic call order for exact call-count assertions.
            result = _run_fill_missing(db=db_session, max_workers=1)

        assert result is not None
        assert result["total"] == 3
        assert result["updated"] == 1
        assert result["errors"] == []
        assert result["quota_exhausted"] is True
        assert result["skipped_due_to_quota"] == 1
        assert mock.call_count == 2  # 1st ok, 2nd quota, 3rd never queried
        films = db_session.query(Film).all()
        assert sum(1 for f in films if f.poster_url is not None) == 1

    @patch.object(settings, "omdb_api_key", "test_key")
    def test_refresh_all_stops_on_quota(
        self, db_session: Session
    ) -> None:
        from filmoteka.api.admin import _run_refresh_all
        from filmoteka.infrastructure.metadata_providers import OmdbQuotaExceeded

        for i in range(3):
            db_session.add(Film(
                title=f"Refresh Quota {i}", year=2020 + i,
                poster_url="http://old/x.jpg", poster_source="old",
            ))
        db_session.commit()

        mock = MagicMock(side_effect=[
            ("http://new/ok.jpg", "omdb"),
            OmdbQuotaExceeded("Request limit reached!"),
        ])
        with patch(
            "filmoteka.api.admin.omdb_search_poster_v2", mock,
        ), patch(
            "filmoteka.api.admin.cache_poster",
        ):
            # Deterministic call order for exact call-count assertions.
            result = _run_refresh_all(db=db_session, max_workers=1)

        assert result is not None
        assert result["total"] == 3
        assert result["updated"] == 1
        assert result["errors"] == []
        assert result["quota_exhausted"] is True
        assert result["skipped_due_to_quota"] == 1
        assert mock.call_count == 2
        refreshed = db_session.query(Film).filter(
            Film.poster_url == "http://new/ok.jpg"
        ).all()
        assert len(refreshed) == 1


class TestAdminPosterParallel:
    """POSTER-011 — poster jobs use a bounded worker pool."""

    @staticmethod
    def _add_films(
        db_session: Session,
        count: int,
        *,
        prefix: str,
        with_old_poster: bool = False,
    ) -> list[Film]:
        films: list[Film] = []
        for i in range(count):
            kwargs: dict[str, object] = {
                "title": f"{prefix} {i}",
                "year": 2020 + i,
            }
            if with_old_poster:
                kwargs["poster_url"] = f"http://old/{prefix}-{i}.jpg"
                kwargs["poster_source"] = "old"
            films.append(Film(**kwargs))
        db_session.add_all(films)
        db_session.commit()
        for film in films:
            db_session.refresh(film)
        return films

    @staticmethod
    def _barrier_mock(
        parties: int,
        timeout: float = 3.0,
    ) -> tuple[object, dict[str, int], threading.Lock]:
        """Mock whose calls rendezvous at a Barrier — proves concurrency.

        If lookups run serially, the barrier times out and the test fails
        deterministically; there is no wall-clock threshold on total runtime.
        """
        lock = threading.Lock()
        state = {"active": 0, "max_active": 0, "calls": 0}
        barrier = threading.Barrier(parties, timeout=timeout)

        def fake(
            cleaned: object,
            api_key: str,
            type_: str | None = None,
            context: object = None,
        ) -> tuple[str, str]:
            with lock:
                state["active"] += 1
                state["calls"] += 1
                state["max_active"] = max(
                    state["max_active"], state["active"],
                )
            try:
                barrier.wait()
            finally:
                with lock:
                    state["active"] -= 1
            title = getattr(cleaned, "title", "x")
            return (f"http://img/{title}.jpg", "omdb")

        return fake, state, lock

    @staticmethod
    def _progress_entries() -> list[object]:
        from filmoteka.api import admin as admin_module

        job_id = admin_module._active_poster_job_id or 0
        return list(admin_module._poster_progress.get(job_id, []))

    @patch.object(settings, "omdb_api_key", "test_key")
    def test_fill_missing_runs_lookups_in_parallel(
        self, db_session: Session,
    ) -> None:
        from filmoteka.api.admin import _run_fill_missing

        films = self._add_films(db_session, 4, prefix="Parallel")
        fake, state, _ = self._barrier_mock(parties=4)

        with patch(
            "filmoteka.api.admin.omdb_search_poster_v2", side_effect=fake,
        ), patch(
            "filmoteka.api.admin.cache_poster", return_value=None,
        ) as mock_cache:
            result = _run_fill_missing(db=db_session, max_workers=4)

        assert result is not None
        assert result["total"] == 4
        assert result["updated"] == 4
        assert result["skipped"] == 0
        assert result["errors"] == []
        assert result["quota_exhausted"] is False
        assert result["skipped_due_to_quota"] == 0
        assert state["calls"] == 4
        # All four workers must be in flight simultaneously to pass the
        # barrier; serial execution can never reach max_active == 4.
        assert state["max_active"] == 4
        assert mock_cache.call_count == 4

        for film in films:
            db_session.refresh(film)
            assert film.poster_url == f"http://img/{film.title}.jpg"
            assert film.poster_source == "omdb"

        entries = self._progress_entries()
        assert len(entries) == 4
        assert all(e.status == "completed" for e in entries)
        by_id = {e.film_id: e for e in entries}
        for film in films:
            assert by_id[film.id].poster_url == f"http://img/{film.title}.jpg"

    @patch.object(settings, "omdb_api_key", "test_key")
    def test_refresh_all_runs_lookups_in_parallel(
        self, db_session: Session,
    ) -> None:
        from filmoteka.api.admin import _run_refresh_all

        films = self._add_films(
            db_session, 4, prefix="RefreshPar", with_old_poster=True,
        )
        fake, state, _ = self._barrier_mock(parties=4)

        with patch(
            "filmoteka.api.admin.omdb_search_poster_v2", side_effect=fake,
        ), patch("filmoteka.api.admin.cache_poster", return_value=None):
            result = _run_refresh_all(db=db_session, max_workers=4)

        assert result is not None
        assert result["total"] == 4
        assert result["updated"] == 4
        assert result["errors"] == []
        assert result["quota_exhausted"] is False
        assert state["max_active"] == 4
        for film in films:
            db_session.refresh(film)
            assert film.poster_url == f"http://img/{film.title}.jpg"
        entries = self._progress_entries()
        assert len(entries) == 4
        assert all(e.status == "completed" for e in entries)

    @patch.object(settings, "omdb_api_key", "test_key")
    def test_fill_missing_parallel_quota_stops_quickly(
        self, db_session: Session,
    ) -> None:
        from filmoteka.api.admin import _run_fill_missing
        from filmoteka.infrastructure.metadata_providers import OmdbQuotaExceeded

        films = self._add_films(db_session, 8, prefix="QuotaPar")
        lock = threading.Lock()
        calls = [0]

        def quota_mock(
            cleaned: object,
            api_key: str,
            type_: str | None = None,
            context: object = None,
        ) -> tuple[str, str]:
            with lock:
                calls[0] += 1
            raise OmdbQuotaExceeded("Request limit reached!")

        with patch(
            "filmoteka.api.admin.omdb_search_poster_v2", side_effect=quota_mock,
        ), patch("filmoteka.api.admin.cache_poster", return_value=None):
            result = _run_fill_missing(db=db_session, max_workers=3)

        assert result is not None
        assert result["total"] == 8
        assert result["updated"] == 0
        assert result["skipped"] == 8
        assert result["errors"] == []
        assert result["quota_exhausted"] is True
        assert result["skipped_due_to_quota"] == 7
        # Only the initially dispatched batch may hit the network.
        assert 1 <= calls[0] <= 3
        for film in films:
            db_session.refresh(film)
            assert film.poster_url is None
        entries = self._progress_entries()
        assert len(entries) == 8
        assert all(e.status == "skipped" for e in entries)
        assert not any(e.status == "processing" for e in entries)

    @patch.object(settings, "omdb_api_key", "test_key")
    def test_refresh_all_parallel_quota_preserves_old_posters(
        self, db_session: Session,
    ) -> None:
        from filmoteka.api.admin import _run_refresh_all
        from filmoteka.infrastructure.metadata_providers import OmdbQuotaExceeded

        films = self._add_films(
            db_session, 6, prefix="RefreshQuotaPar", with_old_poster=True,
        )
        lock = threading.Lock()
        calls = [0]

        def quota_mock(
            cleaned: object,
            api_key: str,
            type_: str | None = None,
            context: object = None,
        ) -> tuple[str, str]:
            with lock:
                calls[0] += 1
            raise OmdbQuotaExceeded("Request limit reached!")

        with patch(
            "filmoteka.api.admin.omdb_search_poster_v2", side_effect=quota_mock,
        ), patch("filmoteka.api.admin.cache_poster", return_value=None):
            result = _run_refresh_all(db=db_session, max_workers=3)

        assert result is not None
        assert result["total"] == 6
        assert result["updated"] == 0
        assert result["skipped"] == 6
        assert result["errors"] == []
        assert result["quota_exhausted"] is True
        assert result["skipped_due_to_quota"] == 5
        assert 1 <= calls[0] <= 3
        for film in films:
            db_session.refresh(film)
            assert film.poster_url == f"http://old/RefreshQuotaPar-{films.index(film)}.jpg"
        entries = self._progress_entries()
        assert len(entries) == 6
        assert all(e.status == "skipped" for e in entries)

    @patch.object(settings, "omdb_api_key", "test_key")
    def test_fill_missing_cancel_stops_dispatch_and_commits_processed(
        self, db_session: Session,
    ) -> None:
        from filmoteka.api.admin import _run_fill_missing

        films = self._add_films(db_session, 6, prefix="CancelPar")
        lock = threading.Lock()
        calls: list[str] = []

        def fake(
            cleaned: object,
            api_key: str,
            type_: str | None = None,
            context: object = None,
        ) -> tuple[str, str]:
            with lock:
                calls.append(str(getattr(cleaned, "title", "x")))
            title = getattr(cleaned, "title", "x")
            return (f"http://img/{title}.jpg", "omdb")

        checks = [0]

        def fake_should_stop(*_a: object, **_kw: object) -> bool:
            checks[0] += 1
            return checks[0] >= 2

        # Single worker: one lookup is dispatched/completed, then the second
        # should_stop check cancels before the next film — fully deterministic.
        with patch(
            "filmoteka.api.admin.omdb_search_poster_v2", side_effect=fake,
        ), patch(
            "filmoteka.api.admin.cache_poster", return_value=None,
        ), patch(
            "filmoteka.api.admin.should_stop", side_effect=fake_should_stop,
        ):
            result = _run_fill_missing(db=db_session, max_workers=1)

        assert result is not None
        assert result["total"] == 6
        assert result["updated"] == 1
        assert result["skipped"] == 5
        assert result["errors"] == []
        assert result["quota_exhausted"] is False
        assert len(calls) == 1
        persisted = db_session.query(Film).filter(
            Film.poster_url.isnot(None)
        ).count()
        assert persisted == result["updated"]
        entries = self._progress_entries()
        assert len(entries) == 6
        assert all(e.status in ("completed", "skipped") for e in entries)
        assert sum(e.status == "completed" for e in entries) == result["updated"]
        # Remaining films must not have been touched.
        untouched = [
            f for f in films
            if db_session.get(Film, f.id).poster_url is None
        ]
        assert len(untouched) == 5

    @patch.object(settings, "omdb_api_key", "test_key")
    def test_fill_missing_cancel_before_start_makes_no_calls(
        self, db_session: Session,
    ) -> None:
        from filmoteka.api.admin import _run_fill_missing

        self._add_films(db_session, 3, prefix="CancelEarly")

        mock = MagicMock(side_effect=AssertionError("no lookup expected"))
        with patch(
            "filmoteka.api.admin.omdb_search_poster_v2", mock,
        ), patch(
            "filmoteka.api.admin.should_stop", return_value=True,
        ):
            result = _run_fill_missing(db=db_session, max_workers=3)

        assert result is not None
        assert result["total"] == 3
        assert result["updated"] == 0
        assert result["skipped"] == 3
        assert result["errors"] == []
        assert mock.call_count == 0
        entries = self._progress_entries()
        assert len(entries) == 3
        assert all(e.status == "skipped" for e in entries)

    @patch.object(settings, "omdb_api_key", "test_key")
    def test_fill_missing_worker_error_is_recorded_not_fatal(
        self, db_session: Session,
    ) -> None:
        from filmoteka.api.admin import _run_fill_missing

        good = Film(title="Good Worker Film", year=2020)
        bad = Film(title="Bad Worker Film", year=2021)
        db_session.add_all([good, bad])
        db_session.commit()
        db_session.refresh(good)
        db_session.refresh(bad)
        good_id, bad_id = good.id, bad.id

        def fake(
            cleaned: object,
            api_key: str,
            type_: str | None = None,
            context: object = None,
        ) -> tuple[str, str]:
            title = str(getattr(cleaned, "title", ""))
            if title.startswith("Bad"):
                raise RuntimeError("worker boom")
            return (f"http://img/{title}.jpg", "omdb")

        with patch(
            "filmoteka.api.admin.omdb_search_poster_v2", side_effect=fake,
        ), patch("filmoteka.api.admin.cache_poster", return_value=None):
            result = _run_fill_missing(db=db_session, max_workers=2)

        assert result is not None
        assert result["total"] == 2
        assert result["updated"] == 1
        assert result["skipped"] == 1
        assert result["quota_exhausted"] is False
        assert len(result["errors"]) == 1
        assert f"Film #{bad_id}" in result["errors"][0]
        assert "worker boom" in result["errors"][0]
        db_session.refresh(good)
        db_session.refresh(bad)
        assert good.poster_url == "http://img/Good Worker Film.jpg"
        assert bad.poster_url is None
        by_id = {e.film_id: e for e in self._progress_entries()}
        assert by_id[good_id].status == "completed"
        assert by_id[bad_id].status == "error"
        assert by_id[bad_id].error == "worker boom"

    @patch.object(settings, "omdb_api_key", "test_key")
    def test_fill_missing_cancel_signals_worker_mid_lookup(
        self, db_session: Session,
    ) -> None:
        """Cancel poll sets stop_event, which breaks a worker's wait/retry."""
        from filmoteka.api.admin import _run_fill_missing
        from filmoteka.infrastructure.metadata_providers import (
            OmdbSearchCancelled,
        )

        self._add_films(db_session, 1, prefix="CancelInFlight")
        started = threading.Event()
        saw_cancel = threading.Event()
        checks = [0]

        def slow_lookup(
            cleaned: object,
            api_key: str,
            type_: str | None = None,
            context: object = None,
        ) -> tuple[str, str]:
            cancel_event = getattr(context, "cancel_event", None)
            assert cancel_event is not None
            started.set()
            if cancel_event.wait(timeout=5):
                saw_cancel.set()
                raise OmdbSearchCancelled("cancelled")
            return ("http://img/never.jpg", "omdb")

        def fake_should_stop(*_a: object, **_kw: object) -> bool:
            checks[0] += 1
            if checks[0] == 1:
                return False
            # Make sure the worker entered the lookup before cancelling.
            started.wait(timeout=2)
            return True

        with patch(
            "filmoteka.api.admin.omdb_search_poster_v2", side_effect=slow_lookup,
        ), patch(
            "filmoteka.api.admin.cache_poster", return_value=None,
        ) as mock_cache, patch(
            "filmoteka.api.admin.should_stop", side_effect=fake_should_stop,
        ):
            result = _run_fill_missing(db=db_session, max_workers=1)

        assert result is not None
        assert result["total"] == 1
        assert result["updated"] == 0
        assert result["skipped"] == 1
        assert result["errors"] == []
        assert result["quota_exhausted"] is False
        assert started.is_set()
        assert saw_cancel.wait(timeout=2)
        assert mock_cache.call_count == 0
        entries = self._progress_entries()
        assert len(entries) == 1
        assert entries[0].status == "skipped"

    @patch.object(settings, "omdb_api_key", "test_key")
    def test_fill_missing_cancel_after_lookup_still_caches_poster(
        self, db_session: Session,
    ) -> None:
        """stop_event set between lookup and cache → cache still attempted."""
        from filmoteka.api.admin import _run_fill_missing

        films = self._add_films(db_session, 1, prefix="CancelCache")
        cached: list[tuple[str, int, str | None]] = []

        def fake(
            cleaned: object,
            api_key: str,
            type_: str | None = None,
            context: object = None,
        ) -> tuple[str, str]:
            # Simulate cancellation arriving right after the lookup returns.
            cancel_event = getattr(context, "cancel_event", None)
            assert cancel_event is not None
            cancel_event.set()
            title = getattr(cleaned, "title", "x")
            return (f"http://img/{title}.jpg", "omdb")

        def fake_cache(kind: str, entity_id: int, url: str | None) -> None:
            cached.append((kind, entity_id, url))

        with patch(
            "filmoteka.api.admin.omdb_search_poster_v2", side_effect=fake,
        ), patch(
            "filmoteka.api.admin.cache_poster", side_effect=fake_cache,
        ), patch(
            "filmoteka.api.admin.should_stop", return_value=False,
        ):
            result = _run_fill_missing(db=db_session, max_workers=1)

        assert result is not None
        assert result["updated"] == 1
        db_session.refresh(films[0])
        assert films[0].poster_url == "http://img/CancelCache 0.jpg"
        assert cached == [(
            "film", films[0].id, "http://img/CancelCache 0.jpg",
        )]

    def test_worker_caches_poster_even_if_cancelled_after_lookup(self) -> None:
        """Unit-level proof: result is only returned after cache_fn runs."""
        from filmoteka.api.admin import _poster_lookup_worker
        from filmoteka.infrastructure.metadata_providers import (
            CleanedTitle,
            OmdbSearchContext,
        )

        stop_event = threading.Event()
        cached: list[tuple[str, int, str | None]] = []

        def search_fn(
            cleaned: object,
            api_key: str,
            type_: str | None = None,
            context: object = None,
        ) -> tuple[str, str]:
            stop_event.set()
            return ("http://cdn/race.jpg", "omdb")

        def cache_fn(kind: str, entity_id: int, url: str | None) -> None:
            cached.append((kind, entity_id, url))

        result = _poster_lookup_worker(
            42,
            "movie",
            [CleanedTitle("Race Film", 2020)],
            "test_key",
            OmdbSearchContext(cancel_event=stop_event),
            search_fn,
            cache_fn,
            stop_event,
        )

        assert result == ("http://cdn/race.jpg", "omdb")
        assert cached == [("film", 42, "http://cdn/race.jpg")]

    def test_worker_returns_none_on_cancelled_lookup(self) -> None:
        """OmdbSearchCancelled from search_fn is handled by the worker."""
        from filmoteka.api.admin import _poster_lookup_worker
        from filmoteka.infrastructure.metadata_providers import (
            CleanedTitle,
            OmdbSearchCancelled,
            OmdbSearchContext,
        )

        stop_event = threading.Event()
        cached: list[tuple[str, int, str | None]] = []

        def search_fn(
            cleaned: object,
            api_key: str,
            type_: str | None = None,
            context: object = None,
        ) -> tuple[str, str]:
            raise OmdbSearchCancelled("cancelled")

        def cache_fn(kind: str, entity_id: int, url: str | None) -> None:
            cached.append((kind, entity_id, url))

        result = _poster_lookup_worker(
            7,
            "movie",
            [CleanedTitle("Cancelled Film", 2020)],
            "test_key",
            OmdbSearchContext(cancel_event=stop_event),
            search_fn,
            cache_fn,
            stop_event,
        )

        assert result is None
        assert cached == []

    @patch.object(settings, "omdb_api_key", "test_key")
    def test_fill_missing_prepares_each_film_once(
        self, db_session: Session,
    ) -> None:
        """Preparation walks candidates/info once per film, not twice."""
        from filmoteka.api import admin as admin_module
        from filmoteka.api.admin import _run_fill_missing

        self._add_films(db_session, 3, prefix="PrepareOnce")
        with patch(
            "filmoteka.api.admin._poster_search_candidates",
            wraps=admin_module._poster_search_candidates,
        ) as mock_candidates, patch(
            "filmoteka.api.admin._poster_search_info",
            wraps=admin_module._poster_search_info,
        ) as mock_info, patch(
            "filmoteka.api.admin.omdb_search_poster_v2", return_value=None,
        ), patch("filmoteka.api.admin.cache_poster", return_value=None):
            result = _run_fill_missing(db=db_session, max_workers=2)

        assert result is not None
        assert result["total"] == 3
        assert mock_candidates.call_count == 3
        assert mock_info.call_count == 3


class TestPoster014AdminSafety:
    """POSTER-014 — poster URL collisions and family-safe guards."""

    @staticmethod
    def _omdb_response(body: bytes) -> MagicMock:
        response = MagicMock()
        response.status = 200
        response.read.return_value = body
        return response

    @staticmethod
    def _add_film(
        db_session: Session,
        title: str,
        year: int,
        *,
        is_family_video: bool = False,
    ) -> Film:
        film = Film(
            title=title,
            year=year,
            is_family_video=is_family_video,
        )
        db_session.add(film)
        db_session.commit()
        db_session.refresh(film)
        return film

    @patch.object(settings, "omdb_api_key", "test_key")
    def test_colliding_poster_url_not_assigned_to_other_title(
        self, db_session: Session,
    ) -> None:
        from filmoteka.api.admin import _run_fill_missing

        first = self._add_film(db_session, "Зеленые моря", 2005)
        second = self._add_film(db_session, "Другой фильм", 2005)

        with patch(
            "filmoteka.api.admin.omdb_search_poster_v2",
            return_value=("http://cdn/shared.jpg", "omdb"),
        ), patch("filmoteka.api.admin.cache_poster", return_value=None):
            result = _run_fill_missing(db=db_session, max_workers=1)

        assert result is not None
        assert result["updated"] == 1
        db_session.refresh(first)
        db_session.refresh(second)
        posters = [first, second]
        assigned = [f for f in posters if f.poster_url is not None]
        conflicted = [f for f in posters if f.poster_url is None]
        assert len(assigned) == 1
        assert assigned[0].poster_url == "http://cdn/shared.jpg"
        assert len(conflicted) == 1
        assert conflicted[0].poster_source is None
        assert conflicted[0].needs_review is True

        from filmoteka.api import admin as admin_module

        job_id = admin_module._active_poster_job_id or 0
        entries = list(admin_module._poster_progress.get(job_id, []))
        assert sum(1 for e in entries if e.poster_url) == 1
        assert all(
            e.poster_url is None or e.poster_url == "http://cdn/shared.jpg"
            for e in entries
        )

    @patch.object(settings, "omdb_api_key", "test_key")
    def test_same_normalized_title_may_share_poster_url(
        self, db_session: Session,
    ) -> None:
        from filmoteka.api.admin import _run_fill_missing

        first = self._add_film(db_session, "Зелёные моря", 2005)
        second = self._add_film(db_session, "Зеленые моря", 2005)

        with patch(
            "filmoteka.api.admin.omdb_search_poster_v2",
            return_value=("http://cdn/shared.jpg", "omdb"),
        ), patch("filmoteka.api.admin.cache_poster", return_value=None):
            result = _run_fill_missing(db=db_session, max_workers=1)

        assert result is not None
        assert result["updated"] == 2
        db_session.refresh(first)
        db_session.refresh(second)
        assert first.poster_url == "http://cdn/shared.jpg"
        assert second.poster_url == "http://cdn/shared.jpg"

    @patch.object(settings, "omdb_api_key", "test_key")
    def test_family_video_rejects_r_rated_poster(
        self, db_session: Session,
    ) -> None:
        from filmoteka.api.admin import _run_fill_missing

        film = self._add_film(
            db_session, "Green Sea", 2005, is_family_video=True,
        )

        def fake_urlopen(req: object, **_kw: object) -> MagicMock:
            url = str(getattr(req, "full_url", ""))
            if "?t=" in url or "&t=" in url:
                body = json.dumps({
                    "Title": "Green Sea",
                    "Year": "2005",
                    "Rated": "R",
                    "Genre": "Horror",
                    "Poster": "http://cdn/unsafe.jpg",
                    "Response": "True",
                }).encode()
                return self._omdb_response(body)
            return self._omdb_response(json.dumps({
                "Response": "False",
                "Error": "Movie not found!",
            }).encode())

        with patch(
            "filmoteka.infrastructure.metadata_providers.urlopen",
            side_effect=fake_urlopen,
        ), patch("filmoteka.api.admin.cache_poster", return_value=None):
            result = _run_fill_missing(db=db_session, max_workers=1)

        assert result is not None
        assert result["updated"] == 0
        db_session.refresh(film)
        assert film.poster_url is None
        assert film.poster_source is None

    @patch.object(settings, "omdb_api_key", "test_key")
    def test_family_video_accepts_safe_poster(
        self, db_session: Session,
    ) -> None:
        from filmoteka.api.admin import _run_fill_missing

        film = self._add_film(
            db_session, "Green Sea", 2005, is_family_video=True,
        )
        body = json.dumps({
            "Title": "Green Sea",
            "Year": "2005",
            "Rated": "PG",
            "Genre": "Family, Adventure",
            "Poster": "http://cdn/safe.jpg",
            "Response": "True",
        }).encode()

        with patch(
            "filmoteka.infrastructure.metadata_providers.urlopen",
            return_value=self._omdb_response(body),
        ), patch("filmoteka.api.admin.cache_poster", return_value=None):
            result = _run_fill_missing(db=db_session, max_workers=1)

        assert result is not None
        assert result["updated"] == 1
        db_session.refresh(film)
        assert film.poster_url == "http://cdn/safe.jpg"

    @patch.object(settings, "omdb_api_key", "test_key")
    def test_family_video_lookup_passes_family_safe_flag(
        self, db_session: Session,
    ) -> None:
        from filmoteka.api.admin import _run_fill_missing

        self._add_film(db_session, "Green Sea", 2005, is_family_video=True)
        with patch(
            "filmoteka.api.admin.omdb_search_poster_v2",
            return_value=None,
        ) as mock_search, patch(
            "filmoteka.api.admin.cache_poster", return_value=None,
        ):
            _run_fill_missing(db=db_session, max_workers=1)

        assert mock_search.call_count >= 1
        assert all(
            call.kwargs.get("family_safe") is True
            for call in mock_search.call_args_list
        )


class TestAdminFilmEdit:
    """PUT /admin/films/{film_id} — film card editing."""

    def _create_film(
        self, db_session: Session, title: str = "Original Title",
        year: int = 2020, description: str | None = "Original desc.",
        needs_review: bool = False,
    ) -> Film:
        film = Film(
            title=title, year=year, description=description,
            needs_review=needs_review,
        )
        db_session.add(film)
        db_session.commit()
        db_session.refresh(film)
        return film

    def test_without_token_gets_401(
        self, client: TestClient, db_session: Session
    ) -> None:
        film = self._create_film(db_session)
        resp = client.put(f"/admin/films/{film.id}", json={"title": "New"})
        assert resp.status_code == 401

    def test_regular_user_gets_403(
        self, client: TestClient, db_session: Session
    ) -> None:
        film = self._create_film(db_session)
        token = _create_user(client, "regular_edit", "pass")
        resp = client.put(
            f"/admin/films/{film.id}",
            json={"title": "New"},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 403

    def test_edit_nonexistent_film_returns_404(
        self, client: TestClient, db_session: Session
    ) -> None:
        token = _create_admin_token(client, db_session, "admin_edit_404")
        resp = client.put(
            "/admin/films/99999",
            json={"title": "Nope"},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 404

    def test_admin_can_edit_title(
        self, client: TestClient, db_session: Session
    ) -> None:
        film = self._create_film(db_session)
        token = _create_admin_token(client, db_session, "admin_edit_t")
        resp = client.put(
            f"/admin/films/{film.id}",
            json={"title": "New Title"},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["title"] == "New Title"
        assert body["year"] == 2020
        assert body["description"] == "Original desc."

    def test_admin_can_edit_year(
        self, client: TestClient, db_session: Session
    ) -> None:
        film = self._create_film(db_session)
        token = _create_admin_token(client, db_session, "admin_edit_y")
        resp = client.put(
            f"/admin/films/{film.id}",
            json={"year": 1999},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["title"] == "Original Title"
        assert body["year"] == 1999

    def test_admin_can_edit_description(
        self, client: TestClient, db_session: Session
    ) -> None:
        film = self._create_film(db_session)
        token = _create_admin_token(client, db_session, "admin_edit_d")
        resp = client.put(
            f"/admin/films/{film.id}",
            json={"description": "New desc."},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["description"] == "New desc."

    def test_admin_can_edit_all_fields(
        self, client: TestClient, db_session: Session
    ) -> None:
        film = self._create_film(db_session)
        token = _create_admin_token(client, db_session, "admin_edit_all")
        resp = client.put(
            f"/admin/films/{film.id}",
            json={"title": "A", "year": 2001, "description": "B"},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["title"] == "A"
        assert body["year"] == 2001
        assert body["description"] == "B"

    def test_edit_clears_needs_review(
        self, client: TestClient, db_session: Session
    ) -> None:
        film = self._create_film(db_session, needs_review=True)
        assert film.needs_review is True
        token = _create_admin_token(client, db_session, "admin_edit_nr")
        resp = client.put(
            f"/admin/films/{film.id}",
            json={"title": "Fixed"},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["needs_review"] is False
        assert body["title"] == "Fixed"

    def test_edit_without_changes_preserves_needs_review(
        self, client: TestClient, db_session: Session
    ) -> None:
        film = self._create_film(db_session, needs_review=True)
        token = _create_admin_token(client, db_session, "admin_edit_nc")
        resp = client.put(
            f"/admin/films/{film.id}",
            json={},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 200
        body = resp.json()
        # No fields changed → needs_review stays True
        assert body["needs_review"] is True
        assert body["title"] == "Original Title"

    def test_admin_can_edit_age_rating(
        self, client: TestClient, db_session: Session
    ) -> None:
        film = self._create_film(db_session)
        token = _create_admin_token(client, db_session, "admin_ar")
        resp = client.put(
            f"/admin/films/{film.id}",
            json={"age_rating": "R"},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 200
        assert resp.json()["age_rating"] == "R"

    def test_admin_can_edit_is_family_video(
        self, client: TestClient, db_session: Session
    ) -> None:
        film = self._create_film(db_session)
        token = _create_admin_token(client, db_session, "admin_fam")
        resp = client.put(
            f"/admin/films/{film.id}",
            json={"is_family_video": True},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["is_family_video"] is True

    def test_admin_can_edit_country(
        self, client: TestClient, db_session: Session
    ) -> None:
        film = self._create_film(db_session)
        token = _create_admin_token(client, db_session, "admin_cntry")
        resp = client.put(
            f"/admin/films/{film.id}",
            json={"country": "USA"},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 200
        assert resp.json()["country"] == "USA"

    def test_admin_can_edit_all_new_fields(
        self, client: TestClient, db_session: Session
    ) -> None:
        film = self._create_film(db_session)
        token = _create_admin_token(client, db_session, "admin_all_new")
        resp = client.put(
            f"/admin/films/{film.id}",
            json={
                "age_rating": "PG-13",
                "is_family_video": True,
                "country": "UK",
            },
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["age_rating"] == "PG-13"
        assert body["is_family_video"] is True
        assert body["country"] == "UK"


class TestAdminMediaReindex:
    """POST /admin/media/reindex — fix broken media file paths."""

    def test_without_token_gets_401(self, client: TestClient) -> None:
        resp = client.post("/admin/media/reindex")
        assert resp.status_code == 401

    def test_regular_user_gets_403(self, client: TestClient) -> None:
        token = _create_user(client, "regular_reindex", "pass")
        resp = client.post(
            "/admin/media/reindex",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 403

    def test_reindex_fixes_broken_path(
        self, client: TestClient, db_session: Session, tmp_path: Path
    ) -> None:
        """MediaFile with a non-existent path gets fixed when the file
        exists under the library root."""
        _create_admin_token(client, db_session, "admin_reindex1")

        test_session = sessionmaker(bind=create_engine(TEST_DATABASE_URL))

        try:
            video = tmp_path / "library" / "Action" / "movie.mp4"
            video.parent.mkdir(parents=True)
            video.write_bytes(b"real content")

            # Insert test data via the test_session
            test_db = test_session()
            film = Film(title="Broken Path", year=2020)
            test_db.add(film)
            test_db.flush()
            edition = MovieEdition(film_id=film.id)
            test_db.add(edition)
            test_db.flush()
            media = MediaFile(
                edition_id=edition.id,
                file_path="/old/media/library/Action/movie.mp4",
                file_size=100,
            )
            test_db.add(media)
            test_db.commit()
            media_id = media.id

            config = LibraryConfig.model_validate({
                "paths": {
                    "downloads_root": str(tmp_path),
                    "target_root": str(tmp_path / "library"),
                },
                "import": {"extensions": [".mp4"], "max_file_size_gb": 50},
                "organization": "by_year",
            })
            client.app.dependency_overrides[get_library_config] = lambda: config  # type: ignore[attr-defined]

            from filmoteka.api.admin import _run_reindex
            result = _run_reindex(config, db=db_session)

            assert result is not None
            assert result["total"] == 1
            assert result["fixed"] == 1
            assert result["skipped"] == 0

            fixed = db_session.query(MediaFile).filter(MediaFile.id == media_id).first()
            assert fixed is not None
            assert fixed.file_path == str(video)
        finally:
            client.app.dependency_overrides.pop(get_library_config, None)  # type: ignore[attr-defined]

    def test_reindex_skips_valid_paths(
        self, client: TestClient, db_session: Session, tmp_path: Path
    ) -> None:
        """MediaFile with a valid path is skipped (not counted as fixed)."""
        _create_admin_token(client, db_session, "admin_reindex2")

        try:
            video = tmp_path / "valid.mp4"
            video.write_bytes(b"content")

            film = Film(title="Valid Path", year=2020)
            db_session.add(film)
            db_session.flush()
            edition = MovieEdition(film_id=film.id)
            db_session.add(edition)
            db_session.flush()
            media = MediaFile(
                edition_id=edition.id,
                file_path=str(video),
                file_size=100,
            )
            db_session.add(media)
            db_session.commit()

            config = LibraryConfig.model_validate({
                "paths": {
                    "downloads_root": str(tmp_path),
                    "target_root": str(tmp_path),
                },
                "import": {"extensions": [".mp4"], "max_file_size_gb": 50},
                "organization": "by_year",
            })
            client.app.dependency_overrides[get_library_config] = lambda: config  # type: ignore[attr-defined]

            from filmoteka.api.admin import _run_reindex
            result = _run_reindex(config, db=db_session)

            assert result is not None
            assert result["total"] >= 1
            assert result["fixed"] == 0
            assert result["skipped"] >= 1
        finally:
            client.app.dependency_overrides.pop(get_library_config, None)  # type: ignore[attr-defined]


# ── Background job infrastructure ────────────────────────────────


class TestBackgroundJobs:
    """BackgroundJob lifecycle and list endpoint."""

    def _auth(self, token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}"}

    def test_job_lifecycle(
        self, client: TestClient, db_session: Session
    ) -> None:
        """pending → running → completed lifecycle."""
        from filmoteka.domain.tasks.models import BackgroundJob
        job = BackgroundJob(type="test_lifecycle", status="pending")
        db_session.add(job)
        db_session.commit()
        assert job.status == "pending"

        job.status = "running"
        db_session.commit()
        assert job.status == "running"

        job.status = "completed"
        job.result = {"ok": True}
        db_session.commit()

        token = _create_admin_token(client, db_session, "bg_lifecycle")
        resp = client.get(
            f"/admin/jobs/{job.id}",
            headers=self._auth(token),
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "completed"
        assert body["result"] == {"ok": True}

    def test_job_failure(
        self, client: TestClient, db_session: Session
    ) -> None:
        """Job error is persisted and visible via API."""
        from filmoteka.domain.tasks.models import BackgroundJob
        job = BackgroundJob(type="test_fail", status="failed", error="Something broke")
        db_session.add(job)
        db_session.commit()

        token = _create_admin_token(client, db_session, "bg_fail")
        resp = client.get(
            f"/admin/jobs/{job.id}",
            headers=self._auth(token),
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "failed"
        assert "Something broke" in body["error"]

    def test_job_result_stored(
        self, client: TestClient, db_session: Session
    ) -> None:
        """Job result with nested dict is stored and returned."""
        from filmoteka.domain.tasks.models import BackgroundJob
        result = {"total": 10, "updated": 5, "errors": ["err1"]}
        job = BackgroundJob(type="test_result", status="completed", result=result)
        db_session.add(job)
        db_session.commit()

        token = _create_admin_token(client, db_session, "bg_result")
        resp = client.get(
            f"/admin/jobs/{job.id}",
            headers=self._auth(token),
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["result"]["total"] == 10
        assert body["result"]["errors"] == ["err1"]

    def test_list_jobs_pagination(
        self, client: TestClient, db_session: Session
    ) -> None:
        """GET /admin/jobs respects skip and limit."""
        token = _create_admin_token(client, db_session, "bg_paginate")

        resp = client.get(
            "/admin/jobs?skip=0&limit=2",
            headers=self._auth(token),
        )
        assert resp.status_code == 200
        body = resp.json()
        assert len(body["items"]) <= 2

    def test_get_job_not_found(
        self, client: TestClient, db_session: Session
    ) -> None:
        """Non-existent job ID returns 404."""
        token = _create_admin_token(client, db_session, "bg_notfound")
        resp = client.get(
            "/admin/jobs/999999",
            headers=self._auth(token),
        )
        assert resp.status_code == 404


# ── Admin watch statistics ────────────────────────────────────────


class TestAdminWatchStats:
    """GET /admin/watch-stats — all users' watch events."""

    def _auth(self, token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}"}

    def test_requires_admin(
        self, client: TestClient, db_session: Session
    ) -> None:
        token = _create_admin_token(client, db_session, "ws_admin")
        resp = client.get("/admin/watch-stats", headers=self._auth(token))
        assert resp.status_code == 200

    def test_regular_user_gets_403(
        self, client: TestClient
    ) -> None:
        token = _create_user(client, "ws_user", "pass")
        resp = client.get(
            "/admin/watch-stats",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 403

    def test_without_token_gets_401(self, client: TestClient) -> None:
        resp = client.get("/admin/watch-stats")
        assert resp.status_code == 401

    def test_clear_user_stats(
        self, client: TestClient, db_session: Session
    ) -> None:
        """DELETE /admin/watch-stats/{user_id} clears a user's events."""
        token = _create_admin_token(client, db_session, "ws_clear_admin")

        # Register a user and create a watch event
        user_token = _create_user(client, "ws_clear_user", "pass")
        me = client.get("/auth/me", headers={"Authorization": f"Bearer {user_token}"})
        user_id = me.json()["id"]

        # Need a film with media to watch
        f = Film(title="Clear Test", year=2020)
        db_session.add(f)
        db_session.flush()
        ed = MovieEdition(film_id=f.id)
        db_session.add(ed)
        db_session.flush()
        m = MediaFile(edition_id=ed.id, file_path="/tmp/clear_test.mkv")
        db_session.add(m)
        db_session.commit()

        client.post(f"/media/{m.id}/watch/start", headers={"Authorization": f"Bearer {user_token}"})

        # Verify event exists
        stats = client.get("/admin/watch-stats", headers={"Authorization": f"Bearer {token}"})
        assert stats.json()["total"] >= 1

        # Clear via admin
        resp = client.delete(
            f"/admin/watch-stats/{user_id}",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 204

        # Verify cleared
        stats2 = client.get("/admin/watch-stats", headers={"Authorization": f"Bearer {token}"})
        assert stats2.json()["total"] == 0

    def test_clear_user_stats_nonexistent(
        self, client: TestClient, db_session: Session
    ) -> None:
        token = _create_admin_token(client, db_session, "ws_clear_nf")
        resp = client.delete(
            "/admin/watch-stats/99999",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 404

    def test_clear_user_stats_regular_user_gets_403(
        self, client: TestClient
    ) -> None:
        token = _create_user(client, "ws_clear_reg", "pass")
        resp = client.delete(
            "/admin/watch-stats/1",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 403

    def test_clear_user_stats_requires_auth(
        self, client: TestClient
    ) -> None:
        resp = client.delete("/admin/watch-stats/1")
        assert resp.status_code == 401

    def test_summary(
        self, client: TestClient, db_session: Session
    ) -> None:
        """GET /admin/watch-stats/summary returns per-user counts."""
        token = _create_admin_token(client, db_session, "ws_summary")

        resp = client.get(
            "/admin/watch-stats/summary",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert "items" in body
        assert "total" in body
        # admin has no watch events, but should appear with 0
        users = [i["username"] for i in body["items"]]
        assert "ws_summary" in users

    def test_download_suggestions_no_key(
        self, client: TestClient, db_session: Session
    ) -> None:
        """Without OMDB_API_KEY, returns empty."""
        token = _create_admin_token(client, db_session, "dl_nokey")
        resp = client.get(
            "/admin/recommendations/download",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 200
        assert resp.json() == {"items": [], "total": 0}

    def test_download_suggestions_requires_auth(
        self, client: TestClient
    ) -> None:
        resp = client.get("/admin/recommendations/download")
        assert resp.status_code == 401

    def test_download_suggestions_regular_user_gets_403(
        self, client: TestClient
    ) -> None:
        token = _create_user(client, "dl_user", "pass")
        resp = client.get(
            "/admin/recommendations/download",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 403


# ── Conflict resolution ─────────────────────────────────────────


class TestAdminConflicts:
    """Conflict detection and resolution endpoints."""

    def _auth(self, token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}"}

    def test_list_conflicts_empty(
        self, client: TestClient, db_session: Session
    ) -> None:
        token = _create_admin_token(client, db_session, "cf_empty")
        resp = client.get("/admin/conflicts", headers=self._auth(token))
        assert resp.status_code == 200
        assert resp.json() == {"items": [], "total": 0}

    def test_list_conflicts_requires_auth(
        self, client: TestClient
    ) -> None:
        resp = client.get("/admin/conflicts")
        assert resp.status_code == 401

    def test_resolve_conflict(
        self, client: TestClient, db_session: Session
    ) -> None:
        token = _create_admin_token(client, db_session, "cf_resolve")
        f = Film(title="Conflict", year=2020, needs_review=True)
        db_session.add(f)
        db_session.commit()

        resp = client.patch(
            f"/admin/conflicts/{f.id}/resolve",
            headers=self._auth(token),
        )
        assert resp.status_code == 204

        db_session.refresh(f)
        assert f.needs_review is False

    def test_resolve_nonexistent(
        self, client: TestClient, db_session: Session
    ) -> None:
        token = _create_admin_token(client, db_session, "cf_nf")
        resp = client.patch(
            "/admin/conflicts/99999/resolve",
            headers=self._auth(token),
        )
        assert resp.status_code == 404

    def test_delete_media(
        self, client: TestClient, db_session: Session
    ) -> None:
        token = _create_admin_token(client, db_session, "cf_del")
        f = Film(title="Del Me", year=2020)
        db_session.add(f)
        db_session.flush()
        ed = MovieEdition(film_id=f.id)
        db_session.add(ed)
        db_session.flush()
        m = MediaFile(edition_id=ed.id, file_path="/tmp/cf_del.mkv")
        db_session.add(m)
        db_session.commit()

        resp = client.delete(
            f"/admin/media/{m.id}",
            headers=self._auth(token),
        )
        assert resp.status_code == 204
        assert db_session.get(MediaFile, m.id) is None

    def test_delete_media_nonexistent(
        self, client: TestClient, db_session: Session
    ) -> None:
        token = _create_admin_token(client, db_session, "cf_delnf")
        resp = client.delete(
            "/admin/media/99999",
            headers=self._auth(token),
        )
        assert resp.status_code == 404

    def test_conflict_list_shows_duplicates(
        self, client: TestClient, db_session: Session
    ) -> None:
        """Film with 2 MediaFiles in same edition appears in conflicts."""
        token = _create_admin_token(client, db_session, "cf_dup")
        f = Film(title="Dup Film", year=2020, needs_review=True)
        db_session.add(f)
        db_session.flush()
        ed = MovieEdition(film_id=f.id)
        db_session.add(ed)
        db_session.flush()
        db_session.add_all([
            MediaFile(edition_id=ed.id, file_path="/tmp/cf_a.mkv"),
            MediaFile(edition_id=ed.id, file_path="/tmp/cf_b.mkv"),
        ])
        db_session.commit()

        resp = client.get("/admin/conflicts", headers=self._auth(token))
        assert resp.status_code == 200
        body = resp.json()
        assert body["total"] >= 1
        titles = [i["title"] for i in body["items"]]
        assert "Dup Film" in titles

    def test_resolve_removes_from_list(
        self, client: TestClient, db_session: Session
    ) -> None:
        """After resolve, film no longer appears in conflicts list."""
        token = _create_admin_token(client, db_session, "cf_rem")
        f = Film(title="Remove Me", year=2020, needs_review=True)
        db_session.add(f)
        db_session.flush()
        ed = MovieEdition(film_id=f.id)
        db_session.add(ed)
        db_session.flush()
        db_session.add(MediaFile(edition_id=ed.id, file_path="/tmp/cf_rem.mkv"))
        db_session.commit()

        client.patch(
            f"/admin/conflicts/{f.id}/resolve",
            headers=self._auth(token),
        )

        resp = client.get("/admin/conflicts", headers=self._auth(token))
        titles = [i["title"] for i in resp.json()["items"]]
        assert "Remove Me" not in titles

    def test_regular_user_cannot_resolve(
        self, client: TestClient
    ) -> None:
        token = _create_user(client, "cf_nor", "pass")
        resp = client.patch(
            "/admin/conflicts/1/resolve",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 403

    def test_regular_user_cannot_delete_media(
        self, client: TestClient
    ) -> None:
        token = _create_user(client, "cf_nodel", "pass")
        resp = client.delete(
            "/admin/media/1",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 403

    # ── Keep-edition tests ────────────────────────────────────────

    def test_keep_edition_removes_other_editions(
        self, client: TestClient, db_session: Session
    ) -> None:
        """Keep one edition → other edition's MediaFile and edition are removed."""
        from filmoteka.domain.catalog.models import MovieEdition

        token = _create_admin_token(client, db_session, "ke_rm")

        f = Film(title="Keep Ed", year=2020, needs_review=True)
        db_session.add(f)
        db_session.flush()

        ed_keep = MovieEdition(film_id=f.id, quality="1080p")
        ed_remove = MovieEdition(film_id=f.id, quality="720p")
        db_session.add_all([ed_keep, ed_remove])
        db_session.flush()

        db_session.add(MediaFile(edition_id=ed_keep.id, file_path="/tmp/ke_keep.mkv"))
        db_session.add(MediaFile(edition_id=ed_remove.id, file_path="/tmp/ke_rem.mkv"))
        db_session.commit()

        resp = client.post(
            f"/admin/conflicts/{f.id}/keep-edition/{ed_keep.id}",
            headers=self._auth(token),
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["deleted_media"] == 1
        assert body["deleted_editions"] == 1

        remaining = db_session.query(MovieEdition).filter(MovieEdition.film_id == f.id).all()
        assert len(remaining) == 1
        assert remaining[0].id == ed_keep.id

    def test_keep_edition_resolves_conflict(
        self, client: TestClient, db_session: Session
    ) -> None:
        """After keep-edition, needs_review is set to False."""
        from filmoteka.domain.catalog.models import MovieEdition

        token = _create_admin_token(client, db_session, "ke_res")

        f = Film(title="Keep Resolve", year=2020, needs_review=True)
        db_session.add(f)
        db_session.flush()

        ed1 = MovieEdition(film_id=f.id, quality="1080p")
        ed2 = MovieEdition(film_id=f.id, quality="720p")
        db_session.add_all([ed1, ed2])
        db_session.flush()
        db_session.add_all([
            MediaFile(edition_id=ed1.id, file_path="/tmp/ke_res_a.mkv"),
            MediaFile(edition_id=ed2.id, file_path="/tmp/ke_res_b.mkv"),
        ])
        db_session.commit()

        client.post(
            f"/admin/conflicts/{f.id}/keep-edition/{ed1.id}",
            headers=self._auth(token),
        )

        db_session.refresh(f)
        assert f.needs_review is False

    def test_keep_edition_not_found(
        self, client: TestClient, db_session: Session
    ) -> None:
        """Non-existent film returns 404."""
        token = _create_admin_token(client, db_session, "ke_404")
        resp = client.post(
            "/admin/conflicts/99999/keep-edition/1",
            headers=self._auth(token),
        )
        assert resp.status_code == 404


# ── Offline mode ────────────────────────────────────────────────


class TestOfflineMode:
    """Graceful degradation when external services are unavailable."""

    def _auth(self, token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}"}

    def test_health_response_structure(
        self, client: TestClient
    ) -> None:
        """Health endpoint returns proper component structure."""
        resp = client.get("/health")
        assert resp.status_code == 200
        body = resp.json()
        assert body["version"] == "2.0.0"
        assert body["database"]["status"] in ("ok", "degraded")
        assert body["external"]["status"] in ("ok", "degraded", "unavailable")

    def test_poster_ops_graceful_without_key(
        self, client: TestClient, db_session: Session
    ) -> None:
        """Poster operations return error, not 500, when key is unset."""
        token = _create_admin_token(client, db_session, "off_poster")
        with patch.object(settings, "omdb_api_key", None):
            resp = client.post(
                "/admin/posters/fill-missing",
                headers={"Authorization": f"Bearer {token}"},
            )
        assert resp.status_code == 202
        assert resp.json()["status"] == "error"
        assert "OMDB_API_KEY" in str(resp.json().get("error", ""))


# ── Backup ────────────────────────────────────────────────────────


class TestBackup:
    """POST /admin/backup — database backup."""

    def test_backup_requires_auth(self, client: TestClient) -> None:
        resp = client.post("/admin/backup")
        assert resp.status_code == 401

    def test_backup_regular_user_gets_403(
        self, client: TestClient
    ) -> None:
        token = _create_user(client, "bkp_user", "pass")
        resp = client.post(
            "/admin/backup",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 403

    def test_backup_starts_job(
        self, client: TestClient, db_session: Session
    ) -> None:
        """POST /admin/backup returns 202 with job_id."""
        token = _create_admin_token(client, db_session, "bkp_start")
        resp = client.post(
            "/admin/backup",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 202
        body = resp.json()
        assert body["status"] == "pending"
        assert "job_id" in body


class TestRestore:
    """GET /admin/backups and POST /admin/restore/{filename}."""

    def _auth(self, token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}"}

    def test_list_backups_requires_auth(self, client: TestClient) -> None:
        resp = client.get("/admin/backups")
        assert resp.status_code == 401

    def test_list_backups_empty(
        self, client: TestClient, db_session: Session
    ) -> None:
        token = _create_admin_token(client, db_session, "bkp_list")
        resp = client.get("/admin/backups", headers=self._auth(token))
        assert resp.status_code == 200
        assert resp.json() == {"items": [], "total": 0}

    def test_restore_nonexistent(
        self, client: TestClient, db_session: Session
    ) -> None:
        token = _create_admin_token(client, db_session, "bkp_restnf")
        resp = client.post(
            "/admin/restore/nonexistent.sql",
            headers=self._auth(token),
        )
        assert resp.status_code == 404

    def test_restore_requires_auth(self, client: TestClient) -> None:
        resp = client.post("/admin/restore/any.sql")
        assert resp.status_code == 401

    def test_restore_regular_user_gets_403(
        self, client: TestClient
    ) -> None:
        token = _create_user(client, "bkp_restreg", "pass")
        resp = client.post(
            "/admin/restore/any.sql",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 403


class TestBackupMock:
    """Mock-based tests for backup internals."""

    def test_run_backup_parses_url_and_runs_pg_dump(
        self, tmp_path: Path
    ) -> None:
        """_run_backup correctly constructs pg_dump command."""
        from unittest.mock import patch

        from filmoteka.api.admin import _run_backup

        def _mock_pg_dump(*args, **kwargs):
            # pg_dump writes the file itself; simulate by creating it
            backup_dir = tmp_path
            import datetime
            filename = f"filmoteka_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}.sql"
            Path(backup_dir, filename).write_text("-- backup data")
            return type("Result", (), {"returncode": 0, "stderr": ""})()

        # Patch settings and subprocess
        with (
            patch("filmoteka.api.admin.settings.database_url",
                  "postgresql://user:pass@db:5432/filmoteka"),
            patch("filmoteka.api.admin.settings.backup_dir", str(tmp_path)),
            patch("subprocess.run", side_effect=_mock_pg_dump),
        ):
            result = _run_backup()

        assert result is not None
        assert "file" in result
        assert "size_bytes" in result
        assert result["file"].endswith(".sql")
