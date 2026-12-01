import json
import re
from typing import Any, Dict, Optional, List
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, status, UploadFile, File, Form, Request, BackgroundTasks
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, or_
from pathlib import Path
from pydantic import ValidationError

from config.database import get_db, db_manager
from core.dependencies import get_current_user
from schemas import (
    CompanyCreate,
    CompanyUpdate,
    CompanyResponse,
    CompanyDetailResponse,
    CompanyIndustryResponse,
    CompanyAITextGenerationRequest,
    CompanyAITextGenerationResponse,
    MemberResponse,
    CreateMemberRequest,
    SuperadminUpdateMemberRequest,
    UpdateMemberRequest,
    MemberDashboardPermission,
    CompanyConfigResponse,
    CompanyConfigFileResponse,
    OrganizationOnboardingResponse,
    RuntimeSettingsResponse,
    RuntimeSettingsUpdateRequest,
    SubdomainAvailabilityResponse,
    SubscriptionTierResponse,
    UpdateSidebarPermissionsRequest,
)
from models import (
    User,
    Company,
    CompanyConfig,
    CompanyConfigDocument,
    Dashboard,
    OrganizationOnboardingProfile,
    SIDEBAR_SECTIONS,
    WorkCategory,
    WorkDepartment,
)
from services.s3_storage import (
    upload_company_image_to_s3,
    upload_company_document_to_s3_with_key,
    delete_company_document_from_s3,
    extract_s3_key_from_url,
)
from services.document_context import (
    refresh_company_document_context_from_url,
)
from services.onboarding_service import (
    default_company_subdomain,
    generate_temporary_password,
    get_dummy_subscription_tier,
    list_dummy_subscription_tiers,
    normalize_company_subdomain,
    send_onboarding_credentials_email,
)
from services.runtime_settings import (
    build_runtime_settings_response_payload,
    ensure_runtime_settings_cache_loaded,
    get_tres_proxy_user_ids,
    refresh_runtime_settings_cache,
    upsert_runtime_settings,
)
from services.tres_proxy_bootstrap import bootstrap_new_tres_proxy_users
from services.persona_service import (
    get_user_department_context_map,
    upsert_user_department_assignment,
)
from services.llm_provider import get_llm_lite
from utils.security import get_password_hash
from services.auth_session_service import (
    EVENT_PASSWORD_RESET_REVOKE,
    EVENT_USER_DISABLED_REVOKE,
    revoke_all_for_user,
)
from services.vector_db import delete_embeddings_by_source, delete_file_embeddings
from services.workspace_service import (
    build_company_workspace_metadata,
    build_workspace_domain,
    build_workspace_login_url,
    build_workspace_url,
    is_reserved_workspace_subdomain,
)


router = APIRouter(prefix="/superadmin", tags=["Superadmin"])


_COMPANY_CODE_CHARS = re.compile(r"[^A-Z0-9]+")


def _normalize_optional_text(value: Any) -> Optional[str]:
    if value is None:
        return None
    normalized = str(value).strip()
    return normalized or None


def _normalize_string_input(value: Any) -> Optional[str]:
    if value is None:
        return None
    return str(value).strip()


def _first_nonempty_form_value(form: Any, *keys: str) -> Any:
    for key in keys:
        values = form.getlist(key) if hasattr(form, "getlist") else [form.get(key)]
        for value in values:
            if value is None:
                continue
            if getattr(value, "filename", None) is not None and hasattr(value, "read"):
                return value
            if str(value).strip():
                return value
    return None


def _extract_first_upload(form: Any, *keys: str) -> Optional[UploadFile]:
    value = _first_nonempty_form_value(form, *keys)
    if value is not None and getattr(value, "filename", None) is not None and hasattr(value, "read"):
        return value
    return None


def _extract_upload_list(form: Any, *keys: str) -> List[UploadFile]:
    uploads: List[UploadFile] = []
    for key in keys:
        for item in form.getlist(key):
            if getattr(item, "filename", None) is not None and hasattr(item, "read"):
                uploads.append(item)
    return uploads


def _parse_remove_config_file_ids(raw_values: List[object]) -> List[int]:
    normalized_ids: List[int] = []
    seen_ids: set[int] = set()

    for raw in raw_values:
        if raw is None:
            continue

        candidate_values: List[object]
        if isinstance(raw, list):
            candidate_values = raw
        else:
            text = str(raw).strip()
            if not text:
                continue
            if text.startswith("[") and text.endswith("]"):
                try:
                    parsed = json.loads(text)
                except json.JSONDecodeError as exc:
                    raise HTTPException(
                        status_code=422,
                        detail="remove_config_file_ids must be a JSON array, comma-separated list, or repeated form field.",
                    ) from exc
                candidate_values = parsed if isinstance(parsed, list) else [parsed]
            elif "," in text:
                candidate_values = [part.strip() for part in text.split(",")]
            else:
                candidate_values = [text]

        for candidate in candidate_values:
            if candidate is None:
                continue
            candidate_text = str(candidate).strip()
            if not candidate_text:
                continue
            try:
                parsed_id = int(candidate_text)
            except ValueError as exc:
                raise HTTPException(
                    status_code=422,
                    detail="remove_config_file_ids must contain integer file ids.",
                ) from exc
            if parsed_id <= 0 or parsed_id in seen_ids:
                continue
            normalized_ids.append(parsed_id)
            seen_ids.add(parsed_id)

    return normalized_ids


async def _extract_remove_config_file_ids(request: Request) -> List[int]:
    content_type = (request.headers.get("content-type") or "").lower()
    raw_values: List[object] = []

    if "multipart/form-data" in content_type or "application/x-www-form-urlencoded" in content_type:
        form = await request.form()
        for key in (
            "remove_config_file_ids",
            "remove_config_file_ids[]",
            "deleted_file_ids",
            "deleted_file_ids[]",
        ):
            raw_values.extend(form.getlist(key))
    else:
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        for key in (
            "remove_config_file_ids",
            "deleted_file_ids",
        ):
            value = payload.get(key)
            if value is None:
                continue
            if isinstance(value, list):
                raw_values.extend(value)
            else:
                raw_values.append(value)
    return _parse_remove_config_file_ids(raw_values)


def _generated_company_code_seed(name: str) -> str:
    normalized_name = _COMPANY_CODE_CHARS.sub("", (name or "").upper())
    if not normalized_name:
        normalized_name = "COMPANY"
    return normalized_name[:10]


async def _subdomain_exists(
    db: AsyncSession,
    *,
    subdomain: str,
    exclude_company_code: Optional[str] = None,
) -> bool:
    normalized_subdomain = normalize_company_subdomain(subdomain)
    if not normalized_subdomain:
        return False
    if is_reserved_workspace_subdomain(normalized_subdomain):
        return True

    onboarding_stmt = select(OrganizationOnboardingProfile).where(
        OrganizationOnboardingProfile.subdomain == normalized_subdomain
    )
    if exclude_company_code:
        onboarding_stmt = onboarding_stmt.where(
            OrganizationOnboardingProfile.company_code != exclude_company_code
        )
    onboarding_result = await db.execute(onboarding_stmt)
    if onboarding_result.scalar_one_or_none() is not None:
        return True

    company_stmt = select(Company).where(func.lower(Company.code) == normalized_subdomain)
    if exclude_company_code:
        company_stmt = company_stmt.where(Company.code != exclude_company_code)
    company_result = await db.execute(company_stmt)
    return company_result.scalar_one_or_none() is not None


async def _build_unique_subdomain_candidate(
    db: AsyncSession,
    *,
    requested_subdomain: Optional[str],
    company_code: Optional[str],
    company_name: Optional[str],
    exclude_company_code: Optional[str] = None,
    auto_suffix: bool = True,
) -> str:
    normalized = normalize_company_subdomain(requested_subdomain) or default_company_subdomain(
        company_code=company_code,
        company_name=company_name,
    )
    if not normalized:
        raise HTTPException(status_code=400, detail="A valid subdomain could not be generated.")

    candidate = normalized
    suffix = 2
    while await _subdomain_exists(
        db,
        subdomain=candidate,
        exclude_company_code=exclude_company_code,
    ):
        if not auto_suffix:
            raise HTTPException(status_code=400, detail="Subdomain already exists")
        suffix_text = f"-{suffix}"
        candidate = f"{normalized[: max(1, 63 - len(suffix_text))].rstrip('-')}{suffix_text}"
        suffix += 1
    return candidate


async def _resolve_company_code(
    db: AsyncSession,
    *,
    requested_code: Optional[str],
    company_name: str,
) -> str:
    if requested_code:
        normalized_requested_code = requested_code.strip()
        if not normalized_requested_code:
            raise HTTPException(status_code=400, detail="Company code cannot be empty")
        existing_stmt = select(Company).where(Company.code == normalized_requested_code)
        existing = await db.execute(existing_stmt)
        if existing.scalar_one_or_none():
            raise HTTPException(status_code=400, detail="Company code already exists")
        return normalized_requested_code

    seed = _generated_company_code_seed(company_name)
    candidate = seed
    suffix = 1
    while True:
        existing_stmt = select(Company).where(Company.code == candidate)
        existing = await db.execute(existing_stmt)
        if existing.scalar_one_or_none() is None:
            return candidate
        suffix_text = str(suffix)
        candidate = f"{seed[: max(1, 10 - len(suffix_text))]}{suffix_text}"
        suffix += 1


async def _parse_company_create_request(
    request: Request,
) -> tuple[CompanyCreate, Dict[str, Any]]:
    content_type = (request.headers.get("content-type") or "").lower()
    uploads: Dict[str, Any] = {
        "logo": None,
        "avatar": None,
        "og_image": None,
        "favicon": None,
        "config_files": [],
        "config_file": None,
    }
    payload: Dict[str, Any] = {}

    if "multipart/form-data" in content_type or "application/x-www-form-urlencoded" in content_type:
        form = await request.form()
        payload = {
            "code": _normalize_string_input(_first_nonempty_form_value(form, "code", "company_code")),
            "subdomain": _normalize_optional_text(_first_nonempty_form_value(form, "subdomain", "company_subdomain")),
            "name": _normalize_string_input(_first_nonempty_form_value(form, "name", "company_name")),
            "industry_name": _normalize_optional_text(_first_nonempty_form_value(form, "industry_name", "industry")),
            "plan_key": _normalize_optional_text(
                _first_nonempty_form_value(form, "plan_key", "subscription_tier_key", "plan")
            ),
            "website": _normalize_optional_text(_first_nonempty_form_value(form, "website")),
            "address": _normalize_optional_text(_first_nonempty_form_value(form, "address")),
            "about_company": _normalize_optional_text(
                _first_nonempty_form_value(form, "about_company", "organization_description")
            ),
            "title": _normalize_optional_text(_first_nonempty_form_value(form, "title")),
            "prompt": _normalize_optional_text(_first_nonempty_form_value(form, "prompt")),
            "general_prompt": _normalize_optional_text(_first_nonempty_form_value(form, "general_prompt")),
            "technical_prompt": _normalize_optional_text(_first_nonempty_form_value(form, "technical_prompt")),
        }
        uploads["logo"] = _extract_first_upload(form, "logo", "company_logo")
        uploads["avatar"] = _extract_first_upload(form, "avatar")
        uploads["og_image"] = _extract_first_upload(form, "og_image")
        uploads["favicon"] = _extract_first_upload(form, "favicon")
        uploads["config_files"] = _extract_upload_list(
            form,
            "config_files",
            "knowledge_files",
            "knowledge_file",
        )
        uploads["config_file"] = _extract_first_upload(form, "config_file")
    else:
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        payload = {
            "code": _normalize_string_input(payload.get("code") or payload.get("company_code")),
            "subdomain": _normalize_optional_text(payload.get("subdomain") or payload.get("company_subdomain")),
            "name": _normalize_string_input(payload.get("name") or payload.get("company_name")),
            "industry_name": _normalize_optional_text(payload.get("industry_name") or payload.get("industry")),
            "plan_key": _normalize_optional_text(
                payload.get("plan_key") or payload.get("subscription_tier_key") or payload.get("plan")
            ),
            "website": _normalize_optional_text(payload.get("website")),
            "address": _normalize_optional_text(payload.get("address")),
            "about_company": _normalize_optional_text(
                payload.get("about_company") or payload.get("organization_description")
            ),
            "title": _normalize_optional_text(payload.get("title")),
            "prompt": _normalize_optional_text(payload.get("prompt")),
            "general_prompt": _normalize_optional_text(payload.get("general_prompt")),
            "technical_prompt": _normalize_optional_text(payload.get("technical_prompt")),
        }

    try:
        return CompanyCreate(**payload), uploads
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=json.loads(exc.json())) from exc


