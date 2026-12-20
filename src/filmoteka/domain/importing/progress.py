"""Import pipeline progress tracking.

Work is measured on a single monotone scale across three phases:

* ``scan``   — directory walk; the total file count is not known yet, so the
  percentage stays at 0 and ``total_files`` is 0.
* ``probe``  — ``ffprobe`` runs on every candidate; one unit per file.
* ``bridge`` — catalog bridging; one unit per file that needs bridging.

Once the scan finished with ``M`` candidates, the ``probe`` phase has ``M``
units and the ``bridge`` phase has ``len(to_bridge)`` units (typically also
``M``).  The percentage is ``floor(100 * units_done / units_total)`` so it
never goes backwards between phases and only reaches 100 when the work is
actually finished.

``processed_files`` / ``total_files`` are the per-phase file counters shown
in the UI (``probed of M`` during probe, ``bridged of M`` during bridge).
"""

from __future__ import annotations

import threading
from collections.abc import Mapping

PHASE_SCAN = "scan"
PHASE_PROBE = "probe"
PHASE_BRIDGE = "bridge"


def compute_percent(processed: int, total: int, *, completed: bool = False) -> int:
    """Return ``floor(100 * processed / total)`` clamped to ``0..100``.

    ``total <= 0`` (nothing to process yet) yields 0, or 100 when
    *completed* is true.  The result is floored, never rounded up, so
    999/1000 is 99 and does not show 100% before completion.
    """
    if completed:
        return 100
    if total <= 0 or processed <= 0:
        return 0
    return max(0, min(100, (100 * processed) // total))


class ImportProgress:
    """Thread-safe progress state for a single import job."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._phase = PHASE_SCAN
        self._total_files = 0
        self._processed_files = 0
        self._current_file: str | None = None
        self._probe_ran = False
        self._probe_total = 0
        self._probe_done = 0
        self._bridge_total = 0
        self._bridge_done = 0
        self._units_done = 0
        self._units_total = 0
        self._percent = 0
        self._finished = False

    def start_scan(self) -> None:
        """Reset state and enter the directory-scan phase."""
        with self._lock:
            self._phase = PHASE_SCAN
            self._total_files = 0
            self._processed_files = 0
            self._current_file = None
            self._probe_ran = False
            self._probe_total = 0
            self._probe_done = 0
            self._bridge_total = 0
            self._bridge_done = 0
            self._units_done = 0
            self._units_total = 0
            self._percent = 0
            self._finished = False

    def scan_file(self, path: str) -> None:
        """Record the path currently being visited by the directory walk."""
        with self._lock:
            if self._finished:
                return
            self._current_file = path

    def scan_finished(self, total_files: int) -> None:
        """Store the number of files discovered by the scan."""
        with self._lock:
            self._phase = PHASE_SCAN
            self._total_files = max(0, total_files)
            self._processed_files = 0
            self._current_file = None
            self._units_done = 0
            self._units_total = 0
            self._recompute_locked()

    def start_probe(self, total_files: int) -> None:
        """Enter the probe phase for *total_files* candidates."""
        with self._lock:
            self._phase = PHASE_PROBE
            self._probe_ran = True
            self._probe_total = max(0, total_files)
            self._total_files = self._probe_total
            self._probe_done = 0
            self._processed_files = 0
            self._current_file = None
            # Probe and bridge each contribute one unit per file.
            self._units_done = 0
            self._units_total = 2 * self._probe_total
            self._recompute_locked()

    def probe_progress(self, processed: int, current_file: str | None) -> None:
        """Report probe progress: *processed* files handled so far."""
        with self._lock:
            if self._finished:
                return
            self._phase = PHASE_PROBE
            clamped = max(0, min(processed, self._probe_total))
            self._probe_done = max(self._probe_done, clamped)
            self._processed_files = self._probe_done
            self._current_file = current_file
            self._units_done = self._probe_done
            self._units_total = 2 * self._probe_total
            self._recompute_locked()

    def start_bridge(self, total_files: int) -> None:
        """Enter the bridge phase for *total_files* candidates."""
        with self._lock:
            self._phase = PHASE_BRIDGE
            self._bridge_total = max(0, total_files)
            self._bridge_done = 0
            self._processed_files = 0
            self._current_file = None
            probe_units = self._probe_total if self._probe_ran else 0
            self._units_done = probe_units
            self._units_total = probe_units + self._bridge_total
            self._recompute_locked()

    def set_current_file(self, path: str | None) -> None:
        """Record the file currently being bridged."""
        with self._lock:
            if self._finished:
                return
            self._current_file = path

    def advance_bridge(self) -> None:
        """Mark one candidate as handled by the bridge phase."""
        with self._lock:
            if self._finished:
                return
            self._phase = PHASE_BRIDGE
            self._bridge_done = min(self._bridge_done + 1, self._bridge_total)
            self._processed_files = self._bridge_done
            probe_units = self._probe_total if self._probe_ran else 0
            self._units_done = probe_units + self._bridge_done
            self._units_total = probe_units + self._bridge_total
            self._recompute_locked()

    def finish(self, *, completed: bool) -> None:
        """Finish the run.

        A normally completed run always reports exactly 100%.  A cancelled
        or failed run keeps the actual percentage reached so far.
        """
        with self._lock:
            self._finished = True
            self._current_file = None
            if completed:
                self._percent = 100
            else:
                self._recompute_locked()

    def snapshot(self) -> dict[str, object]:
        """Return a plain-dict snapshot safe to send over JSON."""
        with self._lock:
            return {
                "total_files": self._total_files,
                "processed_files": self._processed_files,
                "current_phase": self._phase,
                "current_file": self._current_file,
                "percent": self._percent,
            }

    def _recompute_locked(self) -> None:
        raw = compute_percent(self._units_done, self._units_total)
        if raw > self._percent:
            self._percent = raw


def format_progress(progress: Mapping[str, object]) -> str:
    """Format a progress snapshot as a one-line human-readable string.

    Handles an unknown total (``0/0`` during scan) without dividing by zero
    or printing ``NaN``.
    """
    phase = str(progress.get("current_phase") or PHASE_SCAN)
    total = _as_int(progress.get("total_files"))
    processed = _as_int(progress.get("processed_files"))
    percent = _as_int(progress.get("percent"))

    parts = [phase]
    if total > 0:
        parts.append(f"{processed} из {total}")
    elif phase == PHASE_SCAN:
        parts.append("поиск файлов…")
    parts.append(f"{percent}%")

    current = progress.get("current_file")
    if current:
        name = str(current).replace("\\", "/").rsplit("/", 1)[-1]
        if name:
            parts.append(name)
    return " · ".join(parts)


def _as_int(value: object) -> int:
    if isinstance(value, (int, float, str)):
        try:
            return int(value)
        except ValueError:
            return 0
    return 0
