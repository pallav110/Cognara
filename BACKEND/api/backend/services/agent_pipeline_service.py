from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, Tuple

from fastapi import HTTPException
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from models import AgentEvent, AgentRun, AgentStep, Connection, User
from services.task_service import dump_json, get_actor_map, parse_json, require_company_code, utcnow
from utils.permissions import calculate_connection_permission


AGENT_STAGE_SEQUENCE: tuple[str, ...] = (
    "plan",
    "execute",
    "validate",
    "memory",
    "notify",
)

AGENT_STAGE_QUEUE_MAP: Dict[str, str] = {
    "plan": "agent_plan",
    "execute": "agent_execute",
    "validate": "agent_validate",
    "repair": "agent_repair",
    "memory": "agent_memory",
    "notify": "agent_notify",
}

AGENT_STAGE_TASK_MAP: Dict[str, str] = {
    "plan": "agent.plan",
    "execute": "agent.execute",
    "validate": "agent.validate",
    "repair": "agent.repair",
    "memory": "agent.memory",
    "notify": "agent.notify",
}


def get_agent_stage_queue(stage_key: str) -> str:
    queue_name = AGENT_STAGE_QUEUE_MAP.get(stage_key)
    if not queue_name:
        raise HTTPException(status_code=400, detail=f"Unsupported agent stage: {stage_key}")
    return queue_name


def get_agent_stage_task_name(stage_key: str) -> str:
    task_name = AGENT_STAGE_TASK_MAP.get(stage_key)
    if not task_name:
        raise HTTPException(status_code=400, detail=f"Unsupported agent stage: {stage_key}")
    return task_name


def get_next_agent_stage(stage_key: str) -> Optional[str]:
    try:
        index = AGENT_STAGE_SEQUENCE.index(stage_key)
    except ValueError:
        return None
    next_index = index + 1
    if next_index >= len(AGENT_STAGE_SEQUENCE):
        return None
    return AGENT_STAGE_SEQUENCE[next_index]


async def create_agent_event(
    db: AsyncSession,
    *,
    run: AgentRun,
    event_type: str,
    message: Optional[str] = None,
    payload: Optional[Dict[str, Any]] = None,
    step: Optional[AgentStep] = None,
    actor_type: str = "system",
    actor_user_id: Optional[int] = None,
) -> AgentEvent:
    event = AgentEvent(
        run_id=run.id,
        step_id=step.id if step else None,
        company_code=run.company_code,
        actor_type=actor_type,
        actor_user_id=actor_user_id,
        event_type=event_type,
        message=message,
        payload_json=dump_json(payload, default={}),
    )
    db.add(event)
    await db.flush()
    return event


async def validate_agent_run_connection_access(
    db: AsyncSession,
    *,
    current_user: User,
    company_code: str,
    connection_id: int,
) -> Connection:
    result = await db.execute(
        select(Connection, User.company_id)
        .join(User, Connection.user_id == User.id)
        .where(
            Connection.id == connection_id,
            Connection.is_deleted == 0,
        )
    )
    row = result.first()
    if not row:
        raise HTTPException(status_code=404, detail="Connection not found")

    connection, owner_company_code = row
    if not current_user.is_superadmin() and owner_company_code != company_code:
        raise HTTPException(status_code=403, detail="Connection belongs to a different company")

    if not current_user.is_superadmin():
        permission = await calculate_connection_permission(current_user, connection, db)
        if not permission:
            raise HTTPException(status_code=403, detail="Access denied for this connection")

    return connection


async def get_agent_run_or_404(
    db: AsyncSession,
    *,
    company_code: str,
    run_id: int,
    include_details: bool = False,
) -> AgentRun:
    stmt = select(AgentRun).where(
        AgentRun.id == run_id,
        AgentRun.company_code == company_code,
    )
    if include_details:
        stmt = stmt.options(
            selectinload(AgentRun.steps),
            selectinload(AgentRun.events),
        )
    result = await db.execute(stmt)
    run = result.scalar_one_or_none()
    if not run:
        raise HTTPException(status_code=404, detail="Agent run not found")
    return run


async def validate_agent_run_access(
    *,
    current_user: User,
    run: AgentRun,
) -> None:
    if current_user.is_superadmin() or current_user.is_admin():
        return
    if run.user_id == current_user.id:
        return
    raise HTTPException(status_code=403, detail="Access denied")


