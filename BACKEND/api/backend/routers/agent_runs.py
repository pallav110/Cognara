from typing import List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from config.database import get_db
from core.dependencies import get_current_user
from models import AgentStep, User
from schemas import (
    AgentPipelineEventResponse,
    AgentRunCreateRequest,
    AgentRunDispatchResponse,
    AgentRunListResponse,
    AgentRunResponse,
    AgentRunSummaryResponse,
)
from services.agent_pipeline_service import (
    build_agent_run_list_response,
    build_agent_run_response,
    create_agent_run_with_initial_step,
    get_agent_run_or_404,
    list_agent_runs_query,
    mark_agent_dispatch_failed,
    require_company_code,
    validate_agent_run_access,
    validate_agent_run_connection_access,
)
from services.job_dispatcher import dispatch_agent_step


router = APIRouter(prefix="/agent-runs", tags=["Agent Pipeline"])


@router.post(
    "",
    response_model=AgentRunResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_agent_run(
    request: AgentRunCreateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    company_code = require_company_code(current_user)
    if request.connection_id is not None:
        await validate_agent_run_connection_access(
            db,
            current_user=current_user,
            company_code=company_code,
            connection_id=request.connection_id,
        )

    run, initial_step = await create_agent_run_with_initial_step(
        db,
        current_user=current_user,
        request=request,
    )
    run_id = run.id
    initial_step_id = initial_step.id
    initial_stage = initial_step.stage_key
    await db.commit()

    try:
        await dispatch_agent_step(initial_step_id, initial_stage)
    except Exception as exc:
        failed_run = await get_agent_run_or_404(
            db,
            company_code=company_code,
            run_id=run_id,
            include_details=False,
        )
        failed_step = await db.get(AgentStep, initial_step_id)
        if failed_step is not None:
            await mark_agent_dispatch_failed(
                db,
                run=failed_run,
                step=failed_step,
                error_message=str(exc),
            )
            await db.commit()
        raise HTTPException(
            status_code=500,
            detail="Agent run was created but initial dispatch failed",
        ) from exc

    refreshed_run = await get_agent_run_or_404(
        db,
        company_code=company_code,
        run_id=run_id,
        include_details=True,
    )
    await validate_agent_run_access(current_user=current_user, run=refreshed_run)
    return AgentRunResponse(**await build_agent_run_response(db, refreshed_run))


@router.get("", response_model=AgentRunListResponse)
async def list_agent_runs(
    scope: Literal["my", "company"] = Query(default="my"),
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=20, ge=1, le=100),
    status_filter: Optional[str] = Query(default=None, alias="status"),
    surface_type: Optional[str] = Query(default=None),
    pipeline_key: Optional[str] = Query(default=None),
    connection_id: Optional[int] = Query(default=None),
    source_type: Optional[str] = Query(default=None),
    source_id: Optional[str] = Query(default=None),
    search: Optional[str] = Query(default=None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    company_code = require_company_code(current_user)
    if scope == "company" and not current_user.is_admin() and not current_user.is_superadmin():
        raise HTTPException(status_code=403, detail="Admin access required for company run scope")

    runs, total = await list_agent_runs_query(
        db,
        current_user=current_user,
        company_code=company_code,
        scope=scope,
        page=page,
        limit=limit,
        status_filter=status_filter,
        surface_type=surface_type,
        pipeline_key=pipeline_key,
        connection_id=connection_id,
        source_type=source_type,
        source_id=source_id,
        search=search,
    )
    return AgentRunListResponse(
        runs=[AgentRunSummaryResponse(**item) for item in await build_agent_run_list_response(db, runs)],
        total=total,
        page=page,
        pages=(total + limit - 1) // limit if total else 1,
    )


@router.get("/{run_id}", response_model=AgentRunResponse)
async def get_agent_run(
    run_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    company_code = require_company_code(current_user)
    run = await get_agent_run_or_404(
        db,
        company_code=company_code,
        run_id=run_id,
        include_details=True,
    )
    await validate_agent_run_access(current_user=current_user, run=run)
    return AgentRunResponse(**await build_agent_run_response(db, run))


@router.get("/{run_id}/dispatch", response_model=AgentRunDispatchResponse)
async def get_agent_run_dispatch_state(
    run_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    company_code = require_company_code(current_user)
    run = await get_agent_run_or_404(
        db,
        company_code=company_code,
        run_id=run_id,
        include_details=True,
    )
    await validate_agent_run_access(current_user=current_user, run=run)

    if not run.steps:
        raise HTTPException(status_code=409, detail="Run has no pipeline steps")

    current_step = sorted(run.steps, key=lambda item: (item.step_order, item.id))[-1]
    return AgentRunDispatchResponse(
        status=current_step.status,
        run_id=run.id,
        step_id=current_step.id,
        stage_key=current_step.stage_key,
        queue_name=current_step.queue_name,
    )


@router.get("/{run_id}/events", response_model=List[AgentPipelineEventResponse])
async def list_agent_run_events(
    run_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    company_code = require_company_code(current_user)
    run = await get_agent_run_or_404(
        db,
        company_code=company_code,
        run_id=run_id,
        include_details=True,
    )
    await validate_agent_run_access(current_user=current_user, run=run)
    payload = await build_agent_run_response(db, run)
    return [AgentPipelineEventResponse(**item) for item in payload["events"]]
