"""Unit tests for pure collision grouping in poster_collision_cleanup."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT_PATH = (
    Path(__file__).resolve().parents[2]
    / "scripts"
    / "ops"
    / "poster_collision_cleanup.py"
)


@pytest.fixture(scope="module")
def cleanup() -> ModuleType:
    spec = importlib.util.spec_from_file_location("poster_collision_cleanup_ops", SCRIPT_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_different_titles_with_same_poster_is_collision(cleanup: ModuleType) -> None:
    url = "https://example.test/poster.jpg"
    rows = [
        cleanup.PosterFilm(film_id=2, title="Терминатор", poster_url=url),
        cleanup.PosterFilm(film_id=1, title="Зелёные моря", poster_url=url),
    ]

    groups = cleanup.find_collisions(rows)

    assert len(groups) == 1
    group = groups[0]
    assert group.poster_url == url
    assert group.size == 2
    assert [film.film_id for film in group.films] == [1, 2]
    assert set(group.title_variants) == {"зеленые моря", "терминатор"}


def test_same_title_and_yo_variant_are_not_collision(cleanup: ModuleType) -> None:
    url = "https://example.test/poster.jpg"
    rows = [
        cleanup.PosterFilm(film_id=1, title="Ёлка", poster_url=url),
        cleanup.PosterFilm(film_id=2, title="елка!", poster_url=url),
        cleanup.PosterFilm(film_id=3, title="  ЁЛКА  ", poster_url=url),
    ]

    assert cleanup.find_collisions(rows) == []


def test_leading_episode_number_is_not_collision(cleanup: ModuleType) -> None:
    url = "https://example.test/poster.jpg"
    rows = [
        cleanup.PosterFilm(film_id=1, title="05 Зеленые моря", poster_url=url),
        cleanup.PosterFilm(film_id=2, title="Зеленые моря", poster_url=url),
    ]

    assert cleanup.find_collisions(rows) == []


def test_single_poster_is_not_collision(cleanup: ModuleType) -> None:
    rows = [
        cleanup.PosterFilm(
            film_id=1, title="Один фильм", poster_url="https://example.test/one.jpg"
        )
    ]

    assert cleanup.find_collisions(rows) == []


def test_empty_poster_urls_are_ignored(cleanup: ModuleType) -> None:
    rows = [
        cleanup.PosterFilm(film_id=1, title="Первый", poster_url=""),
        cleanup.PosterFilm(film_id=2, title="Второй", poster_url="   "),
    ]

    assert cleanup.find_collisions(rows) == []


def test_only_conflicting_groups_are_returned(cleanup: ModuleType) -> None:
    conflict_url = "https://example.test/conflict.jpg"
    duplicate_url = "https://example.test/duplicate.jpg"
    rows = [
        cleanup.PosterFilm(film_id=1, title="Альфа", poster_url=conflict_url),
        cleanup.PosterFilm(film_id=2, title="Бета", poster_url=conflict_url),
        cleanup.PosterFilm(film_id=3, title="Гамма", poster_url=duplicate_url),
        cleanup.PosterFilm(film_id=4, title="Гамма", poster_url=duplicate_url),
        cleanup.PosterFilm(film_id=5, title="Дельта", poster_url="https://example.test/d.jpg"),
    ]

    groups = cleanup.find_collisions(rows)

    assert len(groups) == 1
    assert groups[0].poster_url == conflict_url
    assert [film.film_id for film in groups[0].films] == [1, 2]
