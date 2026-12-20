"""Unit tests for background-job concurrency limiting."""

from __future__ import annotations

import threading
import time
from typing import Any

import pytest

from filmoteka.domain.tasks import worker
from filmoteka.domain.tasks.models import JOB_COMPLETED, BackgroundJob
from filmoteka.infrastructure.settings import settings


class TestJobSemaphore:
    def test_semaphore_follows_max_concurrent_jobs(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "max_concurrent_jobs", 1)
        sem = worker.get_job_semaphore()
        assert sem.acquire(blocking=False)
        assert not sem.acquire(blocking=False)
        sem.release()

        monkeypatch.setattr(settings, "max_concurrent_jobs", 3)
        sem2 = worker.get_job_semaphore()
        assert sem2 is not sem
        acquired = [sem2.acquire(blocking=False) for _ in range(3)]
        assert all(acquired)
        assert not sem2.acquire(blocking=False)
        for _ in range(3):
            sem2.release()


class _Store:
    def __init__(self) -> None:
        self.jobs: dict[int, BackgroundJob] = {}
        self.next_id = 0

    def new_id(self) -> int:
        self.next_id += 1
        return self.next_id


class _FakeSession:
    def __init__(self, store: _Store) -> None:
        self.store = store
        self._new: Any = None

    def add(self, obj: Any) -> None:
        self._new = obj

    def commit(self) -> None:
        if self._new is not None and self._new.id is None:
            self._new.id = self.store.new_id()
            self.store.jobs[self._new.id] = self._new
            self._new = None

    def refresh(self, obj: Any) -> None:
        if obj.id is None:
            obj.id = self.store.new_id()
        self.store.jobs[obj.id] = obj

    def get(self, _model: object, job_id: int) -> BackgroundJob | None:
        return self.store.jobs.get(job_id)

    def close(self) -> None:
        pass

    def rollback(self) -> None:
        pass


class TestRunBackgroundJobConcurrency:
    def test_only_one_job_runs_at_a_time(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "max_concurrent_jobs", 1)
        store = _Store()
        factory = lambda: _FakeSession(store)  # noqa: E731
        started = threading.Event()
        release = threading.Event()
        active = 0
        max_active = 0
        lock = threading.Lock()

        def fn() -> dict[str, str]:
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
            started.set()
            release.wait(timeout=3)
            with lock:
                active -= 1
            return {"ok": "1"}

        worker.run_background_job("test", fn, session_factory=factory)
        assert started.wait(timeout=2)

        second = worker.run_background_job("test", fn, session_factory=factory)
        # Second job has no slot yet and remains pending.
        time.sleep(0.1)
        assert second.status != JOB_COMPLETED
        assert max_active == 1

        release.set()
        deadline = time.time() + 3
        while time.time() < deadline:
            if second.status == JOB_COMPLETED:
                break
            time.sleep(0.02)
        assert second.status == JOB_COMPLETED
        assert max_active == 1

    def test_cancelled_pending_job_never_runs(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from filmoteka.domain.tasks.models import JOB_CANCELLED

        monkeypatch.setattr(settings, "max_concurrent_jobs", 1)
        store = _Store()
        factory = lambda: _FakeSession(store)  # noqa: E731
        started = threading.Event()
        release = threading.Event()
        calls: list[str] = []

        def blocking() -> dict[str, str]:
            calls.append("first")
            started.set()
            release.wait(timeout=3)
            return {"ok": "first"}

        def second_fn() -> dict[str, str]:
            calls.append("second")
            return {"ok": "second"}

        worker.run_background_job(
            "first", blocking, session_factory=factory
        )
        assert started.wait(timeout=2)

        job2 = worker.run_background_job(
            "second", second_fn, session_factory=factory
        )
        # Cancel the job while it is still waiting for a concurrency slot.
        stored2 = store.jobs[job2.id]
        stored2.cancel_requested = True
        stored2.status = JOB_CANCELLED

        time.sleep(0.05)
        release.set()
        deadline = time.time() + 3
        while time.time() < deadline:
            if stored2.completed_at is not None:
                break
            time.sleep(0.02)

        assert calls == ["first"]
        assert stored2.status == JOB_CANCELLED
        assert stored2.completed_at is not None
