"""Server-side session lifecycle: creation, resolution, sliding idle, revocation."""

from __future__ import annotations

import hashlib
import secrets
from datetime import UTC, datetime, timedelta

from sqlalchemy.orm import Session

from filmoteka.domain.access.models import User, UserSession
from filmoteka.infrastructure.settings import settings

SESSION_TOKEN_BYTES = 32
CSRF_TOKEN_BYTES = 32


def utcnow() -> datetime:
    return datetime.now(UTC)


def generate_session_token() -> str:
    return secrets.token_urlsafe(SESSION_TOKEN_BYTES)


def generate_csrf_token() -> str:
    return secrets.token_urlsafe(CSRF_TOKEN_BYTES)


def hash_session_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _idle_deadline(session: UserSession, user: User) -> datetime:
    idle_minutes, _ = settings.session_limits_for_role(user.role)
    return session.last_seen_at + timedelta(minutes=idle_minutes)


def is_session_active(session: UserSession, user: User, now: datetime | None = None) -> bool:
    now = now or utcnow()
    if session.revoked_at is not None:
        return False
    if not user.is_active:
        return False
    if session.expires_at <= now:
        return False
    return _idle_deadline(session, user) > now


def create_session(
    db: Session,
    user: User,
    *,
    remember: bool = True,
    ip_address: str | None = None,
    user_agent: str | None = None,
) -> tuple[UserSession, str]:
    """Create and persist a session; returns the row and the raw token."""
    now = utcnow()
    _, absolute_minutes = settings.session_limits_for_role(user.role)
    raw_token = generate_session_token()
    session = UserSession(
        user_id=user.id,
        token_hash=hash_session_token(raw_token),
        created_at=now,
        last_seen_at=now,
        expires_at=now + timedelta(minutes=absolute_minutes),
        remember=remember,
        ip_address=(ip_address or "")[:64] or None,
        user_agent=(user_agent or "")[:256] or None,
    )
    db.add(session)
    db.commit()
    db.refresh(session)
    return session, raw_token


def resolve_session(db: Session, raw_token: str) -> tuple[UserSession, User] | None:
    """Resolve a raw session token to an active session and user.

    Refreshes ``last_seen_at`` at most once per ``session_touch_interval_seconds``
    so every request does not turn into a write.
    """
    if not raw_token:
        return None
    session = (
        db.query(UserSession)
        .filter(UserSession.token_hash == hash_session_token(raw_token))
        .first()
    )
    if session is None:
        return None
    user = db.get(User, session.user_id)
    if user is None:
        return None
    now = utcnow()
    if not is_session_active(session, user, now):
        return None
    touch_interval = timedelta(seconds=settings.session_touch_interval_seconds)
    if now - session.last_seen_at >= touch_interval:
        session.last_seen_at = now
        db.commit()
    return session, user


def revoke_session(db: Session, session: UserSession) -> None:
    if session.revoked_at is None:
        session.revoked_at = utcnow()
        db.commit()


def revoke_session_by_token(db: Session, raw_token: str) -> None:
    session = (
        db.query(UserSession)
        .filter(UserSession.token_hash == hash_session_token(raw_token))
        .first()
    )
    if session is not None:
        revoke_session(db, session)


def revoke_all_user_sessions(
    db: Session, user_id: int, *, except_session_id: int | None = None
) -> int:
    now = utcnow()
    query = db.query(UserSession).filter(
        UserSession.user_id == user_id,
        UserSession.revoked_at.is_(None),
    )
    if except_session_id is not None:
        query = query.filter(UserSession.id != except_session_id)
    count = 0
    for session in query.all():
        session.revoked_at = now
        count += 1
    db.commit()
    return count


def list_active_sessions(db: Session, user: User) -> list[UserSession]:
    now = utcnow()
    rows = (
        db.query(UserSession)
        .filter(
            UserSession.user_id == user.id,
            UserSession.revoked_at.is_(None),
        )
        .order_by(UserSession.last_seen_at.desc())
        .all()
    )
    return [s for s in rows if is_session_active(s, user, now)]


def cleanup_expired_sessions(db: Session, *, older_than_days: int = 7) -> int:
    """Delete sessions that expired/revoked more than *older_than_days* ago."""
    cutoff = utcnow() - timedelta(days=older_than_days)
    query = db.query(UserSession).filter(
        (UserSession.expires_at < cutoff)
        | (UserSession.revoked_at < cutoff)
    )
    count = query.delete(synchronize_session=False)
    db.commit()
    return count
