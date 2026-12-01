from typing import List, Optional

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models import Role, User

SYSTEM_ROLES = {"admin", "viewer"}


def resolve_role_company_code(
    current_user: User,
    *,
    explicit_company_code: Optional[str] = None,
) -> str:
    """Resolve the tenant scope for role catalog operations."""
    if explicit_company_code and explicit_company_code.strip():
        requested = explicit_company_code.strip()
        if not current_user.is_superadmin() and requested != (current_user.company_id or ""):
            raise HTTPException(
                status_code=403,
                detail="You can only manage roles for your own company",
            )
        return requested

    company_code = (current_user.company_id or "").strip() or None
    if not company_code:
        raise HTTPException(
            status_code=400,
            detail="company_code is required when the current user has no company assignment",
        )
    return company_code


async def register_company_roles(
    db: AsyncSession,
    *,
    company_code: Optional[str],
    role_names: List[str],
) -> None:
    """Ensure custom role catalog rows exist for the given company only."""
    if not company_code:
        return

    valid_role_names = [
        role.lower().strip()
        for role in role_names
        if role and role.lower().strip() and role.lower().strip() not in SYSTEM_ROLES
    ]
    if not valid_role_names:
        return

    stmt_roles = select(Role.name).where(
        Role.name.in_(valid_role_names),
        Role.company_code == company_code,
    )
    existing_roles_db = set((await db.execute(stmt_roles)).scalars().all())

    for new_role_name in valid_role_names:
        if new_role_name in existing_roles_db:
            continue
        db.add(Role(name=new_role_name, is_system=0, company_code=company_code))
