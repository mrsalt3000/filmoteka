"""Integration tests for import pipeline progress, cancellation and commits."""

from __future__ import annotations

import subprocess
from collections.abc import Generator
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy.orm import Session

from filmoteka.domain.catalog.models import Film, MediaFile
from filmoteka.domain.importing.models import (
    CANDIDATE_IMPORTED,
    CANDIDATE_PENDING,
    CANDIDATE_PROBED,
    ImportCandidate,
)
from filmoteka.domain.importing.pipeline import run_import
from filmoteka.domain.importing.progress import ImportProgress
from filmoteka.infrastructure.library_config import LibraryConfig
from filmoteka.infrastructure.settings import settings

pytestmark = pytest.mark.integration


def _make_config(root: Path) -> LibraryConfig:
    return LibraryConfig.model_validate({
        "paths": {
            "downloads_root": str(root),
            "target_root": str(root),
        },
        "import": {"extensions": [".mp4", ".mkv"], "max_file_size_gb": 50},
        "organization": "by_year",
    })


def _make_test_video(path: Path) -> None:
    """Generate a tiny valid MP4 with one video + one audio stream."""
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f", "lavfi",
            "-i", "testsrc=duration=1:size=32x24:rate=1",
            "-f", "lavfi",
            "-i", "anullsrc=r=44100:cl=mono",
            "-shortest",
            "-c:v", "libx264",
            "-c:a", "aac",
            "-pix_fmt", "yuv420p",
            str(path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )


@pytest.fixture(autouse=True)
def _no_external_metadata_apis() -> Generator[None, None, None]:
    """Keep import tests offline regardless of keys in .env."""
    with patch.object(settings, "omdb_api_key", None), patch.object(
        settings, "deepseek_api_key", None
    ):
        yield