async def _parse_company_update_request(
    request: Request,
) -> tuple[CompanyUpdate, Dict[str, Any]]:
    content_type = (request.headers.get("content-type") or "").lower()
    uploads: Dict[str, Any] = {
        "logo": None,
        "avatar": None,
        "og_image": None,
        "favicon": None,
        "config_files": [],
        "config_file": None,
    }
    payload: Dict[str, Any] = {}

    if "multipart/form-data" in content_type or "application/x-www-form-urlencoded" in content_type:
        form = await request.form()
        if _first_nonempty_form_value(form, "name", "company_name") is not None:
            payload["name"] = _normalize_string_input(_first_nonempty_form_value(form, "name", "company_name"))
        if _first_nonempty_form_value(form, "subdomain", "company_subdomain") is not None:
            payload["subdomain"] = _normalize_optional_text(
                _first_nonempty_form_value(form, "subdomain", "company_subdomain")
            )
        if _first_nonempty_form_value(form, "industry_name", "industry") is not None:
            payload["industry_name"] = _normalize_optional_text(
                _first_nonempty_form_value(form, "industry_name", "industry")
            )
        if _first_nonempty_form_value(form, "plan_key", "subscription_tier_key", "plan") is not None:
            payload["plan_key"] = _normalize_optional_text(
                _first_nonempty_form_value(form, "plan_key", "subscription_tier_key", "plan")
            )
        if _first_nonempty_form_value(form, "website") is not None:
            payload["website"] = _normalize_optional_text(_first_nonempty_form_value(form, "website"))
        if _first_nonempty_form_value(form, "address") is not None:
            payload["address"] = _normalize_optional_text(_first_nonempty_form_value(form, "address"))
        if _first_nonempty_form_value(form, "about_company", "organization_description") is not None:
            payload["about_company"] = _normalize_optional_text(
                _first_nonempty_form_value(form, "about_company", "organization_description")
            )
        if _first_nonempty_form_value(form, "title") is not None:
            payload["title"] = _normalize_optional_text(_first_nonempty_form_value(form, "title"))
        if _first_nonempty_form_value(form, "prompt") is not None:
            payload["prompt"] = _normalize_optional_text(_first_nonempty_form_value(form, "prompt"))
        if _first_nonempty_form_value(form, "general_prompt") is not None:
            payload["general_prompt"] = _normalize_optional_text(_first_nonempty_form_value(form, "general_prompt"))
        if _first_nonempty_form_value(form, "technical_prompt") is not None:
            payload["technical_prompt"] = _normalize_optional_text(_first_nonempty_form_value(form, "technical_prompt"))
        uploads["logo"] = _extract_first_upload(form, "logo", "company_logo")
        uploads["avatar"] = _extract_first_upload(form, "avatar")
        uploads["og_image"] = _extract_first_upload(form, "og_image")
        uploads["favicon"] = _extract_first_upload(form, "favicon")
        uploads["config_files"] = _extract_upload_list(
            form,
            "config_files",
            "knowledge_files",
            "knowledge_file",
        )
        uploads["config_file"] = _extract_first_upload(form, "config_file")
    else:
        try:
            body = await request.json()
        except Exception:
            body = {}
        for key, value in {
            "name": body.get("name") or body.get("company_name"),
            "subdomain": body.get("subdomain") or body.get("company_subdomain"),
            "industry_name": body.get("industry_name") or body.get("industry"),
            "plan_key": body.get("plan_key") or body.get("subscription_tier_key") or body.get("plan"),
            "website": body.get("website"),
            "address": body.get("address"),
            "about_company": body.get("about_company") or body.get("organization_description"),
            "title": body.get("title"),
            "prompt": body.get("prompt"),
            "general_prompt": body.get("general_prompt"),
            "technical_prompt": body.get("technical_prompt"),
        }.items():
            if key in {"name"}:
                normalized = _normalize_string_input(value)
            else:
                normalized = _normalize_optional_text(value)
            if normalized is not None:
                payload[key] = normalized

    try:
        return CompanyUpdate(**payload), uploads
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=json.loads(exc.json())) from exc


def _extract_json_object_from_text(raw_content: Any) -> Dict[str, Any]:
    if isinstance(raw_content, list):
        parts: List[str] = []
        for item in raw_content:
            if isinstance(item, dict):
                parts.append(str(item.get("text") or item.get("content") or "").strip())
            else:
                parts.append(str(getattr(item, "text", item)).strip())
        text = "\n".join(part for part in parts if part).strip()
    elif isinstance(raw_content, dict):
        text = str(raw_content.get("text") or raw_content.get("content") or "").strip()
        if not text:
            text = json.dumps(raw_content)
    else:
        text = str(raw_content or "").strip()
    if not text:
        raise ValueError("Empty AI response")

    fenced_match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    if fenced_match:
        text = fenced_match.group(1).strip()
    elif not text.startswith("{"):
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end != -1 and end > start:
            text = text[start : end + 1]

    parsed = json.loads(text)
    if not isinstance(parsed, dict):
        raise ValueError("AI response was not a JSON object")
    return parsed


def _parse_company_ai_generation_response(
    raw_content: Any,
    *,
    industry_name: str,
) -> CompanyAITextGenerationResponse:
    parsed = _extract_json_object_from_text(raw_content)
    about_company = _normalize_optional_text(
        parsed.get("about_company") or parsed.get("organization_description")
    )
    general_prompt = _normalize_optional_text(parsed.get("general_prompt") or parsed.get("prompt"))
    technical_prompt = _normalize_optional_text(parsed.get("technical_prompt"))

    if not about_company or not general_prompt or not technical_prompt:
        raise ValueError("AI response is missing one or more required fields")

    return CompanyAITextGenerationResponse(
        industry_name=_normalize_optional_text(parsed.get("industry_name")) or industry_name,
        about_company=about_company,
        general_prompt=general_prompt,
        technical_prompt=technical_prompt,
    )


async def _get_or_create_company_onboarding_profile(
    db: AsyncSession,
    *,
    company_code: str,
    current_user: User,
    company_name: Optional[str] = None,
) -> OrganizationOnboardingProfile:
    result = await db.execute(
        select(OrganizationOnboardingProfile).where(
            OrganizationOnboardingProfile.company_code == company_code
        )
    )
    onboarding = result.scalar_one_or_none()
    if onboarding is not None:
        if not getattr(onboarding, "subdomain", None):
            onboarding.subdomain = default_company_subdomain(
                company_code=company_code,
                company_name=company_name,
            )
        return onboarding

    onboarding = OrganizationOnboardingProfile(
        company_code=company_code,
        subdomain=default_company_subdomain(company_code=company_code, company_name=company_name),
        onboarding_status="completed",
        subscription_tier_key="starter",
        created_by_user_id=current_user.id,
    )
    db.add(onboarding)
    await db.flush()
    return onboarding


async def _validate_department_for_company(
    db: AsyncSession,
    *,
    company_code: str,
    department_id: int | None,
) -> None:
    if department_id is None:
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
    *,
    dashboard_permissions: Optional[List[MemberDashboardPermission]] = None,
    department_context: Optional[dict] = None,
) -> MemberResponse:
    department_context = department_context or {}
    dashboard_permissions = dashboard_permissions or []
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
        can_give_feedback=bool(getattr(user, "can_give_feedback", 1)),
        created_at=user.created_at or datetime.now(timezone.utc),
    )


async def _get_company_or_404(db: AsyncSession, *, company_code: str) -> Company:
    stmt_company = select(Company).where(Company.code == company_code)
    result_company = await db.execute(stmt_company)
    company = result_company.scalar_one_or_none()
    if not company:
        raise HTTPException(status_code=404, detail="Company not found")
    return company


async def _get_company_user_or_404(
    db: AsyncSession,
    *,
    company_code: str,
    member_id: int,
) -> User:
    stmt_user = select(User).where(User.id == member_id, User.company_id == company_code)
    result_user = await db.execute(stmt_user)
    user = result_user.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="Member not found in this company")
    return user


