import json
import logging
from typing import Any, Optional, List, Dict
from datetime import datetime, timezone
from fastapi import APIRouter, Depends, HTTPException, Query, status, Request, UploadFile, File, Form, BackgroundTasks
from sqlalchemy import func, or_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from sqlalchemy.orm import load_only, selectinload
from sqlalchemy.exc import IntegrityError

from config.database import get_db
from models import (
    User,
    Company,
    CompanyConfig,
    CompanyConfigDocument,
    Connection,
    Dashboard,
    OrganizationOnboardingProfile,
    Role,
    SIDEBAR_SECTIONS,
    WorkDepartment,
)
from schemas import (
    AdminOrganizationProfileResponse,
    CompanyConfigFileResponse,
    UpdateUserRolesRequest, CreateMemberRequest, MemberResponse,
    UpdateMemberRequest, BulkUpdateMemberRequest, BulkDeleteMemberRequest,
    MemberDashboardPermission,
    CreateRoleRequest, RoleResponse, DashboardPermissionOption,
    SubscriptionTierResponse,
    UpdateSidebarPermissionsRequest
)
from core.dependencies import get_current_user, require_admin
from utils.security import get_password_hash
from services.auth_session_service import (
    EVENT_USER_DISABLED_REVOKE,
    revoke_all_for_user,
)
from services.onboarding_service import get_dummy_subscription_tier, list_dummy_subscription_tiers
from services.persona_service import (
    get_user_department_context_map,
    get_primary_company_category,
    upsert_user_department_assignment,
)
from services.workspace_service import build_company_workspace_metadata
from services.llm_provider import get_llm
from services.prompt_suggestion_service import (
    suggest_technical_prompt,
    suggest_general_prompt,
    suggest_user_persona,
)
from routers.superadmin import (
    _to_company_industry_response,
    _apply_company_config_assets,
    _remove_company_config_documents,
)

logger = logging.getLogger(__name__)

router = APIRouter()

SYSTEM_ROLES = {"admin", "viewer"}
PROTECTED_PLATFORM_ROLES = {"superadmin"}


async def _load_tenant_scoped_dashboard(
    db: AsyncSession,
    dashboard_id: Any,
    current_user: User,
) -> Optional[Dashboard]:
    """Load a dashboard only if the caller is allowed to see it.

    `Dashboard` has no `company_code` column -- the tenant is derived by
    joining `Dashboard.user_id -> User.company_id`. Without that join, a
    company admin could name any dashboard id in the whole system and grant
    a member of their own company permission on another tenant's dashboard.

    Superadmins are cross-company by design and skip the tenant filter.
    Returns `None` when the dashboard does not exist or belongs to another
    tenant.
    """
    try:
        dash_id = int(dashboard_id)
    except (TypeError, ValueError):
        return None

    stmt = select(Dashboard).where(Dashboard.id == dash_id)
    if not current_user.is_superadmin():
        stmt = stmt.join(User, Dashboard.user_id == User.id).where(
            User.company_id == current_user.company_id
        )
    result = await db.execute(stmt)
    return result.scalar_one_or_none()


async def _load_tenant_scoped_dashboards(
    db: AsyncSession,
    current_user: User,
) -> Dict[int, Dashboard]:
    """Load every dashboard the caller is allowed to see, keyed by id.

    Same tenant rule as `_load_tenant_scoped_dashboard`, applied in bulk for
    the list paths. Dashboards owned by another tenant must not appear in a
    company admin's member listings, and must never be mutated by one.
    """
    stmt = select(Dashboard)
    if not current_user.is_superadmin():
        stmt = stmt.join(User, Dashboard.user_id == User.id).where(
            User.company_id == current_user.company_id
        )
    result = await db.execute(stmt)
    return {d.id: d for d in result.scalars().all()}


def _ensure_admin_can_manage_target_user(
    *,
    current_user: User,
    target_user: User,
) -> None:
    if target_user.company_id != current_user.company_id:
        raise HTTPException(
            status_code=403,
            detail="You can only manage members in your own company.",
        )
    if target_user.is_superadmin():
        raise HTTPException(
            status_code=403,
            detail="Superadmin users cannot be managed from admin APIs.",
        )


def _is_protected_platform_role(role_name: str) -> bool:
    return str(role_name).strip().lower() in PROTECTED_PLATFORM_ROLES


def _ensure_assignable_role_name(role_name: str) -> None:
    if _is_protected_platform_role(role_name):
        raise HTTPException(
            status_code=403,
            detail="The superadmin role is reserved for platform operators.",
        )


from utils.role_scope import register_company_roles, resolve_role_company_code


def _filter_exposed_role_names(
    role_names: set[str],
    *,
    include_protected: bool,
) -> list[str]:
    return sorted(
        role
        for role in role_names
        if include_protected or not _is_protected_platform_role(role)
    )


def _ensure_current_user_can_assign_roles(
    *,
    current_user: User,
    roles: Optional[List[str]],
) -> None:
    if not roles:
        return
    if current_user.is_superadmin():
        return
    protected = sorted(
        role
        for role in roles
        if _is_protected_platform_role(role)
    )
    if protected:
        raise HTTPException(
            status_code=403,
            detail="The superadmin role is reserved for platform operators.",
        )


def _parse_remove_config_file_ids(raw_values: List[object]) -> List[int]:
    parsed_ids: List[int] = []
    seen_ids: set[int] = set()

    for raw in raw_values:
        if raw is None:
            continue

        candidates: List[object]
        if isinstance(raw, (list, tuple)):
            candidates = list(raw)
        else:
            text_value = str(raw).strip()
            if not text_value:
                continue
            if text_value.startswith("["):
                try:
                    decoded = json.loads(text_value)
                except json.JSONDecodeError as exc:
                    raise HTTPException(
                        status_code=400,
                        detail="remove_config_file_ids must be a JSON array, comma-separated list, or repeated form field.",
                    ) from exc
                if isinstance(decoded, list):
                    candidates = decoded
                else:
                    candidates = [decoded]
            else:
                candidates = [item.strip() for item in text_value.split(",") if str(item).strip()]

        for candidate in candidates:
            try:
                file_id = int(str(candidate).strip())
            except (TypeError, ValueError) as exc:
                raise HTTPException(
                    status_code=400,
                    detail="remove_config_file_ids must contain integer file ids.",
                ) from exc
            if file_id <= 0 or file_id in seen_ids:
                continue
            parsed_ids.append(file_id)
            seen_ids.add(file_id)

    return parsed_ids


