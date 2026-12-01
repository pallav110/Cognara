from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from config.database import get_db
from core.dependencies import get_current_user
from models import TaskActivity, User, WorkTask
from schemas import (
    TaskActivityCreateRequest,
    TaskActivityResponse,
    TaskCreateRequest,
    TaskListResponse,
    TaskResponse,
    TaskStatusTransitionRequest,
    TaskUpdateRequest,
)
from services.task_service import (
    build_task_activity_list_response,
    build_task_list_response,
    build_task_response,
    create_task_activity,
    get_task_or_404,
    list_tasks_query,
    require_company_code,
    utcnow,
    validate_task_access,
    validate_task_taxonomy,
    validate_user_in_company,
    dump_json,
)


router = APIRouter(prefix="/tasks", tags=["Tasks"])


@router.post("", response_model=TaskResponse, status_code=status.HTTP_201_CREATED)
async def create_task(
    request: TaskCreateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    company_code = require_company_code(current_user)
    title = request.title.strip()
    task_type = request.task_type.strip()
    if not title:
        raise HTTPException(status_code=400, detail="Task title cannot be empty")
    if not task_type:
        raise HTTPException(status_code=400, detail="Task type cannot be empty")

    assignee = await validate_user_in_company(
        db,
        company_code=company_code,
        user_id=request.assignee_user_id,
    )
    category, department = await validate_task_taxonomy(
        db,
        company_code=company_code,
        category_id=request.category_id,
        department_id=request.department_id,
    )

    task = WorkTask(
        company_code=company_code,
        title=title,
        description=request.description,
        task_type=task_type,
        status="queued",
        priority=request.priority.value,
        approval_state=request.approval_state.value,
        category_id=category.id if category else None,
        department_id=department.id if department else None,
        assignee_user_id=assignee.id if assignee else None,
        created_by_user_id=current_user.id,
        source_type=request.source_type,
        source_id=request.source_id,
        context_json=dump_json(request.context, default={}),
        task_metadata_json=dump_json(request.metadata, default={}),
        tags_json=dump_json(request.tags, default=[]),
        due_at=request.due_at,
    )
    db.add(task)
    await db.flush()

    await create_task_activity(
        db,
        task=task,
        actor_user_id=current_user.id,
        event_type="created",
        note="Task created",
        payload={
            "status": task.status,
            "priority": task.priority,
            "approval_state": task.approval_state,
        },
    )

    await db.commit()
    await db.refresh(task)
    return TaskResponse(**await build_task_response(db, task))


@router.get("", response_model=TaskListResponse)
async def list_tasks(
    scope: Literal["my", "company"] = Query(default="my"),
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=20, ge=1, le=100),
    status_filter: Optional[str] = Query(default=None, alias="status"),
    task_type: Optional[str] = Query(default=None),
    priority: Optional[str] = Query(default=None),
    assignee_user_id: Optional[int] = Query(default=None),
    department_id: Optional[int] = Query(default=None),
    category_id: Optional[int] = Query(default=None),
    source_type: Optional[str] = Query(default=None),
    source_id: Optional[str] = Query(default=None),
    search: Optional[str] = Query(default=None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    company_code = require_company_code(current_user)
    if scope == "company" and not current_user.is_admin():
        raise HTTPException(status_code=403, detail="Admin access required for company task scope")

    tasks, total = await list_tasks_query(
        db,
        current_user=current_user,
        company_code=company_code,
        scope=scope,
        page=page,
        limit=limit,
        status_filter=status_filter,
        task_type=task_type,
        priority=priority,
        assignee_user_id=assignee_user_id,
        department_id=department_id,
        category_id=category_id,
        source_type=source_type,
        source_id=source_id,
        search=search,
    )
    return TaskListResponse(
        tasks=[TaskResponse(**task) for task in await build_task_list_response(db, tasks)],
        total=total,
        page=page,
        pages=(total + limit - 1) // limit if total else 1,
    )


@router.get("/{task_id}", response_model=TaskResponse)
async def get_task(
    task_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    company_code = require_company_code(current_user)
    task = await get_task_or_404(db, company_code=company_code, task_id=task_id)
    await validate_task_access(db, current_user=current_user, task=task)
    return TaskResponse(**await build_task_response(db, task))


@router.patch("/{task_id}", response_model=TaskResponse)
async def update_task(
    task_id: int,
    request: TaskUpdateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    company_code = require_company_code(current_user)
    task = await get_task_or_404(db, company_code=company_code, task_id=task_id)
    await validate_task_access(db, current_user=current_user, task=task)

    managed_fields = {"assignee_user_id", "category_id", "department_id", "approval_state"}
    if not current_user.is_admin() and managed_fields.intersection(request.model_fields_set):
        raise HTTPException(status_code=403, detail="Only admins can update assignment and governance fields")

    changed_fields: list[str] = []

    if request.title is not None:
        task.title = request.title
        changed_fields.append("title")
    if request.description is not None:
        task.description = request.description
        changed_fields.append("description")
    if request.task_type is not None:
        task.task_type = request.task_type
        changed_fields.append("task_type")
    if request.priority is not None:
        task.priority = request.priority.value
        changed_fields.append("priority")
    if request.approval_state is not None:
        task.approval_state = request.approval_state.value
        changed_fields.append("approval_state")
    if "assignee_user_id" in request.model_fields_set:
        assignee = await validate_user_in_company(
            db,
            company_code=company_code,
            user_id=request.assignee_user_id,
        )
        task.assignee_user_id = assignee.id if assignee else None
        changed_fields.append("assignee_user_id")

    next_category_id = request.category_id if "category_id" in request.model_fields_set else task.category_id
    next_department_id = request.department_id if "department_id" in request.model_fields_set else task.department_id
    if "category_id" in request.model_fields_set or "department_id" in request.model_fields_set:
        category, department = await validate_task_taxonomy(
            db,
            company_code=company_code,
            category_id=next_category_id,
            department_id=next_department_id,
        )
        task.category_id = category.id if category else None
        task.department_id = department.id if department else None
        if "category_id" in request.model_fields_set:
            changed_fields.append("category_id")
        if "department_id" in request.model_fields_set:
            changed_fields.append("department_id")

    if request.source_type is not None:
        task.source_type = request.source_type
        changed_fields.append("source_type")
    if request.source_id is not None:
        task.source_id = request.source_id
        changed_fields.append("source_id")
    if request.context is not None:
        task.context_json = dump_json(request.context, default={})
        changed_fields.append("context")
    if request.metadata is not None:
        task.task_metadata_json = dump_json(request.metadata, default={})
        changed_fields.append("metadata")
    if request.result is not None:
        task.result_json = dump_json(request.result, default={})
        changed_fields.append("result")
    if request.tags is not None:
        task.tags_json = dump_json(request.tags, default=[])
        changed_fields.append("tags")
    if "due_at" in request.model_fields_set:
        task.due_at = request.due_at
        changed_fields.append("due_at")

    if changed_fields:
        await create_task_activity(
            db,
            task=task,
            actor_user_id=current_user.id,
            event_type="updated",
            note="Task updated",
            payload={"changed_fields": changed_fields},
        )

    await db.commit()
    await db.refresh(task)
    return TaskResponse(**await build_task_response(db, task))


@router.post("/{task_id}/status", response_model=TaskResponse)
async def transition_task_status(
    task_id: int,
    request: TaskStatusTransitionRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    company_code = require_company_code(current_user)
    task = await get_task_or_404(db, company_code=company_code, task_id=task_id)
    await validate_task_access(db, current_user=current_user, task=task)

    previous_status = task.status
    task.status = request.status.value

    if request.approval_state is not None:
        task.approval_state = request.approval_state.value
    if request.result is not None:
        task.result_json = dump_json(request.result, default={})

    timestamp = utcnow()
    if task.status == "in_progress" and task.started_at is None:
        task.started_at = timestamp
    if task.status == "completed":
        task.completed_at = timestamp
    if task.status in {"draft", "queued", "blocked", "needs_review", "approved", "rejected"}:
        task.completed_at = None

    await create_task_activity(
        db,
        task=task,
        actor_user_id=current_user.id,
        event_type="status_changed",
        note=request.note,
        payload={
            "previous_status": previous_status,
            "new_status": task.status,
            "approval_state": task.approval_state,
        },
    )

    await db.commit()
    await db.refresh(task)
    return TaskResponse(**await build_task_response(db, task))


@router.get("/{task_id}/activities", response_model=list[TaskActivityResponse])
async def list_task_activities(
    task_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    company_code = require_company_code(current_user)
    task = await get_task_or_404(db, company_code=company_code, task_id=task_id)
    await validate_task_access(db, current_user=current_user, task=task)

    result = await db.execute(
        select(TaskActivity)
        .where(TaskActivity.task_id == task.id)
        .order_by(TaskActivity.created_at.asc(), TaskActivity.id.asc())
    )
    activities = result.scalars().all()
    return [TaskActivityResponse(**activity) for activity in await build_task_activity_list_response(db, activities)]


@router.post("/{task_id}/activities", response_model=TaskActivityResponse, status_code=status.HTTP_201_CREATED)
async def create_task_note(
    task_id: int,
    request: TaskActivityCreateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    company_code = require_company_code(current_user)
    task = await get_task_or_404(db, company_code=company_code, task_id=task_id)
    await validate_task_access(db, current_user=current_user, task=task)

    activity = await create_task_activity(
        db,
        task=task,
        actor_user_id=current_user.id,
        event_type=request.event_type.value,
        note=request.note,
        payload=request.payload,
    )
    await db.commit()
    activities = await build_task_activity_list_response(db, [activity])
    return TaskActivityResponse(**activities[0])
