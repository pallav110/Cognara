"""
Persona domain services.

Centralizes versioning and runtime resolution logic so routers stay thin.
"""
from __future__ import annotations

import json
from copy import deepcopy
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from models import (
    Company,
    CompanyConfig,
    PersonaVersion,
    UserDepartmentAssignment,
    UserPersonaPreference,
    User,
    WorkCategory,
    WorkDepartment,
)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def parse_json_blob(raw_value: Optional[str]) -> Dict[str, Any]:
    if not raw_value:
        return {}
    try:
        parsed = json.loads(raw_value)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}


def dump_json_blob(value: Optional[Dict[str, Any]]) -> str:
    return json.dumps(value or {})


def deep_merge(base: Dict[str, Any], overlay: Dict[str, Any]) -> Dict[str, Any]:
    merged = deepcopy(base)
    for key, overlay_value in (overlay or {}).items():
        base_value = merged.get(key)
        if isinstance(base_value, dict) and isinstance(overlay_value, dict):
            merged[key] = deep_merge(base_value, overlay_value)
        elif overlay_value is not None:
            merged[key] = deepcopy(overlay_value)
    return merged


async def get_next_persona_version_number(
    db: AsyncSession,
    company_code: str,
    scope_type: str,
    *,
    category_id: Optional[int] = None,
    department_id: Optional[int] = None,
) -> int:
    stmt = select(func.max(PersonaVersion.version_number)).where(
        PersonaVersion.company_code == company_code,
        PersonaVersion.scope_type == scope_type,
    )
    if scope_type == "category":
        stmt = stmt.where(PersonaVersion.category_id == category_id)
    else:
        stmt = stmt.where(PersonaVersion.department_id == department_id)

    result = await db.execute(stmt)
    return (result.scalar() or 0) + 1


async def activate_persona_version(
    db: AsyncSession,
    version: PersonaVersion,
    *,
    commit: bool = True,
) -> PersonaVersion:
    stmt = select(PersonaVersion).where(
        PersonaVersion.company_code == version.company_code,
        PersonaVersion.scope_type == version.scope_type,
    )
    if version.scope_type == "category":
        stmt = stmt.where(PersonaVersion.category_id == version.category_id)
    else:
        stmt = stmt.where(PersonaVersion.department_id == version.department_id)

    result = await db.execute(stmt)
    siblings = result.scalars().all()
    now = _utcnow()

    for sibling in siblings:
        if sibling.id == version.id:
            continue
        sibling.is_active = 0
        if sibling.status == "active":
            sibling.status = "archived"
        sibling.updated_at = now

    version.is_active = 1
    version.status = "active"
    version.activated_at = now
    version.updated_at = now

    if commit:
        await db.commit()
        await db.refresh(version)

    return version


async def create_persona_version(
    db: AsyncSession,
    *,
    company_code: str,
    scope_type: str,
    category_id: Optional[int],
    department_id: Optional[int],
    version_label: Optional[str],
    summary: Optional[str],
    behavior: Dict[str, Any],
    tool_policy: Dict[str, Any],
    approval_policy: Dict[str, Any],
    memory_policy: Dict[str, Any],
    change_note: Optional[str],
    created_by_user_id: Optional[int],
    activate: bool,
) -> PersonaVersion:
    version_number = await get_next_persona_version_number(
        db,
        company_code,
        scope_type,
        category_id=category_id,
        department_id=department_id,
    )

    version = PersonaVersion(
        company_code=company_code,
        scope_type=scope_type,
        category_id=category_id,
        department_id=department_id,
        version_number=version_number,
        version_label=version_label or f"v{version_number}",
        status="active" if activate else "draft",
        is_active=1 if activate else 0,
        summary=summary,
        behavior_json=dump_json_blob(behavior),
        tool_policy_json=dump_json_blob(tool_policy),
        approval_policy_json=dump_json_blob(approval_policy),
        memory_policy_json=dump_json_blob(memory_policy),
        change_note=change_note,
        created_by_user_id=created_by_user_id,
        activated_at=_utcnow() if activate else None,
    )
    db.add(version)
    await db.flush()

    if activate:
        await activate_persona_version(db, version, commit=False)

    await db.commit()
    await db.refresh(version)
    return version