async def _extract_remove_config_file_ids(request: Request) -> List[int]:
    form = await request.form()
    raw_values: List[object] = []
    for key in (
        "remove_config_file_ids",
        "remove_config_file_ids[]",
        "deleted_file_ids",
        "deleted_file_ids[]",
    ):
        raw_values.extend(form.getlist(key))
    return _parse_remove_config_file_ids(raw_values)


async def _validate_department_for_company(
    db: AsyncSession,
    *,
    company_code: str | None,
    department_id: int | None,
) -> None:
    if department_id is None or not company_code:
        return
    stmt = select(WorkDepartment).where(
        WorkDepartment.id == department_id,
        WorkDepartment.company_code == company_code,
        WorkDepartment.is_active == 1,
    )
    result = await db.execute(stmt)
    if result.scalar_one_or_none() is None:
        raise HTTPException(status_code=400, detail="Department not found for this company")


def _build_member_response(
    user: User,
    dashboard_permissions: List[MemberDashboardPermission],
    department_context: Dict | None = None,
) -> MemberResponse:
    department_context = department_context or {}
    return MemberResponse(
        id=user.id,
        email=user.email or user.username,
        name=user.name,
        department_id=department_context.get("department_id"),
        department_name=department_context.get("department_name"),
        category_id=department_context.get("category_id"),
        category_name=department_context.get("category_name"),
        roles=user.get_roles(),
        status="active" if user.is_active == 1 else "inactive",
        dashboard_permissions=dashboard_permissions,
        permission_count=len(dashboard_permissions),
        sidebar_permissions=user.get_sidebar_permissions(),
        can_give_feedback=bool(getattr(user, 'can_give_feedback', 1)),
        created_at=user.created_at or datetime.now(timezone.utc)
    )


def _absolute_url(request: Request, maybe_relative_url: str | None) -> str | None:
    if not maybe_relative_url:
        return None
    if maybe_relative_url.startswith("http://") or maybe_relative_url.startswith("https://"):
        return maybe_relative_url
    base = str(request.base_url).rstrip("/")
    return f"{base}{maybe_relative_url}"


def _build_admin_organization_profile_response(
    request: Request,
    *,
    company_code: str,
    company: Company | None,
    onboarding: OrganizationOnboardingProfile | None,
    config: CompanyConfig | None,
    documents: List[CompanyConfigDocument],
    industry=None,
) -> AdminOrganizationProfileResponse:
    tier_key = getattr(onboarding, "subscription_tier_key", None) or "starter"
    company_general_prompt = (config.general_prompt or config.prompt) if config else None
    company_technical_prompt = getattr(config, "technical_prompt", None) if config else None
    industry_general_prompt = getattr(industry, "general_prompt", None)
    industry_technical_prompt = getattr(industry, "technical_prompt", None)
    resolved_general_prompt = company_general_prompt or industry_general_prompt
    resolved_technical_prompt = company_technical_prompt or industry_technical_prompt

    resolved_sources: List[str] = []
    if company_general_prompt or company_technical_prompt:
        resolved_sources.append("company")
    if (
        (not company_general_prompt and industry_general_prompt)
        or (not company_technical_prompt and industry_technical_prompt)
    ):
        resolved_sources.append("industry")

    workspace_metadata = build_company_workspace_metadata(
        company_code=company_code,
        company_name=company.name if company else None,
        stored_subdomain=getattr(onboarding, "subdomain", None),
        primary_admin_email=getattr(onboarding, "primary_admin_email", None),
        staging_workspace_domain=getattr(onboarding, "staging_workspace_domain", None),
        production_workspace_domain=getattr(onboarding, "production_workspace_domain", None),
    )

    return AdminOrganizationProfileResponse(
        company_code=company_code,
        subdomain=workspace_metadata["subdomain"],
        email_domain=workspace_metadata["email_domain"],
        workspace_domain=workspace_metadata["workspace_domain"],
        workspace_url=workspace_metadata["workspace_url"],
        login_url=workspace_metadata["login_url"],
        company_name=company.name if company else None,
        organization_description=getattr(onboarding, "organization_description", None),
        onboarding_status=getattr(onboarding, "onboarding_status", None),
        subscription_tier_key=tier_key,
        subscription_tier=SubscriptionTierResponse(**get_dummy_subscription_tier(tier_key)),
        available_subscription_tiers=[
            SubscriptionTierResponse(**tier) for tier in list_dummy_subscription_tiers()
        ],
        primary_admin_email=getattr(onboarding, "primary_admin_email", None),
        welcome_email_sent_at=getattr(onboarding, "welcome_email_sent_at", None),
        general_prompt=company_general_prompt,
        technical_prompt=company_technical_prompt,
        resolved_general_prompt=resolved_general_prompt,
        resolved_technical_prompt=resolved_technical_prompt,
        resolved_prompt_source=" -> ".join(resolved_sources) if resolved_sources else None,
        industry=industry,
        config_file_context_status=getattr(config, "config_file_context_status", None),
        config_files=[
            CompanyConfigFileResponse(
                id=doc.id,
                file_name=doc.file_name,
                file_url=_absolute_url(request, doc.file_url) or doc.file_url,
                context_status=doc.context_status,
                context_error=doc.context_error,
                context_updated_at=doc.context_updated_at,
                created_at=doc.created_at,
            )
            for doc in documents
        ],
    )


