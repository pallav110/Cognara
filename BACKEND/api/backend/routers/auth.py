import logging
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import and_, func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from sqlalchemy.orm import load_only
from datetime import datetime, timedelta, timezone

from config.database import get_db
from config.settings import (
    ACCESS_TOKEN_EXPIRE_MINUTES,
    SUBDOMAIN_AUTH_ENFORCEMENT_ENABLED,
    SUBDOMAIN_AUTH_BYPASS_HOSTS,
    SUBDOMAIN_AUTH_BYPASS_SUFFIXES,
    WORKSPACE_ENVIRONMENT,
)
from models import (
    User,
    Company,
    CompanyConfig,
    KBPipelineRun,
    OrganizationOnboardingProfile,
    UserDepartmentAssignment,
    WorkDepartment,
    WorkCategory,
)
from schemas import (
    LoginRequest,
    LoginResponse,
    LogoutResponse,
    RefreshTokenRequest,
    SubscriptionTierResponse,
    TokenPairResponse,
    UserResponse,
    UserSettingsUpdate,
    WorkspaceResolutionResponse,
)
from utils.security import (
    verify_password, get_password_hash, verify_token
)
from core.dependencies import get_current_user
from services.alert_service import resync_user_alerts
from services.auth_session_service import (
    EVENT_LOGOUT,
    EVENT_LOGOUT_ALL,
    client_ip_from_request,
    create_session,
    revoke_all_for_user,
    revoke_session,
    rotate_session,
    user_agent_from_request,
)
from services.onboarding_service import (
    get_dummy_subscription_tier,
)
from services.persona_service import get_user_department_context_map
from services.workspace_service import (
    build_company_workspace_metadata,
    build_reserved_workspace_metadata,
    extract_email_domain,
    is_reserved_workspace_subdomain,
    normalize_workspace_domain_host,
    resolve_company_workspace_subdomain,
    workspace_routing_enabled,
)

router = APIRouter()
logger = logging.getLogger(__name__)

def _absolute_url(request: Request, maybe_relative_url: str | None) -> str | None:
    if not maybe_relative_url:
        return None
    if maybe_relative_url.startswith("http://") or maybe_relative_url.startswith("https://"):
        return maybe_relative_url
    base = str(request.base_url).rstrip("/")
    return f"{base}{maybe_relative_url}"


async def _get_user_department_context(
    db: AsyncSession,
    user_id: int,
    company_code: str | None,
) -> dict:
    if not company_code:
        return {}
    context_map = await get_user_department_context_map(
        db,
        user_ids=[user_id],
        company_code=company_code,
    )
    return context_map.get(user_id, {})


async def _fetch_user_connections_with_kb_run(
    db: AsyncSession,
    current_user: User,
) -> list[dict]:
    from routers.connections import _list_accessible_connections

    connections = await _list_accessible_connections(
        db=db,
        current_user=current_user,
        owned_only=False,
    )
    if not connections:
        return []

    connection_ids = [connection.id for connection in connections]
    ranked_runs = (
        select(
            KBPipelineRun.connection_id,
            KBPipelineRun.run_id,
            func.row_number().over(
                partition_by=KBPipelineRun.connection_id,
                order_by=(KBPipelineRun.created_at.desc(), KBPipelineRun.id.desc()),
            ).label("run_rank"),
        )
        .where(KBPipelineRun.connection_id.in_(connection_ids))
        .subquery()
    )
    stmt = select(ranked_runs.c.connection_id, ranked_runs.c.run_id).where(
        ranked_runs.c.run_rank == 1
    )
    rows = (await db.execute(stmt)).all()
    latest_run_by_connection = dict(rows)

    return [
        connection.model_copy(
            update={"last_kb_run_id": latest_run_by_connection.get(connection.id)}
        ).model_dump()
        for connection in connections
    ]


