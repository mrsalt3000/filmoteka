"""Integration tests for authentication endpoints."""

from __future__ import annotations

from collections.abc import Generator
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from filmoteka.app import create_app
from filmoteka.domain.access.models import User, UserSession
from filmoteka.domain.access.sessions import hash_session_token, utcnow
from filmoteka.infrastructure.database import get_db

pytestmark = pytest.mark.integration


@pytest.fixture
def client(db_session: Session) -> Generator[TestClient, None, None]:
    """TestClient with DB dependency overridden to the integration test DB."""
    app = create_app()
    app.dependency_overrides[get_db] = lambda: db_session
    with TestClient(app) as c:
        yield c


class TestRegister:
    """POST /auth/register"""

    def test_register_success(self, client: TestClient) -> None:
        resp = client.post(
            "/auth/register",
            json={"username": "alice", "password": "secret123"},
        )
        assert resp.status_code == 201
        body = resp.json()
        assert "access_token" in body
        assert body["token_type"] == "bearer"

    def test_register_duplicate_username(self, client: TestClient) -> None:
        client.post(
            "/auth/register",
            json={"username": "bob", "password": "secret123"},
        )
        resp = client.post(
            "/auth/register",
            json={"username": "bob", "password": "other456"},
        )
        assert resp.status_code == 409
        assert "already taken" in resp.json()["detail"]

    def test_register_username_too_short(self, client: TestClient) -> None:
        resp = client.post(
            "/auth/register",
            json={"username": "a", "password": "secret123"},
        )
        assert resp.status_code == 422

    def test_register_password_too_short(self, client: TestClient) -> None:
        resp = client.post(
            "/auth/register",
            json={"username": "testuser", "password": "ab"},
        )
        assert resp.status_code == 422