@router.get("/admin/organization-profile", response_model=AdminOrganizationProfileResponse, tags=["Admin"])
async def get_admin_organization_profile(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Get the current admin's organization onboarding context and subscription tier."""
    if not current_user.is_admin():
        raise HTTPException(status_code=403, detail="Admin access required")

    company_code = getattr(current_user, "company_id", None)
    if not company_code:
        raise HTTPException(status_code=400, detail="Current admin is not linked to a company")

    company_result = await db.execute(select(Company).where(Company.code == company_code))
    company = company_result.scalar_one_or_none()

    onboarding_result = await db.execute(
        select(OrganizationOnboardingProfile).where(
            OrganizationOnboardingProfile.company_code == company_code
        )
    )
    onboarding = onboarding_result.scalar_one_or_none()

    config_result = await db.execute(
        select(CompanyConfig)
        .options(
            load_only(
                CompanyConfig.id,
                CompanyConfig.company_code,
                CompanyConfig.prompt,
                CompanyConfig.general_prompt,
                CompanyConfig.technical_prompt,
                CompanyConfig.config_file_context_status,
            )
        )
        .where(CompanyConfig.company_code == company_code)
    )
    config = config_result.scalar_one_or_none()

    docs_result = await db.execute(
        select(CompanyConfigDocument)
        .where(CompanyConfigDocument.company_code == company_code)
        .order_by(CompanyConfigDocument.created_at.asc(), CompanyConfigDocument.id.asc())
    )
    documents = docs_result.scalars().all()
    primary_category = await get_primary_company_category(db, company_code=company_code)
    industry = None
    if primary_category is not None:
        industry = _to_company_industry_response(primary_category)

    return _build_admin_organization_profile_response(
        request,
        company_code=company_code,
        company=company,
        onboarding=onboarding,
        config=config,
        documents=documents,
        industry=industry,
    )


@router.put("/admin/organization-profile", response_model=AdminOrganizationProfileResponse, tags=["Admin"])
async def update_admin_organization_profile(
    request: Request,
    background_tasks: BackgroundTasks,
    organization_description: Optional[str] = Form(None),
    general_prompt: Optional[str] = Form(None),
    technical_prompt: Optional[str] = Form(None),
    config_files: Optional[List[UploadFile]] = File(None),
    config_file: Optional[UploadFile] = File(None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Update admin-manageable organization context, prompts, and prompt files."""
    if not current_user.is_admin():
        raise HTTPException(status_code=403, detail="Admin access required")

    company_code = getattr(current_user, "company_id", None)
    if not company_code:
        raise HTTPException(status_code=400, detail="Current admin is not linked to a company")

    company_result = await db.execute(select(Company).where(Company.code == company_code))
    company = company_result.scalar_one_or_none()
    if not company:
        raise HTTPException(status_code=404, detail="Company not found")

    onboarding_result = await db.execute(
        select(OrganizationOnboardingProfile).where(
            OrganizationOnboardingProfile.company_code == company_code
        )
    )
    onboarding = onboarding_result.scalar_one_or_none()
    if onboarding is None:
        onboarding = OrganizationOnboardingProfile(
            company_code=company_code,
            onboarding_status="completed",
            subscription_tier_key="starter",
            primary_admin_user_id=current_user.id if current_user.is_admin() else None,
            primary_admin_email=current_user.email or current_user.username,
        )
        db.add(onboarding)
        await db.flush()

    if organization_description is not None:
        onboarding.organization_description = organization_description.strip() or None
    if not onboarding.onboarding_status:
        onboarding.onboarding_status = "completed"
    if not onboarding.subscription_tier_key:
        onboarding.subscription_tier_key = "starter"

    remove_config_file_ids = await _extract_remove_config_file_ids(request)

    if remove_config_file_ids:
        await _remove_company_config_documents(
            db,
            company_code=company_code,
            file_ids=remove_config_file_ids,
        )

    config, documents = await _apply_company_config_assets(
        db,
        company_code=company_code,
        title=None,
        prompt=None,
        general_prompt=general_prompt,
        technical_prompt=technical_prompt,
        industry_name=None,
        website=None,
        address=None,
        logo=None,
        avatar=None,
        og_image=None,
        favicon=None,
        config_files=config_files,
        config_file=config_file,
        background_tasks=background_tasks,
    )

    await db.commit()
    await db.refresh(onboarding)
    await db.refresh(config)
    primary_category = await get_primary_company_category(db, company_code=company_code)
    industry = None
    if primary_category is not None:
        industry = _to_company_industry_response(primary_category)

    return _build_admin_organization_profile_response(
        request,
        company_code=company_code,
        company=company,
        onboarding=onboarding,
        config=config,
        documents=documents,
        industry=industry,
    )

@router.post("/admin/organization-profile/suggest-prompt", tags=["Admin"])
async def suggest_prompt(
    body: dict,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Suggest a prompt using AI based on company knowledge, config, and DB schema.
    Body: { "type": "technical" | "general" | "persona" }
    Admin only.
    """
    if not current_user.is_admin():
        raise HTTPException(status_code=403, detail="Admin access required")

    company_code = getattr(current_user, "company_id", None)
    if not company_code:
        raise HTTPException(status_code=400, detail="Admin is not linked to a company")

    suggestion_type = (body.get("type") or "").strip().lower()
    if suggestion_type not in ("technical", "general", "persona"):
        raise HTTPException(
            status_code=400,
            detail="'type' must be one of: technical, general, persona"
        )

    llm = get_llm()

    try:
        if suggestion_type == "technical":
            suggestion = await suggest_technical_prompt(db, company_code, llm)

        elif suggestion_type == "general":
            suggestion = await suggest_general_prompt(db, company_code, llm)

        else:  # persona
            roles = current_user.get_roles()
            user_role = roles[0] if roles else "viewer"
            suggestion = await suggest_user_persona(db, company_code, user_role, llm)

    except Exception as e:
        logger.error("Prompt suggestion failed: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to generate suggestion: {str(e)}")

    return {"type": suggestion_type, "suggestion": suggestion}


# ============ RBAC Admin Endpoints ============
@router.put("/admin/users/{user_id}/roles", tags=["Admin"])
async def update_user_roles(
    user_id: int,
    request: UpdateUserRolesRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Update a user's roles. Admin only."""
    if not current_user.is_admin():
        raise HTTPException(status_code=403, detail="Admin access required")
    
    stmt = select(User).where(User.id == user_id)
    result = await db.execute(stmt)
    target_user = result.scalar_one_or_none()
    
    if not target_user:
        raise HTTPException(status_code=404, detail="User not found")

    _ensure_admin_can_manage_target_user(
        current_user=current_user,
        target_user=target_user,
    )
    _ensure_current_user_can_assign_roles(
        current_user=current_user,
        roles=request.roles,
    )
    target_user.set_roles(request.roles)
    target_user.updated_at = datetime.now(timezone.utc)
    await db.commit()
    
    return {"message": "Roles updated", "user_id": user_id, "roles": target_user.get_roles()}

# ============ Member Management Endpoints ============

@router.post("/admin/members", response_model=MemberResponse, tags=["Members"])
async def create_member(
    request: CreateMemberRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Create a new member with roles and dashboard permissions. Admin only."""
    if not current_user.is_admin():
        raise HTTPException(status_code=403, detail="Admin access required")
    
    # Check if email already exists
    stmt = select(User).where(User.email == request.email)
    result = await db.execute(stmt)
    if result.scalar_one_or_none():
        raise HTTPException(status_code=400, detail="Email already registered")
    
    # Validate dashboard permissions ('none' = explicit exclusion)
    valid_perms = {'read', 'edit', 'delete', 'none'}
    for dashboard_id, perm in request.dashboard_permissions.items():
        if perm.lower() not in valid_perms:
            raise HTTPException(status_code=400, detail=f"Invalid permission '{perm}'. Must be one of: read, edit, delete, none")
    
    # Create user (inherit company_id from admin)
    _ensure_current_user_can_assign_roles(
        current_user=current_user,
        roles=request.roles,
    )
    new_user = User(
        username=request.email,
        email=request.email,
        name=request.name,
        hashed_password=get_password_hash(request.password),
        company_id=current_user.company_id,  # Inherit from admin
        is_active=1,
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc)
    )
    new_user.set_roles(request.roles)
    await _validate_department_for_company(
        db,
        company_code=current_user.company_id,
        department_id=request.department_id,
    )
    if request.sidebar_permissions is not None:
        # Enforce subset: admin can only grant permissions they themselves possess
        admin_perms = current_user.get_sidebar_permissions()
        for perm in request.sidebar_permissions:
            if perm not in admin_perms:
                raise HTTPException(
                    status_code=403, 
                    detail=f"Cannot grant sidebar permission '{perm}'. You do not have this permission."
                )
        new_user.set_sidebar_permissions(request.sidebar_permissions)
    
    # Set feedback access permission
    new_user.can_give_feedback = 1 if request.can_give_feedback else 0
    
    db.add(new_user)
    await db.flush()  # Get the user ID

    await upsert_user_department_assignment(
        db,
        user_id=new_user.id,
        company_code=current_user.company_id or "",
        department_id=request.department_id,
        assigned_by_user_id=current_user.id,
    )
    
    # Set user-specific dashboard permissions
    dashboard_perms_list = []
    if request.dashboard_permissions:
        for dashboard_id, perm in request.dashboard_permissions.items():
            # Tenant-scoped: a company admin may only grant permissions on
            # dashboards that belong to their own company.
            dashboard = await _load_tenant_scoped_dashboard(
                db, dashboard_id, current_user
            )
            if dashboard:
                user_perms = dashboard.get_user_permissions()
                user_perms[new_user.id] = perm.lower()
                dashboard.set_user_permissions(user_perms)
                dashboard_perms_list.append(MemberDashboardPermission(
                    dashboard_id=dashboard.id,
                    dashboard_name=dashboard.name,
                    permission=perm.lower()
                ))
    
    await db.commit()
    
    department_context_map = await get_user_department_context_map(
        db,
        user_ids=[new_user.id],
        company_code=current_user.company_id,
    )

    return _build_member_response(
        new_user,
        dashboard_perms_list,
        department_context_map.get(new_user.id),
    )


@router.get("/admin/members", tags=["Members"])
async def list_members(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    search: Optional[str] = Query(None, description="Search by name or email"),
    role_filter: Optional[str] = Query(None, description="Filter by role")
):
    """List all members with pagination. Admin only. Members are scoped to the current user's company."""
    if not current_user.is_admin():
        raise HTTPException(status_code=403, detail="Admin access required")
    
    # Restrict to same company: admin of company X only sees members of company X
    admin_company_id = current_user.company_id
    stmt = select(User).where(User.id != current_user.id)  # Exclude current admin
    if admin_company_id:
        stmt = stmt.where(User.company_id == admin_company_id)
    else:
        stmt = stmt.where(User.company_id.is_(None))
    if not current_user.is_superadmin():
        stmt = stmt.where(
            or_(
                User.roles.is_(None),
                ~User.roles.like('%"superadmin"%'),
            )
        )
    
    if search:
        search_pattern = f"%{search}%"
        stmt = stmt.where(
            or_(User.name.ilike(search_pattern), User.email.ilike(search_pattern))
        )
    
    # Get total count
    count_stmt = select(func.count()).select_from(stmt.subquery())
    total_result = await db.execute(count_stmt)
    total = total_result.scalar()
    
    # Apply pagination
    stmt = stmt.order_by(User.created_at.desc()).offset((page - 1) * limit).limit(limit)
    result = await db.execute(stmt)
    users = result.scalars().all()
    department_context_map = await get_user_department_context_map(
        db,
        user_ids=[user.id for user in users],
        company_code=admin_company_id,
    )
    
    # Get all dashboards for permission lookup (tenant-scoped)
    all_dashboards = await _load_tenant_scoped_dashboards(db, current_user)

    members = []
    for user in users:
        user_roles = user.get_roles()
        
        # Filter by role if specified
        if role_filter and role_filter not in user_roles:
            continue
        
        # Get user's dashboard permissions
        dashboard_perms = []
        for dashboard in all_dashboards.values():
            user_perms = dashboard.get_user_permissions()
            if user.id in user_perms:
                dashboard_perms.append(MemberDashboardPermission(
                    dashboard_id=dashboard.id,
                    dashboard_name=dashboard.name,
                    permission=user_perms[user.id]
                ))
        
        members.append(
            _build_member_response(
                user,
                dashboard_perms,
                department_context_map.get(user.id),
            )
        )
    
    return {
        "members": members,
        "total": total,
        "page": page,
        "pages": (total + limit - 1) // limit if total else 1
    }


@router.get("/admin/members/{member_id}", response_model=MemberResponse, tags=["Members"])
async def get_member(
    member_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Get a single member's details. Admin only."""
    if not current_user.is_admin():
        raise HTTPException(status_code=403, detail="Admin access required")
    
    stmt = select(User).where(User.id == member_id)
    result = await db.execute(stmt)
    user = result.scalar_one_or_none()
    
    if not user:
        raise HTTPException(status_code=404, detail="Member not found")

    _ensure_admin_can_manage_target_user(
        current_user=current_user,
        target_user=user,
    )
    # Get all dashboards and user's permissions (tenant-scoped)
    all_dashboards = list(
        (await _load_tenant_scoped_dashboards(db, current_user)).values()
    )

    dashboard_perms = []
    for dashboard in all_dashboards:
        user_perms = dashboard.get_user_permissions()
        if user.id in user_perms:
            dashboard_perms.append(MemberDashboardPermission(
                dashboard_id=dashboard.id,
                dashboard_name=dashboard.name,
                permission=user_perms[user.id]
            ))
    
    department_context_map = await get_user_department_context_map(
        db,
        user_ids=[user.id],
        company_code=current_user.company_id,
    )
    return _build_member_response(
        user,
        dashboard_perms,
        department_context_map.get(user.id),
    )


@router.put("/admin/members", tags=["Members"])
async def bulk_update_members(
    request: BulkUpdateMemberRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Bulk update roles, status, or permissions for multiple members. Admin only."""
    if not current_user.is_admin():
        raise HTTPException(status_code=403, detail="Admin access required")

    if request.roles is not None:
        _ensure_current_user_can_assign_roles(current_user=current_user, roles=request.roles)

    if request.sidebar_permissions is not None:
        admin_perms = current_user.get_sidebar_permissions()
        for perm in request.sidebar_permissions:
            if perm not in admin_perms:
                raise HTTPException(
                    status_code=403,
                    detail=f"Cannot grant sidebar permission '{perm}'. You do not have this permission.",
                )

    stmt = select(User).where(User.id.in_(request.member_ids))
    result = await db.execute(stmt)
    users = result.scalars().all()

    found_ids = {u.id for u in users}
    missing_ids = [mid for mid in request.member_ids if mid not in found_ids]

    updated = []
    skipped = []

    # Load dashboards once if needed
    all_dashboards: dict = {}
    if request.dashboard_permissions is not None:
        valid_perms = {"read", "edit", "delete", "none"}
        for perm in request.dashboard_permissions.values():
            if perm.lower() not in valid_perms:
                raise HTTPException(status_code=400, detail=f"Invalid permission '{perm}'")
        # Tenant-scoped: a company admin may only grant permissions on
        # dashboards belonging to their own company.
        all_dashboards = await _load_tenant_scoped_dashboards(db, current_user)

    for user in users:
        try:
            _ensure_admin_can_manage_target_user(current_user=current_user, target_user=user)
        except HTTPException:
            skipped.append(user.id)
            continue

        if request.name is not None:
            user.name = request.name
        if request.roles is not None:
            user.set_roles(request.roles)
        if request.is_active is not None:
            becoming_inactive = request.is_active == 0 and getattr(user, "is_active", 1) != 0
            user.is_active = request.is_active
            if becoming_inactive:
                await revoke_all_for_user(
                    db,
                    user,
                    reason="user_disabled",
                    event_type=EVENT_USER_DISABLED_REVOKE,
                    bump_token_version=True,
                    commit=False,
                )
        if request.can_give_feedback is not None:
            user.can_give_feedback = 1 if request.can_give_feedback else 0
        if request.sidebar_permissions is not None:
            user.set_sidebar_permissions(request.sidebar_permissions)
        if "department_id" in request.model_fields_set:
            await _validate_department_for_company(
                db,
                company_code=current_user.company_id,
                department_id=request.department_id,
            )
            await upsert_user_department_assignment(
                db,
                user_id=user.id,
                company_code=current_user.company_id or "",
                department_id=request.department_id,
                assigned_by_user_id=current_user.id,
            )
        if request.dashboard_permissions is not None:
            for dashboard in all_dashboards.values():
                perms = dashboard.get_user_permissions()
                if user.id in perms:
                    del perms[user.id]
                    dashboard.set_user_permissions(perms)
            for dashboard_id, perm in request.dashboard_permissions.items():
                if int(dashboard_id) in all_dashboards:
                    dashboard = all_dashboards[int(dashboard_id)]
                    perms = dashboard.get_user_permissions()
                    perms[user.id] = perm.lower()
                    dashboard.set_user_permissions(perms)

        user.updated_at = datetime.now(timezone.utc)
        updated.append(user.id)

    await db.commit()

    return {
        "updated": updated,
        "skipped": skipped,
        "not_found": missing_ids,
    }


@router.delete("/admin/members", tags=["Members"])
async def bulk_delete_members(
    request: BulkDeleteMemberRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Bulk soft-delete (deactivate) multiple members. Admin only."""
    if not current_user.is_admin():
        raise HTTPException(status_code=403, detail="Admin access required")

    if current_user.id in request.member_ids:
        raise HTTPException(status_code=400, detail="Cannot deactivate yourself")

    stmt = select(User).where(User.id.in_(request.member_ids))
    result = await db.execute(stmt)
    users = result.scalars().all()

    found_ids = {u.id for u in users}
    missing_ids = [mid for mid in request.member_ids if mid not in found_ids]

    deactivated = []
    skipped = []

    for user in users:
        try:
            _ensure_admin_can_manage_target_user(current_user=current_user, target_user=user)
        except HTTPException:
            skipped.append(user.id)
            continue
        user.is_active = 0
        user.updated_at = datetime.now(timezone.utc)
        await revoke_all_for_user(
            db,
            user,
            reason="user_disabled",
            event_type=EVENT_USER_DISABLED_REVOKE,
            bump_token_version=True,
            commit=False,
        )
        deactivated.append(user.id)

    await db.commit()

    return {
        "deactivated": deactivated,
        "skipped": skipped,
        "not_found": missing_ids,
    }


@router.put("/admin/members/{member_id}", response_model=MemberResponse, tags=["Members"])
async def update_member(
    member_id: int,
    request: UpdateMemberRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Update a member's roles, status, or dashboard permissions. Admin only."""
    if not current_user.is_admin():
        raise HTTPException(status_code=403, detail="Admin access required")
    
    stmt = select(User).where(User.id == member_id)
    result = await db.execute(stmt)
    user = result.scalar_one_or_none()
    
    if not user:
        raise HTTPException(status_code=404, detail="Member not found")

    _ensure_admin_can_manage_target_user(
        current_user=current_user,
        target_user=user,
    )
    # Update fields
    if request.name is not None:
        user.name = request.name
    if request.roles is not None:
        _ensure_current_user_can_assign_roles(
            current_user=current_user,
            roles=request.roles,
        )
        user.set_roles(request.roles)
    if request.is_active is not None:
        becoming_inactive = request.is_active == 0 and getattr(user, "is_active", 1) != 0
        user.is_active = request.is_active
        if becoming_inactive:
            await revoke_all_for_user(
                db,
                user,
                reason="user_disabled",
                event_type=EVENT_USER_DISABLED_REVOKE,
                bump_token_version=True,
                commit=False,
            )
    if "department_id" in request.model_fields_set:
        await _validate_department_for_company(
            db,
            company_code=current_user.company_id,
            department_id=request.department_id,
        )
        await upsert_user_department_assignment(
            db,
            user_id=user.id,
            company_code=current_user.company_id or "",
            department_id=request.department_id,
            assigned_by_user_id=current_user.id,
        )
    
    # Update feedback access permission
    if request.can_give_feedback is not None:
        user.can_give_feedback = 1 if request.can_give_feedback else 0
    
    user.updated_at = datetime.now(timezone.utc)
    
    # Update sidebar permissions
    if request.sidebar_permissions is not None:
        # Enforce subset: admin can only grant permissions they themselves possess
        admin_perms = current_user.get_sidebar_permissions()
        for perm in request.sidebar_permissions:
            if perm not in admin_perms:
                raise HTTPException(
                    status_code=403, 
                    detail=f"Cannot grant sidebar permission '{perm}'. You do not have this permission."
                )
        user.set_sidebar_permissions(request.sidebar_permissions)
    
    # Update dashboard permissions
    dashboard_perms = []
    if request.dashboard_permissions is not None:
        valid_perms = {'read', 'edit', 'delete', 'none'}
        
        # Get all dashboards (tenant-scoped)
        all_dashboards = await _load_tenant_scoped_dashboards(db, current_user)

        # First, remove user from all dashboards (clean slate)
        for dashboard in all_dashboards.values():
            user_perms = dashboard.get_user_permissions()
            if user.id in user_perms:
                del user_perms[user.id]
                dashboard.set_user_permissions(user_perms)

        # Then set new permissions
        for dashboard_id, perm in request.dashboard_permissions.items():
            if perm.lower() not in valid_perms:
                raise HTTPException(status_code=400, detail=f"Invalid permission '{perm}'")

            if int(dashboard_id) in all_dashboards:
                dashboard = all_dashboards[int(dashboard_id)]
                user_perms = dashboard.get_user_permissions()
                user_perms[user.id] = perm.lower()
                dashboard.set_user_permissions(user_perms)
                dashboard_perms.append(MemberDashboardPermission(
                    dashboard_id=dashboard.id,
                    dashboard_name=dashboard.name,
                    permission=perm.lower()
                ))
    else:
        # Get existing permissions for response (tenant-scoped)
        all_dashboards = await _load_tenant_scoped_dashboards(db, current_user)
        for dashboard in all_dashboards.values():
            user_perms = dashboard.get_user_permissions()
            if user.id in user_perms:
                dashboard_perms.append(MemberDashboardPermission(
                    dashboard_id=dashboard.id,
                    dashboard_name=dashboard.name,
                    permission=user_perms[user.id]
                ))
    
    await db.commit()
    
    department_context_map = await get_user_department_context_map(
        db,
        user_ids=[user.id],
        company_code=current_user.company_id,
    )
    return _build_member_response(
        user,
        dashboard_perms,
        department_context_map.get(user.id),
    )


@router.delete("/admin/members/{member_id}", tags=["Members"])
async def delete_member(
    member_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Soft delete (deactivate) a member. Admin only."""
    if not current_user.is_admin():
        raise HTTPException(status_code=403, detail="Admin access required")
    
    if member_id == current_user.id:
        raise HTTPException(status_code=400, detail="Cannot deactivate yourself")
    
    stmt = select(User).where(User.id == member_id)
    result = await db.execute(stmt)
    user = result.scalar_one_or_none()
    
    if not user:
        raise HTTPException(status_code=404, detail="Member not found")

    _ensure_admin_can_manage_target_user(
        current_user=current_user,
        target_user=user,
    )
    # Soft delete: set is_active to 0
    user.is_active = 0
    user.updated_at = datetime.now(timezone.utc)
    await revoke_all_for_user(
        db,
        user,
        reason="user_disabled",
        event_type=EVENT_USER_DISABLED_REVOKE,
        bump_token_version=True,
        commit=False,
    )
    await db.commit()
    
    return {"message": "Member deactivated successfully", "member_id": member_id}


@router.get("/admin/roles", tags=["Members"])
async def list_roles(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """List all available roles with member counts. Admin only."""
    if not current_user.is_admin():
        raise HTTPException(status_code=403, detail="Admin access required")
    
    # Get all users and collect roles for the current company
    stmt = select(User)
    if not current_user.is_superadmin():
        stmt = stmt.where(User.company_id == current_user.company_id)
    result = await db.execute(stmt)
    users = result.scalars().all()
    
    role_counts: Dict[str, int] = {}
    for user in users:
        for role in user.get_roles():
            role_counts[role] = role_counts.get(role, 0) + 1
    
    # Get all dynamic roles from Role table for the current company
    stmt_roles = select(Role)
    if not current_user.is_superadmin():
        stmt_roles = stmt_roles.where(or_(Role.company_code == current_user.company_id, Role.is_system == 1))
        
    result_roles = await db.execute(stmt_roles)
    db_roles = result_roles.scalars().all()
    
    for db_role in db_roles:
        if db_role.name not in role_counts:
            role_counts[db_role.name] = 0
            
    # Ensure system roles are always present
    for sys_role in SYSTEM_ROLES:
        if sys_role not in role_counts:
            role_counts[sys_role] = 0

    roles = [
        RoleResponse(
            name=role,
            is_system=role in SYSTEM_ROLES,
            member_count=count
        )
        for role, count in sorted(role_counts.items())
        if current_user.is_superadmin() or not _is_protected_platform_role(role)
    ]
    
    return {"roles": roles}


@router.post("/admin/roles", response_model=RoleResponse, tags=["Members"])
async def create_role(
    request: CreateRoleRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Create a custom role (validates format). Admin only."""
    if not current_user.is_admin():
        raise HTTPException(status_code=403, detail="Admin access required")
    
    role_name = request.name.lower().strip()
    _ensure_assignable_role_name(role_name)
    company_code = resolve_role_company_code(
        current_user,
        explicit_company_code=request.company_code,
    )
    
    # Validate format
    if not role_name.replace("_", "").replace("-", "").isalnum():
        raise HTTPException(status_code=400, detail="Role name must be alphanumeric (underscores and hyphens allowed)")
    
    if role_name in SYSTEM_ROLES:
        raise HTTPException(status_code=400, detail=f"'{role_name}' is a system role and cannot be created")
    
    # Check if role already exists in DB for this company
    stmt_role = select(Role).where(
        Role.name == role_name,
        Role.company_code == company_code,
    )
    result_role = await db.execute(stmt_role)
    if result_role.scalar_one_or_none():
        raise HTTPException(status_code=400, detail=f"Role '{role_name}' already exists")
    
    # Check if role already exists in User tags for this company
    stmt = select(User).where(User.company_id == company_code)
    result = await db.execute(stmt)
    users = result.scalars().all()
    
    existing_roles = set()
    for user in users:
        existing_roles.update(user.get_roles())
    
    if role_name in existing_roles:
        raise HTTPException(status_code=400, detail=f"Role '{role_name}' already exists")
    
    new_role = Role(name=role_name, is_system=0, company_code=company_code)
    db.add(new_role)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        if "ix_roles_name" in str(exc).lower() or "duplicate" in str(exc).lower():
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Role '{role_name}' already exists. If this is a different company, "
                    "apply migration 20260622_042_roles_unique_per_company.sql."
                ),
            ) from exc
        raise
    
    return RoleResponse(
        name=role_name,
        is_system=False,
        member_count=0
    )


@router.delete("/admin/roles/{role_name}", tags=["Members"])
async def delete_role(
    role_name: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Delete a custom role. Cannot delete system roles or roles currently assigned to members. Admin only."""
    if not current_user.is_admin():
        raise HTTPException(status_code=403, detail="Admin access required")
    
    role_name = role_name.lower().strip()
    _ensure_assignable_role_name(role_name)
    
    if role_name in SYSTEM_ROLES:
        raise HTTPException(status_code=400, detail=f"Cannot delete system role '{role_name}'")
    
    # Check if role exists in DB
    stmt_role = select(Role).where(Role.name == role_name)
    if not current_user.is_superadmin():
         stmt_role = stmt_role.where(Role.company_code == current_user.company_id)
         
    result_role = await db.execute(stmt_role)
    db_role = result_role.scalar_one_or_none()
    
    # Check if anyone in this company is currently assigned this role
    stmt_users = select(User)
    if not current_user.is_superadmin():
        stmt_users = stmt_users.where(User.company_id == current_user.company_id)
    result_users = await db.execute(stmt_users)
    users = result_users.scalars().all()
    
    for user in users:
        if role_name in user.get_roles():
            raise HTTPException(status_code=400, detail=f"Cannot delete role '{role_name}' because it is currently assigned to one or more members.")
            
    # Also check if it's assigned to any dashboard permissions in this company
    stmt_dashboards = select(Dashboard)
    if not current_user.is_superadmin():
        # Only check dashboards belonging to users in this company
        stmt_dashboards = stmt_dashboards.join(User, Dashboard.user_id == User.id).where(User.company_id == current_user.company_id)
    result_dashboards = await db.execute(stmt_dashboards)
    dashboards = result_dashboards.scalars().all()
    
    for dashboard in dashboards:
        visible_roles = [r.lower().strip() for r in dashboard.get_visible_roles()]
        if role_name in visible_roles:
            raise HTTPException(status_code=400, detail=f"Cannot delete role '{role_name}' because it is used in dashboard visibility permissions.")

    stmt_connections = select(Connection)
    if not current_user.is_superadmin():
        stmt_connections = stmt_connections.where(Connection.company_code == current_user.company_id)
    result_connections = await db.execute(stmt_connections)
    connections = result_connections.scalars().all()

    for connection in connections:
        allowed_roles = [r.lower().strip() for r in connection.get_role_permissions()]
        if role_name in allowed_roles:
            raise HTTPException(
                status_code=400,
                detail=f"Cannot delete role '{role_name}' because it is used in connection sharing permissions.",
            )
            
    # Delete from DB if it exists there
    if db_role:
        await db.delete(db_role)
        await db.commit()
        return {"message": f"Role '{role_name}' deleted successfully", "role": role_name}
    else:
        # If it doesn't exist in DB and is not assigned (which we checked above), it just doesn't exist at all
        raise HTTPException(status_code=404, detail=f"Role '{role_name}' not found")


@router.get("/roles", tags=["Roles"])
async def get_available_roles(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Get all available role tags for dashboard sharing. Accessible to all authenticated users."""
    # Get all users and collect unique roles for the current user's company
    stmt = select(User)
    if not current_user.is_superadmin():
        stmt = stmt.where(User.company_id == current_user.company_id)
    result = await db.execute(stmt)
    users = result.scalars().all()
    
    all_roles = set()
    for user in users:
        all_roles.update(user.get_roles())
        
    # Get all specific tags from Role table for the current user's company
    stmt_roles = select(Role)
    if not current_user.is_superadmin():
        stmt_roles = stmt_roles.where(or_(Role.company_code == current_user.company_id, Role.is_system == 1))
    result_roles = await db.execute(stmt_roles)
    for role in result_roles.scalars().all():
        all_roles.add(role.name)
    
    # Ensure system roles are always present
    all_roles.update(SYSTEM_ROLES)
    
    # Return sorted list of role names
    return {
        "roles": _filter_exposed_role_names(
            all_roles,
            include_protected=current_user.is_superadmin(),
        )
    }


@router.get("/admin/dashboards/permission-options", tags=["Members"])
async def get_dashboard_permission_options(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    cursor: int = Query(0, ge=0, description="Offset for pagination"),
    limit: int = Query(10, ge=1, le=50, description="Number of dashboards to return"),
    roles: Optional[str] = Query(None, description="Comma-separated roles to filter dashboards by visible_roles tags"),
    member_id: Optional[int] = Query(None, description="Member ID to load existing permissions for (omit for new member defaults)")
):
    """Get paginated list of dashboards for permission modal.
    
    Returns each dashboard with its `current_permission`:
    - For existing members (member_id provided): returns their actual stored permission.
    - For new members (no member_id): defaults to 'read' for every role-matched dashboard.
    - Dashboards explicitly set to 'none' will have current_permission=None (unchecked).
    
    Admin only.
    """
    if not current_user.is_admin():
        raise HTTPException(status_code=403, detail="Admin access required")
    
    # Parse roles filter
    role_filter_set = set(r.strip().lower() for r in roles.split(",") if r.strip()) if roles else None
    
    # Load existing member if editing
    target_user = None
    if member_id:
        stmt = select(User).where(User.id == member_id)
        result = await db.execute(stmt)
        target_user = result.scalar_one_or_none()
        if target_user is None:
            raise HTTPException(status_code=404, detail="Member not found")
        _ensure_admin_can_manage_target_user(
            current_user=current_user,
            target_user=target_user,
        )
    
    # Get all dashboards (need to filter in Python due to JSON column)
    stmt = select(Dashboard).order_by(Dashboard.name)
    if not current_user.is_superadmin():
        # Only fetch dashboards owned by users in the same company as the admin
        stmt = stmt.join(User, Dashboard.user_id == User.id).where(User.company_id == current_user.company_id)
    
    result = await db.execute(stmt)
    all_dashboards = result.scalars().all()
    
    # Filter by role tags if roles param provided
    # 'admin' is a super-role: bypass tag filtering and return all dashboards
    is_admin_role = role_filter_set and 'admin' in role_filter_set
    if role_filter_set and not is_admin_role:
        filtered_dashboards = []
        for d in all_dashboards:
            dashboard_roles = set(r.lower() for r in d.get_visible_roles())
            # Include ONLY if dashboard has any matching role tag
            if dashboard_roles.intersection(role_filter_set):
                filtered_dashboards.append(d)
    else:
        # No role filter, OR admin role selected -> return all dashboards
        filtered_dashboards = list(all_dashboards)
    
    total = len(filtered_dashboards)
    
    # Apply pagination
    paginated = filtered_dashboards[cursor:cursor + limit]
    
    # Pre-compute target user's roles for role-match fallback
    target_user_roles = set(r.lower() for r in target_user.get_roles()) if target_user else set()

    # Build options with current_permission
    options = []
    for d in paginated:
        current_perm = None
        
        if target_user:
            # Editing existing member: check stored permission first
            user_perms = d.get_user_permissions()
            perm_value = user_perms.get(target_user.id)
            
            if perm_value is not None:
                # Explicit stored permission: respect it
                # 'none' => admin explicitly revoked access => show as unchecked (None)
                # anything else => show the stored value
                if perm_value.lower() != 'none':
                    current_perm = perm_value.lower()
                # else: explicit 'none' -> current_perm stays None (unchecked)
            else:
                # No stored permission: fall back to role-based default
                # If the dashboard is role-matched for this member -> default 'read'
                dashboard_roles = set(r.lower() for r in d.get_visible_roles())
                if target_user_roles.intersection(dashboard_roles):
                    current_perm = 'read'
                # else: no role match, no stored perm -> current_perm stays None
        else:
            # New member: default all role-matched dashboards to 'read'
            if role_filter_set:
                # All dashboards here are role-matched (already filtered above)
                current_perm = 'read'
            else:
                # No role filter -> no default pre-selection
                current_perm = None
        
        options.append(DashboardPermissionOption(
            id=d.id,
            name=d.name,
            description=d.description,
            current_permission=current_perm
        ))
    
    next_cursor = cursor + limit if cursor + limit < total else None
    
    return {
        "dashboards": options,
        "next_cursor": next_cursor,
        "has_more": next_cursor is not None,
        "total": total
    }


# Human-readable labels for sidebar sections (used in admin UI)
SIDEBAR_SECTION_LABELS = {
    "chat": "Chat",
    "members": "Members",
    "dashboards": "Dashboards",
    "user_dashboards": "User Dashboards",
    "shared_with_me": "Shared with Me",
    "reports": "Reports",
    "user_reports": "User Reports",
    "admin_playground": "Admin Playground",
}


@router.get("/admin/sidebar-options", tags=["Members"])
async def get_sidebar_options(
    current_user: User = Depends(get_current_user)
):
    """Get all available sidebar sections for permission assignment. Admin only.
    Only returns the sections the current admin is allowed to access."""
    if not current_user.is_admin():
        raise HTTPException(status_code=403, detail="Admin access required")
    
    allowed_sections = current_user.get_sidebar_permissions()
    
    return {
        "sections": [
            {"key": key, "label": SIDEBAR_SECTION_LABELS.get(key, key)}
            for key in allowed_sections
        ]
    }


@router.put("/admin/members/{member_id}/sidebar-permissions", response_model=MemberResponse, tags=["Members"])
async def update_member_sidebar_permissions(
    member_id: int,
    request: UpdateSidebarPermissionsRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Update a member's sidebar permissions. Admin only.
    Admins can only assign sidebar permissions that they themselves possess."""
    if not current_user.is_admin():
        raise HTTPException(status_code=403, detail="Admin access required")
    
    stmt = select(User).where(User.id == member_id)
    result = await db.execute(stmt)
    user = result.scalar_one_or_none()
    
    if not user:
        raise HTTPException(status_code=404, detail="Member not found")

    _ensure_admin_can_manage_target_user(
        current_user=current_user,
        target_user=user,
    )
    # Enforce subset
    admin_perms = current_user.get_sidebar_permissions()
    for perm in request.sidebar_permissions:
        if perm not in admin_perms:
            raise HTTPException(
                status_code=403, 
                detail=f"Cannot grant sidebar permission '{perm}'. You do not have this permission."
            )
            
    user.set_sidebar_permissions(request.sidebar_permissions)
    user.updated_at = datetime.now(timezone.utc)
    
    await db.commit()
    await db.refresh(user)
    
    # We need to return MemberResponse which includes dashboard permissions
    all_dashboards = list(
        (await _load_tenant_scoped_dashboards(db, current_user)).values()
    )

    dashboard_perms = []
    for dashboard in all_dashboards:
        user_perms = dashboard.get_user_permissions()
        if user.id in user_perms:
            dashboard_perms.append(MemberDashboardPermission(
                dashboard_id=dashboard.id,
                dashboard_name=dashboard.name,
                permission=user_perms[user.id]
            ))
            
    department_context_map = await get_user_department_context_map(
        db,
        user_ids=[user.id],
        company_code=current_user.company_id,
    )
    return _build_member_response(
        user,
        dashboard_perms,
        department_context_map.get(user.id),
    )
