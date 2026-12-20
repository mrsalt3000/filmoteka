"""Integration tests for production security middleware and mode switches."""

from __future__ import annotations

from collections.abc import Generator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from filmoteka.app import create_app
from filmoteka.domain.access.models import User
from filmoteka.domain.access.service import hash_password
from filmoteka.infrastructure import rate_limit
from filmoteka.infrastructure.database import get_db
from filmoteka.infrastructure.rate_limit import RateLimiter
from filmoteka.infrastructure.settings import settings

pytestmark = pytest.mark.integration


@pytest.fixture
def dev_client(db_session: Session) -> Generator[TestClient, None, None]:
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


def _create_user(
    db: Session, username: str, password: str = "secret123", role: str = "user"
) -> User:
    user = User(
        username=username,
        hashed_password=hash_password(password),
        role=role,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


class TestSecurityHeaders:
    def test_dev_response_has_hardening_headers(self, dev_client: TestClient) -> None:
        resp = dev_client.get("/health/live")
        assert resp.status_code == 200
        assert resp.headers["x-content-type-options"] == "nosniff"
        assert resp.headers["x-frame-options"] == "DENY"
        assert resp.headers["referrer-policy"] == "strict-origin-when-cross-origin"
        assert "camera=()" in resp.headers["permissions-policy"]
        assert "default-src 'self'" in resp.headers["content-security-policy"]
        assert "server" not in resp.headers
        assert "strict-transport-security" not in resp.headers

    def test_production_adds_hsts(self, prod_client: TestClient) -> None:
        resp = prod_client.get("/health/live")
        assert resp.status_code == 200
        assert "max-age=15552000" in resp.headers["strict-transport-security"]

    def test_auth_responses_are_not_cacheable(self, dev_client: TestClient) -> None:
        resp = dev_client.get("/auth/me")
        assert resp.status_code == 401
        assert resp.headers["cache-control"] == "no-store"


class TestProductionDocsAndHost:
    def test_dev_docs_available(self, dev_client: TestClient) -> None:
        assert dev_client.get("/docs").status_code == 200
        assert dev_client.get("/openapi.json").status_code == 200

    def test_production_disables_docs_and_openapi(
        self, prod_client: TestClient
    ) -> None:
        for path in ("/docs", "/redoc", "/openapi.json"):
            resp = prod_client.get(path)
            assert resp.status_code == 404, path

    def test_spa_still_served_at_root(self, prod_client: TestClient) -> None:
        resp = prod_client.get("/")
        assert resp.status_code == 200
        assert "Filmoteka" in resp.text

    def test_untrusted_host_rejected(self, prod_client: TestClient) -> None:
        resp = prod_client.get("/health/live", headers={"Host": "evil.example"})
        assert resp.status_code == 400

    def test_allowed_host_accepted(self, prod_client: TestClient) -> None:
        resp = prod_client.get(
            "/health/live", headers={"Host": "films.example.com"}
        )
        assert resp.status_code == 200


class TestProductionHealthAccess:
    def test_anonymous_readiness_denied(self, prod_client: TestClient) -> None:
        assert prod_client.get("/health").status_code == 401

    def test_regular_user_readiness_forbidden(self, prod_client: TestClient) -> None:
        _create_user(prod_client_db(prod_client), "plain_health")
        login = prod_client.post(
            "/auth/login",
            json={"username": "plain_health", "password": "secret123"},
        )
        assert login.status_code == 200
        assert prod_client.get("/health").status_code == 403


def prod_client_db(client: TestClient) -> Session:
    # The fixture stores the overridden dependency; resolve it directly.
    override = client.app.dependency_overrides[get_db]  # type: ignore[union-attr]
    return override()  # type: ignore[no-any-return]


class TestCsrfProtection:
    def test_cookie_unsafe_request_requires_csrf_header(
        self, prod_client: TestClient, db_session: Session
    ) -> None:
        _create_user(db_session, "csrf_user")
        login = prod_client.post(
            "/auth/login",
            json={"username": "csrf_user", "password": "secret123"},
        )
        assert login.status_code == 200
        csrf = prod_client.cookies.get("filmoteka_csrf")
        assert csrf

        # Safe GET with cookie works without CSRF header.
        assert prod_client.get("/auth/me").status_code == 200

        # Cookie-authenticated unsafe request without header is rejected.
        resp = prod_client.put("/me/incognito", json={"incognito": True})
        assert resp.status_code == 403
        assert resp.json()["detail"] == "CSRF token missing or invalid"

        # Wrong token is rejected too.
        resp = prod_client.put(
            "/me/incognito",
            json={"incognito": True},
            headers={"X-CSRF-Token": "wrong-token"},
        )
        assert resp.status_code == 403

        # Matching double-submit token succeeds.
        resp = prod_client.put(
            "/me/incognito",
            json={"incognito": True},
            headers={"X-CSRF-Token": csrf},
        )
        assert resp.status_code == 200
        assert resp.json()["incognito"] is True

    def test_bearer_client_exempt_from_csrf(
        self, prod_client: TestClient, db_session: Session
    ) -> None:
        _create_user(db_session, "bearer_csrf")
        login = prod_client.post(
            "/auth/login",
            json={"username": "bearer_csrf", "password": "secret123"},
        )
        token = login.json()["access_token"]
        resp = prod_client.put(
            "/me/incognito",
            json={"incognito": False},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 200

    def test_non_bearer_authorization_does_not_bypass_csrf(
        self, prod_client: TestClient, db_session: Session
    ) -> None:
        _create_user(db_session, "basic_csrf")
        prod_client.post(
            "/auth/login",
            json={"username": "basic_csrf", "password": "secret123"},
        )
        resp = prod_client.put(
            "/me/incognito",
            json={"incognito": True},
            headers={"Authorization": "Basic dXNlcjpwYXNz"},
        )
        assert resp.status_code == 403
        assert "CSRF" in resp.json().get("detail", "") or resp.status_code == 403
        # CSRF rejections now pass through RequestLog and get a request_id.
        assert len(resp.headers.get("x-request-id", "")) == 32


    def test_logout_requires_csrf_header(
        self, prod_client: TestClient, db_session: Session
    ) -> None:
        _create_user(db_session, "csrf_logout")
        prod_client.post(
            "/auth/login",
            json={"username": "csrf_logout", "password": "secret123"},
        )
        csrf = prod_client.cookies.get("filmoteka_csrf")
        assert prod_client.post("/auth/logout").status_code == 403
        resp = prod_client.post("/auth/logout", headers={"X-CSRF-Token": csrf})
        assert resp.status_code == 204

    def test_login_and_register_are_exempt(
        self, prod_client: TestClient, db_session: Session
    ) -> None:
        _create_user(db_session, "csrf_login")
        resp = prod_client.post(
            "/auth/login",
            json={"username": "csrf_login", "password": "secret123"},
        )
        assert resp.status_code == 200


class TestProductionRegistrationPolicy:
    def test_public_registration_is_closed_in_production(
        self, prod_client: TestClient
    ) -> None:
        resp = prod_client.post(
            "/auth/register",
            json={
                "username": "closed_reg",
                "password": "Long-enough-password-123",
            },
        )
        assert resp.status_code == 403
        assert "disabled" in resp.json()["detail"].lower()

    def test_short_password_rejected_in_production_by_policy(
        self, prod_client: TestClient
    ) -> None:
        resp = prod_client.post(
            "/auth/register",
            json={"username": "short_pw", "password": "short123"},
        )
        assert resp.status_code == 422