async def _apply_superadmin_member_updates(
    db: AsyncSession,
    *,
    company: Company,
    user: User,
    request: SuperadminUpdateMemberRequest,
    current_user: User,
) -> None:
    if "email" in request.model_fields_set:
        normalized_email = (request.email or "").strip().lower()
        if not normalized_email:
            raise HTTPException(status_code=400, detail="Email is required")

        existing_user_result = await db.execute(
            select(User).where(
                User.email == normalized_email,
                User.id != user.id,
            )
        )
        if existing_user_result.scalar_one_or_none():
            raise HTTPException(status_code=400, detail="Email already registered")

        user.email = normalized_email
        user.username = normalized_email

        onboarding_result = await db.execute(
            select(OrganizationOnboardingProfile).where(
                OrganizationOnboardingProfile.company_code == company.code,
                OrganizationOnboardingProfile.primary_admin_user_id == user.id,
            )
        )
        onboarding = onboarding_result.scalar_one_or_none()
        if onboarding is not None:
            onboarding.primary_admin_email = normalized_email

    if "password" in request.model_fields_set and request.password:
        user.hashed_password = get_password_hash(request.password)
        await revoke_all_for_user(
            db,
            user,
            reason="password_reset",
            event_type=EVENT_PASSWORD_RESET_REVOKE,
            bump_token_version=True,
            commit=False,
        )

    if request.name is not None:
        user.name = request.name
    if "phone_number" in request.model_fields_set:
        user.phone_number = (request.phone_number or "").strip() or None
    if "notification_email" in request.model_fields_set:
        user.set_notification_emails(request.notification_email or [])
    if request.roles is not None:
        from routers.rbac import PROTECTED_PLATFORM_ROLES
        protected = [r for r in request.roles if r in PROTECTED_PLATFORM_ROLES]
        if protected:
            raise HTTPException(
                status_code=403,
                detail="The superadmin role cannot be assigned via the API.",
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
    if request.sidebar_permissions is not None:
        user.set_sidebar_permissions(request.sidebar_permissions)
    if request.can_give_feedback is not None:
        user.can_give_feedback = 1 if request.can_give_feedback else 0
    if "department_id" in request.model_fields_set:
        await _validate_department_for_company(
            db,
            company_code=company.code,
            department_id=request.department_id,
        )
        await upsert_user_department_assignment(
            db,
            user_id=user.id,
            company_code=company.code,
            department_id=request.department_id,
            assigned_by_user_id=current_user.id,
        )

    valid_perms = {"read", "edit", "delete", "none"}
    if request.dashboard_permissions is not None:
        dashboard_result = await db.execute(select(Dashboard))
        all_dashboards = {dashboard.id: dashboard for dashboard in dashboard_result.scalars().all()}

        for dashboard in all_dashboards.values():
            user_permissions = dashboard.get_user_permissions()
            if user.id in user_permissions:
                del user_permissions[user.id]
                dashboard.set_user_permissions(user_permissions)

        for dashboard_id, perm in request.dashboard_permissions.items():
            if perm.lower() not in valid_perms:
                raise HTTPException(
                    status_code=400,
                    detail=f"Invalid permission '{perm}'. Must be one of: read, edit, delete, none",
                )

            dashboard = all_dashboards.get(int(dashboard_id))
            if dashboard:
                user_permissions = dashboard.get_user_permissions()
                user_permissions[user.id] = perm.lower()
                dashboard.set_user_permissions(user_permissions)

    user.updated_at = datetime.now(timezone.utc)


async def _get_dashboard_permissions_map(
    db: AsyncSession,
    *,
    user_ids: List[int],
) -> dict[int, List[MemberDashboardPermission]]:
    if not user_ids:
        return {}

    permission_map: dict[int, List[MemberDashboardPermission]] = {
        user_id: [] for user_id in user_ids
    }

    result = await db.execute(select(Dashboard))
    dashboards = result.scalars().all()

    for dashboard in dashboards:
        user_permissions = dashboard.get_user_permissions()
        for user_id in user_ids:
            if user_id in user_permissions:
                permission_map[user_id].append(
                    MemberDashboardPermission(
                        dashboard_id=dashboard.id,
                        dashboard_name=dashboard.name,
                        permission=user_permissions[user_id],
                    )
                )

    return permission_map

async def _save_company_image(company_code: str, kind: str, upload: UploadFile) -> str:
    """
    Upload an image to cloud storage for this company and return its public URL.

    Previously this wrote to the local filesystem under uploads/companies.
    """
    return await upload_company_image_to_s3(company_code, kind, upload)


def _absolute_url(request: Request, maybe_relative_url: Optional[str]) -> Optional[str]:
    """
    Convert stored relative URLs like /uploads/... to absolute URLs like
    http(s)://host/uploads/...
    """
    if not maybe_relative_url:
        return None
    if maybe_relative_url.startswith("http://") or maybe_relative_url.startswith("https://"):
        return maybe_relative_url
    base = str(request.base_url).rstrip("/")
    return f"{base}{maybe_relative_url}"


def _to_company_config_file_response(
    request: Request,
    doc: CompanyConfigDocument,
) -> CompanyConfigFileResponse:
    return CompanyConfigFileResponse(
        id=doc.id,
        file_name=doc.file_name,
        file_url=_absolute_url(request, doc.file_url) or doc.file_url,
        context_status=doc.context_status,
        context_error=doc.context_error,
        context_updated_at=doc.context_updated_at,
        created_at=doc.created_at,
    )


def _sync_legacy_single_file_fields(
    config: CompanyConfig,
    documents: List[CompanyConfigDocument],
) -> None:
    """
    Keep old single-file fields in sync with the latest document for compatibility.
    """
    if not documents:
        config.config_file_url = None
        config.config_file_context = None
        config.config_file_context_status = "none"
        config.config_file_context_error = None
        config.config_file_context_updated_at = datetime.now(timezone.utc)
        return

    latest = documents[-1]
    config.config_file_url = latest.file_url
    config.config_file_context = latest.context
    config.config_file_context_status = latest.context_status
    config.config_file_context_error = latest.context_error
    config.config_file_context_updated_at = latest.context_updated_at


def _build_company_config_response(
    request: Request,
    config: CompanyConfig,
    documents: List[CompanyConfigDocument],
    company_name: Optional[str] = None,
    onboarding: Optional[OrganizationOnboardingProfile] = None,
    industry: Optional[CompanyIndustryResponse] = None,
) -> CompanyConfigResponse:
    plan_key = getattr(onboarding, "subscription_tier_key", None)
    workspace_metadata = build_company_workspace_metadata(
        company_code=config.company_code,
        company_name=company_name,
        stored_subdomain=getattr(onboarding, "subdomain", None),
        primary_admin_email=getattr(onboarding, "primary_admin_email", None),
        staging_workspace_domain=getattr(onboarding, "staging_workspace_domain", None),
        production_workspace_domain=getattr(onboarding, "production_workspace_domain", None),
    )
    return CompanyConfigResponse(
        company_code=config.company_code,
        subdomain=workspace_metadata["subdomain"],
        email_domain=workspace_metadata["email_domain"],
        workspace_domain=workspace_metadata["workspace_domain"],
        workspace_url=workspace_metadata["workspace_url"],
        login_url=workspace_metadata["login_url"],
        company_name=company_name,
        title=config.title,
        prompt=config.general_prompt or config.prompt,
        general_prompt=config.general_prompt,
        technical_prompt=config.technical_prompt,
        industry=industry,
        industry_name=config.industry_name or getattr(industry, "name", None),
        website=config.website,
        address=config.address,
        about_company=getattr(onboarding, "organization_description", None),
        plan_key=plan_key,
        subscription_tier_key=plan_key,
        subscription_tier=_subscription_tier_response(plan_key) if plan_key else None,
        logo_url=_absolute_url(request, config.logo_url),
        avatar_url=_absolute_url(request, config.avatar_url),
        og_image_url=_absolute_url(request, config.og_image_url),
        favicon_url=_absolute_url(request, config.favicon_url),
        config_file_url=_absolute_url(request, config.config_file_url),
        config_file_context_status=config.config_file_context_status or "none",
        config_file_context_error=config.config_file_context_error,
        config_file_context_updated_at=config.config_file_context_updated_at,
        config_files=[_to_company_config_file_response(request, doc) for doc in documents],
    )


def _subscription_tier_response(tier_key: str | None) -> SubscriptionTierResponse:
    return SubscriptionTierResponse(**get_dummy_subscription_tier(tier_key))


def _to_company_industry_response(category: WorkCategory) -> CompanyIndustryResponse:
    return CompanyIndustryResponse(
        id=category.id,
        name=category.name,
        code=category.code,
        description=category.description,
        general_prompt=category.general_prompt,
        technical_prompt=category.technical_prompt,
        is_active=bool(category.is_active),
    )


async def _get_primary_company_industry(
    db: AsyncSession,
    *,
    company_code: str,
) -> Optional[CompanyIndustryResponse]:
    result = await db.execute(
        select(WorkCategory)
        .where(WorkCategory.company_code == company_code)
        .order_by(
            WorkCategory.is_active.desc(),
            WorkCategory.created_at.asc(),
            WorkCategory.id.asc(),
        )
    )
    category = result.scalars().first()
    if category is None:
        return None
    return _to_company_industry_response(category)


async def _apply_company_config_assets(
    db: AsyncSession,
    *,
    company_code: str,
    title: Optional[str],
    prompt: Optional[str],
    general_prompt: Optional[str],
    technical_prompt: Optional[str],
    industry_name: Optional[str],
    website: Optional[str],
    address: Optional[str],
    logo: Optional[UploadFile],
    avatar: Optional[UploadFile],
    og_image: Optional[UploadFile],
    favicon: Optional[UploadFile],
    config_files: Optional[List[UploadFile]],
    config_file: Optional[UploadFile],
    background_tasks: Optional[BackgroundTasks] = None,
) -> tuple[CompanyConfig, List[CompanyConfigDocument]]:
    stmt = select(CompanyConfig).where(CompanyConfig.company_code == company_code)
    result = await db.execute(stmt)
    config = result.scalar_one_or_none()

    if not config:
        config = CompanyConfig(company_code=company_code)
        db.add(config)
        await db.flush()

    if title is not None:
        config.title = title.strip() if title else None
    if prompt is not None:
        config.prompt = prompt
        if general_prompt is None:
            # Backward-compatible alias support: legacy FE clients still send `prompt`
            # for what is now the company-level general prompt layer.
            config.general_prompt = prompt
    if general_prompt is not None:
        config.general_prompt = general_prompt
        config.prompt = general_prompt
    if technical_prompt is not None:
        config.technical_prompt = technical_prompt
    if industry_name is not None:
        config.industry_name = industry_name
    if website is not None:
        config.website = website
    if address is not None:
        config.address = address

    if logo is not None:
        config.logo_url = await _save_company_image(company_code, "logo", logo)
    if avatar is not None:
        config.avatar_url = await _save_company_image(company_code, "avatar", avatar)
    if og_image is not None:
        config.og_image_url = await _save_company_image(company_code, "og", og_image)
    if favicon is not None:
        config.favicon_url = await _save_company_image(company_code, "favicon", favicon)

    uploads: List[UploadFile] = []
    if config_files:
        uploads.extend(config_files)
    if config_file is not None:
        uploads.append(config_file)

    new_document_ids: List[int] = []
    for upload in uploads:
        doc_url, doc_key = await upload_company_document_to_s3_with_key(
            company_code, "config_file", upload
        )
        company_document = CompanyConfigDocument(
            company_code=company_code,
            file_name=Path(upload.filename or "document").name,
            file_url=doc_url,
            file_key=doc_key,
            context_status="none",
            readable_summary_status="pending",
        )
        db.add(company_document)
        await db.flush()
        new_document_ids.append(company_document.id)

        # Trigger vectorization + readable-summary generation in the background.
        from services.document_context import refresh_company_document_context_from_url, background_vectorize_document
        from services.document_summary_service import (
            rebuild_company_readable_summary,
            summarize_document,
        )
        from services.job_dispatcher import dispatch_document_summary
        if background_tasks:
            background_tasks.add_task(background_vectorize_document, company_document.id)
            background_tasks.add_task(dispatch_document_summary, company_document.id)
        else:
            await refresh_company_document_context_from_url(db, company_document)
            await summarize_document(db, company_document)

    if uploads and not background_tasks:
        # Inline mode (scripts / no FastAPI BackgroundTasks): refresh the
        # company-level aggregate now so the export endpoint stays current.
        from services.document_summary_service import rebuild_company_readable_summary
        await rebuild_company_readable_summary(db, company_code)

    docs_result = await db.execute(
        select(CompanyConfigDocument)
        .where(CompanyConfigDocument.company_code == company_code)
        .order_by(CompanyConfigDocument.created_at.asc(), CompanyConfigDocument.id.asc())
    )
    documents = docs_result.scalars().all()

    _sync_legacy_single_file_fields(config, documents)
    config.updated_at = datetime.now(timezone.utc)
    return config, documents


async def _resolve_create_general_prompt(
    db: AsyncSession,
    *,
    industry_name: Optional[str],
) -> str:
    normalized_industry = _normalize_optional_text(industry_name)
    if not normalized_industry:
        return ""

    result = await db.execute(
        select(WorkCategory).where(
            or_(
                func.lower(WorkCategory.name) == normalized_industry.lower(),
                func.lower(WorkCategory.code) == normalized_industry.lower(),
            )
        )
    )
    category = result.scalars().first()
    if category is None:
        lookup_key = re.sub(r"[^a-z0-9]+", "", normalized_industry.lower())
        if lookup_key:
            fallback_result = await db.execute(select(WorkCategory))
            for candidate in fallback_result.scalars().all():
                candidate_name_key = re.sub(
                    r"[^a-z0-9]+", "", (getattr(candidate, "name", "") or "").lower()
                )
                candidate_code_key = re.sub(
                    r"[^a-z0-9]+", "", (getattr(candidate, "code", "") or "").lower()
                )
                if lookup_key in {candidate_name_key, candidate_code_key}:
                    category = candidate
                    break

    return _normalize_string_input(getattr(category, "description", None)) or ""


async def _delete_kb_records_for_document(
    db: AsyncSession,
    *,
    company_code: str,
    file_name: str,
) -> None:
    """Steps 1–7 of the document deletion design: remove all KB-derived records
    that were created from this document across Qdrant, connection_table_preferences,
    and kb_pipeline_artifacts.graph_data.

    Iterates over ALL KBPipelineState rows for the company so documents shared
    across multiple connections are cleaned up everywhere.
    """
    import logging as _logging
    _log = _logging.getLogger(__name__)

    from knowledge_base.kb_logger import get_kb_run_logger, close_kb_run_logger
    kb_log = get_kb_run_logger(company_code, run_id=f"delete:{file_name}")
    kb_log.info("[DOC_DELETE] ENTER — company=%s  file='%s'", company_code, file_name)

    from models import KBPipelineState, ConnectionTablePreference
    from knowledge_base.storage.qdrant_kb_store import get_kb_collection_name, get_qdrant_client_async
    from routers._graph_patch import patch_graph_for_join

    # STEP 1 — Load all KBPipelineState rows for this company
    state_result = await db.execute(
        select(KBPipelineState).where(KBPipelineState.company_code == company_code)
    )
    state_rows = state_result.scalars().all()

    if not state_rows:
        _log.info("_delete_kb_records_for_document: no KBPipelineState rows for company=%s — skipping KB cleanup", company_code)
        kb_log.info("[DOC_DELETE] no KBPipelineState rows found — skipping KB cleanup")
        close_kb_run_logger(kb_log)
        return

    kb_log.info("[DOC_DELETE] STEP 1 — found %d KBPipelineState row(s) to check", len(state_rows))

    for state_row in state_rows:
        connection_id  = state_row.connection_id
        doc_hashes     = state_row.doc_hashes     or {}
        doc_record_map = state_row.doc_record_map or {}

        doc_hash  = doc_hashes.get(file_name)
        if not doc_hash:
            continue
        doc_entry = doc_record_map.get(doc_hash)
        if not doc_entry:
            _log.info(
                "_delete_kb_records_for_document: doc_hash=%s for '%s' not in doc_record_map "
                "(connection_id=%s) — no KB records to clean up",
                doc_hash, file_name, connection_id,
            )
            kb_log.info(
                "[DOC_DELETE] connection_id=%s — doc_hash=%s not in doc_record_map — skip (no tracked records)",
                connection_id, doc_hash,
            )
            continue

        _log.info(
            "_delete_kb_records_for_document: cleaning KB records for '%s' "
            "(doc_hash=%s, connection_id=%s)",
            file_name, doc_hash, connection_id,
        )
        kb_log.info(
            "[DOC_DELETE] connection_id=%s  doc_hash=%s — starting KB record cleanup for '%s'",
            connection_id, doc_hash, file_name,
        )

        # STEP 2 — Separate join entries (dicts) from plain point-ID strings
        join_entries    = doc_entry.get("agent3", [])
        plain_point_ids: List[str] = []
        for agent_key, agent_val in doc_entry.items():
            if agent_key in ("document_name", "agent3"):
                continue
            if isinstance(agent_val, list):
                plain_point_ids.extend(v for v in agent_val if isinstance(v, str))

        # STEP 3 — Collect ALL Qdrant point IDs
        all_point_ids = [j["point_id"] for j in join_entries if isinstance(j, dict) and "point_id" in j]
        all_point_ids.extend(plain_point_ids)
        kb_log.info(
            "[DOC_DELETE] STEP 2-3 — join_entries=%d  plain_point_ids=%d  total_qdrant_points=%d",
            len(join_entries), len(plain_point_ids), len(all_point_ids),
        )

        # STEP 4 — Delete all KB records from Qdrant
        if all_point_ids:
            try:
                qdrant_client = await get_qdrant_client_async()
                collection_name = get_kb_collection_name(company_code, connection_id)
                from qdrant_client.models import PointIdsList
                await qdrant_client.delete(
                    collection_name=collection_name,
                    points_selector=PointIdsList(points=all_point_ids),
                )
                _log.info(
                    "_delete_kb_records_for_document: deleted %d Qdrant points for '%s' (connection_id=%s)",
                    len(all_point_ids), file_name, connection_id,
                )
                kb_log.info(
                    "[DOC_DELETE] STEP 4 — Qdrant delete OK: %d points removed (joins=%d  plain=%d)  connection_id=%s",
                    len(all_point_ids), len(join_entries), len(plain_point_ids), connection_id,
                )
            except Exception as e:
                _log.error(
                    "_delete_kb_records_for_document: Qdrant deletion failed for '%s': %s",
                    file_name, e,
                )
                kb_log.error("[DOC_DELETE] STEP 4 — Qdrant delete FAILED: %s", e)

        # STEP 5 — Clean connection_table_preferences.joins_json for every join.
        # Match by join_id (exact) — join_ids are now computed from the same original-case
        # strings across doc_record_map, joins_json, and graph_data, so this is a safe
        # surgical match that removes only the attributed entry.
        for join in join_entries:
            if not isinstance(join, dict):
                continue
            join_id = join.get("join_id", "")
            lt = (join.get("left_table",  "") or "").lower()
            rt = (join.get("right_table", "") or "").lower()
            if not join_id or not lt or not rt:
                continue
            for table_name in (lt, rt):
                try:
                    pref_result = await db.execute(
                        select(ConnectionTablePreference).where(
                            ConnectionTablePreference.connection_id == connection_id,
                            ConnectionTablePreference.table_name   == table_name,
                        )
                    )
                    pref = pref_result.scalar_one_or_none()
                    if pref and pref.joins_json:
                        existing = json.loads(pref.joins_json or "[]")
                        cleaned  = [j for j in existing if j.get("join_id") != join_id]
                        pref.joins_json = json.dumps(cleaned)
                except Exception as e:
                    _log.error(
                        "_delete_kb_records_for_document: joins_json cleanup failed for "
                        "table=%s join_id=%s: %s",
                        table_name, join_id, e,
                    )

        if join_entries:
            try:
                await db.flush()
                kb_log.info(
                    "[DOC_DELETE] STEP 5 — joins_json cleaned for %d join(s)  connection_id=%s",
                    len(join_entries), connection_id,
                )
            except Exception as e:
                _log.error("_delete_kb_records_for_document: flush failed after joins_json cleanup: %s", e)
                kb_log.error("[DOC_DELETE] STEP 5 — joins_json flush FAILED: %s", e)

        # STEP 6 — Patch graph_data for every join.
        # Pass full identity fields (left_table, left_column, right_table, right_column)
        # so patch_graph_for_join can fall back to identity matching when join_id
        # differs across code paths.
        for join in join_entries:
            if not isinstance(join, dict):
                continue
            _j_lt = (join.get("left_table",  "") or "").lower()
            _j_lc = (join.get("left_column", "") or "").lower()
            _j_rt = (join.get("right_table", "") or "").lower()
            _j_rc = (join.get("right_column","") or "").lower()
            if not (_j_lt and _j_rt and _j_lc and _j_rc):
                continue
            try:
                await patch_graph_for_join(
                    db=db,
                    company_code=company_code,
                    connection_id=connection_id,
                    operation="delete",
                    new_entry=None,
                    old_entry={
                        "join_id":      join.get("join_id", ""),
                        "left_table":   _j_lt,
                        "left_column":  _j_lc,
                        "right_table":  _j_rt,
                        "right_column": _j_rc,
                    },
                )
            except Exception as e:
                _log.error(
                    "_delete_kb_records_for_document: graph patch failed for %s.%s→%s.%s: %s",
                    _j_lt, _j_lc, _j_rt, _j_rc, e,
                )

        kb_log.info(
            "[DOC_DELETE] STEP 6 — graph_data patched for %d join(s)  connection_id=%s",
            len(join_entries), connection_id,
        )
        # STEP 7 — Remove this document's entry from doc_record_map and doc_hashes
        updated_drm    = {k: v for k, v in doc_record_map.items() if k != doc_hash}
        updated_hashes = {k: v for k, v in doc_hashes.items() if k != file_name}

        state_row.doc_record_map = updated_drm
        state_row.doc_hashes     = updated_hashes
        try:
            await db.flush()
            _log.info(
                "_delete_kb_records_for_document: removed '%s' from kb_pipeline_state (connection_id=%s)",
                file_name, connection_id,
            )
            kb_log.info(
                "[DOC_DELETE] STEP 7 — kb_pipeline_state updated  connection_id=%s  remaining_docs_in_map=%d",
                connection_id, len(updated_drm),
            )
        except Exception as e:
            _log.error("_delete_kb_records_for_document: state_row flush failed: %s", e)
            kb_log.error("[DOC_DELETE] STEP 7 — state_row flush FAILED: %s", e)

    kb_log.info("[DOC_DELETE] DONE — company=%s  file='%s'", company_code, file_name)
    close_kb_run_logger(kb_log)


async def _delete_company_config_document_resources(
    db: AsyncSession,
    *,
    company_code: str,
    company_document: CompanyConfigDocument,
) -> None:
    # Steps 1–7: clean up Qdrant, joins_json, and graph_data for this document
    if company_document.file_name:
        try:
            await _delete_kb_records_for_document(
                db,
                company_code=company_code,
                file_name=company_document.file_name,
            )
        except Exception as e:
            import logging
            logging.getLogger(__name__).error(
                "Failed to cleanup KB records for document '%s': %s",
                company_document.file_name, e,
            )

    # Step 8 (existing): S3, vector embeddings, DB row
    file_key = (company_document.file_key or "").strip()
    if not file_key and company_document.file_url:
        file_key = extract_s3_key_from_url(company_document.file_url)
    if file_key:
        await delete_company_document_from_s3(file_key)

    source_ref = f"document:{company_document.id}"
    try:
        delete_embeddings_by_source(company_code, source_ref)
    except Exception as e:
        import logging
        logging.getLogger(__name__).error(f"Failed to cleanup vector embeddings by source_ref: {e}")

    if company_document.file_name:
        try:
            delete_file_embeddings(company_code, company_document.file_name)
        except Exception as e:
            import logging
            logging.getLogger(__name__).error(f"Failed to cleanup vector embeddings during file deletion: {e}")

    await db.delete(company_document)


async def _remove_company_config_documents(
    db: AsyncSession,
    *,
    company_code: str,
    file_ids: List[int],
    background_tasks: Optional[BackgroundTasks] = None,
) -> List[int]:
    normalized_ids: List[int] = []
    seen_ids: set[int] = set()
    for file_id in file_ids:
        try:
            parsed_id = int(file_id)
        except (TypeError, ValueError):
            continue
        if parsed_id <= 0 or parsed_id in seen_ids:
            continue
        normalized_ids.append(parsed_id)
        seen_ids.add(parsed_id)

    if not normalized_ids:
        return []

    docs_result = await db.execute(
        select(CompanyConfigDocument)
        .where(
            CompanyConfigDocument.company_code == company_code,
            CompanyConfigDocument.id.in_(normalized_ids),
        )
        .order_by(CompanyConfigDocument.created_at.asc(), CompanyConfigDocument.id.asc())
    )
    documents_to_remove = docs_result.scalars().all()

    deleted_ids: List[int] = []
    for company_document in documents_to_remove:
        deleted_ids.append(company_document.id)
        await _delete_company_config_document_resources(
            db,
            company_code=company_code,
            company_document=company_document,
        )

    if documents_to_remove:
        await db.flush()
        # Refresh the company-level readable summary so the export endpoint
        # stops surfacing the deleted file's section.
        from services.document_summary_service import rebuild_company_readable_summary
        from services.job_dispatcher import dispatch_company_summary_rebuild
        if background_tasks:
            background_tasks.add_task(dispatch_company_summary_rebuild, company_code)
        else:
            await rebuild_company_readable_summary(db, company_code)

    config_result = await db.execute(
        select(CompanyConfig).where(CompanyConfig.company_code == company_code)
    )
    config = config_result.scalar_one_or_none()
    if config:
        remaining_docs_result = await db.execute(
            select(CompanyConfigDocument)
            .where(CompanyConfigDocument.company_code == company_code)
            .order_by(CompanyConfigDocument.created_at.asc(), CompanyConfigDocument.id.asc())
        )
        remaining_documents = remaining_docs_result.scalars().all()
        _sync_legacy_single_file_fields(config, remaining_documents)
        config.updated_at = datetime.now(timezone.utc)

    return deleted_ids


def _build_onboarding_response(
    *,
    company: Company,
    onboarding: OrganizationOnboardingProfile,
    config: CompanyConfig,
    documents: List[CompanyConfigDocument],
    credentials_email_sent: bool,
) -> OrganizationOnboardingResponse:
    workspace_metadata = build_company_workspace_metadata(
        company_code=company.code,
        company_name=company.name,
        stored_subdomain=getattr(onboarding, "subdomain", None),
        primary_admin_email=getattr(onboarding, "primary_admin_email", None),
        staging_workspace_domain=getattr(onboarding, "staging_workspace_domain", None),
        production_workspace_domain=getattr(onboarding, "production_workspace_domain", None),
    )
    return OrganizationOnboardingResponse(
        company_code=company.code,
        subdomain=workspace_metadata["subdomain"],
        email_domain=workspace_metadata["email_domain"],
        workspace_domain=workspace_metadata["workspace_domain"],
        workspace_url=workspace_metadata["workspace_url"],
        login_url=workspace_metadata["login_url"],
        company_name=company.name,
        primary_admin_user_id=onboarding.primary_admin_user_id or 0,
        primary_admin_email=onboarding.primary_admin_email or "",
        onboarding_status=onboarding.onboarding_status,
        organization_description=onboarding.organization_description,
        about_company=onboarding.organization_description,
        subscription_tier_key=onboarding.subscription_tier_key,
        plan_key=onboarding.subscription_tier_key,
        subscription_tier=_subscription_tier_response(onboarding.subscription_tier_key),
        industry_name=config.industry_name,
        website=config.website,
        address=config.address,
        credentials_email_sent=credentials_email_sent,
        credentials_email_status=onboarding.welcome_email_status,
        credentials_email_error=onboarding.welcome_email_error,
        general_prompt=config.general_prompt or config.prompt,
        technical_prompt=config.technical_prompt,
        config_file_context_status=config.config_file_context_status,
        config_files=[
            CompanyConfigFileResponse(
                id=doc.id,
                file_name=doc.file_name,
                file_url=doc.file_url,
                context_status=doc.context_status,
                context_error=doc.context_error,
                context_updated_at=doc.context_updated_at,
                created_at=doc.created_at,
            )
            for doc in documents
        ],
    )


async def _load_company_primary_industry_map(
    db: AsyncSession,
    *,
    company_codes: List[str],
) -> Dict[str, CompanyIndustryResponse]:
    normalized_codes = [code for code in company_codes if code]
    if not normalized_codes:
        return {}

    result = await db.execute(
        select(WorkCategory)
        .where(WorkCategory.company_code.in_(normalized_codes))
        .order_by(
            WorkCategory.company_code.asc(),
            WorkCategory.is_active.desc(),
            WorkCategory.created_at.asc(),
            WorkCategory.id.asc(),
        )
    )
    industry_map: Dict[str, CompanyIndustryResponse] = {}
    for category in result.scalars().all():
        if category.company_code not in industry_map:
            industry_map[category.company_code] = _to_company_industry_response(category)
    return industry_map


async def _load_company_support_maps(
    db: AsyncSession,
    *,
    company_codes: List[str],
) -> tuple[
    Dict[str, CompanyConfig],
    Dict[str, OrganizationOnboardingProfile],
    Dict[str, int],
    Dict[str, CompanyIndustryResponse],
]:
    normalized_codes = [code for code in company_codes if code]
    if not normalized_codes:
        return {}, {}, {}, {}

    config_result = await db.execute(
        select(CompanyConfig).where(CompanyConfig.company_code.in_(normalized_codes))
    )
    configs = {config.company_code: config for config in config_result.scalars().all()}

    onboarding_result = await db.execute(
        select(OrganizationOnboardingProfile).where(
            OrganizationOnboardingProfile.company_code.in_(normalized_codes)
        )
    )
    onboarding_profiles = {
        onboarding.company_code: onboarding
        for onboarding in onboarding_result.scalars().all()
    }

    doc_count_result = await db.execute(
        select(
            CompanyConfigDocument.company_code,
            func.count().label("knowledge_file_count"),
        )
        .where(CompanyConfigDocument.company_code.in_(normalized_codes))
        .group_by(CompanyConfigDocument.company_code)
    )
    doc_counts = {
        row.company_code: int(row.knowledge_file_count or 0)
        for row in doc_count_result
    }

    industries = await _load_company_primary_industry_map(
        db,
        company_codes=normalized_codes,
    )
    return configs, onboarding_profiles, doc_counts, industries


def _build_company_summary_response(
    request: Request,
    *,
    company: Company,
    member_count: int,
    config: Optional[CompanyConfig],
    onboarding: Optional[OrganizationOnboardingProfile],
    knowledge_file_count: int,
    industry: Optional[CompanyIndustryResponse],
) -> CompanyResponse:
    plan_key = getattr(onboarding, "subscription_tier_key", None)
    workspace_metadata = build_company_workspace_metadata(
        company_code=company.code,
        company_name=company.name,
        stored_subdomain=getattr(onboarding, "subdomain", None),
        primary_admin_email=getattr(onboarding, "primary_admin_email", None),
        staging_workspace_domain=getattr(onboarding, "staging_workspace_domain", None),
        production_workspace_domain=getattr(onboarding, "production_workspace_domain", None),
    )
    return CompanyResponse(
        id=company.id,
        code=company.code,
        subdomain=workspace_metadata["subdomain"],
        email_domain=workspace_metadata["email_domain"],
        workspace_domain=workspace_metadata["workspace_domain"],
        workspace_url=workspace_metadata["workspace_url"],
        login_url=workspace_metadata["login_url"],
        name=company.name,
        member_count=member_count,
        industry_name=(getattr(config, "industry_name", None) or getattr(industry, "name", None)),
        plan_key=plan_key,
        subscription_tier_key=plan_key,
        website=getattr(config, "website", None),
        address=getattr(config, "address", None),
        about_company=getattr(onboarding, "organization_description", None),
        logo_url=_absolute_url(request, getattr(config, "logo_url", None)),
        knowledge_file_count=knowledge_file_count,
        created_at=getattr(company, "created_at", datetime.now(timezone.utc)),
    )


def _build_company_detail_response(
    request: Request,
    *,
    company: Company,
    config: Optional[CompanyConfig],
    onboarding: Optional[OrganizationOnboardingProfile],
    documents: List[CompanyConfigDocument],
    member_count: int,
    industry: Optional[CompanyIndustryResponse],
) -> CompanyDetailResponse:
    if config is None:
        config = CompanyConfig(company_code=company.code)

    summary = _build_company_summary_response(
        request,
        company=company,
        member_count=member_count,
        config=config,
        onboarding=onboarding,
        knowledge_file_count=len(documents),
        industry=industry,
    )
    plan_key = getattr(onboarding, "subscription_tier_key", None)
    return CompanyDetailResponse(
        **summary.model_dump(),
        title=config.title,
        prompt=config.general_prompt or config.prompt,
        general_prompt=config.general_prompt,
        technical_prompt=config.technical_prompt,
        industry=industry,
        subscription_tier=_subscription_tier_response(plan_key) if plan_key else None,
        avatar_url=_absolute_url(request, config.avatar_url),
        og_image_url=_absolute_url(request, config.og_image_url),
        favicon_url=_absolute_url(request, config.favicon_url),
        config_file_context_status=config.config_file_context_status or "none",
        config_file_context_error=config.config_file_context_error,
        config_file_context_updated_at=config.config_file_context_updated_at,
        config_files=[_to_company_config_file_response(request, doc) for doc in documents],
    )


def ensure_superadmin(current_user: User) -> None:
    if not getattr(current_user, "is_superadmin")():
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Superadmin access required",
        )


