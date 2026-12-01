"""
Auth session lifecycle: create, validate, revoke, rotate + security events.
"""
from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from fastapi import HTTPException, status
from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from config.database import db_manager
from config.settings import ACCESS_TOKEN_EXPIRE_MINUTES, REFRESH_TOKEN_EXPIRE_DAYS
from models import AuthSession, SecurityEvent, User
from utils.security import (
    TOKEN_TYPE_ACCESS,
    TOKEN_TYPE_REFRESH,
    create_access_token,
    create_refresh_token,
    verify_token,
)

logger = logging.getLogger(__name__)

# Security event types
EVENT_SESSION_CREATED = "session_created"
EVENT_SESSION_REVOKED = "session_revoked"
EVENT_LOGOUT = "logout"
EVENT_LOGOUT_ALL = "logout_all"
EVENT_TOKEN_DENIED_INACTIVE = "token_denied_inactive"
EVENT_TOKEN_DENIED_VERSION = "token_denied_version"
EVENT_TOKEN_DENIED_REVOKED = "token_denied_revoked"
EVENT_TOKEN_DENIED_INVALID = "token_denied_invalid"
EVENT_TOKEN_ROTATED = "token_rotated"
EVENT_PASSWORD_RESET_REVOKE = "password_reset_revoke"
EVENT_USER_DISABLED_REVOKE = "user_disabled_revoke"

credentials_exception = HTTPException(
    status_code=status.HTTP_401_UNAUTHORIZED,
    detail="Could not validate credentials",
    headers={"WWW-Authenticate": "Bearer"},
)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _ensure_aware(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


async def record_security_event(
    db: AsyncSession,
    *,
    event_type: str,
    user_id: Optional[int] = None,
    detail: Optional[dict[str, Any]] = None,
    ip: Optional[str] = None,
    request_id: Optional[str] = None,
    commit: bool = False,
) -> SecurityEvent:
    event = SecurityEvent(
        user_id=user_id,
        event_type=event_type,
        detail=json.dumps(detail) if detail is not None else None,
        ip=ip,
        request_id=request_id,
        created_at=_utcnow(),
    )
    db.add(event)
    if commit:
        await db.commit()
    else:
        await db.flush()
    return event


async def create_session(
    db: AsyncSession,
    user: User,
    *,
    ip: Optional[str] = None,
    user_agent: Optional[str] = None,
    request_id: Optional[str] = None,
) -> dict[str, Any]:
    """Persist AuthSession and return access + refresh tokens."""
    now = _utcnow()
    session_id = str(uuid.uuid4())
    refresh_jti = str(uuid.uuid4())
    tv = int(getattr(user, "token_version", 0) or 0)
    expires_at = now + timedelta(days=REFRESH_TOKEN_EXPIRE_DAYS)

    session = AuthSession(
        id=session_id,
        user_id=user.id,
        token_version_at_issue=tv,
        refresh_jti=refresh_jti,
        expires_at=expires_at,
        user_agent=(user_agent or "")[:512] or None,
        ip=ip,
        created_at=now,
        last_seen_at=now,
    )
    db.add(session)

    access_token = create_access_token(
        data={
            "sub": str(user.id),
            "tv": tv,
            "jti": session_id,
            "type": TOKEN_TYPE_ACCESS,
        },
        expires_delta=timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES),
    )
    refresh_token = create_refresh_token(
        data={
            "sub": str(user.id),
            "tv": tv,
            "jti": session_id,
            "refresh_jti": refresh_jti,
            "type": TOKEN_TYPE_REFRESH,
        },
        expires_delta=timedelta(days=REFRESH_TOKEN_EXPIRE_DAYS),
    )

    await record_security_event(
        db,
        event_type=EVENT_SESSION_CREATED,
        user_id=user.id,
        detail={"session_id": session_id},
        ip=ip,
        request_id=request_id,
    )
    await db.commit()

    return {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "session_id": session_id,
        "expires_in": ACCESS_TOKEN_EXPIRE_MINUTES * 60,
    }


async def get_session_by_id(db: AsyncSession, session_id: str) -> Optional[AuthSession]:
    result = await db.execute(select(AuthSession).where(AuthSession.id == session_id))
    return result.scalar_one_or_none()


async def _touch_session_last_seen(session_id: str) -> None:
    """Persist last_seen_at on a dedicated DB connection.

    Must not run inside the request-scoped session: SSE and other long handlers
    keep that transaction open for minutes, which would block every parallel call
    that shares the same JWT jti.
    """
    if db_manager.SessionLocal is None:
        await db_manager.initialize_connection()

    async with db_manager.SessionLocal() as touch_db:
        await touch_db.execute(
            update(AuthSession)
            .where(AuthSession.id == session_id)
            .values(last_seen_at=_utcnow())
        )
        await touch_db.commit()


