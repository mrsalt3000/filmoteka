"""Integration tests for HTTP 429 rate limits on auth and costly endpoints."""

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
def limited_client(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> Generator[TestClient, None, None]:
    monkeypatch.setattr(settings, "environment", "development")
    monkeypatch.setattr(settings, "rate_limit_enabled", True)
    monkeypatch.setattr(settings, "csrf_protection_enabled", False)
    monkeypatch.setattr(
        rate_limit, "limiter", RateLimiter(redis_enabled=False)
    )
    app = create_app()
    app.dependency_overrides[get_db] = lambda: db_session
    with TestClient(app) as c:
        yield c


def _user(db: Session, username: str, password: str = "secret123", role: str = "user") -> User:
    user = User(
        username=username,
        hashed_password=hash_password(password),
        role=role,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


class TestLoginRateLimit:
    def test_failed_logins_eventually_return_429(
        self,
        limited_client: TestClient,
        db_session: Session,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(settings, "rate_limit_login_per_user", 2)
        monkeypatch.setattr(settings, "rate_limit_login_per_ip", 10)
        monkeypatch.setattr(settings, "rate_limit_window_seconds", 60)
        _user(db_session, "limited_login")

        first = limited_client.post(
            "/auth/login", json={"username": "limited_login", "password": "wrong"}
        )
        second = limited_client.post(
            "/auth/login", json={"username": "limited_login", "password": "wrong"}
        )
        third = limited_client.post(
            "/auth/login", json={"username": "limited_login", "password": "wrong"}
        )
        assert first.status_code == second.status_code == 401
        assert third.status_code == 429
        assert int(third.headers["Retry-After"]) >= 1
        assert "session" not in third.cookies

        # Another account from the same IP is not blocked by the per-user key.
        other = limited_client.post(
            "/auth/login", json={"username": "other_user", "password": "wrong"}
        )
        assert other.status_code == 401

    def test_successful_login_resets_user_counter(
        self,
        limited_client: TestClient,
        db_session: Session,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(settings, "rate_limit_login_per_user", 2)
        monkeypatch.setattr(settings, "rate_limit_login_per_ip", 10)
        _user(db_session, "reset_login")
        assert limited_client.post(
            "/auth/login", json={"username": "reset_login", "password": "wrong"}
        ).status_code == 401
        assert limited_client.post(
            "/auth/login", json={"username": "reset_login", "password": "secret123"}
        ).status_code == 200
        # Counter was reset, so two fresh failures are still allowed.
        assert limited_client.post(
            "/auth/login", json={"username": "reset_login", "password": "wrong"}
        ).status_code == 401


class TestOtherRateLimits:
    def test_registration_per_ip_limit(
        self, limited_client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "rate_limit_register_per_ip", 1)
        monkeypatch.setattr(settings, "rate_limit_register_window_seconds", 3600)
        first = limited_client.post(
            "/auth/register",
            json={"username": "reg_one", "password": "secret123"},
        )
        second = limited_client.post(
            "/auth/register",
            json={"username": "reg_two", "password": "secret123"},
        )
        assert first.status_code == 201
        assert second.status_code == 429

    def test_admin_mutation_limit(
        self,
        limited_client: TestClient,
        db_session: Session,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(settings, "rate_limit_admin_per_user", 1)
        monkeypatch.setattr(settings, "rate_limit_admin_window_seconds", 60)
        _user(db_session, "rate_admin", role="admin")
        token = limited_client.post(
            "/auth/login", json={"username": "rate_admin", "password": "secret123"}
        ).json()["access_token"]
        headers = {"Authorization": f"Bearer {token}"}
        first = limited_client.post(
            "/admin/users",
            json={"username": "created_one", "password": "secret123", "role": "user"},
            headers=headers,
        )
        second = limited_client.post(
            "/admin/users",
            json={"username": "created_two", "password": "secret123", "role": "user"},
            headers=headers,
        )
        assert first.status_code == 201
        assert second.status_code == 429

    def test_mood_recommendation_limit_per_user(
        self,
        limited_client: TestClient,
        db_session: Session,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(settings, "rate_limit_mood_per_user", 1)
        monkeypatch.setattr(settings, "rate_limit_mood_window_seconds", 60)
        monkeypatch.setattr(settings, "deepseek_api_key", None)
        monkeypatch.setattr(settings, "llm_api_url", None)
        _user(db_session, "mood_user")
        token = limited_client.post(
            "/auth/login", json={"username": "mood_user", "password": "secret123"}
        ).json()["access_token"]
        headers = {"Authorization": f"Bearer {token}"}
        first = limited_client.post(
            "/me/recommendations/by-mood", json={"query": "comedy"}, headers=headers
        )
        second = limited_client.post(
            "/me/recommendations/by-mood", json={"query": "comedy"}, headers=headers
        )
        assert first.status_code == 200
        assert second.status_code == 429