def ensure_admin_or_superadmin(current_user: User) -> None:
    if not getattr(current_user, "is_admin")():
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin access required",
        )


@router.get("/companies", response_model=List[CompanyResponse])
async def list_companies(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    List all companies in the system (superadmin).
    """
    ensure_superadmin(current_user)

    stmt = select(Company).order_by(Company.created_at.desc(), Company.id.desc())
    result = await db.execute(stmt)
    companies = result.scalars().all()

    # Compute member counts per company.code using User.company_id
    if not companies:
        return []

    codes = [c.code for c in companies]
    count_stmt = (
        select(User.company_id, func.count().label("member_count"))
        .where(User.company_id.in_(codes))
        .group_by(User.company_id)
    )
    count_result = await db.execute(count_stmt)
    counts = {row.company_id: row.member_count for row in count_result}

    configs, onboarding_profiles, doc_counts, industries = await _load_company_support_maps(
        db,
        company_codes=codes,
    )

    return [
        _build_company_summary_response(
            request,
            company=c,
            member_count=counts.get(c.code, 0),
            config=configs.get(c.code),
            onboarding=onboarding_profiles.get(c.code),
            knowledge_file_count=doc_counts.get(c.code, 0),
            industry=industries.get(c.code),
        )
        for c in companies
    ]


@router.get("/companies/search", response_model=List[CompanyResponse])
async def search_companies(
    request: Request,
    q: str = Query(..., description="Search text for company code or name"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Search companies by code or name (superadmin).
    """
    ensure_superadmin(current_user)

    pattern = f"%{q}%"
    stmt = (
        select(Company)
        .where(or_(Company.code.ilike(pattern), Company.name.ilike(pattern)))
        .order_by(Company.created_at.desc(), Company.id.desc())
    )
    result = await db.execute(stmt)
    companies = result.scalars().all()

    if not companies:
        return []

    codes = [c.code for c in companies]
    count_stmt = (
        select(User.company_id, func.count().label("member_count"))
        .where(User.company_id.in_(codes))
        .group_by(User.company_id)
    )
    count_result = await db.execute(count_stmt)
    counts = {row.company_id: row.member_count for row in count_result}

    configs, onboarding_profiles, doc_counts, industries = await _load_company_support_maps(
        db,
        company_codes=codes,
    )

    return [
        _build_company_summary_response(
            request,
            company=c,
            member_count=counts.get(c.code, 0),
            config=configs.get(c.code),
            onboarding=onboarding_profiles.get(c.code),
            knowledge_file_count=doc_counts.get(c.code, 0),
            industry=industries.get(c.code),
        )
        for c in companies
    ]


@router.post("/companies", response_model=CompanyResponse, status_code=status.HTTP_201_CREATED)
async def create_company(
    request: Request,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Create a new company (superadmin).
    """
    ensure_superadmin(current_user)

    payload, uploads = await _parse_company_create_request(request)
    resolved_general_prompt = await _resolve_create_general_prompt(
        db,
        industry_name=payload.industry_name,
    )
    resolved_technical_prompt = _normalize_string_input(payload.about_company) or ""
    normalized_company_name = payload.name.strip()
    plan_key = get_dummy_subscription_tier(
        payload.plan_key or payload.subscription_tier_key
    )["key"]
    company_code = await _resolve_company_code(
        db,
        requested_code=payload.code,
        company_name=normalized_company_name,
    )
    resolved_subdomain = await _build_unique_subdomain_candidate(
        db,
        requested_subdomain=payload.subdomain,
        company_code=company_code,
        company_name=normalized_company_name,
        auto_suffix=True,
    )

    company = Company(code=company_code, name=normalized_company_name)
    db.add(company)
    await db.flush()

    onboarding = OrganizationOnboardingProfile(
        company_code=company_code,
        subdomain=resolved_subdomain,
        organization_description=payload.about_company,
        subscription_tier_key=plan_key,
        onboarding_status="completed",
        created_by_user_id=current_user.id,
    )
    db.add(onboarding)
    await db.flush()

    config, documents = await _apply_company_config_assets(
        db,
        company_code=company_code,
        title=payload.title if payload.title is not None else normalized_company_name,
        prompt=payload.prompt,
        general_prompt=resolved_general_prompt,
        technical_prompt=resolved_technical_prompt,
        industry_name=payload.industry_name,
        website=payload.website,
        address=payload.address,
        logo=uploads.get("logo"),
        avatar=uploads.get("avatar"),
        og_image=uploads.get("og_image"),
        favicon=uploads.get("favicon"),
        config_files=uploads.get("config_files"),
        config_file=uploads.get("config_file"),
        background_tasks=background_tasks,
    )

    await db.commit()
    await db.refresh(company)
    await db.refresh(onboarding)
    await db.refresh(config)

    industry = await _get_primary_company_industry(db, company_code=company.code)
    return _build_company_summary_response(
        request,
        company=company,
        member_count=0,
        config=config,
        onboarding=onboarding,
        knowledge_file_count=len(documents),
        industry=industry,
    )


@router.get("/companies/{company_code}", response_model=CompanyDetailResponse)
async def get_company(
    company_code: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Get a single company with config, plan, industry, and knowledge-file details.
    """
    ensure_superadmin(current_user)

    company = await _get_company_or_404(db, company_code=company_code)

    config_result = await db.execute(
        select(CompanyConfig).where(CompanyConfig.company_code == company_code)
    )
    config = config_result.scalar_one_or_none()

    onboarding_result = await db.execute(
        select(OrganizationOnboardingProfile).where(
            OrganizationOnboardingProfile.company_code == company_code
        )
    )
    onboarding = onboarding_result.scalar_one_or_none()

    documents_result = await db.execute(
        select(CompanyConfigDocument)
        .where(CompanyConfigDocument.company_code == company_code)
        .order_by(CompanyConfigDocument.created_at.asc(), CompanyConfigDocument.id.asc())
    )
    documents = documents_result.scalars().all()

    member_count_result = await db.execute(
        select(func.count())
        .select_from(User)
        .where(User.company_id == company_code)
    )
    member_count = int(member_count_result.scalar() or 0)

    industry = await _get_primary_company_industry(db, company_code=company_code)
    return _build_company_detail_response(
        request,
        company=company,
        config=config,
        onboarding=onboarding,
        documents=documents,
        member_count=member_count,
        industry=industry,
    )


@router.put("/companies/{company_code}", response_model=CompanyDetailResponse)
async def update_company(
    company_code: str,
    request: Request,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Update company profile details, prompts, assets, and knowledge uploads.
    Supports both JSON and multipart/form-data payloads.
    """
    ensure_superadmin(current_user)

    company = await _get_company_or_404(db, company_code=company_code)
    payload, uploads = await _parse_company_update_request(request)

    if payload.name is not None:
        normalized_name = payload.name.strip()
        if not normalized_name:
            raise HTTPException(status_code=400, detail="Company name cannot be empty")
        company.name = normalized_name

    onboarding = await _get_or_create_company_onboarding_profile(
        db,
        company_code=company_code,
        current_user=current_user,
        company_name=company.name,
    )
    if payload.subdomain is not None:
        onboarding.subdomain = await _build_unique_subdomain_candidate(
            db,
            requested_subdomain=payload.subdomain,
            company_code=company_code,
            company_name=company.name,
            exclude_company_code=company_code,
            auto_suffix=False,
        )
    elif not getattr(onboarding, "subdomain", None):
        onboarding.subdomain = await _build_unique_subdomain_candidate(
            db,
            requested_subdomain=None,
            company_code=company_code,
            company_name=company.name,
            exclude_company_code=company_code,
            auto_suffix=True,
        )
    if payload.about_company is not None:
        onboarding.organization_description = payload.about_company
    if payload.plan_key is not None or payload.subscription_tier_key is not None:
        onboarding.subscription_tier_key = get_dummy_subscription_tier(
            payload.plan_key or payload.subscription_tier_key
        )["key"]

    remove_config_file_ids = await _extract_remove_config_file_ids(request)
    if remove_config_file_ids:
        await _remove_company_config_documents(
            db,
            company_code=company_code,
            file_ids=remove_config_file_ids,
            background_tasks=background_tasks,
        )

    config, _ = await _apply_company_config_assets(
        db,
        company_code=company_code,
        title=payload.title,
        prompt=payload.prompt,
        general_prompt=payload.general_prompt,
        technical_prompt=payload.technical_prompt,
        industry_name=payload.industry_name,
        website=payload.website,
        address=payload.address,
        logo=uploads.get("logo"),
        avatar=uploads.get("avatar"),
        og_image=uploads.get("og_image"),
        favicon=uploads.get("favicon"),
        config_files=uploads.get("config_files"),
        config_file=uploads.get("config_file"),
        background_tasks=background_tasks,
    )

    await db.commit()
    await db.refresh(company)
    await db.refresh(onboarding)
    await db.refresh(config)

    documents_result = await db.execute(
        select(CompanyConfigDocument)
        .where(CompanyConfigDocument.company_code == company_code)
        .order_by(CompanyConfigDocument.created_at.asc(), CompanyConfigDocument.id.asc())
    )
    documents = documents_result.scalars().all()
    member_count_result = await db.execute(
        select(func.count())
        .select_from(User)
        .where(User.company_id == company_code)
    )
    member_count = int(member_count_result.scalar() or 0)
    industry = await _get_primary_company_industry(db, company_code=company_code)

    return _build_company_detail_response(
        request,
        company=company,
        config=config,
        onboarding=onboarding,
        documents=documents,
        member_count=member_count,
        industry=industry,
    )


@router.post(
    "/companies/ai-text-generation",
    response_model=CompanyAITextGenerationResponse,
)
async def generate_company_ai_text(
    payload: CompanyAITextGenerationRequest,
    current_user: User = Depends(get_current_user),
):
    """
    Generate industry-aware company description and prompt starters for superadmin setup.
    """
    ensure_superadmin(current_user)

    context_lines = [
        f"Industry: {payload.industry_name.strip()}",
    ]
    if payload.company_name:
        context_lines.append(f"Company name: {payload.company_name.strip()}")
    if payload.website:
        context_lines.append(f"Website: {payload.website.strip()}")
    if payload.address:
        context_lines.append(f"Address: {payload.address.strip()}")
    if payload.about_company:
        context_lines.append(f"Existing company notes: {payload.about_company.strip()}")

    prompt = (
        "You are helping a superadmin configure a business-intelligence AI workspace for a company.\n"
        "Using the company context below, generate concise but practical setup text.\n"
        "Return ONLY valid JSON with exactly these keys: "
        "industry_name, about_company, general_prompt, technical_prompt.\n"
        "Requirements:\n"
        "- about_company: 2-4 sentence business summary suitable for an internal company profile.\n"
        "- general_prompt: company-wide AI guidance focused on business context, tone, goals, and decision support.\n"
        "- technical_prompt: data/analytics guidance focused on KPI definitions, data caution, and technical handling.\n"
        "- keep the content professional and specific to the provided industry/context.\n\n"
        f"Company context:\n{chr(10).join(context_lines)}"
    )

    try:
        response = await get_llm_lite().ainvoke(prompt)
        return _parse_company_ai_generation_response(
            getattr(response, "content", response),
            industry_name=payload.industry_name.strip(),
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=502, detail=f"AI response could not be parsed: {exc}") from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"AI text generation failed: {exc}") from exc


@router.get("/subscription-tiers", response_model=List[SubscriptionTierResponse])
async def list_subscription_tiers(
    current_user: User = Depends(get_current_user),
):
    """
    List the current dummy subscription tiers available during onboarding.
    """
    ensure_admin_or_superadmin(current_user)
    return [SubscriptionTierResponse(**tier) for tier in list_dummy_subscription_tiers()]


@router.get("/subdomain-availability", response_model=SubdomainAvailabilityResponse)
async def check_subdomain_availability(
    subdomain: str = Query(..., min_length=1, max_length=100),
    company_code: Optional[str] = Query(None, description="Optional company code to exclude from uniqueness checks."),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Check whether a company subdomain is available and return a normalized suggestion.
    """
    ensure_superadmin(current_user)

    normalized_subdomain = normalize_company_subdomain(subdomain)
    if not normalized_subdomain:
        raise HTTPException(status_code=400, detail="A valid subdomain is required.")

    reserved = is_reserved_workspace_subdomain(normalized_subdomain)
    available = not await _subdomain_exists(
        db,
        subdomain=normalized_subdomain,
        exclude_company_code=company_code,
    )
    suggestion = None
    reason = None
    if not available:
        suggestion = await _build_unique_subdomain_candidate(
            db,
            requested_subdomain=normalized_subdomain,
            company_code=company_code,
            company_name=None,
            exclude_company_code=company_code,
            auto_suffix=True,
        )
        reason = "Reserved subdomain" if reserved else "Subdomain already exists"

    return SubdomainAvailabilityResponse(
        subdomain=subdomain,
        normalized_subdomain=normalized_subdomain,
        available=available,
        reserved=reserved,
        workspace_domain=build_workspace_domain(normalized_subdomain),
        workspace_url=build_workspace_url(normalized_subdomain),
        login_url=build_workspace_login_url(normalized_subdomain),
        suggestion=suggestion,
        reason=reason,
    )


@router.post(
    "/companies/onboard",
    response_model=OrganizationOnboardingResponse,
    status_code=status.HTTP_201_CREATED,
)
async def onboard_company(
    request: Request,
    company_code: str = Form(...),
    company_name: str = Form(...),
    subdomain: Optional[str] = Form(None),
    admin_name: Optional[str] = Form(None),
    admin_email: str = Form(...),
    organization_description: Optional[str] = Form(None),
    about_company: Optional[str] = Form(None),
    subscription_tier_key: Optional[str] = Form("starter"),
    plan_key: Optional[str] = Form(None),
    industry_name: Optional[str] = Form(None),
    website: Optional[str] = Form(None),
    address: Optional[str] = Form(None),
    temporary_password: Optional[str] = Form(None),
    title: Optional[str] = Form(None),
    prompt: Optional[str] = Form(None),
    general_prompt: Optional[str] = Form(None),
    technical_prompt: Optional[str] = Form(None),
    logo: Optional[UploadFile] = File(None),
    avatar: Optional[UploadFile] = File(None),
    og_image: Optional[UploadFile] = File(None),
    favicon: Optional[UploadFile] = File(None),
    config_files: Optional[List[UploadFile]] = File(None),
    config_file: Optional[UploadFile] = File(None),
    background_tasks: BackgroundTasks = BackgroundTasks(),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Create a company, its initial admin user, onboarding description, and config documents
    in a single onboarding flow.
    """
    ensure_superadmin(current_user)

    normalized_company_code = company_code.strip()
    normalized_company_name = company_name.strip()
    normalized_admin_email = admin_email.strip().lower()
    normalized_tier = get_dummy_subscription_tier(plan_key or subscription_tier_key)["key"]
    resolved_about_company = about_company if about_company is not None else organization_description
    resolved_subdomain = await _build_unique_subdomain_candidate(
        db,
        requested_subdomain=subdomain,
        company_code=normalized_company_code,
        company_name=normalized_company_name,
        auto_suffix=True,
    )

    company_result = await db.execute(select(Company).where(Company.code == normalized_company_code))
    if company_result.scalar_one_or_none():
        raise HTTPException(status_code=400, detail="Company code already exists")

    user_result = await db.execute(select(User).where(User.email == normalized_admin_email))
    if user_result.scalar_one_or_none():
        raise HTTPException(status_code=400, detail="Admin email already registered")

    company = Company(code=normalized_company_code, name=normalized_company_name)
    db.add(company)
    await db.flush()

    generated_password = temporary_password or generate_temporary_password()
    admin_user = User(
        username=normalized_admin_email,
        email=normalized_admin_email,
        name=admin_name,
        hashed_password=get_password_hash(generated_password),
        company_id=normalized_company_code,
        is_active=1,
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )
    admin_user.set_roles(["admin"])
    db.add(admin_user)
    await db.flush()

    onboarding = OrganizationOnboardingProfile(
        company_code=normalized_company_code,
        subdomain=resolved_subdomain,
        organization_description=resolved_about_company,
        subscription_tier_key=normalized_tier,
        onboarding_status="completed",
        primary_admin_user_id=admin_user.id,
        primary_admin_email=normalized_admin_email,
        created_by_user_id=current_user.id,
    )
    db.add(onboarding)

    config, documents = await _apply_company_config_assets(
        db,
        company_code=normalized_company_code,
        title=title if title is not None else normalized_company_name,
        prompt=prompt,
        general_prompt=general_prompt,
        technical_prompt=technical_prompt,
        industry_name=industry_name,
        website=website,
        address=address,
        logo=logo,
        avatar=avatar,
        og_image=og_image,
        favicon=favicon,
        config_files=config_files,
        config_file=config_file,
        background_tasks=background_tasks,
    )

    await db.commit()
    await db.refresh(company)
    await db.refresh(admin_user)
    await db.refresh(onboarding)
    await db.refresh(config)

    email_result = await send_onboarding_credentials_email(
        recipient_email=normalized_admin_email,
        recipient_name=admin_name,
        company_name=normalized_company_name,
        company_code=normalized_company_code,
        subdomain=resolved_subdomain,
        staging_workspace_domain=getattr(onboarding, "staging_workspace_domain", None),
        production_workspace_domain=getattr(onboarding, "production_workspace_domain", None),
        temporary_password=generated_password,
    )
    onboarding.welcome_email_status = str(email_result.get("status") or "unknown")
    onboarding.welcome_email_error = email_result.get("error")
    onboarding.welcome_email_sent_at = (
        datetime.now(timezone.utc) if email_result.get("success") else None
    )
    await db.commit()
    await db.refresh(onboarding)

    docs_result = await db.execute(
        select(CompanyConfigDocument)
        .where(CompanyConfigDocument.company_code == normalized_company_code)
        .order_by(CompanyConfigDocument.created_at.asc(), CompanyConfigDocument.id.asc())
    )
    documents = docs_result.scalars().all()

    return _build_onboarding_response(
        company=company,
        onboarding=onboarding,
        config=config,
        documents=documents,
        credentials_email_sent=bool(email_result.get("success")),
    )


@router.post(
    "/companies/{company_code}/onboarding/resend-credentials",
    response_model=OrganizationOnboardingResponse,
)
async def resend_onboarding_credentials(
    company_code: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Reset the primary admin password and resend onboarding credentials.
    """
    ensure_superadmin(current_user)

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
    if not onboarding or not onboarding.primary_admin_user_id:
        raise HTTPException(status_code=404, detail="Onboarding profile not found for this company")

    admin_result = await db.execute(select(User).where(User.id == onboarding.primary_admin_user_id))
    admin_user = admin_result.scalar_one_or_none()
    if not admin_user:
        raise HTTPException(status_code=404, detail="Primary admin user not found")

    generated_password = generate_temporary_password()
    admin_user.hashed_password = get_password_hash(generated_password)
    admin_user.updated_at = datetime.now(timezone.utc)
    await revoke_all_for_user(
        db,
        admin_user,
        reason="password_reset",
        event_type=EVENT_PASSWORD_RESET_REVOKE,
        bump_token_version=True,
        commit=False,
    )

    await db.commit()

    email_result = await send_onboarding_credentials_email(
        recipient_email=admin_user.email or admin_user.username,
        recipient_name=admin_user.name,
        company_name=company.name,
        company_code=company.code,
        subdomain=getattr(onboarding, "subdomain", None) or default_company_subdomain(
            company_code=company.code,
            company_name=company.name,
        ),
        staging_workspace_domain=getattr(onboarding, "staging_workspace_domain", None),
        production_workspace_domain=getattr(onboarding, "production_workspace_domain", None),
        temporary_password=generated_password,
    )
    onboarding.welcome_email_status = str(email_result.get("status") or "unknown")
    onboarding.welcome_email_error = email_result.get("error")
    onboarding.welcome_email_sent_at = (
        datetime.now(timezone.utc) if email_result.get("success") else None
    )
    await db.commit()
    await db.refresh(onboarding)

    config_result = await db.execute(select(CompanyConfig).where(CompanyConfig.company_code == company_code))
    config = config_result.scalar_one_or_none()
    if not config:
        config = CompanyConfig(company_code=company_code)
        db.add(config)
        await db.commit()
        await db.refresh(config)

    docs_result = await db.execute(
        select(CompanyConfigDocument)
        .where(CompanyConfigDocument.company_code == company_code)
        .order_by(CompanyConfigDocument.created_at.asc(), CompanyConfigDocument.id.asc())
    )
    documents = docs_result.scalars().all()

    return _build_onboarding_response(
        company=company,
        onboarding=onboarding,
        config=config,
        documents=documents,
        credentials_email_sent=bool(email_result.get("success")),
    )


@router.delete("/companies/{company_code}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_company(
    company_code: str,
    deactivate_members: bool = Query(
        True,
        description="If true, all members in the company are deactivated before deleting the company record.",
    ),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Delete a company and optionally deactivate all its members (superadmin).
    """
    ensure_superadmin(current_user)

    stmt = select(Company).where(Company.code == company_code)
    result = await db.execute(stmt)
    company = result.scalar_one_or_none()
    if not company:
        raise HTTPException(status_code=404, detail="Company not found")

    if deactivate_members:
        users_stmt = select(User).where(User.company_id == company.code)
        users_result = await db.execute(users_stmt)
        users = users_result.scalars().all()
        for u in users:
            u.is_active = 0
            u.updated_at = datetime.now(timezone.utc)
            await revoke_all_for_user(
                db,
                u,
                reason="user_disabled",
                event_type=EVENT_USER_DISABLED_REVOKE,
                bump_token_version=True,
                commit=False,
            )

    await db.delete(company)
    await db.commit()


@router.get("/companies/{company_code}/members", response_model=List[MemberResponse])
async def list_company_members(
    company_code: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=200),
):
    """
    List members belonging to a specific company (superadmin).
    """
    ensure_superadmin(current_user)

    company = await _get_company_or_404(db, company_code=company_code)

    # Paginated users in this company
    users_stmt = (
        select(User)
        .where(User.company_id == company.code)
        .order_by(User.created_at.desc())
        .offset((page - 1) * limit)
        .limit(limit)
    )
    users_result = await db.execute(users_stmt)
    users = users_result.scalars().all()
    department_context_map = await get_user_department_context_map(
        db,
        user_ids=[user.id for user in users],
        company_code=company.code,
    )
    dashboard_permissions_map = await _get_dashboard_permissions_map(
        db,
        user_ids=[user.id for user in users],
    )

    # Total for pagination meta (not returned in response model, but could be wrapped later)
    count_stmt = (
        select(func.count())
        .select_from(User)
        .where(User.company_id == company.code)
    )
    total_result = await db.execute(count_stmt)
    total = total_result.scalar()

    members: List[MemberResponse] = []
    for user in users:
        members.append(
            _build_member_response(
                user,
                dashboard_permissions=dashboard_permissions_map.get(user.id),
                department_context=department_context_map.get(user.id),
            )
        )

    return members


@router.get("/companies/{company_code}/members/search", response_model=List[MemberResponse])
async def search_company_members(
    company_code: str,
    q: str = Query(..., description="Search text for member name or email"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=200),
):
    """
    Search members in a specific company by name or email (superadmin).
    """
    ensure_superadmin(current_user)

    stmt_company = select(Company).where(Company.code == company_code)
    result_company = await db.execute(stmt_company)
    company = result_company.scalar_one_or_none()
    if not company:
        raise HTTPException(status_code=404, detail="Company not found")

    pattern = f"%{q}%"
    users_stmt = (
        select(User)
        .where(
            User.company_id == company.code,
            or_(
                User.name.ilike(pattern),
                User.email.ilike(pattern),
            ),
        )
        .order_by(User.created_at.desc())
        .offset((page - 1) * limit)
        .limit(limit)
    )
    users_result = await db.execute(users_stmt)
    users = users_result.scalars().all()
    department_context_map = await get_user_department_context_map(
        db,
        user_ids=[user.id for user in users],
        company_code=company.code,
    )
    dashboard_permissions_map = await _get_dashboard_permissions_map(
        db,
        user_ids=[user.id for user in users],
    )

    members: List[MemberResponse] = []
    for user in users:
        members.append(
            _build_member_response(
                user,
                dashboard_permissions=dashboard_permissions_map.get(user.id),
                department_context=department_context_map.get(user.id),
            )
        )

    return members


@router.post(
    "/companies/{company_code}/members",
    response_model=MemberResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_company_member(
    company_code: str,
    request: CreateMemberRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Create a member directly under a specific company (superadmin).

    This behaves like the existing /admin/members endpoint, but the company is
    chosen by path instead of inheriting from the current admin.
    """
    ensure_superadmin(current_user)

    stmt_company = select(Company).where(Company.code == company_code)
    result_company = await db.execute(stmt_company)
    company = result_company.scalar_one_or_none()
    if not company:
        raise HTTPException(status_code=404, detail="Company not found")

    # Reuse email uniqueness rule
    stmt = select(User).where(User.email == request.email)
    result = await db.execute(stmt)
    if result.scalar_one_or_none():
        raise HTTPException(status_code=400, detail="Email already registered")

    new_user = User(
        username=request.email,
        email=request.email,
        name=request.name,
        hashed_password=get_password_hash(request.password),
        company_id=company.code,
        is_active=1,
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )
    from routers.rbac import PROTECTED_PLATFORM_ROLES
    protected = [r for r in (request.roles or []) if r in PROTECTED_PLATFORM_ROLES]
    if protected:
        raise HTTPException(
            status_code=403,
            detail="The superadmin role cannot be assigned via the API.",
        )
    new_user.set_roles(request.roles)
    await _validate_department_for_company(
        db,
        company_code=company.code,
        department_id=request.department_id,
    )

    valid_perms = {"read", "edit", "delete", "none"}
    for dashboard_id, perm in request.dashboard_permissions.items():
        if perm.lower() not in valid_perms:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid permission '{perm}'. Must be one of: read, edit, delete, none",
            )

    if request.sidebar_permissions is not None:
        new_user.set_sidebar_permissions(request.sidebar_permissions)
    new_user.can_give_feedback = 1 if request.can_give_feedback else 0
    db.add(new_user)
    await db.flush()

    await upsert_user_department_assignment(
        db,
        user_id=new_user.id,
        company_code=company.code,
        department_id=request.department_id,
        assigned_by_user_id=current_user.id,
    )

    for dashboard_id, perm in request.dashboard_permissions.items():
        stmt_dashboard = select(Dashboard).where(Dashboard.id == int(dashboard_id))
        result_dashboard = await db.execute(stmt_dashboard)
        dashboard = result_dashboard.scalar_one_or_none()
        if dashboard:
            user_permissions = dashboard.get_user_permissions()
            user_permissions[new_user.id] = perm.lower()
            dashboard.set_user_permissions(user_permissions)

    await db.commit()
    await db.refresh(new_user)

    department_context_map = await get_user_department_context_map(
        db,
        user_ids=[new_user.id],
        company_code=company.code,
    )
    dashboard_permissions_map = await _get_dashboard_permissions_map(
        db,
        user_ids=[new_user.id],
    )
    return _build_member_response(
        new_user,
        dashboard_permissions=dashboard_permissions_map.get(new_user.id),
        department_context=department_context_map.get(new_user.id),
    )


@router.put(
    "/companies/{company_code}/members/{member_id}",
    response_model=MemberResponse,
)
async def update_company_member(
    company_code: str,
    member_id: int,
    request: UpdateMemberRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Update a company member directly under a specific company (superadmin).
    """
    ensure_superadmin(current_user)

    company = await _get_company_or_404(db, company_code=company_code)
    user = await _get_company_user_or_404(db, company_code=company.code, member_id=member_id)

    translated_request = SuperadminUpdateMemberRequest(
        name=request.name,
        roles=request.roles,
        is_active=request.is_active,
        dashboard_permissions=request.dashboard_permissions,
        sidebar_permissions=request.sidebar_permissions,
        department_id=request.department_id,
        can_give_feedback=request.can_give_feedback,
    )
    object.__setattr__(
        translated_request,
        "__pydantic_fields_set__",
        set(request.model_fields_set),
    )
    await _apply_superadmin_member_updates(
        db,
        company=company,
        user=user,
        request=translated_request,
        current_user=current_user,
    )

    await db.commit()
    await db.refresh(user)

    department_context_map = await get_user_department_context_map(
        db,
        user_ids=[user.id],
        company_code=company.code,
    )
    dashboard_permissions_map = await _get_dashboard_permissions_map(
        db,
        user_ids=[user.id],
    )
    return _build_member_response(
        user,
        dashboard_permissions=dashboard_permissions_map.get(user.id),
        department_context=department_context_map.get(user.id),
    )


@router.patch(
    "/companies/{company_code}/users/{member_id}",
    response_model=MemberResponse,
)
async def update_company_user_profile(
    company_code: str,
    member_id: int,
    request: SuperadminUpdateMemberRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Edit a company user's profile/identity data directly under a specific company (superadmin).
    Supports email, password, phone, notification email, roles, status, permissions, and department.
    """
    ensure_superadmin(current_user)

    company = await _get_company_or_404(db, company_code=company_code)
    user = await _get_company_user_or_404(db, company_code=company.code, member_id=member_id)

    await _apply_superadmin_member_updates(
        db,
        company=company,
        user=user,
        request=request,
        current_user=current_user,
    )

    await db.commit()
    await db.refresh(user)

    department_context_map = await get_user_department_context_map(
        db,
        user_ids=[user.id],
        company_code=company.code,
    )
    dashboard_permissions_map = await _get_dashboard_permissions_map(
        db,
        user_ids=[user.id],
    )
    return _build_member_response(
        user,
        dashboard_permissions=dashboard_permissions_map.get(user.id),
        department_context=department_context_map.get(user.id),
    )


@router.get("/companies/{company_code}/members/{member_id}/sidebar-permissions")
async def get_member_sidebar_permissions(
    company_code: str,
    member_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Get a member's sidebar permissions and available options (superadmin).
    """
    ensure_superadmin(current_user)

    company = await _get_company_or_404(db, company_code=company_code)
    user = await _get_company_user_or_404(db, company_code=company.code, member_id=member_id)

    return {
        "member_id": user.id,
        "sidebar_permissions": user.get_sidebar_permissions(),
        "available_options": SIDEBAR_SECTIONS
    }


@router.put("/companies/{company_code}/members/{member_id}/sidebar-permissions", response_model=MemberResponse)
async def update_member_sidebar_permissions(
    company_code: str,
    member_id: int,
    request: UpdateSidebarPermissionsRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Assign sidebar permissions to a member (superadmin).
    Superadmin can assign ANY sidebar sections.
    """
    ensure_superadmin(current_user)

    company = await _get_company_or_404(db, company_code=company_code)
    user = await _get_company_user_or_404(db, company_code=company.code, member_id=member_id)

    user.set_sidebar_permissions(request.sidebar_permissions)
    user.updated_at = datetime.now(timezone.utc)
    
    await db.commit()
    await db.refresh(user)

    department_context_map = await get_user_department_context_map(
        db,
        user_ids=[user.id],
        company_code=company.code,
    )
    dashboard_permissions_map = await _get_dashboard_permissions_map(
        db,
        user_ids=[user.id],
    )
    return _build_member_response(
        user,
        dashboard_permissions=dashboard_permissions_map.get(user.id),
        department_context=department_context_map.get(user.id),
    )


@router.get("/companies/{company_code}/config", response_model=CompanyConfigResponse)
async def get_company_config(
    company_code: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Get per-company configuration (superadmin).
    Returns empty/default fields if config doesn't exist yet.
    """
    ensure_superadmin(current_user)

    stmt_company = select(Company).where(Company.code == company_code)
    result_company = await db.execute(stmt_company)
    company = result_company.scalar_one_or_none()
    if not company:
        raise HTTPException(status_code=404, detail="Company not found")

    stmt = select(CompanyConfig).where(CompanyConfig.company_code == company_code)
    result = await db.execute(stmt)
    config = result.scalar_one_or_none()
    onboarding_result = await db.execute(
        select(OrganizationOnboardingProfile).where(
            OrganizationOnboardingProfile.company_code == company_code
        )
    )
    onboarding = onboarding_result.scalar_one_or_none()
    industry = await _get_primary_company_industry(db, company_code=company_code)

    if not config:
        config = CompanyConfig(company_code=company_code)
        return _build_company_config_response(
            request,
            config,
            [],
            company_name=company.name,
            onboarding=onboarding,
            industry=industry,
        )

    docs_result = await db.execute(
        select(CompanyConfigDocument)
        .where(CompanyConfigDocument.company_code == company_code)
        .order_by(CompanyConfigDocument.created_at.asc(), CompanyConfigDocument.id.asc())
    )
    documents = docs_result.scalars().all()

    return _build_company_config_response(
        request,
        config,
        documents,
        company_name=company.name,
        onboarding=onboarding,
        industry=industry,
    )


@router.get("/runtime-settings", response_model=RuntimeSettingsResponse)
async def get_runtime_settings(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """List superadmin-managed third-party runtime settings."""
    ensure_superadmin(current_user)
    await ensure_runtime_settings_cache_loaded()
    await refresh_runtime_settings_cache(db)
    return RuntimeSettingsResponse(settings=build_runtime_settings_response_payload())


@router.put("/runtime-settings", response_model=RuntimeSettingsResponse)
async def update_runtime_settings(
    request: RuntimeSettingsUpdateRequest,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Upsert encrypted third-party runtime settings."""
    ensure_superadmin(current_user)
    await ensure_runtime_settings_cache_loaded()
    previous_tres_proxy_user_ids = get_tres_proxy_user_ids()
    touched_tres_proxy_user_ids = any(
        item.key == "TRES_PROXY_USER_IDS"
        for item in request.settings
    )

    try:
        await upsert_runtime_settings(
            db,
            updates=[item.model_dump() for item in request.settings],
            updated_by=current_user.id,
        )
        await db.commit()
        await refresh_runtime_settings_cache(db)
    except KeyError as exc:
        await db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ValueError as exc:
        await db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception:
        await db.rollback()
        raise

    if touched_tres_proxy_user_ids:
        background_tasks.add_task(
            bootstrap_new_tres_proxy_users,
            previous_user_ids=previous_tres_proxy_user_ids,
        )

    return RuntimeSettingsResponse(settings=build_runtime_settings_response_payload())


@router.put("/companies/{company_code}/config", response_model=CompanyConfigResponse)
async def upsert_company_config(
    company_code: str,
    request: Request,
    title: Optional[str] = Form(None),
    prompt: Optional[str] = Form(None),
    general_prompt: Optional[str] = Form(None),
    technical_prompt: Optional[str] = Form(None),
    industry_name: Optional[str] = Form(None),
    website: Optional[str] = Form(None),
    address: Optional[str] = Form(None),
    about_company: Optional[str] = Form(None),
    plan_key: Optional[str] = Form(None),
    subscription_tier_key: Optional[str] = Form(None),
    logo: Optional[UploadFile] = File(None),
    avatar: Optional[UploadFile] = File(None),
    og_image: Optional[UploadFile] = File(None),
    favicon: Optional[UploadFile] = File(None),
    config_files: Optional[List[UploadFile]] = File(None),
    config_file: Optional[UploadFile] = File(None),
    background_tasks: BackgroundTasks = BackgroundTasks(),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Update per-company configuration (superadmin).
    Accepts multipart/form-data with optional text fields, image uploads,
    and one or many config documents.
    """
    ensure_superadmin(current_user)

    stmt_company = select(Company).where(Company.code == company_code)
    result_company = await db.execute(stmt_company)
    company = result_company.scalar_one_or_none()
    if not company:
        raise HTTPException(status_code=404, detail="Company not found")

    onboarding = await _get_or_create_company_onboarding_profile(
        db,
        company_code=company_code,
        current_user=current_user,
    )
    if about_company is not None:
        onboarding.organization_description = about_company
    if plan_key is not None or subscription_tier_key is not None:
        onboarding.subscription_tier_key = get_dummy_subscription_tier(
            plan_key or subscription_tier_key
        )["key"]

    remove_config_file_ids = await _extract_remove_config_file_ids(request)
    if remove_config_file_ids:
        await _remove_company_config_documents(
            db,
            company_code=company_code,
            file_ids=remove_config_file_ids,
            background_tasks=background_tasks,
        )

    config, documents = await _apply_company_config_assets(
        db,
        company_code=company_code,
        title=title,
        prompt=prompt,
        general_prompt=general_prompt,
        technical_prompt=technical_prompt,
        industry_name=industry_name,
        website=website,
        address=address,
        logo=logo,
        avatar=avatar,
        og_image=og_image,
        favicon=favicon,
        config_files=config_files,
        config_file=config_file,
        background_tasks=background_tasks,
    )
    await db.commit()
    await db.refresh(config)

    docs_result = await db.execute(
        select(CompanyConfigDocument)
        .where(CompanyConfigDocument.company_code == company_code)
        .order_by(CompanyConfigDocument.created_at.asc(), CompanyConfigDocument.id.asc())
    )
    documents = docs_result.scalars().all()
    industry = await _get_primary_company_industry(db, company_code=company_code)
    return _build_company_config_response(
        request,
        config,
        documents,
        company_name=company.name,
        onboarding=onboarding,
        industry=industry,
    )


@router.delete(
    "/companies/{company_code}/config/files/{file_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_company_config_file(
    company_code: str,
    file_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Delete a specific uploaded config document for a company.
    """
    ensure_superadmin(current_user)

    stmt_company = select(Company).where(Company.code == company_code)
    result_company = await db.execute(stmt_company)
    company = result_company.scalar_one_or_none()
    if not company:
        raise HTTPException(status_code=404, detail="Company not found")

    file_stmt = select(CompanyConfigDocument).where(
        CompanyConfigDocument.id == file_id,
        CompanyConfigDocument.company_code == company_code,
    )
    file_result = await db.execute(file_stmt)
    company_document = file_result.scalar_one_or_none()
    if not company_document:
        raise HTTPException(status_code=404, detail="Config file not found")

    await _delete_company_config_document_resources(
        db,
        company_code=company_code,
        company_document=company_document,
    )

    config_stmt = select(CompanyConfig).where(CompanyConfig.company_code == company_code)
    config_result = await db.execute(config_stmt)
    config = config_result.scalar_one_or_none()

    if config:
        docs_result = await db.execute(
            select(CompanyConfigDocument)
            .where(CompanyConfigDocument.company_code == company_code)
            .order_by(CompanyConfigDocument.created_at.asc(), CompanyConfigDocument.id.asc())
        )
        remaining_documents = docs_result.scalars().all()
        _sync_legacy_single_file_fields(config, remaining_documents)
        config.updated_at = datetime.now(timezone.utc)

    await db.commit()


@router.delete(
    "/companies/{company_code}/members/{member_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_company_member(
    company_code: str,
    member_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Deactivate a member in a specific company (superadmin).
    """
    ensure_superadmin(current_user)

    stmt_company = select(Company).where(Company.code == company_code)
    result_company = await db.execute(stmt_company)
    company = result_company.scalar_one_or_none()
    if not company:
        raise HTTPException(status_code=404, detail="Company not found")

    stmt_user = select(User).where(User.id == member_id, User.company_id == company.code)
    result_user = await db.execute(stmt_user)
    user = result_user.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="Member not found in this company")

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