class TestImportPipelineProgress:
    """run_import progress reporting and intermediate commits."""

    def test_full_pipeline_progress_completes_at_100(
        self, db_session: Session, tmp_path: Path
    ) -> None:
        root = tmp_path
        _make_test_video(root / "Alpha.2001.1080p.mkv")
        _make_test_video(root / "Beta.2002.720p.mkv")
        config = _make_config(root)

        progress = ImportProgress()
        commits = {"n": 0}
        real_commit = db_session.commit

        def counting_commit() -> None:
            commits["n"] += 1
            real_commit()

        with patch.object(db_session, "commit", side_effect=counting_commit):
            report = run_import(config, db_session, progress=progress)

        assert report.files_found == 2
        assert report.files_probed == 2
        assert report.files_indexed == 2
        assert report.errors == []
        # scan commit, probe commit, final commit
        assert commits["n"] >= 3

        snap = progress.snapshot()
        assert snap["current_phase"] == "bridge"
        assert snap["total_files"] == 2
        assert snap["processed_files"] == 2
        assert snap["percent"] == 100
        assert snap["current_file"] is None

        candidates = (
            db_session.query(ImportCandidate)
            .filter(ImportCandidate.file_path.startswith(str(root)))
            .all()
        )
        assert len(candidates) == 2
        assert all(c.status == CANDIDATE_IMPORTED for c in candidates)
        assert (
            db_session.query(Film)
            .filter(Film.title.in_(["Alpha", "Beta"]))
            .count()
            == 2
        )
        assert (
            db_session.query(MediaFile)
            .filter(MediaFile.file_path.startswith(str(root)))
            .count()
            == 2
        )

    def test_cancel_during_probe_stops_and_keeps_actual_progress(
        self, db_session: Session, tmp_path: Path
    ) -> None:
        root = tmp_path
        _make_test_video(root / "Gamma.2003.1080p.mkv")
        _make_test_video(root / "Delta.2004.720p.mkv")
        config = _make_config(root)

        progress = ImportProgress()
        stop_calls = {"n": 0}

        def should_stop() -> bool:
            stop_calls["n"] += 1
            return stop_calls["n"] >= 2

        commits = {"n": 0}
        real_commit = db_session.commit

        def counting_commit() -> None:
            commits["n"] += 1
            real_commit()

        with patch.object(db_session, "commit", side_effect=counting_commit):
            report = run_import(
                config,
                db_session,
                should_stop_fn=should_stop,
                progress=progress,
            )

        assert report.files_found == 2
        assert report.files_probed == 1
        assert report.files_indexed == 0
        # scan commit + probe commit; bridge skipped after cancellation
        assert commits["n"] >= 2

        snap = progress.snapshot()
        assert snap["current_phase"] == "probe"
        assert snap["total_files"] == 2
        assert snap["processed_files"] == 1
        assert snap["percent"] == 25
        assert snap["current_file"] is None

        candidates = (
            db_session.query(ImportCandidate)
            .filter(ImportCandidate.file_path.startswith(str(root)))
            .order_by(ImportCandidate.id)
            .all()
        )
        assert len(candidates) == 2
        assert candidates[0].status == CANDIDATE_PROBED
        assert candidates[1].status == CANDIDATE_PENDING
        assert (
            db_session.query(Film)
            .filter(Film.title.in_(["Gamma", "Delta"]))
            .count()
            == 0
        )
        assert (
            db_session.query(MediaFile)
            .filter(MediaFile.file_path.startswith(str(root)))
            .count()
            == 0
        )

    def test_cancel_during_bridge_stops_and_keeps_actual_progress(
        self, db_session: Session, tmp_path: Path
    ) -> None:
        root = tmp_path
        _make_test_video(root / "Epsilon.2005.1080p.mkv")
        _make_test_video(root / "Zeta.2006.720p.mkv")
        config = _make_config(root)

        progress = ImportProgress()
        stop_calls = {"n": 0}

        def should_stop() -> bool:
            stop_calls["n"] += 1
            return stop_calls["n"] >= 4

        report = run_import(
            config,
            db_session,
            should_stop_fn=should_stop,
            progress=progress,
        )

        assert report.files_found == 2
        assert report.files_probed == 2
        assert report.files_indexed == 1

        snap = progress.snapshot()
        assert snap["current_phase"] == "bridge"
        assert snap["total_files"] == 2
        assert snap["processed_files"] == 1
        assert snap["percent"] == 75
        assert snap["current_file"] is None

        candidates = (
            db_session.query(ImportCandidate)
            .filter(ImportCandidate.file_path.startswith(str(root)))
            .order_by(ImportCandidate.id)
            .all()
        )
        statuses = sorted(c.status for c in candidates)
        assert statuses == sorted([CANDIDATE_IMPORTED, CANDIDATE_PROBED])
        assert (
            db_session.query(Film)
            .filter(Film.title.in_(["Epsilon", "Zeta"]))
            .count()
            == 1
        )
        assert (
            db_session.query(MediaFile)
            .filter(MediaFile.file_path.startswith(str(root)))
            .count()
            == 1
        )

    def test_rescan_after_probe_cancel_resumes_remaining_files(
        self, db_session: Session, tmp_path: Path
    ) -> None:
        root = tmp_path
        _make_test_video(root / "Gamma.2003.1080p.mkv")
        _make_test_video(root / "Delta.2004.720p.mkv")
        config = _make_config(root)

        # First run cancelled during probe: one probed, one pending.
        stop_calls = {"n": 0}

        def should_stop() -> bool:
            stop_calls["n"] += 1
            return stop_calls["n"] >= 2

        r1 = run_import(config, db_session, should_stop_fn=should_stop)
        assert r1.files_found == 2
        assert r1.files_probed == 1
        assert r1.files_indexed == 0

        first_pass = (
            db_session.query(ImportCandidate)
            .filter(ImportCandidate.file_path.startswith(str(root)))
            .order_by(ImportCandidate.id)
            .all()
        )
        assert len(first_pass) == 2
        assert [c.status for c in first_pass] == [
            CANDIDATE_PROBED,
            CANDIDATE_PENDING,
        ]

        # Second run without cancellation resumes both candidates.
        p2 = ImportProgress()
        r2 = run_import(config, db_session, progress=p2)
        assert r2.files_found == 2
        assert r2.files_probed == 2
        assert r2.files_indexed == 2
        assert r2.errors == []
        snap = p2.snapshot()
        assert snap["total_files"] == 2
        assert snap["processed_files"] == 2
        assert snap["percent"] == 100

        candidates = (
            db_session.query(ImportCandidate)
            .filter(ImportCandidate.file_path.startswith(str(root)))
            .order_by(ImportCandidate.id)
            .all()
        )
        assert len(candidates) == 2  # no duplicate candidate rows
        assert all(c.status == CANDIDATE_IMPORTED for c in candidates)
        assert len({c.import_run_id for c in candidates}) == 1
        assert (
            db_session.query(Film)
            .filter(Film.title.in_(["Gamma", "Delta"]))
            .count()
            == 2
        )
        assert (
            db_session.query(MediaFile)
            .filter(MediaFile.file_path.startswith(str(root)))
            .count()
            == 2
        )

    def test_rescan_after_bridge_cancel_resumes_only_unfinished(
        self, db_session: Session, tmp_path: Path
    ) -> None:
        root = tmp_path
        _make_test_video(root / "Epsilon.2005.1080p.mkv")
        _make_test_video(root / "Zeta.2006.720p.mkv")
        config = _make_config(root)

        # Probe calls should_stop twice per candidate (start check), then the
        # bridge loop calls it before each candidate: stop before the second.
        stop_calls = {"n": 0}

        def should_stop() -> bool:
            stop_calls["n"] += 1
            return stop_calls["n"] >= 4

        r1 = run_import(config, db_session, should_stop_fn=should_stop)
        assert r1.files_found == 2
        assert r1.files_indexed == 1

        # Second run resumes only the unfinished (probed) candidate.
        r2 = run_import(config, db_session)
        assert r2.files_found == 1
        assert r2.files_probed == 1
        assert r2.files_indexed == 1
        assert r2.errors == []

        candidates = (
            db_session.query(ImportCandidate)
            .filter(ImportCandidate.file_path.startswith(str(root)))
            .all()
        )
        assert len(candidates) == 2
        assert all(c.status == CANDIDATE_IMPORTED for c in candidates)
        assert (
            db_session.query(Film)
            .filter(Film.title.in_(["Epsilon", "Zeta"]))
            .count()
            == 2
        )
        assert (
            db_session.query(MediaFile)
            .filter(MediaFile.file_path.startswith(str(root)))
            .count()
            == 2
        )

    def test_repeat_scan_is_idempotent_and_zero_total_reaches_100(
        self, db_session: Session, tmp_path: Path
    ) -> None:
        root = tmp_path
        _make_test_video(root / "Eta.2007.1080p.mkv")
        config = _make_config(root)

        p1 = ImportProgress()
        r1 = run_import(config, db_session, progress=p1)
        assert r1.files_found == 1
        assert r1.files_indexed == 1
        assert p1.snapshot()["total_files"] == 1
        assert p1.snapshot()["percent"] == 100

        p2 = ImportProgress()
        r2 = run_import(config, db_session, progress=p2)
        assert r2.files_found == 0
        assert r2.files_indexed == 0
        snap2 = p2.snapshot()
        assert snap2["total_files"] == 0
        assert snap2["processed_files"] == 0
        assert snap2["percent"] == 100

        assert (
            db_session.query(Film).filter(Film.title == "Eta").count() == 1
        )
        assert (
            db_session.query(MediaFile)
            .filter(MediaFile.file_path.startswith(str(root)))
            .count()
            == 1
        )
