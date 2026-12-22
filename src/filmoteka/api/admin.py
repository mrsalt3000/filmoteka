"""Admin-only endpoints."""

# ruff: noqa: B008  FastAPI requires Depends() in function signatures

from __future__ import annotations

import logging
import subprocess
import threading
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy import false as sa_false
from sqlalchemy import func as sa_func
from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from filmoteka.api.auth import require_role
from filmoteka.api.dependencies import get_library_config
from filmoteka.api.schemas.auth import (
    VALID_AGE_GROUPS,
    VALID_ROLES,
    AdminCreateUserRequest,
    AdminUpdateUserRequest,
    UserOut,
)
from filmoteka.api.schemas.catalog import (
    ConflictEditionItem,
    ConflictItem,
    ConflictListResponse,
    ConflictMediaItem,
    EditionOut,
    FilmDetailOut,
    FilmUpdateSchema,
    GenreOut,
    MediaFileOut,
    PersonOut,
)
from filmoteka.api.schemas.jobs import (
    BackupFileItem,
    BackupListResponse,
    DownloadSuggestionsResponse,
    JobListResponse,
    JobStatusResponse,
)
from filmoteka.api.schemas.watch import (
    AdminWatchStatItem,
    AdminWatchStatsResponse,
    AdminWatchStatsSummaryItem,
    AdminWatchStatsSummaryResponse,
)
from filmoteka.domain.access.models import User
from filmoteka.domain.access.service import hash_password
from filmoteka.domain.access.sessions import revoke_all_user_sessions
from filmoteka.domain.catalog.models import (
    Film,
    Genre,
    MediaFile,
    MovieEdition,
    Person,
    film_person,
)
from filmoteka.domain.importing.pipeline import run_import
from filmoteka.domain.importing.progress import ImportProgress, format_progress
from filmoteka.domain.tasks.models import (
    JOB_CANCELLED,
    JOB_COMPLETED,
    JOB_FAILED,
    BackgroundJob,
)
from filmoteka.domain.tasks.worker import run_background_job, should_stop
from filmoteka.domain.watching.models import WatchEvent
from filmoteka.infrastructure.audit import audit_event
from filmoteka.infrastructure.database import SessionLocal, get_db
from filmoteka.infrastructure.library_config import LibraryConfig
from filmoteka.infrastructure.media_probe import MediaProbeError, probe_media
from filmoteka.infrastructure.metadata_providers import (
    CleanedTitle,
    OmdbQuotaExceeded,
    OmdbSearchCancelled,
    OmdbSearchContext,
    canonical_title,
    clean_title_for_omdb,
    detect_search_type,
    omdb_search_poster_v2,
)
from filmoteka.infrastructure.poster_cache import (
    STATUS_CACHED,
    STATUS_DEAD,
    STATUS_TRANSIENT,
    cache_poster,
    cache_poster_result,
    poster_path,
)
from filmoteka.infrastructure.rate_limit import enforce_rate_limit
from filmoteka.infrastructure.settings import settings

_logger = logging.getLogger(__name__)

_ADMIN_UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def _admin_mutation_rate_limit(
    request: Request,
    current_user: User = Depends(require_role("admin")),
) -> None:
    """Limit costly admin mutations per administrator account."""
    if request.method.upper() in _ADMIN_UNSAFE_METHODS:
        enforce_rate_limit(
            "admin_mutation",
            str(current_user.id),
            limit=settings.rate_limit_admin_per_user,
            window_seconds=settings.rate_limit_admin_window_seconds,
        )


router = APIRouter(
    prefix="/admin",
    tags=["admin"],
    dependencies=[Depends(_admin_mutation_rate_limit)],
)

# Test-addressable session factory for background jobs.
_background_session_factory = SessionLocal
# Serialises check-and-start of singleton background jobs (scan/transcode).
_job_start_lock = threading.Lock()


def _clear_scan_guard(job_id: int) -> None:
    global _active_scan_job_id  # noqa: PLW0603
    with _job_start_lock:
        if _active_scan_job_id == job_id:
            _active_scan_job_id = None


def _clear_transcode_guard(job_id: int) -> None:
    global _active_transcode_job_id  # noqa: PLW0603
    with _job_start_lock:
        if _active_transcode_job_id == job_id:
            _active_transcode_job_id = None


@router.get("/health")
def admin_health(
    current_user: User = Depends(require_role("admin")),
) -> dict[str, str]:
    """Simple admin-only health check."""
    return {"status": "ok", "role": current_user.role, "username": current_user.username}


# ---------------------------------------------------------------------------
# Unified job status polling
# ---------------------------------------------------------------------------


def _get_scan_progress(job_id: int) -> dict[str, object] | None:
    """Return the in-memory scan progress snapshot for *job_id*, if any."""
    with _scan_progress_lock:
        tracker = _scan_progress.get(job_id)
        if tracker is None:
            return None
        return tracker.snapshot()


@router.get("/jobs/{job_id}", response_model=JobStatusResponse)
def get_job_status(
    job_id: int,
    current_user: User = Depends(require_role("admin")),
    db: Session = Depends(get_db),
) -> JobStatusResponse:
    """Return the status, result and (for scans) progress of a background job."""
    job = db.get(BackgroundJob, job_id)
    if job is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Job not found",
        )
    return JobStatusResponse(
        id=job.id,
        type=job.type,
        status=job.status,
        created_at=job.created_at,
        started_at=job.started_at,
        completed_at=job.completed_at,
        error=job.error,
        result=job.result,
        progress=_get_scan_progress(job_id),
    )


