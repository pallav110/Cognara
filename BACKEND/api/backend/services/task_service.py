from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple

from fastapi import HTTPException, status
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from models import TaskActivity, User, WorkCategory, WorkDepartment, WorkTask


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def dump_json(value: Any, *, default: Any) -> str:
    payload = value if value is not None else default
    return json.dumps(payload)


def parse_json(raw_value: Optional[str], *, default: Any) -> Any:
    if not raw_value:
        return default
    try:
        parsed = json.loads(raw_value)
        return parsed if parsed is not None else default
    except json.JSONDecodeError:
        return default


def require_company_code(current_user: User) -> str:
    company_code = getattr(current_user, "company_id", None)
    if not company_code:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Current user is not associated with a company",
        )
    return company_code


async def get_task_or_404(
    db: AsyncSession,
    *,
    company_code: str,
    task_id: int,
) -> WorkTask:
    result = await db.execute(
        select(WorkTask).where(
            WorkTask.id == task_id,
            WorkTask.company_code == company_code,
        )
    )
    task = result.scalar_one_or_none()
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    return task


async def validate_task_access(
    db: AsyncSession,
    *,
    current_user: User,
    task: WorkTask,
) -> None:
    if current_user.is_admin() or current_user.is_superadmin():
        return
    if task.created_by_user_id == current_user.id or task.assignee_user_id == current_user.id:
        return
    raise HTTPException(status_code=403, detail="Access denied")


async def validate_user_in_company(
    db: AsyncSession,
    *,
    company_code: str,
    user_id: Optional[int],
) -> Optional[User]:
    if user_id is None:
        return None
    result = await db.execute(
        select(User).where(
            User.id == user_id,
            User.company_id == company_code,
        )
    )
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=400, detail="User not found in this company")
    return user


async def validate_task_taxonomy(
    db: AsyncSession,
    *,
    company_code: str,
    category_id: Optional[int],
    department_id: Optional[int],
) -> Tuple[Optional[WorkCategory], Optional[WorkDepartment]]:
    category = None
    department = None

    if category_id is not None:
        category_result = await db.execute(
            select(WorkCategory).where(
                WorkCategory.id == category_id,
                WorkCategory.company_code == company_code,
            )
        )
        category = category_result.scalar_one_or_none()
        if not category:
            raise HTTPException(status_code=400, detail="Category not found for this company")

    if department_id is not None:
        department_result = await db.execute(
            select(WorkDepartment).where(
                WorkDepartment.id == department_id,
                WorkDepartment.company_code == company_code,
            )
        )
        department = department_result.scalar_one_or_none()
        if not department:
            raise HTTPException(status_code=400, detail="Department not found for this company")
        if category and department.category_id != category.id:
            raise HTTPException(
                status_code=400,
                detail="Department does not belong to the selected category",
            )
        if not category:
            category_result = await db.execute(
                select(WorkCategory).where(WorkCategory.id == department.category_id)
            )
            category = category_result.scalar_one_or_none()

    return category, department


async def create_task_activity(
    db: AsyncSession,
    *,
    task: WorkTask,
    actor_user_id: Optional[int],
    event_type: str,
    note: Optional[str] = None,
    payload: Optional[Dict[str, Any]] = None,
) -> TaskActivity:
    activity = TaskActivity(
        task_id=task.id,
        company_code=task.company_code,
        actor_user_id=actor_user_id,
        event_type=event_type,
        note=note,
        payload_json=dump_json(payload, default={}),
    )
    db.add(activity)
    await db.flush()
    return activity


async def get_actor_map(
    db: AsyncSession,
    user_ids: Iterable[Optional[int]],
) -> Dict[int, Dict[str, Any]]:
    normalized_ids = sorted({user_id for user_id in user_ids if user_id})
    if not normalized_ids:
        return {}
    result = await db.execute(select(User).where(User.id.in_(normalized_ids)))
    users = result.scalars().all()
    return {
        user.id: {
            "user_id": user.id,
            "name": user.name,
            "email": user.email or user.username,
        }
        for user in users
    }


async def get_category_map(
    db: AsyncSession,
    category_ids: Iterable[Optional[int]],
) -> Dict[int, str]:
    normalized_ids = sorted({category_id for category_id in category_ids if category_id})
    if not normalized_ids:
        return {}
    result = await db.execute(select(WorkCategory).where(WorkCategory.id.in_(normalized_ids)))
    return {category.id: category.name for category in result.scalars().all()}


async def get_department_map(
    db: AsyncSession,
    department_ids: Iterable[Optional[int]],
) -> Dict[int, str]:
    normalized_ids = sorted({department_id for department_id in department_ids if department_id})
    if not normalized_ids:
        return {}
    result = await db.execute(select(WorkDepartment).where(WorkDepartment.id.in_(normalized_ids)))
    return {department.id: department.name for department in result.scalars().all()}