class TestLogin:
    """POST /auth/login"""

    def test_login_success(self, client: TestClient) -> None:
        client.post(
            "/auth/register",
            json={"username": "carol", "password": "mypassword"},
        )
        resp = client.post(
            "/auth/login",
            json={"username": "carol", "password": "mypassword"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert "access_token" in body

    def test_login_wrong_password(self, client: TestClient) -> None:
        client.post(
            "/auth/register",
            json={"username": "dave", "password": "correctpw"},
        )
        resp = client.post(
            "/auth/login",
            json={"username": "dave", "password": "wrongpw"},
        )
        assert resp.status_code == 401

    def test_login_nonexistent_user(self, client: TestClient) -> None:
        resp = client.post(
            "/auth/login",
            json={"username": "nobody", "password": "irrelevant"},
        )
        assert resp.status_code == 401


class TestMe:
    """GET /auth/me"""

    def test_me_with_valid_token(self, client: TestClient) -> None:
        resp = client.post(
            "/auth/register",
            json={"username": "eve", "password": "p4ssword"},
        )
        token = resp.json()["access_token"]

        resp = client.get(
            "/auth/me",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["username"] == "eve"
        assert body["is_active"] is True
        assert "id" in body

    def test_me_without_token(self, client: TestClient) -> None:
        resp = client.get("/auth/me")
        assert resp.status_code == 401

    def test_me_with_invalid_token(self, client: TestClient) -> None:
        resp = client.get(
            "/auth/me",
            headers={"Authorization": "Bearer invalidtoken"},
        )
        assert resp.status_code == 401


def _cookie_headers(resp: object) -> list[str]:  # type: ignore[type-arg]
    headers = resp.headers  # type: ignore[attr-defined]
    if hasattr(headers, "get_list"):
        return list(headers.get_list("set-cookie"))
    return [headers.get("set-cookie", "")]


class TestServerSessions:
    """Cookie sessions, persistent login and server-side revocation."""

    def test_register_and_login_set_http_only_session_cookie(
        self, client: TestClient
    ) -> None:
        resp = client.post(
            "/auth/register",
            json={"username": "cookie_user", "password": "secret123"},
        )
        assert resp.status_code == 201
        headers = _cookie_headers(resp)
        session_hdr = next(h for h in headers if h.startswith("filmoteka_session="))
        csrf_hdr = next(h for h in headers if h.startswith("filmoteka_csrf="))
        assert "HttpOnly" in session_hdr
        assert "SameSite=lax" in session_hdr
        assert "Max-Age" in session_hdr
        assert "HttpOnly" not in csrf_hdr
        assert "SameSite=lax" in csrf_hdr

    def test_cookie_session_works_without_authorization_header(
        self, client: TestClient
    ) -> None:
        client.post(
            "/auth/register",
            json={"username": "cookie_me", "password": "secret123"},
        )
        resp = client.get("/auth/me")
        assert resp.status_code == 200
        assert resp.json()["username"] == "cookie_me"

    def test_session_cookie_survives_new_browser_context(
        self, client: TestClient
    ) -> None:
        """A persisted cookie is enough after clearing the browser cookie jar."""
        client.post(
            "/auth/register",
            json={"username": "persistent", "password": "secret123"},
        )
        token = client.cookies.get("filmoteka_session")
        assert token
        client.cookies.clear()
        resp = client.get(
            "/auth/me", headers={"Cookie": f"filmoteka_session={token}"}
        )
        assert resp.status_code == 200
        assert resp.json()["username"] == "persistent"

    def test_remember_false_has_no_max_age(self, client: TestClient) -> None:
        client.post(
            "/auth/register",
            json={"username": "noremember", "password": "secret123"},
        )
        resp = client.post(
            "/auth/login",
            json={"username": "noremember", "password": "secret123", "remember": False},
        )
        assert resp.status_code == 200
        session_hdr = next(
            h for h in _cookie_headers(resp) if h.startswith("filmoteka_session=")
        )
        assert "Max-Age" not in session_hdr

    def test_logout_revokes_current_session(self, client: TestClient) -> None:
        register = client.post(
            "/auth/register",
            json={"username": "logout_user", "password": "secret123"},
        )
        token = register.json()["access_token"]
        assert client.get("/auth/me").status_code == 200
        resp = client.post("/auth/logout")
        assert resp.status_code == 204
        assert client.get("/auth/me").status_code == 401
        # The same revoked token is rejected even when sent as Bearer.
        assert (
            client.get(
                "/auth/me", headers={"Authorization": f"Bearer {token}"}
            ).status_code
            == 401
        )

    def test_two_sessions_are_independent_and_revocable(
        self, client: TestClient
    ) -> None:
        first = client.post(
            "/auth/register",
            json={"username": "multi_session", "password": "secret123"},
        ).json()["access_token"]
        second = client.post(
            "/auth/login",
            json={"username": "multi_session", "password": "secret123"},
        ).json()["access_token"]
        assert first != second

        resp = client.get(
            "/auth/sessions", headers={"Authorization": f"Bearer {first}"}
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["total"] == 2
        assert sum(1 for item in body["items"] if item["current"]) == 1
        assert all("access_token" not in item for item in body["items"])
        assert all("token" not in item for item in body["items"])

        # Revoke the second session from the first one.
        target = next(item for item in body["items"] if not item["current"])
        resp = client.delete(
            f"/auth/sessions/{target['id']}",
            headers={"Authorization": f"Bearer {first}"},
        )
        assert resp.status_code == 204
        assert (
            client.get(
                "/auth/me", headers={"Authorization": f"Bearer {second}"}
            ).status_code
            == 401
        )
        assert (
            client.get(
                "/auth/me", headers={"Authorization": f"Bearer {first}"}
            ).status_code
            == 200
        )

    def test_logout_all_revokes_every_session(self, client: TestClient) -> None:
        first = client.post(
            "/auth/register",
            json={"username": "logout_all", "password": "secret123"},
        ).json()["access_token"]
        second = client.post(
            "/auth/login",
            json={"username": "logout_all", "password": "secret123"},
        ).json()["access_token"]
        resp = client.post(
            "/auth/logout-all", headers={"Authorization": f"Bearer {first}"}
        )
        assert resp.status_code == 204
        for token in (first, second):
            assert (
                client.get(
                    "/auth/me", headers={"Authorization": f"Bearer {token}"}
                ).status_code
                == 401
            )

    def test_expired_session_rejected(
        self, client: TestClient, db_session: Session
    ) -> None:
        token = client.post(
            "/auth/register",
            json={"username": "expired_user", "password": "secret123"},
        ).json()["access_token"]
        row = (
            db_session.query(UserSession)
            .filter(UserSession.token_hash == hash_session_token(token))
            .one()
        )
        row.expires_at = utcnow() - timedelta(minutes=1)
        db_session.commit()
        resp = client.get(
            "/auth/me", headers={"Authorization": f"Bearer {token}"}
        )
        assert resp.status_code == 401

    def test_idle_expired_session_rejected(
        self, client: TestClient, db_session: Session
    ) -> None:
        token = client.post(
            "/auth/register",
            json={"username": "idle_user", "password": "secret123"},
        ).json()["access_token"]
        row = (
            db_session.query(UserSession)
            .filter(UserSession.token_hash == hash_session_token(token))
            .one()
        )
        row.last_seen_at = utcnow() - timedelta(days=8)
        db_session.commit()
        resp = client.get(
            "/auth/me", headers={"Authorization": f"Bearer {token}"}
        )
        assert resp.status_code == 401

    def test_inactive_user_session_rejected(
        self, client: TestClient, db_session: Session
    ) -> None:
        token = client.post(
            "/auth/register",
            json={"username": "inactive_user", "password": "secret123"},
        ).json()["access_token"]
        user = db_session.query(User).filter(User.username == "inactive_user").one()
        user.is_active = False
        db_session.commit()
        resp = client.get(
            "/auth/me", headers={"Authorization": f"Bearer {token}"}
        )
        assert resp.status_code == 401

    def test_inactive_user_cannot_login(self, client: TestClient, db_session: Session) -> None:
        client.post(
            "/auth/register",
            json={"username": "disabled_login", "password": "secret123"},
        )
        user = db_session.query(User).filter(User.username == "disabled_login").one()
        user.is_active = False
        db_session.commit()
        resp = client.post(
            "/auth/login",
            json={"username": "disabled_login", "password": "secret123"},
        )
        assert resp.status_code == 401

    def test_csrf_endpoint_sets_readable_cookie(self, client: TestClient) -> None:
        resp = client.get("/auth/csrf")
        assert resp.status_code == 200
        token = resp.json()["csrf_token"]
        assert client.cookies.get("filmoteka_csrf") == token
        # Repeated calls reuse the existing cookie value.
        assert client.get("/auth/csrf").json()["csrf_token"] == token

    def test_only_hashes_are_stored(
        self, client: TestClient, db_session: Session
    ) -> None:
        token = client.post(
            "/auth/register",
            json={"username": "hash_only", "password": "secret123"},
        ).json()["access_token"]
        rows = db_session.query(UserSession).all()
        assert rows
        assert all(row.token_hash != token for row in rows)
        assert all(len(row.token_hash) == 64 for row in rows)

    def test_unknown_user_login_runs_dummy_password_check(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from filmoteka.api import auth as auth_module

        calls: list[tuple[str, str]] = []

        def _fake_verify(password: str, hashed: str) -> bool:
            calls.append((password, hashed))
            return False

        monkeypatch.setattr(auth_module, "verify_password", _fake_verify)
        resp = client.post(
            "/auth/login",
            json={"username": "no_such_person", "password": "some-password"},
        )
        assert resp.status_code == 401
        assert calls and calls[0][1] == auth_module._DUMMY_PASSWORD_HASH

    def test_unknown_and_wrong_password_have_same_error(
        self, client: TestClient
    ) -> None:
        client.post(
            "/auth/register",
            json={"username": "enum_user", "password": "secret123"},
        )
        wrong = client.post(
            "/auth/login",
            json={"username": "enum_user", "password": "wrong"},
        )
        unknown = client.post(
            "/auth/login",
            json={"username": "missing_user", "password": "wrong"},
        )
        assert wrong.status_code == unknown.status_code == 401
        assert wrong.json() == unknown.json()
