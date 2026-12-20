"""Password policy shared by API schemas and first-start admin bootstrap."""

from __future__ import annotations

from filmoteka.infrastructure.settings import settings

_COMMON_PASSWORDS = frozenset(
    {
        "password",
        "password123",
        "password1234",
        "12345678",
        "123456789",
        "1234567890",
        "qwerty123",
        "qwertyuiop",
        "letmein",
        "welcome",
        "admin123",
        "changeme",
        "iloveyou",
        "monkey",
        "dragon",
    }
)


def password_policy_error(password: str) -> str | None:
    """Return a user-facing error when *password* violates the active policy."""
    if not password.strip():
        return "Password must not be empty"
    min_len = settings.password_min_length_effective
    if len(password) < min_len:
        return f"Password must be at least {min_len} characters"
    if len(password.encode("utf-8")) > settings.password_max_bytes:
        return f"Password must be at most {settings.password_max_bytes} bytes"
    if password.strip().lower() in _COMMON_PASSWORDS:
        return "Password is too common"
    return None


def validate_password(password: str) -> str:
    error = password_policy_error(password)
    if error is not None:
        raise ValueError(error)
    return password