async def validate_session(
    db: AsyncSession,
    session: Optional[AuthSession],
    user: User,
    *,
    token_tv: Optional[int] = None,
) -> None:
    """Raise HTTPException if session is missing, revoked, expired, or version mismatch."""
    if session is None:
        raise credentials_exception

    if session.revoked_at is not None:
        raise credentials_exception

    expires_at = _ensure_aware(session.expires_at)
    if expires_at is not None and expires_at < _utcnow():
        raise credentials_exception

    user_tv = int(getattr(user, "token_version", 0) or 0)
    if session.token_version_at_issue != user_tv:
        raise credentials_exception

    if token_tv is not None and int(token_tv) != user_tv:
        raise credentials_exception


async def revoke_session(
    db: AsyncSession,
    session_id: str,
    *,
    reason: str,
    user_id: Optional[int] = None,
    ip: Optional[str] = None,
    request_id: Optional[str] = None,
    event_type: str = EVENT_SESSION_REVOKED,
    commit: bool = True,
) -> Optional[AuthSession]:
    session = await get_session_by_id(db, session_id)
    if session is None:
        return None
    if session.revoked_at is None:
        session.revoked_at = _utcnow()
        session.revoke_reason = reason
        await record_security_event(
            db,
            event_type=event_type,
            user_id=user_id if user_id is not None else session.user_id,
            detail={"session_id": session_id, "reason": reason},
            ip=ip,
            request_id=request_id,
        )
    if commit:
        await db.commit()
    else:
        await db.flush()
    return session


async def revoke_all_for_user(
    db: AsyncSession,
    user: User,
    *,
    reason: str,
    event_type: str = EVENT_SESSION_REVOKED,
    ip: Optional[str] = None,
    request_id: Optional[str] = None,
    bump_token_version: bool = True,
    commit: bool = True,
) -> int:
    """Revoke all active sessions and optionally bump token_version (global JWT kill)."""
    now = _utcnow()
    if bump_token_version:
        user.token_version = int(getattr(user, "token_version", 0) or 0) + 1

    result = await db.execute(
        update(AuthSession)
        .where(
            AuthSession.user_id == user.id,
            AuthSession.revoked_at.is_(None),
        )
        .values(revoked_at=now, revoke_reason=reason)
    )
    revoked_count = result.rowcount or 0

    await record_security_event(
        db,
        event_type=event_type,
        user_id=user.id,
        detail={
            "reason": reason,
            "revoked_sessions": revoked_count,
            "token_version": int(getattr(user, "token_version", 0) or 0),
        },
        ip=ip,
        request_id=request_id,
    )
    if commit:
        await db.commit()
    else:
        await db.flush()
    return revoked_count


async def rotate_session(
    db: AsyncSession,
    refresh_token: str,
    *,
    ip: Optional[str] = None,
    user_agent: Optional[str] = None,
    request_id: Optional[str] = None,
) -> dict[str, Any]:
    """Validate refresh token, revoke old session, issue new session pair."""
    payload = verify_token(refresh_token)
    if payload is None or payload.get("type") != TOKEN_TYPE_REFRESH:
        await record_security_event(
            db,
            event_type=EVENT_TOKEN_DENIED_INVALID,
            detail={"reason": "invalid_refresh"},
            ip=ip,
            request_id=request_id,
            commit=True,
        )
        raise credentials_exception

    user_id_raw = payload.get("sub")
    session_id = payload.get("jti")
    refresh_jti = payload.get("refresh_jti")
    token_tv = payload.get("tv")
    if user_id_raw is None or session_id is None or refresh_jti is None:
        raise credentials_exception

    try:
        user_id = int(user_id_raw)
    except (TypeError, ValueError):
        raise credentials_exception

    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if user is None or getattr(user, "is_active", 1) == 0:
        await record_security_event(
            db,
            event_type=EVENT_TOKEN_DENIED_INACTIVE,
            user_id=user_id if user else None,
            detail={"session_id": session_id},
            ip=ip,
            request_id=request_id,
            commit=True,
        )
        raise credentials_exception

    session = await get_session_by_id(db, session_id)
    try:
        await validate_session(db, session, user, token_tv=token_tv)
    except HTTPException:
        deny_type = EVENT_TOKEN_DENIED_REVOKED
        if session and session.token_version_at_issue != int(getattr(user, "token_version", 0) or 0):
            deny_type = EVENT_TOKEN_DENIED_VERSION
        elif token_tv is not None and int(token_tv) != int(getattr(user, "token_version", 0) or 0):
            deny_type = EVENT_TOKEN_DENIED_VERSION
        await record_security_event(
            db,
            event_type=deny_type,
            user_id=user.id,
            detail={"session_id": session_id, "phase": "refresh"},
            ip=ip,
            request_id=request_id,
            commit=True,
        )
        raise

    if session.refresh_jti != refresh_jti:
        await record_security_event(
            db,
            event_type=EVENT_TOKEN_DENIED_REVOKED,
            user_id=user.id,
            detail={"session_id": session_id, "reason": "refresh_jti_mismatch"},
            ip=ip,
            request_id=request_id,
            commit=True,
        )
        raise credentials_exception

    await revoke_session(
        db,
        session_id,
        reason="token_rotated",
        user_id=user.id,
        ip=ip,
        request_id=request_id,
        event_type=EVENT_TOKEN_ROTATED,
        commit=False,
    )

    tokens = await create_session(
        db,
        user,
        ip=ip,
        user_agent=user_agent,
        request_id=request_id,
    )
    return tokens


