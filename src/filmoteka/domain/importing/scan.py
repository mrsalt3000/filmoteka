"""Scan downloads directory for importable video files."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from sqlalchemy.orm import Session

from filmoteka.domain.importing.models import (
    CANDIDATE_ERROR,
    CANDIDATE_PENDING,
    CANDIDATE_PROBED,
    ImportCandidate,
    ImportRun,
)
from filmoteka.infrastructure.library_config import LibraryConfig
from filmoteka.infrastructure.media_probe import (
    MediaProbeError,
    probe_media,
)

_logger = logging.getLogger(__name__)


def scan_downloads(
    config: LibraryConfig,
    db: Session,
    on_file: Callable[[str], None] | None = None,
) -> ImportRun:
    """Scan ``config.paths.target_root`` and create an ``ImportRun``.

    Files are indexed in-place — no file copying occurs during import.
    Idempotent: files that already have an ``ImportCandidate`` with a
    non-error status are not duplicated.  Unfinished candidates
    (``pending``/``probed``) whose files still exist are resumed by
    re-attaching them to the new run, so an interrupted probe/bridge
    continues on the next scan instead of being skipped forever.
    Candidates with ``error`` status are re-created as before.

    If *on_file* is provided, it is called with the path of every entry
    visited during the directory walk (used for scan progress display).

    Returns a persisted ``ImportRun`` with file_count set to the number of
    candidates in the run (resumed + newly created).
    """
    root = config.paths.target_root
    extensions = config.import_.extensions

    if not root.is_dir():
        raise NotADirectoryError(
            f"Downloads root does not exist or is not a directory: {root}"
        )

    run = ImportRun(status="running")
    db.add(run)
    db.flush()  # get an id

    files = _collect_files(root, extensions, on_file=on_file)
    existing = _existing_candidate_paths(db, root, skip_status=CANDIDATE_ERROR)
    new_files = [f for f in files if str(f) not in existing]

    # Resume unfinished candidates whose files still exist under root.
    # Re-attaching them to the new run avoids duplicate candidate rows and
    # ensures the next pipeline pass probes/bridges the remaining files.
    file_paths = {str(f) for f in files}
    resumable = [
        c
        for c in db.query(ImportCandidate)
        .filter(
            ImportCandidate.file_path.startswith(str(root)),
            ImportCandidate.status.in_([CANDIDATE_PENDING, CANDIDATE_PROBED]),
        )
        .all()
        if c.file_path in file_paths
    ]
    for candidate in resumable:
        candidate.import_run_id = run.id

    # Enforce max file size
    max_bytes = config.import_.max_file_size_gb * 1024**3
    oversized = [f for f in new_files if f.stat().st_size > max_bytes]
    for f in oversized:
        _logger.warning("Skipping oversized file (%d GB > %d GB): %s",
                        f.stat().st_size / 1024**3,
                        config.import_.max_file_size_gb, f)
    filtered = [f for f in new_files if f.stat().st_size <= max_bytes]

    candidates = [
        ImportCandidate(
            import_run_id=run.id,
            file_path=str(f),
            size=f.stat().st_size,
            status=CANDIDATE_PENDING,
        )
        for f in filtered
    ]
    db.add_all(candidates)
    run.file_count = len(resumable) + len(filtered)
    run.finished_at = datetime.now()
    run.status = "completed"
    db.flush()

    return run


def _existing_candidate_paths(
    db: Session,
    root: Path,
    skip_status: str | None = None,
) -> set[str]:
    """Return file paths from the DB that are under *root*.

    If *skip_status* is set, candidates with that status are excluded from
    the result (so they can be re-scanned).
    """
    query = db.query(ImportCandidate.file_path).filter(
        ImportCandidate.file_path.startswith(str(root))
    )
    if skip_status:
        query = query.filter(ImportCandidate.status != skip_status)
    return {row[0] for row in query.all()}


def probe_candidates(
    candidates: list[ImportCandidate],
    db: Session,
    should_stop_fn: Callable[[], bool] | None = None,
    on_progress: Callable[[int, str | None], None] | None = None,
) -> bool:
    """Run ffprobe on each pending candidate and store results.

    Candidates that probe successfully are set to ``CANDIDATE_PROBED``.
    Candidates that fail get status ``CANDIDATE_ERROR``.

    If *should_stop_fn* is provided, it is called before each candidate;
    returning ``True`` stops the loop early.  *on_progress*, when given, is
    called with ``(processed, current_file)`` before and after each file.

    Returns ``True`` if every candidate was handled, ``False`` if the loop
    stopped early because of *should_stop_fn*.
    """
    total = len(candidates)
    processed = 0
    for candidate in candidates:
        if should_stop_fn is not None and should_stop_fn():
            _logger.info(
                "Probe cancelled — stopping after %d/%d candidates",
                processed, total,
            )
            return False

        if candidate.status != CANDIDATE_PENDING:
            processed += 1
            if on_progress is not None:
                on_progress(processed, None)
            continue

        path = Path(candidate.file_path)
        if on_progress is not None:
            on_progress(processed, str(path))
        try:
            result = probe_media(path)
        except MediaProbeError:
            candidate.status = CANDIDATE_ERROR
            db.flush()
            processed += 1
            if on_progress is not None:
                on_progress(processed, str(path))
            continue

        candidate.probed_at = datetime.now()
        candidate.duration_secs = result.duration_secs
        candidate.width = result.width
        candidate.height = result.height
        candidate.codec = result.codec
        candidate.audio_codec = result.audio_codec
        candidate.audio_count = result.audio_count
        candidate.subtitle_count = result.subtitle_count
        candidate.status = CANDIDATE_PROBED
        db.flush()
        processed += 1
        if on_progress is not None:
            on_progress(processed, str(path))
    return True


def _collect_files(
    root: Path,
    extensions: list[str],
    on_file: Callable[[str], None] | None = None,
) -> list[Path]:
    """Recursively collect files under *root* whose suffix is in *extensions*.

    Directories named ``transcoded`` and files with a ``.tr`` component
    before the real extension (e.g. ``movie.tr.mkv``) are skipped —
    they contain previously transcoded media and must not be re-imported.

    If *on_file* is provided, it is called with every visited path.
    """
    ext_set = {e.lower() for e in extensions}
    collected: list[Path] = []
    for p in root.rglob("*"):
        if on_file is not None:
            on_file(str(p))
        if (
            p.is_file()
            and p.suffix.lower() in ext_set
            and "transcoded" not in p.relative_to(root).parts
            and ".tr" not in p.suffixes[:-1]
            and ".ac3fix" not in p.suffixes[:-1]
        ):
            collected.append(p)
    collected.sort()
    return collected