@router.get("/jobs", response_model=JobListResponse)
def list_jobs(
    skip: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
    current_user: User = Depends(require_role("admin")),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """Return a paginated list of recent background jobs."""
    total = db.query(BackgroundJob).count()
    jobs = (
        db.query(BackgroundJob)
        .order_by(BackgroundJob.id.desc())
        .offset(skip)
        .limit(limit)
        .all()
    )
    return {"items": jobs, "total": total}


@router.post("/jobs/{job_id}/cancel")
def cancel_job(
    job_id: int,
    current_user: User = Depends(require_role("admin")),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """Request cancellation of a running background job.

    Sets ``cancel_requested = True`` and transitions the job status to
    ``cancelled``.  The worker thread checks this flag periodically and
    stops when convenient.  Already-cancelled or completed jobs are
    idempotent — this is a no-op.
    """
    job = db.get(BackgroundJob, job_id)
    if job is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Job not found",
        )
    job.cancel_requested = True
    if job.status not in (JOB_CANCELLED, JOB_COMPLETED, JOB_FAILED):
        job.status = JOB_CANCELLED  # type: ignore[attr-defined]
        from datetime import datetime as _dt
        job.completed_at = _dt.now()
    db.commit()
    audit_event(
        "admin_cancel_job",
        "cancel_job",
        actor_id=current_user.id,
        target_type="job",
        target_id=job.id,
        details={"job_status": job.status},
    )

    # The worker releases the scan/transcode guard in its finally callback,
    # so a new job cannot start while a cancelling job is still running.
    return {"status": "ok", "id": job.id, "job_status": job.status}


# ---------------------------------------------------------------------------
# Watch statistics
# ---------------------------------------------------------------------------


@router.get("/watch-stats", response_model=AdminWatchStatsResponse)
def admin_watch_stats(
    skip: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
    current_user: User = Depends(require_role("admin")),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """Return a paginated list of all watch events across users.

    Incognito events are excluded. Sorted by most recent first.
    """
    query = (
        db.query(
            User.id.label("user_id"),
            User.username,
            Film.title,
            WatchEvent.started_at,
            WatchEvent.finished,
        )
        .select_from(WatchEvent)
        .join(User, WatchEvent.user_id == User.id)
        .join(MediaFile, WatchEvent.media_file_id == MediaFile.id)
        .join(MovieEdition, MediaFile.edition_id == MovieEdition.id)
        .join(Film, MovieEdition.film_id == Film.id)
        .filter(WatchEvent.incognito == sa_false())
    )

    total = query.count()
    rows = (
        query.order_by(WatchEvent.started_at.desc())
        .offset(skip)
        .limit(limit)
        .all()
    )

    items = [
        AdminWatchStatItem(
            user_id=r[0],
            username=r[1],
            film_title=r[2],
            started_at=r[3],
            finished=r[4],
        )
        for r in rows
    ]

    return {"items": items, "total": total}


@router.delete("/watch-stats/{user_id}", status_code=204)
def admin_clear_user_stats(
    user_id: int,
    current_user: User = Depends(require_role("admin")),
    db: Session = Depends(get_db),
) -> None:
    """Delete all non-incognito watch events for a specific user.

    Admin-only. Returns 404 if the user does not exist.
    """
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found",
        )

    db.query(WatchEvent).filter(
        WatchEvent.user_id == user_id,
        WatchEvent.incognito == sa_false(),
    ).delete(synchronize_session=False)
    db.commit()
    audit_event(
        "admin_clear_watch_stats",
        "clear_watch_stats",
        actor_id=current_user.id,
        target_type="user",
        target_id=user_id,
    )


@router.get("/watch-stats/summary", response_model=AdminWatchStatsSummaryResponse)
def admin_watch_stats_summary(
    current_user: User = Depends(require_role("admin")),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """Return per-user summary: how many unique films each user has started.

    Incognito events are excluded.
    """
    subq = (
        db.query(
            WatchEvent.user_id,
            sa_func.count(WatchEvent.media_file_id.distinct()).label("films_started"),
        )
        .filter(WatchEvent.incognito == sa_false())
        .group_by(WatchEvent.user_id)
        .subquery()
    )

    summary = (
        db.query(User.id, User.username, subq.c.films_started)
        .outerjoin(subq, User.id == subq.c.user_id)
        .order_by(sa_func.coalesce(subq.c.films_started, 0).desc())
        .all()
    )

    items = [
        AdminWatchStatsSummaryItem(
            user_id=r[0],
            username=r[1],
            films_started=r[2] or 0,
        )
        for r in summary
    ]

    return {"items": items, "total": len(items)}


# ---------------------------------------------------------------------------
# Download suggestions
# ---------------------------------------------------------------------------


@router.get("/recommendations/download", response_model=DownloadSuggestionsResponse)
def admin_download_suggestions(
    current_user: User = Depends(require_role("admin")),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """Suggest films to download based on library genres.

    For the top 3 genres in the library, searches OMDB for notable films
    and filters out those already present. Requires ``OMDB_API_KEY``.
    """
    if not settings.omdb_api_key:
        return {"items": [], "total": 0}

    # 1. Find top 3 genres by film count
    top_genres = (
        db.query(Genre.name)
        .join(Film.genres)
        .group_by(Genre.name)
        .order_by(sa_func.count(Genre.id).desc())
        .limit(3)
        .all()
    )
    genre_names = [g[0] for g in top_genres]

    if not genre_names:
        return {"items": [], "total": 0}

    # 2. Search OMDB for each genre
    import json as _json
    from urllib.parse import urlencode
    from urllib.request import Request, urlopen

    existing_titles = {f.lower() for f, in db.query(Film.title).all()}
    suggestions: list[dict[str, object]] = []
    seen_titles: set[str] = set()

    for genre in genre_names:
        try:
            params = {"apikey": settings.omdb_api_key, "s": genre, "type": "movie"}
            url = f"http://www.omdbapi.com/?{urlencode(params)}"
            req = Request(url, headers={"Accept": "application/json"})
            resp = urlopen(req, timeout=10)
            if resp.status != 200:
                continue
            body: dict = _json.loads(resp.read().decode("utf-8"))
            if body.get("Response") != "True":
                continue
            results: list[dict] = body.get("Search", [])
            for r in results:
                title = r.get("Title", "")
                title_lower = title.lower()
                year = r.get("Year", "")
                if title_lower in existing_titles or title_lower in seen_titles:
                    continue
                seen_titles.add(title_lower)
                suggestions.append({
                    "title": title,
                    "year": year,
                    "poster": r.get("Poster") if r.get("Poster") != "N/A" else None,
                    "genre": genre,
                    "reason": f"Popular in {genre}",
                })
        except Exception:
            _logger.warning("OMDB search failed for genre %r", genre, exc_info=True)
            continue

    return {"items": suggestions[:30], "total": len(suggestions[:30])}


# ---------------------------------------------------------------------------
# Backup
# ---------------------------------------------------------------------------


@router.post("/backup", status_code=202)
def admin_create_backup(
    current_user: User = Depends(require_role("admin")),
) -> dict[str, object]:
    """Create a PostgreSQL backup via ``pg_dump``.

    Runs in a background job. Poll ``GET /admin/jobs/{job_id}``
    for completion.  The backup file path is returned in ``result``.
    In production use ``scripts/prod-backup.sh`` instead (off-host copy,
    checksums, retention, owner role).
    """
    if settings.is_production:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin backup API is disabled in production; use scripts/prod-backup.sh",
        )
    job = run_background_job(
        "backup", _run_backup,
        session_factory=_background_session_factory,
    )
    audit_event(
        "admin_backup",
        "create_backup",
        actor_id=current_user.id,
        target_type="job",
        target_id=job.id,
    )
    return {"job_id": job.id, "status": "pending", "type": "backup"}


def _run_backup() -> dict | None:
    """Run pg_dump and save to backup_dir."""
    import os
    import subprocess
    from datetime import datetime

    backup_dir = Path(settings.backup_dir)
    backup_dir.mkdir(parents=True, exist_ok=True)

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"filmoteka_{timestamp}.sql"
    filepath = backup_dir / filename

    from sqlalchemy.engine import make_url

    parsed = make_url(settings.database_url)
    env = os.environ.copy()
    if parsed.password:
        env["PGPASSWORD"] = parsed.password

    result = subprocess.run(
        [
            "pg_dump",
            "-h", parsed.host or "localhost",
            "-p", str(parsed.port or 5432),
            "-U", parsed.username or "postgres",
            "-d", parsed.database or "filmoteka",
            "-f", str(filepath),
            "--no-owner",
            "--no-acl",
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )

    if result.returncode != 0:
        raise RuntimeError(f"pg_dump failed: {result.stderr}")

    file_size = filepath.stat().st_size
    return {"file": str(filepath), "size_bytes": file_size, "rows": filename}


@router.get("/backups", response_model=BackupListResponse)
def admin_list_backups(
    current_user: User = Depends(require_role("admin")),
) -> dict[str, object]:
    """List available backup files in the backup directory."""
    backup_dir = Path(settings.backup_dir)
    if not backup_dir.is_dir():
        return {"items": [], "total": 0}

    files: list[dict] = []
    for p in sorted(backup_dir.glob("*.sql"), key=lambda f: f.stat().st_mtime, reverse=True):
        stat = p.stat()
        files.append(BackupFileItem(
            filename=p.name,
            size_bytes=stat.st_size,
            created_at=datetime.fromtimestamp(stat.st_mtime),
        ).model_dump())

    return {"items": files, "total": len(files)}


@router.post("/restore/{filename}", status_code=202)
def admin_restore_backup(
    filename: str,
    current_user: User = Depends(require_role("admin")),
) -> dict[str, object]:
    """Restore a backup file via ``psql``.

    The *filename* must be a valid ``.sql`` file in the backup directory.
    Runs in a background job. Poll ``GET /admin/jobs/{job_id}``.
    In production use ``scripts/prod-restore.sh`` (owner role, checksum
    verification, explicit clean target database) instead.
    """
    if settings.is_production:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin restore API is disabled in production; use scripts/prod-restore.sh",
        )
    backup_root = Path(settings.backup_dir).resolve()
    candidate = Path(filename)
    if (
        candidate.is_absolute()
        or len(candidate.parts) != 1
        or candidate.name in {"", ".", ".."}
    ):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Backup file '{filename}' not found",
        )
    filepath = (backup_root / candidate).resolve()
    if (
        filepath.parent != backup_root
        or not filepath.is_file()
        or filepath.suffix != ".sql"
    ):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Backup file '{filename}' not found",
        )

    job = run_background_job(
        "restore", _run_restore, filename,
        session_factory=_background_session_factory,
    )
    audit_event(
        "admin_restore",
        "restore_backup",
        actor_id=current_user.id,
        target_type="job",
        target_id=job.id,
        details={"filename": filename},
    )
    return {"job_id": job.id, "status": "pending", "type": "restore"}


def _run_restore(filename: str) -> dict | None:
    """Run psql to restore a backup file."""
    import os
    import subprocess

    from sqlalchemy.engine import make_url

    backup_root = Path(settings.backup_dir).resolve()
    filepath = (backup_root / Path(filename).name).resolve()
    if filepath.parent != backup_root or not filepath.is_file():
        raise RuntimeError(f"Backup file not found: {filename}")

    parsed = make_url(settings.database_url)
    env = os.environ.copy()
    if parsed.password:
        env["PGPASSWORD"] = parsed.password

    with open(filepath) as f:
        result = subprocess.run(
            [
                "psql",
                "-h", parsed.host or "localhost",
                "-p", str(parsed.port or 5432),
                "-U", parsed.username or "postgres",
                "-d", parsed.database or "filmoteka",
            ],
            stdin=f,
            env=env,
            capture_output=True,
            text=True,
            timeout=600,
        )

    if result.returncode != 0:
        raise RuntimeError(f"psql restore failed: {result.stderr}")

    return {"file": filename, "status": "restored"}


@router.post("/users", response_model=UserOut, status_code=201)
def admin_create_user(
    body: AdminCreateUserRequest,
    current_user: User = Depends(require_role("admin")),
    db: Session = Depends(get_db),
) -> User:
    """Create a new user with a specified role (user or child) and optional age_group.

    Admin-only. Returns the created user.
    """
    if body.role not in VALID_ROLES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Invalid role '{body.role}'. Allowed: {', '.join(sorted(VALID_ROLES))}",
        )

    if body.age_group is not None and body.age_group not in VALID_AGE_GROUPS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                f"Invalid age_group '{body.age_group}'. "
                f"Allowed: {', '.join(sorted(VALID_AGE_GROUPS))}"
            ),
        )
    if body.role == "child" and body.age_group is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Child users require age_group",
        )

    existing = db.query(User).filter(User.username == body.username).first()
    if existing is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Username already taken",
        )

    user = User(
        username=body.username,
        hashed_password=hash_password(body.password),
        role=body.role,
        age_group=body.age_group,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    audit_event(
        "admin_create_user",
        "create_user",
        actor_id=current_user.id,
        target_type="user",
        target_id=user.id,
        details={"username": user.username, "role": user.role},
    )
    return user


@router.put("/users/{user_id}", response_model=UserOut)
def admin_update_user(
    user_id: int,
    body: AdminUpdateUserRequest,
    current_user: User = Depends(require_role("admin")),
    db: Session = Depends(get_db),
) -> User:
    """Update a user's age_group or active state. Admin-only."""
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found",
        )

    if "age_group" in body.model_fields_set:
        if body.age_group is not None and body.age_group not in VALID_AGE_GROUPS:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=(
                    f"Invalid age_group '{body.age_group}'. "
                    f"Allowed: {', '.join(sorted(VALID_AGE_GROUPS))}"
                ),
            )
        if user.role == "child" and body.age_group is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Child users require age_group",
            )

    changes: dict[str, object] = {}
    if body.is_active is not None:
        if body.is_active is False and user.id == current_user.id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Cannot deactivate your own account",
            )
        changes["is_active"] = body.is_active
        user.is_active = body.is_active
        if not body.is_active:
            revoke_all_user_sessions(db, user.id)

    if "age_group" in body.model_fields_set:
        changes["age_group"] = body.age_group
        user.age_group = body.age_group
    db.commit()
    db.refresh(user)
    audit_event(
        "admin_update_user",
        "update_user",
        actor_id=current_user.id,
        target_type="user",
        target_id=user.id,
        details=changes,
    )
    return user


@router.post("/import/scan", status_code=202)
def import_scan(
    current_user: User = Depends(require_role("admin")),
    config: LibraryConfig = Depends(get_library_config),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """Start a background library scan.

    Returns immediately with 202 and a ``job_id``. Poll
    ``GET /admin/jobs/{job_id}`` for completion.
    """
    global _active_scan_job_id  # noqa: PLW0603

    progress = ImportProgress()
    job_id_box: list[int] = []

    def _register_scan_progress(job_id: int) -> None:
        global _active_scan_job_id  # noqa: PLW0603
        job_id_box.append(job_id)
        _active_scan_job_id = job_id
        with _scan_progress_lock:
            _scan_progress[job_id] = progress

    with _job_start_lock:
        # Guard against concurrent scans (check-and-start is atomic).
        if _active_scan_job_id is not None:
            existing = db.get(BackgroundJob, _active_scan_job_id)
            if existing is not None and existing.status in ("pending", "running"):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="A scan is already in progress",
                )

        run_background_job(
            "import_scan", _run_import_job, config, progress, job_id_box,
            session_factory=_background_session_factory,
            on_job_created=_register_scan_progress,
            on_job_finished=_clear_scan_guard,
        )
        job_id = job_id_box[0] if job_id_box else _active_scan_job_id
    audit_event(
        "admin_import_scan",
        "start_scan",
        actor_id=current_user.id,
        target_type="job",
        target_id=job_id,
    )
    return {"job_id": job_id, "status": "pending", "type": "import_scan"}


