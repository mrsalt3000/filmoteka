"""Unit tests for import progress calculation and formatting."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

from filmoteka.domain.importing.models import (
    CANDIDATE_PENDING,
    CANDIDATE_PROBED,
    ImportCandidate,
)
from filmoteka.domain.importing.progress import (
    PHASE_BRIDGE,
    PHASE_PROBE,
    PHASE_SCAN,
    ImportProgress,
    compute_percent,
    format_progress,
)
from filmoteka.domain.importing.scan import probe_candidates
from filmoteka.infrastructure.media_probe import MediaProbeResult


class TestComputePercent:
    """compute_percent — floor-based percentage without division by zero."""

    def test_zero_total_not_completed(self) -> None:
        assert compute_percent(0, 0) == 0

    def test_zero_total_completed(self) -> None:
        assert compute_percent(0, 0, completed=True) == 100

    def test_zero_percent(self) -> None:
        assert compute_percent(0, 10) == 0

    def test_fifty_percent(self) -> None:
        assert compute_percent(5, 10) == 50

    def test_hundred_percent(self) -> None:
        assert compute_percent(10, 10) == 100

    def test_99_9_percent_is_floored_to_99(self) -> None:
        assert compute_percent(999, 1000) == 99

    def test_clamped_to_range(self) -> None:
        assert compute_percent(11, 10) == 100
        assert compute_percent(-1, 10) == 0


class TestImportProgress:
    """ImportProgress — phase transitions and a monotone unified scale."""

    def test_initial_state(self) -> None:
        progress = ImportProgress()
        snap = progress.snapshot()
        assert snap["current_phase"] == PHASE_SCAN
        assert snap["total_files"] == 0
        assert snap["processed_files"] == 0
        assert snap["current_file"] is None
        assert snap["percent"] == 0

    def test_scan_phase_shows_current_file_without_percent(self) -> None:
        progress = ImportProgress()
        progress.start_scan()
        progress.scan_file("/media/library/A/B.mkv")
        snap = progress.snapshot()
        assert snap["current_phase"] == PHASE_SCAN
        assert snap["current_file"] == "/media/library/A/B.mkv"
        assert snap["total_files"] == 0
        assert snap["percent"] == 0

    def test_zero_files_completes_at_100(self) -> None:
        progress = ImportProgress()
        progress.start_scan()
        progress.scan_finished(0)
        assert progress.snapshot()["percent"] == 0
        progress.finish(completed=True)
        snap = progress.snapshot()
        assert snap["total_files"] == 0
        assert snap["processed_files"] == 0
        assert snap["percent"] == 100

    def test_probe_then_bridge_is_monotone(self) -> None:
        progress = ImportProgress()
        progress.start_scan()
        progress.scan_finished(4)
        assert progress.snapshot()["percent"] == 0

        progress.start_probe(4)
        percents = [int(progress.snapshot()["percent"])]
        for i in range(1, 5):
            progress.probe_progress(i, f"/media/{i}.mkv")
            percents.append(int(progress.snapshot()["percent"]))
        # Half of the unified scale is used by probe.
        assert percents[-1] == 50

        progress.start_bridge(4)
        percents.append(int(progress.snapshot()["percent"]))
        for _ in range(4):
            progress.advance_bridge()
            percents.append(int(progress.snapshot()["percent"]))

        assert percents == sorted(percents)
        assert percents[-1] == 100
        progress.finish(completed=True)
        assert progress.snapshot()["percent"] == 100

    def test_probe_progress_counters(self) -> None:
        progress = ImportProgress()
        progress.start_scan()
        progress.scan_finished(10)
        progress.start_probe(10)
        progress.probe_progress(3, "/media/third.mkv")
        snap = progress.snapshot()
        assert snap["current_phase"] == PHASE_PROBE
        assert snap["total_files"] == 10
        assert snap["processed_files"] == 3
        assert snap["current_file"] == "/media/third.mkv"
        assert snap["percent"] == 15  # 3 of 20 units

    def test_bridge_with_fewer_files_keeps_monotone_scale(self) -> None:
        progress = ImportProgress()
        progress.start_scan()
        progress.scan_finished(4)
        progress.start_probe(4)
        progress.probe_progress(4, None)
        before_bridge = int(progress.snapshot()["percent"])
        assert before_bridge == 50

        progress.start_bridge(2)
        at_bridge_start = int(progress.snapshot()["percent"])
        assert at_bridge_start >= before_bridge  # 4 of 6 units -> 66
        assert at_bridge_start == 66
        progress.advance_bridge()
        assert int(progress.snapshot()["percent"]) == 83
        progress.advance_bridge()
        assert int(progress.snapshot()["percent"]) == 100
        progress.finish(completed=True)
        assert progress.snapshot()["percent"] == 100

    def test_bridge_without_probe(self) -> None:
        progress = ImportProgress()
        progress.start_scan()
        progress.scan_finished(3)
        progress.start_bridge(3)
        assert progress.snapshot()["percent"] == 0
        progress.advance_bridge()
        snap = progress.snapshot()
        assert snap["current_phase"] == PHASE_BRIDGE
        assert snap["processed_files"] == 1
        assert snap["total_files"] == 3
        assert snap["percent"] == 33
        progress.advance_bridge()
        progress.advance_bridge()
        assert progress.snapshot()["percent"] == 100

    def test_cancelled_keeps_actual_progress(self) -> None:
        progress = ImportProgress()
        progress.start_scan()
        progress.scan_finished(4)
        progress.start_probe(4)
        progress.probe_progress(1, "/media/first.mkv")
        progress.finish(completed=False)
        snap = progress.snapshot()
        assert snap["current_phase"] == PHASE_PROBE
        assert snap["processed_files"] == 1
        assert snap["total_files"] == 4
        assert snap["percent"] == 12  # 1 of 8 units, not 100
        assert snap["current_file"] is None

    def test_percent_never_decreases(self) -> None:
        progress = ImportProgress()
        progress.start_scan()
        progress.scan_finished(100)
        progress.start_probe(100)
        history = [int(progress.snapshot()["percent"])]
        for i in range(0, 101, 10):
            progress.probe_progress(i, None)
            history.append(int(progress.snapshot()["percent"]))
        progress.start_bridge(100)
        history.append(int(progress.snapshot()["percent"]))
        for _ in range(100):
            progress.advance_bridge()
            history.append(int(progress.snapshot()["percent"]))
        assert history == sorted(history)
        assert history[-1] == 100


class TestFormatProgress:
    """format_progress — readable one-line output without NaN."""

    def test_zero_total_scan_has_no_nan(self) -> None:
        text = format_progress({
            "current_phase": PHASE_SCAN,
            "total_files": 0,
            "processed_files": 0,
            "current_file": "/media/library/file.mkv",
            "percent": 0,
        })
        assert "scan" in text
        assert "поиск файлов" in text
        assert "0%" in text
        assert "NaN" not in text
        assert "file.mkv" in text

    def test_probe_line_uses_n_of_m(self) -> None:
        text = format_progress({
            "current_phase": PHASE_PROBE,
            "total_files": 10,
            "processed_files": 3,
            "current_file": "D:\\Filmoteka\\Test.Movie.2020.mkv",
            "percent": 15,
        })
        assert text == "probe · 3 из 10 · 15% · Test.Movie.2020.mkv"

    def test_99_percent_is_not_shown_as_100(self) -> None:
        text = format_progress({
            "current_phase": PHASE_BRIDGE,
            "total_files": 1000,
            "processed_files": 999,
            "current_file": None,
            "percent": compute_percent(999, 1000),
        })
        assert "99%" in text
        assert "100%" not in text

    def test_completed_100_percent(self) -> None:
        text = format_progress({
            "current_phase": PHASE_BRIDGE,
            "total_files": 4,
            "processed_files": 4,
            "current_file": None,
            "percent": 100,
        })
        assert text == "bridge · 4 из 4 · 100%"


class TestProbeCancellation:
    """probe_candidates — optional should_stop_fn and on_progress."""

    def test_stops_between_candidates_and_reports_progress(self) -> None:
        def make(status: str = CANDIDATE_PENDING) -> ImportCandidate:
            return ImportCandidate(
                import_run_id=1,
                file_path="/tmp/a.mkv",
                size=1000,
                status=status,
            )

        c1 = make()
        c2 = make()
        db = MagicMock()
        calls: list[tuple[int, str | None]] = []
        stop_calls = {"n": 0}

        def should_stop() -> bool:
            stop_calls["n"] += 1
            return stop_calls["n"] >= 2

        result = MediaProbeResult(
            duration_secs=1.0,
            width=32,
            height=24,
            codec="h264",
            audio_codec="aac",
            audio_count=1,
            subtitle_count=0,
        )
        with patch(
            "filmoteka.domain.importing.scan.probe_media",
            return_value=result,
        ):
            completed = probe_candidates(
                [c1, c2],
                db,
                should_stop_fn=should_stop,
                on_progress=lambda processed, current: calls.append((processed, current)),
            )

        assert completed is False
        assert c1.status == CANDIDATE_PROBED
        assert c2.status == CANDIDATE_PENDING
        # start of c1, end of c1, then stop before c2
        assert calls == [(0, "/tmp/a.mkv"), (1, "/tmp/a.mkv")]
        assert stop_calls["n"] == 2

    def test_returns_true_when_all_processed(self) -> None:
        c1 = ImportCandidate(
            import_run_id=1, file_path="/tmp/a.mkv", size=10, status=CANDIDATE_PENDING
        )
        result = MediaProbeResult(
            duration_secs=1.0,
            width=32,
            height=24,
            codec="h264",
            audio_codec="aac",
            audio_count=1,
            subtitle_count=0,
        )
        with patch(
            "filmoteka.domain.importing.scan.probe_media",
            return_value=result,
        ):
            completed = probe_candidates([c1], MagicMock(), should_stop_fn=lambda: False)
        assert completed is True
        assert Path(c1.file_path).name == "a.mkv"
        assert c1.status == CANDIDATE_PROBED
