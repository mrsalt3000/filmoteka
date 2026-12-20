"""Pydantic schemas for authentication endpoints."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field, field_validator

from filmoteka.domain.access.policy import validate_password

VALID_ROLES = frozenset({"user", "child"})
VALID_AGE_GROUPS = frozenset({"0_6", "7_12", "13_17"})


class RegisterRequest(BaseModel):
    username: str = Field(min_length=2, max_length=128)
    password: str = Field(min_length=4, max_length=256)
    remember: bool = True

    @field_validator("password")
    @classmethod
    def _validate_password(cls, value: str) -> str:
        return validate_password(value)


class LoginRequest(BaseModel):
    username: str
    password: str
    remember: bool = True


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    csrf_token: str | None = None
    expires_at: datetime | None = None


class UserOut(BaseModel):
    id: int
    username: str
    role: str
    is_active: bool
    incognito: bool = False
    age_group: str | None = None
    exclude_family_from_recommendations: bool = True
    exclude_watched: bool = False
    include_external: bool = False
    filter_by_language: bool = False
    created_at: datetime

    model_config = {"from_attributes": True}


class AdminCreateUserRequest(BaseModel):
    username: str = Field(min_length=2, max_length=128)
    password: str = Field(min_length=4, max_length=256)
    role: str = Field(default="user")
    age_group: str | None = None

    @field_validator("password")
    @classmethod
    def _validate_password(cls, value: str) -> str:
        return validate_password(value)


class AdminUpdateUserRequest(BaseModel):
    age_group: str | None = None
    is_active: bool | None = None


class SessionOut(BaseModel):
    id: int
    created_at: datetime
    last_seen_at: datetime
    expires_at: datetime
    remember: bool
    ip_address: str | None = None
    user_agent: str | None = None
    current: bool = False


class SessionListResponse(BaseModel):
    items: list[SessionOut]
    total: int


class CsrfTokenResponse(BaseModel):
    csrf_token: str