async def get_active_persona_version(
    db: AsyncSession,
    *,
    company_code: str,
    scope_type: str,
    category_id: Optional[int] = None,
    department_id: Optional[int] = None,
) -> Optional[PersonaVersion]:
    stmt = select(PersonaVersion).where(
        PersonaVersion.company_code == company_code,
        PersonaVersion.scope_type == scope_type,
        PersonaVersion.is_active == 1,
    )
    if scope_type == "category":
        stmt = stmt.where(PersonaVersion.category_id == category_id)
    else:
        stmt = stmt.where(PersonaVersion.department_id == department_id)

    stmt = stmt.order_by(PersonaVersion.version_number.desc())
    result = await db.execute(stmt)
    return result.scalars().first()


async def get_user_persona_preference(
    db: AsyncSession,
    *,
    user_id: int,
    company_code: str,
) -> Optional[UserPersonaPreference]:
    stmt = select(UserPersonaPreference).where(
        UserPersonaPreference.user_id == user_id,
        UserPersonaPreference.company_code == company_code,
    )
    result = await db.execute(stmt)
    return result.scalar_one_or_none()


async def get_user_department_assignment(
    db: AsyncSession,
    *,
    user_id: int,
    company_code: str,
) -> Optional[UserDepartmentAssignment]:
    stmt = select(UserDepartmentAssignment).where(
        UserDepartmentAssignment.user_id == user_id,
        UserDepartmentAssignment.company_code == company_code,
    )
    result = await db.execute(stmt)
    return result.scalar_one_or_none()


async def get_user_department_context_map(
    db: AsyncSession,
    *,
    user_ids: list[int],
    company_code: Optional[str] = None,
) -> Dict[int, Dict[str, Any]]:
    if not user_ids:
        return {}

    stmt = (
        select(
            UserDepartmentAssignment.user_id,
            UserDepartmentAssignment.department_id,
            WorkDepartment.name.label("department_name"),
            WorkDepartment.category_id.label("category_id"),
            WorkCategory.name.label("category_name"),
        )
        .join(WorkDepartment, UserDepartmentAssignment.department_id == WorkDepartment.id)
        .join(WorkCategory, WorkDepartment.category_id == WorkCategory.id)
        .where(UserDepartmentAssignment.user_id.in_(user_ids))
    )
    if company_code:
        stmt = stmt.where(UserDepartmentAssignment.company_code == company_code)

    result = await db.execute(stmt)
    return {
        row.user_id: {
            "department_id": row.department_id,
            "department_name": row.department_name,
            "category_id": row.category_id,
            "category_name": row.category_name,
        }
        for row in result.all()
    }


async def get_primary_company_category(
    db: AsyncSession,
    *,
    company_code: str,
) -> Optional[WorkCategory]:
    stmt = (
        select(WorkCategory)
        .where(
            WorkCategory.company_code == company_code,
            WorkCategory.is_active == 1,
        )
        .order_by(
            WorkCategory.created_at.asc(),
            WorkCategory.id.asc(),
        )
    )
    result = await db.execute(stmt)
    return result.scalars().first()


async def upsert_user_department_assignment(
    db: AsyncSession,
    *,
    user_id: int,
    company_code: str,
    department_id: Optional[int],
    assigned_by_user_id: Optional[int],
) -> Optional[UserDepartmentAssignment]:
    existing = await get_user_department_assignment(
        db,
        user_id=user_id,
        company_code=company_code,
    )

    if department_id is None:
        if existing:
            await db.delete(existing)
        return None

    if existing:
        existing.department_id = department_id
        existing.assigned_by_user_id = assigned_by_user_id
        existing.updated_at = _utcnow()
        return existing

    assignment = UserDepartmentAssignment(
        user_id=user_id,
        company_code=company_code,
        department_id=department_id,
        assigned_by_user_id=assigned_by_user_id,
    )
    db.add(assignment)
    await db.flush()
    return assignment