def _build_login_user_data(user: User) -> dict:
    return {
        "id": user.id,
        "user_id": getattr(user, "userid", None) or f"USER{user.id}",
        "name": getattr(user, "name", None) or user.username,
        "email": getattr(user, "email", None) or user.username,
        "phone_number": getattr(user, "phone_number", None),
        "company_id": getattr(user, "company_id", None) or "00001",
        "department_id": None,
        "department_name": None,
        "category_id": None,
        "category_name": None,
        "user_type": getattr(user, "user_type", None) or 0,
        "is_active": getattr(user, "is_active", None) or 1,
        "avatar": getattr(user, "avatar", None) or "avatar.png",
        "dashboard_refresh_frequency": getattr(user, "dashboard_refresh_frequency", "manual"),
        "created_at": getattr(user, "created_at", None) or datetime.now(),
        "updated_at": getattr(user, "updated_at", None) or datetime.now(),
        "company_logo_url": None,
        "company_avatar_url": None,
        "subdomain": None,
        "email_domain": None,
        "workspace_domain": None,
        "workspace_url": None,
        "login_url": None,
        "subscription_tier_key": None,
        "subscription_tier": None,
        "has_onboarded": False,
    }


def _resolve_subscription_tier_payload(
    company_code: str | None,
    tier_key: str | None,
) -> tuple[str | None, dict | None]:
    if not company_code:
        return None, None
    resolved_key = (tier_key or "starter").strip().lower() or "starter"
    return (
        resolved_key,
        SubscriptionTierResponse(**get_dummy_subscription_tier(resolved_key)).model_dump(),
    )


def _extract_workspace_subdomain_from_request(request: Request) -> str | None:
    if not workspace_routing_enabled():
        return None
    for hostname in _iter_workspace_candidate_hostnames(request):
        parts = [part for part in hostname.split(".") if part]
        if len(parts) >= 4 and parts[-3:] == ["beta", "spxbi", "ai"]:
            return parts[0]
        if len(parts) >= 3 and parts[-2:] == ["spxbi", "ai"]:
            return parts[0]
    return None


def _extract_workspace_host_from_request(request: Request) -> str | None:
    for hostname in _iter_workspace_candidate_hostnames(request):
        normalized = normalize_workspace_domain_host(hostname)
        if normalized:
            return normalized
    return None


def _iter_request_hostnames(request: Request) -> list[str]:
    headers = getattr(request, "headers", {}) or {}
    candidates = [
        str(getattr(request, "base_url", "") or ""),
        headers.get("origin", ""),
        headers.get("referer", ""),
        headers.get("host", ""),
    ]
    hostnames: list[str] = []
    for candidate in candidates:
        value = str(candidate or "").strip()
        if not value:
            continue
        parsed = urlparse(value if "://" in value else f"http://{value}")
        hostname = (parsed.hostname or "").strip().lower()
        if hostname and hostname not in hostnames:
            hostnames.append(hostname)
    return hostnames


def _iter_workspace_candidate_hostnames(request: Request) -> list[str]:
    candidates = []
    for hostname in _iter_request_hostnames(request):
        if hostname.startswith("api.") or hostname == "api":
            continue
        candidates.append(hostname)
    return candidates


def _should_bypass_subdomain_enforcement(request: Request) -> bool:
    if not workspace_routing_enabled():
        return True
    if not SUBDOMAIN_AUTH_ENFORCEMENT_ENABLED:
        return True
    for hostname in _iter_request_hostnames(request):
        if hostname in SUBDOMAIN_AUTH_BYPASS_HOSTS:
            return True
        if any(hostname.endswith(suffix) for suffix in SUBDOMAIN_AUTH_BYPASS_SUFFIXES):
            return True
    return False


async def _load_company_branding_urls(
    db: AsyncSession,
    request: Request,
    company_code: str | None,
) -> tuple[str | None, str | None]:
    if not company_code:
        return None, None

    stmt = (
        select(CompanyConfig)
        .options(
            load_only(
                CompanyConfig.id,
                CompanyConfig.company_code,
                CompanyConfig.logo_url,
                CompanyConfig.avatar_url,
            )
        )
        .where(CompanyConfig.company_code == company_code)
    )
    result = await db.execute(stmt)
    config = result.scalar_one_or_none()
    if not config:
        return None, None
    return _absolute_url(request, config.logo_url), _absolute_url(request, config.avatar_url)


@router.get("/auth/test-user")
async def test_user_exists(db: AsyncSession = Depends(get_db)):
    """Test endpoint to check if admin user exists"""
    try:
        stmt = select(User).where(User.username == "adminUser")
        result = await db.execute(stmt)
        admin_user = result.scalar_one_or_none()
        
        return {
            "admin_user_exists": admin_user is not None,
            "user_id": admin_user.id if admin_user else None,
            "username": admin_user.username if admin_user else None
        }
    except Exception as e:
        return {"error": str(e), "admin_user_exists": False}

