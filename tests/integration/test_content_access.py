"""Integration tests for content authorization, child rules and field hiding."""

from __future__ import annotations

from collections.abc import Generator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from filmoteka.app import create_app
from filmoteka.domain.access.models import User
from filmoteka.domain.access.service import hash_password
from filmoteka.domain.catalog.models import Film, MediaFile, MovieEdition, Series
from filmoteka.domain.watching.models import WatchEvent
from filmoteka.infrastructure import rate_limit
from filmoteka.infrastructure.database import get_db
from filmoteka.infrastructure.rate_limit import RateLimiter
from filmoteka.infrastructure.settings import settings

pytestmark = pytest.mark.integration


@pytest.fixture
def client(db_session: Session) -> Generator[TestClient, None, None]:
    app = create_app()
    app.dependency_overrides[get_db] = lambda: db_session
    with TestClient(app) as c:
        yield c


@pytest.fixture
def prod_client(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> Generator[TestClient, None, None]:
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "allowed_hosts", "testserver,films.example.com")
    monkeypatch.setattr(settings, "bootstrap_admin_username", "test_bootstrap_admin")
    monkeypatch.setattr(
        settings,
        "bootstrap_admin_password",
        "Very-strong-bootstrap-pass-123",
    )
    monkeypatch.setattr(rate_limit, "limiter", RateLimiter(redis_enabled=False))
    app = create_app()
    app.dependency_overrides[get_db] = lambda: db_session
    with TestClient(app, base_url="https://testserver") as c:
        yield c