async def resolve_persona_runtime(
    db: AsyncSession,
    *,
    company_code: str,
    user_id: int,
    category_id: Optional[int] = None,
    department_id: Optional[int] = None,
) -> Dict[str, Any]:
    company_stmt = select(Company).where(Company.code == company_code)
    company_result = await db.execute(company_stmt)
    company = company_result.scalar_one_or_none()

    config_stmt = (
        select(CompanyConfig)
        .options(
            load_only(
                CompanyConfig.id,
                CompanyConfig.company_code,
                CompanyConfig.title,
                CompanyConfig.prompt,
                CompanyConfig.general_prompt,
                CompanyConfig.technical_prompt,
            )
        )
        .where(CompanyConfig.company_code == company_code)
    )
    config_result = await db.execute(config_stmt)
    company_config = config_result.scalar_one_or_none()

    preference = await get_user_persona_preference(
        db,
        user_id=user_id,
        company_code=company_code,
    )

    assignment = await get_user_department_assignment(
        db,
        user_id=user_id,
        company_code=company_code,
    )

    if not department_id and assignment:
        department_id = assignment.department_id

    if not department_id and preference and preference.preferred_department_id:
        department_id = preference.preferred_department_id

    department = None
    category = None

    if department_id is not None:
        dept_stmt = select(WorkDepartment).where(
            WorkDepartment.id == department_id,
            WorkDepartment.company_code == company_code,
        )
        dept_result = await db.execute(dept_stmt)
        department = dept_result.scalar_one_or_none()
        if not department:
            raise ValueError("Department not found for current company")
        category_id = department.category_id

    if category_id is not None:
        category_stmt = select(WorkCategory).where(
            WorkCategory.id == category_id,
            WorkCategory.company_code == company_code,
        )
        category_result = await db.execute(category_stmt)
        category = category_result.scalar_one_or_none()
        if not category:
            raise ValueError("Category not found for current company")
    elif company_code:
        category = await get_primary_company_category(db, company_code=company_code)
        if category is not None:
            category_id = category.id

    active_category_persona = None
    active_department_persona = None

    if category:
        active_category_persona = await get_active_persona_version(
            db,
            company_code=company_code,
            scope_type="category",
            category_id=category.id,
        )

    if department:
        active_department_persona = await get_active_persona_version(
            db,
            company_code=company_code,
            scope_type="department",
            department_id=department.id,
        )

    resolved_behavior = {}
    resolved_tool_policy = {}
    resolved_approval_policy = {}
    resolved_memory_policy = {}
    resolution_order = ["organization context"]

    if active_category_persona:
        resolved_behavior = deep_merge(
            resolved_behavior,
            parse_json_blob(active_category_persona.behavior_json),
        )
        resolved_tool_policy = deep_merge(
            resolved_tool_policy,
            parse_json_blob(active_category_persona.tool_policy_json),
        )
        resolved_approval_policy = deep_merge(
            resolved_approval_policy,
            parse_json_blob(active_category_persona.approval_policy_json),
        )
        resolved_memory_policy = deep_merge(
            resolved_memory_policy,
            parse_json_blob(active_category_persona.memory_policy_json),
        )
        resolution_order.append("category persona")

    if active_department_persona:
        resolved_behavior = deep_merge(
            resolved_behavior,
            parse_json_blob(active_department_persona.behavior_json),
        )
        resolved_tool_policy = deep_merge(
            resolved_tool_policy,
            parse_json_blob(active_department_persona.tool_policy_json),
        )
        resolved_approval_policy = deep_merge(
            resolved_approval_policy,
            parse_json_blob(active_department_persona.approval_policy_json),
        )
        resolved_memory_policy = deep_merge(
            resolved_memory_policy,
            parse_json_blob(active_department_persona.memory_policy_json),
        )
        resolution_order.append("department persona")

    resolved_user_preferences: Dict[str, Any] = {}
    if preference:
        resolved_user_preferences = {
            "preferred_tone": preference.preferred_tone,
            "approval_strictness": preference.approval_strictness,
            "output_format": preference.output_format,
            "communication_style": preference.communication_style,
            **parse_json_blob(preference.preferences_json),
        }
        resolution_order.append("user preference")

    return {
        "company": company,
        "company_config": company_config,
        "category": category,
        "department": department,
        "active_category_persona": active_category_persona,
        "active_department_persona": active_department_persona,
        "department_assignment": assignment,
        "user_preference": preference,
        "resolved_behavior": resolved_behavior,
        "resolved_tool_policy": resolved_tool_policy,
        "resolved_approval_policy": resolved_approval_policy,
        "resolved_memory_policy": resolved_memory_policy,
        "resolved_user_preferences": resolved_user_preferences,
        "resolution_order": resolution_order,
    }