@router.post("/auth/login", response_model=LoginResponse)
async def login(
    request: Request,
    login_request: LoginRequest,
    db: AsyncSession = Depends(get_db),
):
    try:
        login_started_at = datetime.now(timezone.utc)

        stmt = (
            select(
                User,
                Company.name.label("company_name"),
                CompanyConfig.logo_url.label("company_logo_url"),
                CompanyConfig.avatar_url.label("company_avatar_url"),
                CompanyConfig.general_prompt.label("company_general_prompt"),
                CompanyConfig.technical_prompt.label("company_technical_prompt"),
                OrganizationOnboardingProfile.subdomain.label("company_subdomain"),
                OrganizationOnboardingProfile.staging_workspace_domain.label("company_staging_workspace_domain"),
                OrganizationOnboardingProfile.production_workspace_domain.label("company_production_workspace_domain"),
                OrganizationOnboardingProfile.primary_admin_email.label("company_primary_admin_email"),
                OrganizationOnboardingProfile.subscription_tier_key.label("subscription_tier_key"),
                OrganizationOnboardingProfile.has_onboarded.label("company_has_onboarded"),
                UserDepartmentAssignment.department_id.label("department_id"),
                WorkDepartment.name.label("department_name"),
                WorkDepartment.category_id.label("category_id"),
                WorkCategory.name.label("category_name"),
            )
            .options(
                load_only(
                    User.id,
                    User.username,
                    User.hashed_password,
                    User.user_id,
                    User.name,
                    User.email,
                    User.phone_number,
                    User.company_id,
                    User.user_type,
                    User.is_active,
                    User.avatar,
                    User.dashboard_refresh_frequency,
                    User.roles,
                    User.sidebar_permissions,
                    User.can_give_feedback,
                    User.token_version,
                    User.created_at,
                    User.updated_at,
                )
            )
            .outerjoin(Company, Company.code == User.company_id)
            .outerjoin(CompanyConfig, CompanyConfig.company_code == User.company_id)
            .outerjoin(
                OrganizationOnboardingProfile,
                OrganizationOnboardingProfile.company_code == User.company_id,
            )
            .outerjoin(
                UserDepartmentAssignment,
                and_(
                    UserDepartmentAssignment.user_id == User.id,
                    UserDepartmentAssignment.company_code == User.company_id,
                ),
            )
            .outerjoin(WorkDepartment, WorkDepartment.id == UserDepartmentAssignment.department_id)
            .outerjoin(WorkCategory, WorkCategory.id == WorkDepartment.category_id)
            .where(User.username == login_request.email)
        )
        result = await db.execute(stmt)
        login_row = result.first()
        user = login_row[0] if login_row else None
        
        if not user:
            raise HTTPException(status_code=401, detail="Invalid email or password")
        
        if not verify_password(login_request.password, user.hashed_password):
            raise HTTPException(status_code=401, detail="Invalid email or password")
            
        if getattr(user, 'is_active', 1) == 0:
            raise HTTPException(status_code=401, detail="Inactive user")
        
        user_data = _build_login_user_data(user)
        company_code = getattr(user, "company_id", None)
        company_name = getattr(login_row, "company_name", None)
        user_data["company_logo_url"] = _absolute_url(request, getattr(login_row, "company_logo_url", None))
        user_data["company_avatar_url"] = _absolute_url(request, getattr(login_row, "company_avatar_url", None))
        user_data["general_prompt"] = getattr(login_row, "company_general_prompt", None)
        user_data["technical_prompt"] = getattr(login_row, "company_technical_prompt", None)
        user_data.update(
            build_company_workspace_metadata(
                company_code=company_code,
                company_name=company_name,
                stored_subdomain=getattr(login_row, "company_subdomain", None),
                primary_admin_email=getattr(login_row, "company_primary_admin_email", None),
                staging_workspace_domain=getattr(login_row, "company_staging_workspace_domain", None),
                production_workspace_domain=getattr(login_row, "company_production_workspace_domain", None),
            )
        )
        (
            user_data["subscription_tier_key"],
            user_data["subscription_tier"],
        ) = _resolve_subscription_tier_payload(
            company_code,
            getattr(login_row, "subscription_tier_key", None),
        )
        user_data["has_onboarded"] = bool(getattr(login_row, "company_has_onboarded", 0)) if login_row else False
        requested_subdomain = resolve_company_workspace_subdomain(
            company_code=None,
            company_name=None,
            stored_subdomain=login_request.subdomain or _extract_workspace_subdomain_from_request(request),
        )
        requested_workspace_host = _extract_workspace_host_from_request(request)
        expected_subdomain = user_data.get("subdomain")
        expected_workspace_domain = normalize_workspace_domain_host(user_data.get("workspace_domain"))
        reserved_workspace_login = bool(requested_subdomain and is_reserved_workspace_subdomain(requested_subdomain) and user.is_admin())
        workspace_host_matches = bool(
            requested_workspace_host
            and expected_workspace_domain
            and requested_workspace_host == expected_workspace_domain
        )
        if (
            company_code
            and (expected_subdomain or expected_workspace_domain)
            and not _should_bypass_subdomain_enforcement(request)
            and not reserved_workspace_login
            and not workspace_host_matches
            and requested_subdomain != expected_subdomain
        ):
            raise HTTPException(
                status_code=403,
                detail="Please log in from your assigned company subdomain.",
            )
        user_data["department_id"] = getattr(login_row, "department_id", None)
        user_data["department_name"] = getattr(login_row, "department_name", None)
        user_data["category_id"] = getattr(login_row, "category_id", None)
        user_data["category_name"] = getattr(login_row, "category_name", None)
        user_data["connections"] = await _fetch_user_connections_with_kb_run(db, user)

        token_bundle = await create_session(
            db,
            user,
            ip=client_ip_from_request(request),
            user_agent=user_agent_from_request(request),
        )

        elapsed_ms = (datetime.now(timezone.utc) - login_started_at).total_seconds() * 1000
        logger.info(
            "Login fast-path complete for user_id=%s company=%s in %.2fms",
            user.id,
            company_code,
            elapsed_ms,
        )

        return LoginResponse(
            access_token=token_bundle["access_token"],
            refresh_token=token_bundle["refresh_token"],
            token_type="bearer",
            user=user_data,
            roles=user.get_roles(),  # RBAC: Include user roles
            sidebar_permissions=user.get_sidebar_permissions(),  # Sidebar access control
            can_give_feedback=bool(getattr(user, 'can_give_feedback', 1)),  # Feedback access control
            expires_in=token_bundle["expires_in"],
        )
        
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Login error for email=%s", login_request.email)
        raise HTTPException(status_code=500, detail="Internal server error during login")


