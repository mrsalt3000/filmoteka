"""Unit tests for production configuration and secret-file loading."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from filmoteka.infrastructure.settings import Settings

_ENV_KEYS = (
    "DATABASE_URL",
    "REDIS_URL",
    "SECRET_KEY",
    "DATABASE_URL_FILE",
    "REDIS_URL_FILE",
    "SECRET_KEY_FILE",
    "OMDB_API_KEY_FILE",
    "DEEPSEEK_API_KEY_FILE",
    "BOOTSTRAP_ADMIN_PASSWORD_FILE",
    "BOOTSTRAP_ADMIN_USERNAME",
    "BOOTSTRAP_ADMIN_PASSWORD",
    "ENVIRONMENT",
    "ALLOWED_HOSTS",
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


def _dev_settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "database_url": "postgresql+psycopg://filmoteka:filmoteka@localhost:5432/filmoteka",
        "redis_url": "redis://localhost:6379/0",
        "secret_key": "dev-secret",
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)  # type: ignore[arg-type]


def _prod_kwargs(**overrides: object) -> dict[str, object]:
    values: dict[str, object] = {
        "environment": "production",
        "allowed_hosts": "films.example.com",
        "database_url": "postgresql+psycopg://filmoteka_app:s3cret-db-pass@db:5432/filmoteka",
        "redis_url": "redis://:s3cret-redis-pass@redis:6379/0",
        "secret_key": "x" * 48,
    }
    values.update(overrides)
    return values


class TestDevelopmentDefaults:
    def test_development_is_permissive_for_local_use(self) -> None:
        s = _dev_settings()
        assert s.is_production is False
        assert s.allowed_hosts_list == ["*"]
        assert s.docs_enabled_effective is True
        assert s.allow_registration_effective is True
        assert s.require_auth_for_content_effective is False
        assert s.csrf_protection_enabled_effective is False
        assert s.rate_limit_enabled_effective is False
        assert s.session_cookie_secure_effective is False
        assert s.password_min_length_effective == 4

    def test_invalid_environment_rejected(self) -> None:
        with pytest.raises(ValidationError):
            _dev_settings(environment="staging-ish")


class TestProductionValidation:
    def test_secure_production_settings_load(self) -> None:
        s = Settings(_env_file=None, **_prod_kwargs())  # type: ignore[arg-type]
        assert s.is_production is True
        assert s.allowed_hosts_list == ["films.example.com"]
        assert s.docs_enabled_effective is False
        assert s.allow_registration_effective is False
        assert s.require_auth_for_content_effective is True
        assert s.csrf_protection_enabled_effective is True
        assert s.rate_limit_enabled_effective is True
        assert s.session_cookie_secure_effective is True
        assert s.password_min_length_effective == 15

    @pytest.mark.parametrize(
        "bad",
        [
            {"secret_key": "short"},
            {"secret_key": "change-me"},
            {"allowed_hosts": ""},
            {"allowed_hosts": "*"},
            {"allowed_hosts": "https://films.example.com"},
            {"database_url": "postgresql+psycopg://filmoteka:filmoteka@db:5432/filmoteka"},
            {"redis_url": "redis://redis:6379/0"},
            {"password_max_bytes": 32},
            {"password_max_bytes": 100},
        ],
    )
    def test_unsafe_production_settings_fail_fast(self, bad: dict[str, object]) -> None:
        with pytest.raises(ValidationError):
            Settings(_env_file=None, **_prod_kwargs(**bad))  # type: ignore[arg-type]

    def test_password_minimum_is_raised_in_production(self) -> None:
        s = Settings(  # type: ignore[arg-type]
            _env_file=None, **_prod_kwargs(password_min_length=4)
        )
        assert s.password_min_length_effective == 15

    def test_explicit_secure_flags_respected(self) -> None:
        s = Settings(  # type: ignore[arg-type]
            _env_file=None,
            **_prod_kwargs(allow_registration=True),
        )
        assert s.allow_registration_effective is True


class TestSecretFiles:
    def test_secret_files_populate_fields(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db_file = tmp_path / "database_url"
        db_file.write_text("postgresql+psycopg://app:pw@db:5432/db\n")
        redis_file = tmp_path / "redis_url"
        redis_file.write_text("redis://:pw@redis:6379/0")
        secret_file = tmp_path / "secret_key"
        secret_file.write_text("y" * 40)
        admin_pw_file = tmp_path / "admin_pw"
        admin_pw_file.write_text("admin-password-123456")

        monkeypatch.setenv("DATABASE_URL_FILE", str(db_file))
        monkeypatch.setenv("REDIS_URL_FILE", str(redis_file))
        monkeypatch.setenv("SECRET_KEY_FILE", str(secret_file))
        monkeypatch.setenv("BOOTSTRAP_ADMIN_PASSWORD_FILE", str(admin_pw_file))
        monkeypatch.setenv("ENVIRONMENT", "production")
        monkeypatch.setenv("ALLOWED_HOSTS", "films.example.com")

        s = Settings(_env_file=None)  # type: ignore[call-arg]
        assert s.database_url == "postgresql+psycopg://app:pw@db:5432/db"
        assert s.redis_url == "redis://:pw@redis:6379/0"
        assert s.secret_key == "y" * 40
        assert s.bootstrap_admin_password == "admin-password-123456"

    def test_missing_secret_file_raises_clear_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SECRET_KEY_FILE", str(tmp_path / "nope"))
        monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@db/db")
        monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/0")
        with pytest.raises(ValidationError, match="Cannot read secret file"):
            Settings(_env_file=None)  # type: ignore[call-arg]

    def test_direct_env_wins_over_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        secret_file = tmp_path / "secret_key"
        secret_file.write_text("f" * 40)
        monkeypatch.setenv("SECRET_KEY_FILE", str(secret_file))
        s = _dev_settings(secret_key="direct-value")
        assert s.secret_key == "direct-value"


class TestSessionLimits:
    def test_admin_session_is_stricter(self) -> None:
        s = _dev_settings()
        user_idle, user_abs = s.session_limits_for_role("user")
        admin_idle, admin_abs = s.session_limits_for_role("admin")
        assert user_idle > admin_idle
        assert user_abs > admin_abs


def test_dev_seed_admin_is_noop_in_production(monkeypatch: pytest.MonkeyPatch) -> None:
    from filmoteka.app import seed_dev_admin

    called = {"n": 0}
    monkeypatch.setattr(
        "filmoteka.app.SessionLocal",
        lambda: called.__setitem__("n", called["n"] + 1),
    )
    monkeypatch.setattr(
        "filmoteka.app.settings",
        _prod_settings(),
    )
    seed_dev_admin()
    assert called["n"] == 0


def _prod_settings() -> Settings:
    return Settings(_env_file=None, **_prod_kwargs())  # type: ignore[arg-type]
