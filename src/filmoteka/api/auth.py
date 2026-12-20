"""Authentication endpoints: sessions, login, logout, and current user."""

# ruff: noqa: B008  FastAPI requires Depends() in function signatures

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from filmoteka.api.schemas.auth import (
    CsrfTokenResponse,
    LoginRequest,
    RegisterRequest,
    SessionListResponse,
    SessionOut,
    TokenResponse,
    UserOut,
)
from filmoteka.domain.access.models import User, UserSession
from filmoteka.domain.access.service import hash_password, verify_password
from filmoteka.domain.access.sessions import (
    cleanup_expired_sessions,
    create_session,
    generate_csrf_token,
    list_active_sessions,
    resolve_session,
    revoke_all_user_sessions,
    revoke_session,
    utcnow,
)
from filmoteka.infrastructure.audit import audit_event
from filmoteka.infrastructure.database import get_db
from filmoteka.infrastructure.rate_limit import enforce_rate_limit, reset_rate_limit
from filmoteka.infrastructure.settings import settings

router = APIRouter(prefix="/auth", tags=["auth"])
security = HTTPBearer(auto_error=False)

# Comparing against this hash for unknown usernames keeps login timing flat.
_DUMMY_PASSWORD_HASH = (
    "$2b$12$ul1F4LK3kTR.iVspbdLQi.q8V.rCKVyj0UsQB42.MR2qwIinxlLea"
)


# ---------------------------------------------------------------------------
# Cookie helpers
# ---------------------------------------------------------------------------


def _set_cookie(
    response: Response,
    key: str,
    value: str,
    *,
    httponly: bool,
    max_age: int | None,
) -> None:
    # The session cookie is HttpOnly; the CSRF cookie must be readable by JS.
    response.set_cookie(
        key=key,
        value=value,
        max_age=max_age,
        httponly=httponly,
        secure=settings.session_cookie_secure_effective,
        samesite="lax",
        path="/",
    )


def _clear_cookie(response: Response, key: str) -> None:
    response.delete_cookie(
        key=key,
        path="/",
        secure=settings.session_cookie_secure_effective,
        httponly=True,
        samesite="lax",
    )


def _set_session_cookies(
    response: Response,
    raw_token: str,
    csrf_token: str,
    *,
    remember: bool,
    expires_at: datetime,
) -> None:
    max_age: int | None = None
    if remember:
        remaining = (expires_at - utcnow()).total_seconds()
        max_age = max(1, int(remaining))
    _set_cookie(
        response,
        settings.session_cookie_name,
        raw_token,
        httponly=True,
        max_age=max_age,
    )
    _set_cookie(
        response,
        settings.csrf_cookie_name,
        csrf_token,
        httponly=False,
        max_age=max_age,
    )


def _clear_session_cookies(response: Response) -> None:
    _clear_cookie(response, settings.session_cookie_name)
    # CSRF cookie is readable by JS but cleared with the session.
    response.delete_cookie(
        key=settings.csrf_cookie_name,
        path="/",
        secure=settings.session_cookie_secure_effective,
        httponly=False,
        samesite="lax",
    )


def _client_ip(request: Request) -> str | None:
    if request.client is None:
        return None
    return request.client.host


def _issue_session(
    db: Session,
    user: User,
    request: Request,
    response: Response,
    *,
    remember: bool,
) -> TokenResponse:
    cleanup_expired_sessions(db)
    session, raw_token = create_session(
        db,
        user,
        remember=remember,
        ip_address=_client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )
    csrf_token = generate_csrf_token()
    _set_session_cookies(
        response,
        raw_token,
        csrf_token,
        remember=remember,
        expires_at=session.expires_at,
    )
    return TokenResponse(
        access_token=raw_token,
        csrf_token=csrf_token,
        expires_at=session.expires_at,
    )


# ---------------------------------------------------------------------------
# Dependency helpers
# ---------------------------------------------------------------------------


def _raw_request_token(
    request: Request, credentials: HTTPAuthorizationCredentials | None
) -> tuple[str | None, str]:
    if credentials is not None and credentials.credentials:
        return credentials.credentials, "bearer"
    cookie = request.cookies.get(settings.session_cookie_name)
    if cookie:
        return cookie, "cookie"
    return None, "none"


def resolve_request_session(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None,
    db: Session,
) -> tuple[User, UserSession] | None:
    raw, _source = _raw_request_token(request, credentials)
    if not raw:
        return None
    resolved = resolve_session(db, raw)
    if resolved is None:
        return None
    session, user = resolved
    request.state.user_id = user.id
    request.state.session_id = session.id
    return user, session


def _get_current_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
    db: Session = Depends(get_db),
) -> User:
    """Dependency: authenticate via Bearer token or HttpOnly session cookie."""
    resolved = resolve_request_session(request, credentials, db)
    if resolved is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
        )
    return resolved[0]


def get_current_session(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
    db: Session = Depends(get_db),
) -> tuple[User, UserSession]:
    resolved = resolve_request_session(request, credentials, db)
    if resolved is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
        )
    return resolved


def get_optional_current_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
    db: Session = Depends(get_db),
) -> User | None:
    """Return the current user, or ``None`` if unauthenticated."""
    resolved = resolve_request_session(request, credentials, db)
    return resolved[0] if resolved is not None else None


def require_content_user(
    current_user: User | None = Depends(get_optional_current_user),
) -> User | None:
    """Content endpoints: require login when configured (always in production)."""
    if settings.require_auth_for_content_effective and current_user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
        )
    return current_user