@router.post("/auth/refresh", response_model=TokenPairResponse)
async def refresh_access_token(
    request: Request,
    body: RefreshTokenRequest,
    db: AsyncSession = Depends(get_db),
):
    """Rotate refresh token: revoke old session, issue new access+refresh pair."""
    tokens = await rotate_session(
        db,
        body.refresh_token,
        ip=client_ip_from_request(request),
        user_agent=user_agent_from_request(request),
    )
    return TokenPairResponse(
        access_token=tokens["access_token"],
        refresh_token=tokens["refresh_token"],
        token_type="bearer",
        expires_in=tokens["expires_in"],
    )


@router.post("/auth/logout", response_model=LogoutResponse)
async def logout(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Revoke the current auth session (logout this device)."""
    auth_header = request.headers.get("authorization") or ""
    raw_token = auth_header[7:].strip() if auth_header.lower().startswith("bearer ") else ""
    payload = verify_token(raw_token) if raw_token else None
    session_id = payload.get("jti") if payload else None
    if session_id:
        await revoke_session(
            db,
            session_id,
            reason="logout",
            user_id=current_user.id,
            ip=client_ip_from_request(request),
            event_type=EVENT_LOGOUT,
            commit=True,
        )
    return LogoutResponse(message="Logged out", revoked=bool(session_id))


@router.post("/auth/logout-all", response_model=LogoutResponse)
async def logout_all(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Revoke all sessions for the current user and bump token_version."""
    await revoke_all_for_user(
        db,
        current_user,
        reason="logout_all",
        event_type=EVENT_LOGOUT_ALL,
        ip=client_ip_from_request(request),
        bump_token_version=True,
        commit=True,
    )
    return LogoutResponse(message="Logged out from all sessions", revoked=True)


@router.get("/auth/me", response_model=UserResponse)
async def get_current_user_info(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Get current user information including company branding URLs."""
    user_response = UserResponse.from_orm(current_user)
    payload = user_response.model_dump()

    company_code = getattr(current_user, "company_id", None)
    if company_code:
        subscription_tier_key = None
        stmt = (
            select(
                CompanyConfig,
                Company.name.label("company_name"),
                OrganizationOnboardingProfile.subdomain.label("company_subdomain"),
                OrganizationOnboardingProfile.staging_workspace_domain.label("company_staging_workspace_domain"),
                OrganizationOnboardingProfile.production_workspace_domain.label("company_production_workspace_domain"),
                OrganizationOnboardingProfile.primary_admin_email.label("company_primary_admin_email"),
                OrganizationOnboardingProfile.subscription_tier_key.label("subscription_tier_key"),
                OrganizationOnboardingProfile.has_onboarded.label("company_has_onboarded"),
            )
            .outerjoin(Company, Company.code == CompanyConfig.company_code)
            .outerjoin(
                OrganizationOnboardingProfile,
                OrganizationOnboardingProfile.company_code == CompanyConfig.company_code,
            )
            .where(CompanyConfig.company_code == company_code)
        )
        result = await db.execute(stmt)
        row = result.first()
        config = row[0] if row else None
        if config:
            payload["company_logo_url"] = _absolute_url(request, config.logo_url)
            payload["company_avatar_url"] = _absolute_url(request, config.avatar_url)
            payload["general_prompt"] = config.general_prompt
            payload["technical_prompt"] = config.technical_prompt
        payload.update(
            build_company_workspace_metadata(
                company_code=company_code,
                company_name=getattr(row, "company_name", None) if row else None,
                stored_subdomain=getattr(row, "company_subdomain", None) if row else None,
                primary_admin_email=getattr(row, "company_primary_admin_email", None) if row else None,
                staging_workspace_domain=getattr(row, "company_staging_workspace_domain", None) if row else None,
                production_workspace_domain=getattr(row, "company_production_workspace_domain", None) if row else None,
            )
        )
        subscription_tier_key = getattr(row, "subscription_tier_key", None) if row else None
        if row is None:
            onboarding_result = await db.execute(
                select(
                    Company.name.label("company_name"),
                    OrganizationOnboardingProfile.subdomain.label("company_subdomain"),
                    OrganizationOnboardingProfile.staging_workspace_domain.label("company_staging_workspace_domain"),
                    OrganizationOnboardingProfile.production_workspace_domain.label("company_production_workspace_domain"),
                    OrganizationOnboardingProfile.primary_admin_email.label("company_primary_admin_email"),
                    OrganizationOnboardingProfile.subscription_tier_key.label("subscription_tier_key"),
                    OrganizationOnboardingProfile.has_onboarded.label("company_has_onboarded"),
                )
                .select_from(OrganizationOnboardingProfile)
                .outerjoin(Company, Company.code == OrganizationOnboardingProfile.company_code)
                .where(OrganizationOnboardingProfile.company_code == company_code)
            )
            onboarding_row = onboarding_result.first()
            subscription_tier_key = (
                getattr(onboarding_row, "subscription_tier_key", None) if onboarding_row else None
            )
            payload.update(
                build_company_workspace_metadata(
                    company_code=company_code,
                    company_name=getattr(onboarding_row, "company_name", None) if onboarding_row else None,
                    stored_subdomain=getattr(onboarding_row, "company_subdomain", None) if onboarding_row else None,
                    primary_admin_email=getattr(onboarding_row, "company_primary_admin_email", None) if onboarding_row else None,
                    staging_workspace_domain=getattr(onboarding_row, "company_staging_workspace_domain", None) if onboarding_row else None,
                    production_workspace_domain=getattr(onboarding_row, "company_production_workspace_domain", None) if onboarding_row else None,
                )
            )
            payload["has_onboarded"] = bool(getattr(onboarding_row, "company_has_onboarded", 0)) if onboarding_row else False
        else:
            payload["has_onboarded"] = bool(getattr(row, "company_has_onboarded", 0))
        (
            payload["subscription_tier_key"],
            payload["subscription_tier"],
        ) = _resolve_subscription_tier_payload(
            company_code,
            subscription_tier_key,
        )

        department_context = await _get_user_department_context(
            db,
            current_user.id,
            company_code,
        )
        payload.update(department_context)

    payload["connections"] = await _fetch_user_connections_with_kb_run(db, current_user)
    user_response = UserResponse(**payload)

    return user_response


@router.get("/auth/workspace/resolve", response_model=WorkspaceResolutionResponse)
async def resolve_workspace(
    request: Request,
    email: str | None = Query(None, description="User email to resolve workspace redirect metadata."),
    subdomain: str | None = Query(None, description="Workspace subdomain to resolve branding and redirect metadata."),
    domain: str | None = Query(None, description="Workspace domain host to resolve branding and redirect metadata."),
    db: AsyncSession = Depends(get_db),
):
    normalized_email_domain = extract_email_domain(email)
    normalized_domain = normalize_workspace_domain_host(
        domain or (subdomain if subdomain and "." in subdomain else None)
    )
    normalized_subdomain = None
    if not normalized_domain:
        normalized_subdomain = resolve_company_workspace_subdomain(
            company_code=None,
            company_name=None,
            stored_subdomain=subdomain,
        )
    if not normalized_email_domain and not normalized_subdomain and not normalized_domain:
        raise HTTPException(status_code=400, detail="Provide email, subdomain, or domain.")

    if not workspace_routing_enabled():
        return WorkspaceResolutionResponse(
            found=False,
            reserved=False,
            environment=WORKSPACE_ENVIRONMENT,
            reason="Workspace routing is active only in staging and production.",
        )

    if normalized_subdomain and is_reserved_workspace_subdomain(normalized_subdomain):
        reserved_payload = build_reserved_workspace_metadata(normalized_subdomain)
        return WorkspaceResolutionResponse(
            found=True,
            reserved=True,
            environment=WORKSPACE_ENVIRONMENT,
            company_code=reserved_payload["company_code"],
            company_name=reserved_payload["company_name"],
            subdomain=reserved_payload["subdomain"],
            email_domain=reserved_payload["email_domain"],
            workspace_domain=reserved_payload["workspace_domain"],
            workspace_url=reserved_payload["workspace_url"],
            login_url=reserved_payload["login_url"],
            company_logo_url=reserved_payload["company_logo_url"],
            company_avatar_url=reserved_payload["company_avatar_url"],
        )

    if normalized_domain:
        reserved_payload = build_reserved_workspace_metadata()
        if normalized_domain == normalize_workspace_domain_host(reserved_payload["workspace_domain"]):
            return WorkspaceResolutionResponse(
                found=True,
                reserved=True,
                environment=WORKSPACE_ENVIRONMENT,
                company_code=reserved_payload["company_code"],
                company_name=reserved_payload["company_name"],
                subdomain=reserved_payload["subdomain"],
                email_domain=reserved_payload["email_domain"],
                workspace_domain=reserved_payload["workspace_domain"],
                workspace_url=reserved_payload["workspace_url"],
                login_url=reserved_payload["login_url"],
                company_logo_url=reserved_payload["company_logo_url"],
                company_avatar_url=reserved_payload["company_avatar_url"],
            )

    row = None
    if normalized_domain:
        domain_result = await db.execute(
            select(
                Company,
                CompanyConfig.logo_url.label("company_logo_url"),
                CompanyConfig.avatar_url.label("company_avatar_url"),
                OrganizationOnboardingProfile.subdomain.label("company_subdomain"),
                OrganizationOnboardingProfile.staging_workspace_domain.label("company_staging_workspace_domain"),
                OrganizationOnboardingProfile.production_workspace_domain.label("company_production_workspace_domain"),
                OrganizationOnboardingProfile.primary_admin_email.label("company_primary_admin_email"),
            )
            .join(
                OrganizationOnboardingProfile,
                OrganizationOnboardingProfile.company_code == Company.code,
            )
            .outerjoin(CompanyConfig, CompanyConfig.company_code == Company.code)
            .where(
                (OrganizationOnboardingProfile.staging_workspace_domain == normalized_domain)
                | (OrganizationOnboardingProfile.production_workspace_domain == normalized_domain)
            )
        )
        row = domain_result.first()

    if row is None and normalized_subdomain:
        subdomain_result = await db.execute(
            select(
                Company,
                CompanyConfig.logo_url.label("company_logo_url"),
                CompanyConfig.avatar_url.label("company_avatar_url"),
                OrganizationOnboardingProfile.subdomain.label("company_subdomain"),
                OrganizationOnboardingProfile.staging_workspace_domain.label("company_staging_workspace_domain"),
                OrganizationOnboardingProfile.production_workspace_domain.label("company_production_workspace_domain"),
                OrganizationOnboardingProfile.primary_admin_email.label("company_primary_admin_email"),
            )
            .join(
                OrganizationOnboardingProfile,
                OrganizationOnboardingProfile.company_code == Company.code,
            )
            .outerjoin(CompanyConfig, CompanyConfig.company_code == Company.code)
            .where(OrganizationOnboardingProfile.subdomain == normalized_subdomain)
        )
        row = subdomain_result.first()

    if row is None and normalized_email_domain:
        domain_result = await db.execute(
            select(
                Company,
                CompanyConfig.logo_url.label("company_logo_url"),
                CompanyConfig.avatar_url.label("company_avatar_url"),
                OrganizationOnboardingProfile.subdomain.label("company_subdomain"),
                OrganizationOnboardingProfile.staging_workspace_domain.label("company_staging_workspace_domain"),
                OrganizationOnboardingProfile.production_workspace_domain.label("company_production_workspace_domain"),
                OrganizationOnboardingProfile.primary_admin_email.label("company_primary_admin_email"),
            )
            .join(User, User.company_id == Company.code)
            .join(
                OrganizationOnboardingProfile,
                OrganizationOnboardingProfile.company_code == Company.code,
            )
            .outerjoin(CompanyConfig, CompanyConfig.company_code == Company.code)
            .where(
                func.lower(User.email).like(
                    f"%@{normalized_email_domain}"
                )
            )
        )
        matches = domain_result.all()
        if len(matches) > 1:
            return WorkspaceResolutionResponse(
                found=False,
                reserved=False,
                environment=WORKSPACE_ENVIRONMENT,
                reason="Multiple workspaces matched this email domain. Please use your company workspace link.",
            )
        row = matches[0] if matches else None

    if row is None:
        return WorkspaceResolutionResponse(
            found=False,
            reserved=False,
            environment=WORKSPACE_ENVIRONMENT,
            reason="No workspace matched the provided email or subdomain.",
        )

    company = row[0]
    workspace_metadata = build_company_workspace_metadata(
        company_code=company.code,
        company_name=company.name,
        stored_subdomain=getattr(row, "company_subdomain", None),
        primary_admin_email=getattr(row, "company_primary_admin_email", None),
        staging_workspace_domain=getattr(row, "company_staging_workspace_domain", None),
        production_workspace_domain=getattr(row, "company_production_workspace_domain", None),
    )
    return WorkspaceResolutionResponse(
        found=True,
        reserved=False,
        environment=WORKSPACE_ENVIRONMENT,
        company_code=company.code,
        company_name=company.name,
        subdomain=workspace_metadata["subdomain"],
        email_domain=workspace_metadata["email_domain"],
        workspace_domain=workspace_metadata["workspace_domain"],
        workspace_url=workspace_metadata["workspace_url"],
        login_url=workspace_metadata["login_url"],
        company_logo_url=_absolute_url(request, getattr(row, "company_logo_url", None)),
        company_avatar_url=_absolute_url(request, getattr(row, "company_avatar_url", None)),
    )

@router.put("/auth/settings", response_model=UserResponse)
async def update_user_settings(
    settings: UserSettingsUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Update user profile settings including dashboard refresh preference."""
    stmt = select(User).where(User.id == current_user.id)
    result = await db.execute(stmt)
    user = result.scalar_one_or_none()

    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    
    # Update fields if provided
    if settings.dashboard_refresh_frequency is not None:
        user.dashboard_refresh_frequency = settings.dashboard_refresh_frequency

    if settings.name is not None:
        user.name = settings.name

    if settings.notification_email is not None:
        user.set_notification_emails(settings.notification_email)

    user.updated_at = datetime.now(timezone.utc)

    await db.commit()
    await db.refresh(user)
    
    # Trigger Redis Resync
    await resync_user_alerts(user.id, db)

    response = UserResponse.from_orm(user)
    payload = response.model_dump()
    department_context = await _get_user_department_context(
        db,
        user.id,
        getattr(user, "company_id", None),
    )
    payload.update(department_context)
    return UserResponse(**payload)
