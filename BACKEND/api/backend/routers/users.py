import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile, status
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select

from config.database import get_db
from core.dependencies import get_current_user
from models import User
from schemas import UserResponse
from services.s3_storage import upload_company_image_to_s3

router = APIRouter()
logger = logging.getLogger(__name__)


@router.put("/users/me/avatar", response_model=UserResponse)
async def update_my_avatar(
    avatar: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Upload a personal avatar for the current user.

    Each user inherits their company's avatar by default (set by superadmin
    during onboarding). This endpoint lets a user override that default with
    a personal avatar that applies only to their own account.
    """
    company_code = getattr(current_user, "company_id", None)
    if not company_code:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="User is not associated with a company",
        )

    user_id = getattr(current_user, "user_id", None) or f"user_{current_user.id}"
    kind = f"users/{user_id}/avatar"

    avatar_url = await upload_company_image_to_s3(company_code, kind, avatar)

    stmt = select(User).where(User.id == current_user.id)
    result = await db.execute(stmt)
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    user.avatar = avatar_url
    user.updated_at = datetime.now(timezone.utc)
    await db.commit()
    await db.refresh(user)

    return UserResponse.from_orm(user)


@router.delete("/users/me/avatar", response_model=UserResponse)
async def reset_my_avatar(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Clear the current user's personal avatar so they fall back to the
    company default avatar set by superadmin."""
    stmt = select(User).where(User.id == current_user.id)
    result = await db.execute(stmt)
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    user.avatar = None
    user.updated_at = datetime.now(timezone.utc)
    await db.commit()
    await db.refresh(user)

    return UserResponse.from_orm(user)
