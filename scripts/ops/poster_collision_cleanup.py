#!/usr/bin/env python3
"""Find and clean up existing poster_url collisions between differently-named films.

Usage (from the project root, with the project environment):
    .venv/bin/python scripts/ops/poster_collision_cleanup.py            # dry-run
    .venv/bin/python scripts/ops/poster_collision_cleanup.py --apply
    .venv/bin/python scripts/ops/poster_collision_cleanup.py --artifacts-dir data/artifacts

A collision group is a set of films sharing the same non-empty ``poster_url``
where more than one distinct ``canonical_title`` appears (the same
normalisation used for strict OMDB matching: casefold, ``ё -> е``, punctuation
and leading episode numbers).  Legitimate duplicates with the same canonical
title are left untouched.

Dry-run (default) only reads the database and counts local poster files.
``--apply`` writes a CSV audit, clears ``poster_url`` / ``poster_source``, sets
``needs_review = True`` for every film in the conflicting groups and removes
local ``film_<id>.*`` files only after the database transaction has committed.

Run this only after the strict poster matcher (POSTER-014) is deployed;
otherwise the same collisions may be recreated.
"""

from __future__ import annotations

import argparse
import csv
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from sqlalchemy.orm import Session

from filmoteka.domain.catalog.models import Film
from filmoteka.infrastructure.database import SessionLocal
from filmoteka.infrastructure.metadata_providers import canonical_title
from filmoteka.infrastructure.settings import settings

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_ARTIFACTS_DIR = PROJECT_ROOT / "data" / "artifacts"
CSV_COLUMNS = (
    "film_id",
    "title",
    "canonical_title",
    "poster_url",
    "group_size",
    "title_variants",
)
EXAMPLE_LIMIT = 10


@dataclass(frozen=True)
class PosterFilm:
    """One film row participating in poster collision detection."""

    film_id: int
    title: str
    poster_url: str


@dataclass(frozen=True)
class CollisionGroup:
    """Films sharing one poster_url with conflicting canonical titles."""

    poster_url: str
    films: tuple[PosterFilm, ...]
    title_variants: tuple[str, ...]

    @property
    def size(self) -> int:
        return len(self.films)


def find_collisions(rows: Iterable[PosterFilm]) -> list[CollisionGroup]:
    """Group rows by poster_url and return groups with conflicting titles.

    Only non-empty poster_url values are considered.  A group is a collision
    when its films have more than one distinct ``canonical_title``; identical
    titles (including case, punctuation and ``ё`` variants) are legitimate
    duplicates and are not returned.  Groups are sorted by size descending,
    then by poster_url.
    """
    grouped: dict[str, list[PosterFilm]] = {}
    for row in rows:
        url = (row.poster_url or "").strip()
        if not url:
            continue
        grouped.setdefault(url, []).append(row)

    groups: list[CollisionGroup] = []
    for url, films in grouped.items():
        variants = tuple(sorted({canonical_title(film.title) for film in films}))
        if len(variants) <= 1:
            continue
        groups.append(
            CollisionGroup(
                poster_url=url,
                films=tuple(sorted(films, key=lambda film: film.film_id)),
                title_variants=variants,
            )
        )
    groups.sort(key=lambda group: (-group.size, group.poster_url))
    return groups


def load_poster_films(db: Session) -> list[PosterFilm]:
    """Load films with a non-empty poster_url from the database."""
    films = (
        db.query(Film)
        .filter(Film.poster_url.is_not(None))
        .order_by(Film.id)
        .all()
    )
    rows: list[PosterFilm] = []
    for film in films:
        url = (film.poster_url or "").strip()
        if not url:
            continue
        rows.append(PosterFilm(film_id=film.id, title=film.title, poster_url=url))
    return rows


def collect_local_poster_files(
    posters_dir: Path, film_ids: set[int]
) -> dict[int, list[Path]]:
    """Return existing ``film_<id>.*`` files for the requested film ids."""
    if not film_ids or not posters_dir.is_dir():
        return {}
    files_by_id: dict[int, list[Path]] = {}
    try:
        entries = list(posters_dir.iterdir())
    except OSError:
        return {}
    for entry in entries:
        if not entry.name.startswith("film_") or not entry.is_file():
            continue
        id_part, separator, _suffix = entry.name[len("film_"):].partition(".")
        if not separator or not id_part.isdigit():
            continue
        film_id = int(id_part)
        if film_id in film_ids:
            files_by_id.setdefault(film_id, []).append(entry)
    for files in files_by_id.values():
        files.sort()
    return files_by_id


def build_audit_path(artifacts_dir: Path) -> Path:
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return artifacts_dir / f"poster_collision_cleanup_{stamp}.csv"


def write_audit_csv(path: Path, groups: list[CollisionGroup]) -> int:
    """Write the CSV audit file; return the number of data rows written."""
    path.parent.mkdir(parents=True, exist_ok=True)
    written = 0
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle, delimiter=";")
        writer.writerow(CSV_COLUMNS)
        for group in groups:
            variants = " | ".join(group.title_variants)
            for film in group.films:
                writer.writerow(
                    [
                        film.film_id,
                        film.title,
                        canonical_title(film.title),
                        group.poster_url,
                        group.size,
                        variants,
                    ]
                )
                written += 1
    return written


