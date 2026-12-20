"""Integration test fixtures — clean PostgreSQL database per session."""

from __future__ import annotations

import ipaddress
from collections.abc import Generator
from pathlib import Path
from urllib.error import URLError

import pytest
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.orm import Session

from filmoteka.infrastructure.settings import settings

# Test database name (separate from the main filmoteka DB)
TEST_DB_NAME = "filmoteka_test"

# Derive test DB URL from the main DATABASE_URL
_BASE_DB_URL = "postgresql+psycopg://filmoteka:filmoteka@localhost:5432"

ADMIN_URL = f"{_BASE_DB_URL}/postgres"
TEST_DATABASE_URL = f"{_BASE_DB_URL}/{TEST_DB_NAME}"

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent


def _recreate_database() -> None:
    """Drop and recreate the test database from scratch."""
    engine = create_engine(ADMIN_URL, isolation_level="AUTOCOMMIT")
    with engine.connect() as conn:
        conn.execute(text(f"""
            SELECT pg_terminate_backend(pg_stat_activity.pid)
            FROM pg_stat_activity
            WHERE pg_stat_activity.datname = '{TEST_DB_NAME}'
              AND pid <> pg_backend_pid()
        """))
        conn.execute(text(f"DROP DATABASE IF EXISTS {TEST_DB_NAME}"))
        conn.execute(text(f"CREATE DATABASE {TEST_DB_NAME}"))
    engine.dispose()


def _run_alembic_upgrade() -> None:
    """Run all migrations against the test database."""
    from unittest.mock import patch

    from alembic.command import upgrade
    from alembic.config import Config

    # Override settings.database_url so env.py uses the test DB URL
    # instead of reading from .env
    with patch.object(settings, "database_url", TEST_DATABASE_URL):
        alembic_cfg = Config(PROJECT_ROOT / "alembic.ini")
        alembic_cfg.set_main_option("sqlalchemy.url", TEST_DATABASE_URL)
        upgrade(alembic_cfg, "head")


# ---------------------------------------------------------------------------
# Session-scoped fixtures — share DB & engine across all integration tests
# ---------------------------------------------------------------------------

@pytest.fixture(scope="session")
def _test_database() -> Generator[None, None, None]:
    """Create test DB + apply migrations once per session; drop on teardown."""
    _recreate_database()
    _run_alembic_upgrade()
    yield
    _recreate_database()


@pytest.fixture(scope="session")
def db_engine(_test_database: None) -> Generator[Engine, None, None]:
    """Engine connected to the prepared test database."""
    engine = create_engine(TEST_DATABASE_URL)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture(scope="session")
def alembic_config(_test_database: None) -> Generator:
    """Alembic Config pointing at the test database."""
    from alembic.config import Config

    cfg = Config(PROJECT_ROOT / "alembic.ini")
    cfg.set_main_option("sqlalchemy.url", TEST_DATABASE_URL)
    yield cfg


# ---------------------------------------------------------------------------
# Per-test fixtures — isolated sessions with rollback
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _isolated_posters_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep poster cache writes inside a per-test temp directory."""
    monkeypatch.setattr(settings, "posters_dir", tmp_path / "posters")


@pytest.fixture(autouse=True)
def _no_poster_retry_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    """Disable poster download retry pauses so tests stay fast."""
    from filmoteka.infrastructure import poster_cache

    monkeypatch.setattr(poster_cache, "RETRY_BACKOFF_SECONDS", 0.0)


@pytest.fixture(autouse=True)
def _no_real_omdb_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ignore any real OMDB key from ``.env`` during integration tests.

    Tests that exercise OMDB paths patch ``settings.omdb_api_key`` (and the
    provider functions) themselves; everything else must not issue real
    OMDB requests just because a developer has a key in ``.env``.
    """
    monkeypatch.setattr(settings, "omdb_api_key", None)


@pytest.fixture(autouse=True)
def _block_poster_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep integration tests off the network for poster downloads.

    Poster URLs in tests often use fictional hosts (``cdn.example``,
    ``img``) or external-looking URLs.  By default the downloader's
    ``urlopen`` raises ``URLError`` and host resolution returns a fake
    public address, so neither DNS nor HTTP requests leave the test
    process.  Tests that need a fake success or a specific scenario can
    override ``poster_cache.urlopen`` (and/or ``_resolve_host``) with
    ``monkeypatch``/``patch`` inside the test — that override is applied
    after this autouse fixture and wins for the duration of the test.
    """
    from filmoteka.infrastructure import poster_cache

    def _blocked_urlopen(*_args: object, **_kwargs: object) -> object:
        raise URLError("network disabled in integration tests")

    def _fake_resolve_host(host: str) -> list[str]:
        # Literal IPs keep their real classification (private ones are still
        # rejected); fictional hostnames resolve to a public documentation IP.
        try:
            return [str(ipaddress.ip_address(host))]
        except ValueError:
            if host in ("localhost", "localhost.localdomain"):
                return ["127.0.0.1"]
            return ["93.184.216.34"]

    monkeypatch.setattr(poster_cache, "urlopen", _blocked_urlopen)
    monkeypatch.setattr(poster_cache, "_resolve_host", _fake_resolve_host)


@pytest.fixture
def db_session(db_engine: Engine) -> Generator[Session, None, None]:
    """Provide a session rolled back after each test."""
    connection = db_engine.connect()
    transaction = connection.begin()
    session = Session(bind=connection)
    try:
        yield session
    finally:
        session.close()
        transaction.rollback()
        connection.close()
