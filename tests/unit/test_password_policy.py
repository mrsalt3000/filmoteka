"""Unit tests for password policy and long-password handling."""

from __future__ import annotations

import pytest

from filmoteka.domain.access.policy import password_policy_error, validate_password
from filmoteka.domain.access.service import hash_password, verify_password
from filmoteka.infrastructure.settings import settings


class TestPasswordPolicy:
    def test_development_minimum_is_legacy_four(self) -> None:
        assert password_policy_error("abcd") is None
        assert password_policy_error("abc") is not None

    def test_production_requires_fifteen_characters(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "environment", "production")
        assert password_policy_error("fourteen-chars") is not None
        assert password_policy_error("fifteen-chars-x") is None

    def test_blank_and_common_passwords_rejected(self) -> None:
        assert password_policy_error("    ") is not None
        assert password_policy_error("password123") is not None
        assert password_policy_error("qwertyuiop") is not None

    def test_bcrypt_72_byte_limit(self) -> None:
        assert password_policy_error("a" * 73) is not None
        assert password_policy_error("a" * 72) is None

    def test_validate_password_raises_on_error(self) -> None:
        with pytest.raises(ValueError):
            validate_password("ab")

    def test_verify_password_handles_overlong_input_without_crashing(self) -> None:
        hashed = hash_password("right-password")
        assert verify_password("x" * 100, hashed) is False
        assert verify_password("right-password", "not-a-bcrypt-hash") is False
