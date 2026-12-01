"""
FastAPI Dependencies

Authentication, Database, and RBAC dependencies.
"""
from datetime import datetime, timezone
from typing import Optional, AsyncGenerator
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy.ext.asyncio import AsyncSession

from config.database import get_db
from models import User
from services.auth_session_service import (
    authenticate_access_token,
    client_ip_from_request,
)

token_bearer_scheme = HTTPBearer()
optional_token_bearer_scheme = HTTPBearer(auto_error=False)


# =============================================================================
# Authentication Dependencies
# =============================================================================
async def get_current_user(
    request: Request,
    db: AsyncSession = Depends(get_db),
    token: HTTPAuthorizationCredentials = Depends(token_bearer_scheme),
) -> User:
    """
    Decodes the JWT token from the request header, verifies it,
    enforces active user + token_version + auth session, returns User.
    """
    from services.request_lifecycle_logger import get_lifecycle, LifecycleEvent

    auth_start = datetime.now(timezone.utc)
    try:
        user = await authenticate_access_token(
            db,
            token.credentials,
            ip=client_ip_from_request(request),
            request_id=getattr(getattr(request, "state", None), "request_id", None),
            record_denials=True,
        )

        lifecycle = get_lifecycle()
        if lifecycle:
            auth_end = datetime.now(timezone.utc)
            lifecycle.user_id = user.id
            lifecycle.add_event(LifecycleEvent(
                event_type="auth",
                stage_name="jwt_verification",
                start_time=auth_start,
                end_time=auth_end,
                output_data={"user_id": user.id, "username": user.username},
                status="success",
            ))

        return user

    except HTTPException:
        lifecycle = get_lifecycle()
        if lifecycle:
            auth_end = datetime.now(timezone.utc)
            lifecycle.add_event(LifecycleEvent(
                event_type="auth",
                stage_name="jwt_verification",
                start_time=auth_start,
                end_time=auth_end,
                status="error",
                error_message="Token validation failed",
            ))
        raise


async def get_optional_user(
    request: Request,
    db: AsyncSession = Depends(get_db),
    token: Optional[HTTPAuthorizationCredentials] = Depends(optional_token_bearer_scheme),
) -> Optional["User"]:
    """
    Returns user if token is valid, otherwise None.
    Does not raise exception for missing/invalid token.
    """
    if not token:
        return None

    try:
        return await authenticate_access_token(
            db,
            token.credentials,
            ip=client_ip_from_request(request),
            record_denials=False,
        )
    except Exception:
        return None


def require_admin(current_user: "User" = Depends(get_current_user)) -> "User":
    """
    Dependency to ensure the user has admin privileges.
    """
    if not current_user.is_admin():
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privileges required"
        )
    return current_user


def require_doc_intel_access(current_user: "User" = Depends(get_current_user)) -> "User":
    """Document Intelligence routes — admin/superadmin or document_intelligence grant."""
    if not current_user.has_document_intelligence_access():
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Document Intelligence access required",
        )
    return current_user