def task_to_response(
    task: WorkTask,
    *,
    actor_map: Dict[int, Dict[str, Any]],
    category_map: Dict[int, str],
    department_map: Dict[int, str],
) -> Dict[str, Any]:
    return {
        "id": task.id,
        "task_key": f"TASK-{task.id}",
        "company_code": task.company_code,
        "title": task.title,
        "description": task.description,
        "task_type": task.task_type,
        "status": task.status,
        "priority": task.priority,
        "approval_state": task.approval_state,
        "category_id": task.category_id,
        "category_name": category_map.get(task.category_id) if task.category_id else None,
        "department_id": task.department_id,
        "department_name": department_map.get(task.department_id) if task.department_id else None,
        "assignee": actor_map.get(task.assignee_user_id) if task.assignee_user_id else None,
        "created_by": actor_map.get(task.created_by_user_id) if task.created_by_user_id else None,
        "source_type": task.source_type,
        "source_id": task.source_id,
        "context": parse_json(task.context_json, default={}),
        "metadata": parse_json(task.task_metadata_json, default={}),
        "result": parse_json(task.result_json, default={}),
        "tags": parse_json(task.tags_json, default=[]),
        "due_at": task.due_at,
        "started_at": task.started_at,
        "completed_at": task.completed_at,
        "created_at": task.created_at,
        "updated_at": task.updated_at,
    }


def task_activity_to_response(
    activity: TaskActivity,
    *,
    actor_map: Dict[int, Dict[str, Any]],
) -> Dict[str, Any]:
    return {
        "id": activity.id,
        "task_id": activity.task_id,
        "company_code": activity.company_code,
        "actor": actor_map.get(activity.actor_user_id) if activity.actor_user_id else None,
        "event_type": activity.event_type,
        "note": activity.note,
        "payload": parse_json(activity.payload_json, default={}),
        "created_at": activity.created_at,
    }


async def build_task_response(
    db: AsyncSession,
    task: WorkTask,
) -> Dict[str, Any]:
    actor_map = await get_actor_map(db, [task.assignee_user_id, task.created_by_user_id])
    category_map = await get_category_map(db, [task.category_id])
    department_map = await get_department_map(db, [task.department_id])
    return task_to_response(
        task,
        actor_map=actor_map,
        category_map=category_map,
        department_map=department_map,
    )


async def build_task_list_response(
    db: AsyncSession,
    tasks: List[WorkTask],
) -> List[Dict[str, Any]]:
    actor_map = await get_actor_map(
        db,
        [task.assignee_user_id for task in tasks] + [task.created_by_user_id for task in tasks],
    )
    category_map = await get_category_map(db, [task.category_id for task in tasks])
    department_map = await get_department_map(db, [task.department_id for task in tasks])
    return [
        task_to_response(
            task,
            actor_map=actor_map,
            category_map=category_map,
            department_map=department_map,
        )
        for task in tasks
    ]


async def build_task_activity_list_response(
    db: AsyncSession,
    activities: List[TaskActivity],
) -> List[Dict[str, Any]]:
    actor_map = await get_actor_map(db, [activity.actor_user_id for activity in activities])
    return [
        task_activity_to_response(activity, actor_map=actor_map)
        for activity in activities
    ]


async def list_tasks_query(
    db: AsyncSession,
    *,
    current_user: User,
    company_code: str,
    scope: str,
    page: int,
    limit: int,
    status_filter: Optional[str],
    task_type: Optional[str],
    priority: Optional[str],
    assignee_user_id: Optional[int],
    department_id: Optional[int],
    category_id: Optional[int],
    source_type: Optional[str],
    source_id: Optional[str],
    search: Optional[str],
) -> Tuple[List[WorkTask], int]:
    stmt = select(WorkTask).where(WorkTask.company_code == company_code)

    if scope == "my" or not current_user.is_admin():
        stmt = stmt.where(
            or_(
                WorkTask.assignee_user_id == current_user.id,
                WorkTask.created_by_user_id == current_user.id,
            )
        )

    if status_filter:
        stmt = stmt.where(WorkTask.status == status_filter)
    if task_type:
        stmt = stmt.where(WorkTask.task_type == task_type)
    if priority:
        stmt = stmt.where(WorkTask.priority == priority)
    if assignee_user_id:
        stmt = stmt.where(WorkTask.assignee_user_id == assignee_user_id)
    if department_id:
        stmt = stmt.where(WorkTask.department_id == department_id)
    if category_id:
        stmt = stmt.where(WorkTask.category_id == category_id)
    if source_type:
        stmt = stmt.where(WorkTask.source_type == source_type)
    if source_id:
        stmt = stmt.where(WorkTask.source_id == source_id)
    if search:
        search_pattern = f"%{search}%"
        stmt = stmt.where(
            or_(
                WorkTask.title.ilike(search_pattern),
                WorkTask.description.ilike(search_pattern),
                WorkTask.task_type.ilike(search_pattern),
            )
        )

    total_result = await db.execute(select(func.count()).select_from(stmt.subquery()))
    total = int(total_result.scalar() or 0)

    paged_stmt = (
        stmt.order_by(WorkTask.updated_at.desc(), WorkTask.id.desc())
        .offset((page - 1) * limit)
        .limit(limit)
    )
    result = await db.execute(paged_stmt)
    return result.scalars().all(), total
