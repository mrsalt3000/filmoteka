"""Integration tests for request logging, redaction, audit and health."""

from __future__ import annotations

import json
import logging
from collections.abc import Generator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from filmoteka.app import create_app
from filmoteka.domain.access.models import User
from filmoteka.domain.access.service import hash_password
from filmoteka.infrastructure.database import get_db
from filmoteka.infrastructure.settings import settings

pytestmark = pytest.mark.integration


@pytest.fixture
def client(db_session: Session) -> Generator[TestClient, None, None]:
    app = create_app()
    app.dependency_overrides[get_db] = lambda: db_session
    with TestClient(app) as c:
        yield c


def _user(db: Session, username: str, password: str = "secret123") -> User:
    user = User(username=username, hashed_password=hash_password(password))
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def _records(caplog: pytest.LogCaptureFixture, name: str) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == name]


class TestRequestLogging:
    def test_request_id_and_query_redaction(
        self, client: TestClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.INFO, logger="filmoteka.access")
        resp = client.get("/health/live?q=comedy&token=topsecret")
        rid = resp.headers["x-request-id"]
        assert len(rid) == 32

        records = _records(caplog, "filmoteka.access")
        assert records
        extra = records[-1].extra_fields
        assert extra["request_id"] == rid
        assert extra["method"] == "GET"
        assert extra["status"] == 200
        assert "q=comedy" in extra["path"]
        assert "token=[REDACTED]" in extra["path"]
        assert "topsecret" not in json.dumps(extra)
        assert extra["actor_id"] is None
        assert extra["client_ip"] == "testclient"

    def test_actor_id_is_logged_after_authentication(
        self,
        client: TestClient,
        db_session: Session,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        user = _user(db_session, "log_actor")
        token = client.post(
            "/auth/login",
            json={"username": "log_actor", "password": "secret123"},
        ).json()["access_token"]
        caplog.clear()
        caplog.set_level(logging.INFO, logger="filmoteka.access")
        resp = client.get(
            "/auth/me", headers={"Authorization": f"Bearer {token}"}
        )
        assert resp.status_code == 200
        records = _records(caplog, "filmoteka.access")
        extra = records[-1].extra_fields
        assert extra["actor_id"] == user.id
        assert extra["request_id"] == resp.headers["x-request-id"]


class TestAuditEvents:
    def test_login_logout_and_revoke_are_audited_without_secrets(
        self,
        client: TestClient,
        db_session: Session,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        user = _user(db_session, "audit_user")
        caplog.set_level(logging.INFO, logger="filmoteka.audit")

        # Failed login: audited, password never logged.
        client.post(
            "/auth/login",
            json={"username": "audit_user", "password": "WrongPass-999"},
        )
        fail_records = _records(caplog, "filmoteka.audit")
        assert fail_records
        fail_extra = fail_records[-1].extra_fields
        assert fail_extra["event_type"] == "login"
        assert fail_extra["result"] == "failure"
        serialized = json.dumps(fail_extra) + fail_records[-1].getMessage()
        assert "WrongPass-999" not in serialized

        caplog.clear()
        login = client.post(
            "/auth/login",
            json={"username": "audit_user", "password": "secret123"},
        )
        assert login.status_code == 200
        token = login.json()["access_token"]
        login_extra = _records(caplog, "filmoteka.audit")[-1].extra_fields
        assert login_extra["event_type"] == "login"
        assert login_extra["result"] == "success"
        assert login_extra["actor_id"] == user.id
        assert token not in json.dumps(login_extra)

        caplog.clear()
        resp = client.post(
            "/auth/logout", headers={"Authorization": f"Bearer {token}"}
        )
        assert resp.status_code == 204
        logout_extra = _records(caplog, "filmoteka.audit")[-1].extra_fields
        assert logout_extra["event_type"] == "logout"
        assert logout_extra["actor_id"] == user.id

        # Revoke another session by id.
        second = client.post(
            "/auth/login",
            json={"username": "audit_user", "password": "secret123"},
        ).json()["access_token"]
        sessions = client.get(
            "/auth/sessions", headers={"Authorization": f"Bearer {second}"}
        ).json()["items"]
        caplog.clear()
        target = sessions[0]["id"]
        resp = client.delete(
            f"/auth/sessions/{target}",
            headers={"Authorization": f"Bearer {second}"},
        )
        assert resp.status_code == 204
        revoke_extra = _records(caplog, "filmoteka.audit")[-1].extra_fields
        assert revoke_extra["event_type"] == "session_revoke"
        assert revoke_extra["object_id"] == target


class TestHealthNoExternalCall:
    def test_health_does_not_call_omdb_and_reports_external_ok(
        self,
        client: TestClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import urllib.request

        def _boom(*_args: object, **_kwargs: object) -> object:
            raise AssertionError("health must not make external requests")

        monkeypatch.setattr(settings, "omdb_api_key", "secret-omdb-key")
        monkeypatch.setattr(urllib.request, "urlopen", _boom)
        resp = client.get("/health")
        assert resp.status_code == 200
        body = resp.json()
        assert body["external"]["status"] == "ok"
        assert "secret-omdb-key" not in resp.text