async def list_agent_runs_query(
    db: AsyncSession,
    *,
    current_user: User,
    company_code: str,
    scope: str,
    page: int,
    limit: int,
    status_filter: Optional[str],
    surface_type: Optional[str],
    pipeline_key: Optional[str],
    connection_id: Optional[int],
    source_type: Optional[str],
    source_id: Optional[str],
    search: Optional[str],
) -> Tuple[List[AgentRun], int]:
    stmt = select(AgentRun).where(AgentRun.company_code == company_code)
    if scope != "company" or (not current_user.is_admin() and not current_user.is_superadmin()):
        stmt = stmt.where(AgentRun.user_id == current_user.id)

    if status_filter:
        stmt = stmt.where(AgentRun.status == status_filter)
    if surface_type:
        stmt = stmt.where(AgentRun.surface_type == surface_type)
    if pipeline_key:
        stmt = stmt.where(AgentRun.pipeline_key == pipeline_key)
    if connection_id is not None:
        stmt = stmt.where(AgentRun.connection_id == connection_id)
    if source_type:
        stmt = stmt.where(AgentRun.source_type == source_type)
    if source_id:
        stmt = stmt.where(AgentRun.source_id == source_id)
    if search:
        pattern = f"%{search.strip()}%"
        stmt = stmt.where(
            or_(
                AgentRun.prompt.ilike(pattern),
                AgentRun.pipeline_key.ilike(pattern),
                AgentRun.source_type.ilike(pattern),
                AgentRun.source_id.ilike(pattern),
            )
        )

    total_stmt = select(func.count()).select_from(stmt.subquery())
    total = (await db.execute(total_stmt)).scalar_one()

    paged_stmt = (
        stmt.order_by(AgentRun.updated_at.desc(), AgentRun.id.desc())
        .offset((page - 1) * limit)
        .limit(limit)
    )
    runs = (await db.execute(paged_stmt)).scalars().all()
    return runs, total


async def create_agent_run_with_initial_step(
    db: AsyncSession,
    *,
    current_user: User,
    request: Any,
) -> Tuple[AgentRun, AgentStep]:
    company_code = require_company_code(current_user)
    now = utcnow()
    initial_stage = request.initial_stage.value if hasattr(request.initial_stage, "value") else str(request.initial_stage)
    queue_name = get_agent_stage_queue(initial_stage)

    run = AgentRun(
        company_code=company_code,
        user_id=current_user.id,
        connection_id=request.connection_id,
        surface_type=request.surface_type,
        pipeline_key=request.pipeline_key,
        status="queued",
        current_stage=initial_stage,
        priority=request.priority.value if hasattr(request.priority, "value") else str(request.priority),
        source_type=request.source_type,
        source_id=request.source_id,
        prompt=request.prompt,
        input_json=dump_json(request.input, default={}),
        context_json=dump_json(request.context, default={}),
        output_json=dump_json({}, default={}),
        error_json=dump_json({}, default={}),
    )
    db.add(run)
    await db.flush()

    step = AgentStep(
        run_id=run.id,
        company_code=company_code,
        step_key=initial_stage,
        stage_key=initial_stage,
        queue_name=queue_name,
        status="queued",
        step_order=1,
        input_json=dump_json(
            {
                "input": request.input,
                "context": request.context,
                "surface_type": request.surface_type,
                "pipeline_key": request.pipeline_key,
            },
            default={},
        ),
        result_json=dump_json({}, default={}),
        error_json=dump_json({}, default={}),
        scheduled_at=now,
    )
    db.add(step)
    await db.flush()

    await create_agent_event(
        db,
        run=run,
        actor_type="user",
        actor_user_id=current_user.id,
        event_type="run_created",
        message="Agent run created",
        payload={
            "initial_stage": initial_stage,
            "surface_type": run.surface_type,
            "pipeline_key": run.pipeline_key,
        },
    )
    await create_agent_event(
        db,
        run=run,
        step=step,
        actor_type="system",
        event_type="step_enqueued",
        message="Initial agent stage queued",
        payload={"queue_name": queue_name},
    )

    return run, step


async def mark_agent_dispatch_failed(
    db: AsyncSession,
    *,
    run: AgentRun,
    step: AgentStep,
    error_message: str,
) -> None:
    now = utcnow()
    payload = {
        "error": error_message,
        "stage_key": step.stage_key,
        "queue_name": step.queue_name,
    }
    run.status = "failed"
    run.current_stage = step.stage_key
    run.error_json = dump_json(payload, default={})
    if run.started_at is None:
        run.started_at = now
    step.status = "failed"
    step.error_json = dump_json(payload, default={})
    step.completed_at = now
    await create_agent_event(
        db,
        run=run,
        step=step,
        actor_type="system",
        event_type="dispatch_failed",
        message="Agent step dispatch failed",
        payload=payload,
    )