class AuthFailure(Exception):
    """Internal auth failure with security-event type for callers that cannot raise HTTPException."""

    def __init__(self, event_type: str, detail: Optional[dict] = None):
        self.event_type = event_type
        self.detail = detail or {}
        super().__init__(event_type)


async def authenticate_access_token(
    db: AsyncSession,
    token: str,
    *,
    ip: Optional[str] = None,
    request_id: Optional[str] = None,
    record_denials: bool = True,
) -> User:
    """
    Full access-token auth: signature, type, active user, token_version, session.
    Raises HTTPException(401) on failure. Optionally records security_events.
    """
    payload = verify_token(token)
    if payload is None:
        if record_denials:
            await record_security_event(
                db,
                event_type=EVENT_TOKEN_DENIED_INVALID,
                detail={"reason": "bad_signature_or_expired"},
                ip=ip,
                request_id=request_id,
                commit=True,
            )
        raise credentials_exception

    if payload.get("type", TOKEN_TYPE_ACCESS) != TOKEN_TYPE_ACCESS:
        if record_denials:
            await record_security_event(
                db,
                event_type=EVENT_TOKEN_DENIED_INVALID,
                detail={"reason": "wrong_token_type", "type": payload.get("type")},
                ip=ip,
                request_id=request_id,
                commit=True,
            )
        raise credentials_exception

    user_id_raw = payload.get("sub")
    session_id = payload.get("jti")
    token_tv = payload.get("tv")
    if user_id_raw is None or session_id is None or token_tv is None:
        if record_denials:
            await record_security_event(
                db,
                event_type=EVENT_TOKEN_DENIED_INVALID,
                detail={"reason": "missing_claims"},
                ip=ip,
                request_id=request_id,
                commit=True,
            )
        raise credentials_exception

    try:
        user_id = int(user_id_raw)
    except (TypeError, ValueError):
        raise credentials_exception

    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if user is None:
        raise credentials_exception

    if getattr(user, "is_active", 1) == 0:
        if record_denials:
            await record_security_event(
                db,
                event_type=EVENT_TOKEN_DENIED_INACTIVE,
                user_id=user.id,
                detail={"session_id": session_id},
                ip=ip,
                request_id=request_id,
                commit=True,
            )
        raise credentials_exception

    user_tv = int(getattr(user, "token_version", 0) or 0)
    if int(token_tv) != user_tv:
        if record_denials:
            await record_security_event(
                db,
                event_type=EVENT_TOKEN_DENIED_VERSION,
                user_id=user.id,
                detail={"session_id": session_id, "token_tv": token_tv, "user_tv": user_tv},
                ip=ip,
                request_id=request_id,
                commit=True,
            )
        raise credentials_exception

    session = await get_session_by_id(db, session_id)
    if session is None or session.revoked_at is not None:
        if record_denials:
            await record_security_event(
                db,
                event_type=EVENT_TOKEN_DENIED_REVOKED,
                user_id=user.id,
                detail={"session_id": session_id},
                ip=ip,
                request_id=request_id,
                commit=True,
            )
        raise credentials_exception

    expires_at = _ensure_aware(session.expires_at)
    if expires_at is not None and expires_at < _utcnow():
        if record_denials:
            await record_security_event(
                db,
                event_type=EVENT_TOKEN_DENIED_REVOKED,
                user_id=user.id,
                detail={"session_id": session_id, "reason": "session_expired"},
                ip=ip,
                request_id=request_id,
                commit=True,
            )
        raise credentials_exception

    if session.token_version_at_issue != user_tv:
        if record_denials:
            await record_security_event(
                db,
                event_type=EVENT_TOKEN_DENIED_VERSION,
                user_id=user.id,
                detail={"session_id": session_id},
                ip=ip,
                request_id=request_id,
                commit=True,
            )
        raise credentials_exception

    try:
        await _touch_session_last_seen(session_id)
    except OperationalError as exc:
        orig = getattr(exc, "orig", None)
        errno = getattr(orig, "args", [None])[0]
        if errno == 1205:
            logger.warning(
                "auth_sessions last_seen_at lock timeout session_id=%s; continuing auth",
                session_id,
            )
        else:
            raise
    return user


def client_ip_from_request(request) -> Optional[str]:
    if request is None:
        return None
    headers = getattr(request, "headers", None) or {}
    try:
        forwarded = headers.get("x-forwarded-for")
    except Exception:
        forwarded = None
    if forwarded:
        return forwarded.split(",")[0].strip()[:64]
    client = getattr(request, "client", None)
    if client:
        host = getattr(client, "host", None) or ""
        return host[:64] or None
    return None


def user_agent_from_request(request) -> Optional[str]:
    if request is None:
        return None
    headers = getattr(request, "headers", None) or {}
    try:
        ua = headers.get("user-agent") or ""
    except Exception:
        ua = ""
    return ua[:512] or None
