"""Integration tests for concurrent watch events and the unique partial index."""

from __future__ import annotations

import threading
import uuid

import pytest
from sqlalchemy import Engine, func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from filmoteka.api.media import start_watch
from filmoteka.domain.access.models import User
from filmoteka.domain.access.service import hash_password
from filmoteka.domain.catalog.models import Film, MediaFile, MovieEdition
from filmoteka.domain.watching.models import WatchEvent

pytestmark = pytest.mark.integration


def _setup(engine: Engine) -> tuple[int, int, int, int]:
    suffix = uuid.uuid4().hex
    db = Session(bind=engine)
    try:
        user = User(
            username=f"race_{suffix}",
            hashed_password=hash_password("secret123"),
        )
        film = Film(title=f"Race Film {suffix}")
        db.add_all([user, film])
        db.flush()
        edition = MovieEdition(film_id=film.id)
        db.add(edition)
        db.flush()
        media = MediaFile(
            edition_id=edition.id, file_path=f"/tmp/race_{suffix}.mp4"
        )
        db.add(media)
        db.commit()
        return user.id, film.id, edition.id, media.id
    finally:
        db.close()


def _cleanup(engine: Engine, user_id: int, film_id: int) -> None:
    db = Session(bind=engine)
    try:
        db.query(WatchEvent).filter(WatchEvent.user_id == user_id).delete()
        db.query(MediaFile).filter(
            MediaFile.edition_id.in_(
                db.query(MovieEdition.id).filter(MovieEdition.film_id == film_id)
            )
        ).delete(synchronize_session=False)
        db.query(MovieEdition).filter(MovieEdition.film_id == film_id).delete()
        db.query(Film).filter(Film.id == film_id).delete()
        db.query(User).filter(User.id == user_id).delete()
        db.commit()
    finally:
        db.close()


class TestWatchConcurrency:
    def test_concurrent_start_watch_returns_single_active_event(
        self, db_engine: Engine
    ) -> None:
        user_id, film_id, _edition_id, media_id = _setup(db_engine)
        try:
            barrier = threading.Barrier(2)
            results: list[int] = []
            errors: list[BaseException] = []
            lock = threading.Lock()

            def _worker() -> None:
                db = Session(bind=db_engine)
                try:
                    user = db.get(User, user_id)
                    assert user is not None
                    barrier.wait(timeout=5)
                    resp = start_watch(
                        media_id=media_id,
                        db=db,
                        current_user=user,
                    )
                    with lock:
                        results.append(resp.watch_event_id)
                except BaseException as exc:  # pragma: no cover - assertion path
                    with lock:
                        errors.append(exc)
                finally:
                    db.close()

            threads = [threading.Thread(target=_worker) for _ in range(2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10)

            assert not errors, errors
            assert len(results) == 2
            assert results[0] == results[1]

            check = Session(bind=db_engine)
            try:
                unfinished = (
                    check.query(func.count(WatchEvent.id))
                    .filter(
                        WatchEvent.user_id == user_id,
                        WatchEvent.media_file_id == media_id,
                        WatchEvent.finished == False,  # noqa: E712
                    )
                    .scalar()
                )
                assert unfinished == 1
            finally:
                check.close()
        finally:
            _cleanup(db_engine, user_id, film_id)

    def test_unique_index_blocks_second_unfinished_but_allows_finished(
        self, db_engine: Engine
    ) -> None:
        user_id, film_id, _edition_id, media_id = _setup(db_engine)
        try:
            db = Session(bind=db_engine)
            try:
                db.add(
                    WatchEvent(
                        media_file_id=media_id,
                        user_id=user_id,
                        finished=False,
                    )
                )
                db.commit()

                db.add(
                    WatchEvent(
                        media_file_id=media_id,
                        user_id=user_id,
                        finished=False,
                    )
                )
                with pytest.raises(IntegrityError):
                    db.commit()
                db.rollback()

                # Finished history entries are not limited by the partial index.
                for pos in (10.0, 20.0):
                    db.add(
                        WatchEvent(
                            media_file_id=media_id,
                            user_id=user_id,
                            finished=True,
                            last_position=pos,
                        )
                    )
                db.commit()
                assert (
                    db.query(func.count(WatchEvent.id))
                    .filter(WatchEvent.user_id == user_id)
                    .scalar()
                    == 3
                )
            finally:
                db.close()
        finally:
            _cleanup(db_engine, user_id, film_id)
