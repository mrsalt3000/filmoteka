from __future__ import annotations

import os
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_PLACEHOLDER_SECRETS = {
    "change-me",
    "change-me-to-a-random-secret",
    "secret",
    "changeme",
}

_SECRET_FILE_FIELDS: tuple[tuple[str, str], ...] = (
    ("database_url", "DATABASE_URL_FILE"),
    ("redis_url", "REDIS_URL_FILE"),
    ("secret_key", "SECRET_KEY_FILE"),
    ("omdb_api_key", "OMDB_API_KEY_FILE"),
    ("deepseek_api_key", "DEEPSEEK_API_KEY_FILE"),
    ("bootstrap_admin_password", "BOOTSTRAP_ADMIN_PASSWORD_FILE"),
)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore",
    )

    database_url: str
    redis_url: str
    secret_key: str

    library_spec_path: Path = Path("specs/library.yaml")

    # Local poster cache (served by GET /posters/{kind}/{id})
    posters_dir: Path = Path("media/posters")

    # Override roots from .env — these take precedence over library.yaml values.
    downloads_root: Path | None = None
    library_root: Path | None = None

    # External metadata providers
    omdb_api_key: str | None = None

    # DeepSeek LLM for metadata enrichment
    deepseek_api_key: str | None = None

    # LLM for mood-based suggestions (e.g. http://localhost:11434 for Ollama)
    llm_api_url: str | None = None

    # Backup
    backup_dir: str = "/backups"

    version: str = "0.1.0"

    # ── Runtime mode and production hardening ─────────────────────
    environment: str = "development"
    allowed_hosts: str = ""
    docs_enabled: bool | None = None
    allow_registration: bool | None = None
    require_auth_for_content: bool | None = None
    csrf_protection_enabled: bool | None = None
    rate_limit_enabled: bool | None = None
    session_cookie_secure: bool | None = None

    # Session lifetimes (sliding idle + absolute cap; admin is stricter)
    session_cookie_name: str = "filmoteka_session"
    csrf_cookie_name: str = "filmoteka_csrf"
    session_idle_minutes_user: int = 7 * 24 * 60
    session_absolute_days_user: int = 30
    session_idle_minutes_admin: int = 60
    session_absolute_hours_admin: int = 12
    session_touch_interval_seconds: int = 300

    # Password policy (production forces at least 15 chars)
    password_min_length: int = 4
    password_max_bytes: int = 72

    # Rate limits (per window)
    rate_limit_login_per_user: int = 10
    rate_limit_login_per_ip: int = 30
    rate_limit_register_per_ip: int = 5
    rate_limit_window_seconds: int = 900
    rate_limit_register_window_seconds: int = 3600
    rate_limit_mood_per_user: int = 10
    rate_limit_mood_window_seconds: int = 60
    rate_limit_admin_per_user: int = 10
    rate_limit_admin_window_seconds: int = 60

    # Database pool and background-job concurrency
    db_pool_size: int = 5
    db_max_overflow: int = 10
    db_pool_pre_ping: bool = True
    db_pool_recycle_seconds: int = 1800
    max_concurrent_jobs: int = 2
    llm_timeout_seconds: int = 20

    # First-start administrator bootstrap (production, empty DB only)
    bootstrap_admin_username: str | None = None
    bootstrap_admin_password: str | None = None

    # ── File-based secrets ─────────────────────────────────────────
    @model_validator(mode="before")
    @classmethod
    def _load_secret_files(cls, data: Any) -> Any:
        """Populate secret fields from ``*_FILE`` env vars when not set directly.

        Compose secrets are bind-mounted files; keeping the value out of the
        container environment and ``docker compose config`` is the point.
        """
        if not isinstance(data, dict):
            return data
        merged = dict(data)
        for field, env_name in _SECRET_FILE_FIELDS:
            if merged.get(field):
                continue
            env_value = os.environ.get(env_name) or os.environ.get(env_name.lower())
            if not env_value:
                continue
            try:
                value = Path(env_value).read_text(encoding="utf-8").strip()
            except OSError as exc:
                raise ValueError(f"Cannot read secret file for {env_name}: {exc}") from exc
            if value:
                merged[field] = value
        return merged

    # ── Effective mode helpers ─────────────────────────────────────
    @property
    def is_production(self) -> bool:
        return self.environment.strip().lower() == "production"

    @property
    def allowed_hosts_list(self) -> list[str]:
        hosts = [h.strip() for h in self.allowed_hosts.split(",") if h.strip()]
        if hosts:
            return hosts
        return [] if self.is_production else ["*"]

    @property
    def docs_enabled_effective(self) -> bool:
        if self.is_production:
            return False
        return True if self.docs_enabled is None else self.docs_enabled

    @property
    def allow_registration_effective(self) -> bool:
        if self.allow_registration is not None:
            return self.allow_registration
        return not self.is_production

    @property
    def require_auth_for_content_effective(self) -> bool:
        if self.is_production:
            return True
        return bool(self.require_auth_for_content)

    @property
    def csrf_protection_enabled_effective(self) -> bool:
        if self.is_production:
            return True
        return bool(self.csrf_protection_enabled)

    @property
    def rate_limit_enabled_effective(self) -> bool:
        if self.is_production:
            return True
        return bool(self.rate_limit_enabled)

    @property
    def session_cookie_secure_effective(self) -> bool:
        if self.is_production:
            return True
        return bool(self.session_cookie_secure)

    @property
    def password_min_length_effective(self) -> int:
        if self.is_production:
            return max(15, self.password_min_length)
        return self.password_min_length

    def session_limits_for_role(self, role: str) -> tuple[int, int]:
        """Return ``(idle_minutes, absolute_minutes)`` for a user role."""
        if role == "admin":
            return (
                self.session_idle_minutes_admin,
                self.session_absolute_hours_admin * 60,
            )
        return (
            self.session_idle_minutes_user,
            self.session_absolute_days_user * 24 * 60,
        )

    # ── Production fail-fast validation ───────────────────────────
    @model_validator(mode="after")
    def _validate_production(self) -> Settings:
        normalized = self.environment.strip().lower()
        if normalized not in {"development", "test", "production"}:
            raise ValueError(
                "ENVIRONMENT must be one of: development, test, production"
            )
        object.__setattr__(self, "environment", normalized)

        if self.password_max_bytes > 72 or self.password_max_bytes < 1:
            raise ValueError("PASSWORD_MAX_BYTES must be between 1 and 72 (bcrypt limit)")

        if not self.is_production:
            return self

        errors: list[str] = []

        if len(self.secret_key) < 32 or self.secret_key.lower() in _PLACEHOLDER_SECRETS:
            errors.append(
                "SECRET_KEY must be at least 32 characters and not a placeholder"
            )

        hosts = self.allowed_hosts_list
        if not hosts or "*" in hosts:
            errors.append("ALLOWED_HOSTS must list concrete hostnames in production")
        elif any("://" in h or "/" in h for h in hosts):
            errors.append("ALLOWED_HOSTS must contain hostnames, not URLs")

        db_password = urlparse(self.database_url).password
        if not db_password or db_password == "filmoteka":
            errors.append(
                "DATABASE_URL must use a non-default password in production"
            )

        redis_password = urlparse(self.redis_url).password
        if not redis_password:
            errors.append("REDIS_URL must include a password in production")

        if self.password_max_bytes < 64:
            errors.append("PASSWORD_MAX_BYTES must be at least 64")

        if errors:
            raise ValueError("Unsafe production configuration: " + "; ".join(errors))
        return self


settings = Settings()  # type: ignore[call-arg]
