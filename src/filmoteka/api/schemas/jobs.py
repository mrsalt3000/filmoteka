"""Pydantic schemas for background job status."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel


class JobStatusResponse(BaseModel):
    id: int
    type: str
    status: str
    created_at: datetime
    started_at: datetime | None = None
    completed_at: datetime | None = None
    error: str | None = None
    result: dict | None = None
    progress: dict[str, object] | None = None


class JobListResponse(BaseModel):
    items: list[JobStatusResponse]
    total: int


class DownloadSuggestionItem(BaseModel):
    title: str
    year: str
    poster: str | None = None
    genre: str
    reason: str = ""


class DownloadSuggestionsResponse(BaseModel):
    items: list[DownloadSuggestionItem]
    total: int


class BackupFileItem(BaseModel):
    filename: str
    size_bytes: int
    created_at: datetime | None = None


class BackupListResponse(BaseModel):
    items: list[BackupFileItem]
    total: int
