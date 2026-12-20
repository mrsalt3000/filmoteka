"""Background job runner — lightweight threading-based job queue."""

from __future__ import annotations

import contextlib
import threading
from collections.abc import Callable
from datetime import datetime

from filmoteka.domain.tasks.models import (
    JOB_CANCELLED,
    JOB_COMPLETED,
    JOB_FAILED,
    JOB_PENDING,
    JOB_RUNNING,
    BackgroundJob,
)
from filmoteka.infrastructure.database import SessionLocal
from filmoteka.infrastructure.settings import settings

_job_semaphore_lock = threading.Lock()
_job_semaphore: threading.BoundedSemaphore | None = None
_job_semaphore_limit: int | None = None


def get_job_semaphore() -> threading.BoundedSemaphore:
    """Return the process-wide semaphore limiting concurrent background jobs."""
    global _job_semaphore, _job_semaphore_limit  # noqa: PLW0603
    limit = max(1, settings.max_concurrent_jobs)
    with _job_semaphore_lock:
        if _job_semaphore is None or _job_semaphore_limit != limit:
            _job_semaphore = threading.BoundedSemaphore(limit)
            _job_semaphore_limit = limit
        return _job_semaphore


def should_stop(
    job_id: int,
    session_factory: type = SessionLocal,
) -> bool:
    """Check whether a background job has been requested to stop.

    Opens a fresh DB session, fetches the job, and returns ``True``
    if ``cancel_requested`` is set or the status is ``cancelled``.
    Worker functions with a processing loop should call this after
    each iteration to support early termination.
    """
    db = session_factory()
    try:
        job = db.get(BackgroundJob, job_id)
        return job is not None and (
            job.cancel_requested or job.status == JOB_CANCELLED
        )
    finally:
        db.close()


def run_background_job(
    job_type: str,
    fn: Callable[..., dict | None],
    *args: object,
    session_factory: type = SessionLocal,
    on_job_created: Callable[[int], None] | None = None,
    on_job_finished: Callable[[int], None] | None = None,
    **kwargs: object,
) -> BackgroundJob:
    """Create a ``BackgroundJob`` record and run *fn* in a daemon thread.

    The job status is updated as the function progresses:
    ``pending`` → ``running`` → ``completed`` / ``failed`` / ``cancelled``.

    If the job is cancelled (via ``cancel_requested``) while *fn* runs,
    *fn* is responsible for checking ``should_stop()`` and returning
    early.  After *fn* returns, ``_run`` checks ``cancel_requested``
    and honours the ``cancelled`` status instead of overwriting it.

    *session_factory* is used to create DB sessions (default ``SessionLocal``).
    *on_job_created*, when provided, is called with the new job id before the
    worker thread is started (so callers can register job-scoped state).

    Returns the job record (already flushed to DB).
    """
    db = session_factory()
    try:
        job = BackgroundJob(type=job_type, status=JOB_PENDING)
        db.add(job)
        db.commit()
        db.refresh(job)
        job_id = job.id
    finally:
        db.close()

    if on_job_created is not None:
        on_job_created(job_id)

    def _run() -> None:
        semaphore = get_job_semaphore()
        semaphore.acquire()
        job_db = None
        try:
            job_db = session_factory()
            # A job cancelled while waiting for a slot must not start.
            j = job_db.get(BackgroundJob, job_id)
            if j is not None and (j.cancel_requested or j.status == JOB_CANCELLED):
                j.status = JOB_CANCELLED
                j.completed_at = datetime.now()
                job_db.commit()
                return

            # Mark as running only once a concurrency slot is acquired.
            if j is not None:
                j.status = JOB_RUNNING
                j.started_at = datetime.now()
                job_db.commit()

            # Execute the function
            result = fn(*args, **kwargs)

            # Check if cancelled was requested while fn was running
            j = job_db.get(BackgroundJob, job_id)
            if j is not None:
                if j.cancel_requested or j.status == JOB_CANCELLED:
                    j.status = JOB_CANCELLED
                    j.completed_at = datetime.now()
                    j.result = result
                    job_db.commit()
                else:
                    j.status = JOB_COMPLETED
                    j.completed_at = datetime.now()
                    j.result = result
                    job_db.commit()
        except Exception as exc:
            if job_db is not None:
                job_db.rollback()
                j = job_db.get(BackgroundJob, job_id)
                if j is not None and not j.cancel_requested:
                    j.status = JOB_FAILED
                    j.completed_at = datetime.now()
                    j.error = str(exc)
                    job_db.commit()
        finally:
            if job_db is not None:
                job_db.close()
            if on_job_finished is not None:
                with contextlib.suppress(
                    Exception
                ):  # cleanup must never leak the semaphore slot
                    on_job_finished(job_id)
            semaphore.release()

    threading.Thread(target=_run, daemon=True).start()
    return job