def _run_import_job(
    config: LibraryConfig,
    progress: ImportProgress | None = None,
    job_id_box: list[int] | None = None,
) -> dict | None:
    """Run import pipeline and return the import report dict."""
    global _active_scan_job_id  # noqa: PLW0603
    job_id = job_id_box[0] if job_id_box else (_active_scan_job_id or 0)
    db = SessionLocal()
    try:
        report = run_import(
            config,
            db,
            should_stop_fn=lambda: should_stop(job_id, SessionLocal),
            progress=progress,
        )
        if progress is not None:
            _logger.info(
                "import_scan job %d finished: %s",
                job_id,
                format_progress(progress.snapshot()),
            )
        return report.to_dict()
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Conflict resolution
# ---------------------------------------------------------------------------


@router.get("/conflicts", response_model=ConflictListResponse)
def admin_list_conflicts(
    current_user: User = Depends(require_role("admin")),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """List films with potential duplicates."""
    films = (
        db.query(Film)
        .options(joinedload(Film.editions).joinedload(MovieEdition.media_files))
        .filter(Film.needs_review == True)  # noqa: E712
        .all()
    )

    items: list[dict] = []
    for film in films:
        editions = []
        for ed in film.editions:
            media_list = [
                ConflictMediaItem(
                    media_id=m.id, file_path=m.file_path,
                    file_size=m.file_size, codec=m.codec,
                    audio_codec=m.audio_codec, height=m.height,
                )
                for m in ed.media_files
            ]
            if not media_list:
                continue
            editions.append(ConflictEditionItem(
                edition_id=ed.id, quality=ed.quality,
                language=ed.language, media_files=media_list,
            ))
        if editions:
            items.append(ConflictItem(
                film_id=film.id, title=film.title,
                year=film.year, editions=editions,
            ))

    return {"items": items, "total": len(items)}


@router.patch("/conflicts/{film_id}/resolve", status_code=204)
def admin_resolve_conflict(
    film_id: int,
    current_user: User = Depends(require_role("admin")),
    db: Session = Depends(get_db),
) -> None:
    """Mark a film as resolved (sets needs_review=False)."""
    film = db.get(Film, film_id)
    if film is None:
        raise HTTPException(status_code=404, detail="Film not found")
    film.needs_review = False
    db.commit()
    audit_event(
        "admin_resolve_conflict",
        "resolve_conflict",
        actor_id=current_user.id,
        target_type="film",
        target_id=film_id,
    )


@router.post("/conflicts/{film_id}/keep-edition/{edition_id}", status_code=200)
def admin_keep_edition(
    film_id: int,
    edition_id: int,
    current_user: User = Depends(require_role("admin")),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """Keep only *edition_id* for *film_id*, removing all other editions' media files.

    Empty editions are deleted as a side effect.
    Sets ``needs_review = False``.
    Returns the number of deleted media files and editions.
    """
    film = db.get(Film, film_id)
    if film is None:
        raise HTTPException(status_code=404, detail="Film not found")

    deleted_media = 0
    deleted_editions = 0

    for ed in list(film.editions):
        if ed.id == edition_id:
            continue
        for mf in list(ed.media_files):
            db.delete(mf)
            deleted_media += 1
        db.delete(ed)
        deleted_editions += 1

    film.needs_review = False
    db.commit()
    audit_event(
        "admin_keep_edition",
        "keep_edition",
        actor_id=current_user.id,
        target_type="film",
        target_id=film_id,
        details={
            "kept_edition_id": edition_id,
            "deleted_media": deleted_media,
            "deleted_editions": deleted_editions,
        },
    )
    return {
        "status": "ok",
        "film_id": film_id,
        "kept_edition_id": edition_id,
        "deleted_media": deleted_media,
        "deleted_editions": deleted_editions,
    }


@router.delete("/media/{media_id}", status_code=204)
def admin_delete_media(
    media_id: int,
    current_user: User = Depends(require_role("admin")),
    db: Session = Depends(get_db),
) -> None:
    """Delete a specific MediaFile record (admin-only)."""
    media = db.get(MediaFile, media_id)
    if media is None:
        raise HTTPException(status_code=404, detail="MediaFile not found")
    db.delete(media)
    db.commit()
    audit_event(
        "admin_delete_media",
        "delete_media",
        actor_id=current_user.id,
        target_type="media_file",
        target_id=media_id,
    )


# ---------------------------------------------------------------------------
# Transcoded files — list and manage transcoded copies
# ---------------------------------------------------------------------------


@router.get("/transcoded-files")
def list_transcoded_files(
    current_user: User = Depends(require_role("admin")),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """List all transcoded (.tr) media files with their originals.

    Returns a list of entries, each containing the media file info,
    the original file path, whether the original still exists on disk,
    and the parent film title.
    """
    from pathlib import Path

    items: list[dict[str, object]] = []
    media_files = db.query(MediaFile).all()

    for mf in media_files:
        p = Path(mf.file_path)
        if ".tr" not in p.suffixes[:-1]:
            continue

        # Reconstruct original path: remove the .tr suffix component
        # e.g. "file.tr.mp4" → stem="file.tr" → original_stem="file"
        original_stem = p.stem[:-3] if p.stem.endswith(".tr") else p.stem
        original_path = p.parent / f"{original_stem}{p.suffix}"

        film = (
            db.query(Film.title)
            .join(MovieEdition, MovieEdition.film_id == Film.id)
            .filter(MovieEdition.id == mf.edition_id)
            .first()
        )

        items.append({
            "media_id": mf.id,
            "film_title": film[0] if film else "Unknown",
            "transcoded_path": mf.file_path,
            "original_path": str(original_path),
            "original_exists": original_path.is_file(),
        })

    return {"items": items, "total": len(items)}


@router.delete("/transcoded-files/original")
def delete_transcoded_original(
    original_path: str = Query(..., description="Absolute path to the original file"),
    current_user: User = Depends(require_role("admin")),
) -> dict[str, str]:
    """Delete the original (non-.tr) file from disk.

    This is an admin-only operation. The path must exist and must not
    contain ``.tr`` before the extension.
    """
    from pathlib import Path

    if settings.is_production:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Deleting originals is disabled in production (read-only library)",
        )

    p = Path(original_path)
    if ".tr" in p.suffixes[:-1]:
        return {"status": "error", "error": "Refusing to delete a .tr file via this endpoint"}

    if not p.is_file():
        return {"status": "error", "error": f"File not found: {original_path}"}

    try:
        p.unlink()
        audit_event(
            "admin_delete_original",
            "delete_original",
            actor_id=current_user.id,
            details={"path": original_path},
        )
        return {"status": "ok", "deleted": original_path}
    except OSError as exc:
        return {"status": "error", "error": str(exc)}


# ---------------------------------------------------------------------------
# Poster management
# ---------------------------------------------------------------------------

_poster_tasks: dict[str, dict[str, object]] = {}
_POSTER_TASK_ID = "poster-op"


# ---------------------------------------------------------------------------
# Poster job per-file progress
# ---------------------------------------------------------------------------


@dataclass
class PosterFileStatus:
    film_id: int
    title: str
    clean_title: str
    year: int | None
    search_type: str | None
    status: str  # "queued" | "processing" | "completed" | "error"
    poster_url: str | None = None
    error: str | None = None


_poster_progress: dict[int, list[PosterFileStatus]] = {}
_active_poster_job_id: int | None = None
_poster_lock = threading.Lock()


@router.post("/posters/fill-missing", status_code=202)
def poster_fill_missing(
    current_user: User = Depends(require_role("admin")),
) -> dict[str, object]:
    """Fill missing posters for films that don't have one yet.

    Starts a background task. Poll ``GET /admin/jobs/{job_id}``
    for completion.
    """
    if not settings.omdb_api_key:
        return {
            "status": "error",
            "error": "OMDB_API_KEY is not configured. Set it in .env to use poster features.",
        }

    job = run_background_job(
        "poster_fill_missing", _run_fill_missing,
        session_factory=_background_session_factory,
    )
    global _active_poster_job_id
    with _job_start_lock:
        _active_poster_job_id = job.id
    with _poster_lock:
        _poster_progress.clear()
    return {"job_id": job.id, "status": "pending", "type": "poster_fill_missing"}


def _poster_search_candidates(film: Film, db: Session) -> list[str]:
    """Return ordered OMDB search titles for *film*.

    Priority:
    1. ``search_title`` — English/original title saved during import
       (OMDB is an IMDb-backed database and only finds English/original titles)
    2. ``media_alias`` from the first MediaFile that has one
    3. ``film.title`` cleaned via :func:`clean_title_for_omdb`
    """
    candidates: list[str] = []
    for ed in film.editions:
        for mf in ed.media_files:
            if mf.search_title and mf.search_title not in candidates:
                candidates.append(mf.search_title)
    for ed in film.editions:
        for mf in ed.media_files:
            if mf.media_alias and mf.media_alias not in candidates:
                candidates.append(mf.media_alias)
    cleaned = clean_title_for_omdb(film.title)
    if cleaned.title and cleaned.title not in candidates:
        candidates.append(cleaned.title)
    return candidates


def _poster_search_info(
    film: Film,
    db: Session,
    *,
    candidates: list[str] | None = None,
) -> tuple[str, str | None, int | None]:
    """Return the best title, OMDB type, and year for poster search.

    Priority:
    1. ``search_title`` — English/original title saved during import
    2. ``media_alias`` from the first MediaFile that has one
       (already cleaned by DeepSeek during import)
    3. ``film.title`` cleaned via :func:`clean_title_for_omdb`
       (fallback for films imported without DeepSeek)

    *candidates* may be passed when the caller has already computed
    :func:`_poster_search_candidates` for *film*, avoiding a second ORM walk.

    Returns ``(title, type_, year)`` where ``type_`` is ``"movie"``,
    ``"series"``, or ``None``.
    """
    if candidates is None:
        candidates = _poster_search_candidates(film, db)
    cleaned = clean_title_for_omdb(film.title)
    title = candidates[0] if candidates else cleaned.title
    type_ = detect_search_type(title, series_id=film.series_id)
    return title, type_, cleaned.year or film.year


def _lookup_poster_v2(
    film: Film,
    db: Session,
    api_key: str,
    context: OmdbSearchContext | None = None,
) -> tuple[str, str] | None:
    """Search OMDB v2 for *film*, trying candidate titles in priority order.

    The English/original ``search_title`` is tried first; on failure the
    localized ``media_alias`` and cleaned ``film.title`` are tried as
    fallbacks.  *context* carries the job-scoped cache, quota breaker and
    cancel signal.
    """
    if context is None:
        context = OmdbSearchContext()
    candidates = _poster_search_candidates(film, db)
    search_title, search_type, search_year = _poster_search_info(
        film, db, candidates=candidates,
    )
    if search_title and search_title not in candidates:
        candidates.insert(0, search_title)
    for candidate_title in candidates:
        cleaned = CleanedTitle(candidate_title, search_year)
        if film.is_family_video:
            result = omdb_search_poster_v2(
                cleaned, api_key, type_=search_type, context=context,
                family_safe=True,
            )
        else:
            result = omdb_search_poster_v2(
                cleaned, api_key, type_=search_type, context=context,
            )
        if result is not None:
            return result
    return None


# Bounded worker pool for parallel OMDB lookups in poster jobs.
_POSTER_JOB_MAX_WORKERS = 5

# How often the main loop wakes to poll the job's cancel flag while workers
# are busy (so a cancelled job can signal its workers even mid-retry).
_POSTER_CANCEL_POLL_SECONDS = 0.2


@dataclass
class _PosterLookupSpec:
    """Per-film OMDB lookup data prepared in the main thread."""

    film: Film
    search_type: str | None
    candidates: list[CleanedTitle]
    family_safe: bool = False


def _prepare_poster_job(
    films: list[Film], db: Session,
) -> tuple[list[PosterFileStatus], list[_PosterLookupSpec]]:
    """Build initial progress entries and lookup specs in a single pass.

    Each film's ORM relationships are walked once: candidates are computed
    once and reused both for the displayed search info and the lookup spec.
    """
    entries: list[PosterFileStatus] = []
    specs: list[_PosterLookupSpec] = []
    for film in films:
        candidates = _poster_search_candidates(film, db)
        search_title, search_type, search_year = _poster_search_info(
            film, db, candidates=candidates,
        )
        entries.append(PosterFileStatus(
            film_id=film.id,
            title=film.title,
            clean_title=search_title,
            year=search_year,
            search_type=search_type,
            status="queued",
        ))
        lookup_titles = list(candidates)
        if search_title and search_title not in lookup_titles:
            lookup_titles.insert(0, search_title)
        specs.append(_PosterLookupSpec(
            film=film,
            search_type=search_type,
            candidates=[
                CleanedTitle(title, search_year) for title in lookup_titles
            ],
            family_safe=bool(film.is_family_video),
        ))
    return entries, specs


def _build_poster_progress_entries(
    films: list[Film], db: Session,
) -> list[PosterFileStatus]:
    """Build initial ``PosterFileStatus`` list for *films* (all queued).

    Each entry is pre-populated with the search info so the frontend
    can display Clean Title / Year / Type columns immediately.
    """
    entries, _specs = _prepare_poster_job(films, db)
    return entries


def _poster_lookup_worker(
    film_id: int,
    search_type: str | None,
    candidates: list[CleanedTitle],
    api_key: str,
    context: OmdbSearchContext,
    search_fn: Callable[..., tuple[str, str] | None],
    cache_fn: Callable[[str, int, str | None], object],
    stop_event: threading.Event,
    family_safe: bool = False,
) -> tuple[str, str] | None:
    """Run OMDB lookup (and poster cache download) for one film in a worker.

    Runs off the main thread and must never touch the SQLAlchemy session or
    the in-memory progress table: it only does network I/O and uses the
    thread-safe :class:`OmdbSearchContext`.  Raises
    :class:`OmdbQuotaExceeded` when the quota is exhausted so the main thread
    stops dispatching further films.

    Cancellation stops the worker from starting new candidates or retries;
    once a lookup has returned a result the local cache download is always
    attempted before returning, even if ``stop_event`` was set meanwhile, so
    a caller can never persist ``poster_url`` without a cache attempt.
    """
    for cleaned in candidates:
        if stop_event.is_set():
            return None
        if context.quota_exhausted:
            raise OmdbQuotaExceeded("OMDB quota already exhausted for this job")
        try:
            if family_safe:
                result = search_fn(
                    cleaned, api_key, type_=search_type, context=context,
                    family_safe=True,
                )
            else:
                result = search_fn(
                    cleaned, api_key, type_=search_type, context=context,
                )
        except OmdbSearchCancelled:
            _logger.info("Poster lookup for film #%d cancelled", film_id)
            return None
        if result is not None:
            cache_fn("film", film_id, result[0])
            return result
    return None


def _poster_url_conflicts(
    db: Session,
    film: Film,
    poster_url: str,
    assigned_posters: dict[str, set[str]],
) -> bool:
    """Return ``True`` if *poster_url* belongs to a differently-named film."""
    target = canonical_title(film.title)
    if any(title != target for title in assigned_posters.get(poster_url, ())):
        return True
    others = db.query(Film).filter(Film.poster_url == poster_url).all()
    return any(
        other.id != film.id and canonical_title(other.title) != target
        for other in others
    )


def _run_poster_job(
    films: list[Film],
    db: Session,
    api_key: str,
    *,
    max_workers: int = _POSTER_JOB_MAX_WORKERS,
) -> dict[str, object]:
    """Look up posters for *films* in a bounded pool of worker threads.

    Preparation (DB reads, candidate titles) and all DB/progress writes stay
    in the calling thread; workers only perform network lookups with a shared
    :class:`OmdbSearchContext` and the best-effort poster download.  Quota
    exhaustion or cancellation stops dispatching new work, marks the
    remaining entries ``skipped`` and returns the counters expected by the
    poster jobs (the caller commits).
    """
    job_id = _active_poster_job_id or 0
    stop_event = threading.Event()
    context = OmdbSearchContext(cancel_event=stop_event)
    search_fn: Callable[..., tuple[str, str] | None] = omdb_search_poster_v2
    cache_fn: Callable[[str, int, str | None], object] = cache_poster

    # Initialise the progress table (all queued) and precompute lookup specs
    # in the main thread — ORM relationships must not be touched by workers.
    progress, specs = _prepare_poster_job(films, db)
    with _poster_lock:
        _poster_progress[job_id] = progress

    total = len(films)
    updated = 0
    errors: list[str] = []
    quota_skipped = 0
    quota_stopped = False
    cancelled = False
    workers = max(1, max_workers)
    next_idx = 0
    pending: dict[Future[tuple[str, str] | None], int] = {}
    assigned_posters: dict[str, set[str]] = {}

    executor = ThreadPoolExecutor(
        max_workers=workers, thread_name_prefix="poster-lookup",
    )
    try:
        while True:
            if context.quota_exhausted:
                quota_stopped = True
            if cancelled:
                break
            if quota_stopped:
                if not pending:
                    break
            else:
                if next_idx < total and len(pending) < workers:
                    if should_stop(job_id, _background_session_factory):
                        _logger.info(
                            "Poster job %d cancelled — stopping", job_id,
                        )
                        cancelled = True
                        stop_event.set()
                        break
                    while len(pending) < workers and next_idx < total:
                        spec = specs[next_idx]
                        with _poster_lock:
                            progress[next_idx].status = "processing"
                        fut = executor.submit(
                            _poster_lookup_worker,
                            spec.film.id,
                            spec.search_type,
                            spec.candidates,
                            api_key,
                            context,
                            search_fn,
                            cache_fn,
                            stop_event,
                            family_safe=spec.family_safe,
                        )
                        pending[fut] = next_idx
                        next_idx += 1
                if not pending:
                    break

            done, _ = wait(
                pending.keys(),
                timeout=_POSTER_CANCEL_POLL_SECONDS,
                return_when=FIRST_COMPLETED,
            )
            if not done:
                # Workers are busy (possibly inside retry backoff); poll the
                # cancel flag so a cancelled job signals them promptly instead
                # of waiting for all timeouts to elapse.
                if should_stop(job_id, _background_session_factory):  # type: ignore[arg-type]
                    _logger.info("Poster job %d cancelled — stopping", job_id)
                    cancelled = True
                    stop_event.set()
                    break
                continue
            quota_in_batch = False
            for fut in sorted(done, key=lambda f: pending[f]):
                idx = pending.pop(fut)
                spec = specs[idx]
                try:
                    result = fut.result()
                except OmdbQuotaExceeded:
                    quota_in_batch = True
                    context.mark_quota_exhausted()
                    quota_skipped += 1
                    _logger.debug(
                        "Poster job %d — OMDB quota exhausted, "
                        "skipping remaining films",
                        job_id,
                    )
                    with _poster_lock:
                        entry = progress[idx]
                        entry.status = "skipped"
                        entry.error = "OMDB quota exhausted"
                except Exception as exc:
                    errors.append(
                        f"Film #{spec.film.id} ({spec.film.title}): {exc}",
                    )
                    with _poster_lock:
                        entry = progress[idx]
                        entry.status = "error"
                        entry.error = str(exc)
                else:
                    assigned = False
                    conflict = False
                    if result is not None:
                        conflict = _poster_url_conflicts(
                            db, spec.film, result[0], assigned_posters,
                        )
                        if conflict:
                            spec.film.needs_review = True
                            _logger.warning(
                                "Poster URL collision for film #%d %r — not assigned: %s",
                                spec.film.id, spec.film.title, result[0],
                            )
                        else:
                            spec.film.poster_url, spec.film.poster_source = result
                            assigned_posters.setdefault(result[0], set()).add(
                                canonical_title(spec.film.title),
                            )
                            updated += 1
                            assigned = True
                    with _poster_lock:
                        entry = progress[idx]
                        if result is None and stop_event.is_set():
                            entry.status = "skipped"
                        else:
                            entry.status = "completed"
                            if result is not None and assigned:
                                entry.poster_url = result[0]
                            elif conflict:
                                entry.error = "Poster URL collision — not assigned"

            if quota_in_batch or context.quota_exhausted:
                quota_stopped = True
                continue
            if should_stop(job_id, _background_session_factory):
                _logger.info("Poster job %d cancelled — stopping", job_id)
                cancelled = True
                stop_event.set()
                break
    finally:
        stop_event.set()
        executor.shutdown(wait=not cancelled, cancel_futures=True)

    if quota_stopped:
        remaining = total - next_idx
        if remaining > 0:
            with _poster_lock:
                for entry in progress[next_idx:]:
                    entry.status = "skipped"
            quota_skipped += remaining
    elif cancelled:
        with _poster_lock:
            for entry in progress:
                if entry.status in ("queued", "processing"):
                    entry.status = "skipped"

    quota_exhausted = context.quota_exhausted
    skipped_due_to_quota = (
        max(0, quota_skipped - 1) if quota_exhausted else 0
    )
    return {
        "total": total,
        "updated": updated,
        "skipped": total - updated,
        "errors": errors,
        "quota_exhausted": quota_exhausted,
        "skipped_due_to_quota": skipped_due_to_quota,
    }


def _run_fill_missing(
    db: Session | None = None,
    max_workers: int = _POSTER_JOB_MAX_WORKERS,
) -> dict | None:
    """Query films without posters and fill via OMDB v2.

    Progress is written to the in-memory ``_poster_progress`` dict,
    keyed by the active job id.
    """
    close = db is None
    if db is None:
        db = SessionLocal()
    try:
        assert settings.omdb_api_key is not None
        api_key: str = settings.omdb_api_key

        films = db.query(Film).filter(Film.poster_url.is_(None)).all()
        result = _run_poster_job(
            films, db, api_key, max_workers=max_workers,
        )
        db.commit()
        return result
    except Exception:
        db.rollback()
        raise
    finally:
        if close:
            db.close()


@router.post("/posters/refresh-all", status_code=202)
def poster_refresh_all(
    current_user: User = Depends(require_role("admin")),
) -> dict[str, object]:
    """Refresh posters for all films, replacing existing ones.

    Starts a background task. Poll ``GET /admin/jobs/{job_id}``
    for completion.
    """
    if not settings.omdb_api_key:
        return {
            "status": "error",
            "error": "OMDB_API_KEY is not configured. Set it in .env to use poster features.",
        }

    job = run_background_job(
        "poster_refresh_all", _run_refresh_all,
        session_factory=_background_session_factory,
    )
    global _active_poster_job_id
    with _job_start_lock:
        _active_poster_job_id = job.id
    with _poster_lock:
        _poster_progress.clear()
    return {"job_id": job.id, "status": "pending", "type": "poster_refresh_all"}


def _run_refresh_all(
    db: Session | None = None,
    max_workers: int = _POSTER_JOB_MAX_WORKERS,
) -> dict | None:
    """Refresh posters for all films via OMDB v2.

    Progress is written to the in-memory ``_poster_progress`` dict,
    keyed by the active job id.
    """
    close = db is None
    if db is None:
        db = SessionLocal()
    try:
        assert settings.omdb_api_key is not None
        api_key: str = settings.omdb_api_key

        films = db.query(Film).all()
        result = _run_poster_job(
            films, db, api_key, max_workers=max_workers,
        )
        db.commit()
        return result
    except Exception:
        db.rollback()
        raise
    finally:
        if close:
            db.close()


@router.get("/poster-progress/{job_id}")
def get_poster_progress(
    job_id: int,
    current_user: User = Depends(require_role("admin")),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """Return per-film progress for a poster job.

    Returns the list of ``PosterFileStatus`` entries — each entry
    has ``film_id``, ``title``, ``clean_title``, ``year``, ``search_type``,
    ``status``, ``poster_url``, and optionally ``error``.  The data lives
    in memory only and is cleared when a new poster job starts.
    """
    with _poster_lock:
        entries = _poster_progress.get(job_id)
        if entries is None:
            return {"entries": [], "total": 0}

        result_entries: list[dict[str, object]] = []
        for e in entries:
            poster_url: str | None = None
            if e.status == "completed":
                film = db.get(Film, e.film_id)
                if film is not None:
                    poster_url = film.poster_url
            result_entries.append({
                "film_id": e.film_id,
                "title": e.title,
                "clean_title": e.clean_title,
                "year": e.year,
                "search_type": e.search_type,
                "status": e.status,
                "poster_url": poster_url,
                "error": e.error,
            })

        return {"entries": result_entries, "total": len(entries)}


# ---------------------------------------------------------------------------
# Local poster cache backfill (POSTER-010)
# ---------------------------------------------------------------------------


@router.post("/posters/cache-local", status_code=202)
def poster_cache_local(
    current_user: User = Depends(require_role("admin")),
) -> dict[str, object]:
    """Download missing local poster files using already-saved poster URLs.

    Unlike fill-missing / refresh-all this endpoint never contacts OMDB:
    it only retries downloading ``poster_url`` values that are already
    stored on films whose local cache file is missing.  Poll
    ``GET /admin/jobs/{job_id}`` for completion.
    """
    job_id_holder: dict[str, int] = {}

    def _remember_job_id(job_id: int) -> None:
        job_id_holder["job_id"] = job_id

    job = run_background_job(
        "poster_cache_local", _run_cache_local, job_id_holder,
        session_factory=_background_session_factory,  # type: ignore[arg-type]
        on_job_created=_remember_job_id,
    )
    return {"job_id": job.id, "status": "pending", "type": "poster_cache_local"}


def _run_cache_local(
    job_id_holder: dict[str, int] | None = None,
    db: Session | None = None,
) -> dict[str, object]:
    """Backfill the local poster cache from saved ``film.poster_url`` values.

    Only films with a non-empty ``poster_url`` and no existing file in
    the local poster cache are processed; already-cached films are
    skipped, so repeated runs are idempotent (and a run with nothing
    missing reports ``checked=0, cached=0, failed=0``).  Failures are
    counted and never abort the job.  No external metadata provider
    (OMDB/DeepSeek) is called — only the saved poster URL is fetched.

    Transient download errors are retried inside :func:`cache_poster_result`.
    A permanent HTTP 404/410 marks the stored link as dead: ``poster_url`` and
    ``poster_source`` are cleared so later runs do not re-request the URL and
    ``fill-missing`` can look the poster up again once OMDB is available.

    *job_id_holder*, when supplied, carries the id of the background job
    so the loop can honour cancellation via :func:`should_stop`.
    """
    job_id = job_id_holder.get("job_id") if job_id_holder else None
    close = db is None
    if db is None:
        db = SessionLocal()
    try:
        films = (
            db.query(Film)
            .filter(Film.poster_url.is_not(None))
            .order_by(Film.id)
            .all()
        )
        checked = 0
        cached = 0
        failed = 0
        transient_failed = 0
        permanent_failed = 0
        dead = 0
        already_cached = 0
        cancelled = False
        cleared_any = False
        errors: list[str] = []

        for film in films:
            if not film.poster_url:
                continue
            if poster_path("film", film.id) is not None:
                already_cached += 1
                continue

            if job_id is not None and should_stop(
                job_id, _background_session_factory,  # type: ignore[arg-type]
            ):
                _logger.info("Poster cache-local job %d cancelled — stopping", job_id)
                cancelled = True
                break

            checked += 1
            try:
                outcome = cache_poster_result(
                    "film", film.id, film.poster_url,
                )
            except Exception as exc:  # noqa: BLE001 — one film must not fail the job
                failed += 1
                permanent_failed += 1
                errors.append(f"Film #{film.id} ({film.title}): {exc}")
                continue

            if outcome.status == STATUS_CACHED:
                cached += 1
            elif outcome.status == STATUS_DEAD:
                dead += 1
                _logger.info(
                    "Poster cache-local: dead poster URL cleared for film #%d: %s",
                    film.id, film.poster_url,
                )
                film.poster_url = None
                film.poster_source = None
                cleared_any = True
            else:
                failed += 1
                if outcome.status == STATUS_TRANSIENT:
                    transient_failed += 1
                else:
                    permanent_failed += 1

        if cleared_any:
            db.commit()

        _logger.info(
            "Poster cache-local job %s: checked=%d cached=%d failed=%d "
            "(transient=%d permanent=%d) dead=%d already_cached=%d",
            job_id, checked, cached, failed, transient_failed,
            permanent_failed, dead, already_cached,
        )
        return {
            "checked": checked,
            "cached": cached,
            "failed": failed,
            "transient_failed": transient_failed,
            "permanent_failed": permanent_failed,
            "dead": dead,
            "already_cached": already_cached,
            "cancelled": cancelled,
            "errors": errors,
        }
    finally:
        if close:
            db.close()


# ---------------------------------------------------------------------------
# DeepSeek enrichment
# ---------------------------------------------------------------------------


@dataclass
class DeepseekFilmStatus:
    film_id: int
    title: str
    status: str  # "queued" | "processing" | "completed" | "error"
    error: str | None = None


_deepseek_progress: dict[int, list[DeepseekFilmStatus]] = {}
_active_enrich_job_id: int | None = None
_deepseek_lock = threading.Lock()


@router.post("/enrich/deepseek", status_code=202)
def deepseek_enrich(
    current_user: User = Depends(require_role("admin")),
) -> dict[str, object]:
    """Enrich films that haven't been enriched by DeepSeek yet.

    Only processes films where ``metadata_source != "deepseek"``.
    Starts a background job. Poll ``GET /admin/jobs/{job_id}``
    for completion.
    """
    if not settings.deepseek_api_key:
        return {
            "status": "error",
            "error": (
                "DEEPSEEK_API_KEY is not configured."
                " Set it in .env to use DeepSeek enrichment."
            ),
        }

    job = run_background_job(
        "deepseek_enrich", _run_deepseek_enrich, False,
        session_factory=_background_session_factory,
    )
    global _active_enrich_job_id
    with _job_start_lock:
        _active_enrich_job_id = job.id
    with _deepseek_lock:
        _deepseek_progress.clear()
    return {"job_id": job.id, "status": "pending", "type": "deepseek_enrich"}


@router.post("/enrich/deepseek/all", status_code=202)
def deepseek_enrich_all(
    current_user: User = Depends(require_role("admin")),
) -> dict[str, object]:
    """Re-enrich ALL films via DeepSeek, overwriting existing data.

    Starts a background job. Poll ``GET /admin/jobs/{job_id}``
    for completion.
    """
    if not settings.deepseek_api_key:
        return {
            "status": "error",
            "error": (
                "DEEPSEEK_API_KEY is not configured."
                " Set it in .env to use DeepSeek enrichment."
            ),
        }

    job = run_background_job(
        "deepseek_enrich_all", _run_deepseek_enrich, True,
        session_factory=_background_session_factory,
    )
    global _active_enrich_job_id
    with _job_start_lock:
        _active_enrich_job_id = job.id
    with _deepseek_lock:
        _deepseek_progress.clear()
    return {"job_id": job.id, "status": "pending", "type": "deepseek_enrich_all"}


def _run_deepseek_enrich(force: bool, db: Session | None = None) -> dict | None:
    """Enrich films via DeepSeek.

    When *force* is ``False``, only films where ``metadata_source != "deepseek"``
    are processed.  When *force* is ``True``, all films are processed.

    Progress is written to the in-memory ``_deepseek_progress`` dict,
    keyed by the active job id.
    """
    from filmoteka.domain.importing.pipeline import _apply_deepseek_enrichment
    from filmoteka.infrastructure.deepseek_provider import deepseek_enrich_metadata

    close = db is None
    if db is None:
        db = SessionLocal()
    try:
        assert settings.deepseek_api_key is not None
        api_key: str = settings.deepseek_api_key

        query = db.query(Film)
        if not force:
            query = query.filter(Film.metadata_source != "deepseek")

        films = query.all()
        updated = 0
        errors: list[str] = []

        # Initialise in-memory progress table (all queued).
        progress: list[DeepseekFilmStatus] = [
            DeepseekFilmStatus(film_id=f.id, title=f.title, status="queued")
            for f in films
        ]
        job_id = _active_enrich_job_id or 0
        with _deepseek_lock:
            _deepseek_progress[job_id] = progress

        for idx, film in enumerate(films):
            # ── Check for cancellation ──
            if should_stop(job_id, _background_session_factory):
                _logger.info("DeepSeek enrich job %d cancelled — stopping", job_id)
                break

            with _deepseek_lock:
                progress[idx].status = "processing"

            try:
                result = deepseek_enrich_metadata(film.title, film.year, api_key)
                if result is not None:
                    _apply_deepseek_enrichment(film, result, db)
                    updated += 1
                with _deepseek_lock:
                    progress[idx].status = "completed"
            except Exception as exc:
                errors.append(f"Film #{film.id} ({film.title}): {exc}")
                with _deepseek_lock:
                    progress[idx].status = "error"
                    progress[idx].error = str(exc)

        db.commit()
        return {
            "total": len(films),
            "updated": updated,
            "skipped": len(films) - updated,
            "errors": errors,
        }
    except Exception:
        db.rollback()
        raise
    finally:
        if close:
            db.close()


@router.get("/enrich-progress/{job_id}")
def get_enrich_progress(
    job_id: int,
    current_user: User = Depends(require_role("admin")),
) -> dict[str, object]:
    """Return per-film progress for a DeepSeek enrichment job.

    Returns the list of ``DeepseekFilmStatus`` entries — each entry
    has ``film_id``, ``title``, ``status``, and optionally ``error``.
    The data lives in memory only and is cleared when a new enrichment
    job starts.
    """
    with _deepseek_lock:
        entries = _deepseek_progress.get(job_id)
        if entries is None:
            return {"entries": [], "total": 0}

        result_entries: list[dict[str, object]] = [
            {
                "film_id": e.film_id,
                "title": e.title,
                "status": e.status,
                "error": e.error,
            }
            for e in entries
        ]

        return {"entries": result_entries, "total": len(entries)}


# ---------------------------------------------------------------------------
# Media file aliases
# ---------------------------------------------------------------------------


@dataclass
class AliasFileStatus:
    media_id: int
    file_name: str
    status: str  # "queued" | "processing" | "completed" | "error"
    error: str | None = None


_alias_progress: dict[int, list[AliasFileStatus]] = {}
_active_alias_job_id: int | None = None
_alias_lock = threading.Lock()
_active_scan_job_id: int | None = None
_scan_progress: dict[int, ImportProgress] = {}
_scan_progress_lock = threading.Lock()


@router.post("/alias/{media_id}/reset")
def reset_alias(
    media_id: int,
    current_user: User = Depends(require_role("admin")),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """Reset a single media file's alias to its default (unprocessed) state.

    Sets ``media_alias = NULL`` and ``alias_processed = False`` so the
    file will be picked up by the next "Generate aliases (defaults only)"
    run.
    """
    mf = db.get(MediaFile, media_id)
    if mf is None:
        raise HTTPException(status_code=404, detail="MediaFile not found")
    mf.media_alias = None
    mf.alias_processed = False
    db.commit()
    return {"status": "ok", "media_id": media_id}


@router.get("/alias-progress/{job_id}")
def get_alias_progress(
    job_id: int,
    current_user: User = Depends(require_role("admin")),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """Return per-file progress for an alias-generation job.

    Returns the list of ``AliasFileStatus`` entries — each entry
    has ``media_id``, ``file_name``, ``media_alias``, ``status``,
    and optionally ``error``.  The data lives in memory only and
    is cleared when a new alias job starts.
    """
    with _alias_lock:
        entries = _alias_progress.get(job_id)
        if entries is None:
            return {"entries": [], "total": 0}

        result_entries: list[dict[str, object]] = []
        for e in entries:
            media_alias: str | None = None
            if e.status == "completed":
                mf = db.get(MediaFile, e.media_id)
                if mf is not None:
                    media_alias = mf.media_alias
            result_entries.append({
                "media_id": e.media_id,
                "file_name": e.file_name,
                "media_alias": media_alias,
                "status": e.status,
                "error": e.error,
            })

        return {"entries": result_entries, "total": len(entries)}


@router.post("/aliases/generate", status_code=202)
def alias_generate(
    current_user: User = Depends(require_role("admin")),
) -> dict[str, object]:
    """Generate aliases for media files that haven't been processed yet.

    Only files where ``alias_processed`` is ``False`` are processed.
    Per-file progress is available at
    ``GET /admin/alias-progress/{job_id}`` for the duration of the job.

    Starts a background job. Poll ``GET /admin/jobs/{job_id}``
    for completion.
    """
    global _active_alias_job_id  # noqa: PLW0603

    if not settings.deepseek_api_key:
        return {
            "status": "error",
            "error": (
                "DEEPSEEK_API_KEY is not configured."
                " Set it in .env to use alias generation."
            ),
        }

    job = run_background_job(
        "alias_generate", _run_alias_generate, False,
        session_factory=_background_session_factory,
    )
    with _job_start_lock:
        _active_alias_job_id = job.id
    with _alias_lock:
        _alias_progress.clear()
    return {"job_id": job.id, "status": "pending", "type": "alias_generate"}


@router.post("/aliases/generate-all", status_code=202)
def alias_generate_all(
    current_user: User = Depends(require_role("admin")),
) -> dict[str, object]:
    """Re-generate aliases for ALL media files, overwriting existing ones.

    Per-file progress is available at
    ``GET /admin/alias-progress/{job_id}`` for the duration of the job.

    Starts a background job. Poll ``GET /admin/jobs/{job_id}``
    for completion.
    """
    global _active_alias_job_id  # noqa: PLW0603

    if not settings.deepseek_api_key:
        return {
            "status": "error",
            "error": (
                "DEEPSEEK_API_KEY is not configured."
                " Set it in .env to use alias generation."
            ),
        }

    job = run_background_job(
        "alias_generate_all", _run_alias_generate, True,
        session_factory=_background_session_factory,
    )
    with _job_start_lock:
        _active_alias_job_id = job.id
    with _alias_lock:
        _alias_progress.clear()
    return {"job_id": job.id, "status": "pending", "type": "alias_generate_all"}


def _run_alias_generate(force: bool, db: Session | None = None) -> dict | None:
    """Generate media aliases via DeepSeek.

    When *force* is ``False``, only files where ``alias_processed`` is
    ``False`` are processed.  When *force* is ``True``, all media files
    are processed regardless.

    Progress is written to the in-memory ``_alias_progress`` dict,
    keyed by the active job id.
    """
    from pathlib import Path

    from filmoteka.infrastructure.deepseek_provider import deepseek_generate_alias

    close = db is None
    if db is None:
        db = SessionLocal()
    try:
        assert settings.deepseek_api_key is not None
        api_key: str = settings.deepseek_api_key

        query = db.query(MediaFile)
        if not force:
            query = query.filter(MediaFile.alias_processed == sa_false())

        media_files = query.all()
        updated = 0
        errors: list[str] = []

        # Initialise in-memory progress table (all queued).
        progress: list[AliasFileStatus] = [
            AliasFileStatus(
                media_id=mf.id,
                file_name=Path(mf.file_path).name,
                status="queued",
            )
            for mf in media_files
        ]
        job_id = _active_alias_job_id or 0
        with _alias_lock:
            _alias_progress[job_id] = progress

        for idx, mf in enumerate(media_files):
            # ── Check for cancellation ──
            if should_stop(job_id, _background_session_factory):
                _logger.info("Alias job %d cancelled — stopping", job_id)
                break

            with _alias_lock:
                progress[idx].status = "processing"

            try:
                file_stem = Path(mf.file_path).stem
                alias = deepseek_generate_alias(file_stem, api_key)
                if alias is not None:
                    mf.media_alias = alias
                    mf.alias_processed = True
                    updated += 1
                    with _alias_lock:
                        progress[idx].status = "completed"
                else:
                    # LLM returned nothing — don't mark as processed
                    # so "defaults only" retries the file next time.
                    errors.append(
                        f"MediaFile #{mf.id} ({mf.file_path}):"
                        f" LLM returned no alias"
                    )
                    with _alias_lock:
                        progress[idx].status = "error"
                        progress[idx].error = "LLM returned no alias"
            except Exception as exc:
                errors.append(f"MediaFile #{mf.id} ({mf.file_path}): {exc}")
                # Ensure a default alias exists
                if mf.media_alias is None:
                    mf.media_alias = Path(mf.file_path).stem
                # Keep alias_processed = False so "defaults only" retries
                with _alias_lock:
                    progress[idx].status = "error"
                    progress[idx].error = str(exc)

        db.commit()
        return {
            "total": len(media_files),
            "updated": updated,
            "skipped": len(media_files) - updated,
            "errors": errors,
        }
    except Exception:
        db.rollback()
        raise
    finally:
        if close:
            db.close()


# ---------------------------------------------------------------------------
# Film card editing
# ---------------------------------------------------------------------------


@router.put("/films/{film_id}")
def update_film(
    film_id: int,
    body: FilmUpdateSchema,
    current_user: User = Depends(require_role("admin")),
    db: Session = Depends(get_db),
) -> FilmDetailOut:
    """Update a film card. Only provided fields are changed.

    Admin-only. Resets ``needs_review`` and sets metadata source to ``manual``
    to reflect human verification.
    """
    film = (
        db.query(Film)
        .options(
            joinedload(Film.genres),
            joinedload(Film.editions).joinedload(MovieEdition.media_files),
        )
        .filter(Film.id == film_id)
        .one_or_none()
    )
    if film is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Film not found",
        )

    changed = False
    if body.title is not None and body.title != film.title:
        film.title = body.title
        changed = True
    if body.year is not None and body.year != film.year:
        film.year = body.year
        changed = True
    if body.description is not None and body.description != film.description:
        film.description = body.description
        changed = True
    if body.age_rating is not None and body.age_rating != film.age_rating:
        film.age_rating = body.age_rating
        changed = True
    if body.is_family_video is not None and body.is_family_video != film.is_family_video:
        film.is_family_video = body.is_family_video
        changed = True
    if body.poster_url is not None and body.poster_url != film.poster_url:
        film.poster_url = body.poster_url
        film.poster_source = "manual"
        cache_poster("film", film.id, film.poster_url)
        changed = True
    if body.country is not None and body.country != film.country:
        film.country = body.country
        changed = True

    if changed:
        film.needs_review = False
        film.metadata_source = "manual"
        film.metadata_confidence = 1.0
        film.metadata_enriched_at = datetime.now()

    db.commit()
    db.refresh(film)

    # Update the FTS vector after film fields/genres/persons may have changed
    from filmoteka.domain.importing.pipeline import _update_fts_vector
    _update_fts_vector(film, db)
    db.commit()

    # Reload relations after commit
    rows = (
        db.execute(
            select(film_person.c.role, Person).join(
                Person, film_person.c.person_id == Person.id
            ).where(film_person.c.film_id == film_id)
        )
        .all()
    )
    persons = [
        PersonOut(id=row.Person.id, name=row.Person.name, role=row.role)
        for row in rows
    ]

    return FilmDetailOut(
        id=film.id,
        title=film.title,
        year=film.year,
        description=film.description,
        poster_url=film.poster_url,
        age_rating=film.age_rating,
        is_family_video=film.is_family_video,
        country=film.country,
        needs_review=film.needs_review,
        created_at=film.created_at,
        genres=[GenreOut.model_validate(g) for g in film.genres],
        persons=persons,
        editions=[
            EditionOut(
                id=e.id,
                edition_name=e.edition_name,
                quality=e.quality,
                language=e.language,
                media_files=[MediaFileOut.model_validate(m) for m in e.media_files],
            )
            for e in film.editions
        ],
    )


# ---------------------------------------------------------------------------
# Media re-index
# ---------------------------------------------------------------------------


@router.post("/media/reindex", status_code=202)
def media_reindex(
    current_user: User = Depends(require_role("admin")),
    config: LibraryConfig = Depends(get_library_config),
) -> dict[str, object]:
    """Re-index media files whose stored paths no longer resolve on disk.

    Scans all ``MediaFile`` records, checks whether ``file_path`` exists,
    and if not, searches for the file by name under the configured library
    root (``target_root``).  Matching records are updated in-place.

    Starts a background task. Poll ``GET /admin/jobs/{job_id}``
    for completion.
    """
    job = run_background_job(
        "media_reindex", _run_reindex, config,
        session_factory=_background_session_factory,
    )
    return {"job_id": job.id, "status": "pending", "type": "media_reindex"}


def _run_reindex(config: LibraryConfig, db: Session | None = None) -> dict | None:
    """Re-index media file paths."""
    close = db is None
    if db is None:
        db = SessionLocal()
    try:
        lib_root = config.paths.target_root
        media_files = db.query(MediaFile).all()

        fixed = 0
        not_found = 0
        skipped = 0

        for mf in media_files:
            stored = Path(mf.file_path)
            if stored.is_file():
                skipped += 1
                continue

            resolved = _reindex_resolve_path(mf.file_path, lib_root)
            if resolved is not None:
                _logger.info(
                    "Re-indexed media %d: %s → %s", mf.id, mf.file_path, resolved
                )
                mf.file_path = str(resolved)
                fixed += 1
            else:
                not_found += 1

        db.commit()
        return {
            "total": len(media_files), "fixed": fixed,
            "not_found": not_found, "skipped": skipped,
        }
    except Exception:
        db.rollback()
        raise
    finally:
        if close:
            db.close()


def _reindex_resolve_path(stored_path: str, library_root: Path) -> Path | None:
    """Resolve a stored media path under *library_root*.

    Looks for a file with the same basename recursively.  If multiple
    matches exist, tries to disambiguate by matching the last 2 path
    components (parent-dir + filename).
    """
    name = Path(stored_path).name
    if not name or not library_root.is_dir():
        return None

    matches = list(library_root.rglob(name))
    if len(matches) == 1:
        return matches[0]

    if len(matches) > 1:
        stored = Path(stored_path)
        tail_parts = stored.parts[-2:] if len(stored.parts) >= 2 else stored.parts
        tail = "/".join(tail_parts)
        for m in matches:
            try:
                if str(m.relative_to(library_root)) == tail:
                    return m
            except ValueError:
                continue

    return None


# ---------------------------------------------------------------------------
# Media reconcile — reindex + cleanup orphaned records
# ---------------------------------------------------------------------------


@router.post("/media/reconcile", status_code=202)
def media_reconcile(
    current_user: User = Depends(require_role("admin")),
    config: LibraryConfig = Depends(get_library_config),
) -> dict[str, object]:
    """Reconcile the media library with the filesystem.

    Performs three steps in a single background job:

    1. **Reindex** — fix ``MediaFile.file_path`` for files that exist on
       disk under a different path.
    2. **Cleanup** — delete ``MediaFile`` records whose underlying file
       could not be found anywhere under the library root.
    3. **Cascade** — delete ``MovieEdition`` records that no longer have
       any ``MediaFile`` children, and mark ``Film`` records that have
       lost all their editions as ``needs_review``.

    Poll ``GET /admin/jobs/{job_id}`` for completion.
    """
    job = run_background_job(
        "media_reconcile", _run_reconcile, config,
        session_factory=_background_session_factory,
    )
    return {"job_id": job.id, "status": "pending", "type": "media_reconcile"}


def _run_reconcile(config: LibraryConfig, db: Session | None = None) -> dict | None:
    """Reindex + cleanup orphaned catalog records."""
    close = db is None
    if db is None:
        db = SessionLocal()
    try:
        lib_root = config.paths.target_root
        media_files = db.query(MediaFile).all()

        reindexed = 0
        deleted_media = 0
        errors: list[str] = []

        # ── Step 1 & 2: reindex or delete each MediaFile ──
        for mf in media_files:
            stored = Path(mf.file_path)
            if stored.is_file():
                continue

            resolved = _reindex_resolve_path(mf.file_path, lib_root)
            if resolved is not None:
                _logger.info(
                    "Re-indexed media %d: %s → %s", mf.id, mf.file_path, resolved,
                )
                mf.file_path = str(resolved)
                reindexed += 1
            else:
                _logger.info(
                    "Removing orphaned MediaFile %d (%s)", mf.id, mf.file_path,
                )
                db.delete(mf)
                deleted_media += 1

        db.flush()

        # ── Step 3: cascade cleanup ──
        from sqlalchemy import func as sa_func

        # Find MovieEdition records with zero MediaFiles
        empty_editions = (
            db.query(MovieEdition)
            .outerjoin(MediaFile, MediaFile.edition_id == MovieEdition.id)
            .group_by(MovieEdition.id)
            .having(sa_func.count(MediaFile.id) == 0)
            .all()
        )
        deleted_editions = len(empty_editions)
        for ed in empty_editions:
            _logger.info("Removing empty MovieEdition %d", ed.id)
            db.delete(ed)

        db.flush()

        # Find Film records with zero editions
        empty_films = (
            db.query(Film)
            .outerjoin(MovieEdition, MovieEdition.film_id == Film.id)
            .group_by(Film.id)
            .having(sa_func.count(MovieEdition.id) == 0)
            .all()
        )
        flagged_films = len(empty_films)
        for film in empty_films:
            _logger.info("Flagging empty Film %d (%s) as needs_review", film.id, film.title)
            film.needs_review = True

        db.commit()
        return {
            "total": len(media_files),
            "reindexed": reindexed,
            "deleted_media": deleted_media,
            "deleted_editions": deleted_editions,
            "flagged_films": flagged_films,
            "errors": errors,
        }
    except Exception:
        db.rollback()
        raise
    finally:
        if close:
            db.close()


# ---------------------------------------------------------------------------
# In-memory per-file progress for audio transcoding (session-only)
# ---------------------------------------------------------------------------


@dataclass
class TranscodeFileStatus:
    media_id: int
    file_name: str
    status: str  # "queued" | "probing" | "transcoding" | "completed" | "skipped" | "error"
    error: str | None = None


# Global state for the current transcode job, keyed by job_id.
# Only one transcode job runs at a time.  Cleared when a new job starts.
_transcode_progress: dict[int, list[TranscodeFileStatus]] = {}
_active_transcode_job_id: int | None = None
_transcode_lock = threading.Lock()


# ---------------------------------------------------------------------------
# Audio transcoding (AC3/E-AC3 → AAC)
# ---------------------------------------------------------------------------


@router.get("/transcode-progress/{job_id}")
def get_transcode_progress(
    job_id: int,
    current_user: User = Depends(require_role("admin")),
) -> dict[str, object]:
    """Return per-file progress for a transcode audio job.

    Returns the list of ``TranscodeFileStatus`` entries — each entry
    has ``media_id``, ``file_name``, ``status``, and optionally
    ``error``.  The data lives in memory only and is cleared when a
    new transcode job starts.
    """
    with _transcode_lock:
        entries = _transcode_progress.get(job_id)
        if entries is None:
            return {"entries": [], "total": 0}
        return {
            "entries": [
                {
                    "media_id": e.media_id,
                    "file_name": e.file_name,
                    "status": e.status,
                    "error": e.error,
                }
                for e in entries
            ],
            "total": len(entries),
        }


@router.post("/media/transcode-audio", status_code=202)
def transcode_media_audio(
    current_user: User = Depends(require_role("admin")),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """Transcode AC3/E-AC3 audio tracks to AAC and remux to web-optimised MP4.

    Two-step process per file:

    1. **AC3→AAC**: ffmpeg ``-c:v copy -c:a aac -b:a 256k`` → ``.tr.mkv``
    2. **MKV→MP4**: ffmpeg ``-c copy -movflags +faststart`` → ``.tr.mp4``

    The final ``.tr.mp4`` has the moov atom at the beginning so the
    browser knows the full duration and seeking works natively.

    Per-file progress is available at
    ``GET /admin/transcode-progress/{job_id}`` for the duration of the
    job.  Status includes ``queued`` → ``probing`` → ``transcoding`` →
    ``optimizing`` → ``completed`` / ``error``.

    Starts a background task.  Poll ``GET /admin/jobs/{job_id}``
    for completion.
    """
    if settings.is_production:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "Audio transcoding is disabled in production: the media library "
                "is mounted read-only. Transcode files before deployment."
            ),
        )
    global _active_transcode_job_id  # noqa: PLW0603

    with _job_start_lock:
        # Guard against concurrent transcodes (check-and-start is atomic).
        if _active_transcode_job_id is not None:
            existing = db.get(BackgroundJob, _active_transcode_job_id)
            if existing is not None and existing.status in ("pending", "running"):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="A transcode job is already in progress",
                )

        job = run_background_job(
            "transcode_audio", _run_transcode_audio,
            session_factory=_background_session_factory,
            on_job_finished=_clear_transcode_guard,
        )
        _active_transcode_job_id = job.id
    with _transcode_lock:
        _transcode_progress.clear()
    audit_event(
        "admin_transcode",
        "start_transcode",
        actor_id=current_user.id,
        target_type="job",
        target_id=job.id,
    )
    return {"job_id": job.id, "status": "pending", "type": "transcode_audio"}


def _clean_orphan_ac3fix(db: Session) -> None:
    """Remove stale ``.ac3fix.mkv`` temporary files and their DB records.

    These are left behind when :func:`_run_transcode_audio` is
    interrupted (API restart) before the ffmpeg temp file could be
    renamed to ``.tr.mkv``.
    """
    orphans = (
        db.query(MediaFile)
        .filter(MediaFile.file_path.like("%.ac3fix%"))
        .all()
    )
    if not orphans:
        return
    _logger.info("Cleaning %d orphan .ac3fix file(s)", len(orphans))
    for mf in orphans:
        p = Path(mf.file_path)
        if p.is_file():
            p.unlink(missing_ok=True)
            _logger.debug("Deleted orphan file: %s", p.name)
        db.delete(mf)
    db.commit()


def _run_transcode_audio(db: Session | None = None) -> dict | None:
    """Scan all media files, probe for AC3/E-AC3, transcode to AAC.

    Two-step process per file:
    1. AC3→AAC: ``ffmpeg -c:v copy -c:a aac`` → ``.tr.mkv``
    2. MKV→MP4: ``ffmpeg -c copy -movflags +faststart`` → ``.tr.mp4``

    After step 2 the DB record points to the web-optimised MP4, which
    is served via ``FileResponse`` with native range support — the
    browser gets full duration in the moov atom and a proper progress
    bar.
    """
    close = db is None
    if db is None:
        db = SessionLocal()
    try:
        # Clean up orphan .ac3fix.mkv files from previous failed sessions
        _clean_orphan_ac3fix(db)

        media_files = db.query(MediaFile).all()
        total = len(media_files)
        transcoded = 0
        web_optimized = 0
        skipped = 0
        errors: list[str] = []
        consecutive_timeouts = 0

        # Initialise in-memory progress table (all queued).
        progress: list[TranscodeFileStatus] = [
            TranscodeFileStatus(
                media_id=mf.id,
                file_name=Path(mf.file_path).name,
                status="queued",
            )
            for mf in media_files
        ]
        job_id = _active_transcode_job_id or 0
        with _transcode_lock:
            _transcode_progress[job_id] = progress

        for idx, mf in enumerate(media_files):
            path = Path(mf.file_path)

            # ── Check for cancellation ──
            if should_stop(job_id, _background_session_factory):
                _logger.info("Transcode job %d cancelled — stopping", job_id)
                break

            # ── Probe ──
            with _transcode_lock:
                progress[idx].status = "probing"
            if not path.is_file():
                with _transcode_lock:
                    progress[idx].status = "skipped"
                skipped += 1
                continue

            try:
                probe = probe_media(path)
            except MediaProbeError:
                with _transcode_lock:
                    progress[idx].status = "skipped"
                skipped += 1
                continue

            codec_raw = (probe.audio_codec or "").lower()
            if codec_raw not in ("ac3", "eac3"):
                with _transcode_lock:
                    progress[idx].status = "skipped"
                skipped += 1
                continue

            # ── Step 1: AC3→AAC ──
            with _transcode_lock:
                progress[idx].status = "transcoding"

            # NOTE: keep .mkv extension so ffmpeg can detect the muxer format.
            temp_path = path.parent / f".{path.stem}.ac3fix{path.suffix}"
            try:
                cmd = [
                    "ffmpeg",
                    "-i", str(path),
                    "-c:v", "copy",
                    "-c:a", "aac",
                    "-b:a", "256k",
                    "-y",
                    str(temp_path),
                ]
                result = subprocess.run(
                    cmd, capture_output=True, text=True,
                    errors="replace", timeout=7200,
                )
                if result.returncode != 0:
                    msg = result.stderr.strip()[:500] or "(no stderr)"
                    _logger.warning(
                        "ffmpeg failed for media %d (%s) exit %d: %s",
                        mf.id, path.name, result.returncode,
                        result.stderr.strip()[-500:],
                    )
                    errors.append(
                        f"Media {mf.id} ({path.name}): ffmpeg error — {msg}",
                    )
                    temp_path.unlink(missing_ok=True)
                    with _transcode_lock:
                        progress[idx].status = "error"
                        progress[idx].error = msg
                    continue

                # Place transcoded file alongside original with .tr suffix
                tr_mkv = path.parent / f"{path.stem}.tr{path.suffix}"
                temp_path.rename(tr_mkv)
                mf.file_path = str(tr_mkv)
                mf.audio_codec = "aac"
                db.commit()
                _logger.info(
                    "Transcoded AC3→AAC for media %d: %s", mf.id, tr_mkv.name,
                )
                transcoded += 1
                consecutive_timeouts = 0

                # ── Step 2: MKV→MP4 web-optimise ──
                with _transcode_lock:
                    progress[idx].status = "optimizing"
                tr_mp4 = path.parent / f"{path.stem}.tr.mp4"
                try:
                    opt_cmd = [
                        "ffmpeg",
                        "-i", str(tr_mkv),
                        "-c", "copy",
                        "-movflags", "+faststart",
                        "-y",
                        str(tr_mp4),
                    ]
                    opt_result = subprocess.run(
                        opt_cmd, capture_output=True, text=True,
                        errors="replace", timeout=7200,
                    )
                    if opt_result.returncode != 0:
                        msg = (opt_result.stderr.strip()[:500]
                               or "(no stderr)")
                        _logger.warning(
                            "Web-optimise remux failed for %s: %s",
                            tr_mkv.name, msg,
                        )
                        errors.append(
                            f"Media {mf.id} ({path.name}):"
                            f" web-optimise remux error — {msg}",
                        )
                        # Keep .tr.mkv as fallback — already committed above
                        with _transcode_lock:
                            progress[idx].status = "completed"
                            progress[idx].error = (
                                "transcode ok, web-optimise failed"
                            )
                    else:
                        tr_mkv.unlink(missing_ok=True)
                        mf.file_path = str(tr_mp4)
                        db.commit()
                        _logger.info(
                            "Web-optimised MP4 for media %d: %s",
                            mf.id, tr_mp4.name,
                        )
                        web_optimized += 1
                        with _transcode_lock:
                            progress[idx].status = "completed"
                except subprocess.TimeoutExpired:
                    _logger.warning(
                        "Web-optimise timed out for %s, keeping .tr.mkv",
                        tr_mkv.name,
                    )
                    errors.append(
                        f"Media {mf.id} ({path.name}):"
                        f" web-optimise timed out",
                    )
                    with _transcode_lock:
                        progress[idx].status = "completed"
                        progress[idx].error = (
                            "transcode ok, web-optimise timed out"
                        )
                except Exception as exc:
                    _logger.warning(
                        "Web-optimise exception for %s: %s",
                        tr_mkv.name, exc,
                    )
                    errors.append(
                        f"Media {mf.id} ({path.name}):"
                        f" web-optimise error — {exc}",
                    )
                    tr_mp4.unlink(missing_ok=True)
                    with _transcode_lock:
                        progress[idx].status = "completed"
                        progress[idx].error = (
                            "transcode ok, web-optimise failed"
                        )
            except subprocess.TimeoutExpired:
                errors.append(f"Media {mf.id} ({path.name}): ffmpeg timed out")
                temp_path.unlink(missing_ok=True)
                with _transcode_lock:
                    progress[idx].status = "error"
                    progress[idx].error = "ffmpeg timed out"
                consecutive_timeouts += 1
                if consecutive_timeouts >= 3:
                    _logger.warning(
                        "Transcode job %d aborted — %d consecutive timeouts",
                        job_id, consecutive_timeouts,
                    )
                    break
            except Exception as exc:
                errors.append(f"Media {mf.id} ({path.name}): {exc}")
                temp_path.unlink(missing_ok=True)
                with _transcode_lock:
                    progress[idx].status = "error"
                    progress[idx].error = str(exc)

        db.commit()
        aborted = consecutive_timeouts >= 3
        if aborted:
            raise RuntimeError(
                f"Stopped after {consecutive_timeouts} consecutive timeouts"
            )
        return {
            "total": total,
            "transcoded": transcoded,
            "web_optimized": web_optimized,
            "skipped": skipped,
            "error_count": len(errors),
            "errors": errors,
        }
    except Exception:
        db.rollback()
        raise
    finally:
        if close:
            db.close()