def require_role(required_role: str = "admin") -> Callable[[User], User]:
    """Dependency factory: returns a dependency that enforces a minimum role."""

    def _check_role(current_user: User = Depends(_get_current_user)) -> User:
        if current_user.role != required_role:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Insufficient permissions",
            )
        return current_user

    return _check_role


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.get("/csrf", response_model=CsrfTokenResponse)
def get_csrf_token(request: Request, response: Response) -> CsrfTokenResponse:
    """Return a CSRF token and set the readable double-submit cookie."""
    token = request.cookies.get(settings.csrf_cookie_name) or generate_csrf_token()
    response.set_cookie(
        key=settings.csrf_cookie_name,
        value=token,
        max_age=settings.session_absolute_days_user * 24 * 60 * 60,
        httponly=False,
        secure=settings.session_cookie_secure_effective,
        samesite="lax",
        path="/",
    )
    return CsrfTokenResponse(csrf_token=token)


@router.post("/register", response_model=TokenResponse, status_code=201)
def register(
    body: RegisterRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
) -> TokenResponse:
    """Register a new user, start a session and set auth cookies."""
    if not settings.allow_registration_effective:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Registration is disabled",
        )

    ip = _client_ip(request) or "unknown"
    enforce_rate_limit(
        "register_ip",
        ip,
        limit=settings.rate_limit_register_per_ip,
        window_seconds=settings.rate_limit_register_window_seconds,
    )

    existing = (
        db.query(User).filter(User.username == body.username).first()
    )
    if existing is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Username already taken",
        )

    user = User(
        username=body.username,
        hashed_password=hash_password(body.password),
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    audit_event(
        "register",
        "register",
        actor_id=user.id,
        ip_address=_client_ip(request),
        details={"username": user.username},
    )

    return _issue_session(db, user, request, response, remember=body.remember)


@router.post("/login", response_model=TokenResponse)
def login(
    body: LoginRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
) -> TokenResponse:
    """Authenticate and create a server-side session."""
    ip = _client_ip(request) or "unknown"
    username_key = f"{ip}|{body.username.strip().lower()}"
    enforce_rate_limit(
        "login_ip",
        ip,
        limit=settings.rate_limit_login_per_ip,
        window_seconds=settings.rate_limit_window_seconds,
    )
    enforce_rate_limit(
        "login_user",
        username_key,
        limit=settings.rate_limit_login_per_user,
        window_seconds=settings.rate_limit_window_seconds,
    )

    user = (
        db.query(User).filter(User.username == body.username).first()
    )
    if user is None:
        verify_password(body.password, _DUMMY_PASSWORD_HASH)
        audit_event(
            "login",
            "login",
            result="failure",
            ip_address=ip,
            details={"username": body.username, "reason": "unknown_user"},
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid username or password",
        )
    password_ok = verify_password(body.password, user.hashed_password)
    if not user.is_active or not password_ok:
        audit_event(
            "login",
            "login",
            actor_id=user.id,
            result="failure",
            ip_address=ip,
            details={
                "username": user.username,
                "reason": "inactive" if not user.is_active else "invalid_credentials",
            },
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid username or password",
        )

    reset_rate_limit("login_user", username_key)
    audit_event(
        "login",
        "login",
        actor_id=user.id,
        ip_address=ip,
        details={"username": user.username},
    )
    return _issue_session(db, user, request, response, remember=body.remember)


@router.post("/logout", status_code=204)
def logout(
    request: Request,
    response: Response,
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
    db: Session = Depends(get_db),
) -> None:
    """Revoke the current session and clear auth cookies."""
    resolved = resolve_request_session(request, credentials, db)
    if resolved is not None:
        revoke_session(db, resolved[1])
        audit_event(
            "logout",
            "logout",
            actor_id=resolved[0].id,
            ip_address=_client_ip(request),
        )
    else:
        audit_event(
            "logout",
            "logout",
            result="no_session",
            ip_address=_client_ip(request),
        )
    _clear_session_cookies(response)


@router.post("/logout-all", status_code=204)
def logout_all(
    response: Response,
    current_user: User = Depends(_get_current_user),
    db: Session = Depends(get_db),
) -> None:
    """Revoke all sessions of the current user."""
    revoked = revoke_all_user_sessions(db, current_user.id)
    audit_event(
        "logout_all",
        "logout_all",
        actor_id=current_user.id,
        details={"revoked_sessions": revoked},
    )
    _clear_session_cookies(response)


@router.get("/me", response_model=UserOut)
def me(current_user: User = Depends(_get_current_user)) -> User:
    """Return the currently authenticated user."""
    return current_user


@router.get("/sessions", response_model=SessionListResponse)
def sessions(
    current: tuple[User, UserSession] = Depends(get_current_session),
    db: Session = Depends(get_db),
) -> SessionListResponse:
    user, current_session = current
    items = [
        SessionOut(
            id=s.id,
            created_at=s.created_at,
            last_seen_at=s.last_seen_at,
            expires_at=s.expires_at,
            remember=s.remember,
            ip_address=s.ip_address,
            user_agent=s.user_agent,
            current=s.id == current_session.id,
        )
        for s in list_active_sessions(db, user)
    ]
    return SessionListResponse(items=items, total=len(items))


@router.delete("/sessions/{session_id}", status_code=204)
def revoke_user_session(
    session_id: int,
    response: Response,
    current: tuple[User, UserSession] = Depends(get_current_session),
    db: Session = Depends(get_db),
) -> None:
    user, current_session = current
    target = (
        db.query(UserSession)
        .filter(UserSession.id == session_id, UserSession.user_id == user.id)
        .first()
    )
    if target is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Session not found",
        )
    revoke_session(db, target)
    audit_event(
        "session_revoke",
        "revoke_session",
        actor_id=user.id,
        target_type="session",
        target_id=session_id,
    )
    if target.id == current_session.id:
        _clear_session_cookies(response)
