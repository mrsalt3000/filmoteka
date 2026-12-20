"""Integration tests for production admin bootstrap and active-state handling."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from filmoteka.app import create_app, ensure_bootstrap_admin
from filmoteka.domain.access.models import User
from filmoteka.domain.access.service import hash_password, verify_password
from filmoteka.infrastructure.database import get_db
from filmoteka.infrastructure.settings import settings

pytestmark = pytest.mark.integration


class TestEnsureBootstrapAdmin:
    def test_creates_admin_in_empty_production_db(
        self, db_session: Session, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "environment", "production")
        monkeypatch.setattr(settings, "bootstrap_admin_username", "first_admin")
        monkeypatch.setattr(
            settings, "bootstrap_admin_password", "Very-strong-admin-pass-123"
        )
        db_session.query(User).delete()
        db_session.commit()

        user = ensure_bootstrap_admin(db_session)
        assert user is not None
        assert user.username == "first_admin"
        assert user.role == "admin"
        assert verify_password(
            "Very-strong-admin-pass-123", user.hashed_password
        )

        # Idempotent once any user exists.
        assert ensure_bootstrap_admin(db_session) is None

    def test_missing_credentials_fail_fast(
        self, db_session: Session, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "environment", "production")
        monkeypatch.setattr(settings, "bootstrap_admin_username", None)
        monkeypatch.setattr(settings, "bootstrap_admin_password", None)
        db_session.query(User).delete()
        db_session.commit()
        with pytest.raises(RuntimeError, match="BOOTSTRAP_ADMIN_USERNAME"):
            ensure_bootstrap_admin(db_session)

    def test_weak_password_fails_fast_without_echoing_secret(
        self, db_session: Session, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "environment", "production")
        monkeypatch.setattr(settings, "bootstrap_admin_username", "first_admin")
        monkeypatch.setattr(settings, "bootstrap_admin_password", "short-secret")
        db_session.query(User).delete()
        db_session.commit()
        with pytest.raises(RuntimeError) as exc:
            ensure_bootstrap_admin(db_session)
        assert "short-secret" not in str(exc.value)

    def test_noop_outside_production(
        self, db_session: Session, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "environment", "development")
        monkeypatch.setattr(settings, "bootstrap_admin_username", "first_admin")
        monkeypatch.setattr(settings, "bootstrap_admin_password", "whatever")
        db_session.query(User).delete()
        db_session.commit()
        assert ensure_bootstrap_admin(db_session) is None
        assert db_session.query(User).count() == 0


class TestAdminDeactivation:
    def test_deactivation_revokes_sessions_and_blocks_login(
        self, db_session: Session
    ) -> None:
        admin = User(
            username="deact_admin",
            hashed_password=hash_password("adminpass"),
            role="admin",
        )
        target = User(
            username="deact_user",
            hashed_password=hash_password("userpass"),
            role="user",
        )
        db_session.add_all([admin, target])
        db_session.commit()
        db_session.refresh(admin)
        db_session.refresh(target)

        app = create_app()
        app.dependency_overrides[get_db] = lambda: db_session
        with TestClient(app) as client:
            admin_token = client.post(
                "/auth/login",
                json={"username": "deact_admin", "password": "adminpass"},
            ).json()["access_token"]
            user_token = client.post(
                "/auth/login",
                json={"username": "deact_user", "password": "userpass"},
            ).json()["access_token"]
            assert (
                client.get(
                    "/auth/me", headers={"Authorization": f"Bearer {user_token}"}
                ).status_code
                == 200
            )

            resp = client.put(
                f"/admin/users/{target.id}",
                json={"is_active": False},
                headers={"Authorization": f"Bearer {admin_token}"},
            )
            assert resp.status_code == 200
            assert resp.json()["is_active"] is False

            # Existing session is revoked immediately.
            assert (
                client.get(
                    "/auth/me", headers={"Authorization": f"Bearer {user_token}"}
                ).status_code
                == 401
            )
            # New login is rejected with the same generic 401.
            resp = client.post(
                "/auth/login",
                json={"username": "deact_user", "password": "userpass"},
            )
            assert resp.status_code == 401
            assert resp.json()["detail"] == "Invalid username or password"

    def test_admin_cannot_deactivate_self(self, db_session: Session) -> None:
        admin = User(
            username="self_admin",
            hashed_password=hash_password("adminpass"),
            role="admin",
        )
        db_session.add(admin)
        db_session.commit()
        db_session.refresh(admin)
        app = create_app()
        app.dependency_overrides[get_db] = lambda: db_session
        with TestClient(app) as client:
            token = client.post(
                "/auth/login",
                json={"username": "self_admin", "password": "adminpass"},
            ).json()["access_token"]
            resp = client.put(
                f"/admin/users/{admin.id}",
                json={"is_active": False},
                headers={"Authorization": f"Bearer {token}"},
            )
            assert resp.status_code == 400
