"""Unit tests for the authentication service layer (no database required)."""

from __future__ import annotations

from filmoteka.domain.access.service import (
    generate_csrf_token,
    generate_session_token,
    hash_password,
    hash_session_token,
    verify_password,
)


class TestPasswordHashing:
    """bcrypt hashing and verification."""

    def test_hash_password_roundtrip(self) -> None:
        hashed = hash_password("my_secret_p4ss")
        assert verify_password("my_secret_p4ss", hashed) is True

    def test_verify_password_wrong(self) -> None:
        hashed = hash_password("correct_password")
        assert verify_password("wrong_password", hashed) is False

    def test_verify_password_empty(self) -> None:
        hashed = hash_password("somepass")
        assert verify_password("", hashed) is False

    def test_hash_is_deterministically_different(self) -> None:
        """bcrypt salts each hash, so two hashes of the same password differ."""
        h1 = hash_password("same_password")
        h2 = hash_password("same_password")
        assert h1 != h2


class TestSessionTokens:
    """Opaque session tokens are random and stored only as SHA-256 hashes."""

    def test_generated_tokens_are_unique_and_long_enough(self) -> None:
        tokens = {generate_session_token() for _ in range(50)}
        assert len(tokens) == 50
        assert all(len(t) >= 40 for t in tokens)

    def test_hash_is_deterministic_sha256_hex(self) -> None:
        token = generate_session_token()
        h1 = hash_session_token(token)
        h2 = hash_session_token(token)
        assert h1 == h2
        assert len(h1) == 64
        assert all(c in "0123456789abcdef" for c in h1)

    def test_different_tokens_have_different_hashes(self) -> None:
        assert hash_session_token("a") != hash_session_token("b")

    def test_token_is_not_stored_verbatim(self) -> None:
        token = generate_session_token()
        assert token not in hash_session_token(token)

    def test_csrf_tokens_are_unique(self) -> None:
        assert generate_csrf_token() != generate_csrf_token()