def _user(
    db: Session,
    username: str,
    password: str = "secret123",
    role: str = "user",
    age_group: str | None = None,
) -> User:
    user = User(
        username=username,
        hashed_password=hash_password(password),
        role=role,
        age_group=age_group,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def _login(client: TestClient, username: str, password: str = "secret123") -> dict[str, str]:
    resp = client.post(
        "/auth/login", json={"username": username, "password": password}
    )
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def _film(
    db: Session,
    title: str,
    *,
    age_rating: str | None = "0+",
    needs_review: bool = False,
    series_id: int | None = None,
    season_number: int | None = None,
    episode_number: int | None = None,
    media_path: str | None = None,
) -> tuple[Film, MediaFile | None]:
    film = Film(
        title=title,
        age_rating=age_rating,
        needs_review=needs_review,
        series_id=series_id,
        season_number=season_number,
        episode_number=episode_number,
    )
    db.add(film)
    db.flush()
    media = None
    if media_path is not None:
        edition = MovieEdition(film_id=film.id)
        db.add(edition)
        db.flush()
        media = MediaFile(edition_id=edition.id, file_path=media_path)
        db.add(media)
    db.commit()
    db.refresh(film)
    if media is not None:
        db.refresh(media)
    return film, media


class TestProductionContentAuth:
    def test_anonymous_content_requests_return_401(
        self, prod_client: TestClient, db_session: Session
    ) -> None:
        film, media = _film(
            db_session, "Prod Film", media_path="/tmp/does-not-matter.mp4"
        )
        series = Series(title="Prod Series")
        db_session.add(series)
        db_session.commit()
        db_session.refresh(series)
        assert media is not None
        for path in (
            "/films",
            f"/films/{film.id}",
            "/series",
            f"/series/{series.id}",
            f"/series/{series.id}/episodes",
            f"/series/{series.id}/continue",
            f"/media/{media.id}/stream",
            f"/media/{media.id}/adjacent",
            f"/posters/film/{film.id}",
            f"/posters/series/{series.id}",
        ):
            resp = prod_client.get(path)
            assert resp.status_code == 401, (path, resp.status_code)

    def test_authenticated_regular_user_sees_content(
        self, prod_client: TestClient, db_session: Session
    ) -> None:
        film, _ = _film(db_session, "Allowed Production Film")
        _user(db_session, "prod_viewer")
        headers = _login(prod_client, "prod_viewer")
        assert prod_client.get("/films", headers=headers).status_code == 200
        assert (
            prod_client.get(f"/films/{film.id}", headers=headers).status_code == 200
        )

    def test_regular_user_does_not_see_server_paths_or_review_flag(
        self, prod_client: TestClient, db_session: Session
    ) -> None:
        film, _ = _film(
            db_session,
            "Private Paths",
            needs_review=True,
            media_path="/media/library/private/secret-file.mkv",
        )
        _user(db_session, "regular_paths")
        _user(db_session, "admin_paths", role="admin")
        regular_headers = _login(prod_client, "regular_paths")
        admin_headers = _login(prod_client, "admin_paths")

        regular = prod_client.get(f"/films/{film.id}", headers=regular_headers)
        assert regular.status_code == 200
        regular_body = regular.json()
        assert regular_body["needs_review"] is False
        mf = regular_body["editions"][0]["media_files"][0]
        assert mf["file_path"] == "secret-file.mkv"

        admin = prod_client.get(f"/films/{film.id}", headers=admin_headers)
        assert admin.status_code == 200
        admin_body = admin.json()
        assert admin_body["needs_review"] is True
        assert (
            admin_body["editions"][0]["media_files"][0]["file_path"]
            == "/media/library/private/secret-file.mkv"
        )


class TestChildContentRestrictions:
    def test_child_cannot_open_or_stream_adult_content(
        self, client: TestClient, db_session: Session, tmp_path: Path
    ) -> None:
        allowed_file = tmp_path / "allowed.mp4"
        allowed_file.write_bytes(b"allowed-video")
        adult_file = tmp_path / "adult.mp4"
        adult_file.write_bytes(b"adult-video")

        _user(db_session, "child_one", role="child", age_group="7_12")
        headers = _login(client, "child_one")

        allowed, allowed_media = _film(
            db_session, "Kids Film", age_rating="6+", media_path=str(allowed_file)
        )
        adult, adult_media = _film(
            db_session, "Adult Film", age_rating="18+", media_path=str(adult_file)
        )
        assert allowed_media is not None and adult_media is not None

        listing = client.get("/films", headers=headers)
        assert listing.status_code == 200
        assert [item["id"] for item in listing.json()["items"]] == [allowed.id]

        assert client.get(f"/films/{adult.id}", headers=headers).status_code == 404
        assert client.get(f"/films/{allowed.id}", headers=headers).status_code == 200

        assert (
            client.get(
                f"/media/{adult_media.id}/stream", headers=headers
            ).status_code
            == 404
        )
        assert (
            client.get(
                f"/media/{allowed_media.id}/stream", headers=headers
            ).status_code
            == 200
        )
        assert (
            client.post(
                f"/media/{adult_media.id}/watch/start", headers=headers
            ).status_code
            == 404
        )
        assert (
            client.post(
                f"/media/{allowed_media.id}/watch/start", headers=headers
            ).status_code
            == 200
        )

    def test_child_series_filters_and_direct_access(
        self, client: TestClient, db_session: Session, tmp_path: Path
    ) -> None:
        _user(db_session, "child_series", role="child", age_group="7_12")
        headers = _login(client, "child_series")
        mixed = Series(title="Mixed Series")
        adult_only = Series(title="Adult Series")
        db_session.add_all([mixed, adult_only])
        db_session.commit()
        db_session.refresh(mixed)
        db_session.refresh(adult_only)

        ok_file = tmp_path / "ep1.mp4"
        ok_file.write_bytes(b"ep1")
        bad_file = tmp_path / "ep2.mp4"
        bad_file.write_bytes(b"ep2")
        ep1, ep1_media = _film(
            db_session,
            "Episode 1",
            age_rating="6+",
            series_id=mixed.id,
            season_number=1,
            episode_number=1,
            media_path=str(ok_file),
        )
        ep2, ep2_media = _film(
            db_session,
            "Episode 2",
            age_rating="18+",
            series_id=mixed.id,
            season_number=1,
            episode_number=2,
            media_path=str(bad_file),
        )
        _film(
            db_session,
            "Adult Episode",
            age_rating="18+",
            series_id=adult_only.id,
            season_number=1,
            episode_number=1,
        )
        assert ep1_media is not None and ep2_media is not None

        listing = client.get("/series", headers=headers).json()
        assert [item["id"] for item in listing["items"]] == [mixed.id]
        assert listing["total"] == 1

        detail = client.get(f"/series/{mixed.id}", headers=headers)
        assert detail.status_code == 200
        body = detail.json()
        assert body["episode_count"] == 1
        episode_ids = [
            ep["id"] for season in body["seasons"] for ep in season["episodes"]
        ]
        assert episode_ids == [ep1.id]

        episodes = client.get(
            f"/series/{mixed.id}/episodes", headers=headers
        ).json()
        assert episodes["total"] == 1
        assert [item["id"] for item in episodes["items"]] == [ep1.id]

        assert (
            client.get(f"/series/{adult_only.id}", headers=headers).status_code
            == 404
        )
        assert (
            client.get(
                f"/media/{ep2_media.id}/adjacent", headers=headers
            ).status_code
            == 404
        )
        adjacent = client.get(
            f"/media/{ep1_media.id}/adjacent", headers=headers
        ).json()
        assert adjacent["next_media_id"] is None

    def test_child_watch_history_ignores_adult_content(
        self, client: TestClient, db_session: Session, tmp_path: Path
    ) -> None:
        child = _user(
            db_session, "child_watch", role="child", age_group="7_12"
        )
        headers = _login(client, "child_watch")
        ok_file = tmp_path / "ok.mp4"
        ok_file.write_bytes(b"ok")
        bad_file = tmp_path / "bad.mp4"
        bad_file.write_bytes(b"bad")
        allowed, allowed_media = _film(
            db_session, "Allowed", age_rating="6+", media_path=str(ok_file)
        )
        adult, adult_media = _film(
            db_session, "Restricted", age_rating="18+", media_path=str(bad_file)
        )
        assert allowed_media is not None and adult_media is not None

        adult_event = WatchEvent(
            media_file_id=adult_media.id,
            user_id=child.id,
            last_position=42.0,
            finished=False,
        )
        allowed_event = WatchEvent(
            media_file_id=allowed_media.id,
            user_id=child.id,
            last_position=10.0,
            finished=False,
        )
        db_session.add_all([adult_event, allowed_event])
        db_session.commit()
        db_session.refresh(adult_event)
        db_session.refresh(allowed_event)

        # Direct state / progress updates for restricted media are hidden.
        assert (
            client.get(
                f"/media/{adult_media.id}/watch/state", headers=headers
            ).status_code
            == 404
        )
        assert (
            client.patch(
                f"/media/{adult_media.id}/watch/{adult_event.id}/progress",
                json={"position": 50.0},
                headers=headers,
            ).status_code
            == 404
        )
        # Mismatched media id for a valid event is also rejected.
        assert (
            client.patch(
                f"/media/{allowed_media.id + 99999}/watch/{allowed_event.id}/progress",
                json={"position": 20.0},
                headers=headers,
            ).status_code
            == 404
        )

        states = client.post(
            "/media/watch/states-by-film",
            json={"film_ids": [allowed.id, adult.id]},
            headers=headers,
        )
        assert states.status_code == 200
        assert str(allowed.id) in states.json()["states"]
        assert str(adult.id) not in states.json()["states"]

        cont = client.get("/media/watch/continue", headers=headers)
        assert cont.status_code == 200
        film_ids = [item["film_id"] for item in cont.json()["items"]]
        assert allowed.id in film_ids
        assert adult.id not in film_ids

    def test_child_cannot_fetch_restricted_posters(
        self, client: TestClient, db_session: Session
    ) -> None:
        _user(db_session, "child_poster", role="child", age_group="7_12")
        headers = _login(client, "child_poster")
        allowed, _ = _film(db_session, "Poster OK", age_rating="6+")
        adult, _ = _film(db_session, "Poster Adult", age_rating="18+")
        root = Path(settings.posters_dir)
        root.mkdir(parents=True, exist_ok=True)
        (root / f"film_{allowed.id}.jpg").write_bytes(b"ok")
        (root / f"film_{adult.id}.jpg").write_bytes(b"adult")
        assert (
            client.get(f"/posters/film/{allowed.id}", headers=headers).status_code
            == 200
        )
        assert (
            client.get(f"/posters/film/{adult.id}", headers=headers).status_code
            == 404
        )

    def test_other_user_watch_event_forbidden(
        self, client: TestClient, db_session: Session, tmp_path: Path
    ) -> None:
        owner = _user(db_session, "watch_owner")
        _user(db_session, "watch_intruder")
        headers = _login(client, "watch_intruder")
        file = tmp_path / "f.mp4"
        file.write_bytes(b"x")
        _, media = _film(db_session, "Owned", media_path=str(file))
        assert media is not None
        event = WatchEvent(
            media_file_id=media.id, user_id=owner.id, last_position=5.0
        )
        db_session.add(event)
        db_session.commit()
        db_session.refresh(event)
        resp = client.patch(
            f"/media/{media.id}/watch/{event.id}/progress",
            json={"position": 99.0},
            headers=headers,
        )
        assert resp.status_code == 403


class TestChildFailClosedAndAdminEdits:
    def test_child_without_age_group_sees_nothing(
        self, client: TestClient, db_session: Session, tmp_path: Path
    ) -> None:
        _user(db_session, "child_no_group", role="child", age_group=None)
        headers = _login(client, "child_no_group")
        allowed_file = tmp_path / "x.mp4"
        allowed_file.write_bytes(b"x")
        film, media = _film(
            db_session, "Unrated Film", age_rating=None, media_path=str(allowed_file)
        )
        assert media is not None
        listing = client.get("/films", headers=headers)
        assert listing.status_code == 200
        assert listing.json()["items"] == []
        assert client.get(f"/films/{film.id}", headers=headers).status_code == 404
        assert (
            client.get(
                f"/media/{media.id}/stream", headers=headers
            ).status_code
            == 404
        )

    def test_admin_deactivation_preserves_age_group(
        self, client: TestClient, db_session: Session
    ) -> None:
        admin = _user(db_session, "age_admin", role="admin")
        headers = _login(client, "age_admin")
        create = client.post(
            "/admin/users",
            headers=headers,
            json={
                "username": "age_child",
                "password": "secret123",
                "role": "child",
                "age_group": "7_12",
            },
        )
        assert create.status_code == 201
        child_id = create.json()["id"]

        update = client.put(
            f"/admin/users/{child_id}",
            headers=headers,
            json={"is_active": False},
        )
        assert update.status_code == 200
        body = update.json()
        assert body["is_active"] is False
        assert body["age_group"] == "7_12"

        clear_group = client.put(
            f"/admin/users/{child_id}",
            headers=headers,
            json={"age_group": None},
        )
        assert clear_group.status_code == 422

        create_no_group = client.post(
            "/admin/users",
            headers=headers,
            json={
                "username": "age_child2",
                "password": "secret123",
                "role": "child",
            },
        )
        assert create_no_group.status_code == 422
        assert admin.id > 0

    def test_production_disables_admin_backup_restore_and_transcode(
        self, prod_client: TestClient, db_session: Session
    ) -> None:
        _user(db_session, "prod_ops_admin", role="admin")
        headers = _login(prod_client, "prod_ops_admin")
        assert (
            prod_client.post("/admin/backup", headers=headers).status_code == 403
        )
        assert (
            prod_client.post(
                "/admin/restore/anything.sql", headers=headers
            ).status_code
            == 403
        )
        assert (
            prod_client.post(
                "/admin/media/transcode-audio", headers=headers
            ).status_code
            == 403
        )


class TestChildRecommendationsAndHistory:
    def test_watch_history_hides_restricted_films(
        self, client: TestClient, db_session: Session, tmp_path: Path
    ) -> None:
        child = _user(db_session, "hist_child", role="child", age_group="7_12")
        headers = _login(client, "hist_child")
        bad_file = tmp_path / "bad.mp4"
        bad_file.write_bytes(b"x")
        adult, adult_media = _film(
            db_session, "History Adult", age_rating="18+", media_path=str(bad_file)
        )
        assert adult_media is not None
        db_session.add(
            WatchEvent(
                media_file_id=adult_media.id,
                user_id=child.id,
                last_position=12.0,
            )
        )
        db_session.commit()
        resp = client.get("/me/watch/history", headers=headers)
        assert resp.status_code == 200
        titles = [item["film_title"] for item in resp.json()["items"]]
        assert "History Adult" not in titles

    def test_llm_mood_prompt_and_results_exclude_adult_films(
        self,
        client: TestClient,
        db_session: Session,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import json as _json
        import urllib.request

        monkeypatch.setattr(settings, "deepseek_api_key", "test-key")
        monkeypatch.setattr(settings, "llm_api_url", None)
        monkeypatch.setattr(settings, "rate_limit_enabled", False)
        _user(db_session, "mood_child", role="child", age_group="7_12")
        headers = _login(client, "mood_child")
        _film(db_session, "Kid Safe", age_rating="6+")
        _film(db_session, "Adult Secret", age_rating="18+")

        captured: dict[str, str] = {}

        class _FakeResponse:
            status = 200

            def read(self) -> bytes:
                return _json.dumps(
                    {
                        "choices": [
                            {
                                "message": {
                                    "content": "Kid Safe\nAdult Secret"
                                }
                            }
                        ]
                    }
                ).encode()

        def _fake_urlopen(req: object, timeout: float) -> _FakeResponse:
            data = getattr(req, "data", b"") or b""
            captured["body"] = data.decode("utf-8", errors="replace")
            return _FakeResponse()

        monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)
        resp = client.post(
            "/me/recommendations/by-mood",
            json={"query": "test mood"},
            headers=headers,
        )
        assert resp.status_code == 200
        titles = [item["title"] for item in resp.json()["items"]]
        assert "Kid Safe" in titles
        assert "Adult Secret" not in titles
        assert "Adult Secret" not in captured["body"]