def build_agent_stage_placeholder_result(
    *,
    run: AgentRun,
    step: AgentStep,
    next_stage: Optional[str],
) -> Dict[str, Any]:
    stage_summaries = {
        "plan": "Run context prepared and ready for execution logic.",
        "execute": "Execution lane completed placeholder orchestration work.",
        "validate": "Validation lane completed placeholder checks.",
        "repair": "Repair lane completed placeholder recovery handling.",
        "memory": "Memory lane completed placeholder persistence work.",
        "notify": "Notification lane completed placeholder delivery work.",
    }
    return {
        "run_id": run.id,
        "step_id": step.id,
        "stage_key": step.stage_key,
        "status": "completed",
        "summary": stage_summaries.get(step.stage_key, "Stage completed."),
        "surface_type": run.surface_type,
        "pipeline_key": run.pipeline_key,
        "next_stage": next_stage,
    }


def _step_to_response(step: AgentStep) -> Dict[str, Any]:
    return {
        "id": step.id,
        "run_id": step.run_id,
        "company_code": step.company_code,
        "step_key": step.step_key,
        "stage_key": step.stage_key,
        "queue_name": step.queue_name,
        "status": step.status,
        "step_order": step.step_order,
        "attempt_count": step.attempt_count,
        "max_attempts": step.max_attempts,
        "blocking_task_id": step.blocking_task_id,
        "input": parse_json(step.input_json, default={}),
        "result": parse_json(step.result_json, default={}),
        "error": parse_json(step.error_json, default={}),
        "scheduled_at": step.scheduled_at,
        "started_at": step.started_at,
        "completed_at": step.completed_at,
        "created_at": step.created_at,
        "updated_at": step.updated_at,
    }


def _event_to_response(
    event: AgentEvent,
    *,
    actor_map: Dict[int, Dict[str, Any]],
) -> Dict[str, Any]:
    return {
        "id": event.id,
        "run_id": event.run_id,
        "step_id": event.step_id,
        "company_code": event.company_code,
        "actor_type": event.actor_type,
        "actor": actor_map.get(event.actor_user_id) if event.actor_user_id else None,
        "event_type": event.event_type,
        "message": event.message,
        "payload": parse_json(event.payload_json, default={}),
        "created_at": event.created_at,
    }


def _run_summary_to_response(
    run: AgentRun,
    *,
    actor_map: Dict[int, Dict[str, Any]],
) -> Dict[str, Any]:
    return {
        "id": run.id,
        "company_code": run.company_code,
        "requested_by": actor_map.get(run.user_id),
        "connection_id": run.connection_id,
        "surface_type": run.surface_type,
        "pipeline_key": run.pipeline_key,
        "status": run.status,
        "current_stage": run.current_stage,
        "priority": run.priority,
        "source_type": run.source_type,
        "source_id": run.source_id,
        "prompt": run.prompt,
        "input": parse_json(run.input_json, default={}),
        "context": parse_json(run.context_json, default={}),
        "output": parse_json(run.output_json, default={}),
        "error": parse_json(run.error_json, default={}),
        "started_at": run.started_at,
        "completed_at": run.completed_at,
        "created_at": run.created_at,
        "updated_at": run.updated_at,
    }


async def build_agent_run_list_response(
    db: AsyncSession,
    runs: Iterable[AgentRun],
) -> List[Dict[str, Any]]:
    runs = list(runs)
    actor_map = await get_actor_map(db, [run.user_id for run in runs])
    return [
        _run_summary_to_response(run, actor_map=actor_map)
        for run in runs
    ]


async def build_agent_run_response(
    db: AsyncSession,
    run: AgentRun,
) -> Dict[str, Any]:
    actor_ids: List[Optional[int]] = [run.user_id]
    if getattr(run, "events", None):
        actor_ids.extend(event.actor_user_id for event in run.events)
    actor_map = await get_actor_map(db, actor_ids)

    steps = sorted(list(getattr(run, "steps", []) or []), key=lambda step: (step.step_order, step.id))
    events = sorted(list(getattr(run, "events", []) or []), key=lambda event: (event.created_at, event.id))
    payload = _run_summary_to_response(run, actor_map=actor_map)
    payload["steps"] = [_step_to_response(step) for step in steps]
    payload["events"] = [_event_to_response(event, actor_map=actor_map) for event in events]
    return payload
