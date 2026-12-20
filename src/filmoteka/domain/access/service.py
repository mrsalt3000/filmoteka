"""Authentication service: password hashing and opaque session tokens."""

from __future__ import annotations

import bcrypt

from filmoteka.domain.access.sessions import (
    generate_csrf_token,
    generate_session_token,
    hash_session_token,
)

__all__ = [
    "generate_csrf_token",
    "generate_session_token",
    "hash_password",
    "hash_session_token",
    "verify_password",
]


def hash_password(password: str) -> str:
    """Return a bcrypt hash of the password."""
    return bcrypt.hashpw(
        password.encode("utf-8"), bcrypt.gensalt()
    ).decode("utf-8")


def verify_password(password: str, hashed: str) -> bool:
    """Check a password against its bcrypt hash.

    bcrypt rejects inputs longer than 72 bytes with ``ValueError``; treat
    them (and malformed hashes) as a failed check instead of a 500.
    """
    try:
        return bcrypt.checkpw(
            password.encode("utf-8"), hashed.encode("utf-8")
        )
    except (ValueError, TypeError):
        return False