def clear_colliding_posters(db: Session, groups: list[CollisionGroup]) -> int:
    """Stage clearing updates for all films in the conflicting groups."""
    film_ids = sorted(
        {film.film_id for group in groups for film in group.films}
    )
    if not film_ids:
        return 0
    films = db.query(Film).filter(Film.id.in_(film_ids)).all()
    found_ids = {film.id for film in films}
    missing = sorted(set(film_ids) - found_ids)
    if missing:
        raise RuntimeError(f"films vanished before update: {missing}")
    for film in films:
        film.poster_url = None
        film.poster_source = None
        film.needs_review = True
    return len(films)


def delete_local_poster_files(files_by_id: dict[int, list[Path]]) -> tuple[int, list[str]]:
    """Delete collected local files; return (deleted_count, error_messages)."""
    deleted = 0
    errors: list[str] = []
    for paths in files_by_id.values():
        for path in paths:
            if not path.name.startswith("film_"):
                continue
            try:
                path.unlink()
                deleted += 1
            except FileNotFoundError:
                continue
            except OSError as exc:
                errors.append(f"{path}: {exc}")
    return deleted, errors


def print_report(
    *,
    total_poster_films: int,
    groups: list[CollisionGroup],
    files_by_id: dict[int, list[Path]],
    posters_dir: Path,
    apply: bool,
) -> None:
    film_ids = {film.film_id for group in groups for film in group.films}
    local_file_count = sum(len(paths) for paths in files_by_id.values())
    mode = "APPLY" if apply else "DRY RUN"
    print(f"poster collision cleanup — {mode}")
    print(f"Films with poster_url: {total_poster_films}")
    print(f"Collision groups: {len(groups)}")
    print(f"Affected films: {len(film_ids)}")
    print(
        f"Local poster files for affected films: {local_file_count} "
        f"(films with local files: {len(files_by_id)}) in {posters_dir}"
    )
    if groups:
        print(f"Examples (up to {EXAMPLE_LIMIT}):")
        for group in groups[:EXAMPLE_LIMIT]:
            ids = ", ".join(str(film.film_id) for film in group.films[:10])
            if group.size > 10:
                ids += ", …"
            variants = " | ".join(group.title_variants[:4])
            if len(group.title_variants) > 4:
                variants += " | …"
            print(f"  - {group.size} films | {group.poster_url}")
            print(f"    titles: {variants}")
            print(f"    film ids: {ids}")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Find and clean up poster_url collisions between differently-named films."
        )
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="write CSV audit, clear colliding posters in DB and delete local files",
    )
    parser.add_argument(
        "--artifacts-dir",
        default=str(DEFAULT_ARTIFACTS_DIR),
        help="directory for the CSV audit (default: data/artifacts in project root)",
    )
    parser.add_argument(
        "--posters-dir",
        default=None,
        help="local poster cache directory (default: settings.posters_dir)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    artifacts_dir = Path(args.artifacts_dir)
    if not artifacts_dir.is_absolute():
        artifacts_dir = Path.cwd() / artifacts_dir

    posters_dir = Path(args.posters_dir) if args.posters_dir else Path(settings.posters_dir)
    if not posters_dir.is_absolute():
        posters_dir = Path.cwd() / posters_dir

    db = SessionLocal()
    try:
        rows = load_poster_films(db)
        groups = find_collisions(rows)
        affected_ids = {film.film_id for group in groups for film in group.films}
        files_by_id = collect_local_poster_files(posters_dir, affected_ids)

        print_report(
            total_poster_films=len(rows),
            groups=groups,
            files_by_id=files_by_id,
            posters_dir=posters_dir,
            apply=args.apply,
        )

        if not args.apply:
            print(
                "Dry run only: no DB rows or files were changed. "
                "Re-run with --apply to clean."
            )
            return 0

        if not groups:
            print("Nothing to clean.")
            return 0

        audit_path = build_audit_path(artifacts_dir)
        row_count = write_audit_csv(audit_path, groups)
        print(f"Audit CSV: {audit_path} ({row_count} rows)")

        try:
            cleared = clear_colliding_posters(db, groups)
            db.commit()
        except Exception as exc:  # noqa: BLE001 — report failure and leave files intact
            db.rollback()
            print(f"ERROR: database update failed, rolled back: {exc}", file=sys.stderr)
            print("Local poster files were not deleted.", file=sys.stderr)
            return 1

        print(
            f"DB updated: {cleared} films cleared "
            "(poster_url=NULL, poster_source=NULL, needs_review=True)"
        )

        deleted, errors = delete_local_poster_files(files_by_id)
        print(f"Local poster files deleted: {deleted}")
        if errors:
            print(f"WARNING: {len(errors)} file(s) could not be deleted:", file=sys.stderr)
            for message in errors:
                print(f"  {message}", file=sys.stderr)
        print("Done.")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
