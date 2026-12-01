"""
Dashboard Router - Core CRUD Operations

Extracted from main.py as part of refactoring (Chunk 1).
"""
import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Response, BackgroundTasks, Query
from fastapi.responses import Response as FastAPIResponse, StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, delete, func
from sqlalchemy.orm import selectinload

logger = logging.getLogger(__name__)

from config.database import get_db
from core.dependencies import get_current_user
from models import (
    User, Dashboard, DashboardWidget, DashboardVersion, DashboardLog,
    DashboardChatSession, DashboardChatMessage, Chart, ChatMessage, ChatSession,
    PinnedDashboard
)
from schemas import (
    DashboardCreate, DashboardUpdate, DashboardResponse,
    DashboardListResponse, DashboardListPageResponse, PinDashboardResponse, DashboardWidgetResponse,
    DashboardConfigSaveRequest, DashboardSaveRequest, DashboardWidgetCreate,
    WidgetTitleUpdateRequest, WidgetAxisUpdateRequest,
    ShareDashboardPDFRequest, ShareDashboardPDFResponse,
    UpdateDashboardPermissionsRequest,
    DashboardVersionResponse, DetailedVersionsResponse,
    DashboardRefreshIntervalRequest, WidgetRefreshIntervalRequest,
    DashboardRefreshSettingsResponse, WidgetRefreshSettingResponse,
    ScheduleDashboardEmailRequest, ScheduleDashboardEmailResponse,
    UpdateDashboardEmailScheduleRequest, DashboardScheduleListItem,
    DashboardLogResponse, DashboardLogsResponse,
)
from config.database import db_manager
from services.pdf import (
    generate_pdf_from_widgets,
    generate_pdf_from_chat_chart_and_summary,
    get_latest_dashboard_summary_markdown,
)
from services.audit_service import (
    log_dashboard_created,
    log_dashboard_updated,
    log_dashboard_deleted,
    log_widget_created,
    log_widget_updated,
    log_widget_deleted,
)
from utils.widget_placement import suggest_widget_placement
from utils.validation import validate_and_filter_emails


router = APIRouter(tags=["Dashboards"])


# =============================================================================
# Helper Functions
# =============================================================================

def log_error(message: str, error: Exception = None):
    """Log error messages using structured logging."""
    if error:
        logger.error("%s - %s", message, error)
    else:
        logger.error(message)


def _estimate_widget_data_points(widget_config: dict | None) -> int | None:
    """Best-effort estimate of data point count from widget config payloads."""
    if not isinstance(widget_config, dict):
        return None

    data = widget_config.get("data")
    if isinstance(data, list):
        return len(data)
    if isinstance(data, dict):
        for key in ("rows", "items", "labels", "points"):
            value = data.get(key)
            if isinstance(value, list):
                return len(value)

    for key in ("rows", "items", "labels", "points"):
        value = widget_config.get(key)
        if isinstance(value, list):
            return len(value)
    return None


from utils.permissions import calculate_effective_permission


def convert_dashboard_to_response(dashboard: Dashboard) -> DashboardResponse:
    """Convert dashboard database object to response model with aggregate status check."""
    widget_responses = []
    dashboard_status = 0
    
    for widget in dashboard.widgets:
        chart_data = None
        if widget.chart:
            if widget.chart.is_refreshing == 1:
                dashboard_status = 1
            if widget.chart and widget.chart.chart_data:
                try:
                    chart_data = json.loads(widget.chart.chart_data)
                except (json.JSONDecodeError, TypeError):
                    chart_data = {}

        # Filter out widgets with null or 0 values for default dashboards
        if bool(dashboard.is_default):
            should_skip = False
            
            if chart_data:
                # Check 1: Metric Value
                # Treat 'value' as empty if it's None, 0, or '0'
                value = chart_data.get('value')
                if value is None and isinstance(chart_data.get('data'), dict):
                    value = chart_data.get('data').get('value')
                
                is_value_empty = (value is None or value == 0 or value == '0')

                # Check 2: Data Array
                # Treat 'data' as empty if it's not a list or has length 0
                data_array = chart_data.get('data')
                is_data_empty = (not isinstance(data_array, list) or len(data_array) == 0)

                if is_value_empty and is_data_empty:
                    should_skip = True
            else:
                # Skip widgets with no chart_data at all
                should_skip = True
            
            if should_skip:
                continue

        # Parse widget_config and extract convenience fields
        widget_config = json.loads(widget.widget_config) if widget.widget_config else None
        available_filters = []
        sql_query = None
        if widget_config:
            available_filters = widget_config.get("available_filters", [])
            sql_query = widget_config.get("sql_query")

        widget_responses.append(DashboardWidgetResponse(
            id=widget.id,
            dashboard_id=widget.dashboard_id,
            chart_id=widget.chart_id,
            widget_type=widget.widget_type,
            title=widget.title,
            position_x=widget.position_x,
            position_y=widget.position_y,
            width=widget.width,
            height=widget.height,
            widget_config=widget_config,
            created_at=widget.created_at,
            updated_at=widget.updated_at,
            chart_data=chart_data,
            available_filters=available_filters,
            sql_query=sql_query,
        ))

    return DashboardResponse(
        id=dashboard.id,
        user_id=dashboard.user_id,
        name=dashboard.name,
        description=dashboard.description,
        is_default=bool(dashboard.is_default),
        layout_config=json.loads(dashboard.layout_config) if dashboard.layout_config else None,
        visible_roles=dashboard.get_visible_roles(),
        created_at=dashboard.created_at,
        updated_at=dashboard.updated_at,
        widgets=widget_responses,
        is_refreshing=dashboard_status
    )


async def create_dashboard_version_snapshot(
    db: AsyncSession,
    dashboard: Dashboard,
    triggering_prompt: str
) -> None:
    """Persist a snapshot of the current dashboard state for undo/redo history."""
    result = await db.execute(
        select(DashboardWidget).where(DashboardWidget.dashboard_id == dashboard.id)
    )
    current_widgets = result.scalars().all()

    widgets_snapshot_data = []
    for widget in current_widgets:
        widgets_snapshot_data.append({
            "id": widget.id,
            "chart_id": widget.chart_id,
            "widget_type": widget.widget_type,
            "title": widget.title,
            "position_x": widget.position_x,
            "position_y": widget.position_y,
            "width": widget.width,
            "height": widget.height,
            "widget_config": widget.widget_config
        })

    dashboard_version = DashboardVersion(
        dashboard_id=dashboard.id,
        layout_config_snapshot=dashboard.layout_config,
        widgets_snapshot=json.dumps(widgets_snapshot_data),
        triggering_prompt=triggering_prompt
    )
    db.add(dashboard_version)


def _diff_state(before: dict, after: dict):
    """Return (filtered_before, filtered_after) keeping only keys whose values changed."""
    changed = {k for k in (before.keys() | after.keys()) if before.get(k) != after.get(k)}
    if not changed:
        return None, None
    return {k: before.get(k) for k in changed}, {k: after.get(k) for k in changed}


async def create_dashboard_log(
    db: AsyncSession,
    dashboard: Dashboard,
    user: User,
    action: str,
    action_label: str,
    before_state: Optional[dict] = None,
    after_state: Optional[dict] = None,
    triggered_by: str = "user",
    prompt: Optional[str] = None,
) -> None:
    """Append an audit log entry. Caller is responsible for commit."""
    if before_state is not None and after_state is not None:
        before_state, after_state = _diff_state(before_state, after_state)

    entry = DashboardLog(
        dashboard_id=dashboard.id,
        dashboard_name=dashboard.name,
        user_id=user.id,
        user_name=user.username,
        action=action,
        action_label=action_label,
        triggered_by=triggered_by,
        prompt=prompt,
        before_state=json.dumps(before_state) if before_state is not None else None,
        after_state=json.dumps(after_state) if after_state is not None else None,
    )
    db.add(entry)


async def get_dashboard_with_save_permission(
    db: AsyncSession,
    dashboard_id: int,
    current_user: User
) -> Dashboard:
    """Load dashboard and validate user can modify it."""
    result = await db.execute(
        select(Dashboard).where(Dashboard.id == dashboard_id)
    )
    dashboard = result.scalar_one_or_none()

    if not dashboard:
        raise HTTPException(status_code=404, detail="Dashboard not found")

    permission = await calculate_effective_permission(current_user, dashboard, db)
    if permission not in ['edit', 'delete']:
        raise HTTPException(status_code=403, detail="Insufficient permissions to save this dashboard")

    return dashboard


def apply_widget_payload(
    widget: DashboardWidget,
    widget_data: DashboardWidgetCreate,
    include_position: bool = True
) -> None:
    """Apply incoming widget payload to an existing dashboard widget."""
    widget.chart_id = widget_data.chart_id
    widget.widget_type = widget_data.widget_type
    widget.title = widget_data.title
    if include_position:
        widget.position_x = widget_data.position_x
        widget.position_y = widget_data.position_y
    widget.width = widget_data.width
    widget.height = widget_data.height
    widget.widget_config = json.dumps(widget_data.widget_config) if widget_data.widget_config else None


# =============================================================================
# Dashboard CRUD Endpoints
# =============================================================================

@router.post("/dashboards", response_model=DashboardResponse)
async def create_dashboard(
    dashboard: DashboardCreate,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    '''Create a new dashboard'''
    if dashboard.is_default:
        stmt = select(Dashboard).where(
            Dashboard.user_id == current_user.id,
            Dashboard.is_default == 1
        )
        result = await db.execute(stmt)
        existing_defaults = result.scalars().all()
        
        for d in existing_defaults:
            d.is_default = 0
        await db.flush()
    
    new_dashboard = Dashboard(
        user_id=current_user.id,
        name=dashboard.name,
        description=dashboard.description,
        is_default=1 if dashboard.is_default else 0,
        layout_config=json.dumps(dashboard.layout_config) if dashboard.layout_config else None
    )
    
    db.add(new_dashboard)
    await db.commit()
    await db.refresh(new_dashboard)

    await create_dashboard_log(
        db, new_dashboard, current_user,
        action="dashboard_created",
        action_label=f"{current_user.username} created dashboard \"{new_dashboard.name}\"",
        after_state={"name": new_dashboard.name, "description": new_dashboard.description},
    )
    await db.commit()

    stmt = select(Dashboard).options(
        selectinload(Dashboard.widgets)
    ).where(Dashboard.id == new_dashboard.id)

    result = await db.execute(stmt)
    dashboard_with_widgets = result.scalar_one()

    return convert_dashboard_to_response(dashboard_with_widgets)


@router.get("/dashboards", response_model=DashboardListPageResponse)
async def get_user_dashboards(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    '''Get dashboards owned by the current user, sorted by most recently updated.
    Returns pinned dashboards separately alongside the full list.'''
    try:
        # Fetch dashboards owned by current user, sorted by updated_at desc (most recent first)
        stmt = select(Dashboard).where(
            Dashboard.user_id == current_user.id
        ).order_by(Dashboard.updated_at.desc())
        result = await db.execute(stmt)
        owned_dashboards = result.scalars().all()

        # Fetch pinned dashboard IDs for the current user
        pin_stmt = select(PinnedDashboard.dashboard_id).where(
            PinnedDashboard.user_id == current_user.id
        )
        pin_result = await db.execute(pin_stmt)
        pinned_ids = set(pin_result.scalars().all())

        all_responses = [
            DashboardListResponse.from_orm(
                dashboard,
                permission='delete',
                is_shared=False,
                is_pinned=dashboard.id in pinned_ids
            )
            for dashboard in owned_dashboards
        ]

        pinned = [r for r in all_responses if r.is_pinned]

        return DashboardListPageResponse(pinned_dashboards=pinned, dashboards=all_responses)

    except Exception as e:
        log_error("Error fetching dashboard list", e)
        raise HTTPException(status_code=500, detail="Could not retrieve dashboards.")


@router.get("/dashboards/shared", response_model=List[DashboardListResponse])
async def get_shared_dashboards(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    '''Get dashboards shared with the current user (not owned by them), sorted by most recently updated.

    Returns dashboards where user has access via:
    - Direct user_permissions assignment (e.g., admin assigned specific dashboard)
    - Role matching (user's role matches dashboard's visible_roles)
    - Public dashboards
    '''
    try:
        # Fetch non-owned dashboards only, sorted by updated_at desc
        stmt = select(Dashboard).options(
            selectinload(Dashboard.owner)
        ).where(
            Dashboard.user_id != current_user.id
        ).order_by(Dashboard.updated_at.desc())
        result = await db.execute(stmt)
        non_owned_dashboards = result.scalars().all()

        # Fetch pinned dashboard IDs for the current user
        pin_stmt = select(PinnedDashboard.dashboard_id).where(
            PinnedDashboard.user_id == current_user.id
        )
        pin_result = await db.execute(pin_stmt)
        pinned_ids = set(pin_result.scalars().all())

        # RBAC Filter: Include if user has any permission, mark as shared
        shared = []
        for dashboard in non_owned_dashboards:
            perm = await calculate_effective_permission(current_user, dashboard, db)
            if perm is not None:
                shared.append(DashboardListResponse.from_orm(
                    dashboard,
                    permission=perm,
                    is_shared=True,
                    is_pinned=dashboard.id in pinned_ids
                ))

        return shared

    except Exception as e:
        log_error("Error fetching shared dashboards", e)
        raise HTTPException(status_code=500, detail="Could not retrieve shared dashboards.")


@router.get("/dashboards/default", response_model=DashboardResponse)
async def get_default_dashboard(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    try:
        result = await db.execute(
            select(Dashboard).where(
                Dashboard.user_id == current_user.id,
                Dashboard.is_default == 1
            ).order_by(Dashboard.created_at.desc())
        )
        dashboard = result.scalars().first()
        
        if not dashboard:
            # Create a new default dashboard if none exists
            dashboard = Dashboard(
                user_id=current_user.id,
                name="Default Dashboard",
                description="Auto-generated default dashboard",
                is_default=1
            )
            db.add(dashboard)
            await db.commit()
            await db.refresh(dashboard)
        
        result = await db.execute(
            select(Dashboard).options(
                selectinload(Dashboard.widgets).selectinload(DashboardWidget.chart),
                selectinload(Dashboard.widgets).selectinload(DashboardWidget.alerts)
            ).where(Dashboard.id == dashboard.id)
        )
        dashboard = result.scalar_one()
        
        return convert_dashboard_to_response(dashboard)
    except Exception as e:
        # Return a minimal default dashboard if there's an error
        return DashboardResponse(
            id=0,
            user_id=current_user.id,
            name="Default Dashboard",
            description="Default dashboard for the user",
            is_default=True,
            layout_config={},
            created_at=datetime.now(),
            updated_at=datetime.now(),
            widgets=[]
        )


@router.post("/dashboards/{dashboard_id}/pin", response_model=PinDashboardResponse)
async def toggle_pin_dashboard(
    dashboard_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    '''Toggle pin status for a dashboard (per-user). Returns the new pin state.'''
    # Verify the dashboard exists and the user has access
    stmt = select(Dashboard).where(Dashboard.id == dashboard_id)
    result = await db.execute(stmt)
    dashboard = result.scalar_one_or_none()

    if not dashboard:
        raise HTTPException(status_code=404, detail="Dashboard not found")

    permission = await calculate_effective_permission(current_user, dashboard, db)
    if permission is None:
        raise HTTPException(status_code=403, detail="Access denied")

    # Toggle: remove if already pinned, add if not
    pin_stmt = select(PinnedDashboard).where(
        PinnedDashboard.user_id == current_user.id,
        PinnedDashboard.dashboard_id == dashboard_id
    )
    pin_result = await db.execute(pin_stmt)
    existing_pin = pin_result.scalar_one_or_none()

    if existing_pin:
        await db.delete(existing_pin)
        await db.commit()
        return PinDashboardResponse(dashboard_id=dashboard_id, is_pinned=False)
    else:
        new_pin = PinnedDashboard(user_id=current_user.id, dashboard_id=dashboard_id)
        db.add(new_pin)
        await db.commit()
        return PinDashboardResponse(dashboard_id=dashboard_id, is_pinned=True)


@router.get("/dashboards/{dashboard_id}", response_model=DashboardResponse)
async def get_dashboard_by_id(
    dashboard_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    '''Get a specific dashboard by ID (RBAC: requires at least READ permission)'''
    stmt = select(Dashboard).options(
        selectinload(Dashboard.widgets).selectinload(DashboardWidget.chart),
                selectinload(Dashboard.widgets).selectinload(DashboardWidget.alerts)
    ).where(Dashboard.id == dashboard_id)
    
    result = await db.execute(stmt)
    dashboard = result.scalar_one_or_none()
    
    if not dashboard:
        raise HTTPException(status_code=404, detail="Dashboard not found")
    
    # RBAC: Calculate permission
    permission = await calculate_effective_permission(current_user, dashboard, db)
    if permission is None:
        raise HTTPException(status_code=403, detail="Access denied")
    
    response = convert_dashboard_to_response(dashboard)
    response.current_user_permission = permission
    return response


@router.put("/dashboards/{dashboard_id}", response_model=DashboardResponse)
async def update_dashboard(
    dashboard_id: int,
    dashboard_update: DashboardUpdate,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    '''Update dashboard information (RBAC: requires EDIT permission)'''
    stmt = select(Dashboard).where(Dashboard.id == dashboard_id)
    result = await db.execute(stmt)
    dashboard = result.scalar_one_or_none()
    
    if not dashboard:
        raise HTTPException(status_code=404, detail="Dashboard not found")
    
    # RBAC: Require EDIT or DELETE permission
    permission = await calculate_effective_permission(current_user, dashboard, db)
    if permission not in ['edit', 'delete']:
        raise HTTPException(status_code=403, detail="Insufficient permissions to edit this dashboard")
    
    # ✅ AUDIT: Capture BEFORE state
    before_state = {
        "name": dashboard.name,
        "description": dashboard.description,
        "is_default": dashboard.is_default,
        "layout_config": json.loads(dashboard.layout_config) if dashboard.layout_config else {}
    }

    await create_dashboard_version_snapshot(
        db,
        dashboard,
        "Updated dashboard settings"
    )

    before = {"name": dashboard.name, "description": dashboard.description}

    if dashboard_update.name is not None:
        dashboard.name = dashboard_update.name
    if dashboard_update.description is not None:
        dashboard.description = dashboard_update.description
    if dashboard_update.layout_config is not None:
        dashboard.layout_config = json.dumps(dashboard_update.layout_config)

    if dashboard_update.is_default is not None:
        if dashboard_update.is_default:
            unset_stmt = select(Dashboard).where(
                Dashboard.user_id == current_user.id,
                Dashboard.is_default == 1
            )
            unset_result = await db.execute(unset_stmt)
            existing_defaults = unset_result.scalars().all()

            for d in existing_defaults:
                d.is_default = 0
            await db.flush()

        dashboard.is_default = 1 if dashboard_update.is_default else 0

    dashboard.updated_at = datetime.now(timezone.utc)

    after = {"name": dashboard.name, "description": dashboard.description}
    await create_dashboard_log(
        db, dashboard, current_user,
        action="dashboard_updated",
        action_label=f"{current_user.username} updated dashboard \"{dashboard.name}\"",
        before_state=before,
        after_state=after,
    )

    await db.commit()
    await db.refresh(dashboard)
    
    # ✅ AUDIT: Capture AFTER state and log the change
    after_state = {
        "name": dashboard.name,
        "description": dashboard.description,
        "is_default": dashboard.is_default,
        "layout_config": json.loads(dashboard.layout_config) if dashboard.layout_config else {}
    }
    logger.info("Scheduling audit log: UPDATE dashboard#%s by user#%s", dashboard.id, current_user.id)
    background_tasks.add_task(
        log_dashboard_updated,
        current_user.id, dashboard.id, before_state, after_state
    )
    
    updated_stmt = select(Dashboard).options(
        selectinload(Dashboard.widgets).selectinload(DashboardWidget.chart),
                selectinload(Dashboard.widgets).selectinload(DashboardWidget.alerts)
    ).where(Dashboard.id == dashboard.id)
    
    updated_result = await db.execute(updated_stmt)
    updated_dashboard = updated_result.scalar_one()
    
    return convert_dashboard_to_response(updated_dashboard)


@router.delete("/dashboards/{dashboard_id}")
async def delete_dashboard(
    dashboard_id: int,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    '''Delete a dashboard (RBAC: requires DELETE permission - owner/admin only)'''
    stmt = select(Dashboard).where(Dashboard.id == dashboard_id)
    result = await db.execute(stmt)
    dashboard = result.scalar_one_or_none()
    
    if not dashboard:
        raise HTTPException(status_code=404, detail="Dashboard not found")
    
    # RBAC: Require DELETE permission (owner or admin only)
    permission = await calculate_effective_permission(current_user, dashboard, db)
    if permission != 'delete':
        raise HTTPException(status_code=403, detail="Only owners and admins can delete dashboards")

    widget_count_result = await db.execute(
        select(func.count()).select_from(DashboardWidget).where(DashboardWidget.dashboard_id == dashboard_id)
    )
    widget_count = widget_count_result.scalar() or 0

    # ✅ AUDIT: Capture BEFORE state (what's being deleted)
    before_state = {
        "name": dashboard.name,
        "description": dashboard.description,
        "is_default": dashboard.is_default,
        "layout_config": json.loads(dashboard.layout_config) if dashboard.layout_config else {},
        "widget_count": widget_count,
    }

    try:

        await db.execute(
            delete(DashboardChatMessage).where(DashboardChatMessage.dashboard_id == dashboard_id)
        )
        await db.execute(
            delete(DashboardChatSession).where(DashboardChatSession.dashboard_id == dashboard_id)
        )
        await db.execute(
            delete(DashboardVersion).where(DashboardVersion.dashboard_id == dashboard_id)
        )
        await db.execute(
            delete(DashboardWidget).where(DashboardWidget.dashboard_id == dashboard_id)
        )

        log_entry = DashboardLog(
            dashboard_id=None,
            dashboard_name=dashboard.name,
            user_id=current_user.id,
            user_name=current_user.username,
            action="dashboard_deleted",
            action_label=f"{current_user.username} deleted dashboard \"{dashboard.name}\"",
            before_state=json.dumps({"name": dashboard.name, "description": dashboard.description, "widget_count": widget_count}),
            after_state=None,
        )
        db.add(log_entry)

        await db.delete(dashboard)
        await db.commit()

        return {"message": "Dashboard deleted successfully"}

    except Exception as e:
        await db.rollback()
        log_error(f"Error deleting dashboard {dashboard_id}", e)
        raise HTTPException(status_code=500, detail=f"Failed to delete dashboard: {str(e)}")


# =============================================================================
# Dashboard Widget Endpoints (Chunk 2)
# =============================================================================

@router.post("/dashboards/save", response_model=DashboardResponse)
async def save_dashboard(
    request: DashboardSaveRequest,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Save dashboard configuration and synchronize dashboard widgets."""
    try:
        dashboard = None
        dashboard_action = "CREATE"

        if request.dashboard_id:
            dashboard = await get_dashboard_with_save_permission(
                db=db,
                dashboard_id=request.dashboard_id,
                current_user=current_user
            )

            await create_dashboard_version_snapshot(
                db,
                dashboard,
                "User saved dashboard configuration"
            )

        if dashboard:
            dashboard_action = "UPDATE"
            dashboard_before = {
                "name": dashboard.name,
                "description": dashboard.description,
            }
            dashboard.name = request.name
            dashboard.description = request.description
            dashboard.layout_config = json.dumps(request.layout_config) if request.layout_config else None
            dashboard.updated_at = datetime.now(timezone.utc)
        else:
            dashboard = Dashboard(
                user_id=current_user.id,
                name=request.name,
                description=request.description,
                is_default=1 if request.is_default else 0,
                layout_config=json.dumps(request.layout_config) if request.layout_config else None
            )
            db.add(dashboard)

        await db.commit()
        await db.refresh(dashboard)

        if dashboard_action == "CREATE":
            background_tasks.add_task(
                log_dashboard_created,
                current_user.id, dashboard.id,
                {"name": dashboard.name, "description": dashboard.description},
            )
        else:
            background_tasks.add_task(
                log_dashboard_updated,
                current_user.id, dashboard.id,
                dashboard_before,
                {"name": dashboard.name, "description": dashboard.description},
            )

        # Synchronize Widgets
        result = await db.execute(
            select(DashboardWidget).where(DashboardWidget.dashboard_id == dashboard.id)
        )
        current_widgets_db = result.scalars().all()
        existing_widgets_map = {w.id: w for w in current_widgets_db}
        existing_widgets_by_chart_id = {
            w.chart_id: w for w in current_widgets_db if w.chart_id is not None
        }

        processed_widget_ids = set()
        added_widgets = []
        removed_widgets = []

        for widget_data in request.widgets:
            existing_widget = None
            matched_by_chart_id = False

            if widget_data.id and widget_data.id in existing_widgets_map:
                existing_widget = existing_widgets_map[widget_data.id]
            elif widget_data.chart_id is not None and widget_data.chart_id in existing_widgets_by_chart_id:
                existing_widget = existing_widgets_by_chart_id[widget_data.chart_id]
                matched_by_chart_id = True

            if existing_widget:
                processed_widget_ids.add(existing_widget.id)
                widget_before = {
                    "title": existing_widget.title,
                    "chart_id": existing_widget.chart_id,
                    "position_x": existing_widget.position_x,
                    "position_y": existing_widget.position_y,
                    "width": existing_widget.width,
                    "height": existing_widget.height,
                }
                old_chart_id = existing_widget.chart_id
                apply_widget_payload(
                    existing_widget,
                    widget_data,
                    include_position=(not matched_by_chart_id or widget_data.position_x != 0 or widget_data.position_y != 0)
                )
                widget_after = {
                    "title": existing_widget.title,
                    "chart_id": existing_widget.chart_id,
                    "position_x": existing_widget.position_x,
                    "position_y": existing_widget.position_y,
                    "width": existing_widget.width,
                    "height": existing_widget.height,
                }
                background_tasks.add_task(
                    log_widget_updated,
                    current_user.id, existing_widget.id,
                    widget_before, widget_after,
                )

                if old_chart_id != existing_widget.chart_id:
                    if old_chart_id in existing_widgets_by_chart_id:
                        del existing_widgets_by_chart_id[old_chart_id]
                    if existing_widget.chart_id is not None:
                        existing_widgets_by_chart_id[existing_widget.chart_id] = existing_widget

                existing_widgets_map[existing_widget.id] = existing_widget
                continue

            final_pos_x = widget_data.position_x
            final_pos_y = widget_data.position_y
            final_width = widget_data.width
            final_height = widget_data.height
            if widget_data.position_x == 0 and widget_data.position_y == 0:
                placement = await suggest_widget_placement(
                    existing_widgets=list(existing_widgets_map.values()),
                    chart_type=widget_data.widget_type,
                    title=widget_data.title,
                    data_point_count=_estimate_widget_data_points(widget_data.widget_config),
                )
                logger.info(
                    "[PLACEMENT] save_dashboard auto-placement: dashboard_id=%s title=%r type=%s x=%s y=%s w=%s h=%s existing_widgets=%s",
                    dashboard.id,
                    widget_data.title,
                    widget_data.widget_type,
                    placement["x"],
                    placement["y"],
                    placement["w"],
                    placement["h"],
                    len(existing_widgets_map),
                )
                final_pos_x = placement["x"]
                final_pos_y = placement["y"]
                final_width = placement["w"]
                final_height = placement["h"]

            new_widget = DashboardWidget(
                dashboard_id=dashboard.id,
                chart_id=widget_data.chart_id,
                widget_type=widget_data.widget_type,
                title=widget_data.title,
                position_x=final_pos_x,
                position_y=final_pos_y,
                width=final_width,
                height=final_height,
                widget_config=json.dumps(widget_data.widget_config) if widget_data.widget_config else None
            )
            db.add(new_widget)
            await db.flush()
            added_widgets.append({"title": new_widget.title, "widget_type": new_widget.widget_type})

            background_tasks.add_task(
                log_widget_created,
                current_user.id, new_widget.id,
                {
                    "title": new_widget.title,
                    "chart_id": new_widget.chart_id,
                    "position_x": new_widget.position_x,
                    "position_y": new_widget.position_y,
                    "width": new_widget.width,
                    "height": new_widget.height,
                },
            )

            existing_widgets_map[new_widget.id] = new_widget
            if new_widget.chart_id is not None:
                existing_widgets_by_chart_id[new_widget.chart_id] = new_widget

        # Remove widgets not present in the save request
        for p_widget in current_widgets_db:
            if p_widget.id not in processed_widget_ids:
                removed_widgets.append({"title": p_widget.title, "widget_type": p_widget.widget_type})
                await db.delete(p_widget)

        for w in added_widgets:
            await create_dashboard_log(
                db, dashboard, current_user,
                action="widget_added",
                action_label=f"{current_user.username} added widget \"{w['title']}\" to \"{dashboard.name}\"",
                after_state=w,
            )
        for w in removed_widgets:
            await create_dashboard_log(
                db, dashboard, current_user,
                action="widget_removed",
                action_label=f"{current_user.username} removed widget \"{w['title']}\" from \"{dashboard.name}\"",
                before_state=w,
            )

        await db.commit()

        result = await db.execute(
            select(Dashboard).options(
                selectinload(Dashboard.widgets).selectinload(DashboardWidget.chart),
                selectinload(Dashboard.widgets).selectinload(DashboardWidget.alerts)
            ).where(Dashboard.id == dashboard.id)
        )
        updated_dashboard = result.scalar_one()

        return convert_dashboard_to_response(updated_dashboard)

    except HTTPException:
        raise
    except Exception as e:
        await db.rollback()
        raise HTTPException(status_code=500, detail=f"Error saving dashboard: {str(e)}")


@router.post("/dashboards/save-to-dashboard", response_model=DashboardResponse)
async def save_to_dashboard(
    request: DashboardSaveRequest,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Explicitly add or update dashboard widgets (Save to Dashboard action)."""
    try:
        logger.info(
            "[PLACEMENT] save_to_dashboard request received: user_id=%s dashboard_id=%s widgets=%s canvas_widgets=%s",
            current_user.id,
            request.dashboard_id,
            len(request.widgets or []),
            len((getattr(request, "canvas_layout", None) or {}).get("widgets", []))
            if isinstance(getattr(request, "canvas_layout", None), dict)
            else 0,
        )
        dashboard = None
        dashboard_action = "CREATE"

        if request.dashboard_id:
            dashboard = await get_dashboard_with_save_permission(
                db=db,
                dashboard_id=request.dashboard_id,
                current_user=current_user
            )

            await create_dashboard_version_snapshot(
                db,
                dashboard,
                "User saved chart to dashboard"
            )

        if dashboard:
            dashboard_action = "UPDATE"
            dashboard_before = {
                "name": dashboard.name,
                "description": dashboard.description,
            }
            dashboard.name = request.name
            dashboard.description = request.description
            dashboard.layout_config = json.dumps(request.layout_config) if request.layout_config else None
            dashboard.updated_at = datetime.now(timezone.utc)
        else:
            dashboard = Dashboard(
                user_id=current_user.id,
                name=request.name,
                description=request.description,
                is_default=1 if request.is_default else 0,
                layout_config=json.dumps(request.layout_config) if request.layout_config else None
            )
            db.add(dashboard)

        await db.commit()
        await db.refresh(dashboard)

        if dashboard_action == "CREATE":
            background_tasks.add_task(
                log_dashboard_created,
                current_user.id, dashboard.id,
                {"name": dashboard.name, "description": dashboard.description},
            )
        else:
            background_tasks.add_task(
                log_dashboard_updated,
                current_user.id, dashboard.id,
                dashboard_before,
                {"name": dashboard.name, "description": dashboard.description},
            )

        result = await db.execute(
            select(DashboardWidget).where(DashboardWidget.dashboard_id == dashboard.id)
        )
        current_widgets_db = result.scalars().all()
        existing_widgets_map = {w.id: w for w in current_widgets_db}
        existing_widgets_by_chart_id = {
            w.chart_id: w for w in current_widgets_db if w.chart_id is not None
        }

        added_widgets_std = []

        for widget_data in request.widgets:
            existing_widget = None
            matched_by_chart_id = False

            if widget_data.id and widget_data.id in existing_widgets_map:
                existing_widget = existing_widgets_map[widget_data.id]
            elif widget_data.chart_id is not None and widget_data.chart_id in existing_widgets_by_chart_id:
                existing_widget = existing_widgets_by_chart_id[widget_data.chart_id]
                matched_by_chart_id = True

            if existing_widget:
                widget_before = {
                    "title": existing_widget.title,
                    "chart_id": existing_widget.chart_id,
                    "position_x": existing_widget.position_x,
                    "position_y": existing_widget.position_y,
                    "width": existing_widget.width,
                    "height": existing_widget.height,
                }
                old_chart_id = existing_widget.chart_id
                apply_widget_payload(
                    existing_widget,
                    widget_data,
                    include_position=(not matched_by_chart_id or widget_data.position_x != 0 or widget_data.position_y != 0)
                )
                widget_after = {
                    "title": existing_widget.title,
                    "chart_id": existing_widget.chart_id,
                    "position_x": existing_widget.position_x,
                    "position_y": existing_widget.position_y,
                    "width": existing_widget.width,
                    "height": existing_widget.height,
                }
                background_tasks.add_task(
                    log_widget_updated,
                    current_user.id, existing_widget.id,
                    widget_before, widget_after,
                )

                if old_chart_id != existing_widget.chart_id:
                    if old_chart_id in existing_widgets_by_chart_id:
                        del existing_widgets_by_chart_id[old_chart_id]
                    if existing_widget.chart_id is not None:
                        existing_widgets_by_chart_id[existing_widget.chart_id] = existing_widget

                existing_widgets_map[existing_widget.id] = existing_widget
                continue

            final_pos_x = widget_data.position_x
            final_pos_y = widget_data.position_y
            final_width = widget_data.width
            final_height = widget_data.height
            if widget_data.position_x == 0 and widget_data.position_y == 0:
                placement = await suggest_widget_placement(
                    existing_widgets=list(existing_widgets_map.values()),
                    chart_type=widget_data.widget_type,
                    title=widget_data.title,
                    data_point_count=_estimate_widget_data_points(widget_data.widget_config),
                )
                logger.info(
                    "[PLACEMENT] save_to_dashboard auto-placement: dashboard_id=%s title=%r type=%s x=%s y=%s w=%s h=%s existing_widgets=%s",
                    dashboard.id,
                    widget_data.title,
                    widget_data.widget_type,
                    placement["x"],
                    placement["y"],
                    placement["w"],
                    placement["h"],
                    len(existing_widgets_map),
                )
                final_pos_x = placement["x"]
                final_pos_y = placement["y"]
                final_width = placement["w"]
                final_height = placement["h"]

            new_widget = DashboardWidget(
                dashboard_id=dashboard.id,
                chart_id=widget_data.chart_id,
                widget_type=widget_data.widget_type,
                title=widget_data.title,
                position_x=final_pos_x,
                position_y=final_pos_y,
                width=final_width,
                height=final_height,
                widget_config=json.dumps(widget_data.widget_config) if widget_data.widget_config else None
            )
            db.add(new_widget)
            await db.flush()
            added_widgets_std.append({"title": new_widget.title, "widget_type": new_widget.widget_type})

            background_tasks.add_task(
                log_widget_created,
                current_user.id, new_widget.id,
                {
                    "title": new_widget.title,
                    "chart_id": new_widget.chart_id,
                    "position_x": new_widget.position_x,
                    "position_y": new_widget.position_y,
                    "width": new_widget.width,
                    "height": new_widget.height,
                },
            )

            existing_widgets_map[new_widget.id] = new_widget
            if new_widget.chart_id is not None:
                existing_widgets_by_chart_id[new_widget.chart_id] = new_widget

        for w in added_widgets_std:
            await create_dashboard_log(
                db, dashboard, current_user,
                action="widget_added",
                action_label=f"{current_user.username} added widget \"{w['title']}\" to \"{dashboard.name}\"",
                after_state=w,
            )

        await db.commit()

        result = await db.execute(
            select(Dashboard).options(
                selectinload(Dashboard.widgets).selectinload(DashboardWidget.chart),
                selectinload(Dashboard.widgets).selectinload(DashboardWidget.alerts)
            ).where(Dashboard.id == dashboard.id)
        )
        updated_dashboard = result.scalar_one()

        return convert_dashboard_to_response(updated_dashboard)

    except HTTPException:
        raise
    except Exception as e:
        await db.rollback()
        raise HTTPException(status_code=500, detail=f"Error saving dashboard: {str(e)}")


@router.delete("/dashboards/{dashboard_id}/widgets/{widget_id}", status_code=204)
async def delete_dashboard_widget(
    dashboard_id: int,
    widget_id: int,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    try:
        # Query the widget and verify it belongs to the dashboard
        result = await db.execute(
            select(DashboardWidget).where(
                DashboardWidget.id == widget_id,
                DashboardWidget.dashboard_id == dashboard_id
            )
        )
        widget = result.scalar_one_or_none()
        
        if not widget:
            raise HTTPException(status_code=404, detail="Widget not found")
        
        # Query the dashboard to verify ownership via RBAC
        result = await db.execute(
            select(Dashboard).where(Dashboard.id == dashboard_id)
        )
        dashboard = result.scalar_one_or_none()
        
        if not dashboard:
            raise HTTPException(status_code=404, detail="Dashboard not found")
            
        permission = await calculate_effective_permission(current_user, dashboard, db)
        if permission != 'delete':
            raise HTTPException(status_code=403, detail="Not authorized to delete this widget. Require 'delete' permission.")

        # ✅ AUDIT: Capture BEFORE state (what's being deleted)
        before_state = {
            "title": widget.title,
            "position_x": widget.position_x,
            "position_y": widget.position_y,
            "width": widget.width,
            "height": widget.height,
            "chart_id": widget.chart_id,
            "widget_type": widget.widget_type
        }

        await create_dashboard_version_snapshot(
            db,
            dashboard,
            "Deleted widget"
        )

        await create_dashboard_log(
            db, dashboard, current_user,
            action="widget_removed",
            action_label=f"{current_user.username} removed widget \"{widget.title}\" from \"{dashboard.name}\"",
            before_state={"title": widget.title, "widget_type": widget.widget_type},
        )

        # Delete the widget
        await db.delete(widget)
        await db.commit()
        
        # ✅ AUDIT: Log widget deletion asynchronously
        logger.info("Scheduling audit log: DELETE widget#%s by user#%s", widget_id, current_user.id)
        background_tasks.add_task(
            log_widget_deleted,
            current_user.id, widget_id, before_state
        )
        
        return Response(status_code=204)
        
    except HTTPException:
        raise
    except Exception as e:
        await db.rollback()
        log_error("Error deleting dashboard widget", e)
        raise HTTPException(status_code=500, detail=f"Failed to delete widget: {str(e)}")


@router.put("/dashboards/{dashboard_id}/widgets/{widget_id}/title")
async def update_widget_title(
    dashboard_id: int,
    widget_id: int,
    title_update: WidgetTitleUpdateRequest,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    try:
        # 1. Query the widget
        result = await db.execute(
            select(DashboardWidget).where(DashboardWidget.id == widget_id)
        )
        widget = result.scalar_one_or_none()

        if not widget:
            raise HTTPException(status_code=404, detail="Widget not found")

        # 2. Verify consistency
        if widget.dashboard_id != dashboard_id:
            raise HTTPException(status_code=400, detail="Widget does not belong to the specified dashboard")

        # 3. Query the dashboard to verify ownership via RBAC
        result = await db.execute(
            select(Dashboard).where(Dashboard.id == dashboard_id)
        )
        dashboard = result.scalar_one_or_none()

        if not dashboard:
            raise HTTPException(status_code=404, detail="Dashboard not found")

        permission = await calculate_effective_permission(current_user, dashboard, db)
        if permission not in ['edit', 'delete']:
            raise HTTPException(status_code=403, detail="Not authorized to update this widget")

        # ✅ AUDIT: Capture BEFORE state
        before_state = {"title": widget.title}

        await create_dashboard_version_snapshot(
            db,
            dashboard,
            "Updated widget title"
        )

        old_title = widget.title

        # 4. Update the widget title
        widget.title = title_update.title

        await create_dashboard_log(
            db, dashboard, current_user,
            action="widget_updated",
            action_label=f"{current_user.username} renamed widget \"{old_title}\" to \"{widget.title}\" in \"{dashboard.name}\"",
            before_state={"title": old_title},
            after_state={"title": widget.title},
        )

        await db.commit()
        await db.refresh(widget)

        # ✅ AUDIT: Capture AFTER state and log asynchronously
        after_state = {"title": widget.title}
        logger.info("Scheduling audit log: UPDATE widget#%s by user#%s", widget.id, current_user.id)
        background_tasks.add_task(
            log_widget_updated,
            current_user.id, widget.id, before_state, after_state
        )

        return {
            "message": "Widget title updated successfully",
            "widget_id": widget.id,
            "new_title": widget.title
        }

    except HTTPException:
        raise
    except Exception as e:
        await db.rollback()
        log_error("Error updating widget title", e)
        raise HTTPException(status_code=500, detail=f"Failed to update widget title: {str(e)}")


@router.put("/dashboards/{dashboard_id}/widgets/{widget_id}")
async def update_widget_axes(
    dashboard_id: int,
    widget_id: int,
    axis_update: WidgetAxisUpdateRequest,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Update the X-axis and/or Y-axis for a specific widget.
    This stores the configuration in the widget's widget_config, overriding defaults.
    """
    try:
        # 1. Query the widget
        result = await db.execute(
            select(DashboardWidget)
            .options(selectinload(DashboardWidget.chart), selectinload(DashboardWidget.alerts))
            .where(DashboardWidget.id == widget_id)
        )
        widget = result.scalar_one_or_none()

        if not widget:
            raise HTTPException(status_code=404, detail="Widget not found")

        # 2. Verify consistency
        if widget.dashboard_id != dashboard_id:
            raise HTTPException(status_code=400, detail="Widget does not belong to the specified dashboard")

        # 3. Query the dashboard to verify ownership via RBAC
        result = await db.execute(
            select(Dashboard).where(Dashboard.id == dashboard_id)
        )
        dashboard = result.scalar_one_or_none()

        if not dashboard:
            raise HTTPException(status_code=404, detail="Dashboard not found")

        permission = await calculate_effective_permission(current_user, dashboard, db)
        if permission not in ['edit', 'delete']:
            raise HTTPException(status_code=403, detail="Not authorized to update this widget")

        await create_dashboard_version_snapshot(
            db,
            dashboard,
            "Updated widget axes"
        )

        # 4. Parse/Init Widget Config
        try:
            current_config = json.loads(widget.widget_config) if widget.widget_config else {}
        except (json.JSONDecodeError, TypeError):
            current_config = {}

        axes_before = {
            "x_axis_label": current_config.get("x_axis_label"),
            "y_axis_label": current_config.get("y_axis_label"),
        }

        # 5. Update Config - Store labels (use new fields, fallback to legacy)
        x_label = axis_update.x_axis_label or axis_update.x_axis
        y_label = axis_update.y_axis_label or axis_update.y_axis

        if x_label:
            current_config['x_axis_label'] = x_label
        if y_label:
            current_config['y_axis_label'] = y_label

        widget.widget_config = json.dumps(current_config)

        await db.commit()
        await db.refresh(widget)

        axes_after = {
            "x_axis_label": current_config.get("x_axis_label"),
            "y_axis_label": current_config.get("y_axis_label"),
        }
        await create_dashboard_log(
            db, dashboard, current_user,
            action="widget_config_updated",
            action_label=f"{current_user.username} updated axes for widget \"{widget.title}\" in \"{dashboard.name}\"",
            before_state=axes_before,
            after_state=axes_after,
        )
        await db.commit()

        return DashboardWidgetResponse.from_orm(widget)

    except HTTPException:
        raise
    except Exception as e:
        await db.rollback()
        log_error("Error updating widget axes", e)
        raise HTTPException(status_code=500, detail=f"Failed to update widget axes: {str(e)}")


# =============================================================================
# Dashboard Refresh & PDF Export Endpoints (Chunk 3)
# =============================================================================

# ---------------------------------------------------------------------------
# Per-dashboard and per-widget refresh-interval endpoints
# ---------------------------------------------------------------------------

@router.get("/dashboards/{dashboard_id}/refresh-settings", response_model=DashboardRefreshSettingsResponse)
async def get_dashboard_refresh_settings(
    dashboard_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Return the auto-refresh configuration for a dashboard and all its widgets."""
    result = await db.execute(
        select(Dashboard)
        .options(selectinload(Dashboard.widgets))
        .where(Dashboard.id == dashboard_id)
    )
    dashboard = result.scalar_one_or_none()
    if not dashboard:
        raise HTTPException(404, "Dashboard not found")

    permission = await calculate_effective_permission(current_user, dashboard, db)
    if permission is None:
        raise HTTPException(403, "Access denied")

    widget_settings = []
    for w in dashboard.widgets:
        effective = w.refresh_interval_minutes if w.refresh_interval_minutes is not None \
                    else dashboard.refresh_interval_minutes
        widget_settings.append(WidgetRefreshSettingResponse(
            widget_id=w.id,
            title=w.title,
            chart_id=w.chart_id,
            refresh_interval_minutes=w.refresh_interval_minutes,
            effective_interval_minutes=effective,
            next_refresh_at=w.next_refresh_at,
        ))

    return DashboardRefreshSettingsResponse(
        dashboard_id=dashboard.id,
        dashboard_refresh_interval_minutes=dashboard.refresh_interval_minutes,
        dashboard_next_refresh_at=dashboard.next_refresh_at,
        widgets=widget_settings,
    )


@router.patch("/dashboards/{dashboard_id}/refresh-interval")
async def set_dashboard_refresh_interval(
    dashboard_id: int,
    body: DashboardRefreshIntervalRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Set or clear the auto-refresh interval for a dashboard.

    - Minimum interval: 15 minutes (system protection).
    - Pass `refresh_interval_minutes: null` to disable scheduled refresh.
    - Setting an interval schedules the first refresh `interval` minutes from now.
    - Only the dashboard owner can change this setting.

    Alert integration: each background refresh triggers alert evaluation automatically
    via `publish_widget_data_update()`, so alerts keep working with no extra config.
    """
    result = await db.execute(select(Dashboard).where(Dashboard.id == dashboard_id))
    dashboard = result.scalar_one_or_none()
    if not dashboard:
        raise HTTPException(404, "Dashboard not found")
    if dashboard.user_id != current_user.id:
        raise HTTPException(403, "Only the dashboard owner can change refresh settings")

    interval = body.refresh_interval_minutes
    before_interval = dashboard.refresh_interval_minutes

    dashboard.refresh_interval_minutes = interval
    dashboard.next_refresh_at = (
        datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(minutes=interval)
        if interval is not None else None
    )

    label = (
        f"{current_user.username} set refresh interval to {interval} min on \"{dashboard.name}\""
        if interval else
        f"{current_user.username} disabled auto-refresh on \"{dashboard.name}\""
    )
    await create_dashboard_log(
        db, dashboard, current_user,
        action="dashboard_refresh_interval_set",
        action_label=label,
        before_state={"refresh_interval_minutes": before_interval},
        after_state={"refresh_interval_minutes": interval},
    )

    await db.commit()

    return {
        "dashboard_id": dashboard_id,
        "refresh_interval_minutes": interval,
        "next_refresh_at": dashboard.next_refresh_at,
        "message": (
            f"Dashboard will refresh every {interval} minutes."
            if interval else "Scheduled refresh disabled for this dashboard."
        ),
    }


@router.patch("/dashboards/{dashboard_id}/widgets/{widget_id}/refresh-interval")
async def set_widget_refresh_interval(
    dashboard_id: int,
    widget_id: int,
    body: WidgetRefreshIntervalRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Set or clear a widget-level auto-refresh override.

    - Minimum interval: 15 minutes.
    - Pass `refresh_interval_minutes: null` to remove the override; the widget
      then inherits the dashboard-level interval (if one is set).
    - Only the dashboard owner can change this setting.
    - Widgets without a `chart_id` (text/image widgets) accept the setting but
      nothing is refreshed since there is no SQL to re-execute.

    Alert note: if this widget's chart has active alerts (`is_high_priority=1`),
    the fast lane already refreshes it every 60 seconds — setting a widget interval
    is redundant but harmless in that case.
    """
    result = await db.execute(
        select(Dashboard).where(Dashboard.id == dashboard_id)
    )
    dashboard = result.scalar_one_or_none()
    if not dashboard:
        raise HTTPException(404, "Dashboard not found")
    if dashboard.user_id != current_user.id:
        raise HTTPException(403, "Only the dashboard owner can change refresh settings")

    widget_result = await db.execute(
        select(DashboardWidget).where(
            DashboardWidget.id == widget_id,
            DashboardWidget.dashboard_id == dashboard_id,
        )
    )
    widget = widget_result.scalar_one_or_none()
    if not widget:
        raise HTTPException(404, "Widget not found on this dashboard")

    interval = body.refresh_interval_minutes
    before_interval = widget.refresh_interval_minutes

    widget.refresh_interval_minutes = interval
    widget.next_refresh_at = (
        datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(minutes=interval)
        if interval is not None else None
    )

    label = (
        f"{current_user.username} set widget \"{widget.title}\" refresh to {interval} min in \"{dashboard.name}\""
        if interval else
        f"{current_user.username} removed refresh override on widget \"{widget.title}\" in \"{dashboard.name}\""
    )
    await create_dashboard_log(
        db, dashboard, current_user,
        action="widget_refresh_interval_set",
        action_label=label,
        before_state={"refresh_interval_minutes": before_interval},
        after_state={"refresh_interval_minutes": interval},
    )

    await db.commit()

    effective = interval if interval is not None else dashboard.refresh_interval_minutes
    return {
        "widget_id": widget_id,
        "refresh_interval_minutes": interval,
        "effective_interval_minutes": effective,
        "next_refresh_at": widget.next_refresh_at,
        "message": (
            f"Widget will refresh every {interval} minutes."
            if interval else "Widget override removed; inherits dashboard interval."
        ),
    }


@router.post("/dashboards/{dashboard_id}/refresh")
async def refresh_dashboard_endpoint(
    dashboard_id: int,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    '''Trigger a refresh of all charts in the dashboard'''
    # Verify ownership via RBAC
    result = await db.execute(
        select(Dashboard).where(Dashboard.id == dashboard_id)
    )
    dashboard = result.scalar_one_or_none()
    
    if not dashboard:
        raise HTTPException(404, "Dashboard not found")
        
    permission = await calculate_effective_permission(current_user, dashboard, db)
    if permission is None:
        raise HTTPException(status_code=403, detail="Access denied")

    from services.chart_refresh import assert_dashboard_manual_refresh_allowed

    await assert_dashboard_manual_refresh_allowed(db, dashboard_id)

    # Import here to avoid circular imports
    from services.chart_refresh import run_dashboard_refresh_task
    
    # Pass the ID to the wrapper
    background_tasks.add_task(run_dashboard_refresh_task, dashboard_id)
    return {"status": "queued", "message": "Dashboard refresh started"}


@router.get("/dashboards/{dashboard_id}/refresh/stream")
async def stream_dashboard_refresh(
    dashboard_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Stream real-time progress of dashboard refreshing."""
    # 1. Verify Ownership via RBAC
    result = await db.execute(
        select(Dashboard).where(Dashboard.id == dashboard_id)
    )
    dashboard = result.scalar_one_or_none()
    if not dashboard:
        raise HTTPException(404, "Dashboard not found")
        
    permission = await calculate_effective_permission(current_user, dashboard, db)
    if permission is None:
        raise HTTPException(status_code=403, detail="Access denied")

    from services.chart_refresh import (
        DataRefreshService,
        dashboard_has_blocked_maven_charts,
    )
    from core.maven_db_guard import format_maven_db_restricted_sse_event

    if await dashboard_has_blocked_maven_charts(db, dashboard_id):
        async def _restricted_stream():
            yield format_maven_db_restricted_sse_event()

        return StreamingResponse(
            _restricted_stream(),
            media_type="text/event-stream",
            headers={
                "X-Accel-Buffering": "no",
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
            },
        )

    # 2. Instantiate Service
    service = DataRefreshService(db)

    # 3. Return Streaming Response
    return StreamingResponse(
        service.refresh_dashboard_stream(dashboard_id),
        media_type="text/event-stream",
        headers={
            "X-Accel-Buffering": "no",
            "Cache-Control": "no-cache",
            "Connection": "keep-alive"
        }
    )


@router.get("/dashboards/{dashboard_id}/export/pdf")
async def export_dashboard_pdf(
    dashboard_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Export dashboard as PDF with all widgets and their charts/metrics."""
    # Import here to avoid circular imports
    from routers.insights import get_widget_insight_text
    
    try:
        # Get dashboard with widgets and charts
        stmt = select(Dashboard).options(
            selectinload(Dashboard.widgets).selectinload(DashboardWidget.chart),
                selectinload(Dashboard.widgets).selectinload(DashboardWidget.alerts)
        ).where(Dashboard.id == dashboard_id)
        
        result = await db.execute(stmt)
        dashboard = result.scalar_one_or_none()
        
        if not dashboard:
            raise HTTPException(status_code=404, detail="Dashboard not found")
        
        # RBAC: Require at least read permission
        permission = await calculate_effective_permission(current_user, dashboard, db)
        if permission is None:
            raise HTTPException(status_code=403, detail="Access denied")
        
        # Prepare widget data for PDF generation
        widgets_data = []
        for widget in dashboard.widgets:
            chart_data = None
            if widget.chart and widget.chart.chart_data:
                try:
                    chart_data = json.loads(widget.chart.chart_data)
                except (json.JSONDecodeError, TypeError):
                    chart_data = {}
            
            widget_config = None
            if widget.widget_config:
                try:
                    widget_config = json.loads(widget.widget_config)
                except (json.JSONDecodeError, TypeError):
                    widget_config = {}
            
            # Merge widget_config axis overrides into chart_data
            if chart_data and widget_config:
                if widget_config.get('x_axis'):
                    chart_data['x_axis'] = widget_config['x_axis']
                if widget_config.get('y_axis'):
                    chart_data['y_axis'] = widget_config['y_axis']

            # Determine the effective visualization type
            effective_type = widget.widget_type
            if effective_type == "chart":
                effective_type = (chart_data or {}).get("type") or getattr(widget.chart, "chart_type", None) or "table"
            
            widgets_data.append({
                'id': widget.id,
                'title': widget.title,
                'widget_type': effective_type,
                'chart_type': getattr(widget.chart, "chart_type", None),
                'position_x': widget.position_x,
                'position_y': widget.position_y,
                'width': widget.width,
                'height': widget.height,
                'chart_data': chart_data,
                'widget_config': widget_config
            })
        
        # Fetch AI insights for all widgets in parallel
        widget_insights = {}
        widgets_with_charts = [w for w in dashboard.widgets if w.chart_id]
        
        async def fetch_insight_safe(widget):
            """Fetch insight with error handling"""
            try:
                insight_text = await get_widget_insight_text(
                    dashboard_id=dashboard_id,
                    widget_id=widget.id,
                    user=current_user,
                    force_refresh=False
                )
                return (widget.id, insight_text)
            except Exception as e:
                print(f"Error fetching insight for widget {widget.id}: {e}")
                return (widget.id, None)
        
        if widgets_with_charts:
            results = await asyncio.gather(*[fetch_insight_safe(w) for w in widgets_with_charts])
            widget_insights = {wid: text for wid, text in results if text}

        dashboard_summary = await get_latest_dashboard_summary_markdown(
            db,
            dashboard_id=dashboard_id,
            user_id=current_user.id,
        )
        if not dashboard_summary:
            dashboard_summary = dashboard.description or ""
        
        # Generate PDF with insights
        pdf_buffer = generate_pdf_from_widgets(
            widgets_data, 
            dashboard.name, 
            widget_insights=widget_insights if widget_insights else None,
            appendix_sections=[("Dashboard Summary", dashboard_summary)] if dashboard_summary else None,
            include_all_table_rows=True,
            render_full_tables_in_appendix=True,
        )
        
        # Return PDF as response
        return StreamingResponse(
            pdf_buffer,
            media_type="application/pdf",
            headers={
                "Content-Disposition": f'attachment; filename="dashboard_{dashboard_id}_{datetime.now().strftime("%Y%m%d_%H%M%S")}.pdf"'
            }
        )
        
    except HTTPException:
        raise
    except Exception as e:
        log_error(f"Error generating PDF for dashboard {dashboard_id}", e)
        raise HTTPException(status_code=500, detail=f"Failed to generate PDF: {str(e)}")


@router.get("/chat-messages/{message_id}/export/pdf")
async def export_chat_message_pdf(
    message_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Export a single chat message as PDF."""
    try:
        # Load message with session and enforce ownership through session.user_id.
        stmt = (
            select(ChatMessage, ChatSession)
            .join(ChatSession, ChatSession.id == ChatMessage.session_id)
            .where(ChatMessage.id == message_id)
        )
        result = await db.execute(stmt)
        row = result.first()

        if not row:
            raise HTTPException(status_code=404, detail="Chat message not found")

        message, session = row
        if session.user_id != current_user.id:
            raise HTTPException(status_code=403, detail="Access denied")

        parsed_chart_data = None
        if message.chart_data:
            try:
                parsed_chart_data = json.loads(message.chart_data)
            except (json.JSONDecodeError, TypeError):
                parsed_chart_data = {}

        chart_title = (
            (parsed_chart_data or {}).get("title")
            or (message.prompt or "").strip()
            or f"Message #{message.id} Chart"
        )
        pdf_buffer = generate_pdf_from_chat_chart_and_summary(
            message_id=message.id,
            session_name=session.session_name or "",
            chart_data=parsed_chart_data if isinstance(parsed_chart_data, dict) else {},
            summary_markdown=message.content or "",
            chart_title=chart_title,
        )

        return StreamingResponse(
            pdf_buffer,
            media_type="application/pdf",
            headers={
                "Content-Disposition": (
                    f'attachment; filename="chat_message_{message_id}_'
                    f'{datetime.now().strftime("%Y%m%d_%H%M%S")}.pdf"'
                )
            },
        )
    except HTTPException:
        raise
    except Exception as e:
        log_error(f"Error generating PDF for chat message {message_id}", e)
        raise HTTPException(status_code=500, detail=f"Failed to generate PDF: {str(e)}")


@router.post(
    "/dashboards/share-pdf",
    response_model=ShareDashboardPDFResponse,
    tags=["Dashboard"],
    summary="Share dashboard as PDF via email"
)
async def share_dashboard_pdf(
    request: ShareDashboardPDFRequest,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Share a dashboard as PDF via email."""
    # Import here to avoid circular imports
    # process_dashboard_pdf_share is in main.py, import inside function to avoid circular dependency
    from services.pdf import process_dashboard_pdf_share
    
    # 1. Verify dashboard exists and user has access
    stmt = select(Dashboard).where(Dashboard.id == request.dashboard_id)
    result = await db.execute(stmt)
    dashboard = result.scalar_one_or_none()
    
    if not dashboard:
        raise HTTPException(status_code=404, detail="Dashboard not found")
    
    # RBAC: Require at least read permission
    permission = await calculate_effective_permission(current_user, dashboard, db)
    if permission is None:
        raise HTTPException(status_code=403, detail="Access denied")
    
    # 2. Build complete recipient list
    all_emails = request.recipient_emails.copy()
    
    # Add sender's email if requested
    if request.include_sender:
        sender_email = current_user.email or current_user.notificationemail
        if sender_email:
            if sender_email.startswith('['):
                try:
                    parsed_emails = json.loads(sender_email)
                    if isinstance(parsed_emails, list) and len(parsed_emails) > 0:
                        sender_email = parsed_emails[0]
                except:
                    pass
            
            if sender_email and '@' in sender_email:
                all_emails.append(sender_email)
    
    # Remove duplicates (case-insensitive)
    all_emails = list(set([email.strip().lower() for email in all_emails if email and email.strip()]))
    
    if not all_emails:
        raise HTTPException(
            status_code=400,
            detail="No valid recipient email addresses provided"
        )
    
    # 3. Validate all email addresses
    print(f"🔍 Validating {len(all_emails)} email address(es)...")
    valid_emails, invalid_emails = await validate_and_filter_emails(
        all_emails,
        check_deliverability=True
    )
    
    if not valid_emails:
        raise HTTPException(
            status_code=400,
            detail={
                "message": "No valid email addresses found",
                "invalid_emails": invalid_emails
            }
        )
    
    # 4. Prepare sender information
    sender_name = current_user.name or current_user.username or f"User {current_user.id}"
    sender_email = current_user.email or current_user.notificationemail or "[email protected]"
    
    if sender_email.startswith('['):
        try:
            parsed = json.loads(sender_email)
            if isinstance(parsed, list) and len(parsed) > 0:
                sender_email = parsed[0]
        except:
            sender_email = "[email protected]"
    
    # 5. Generate unique task ID
    task_id = f"pdf-share-{dashboard.id}-{int(datetime.now().timestamp())}"
    
    # 6. Queue background task
    background_tasks.add_task(
        process_dashboard_pdf_share,
        dashboard_id=dashboard.id,
        recipient_emails=valid_emails,
        sender_user_id=current_user.id,
        sender_name=sender_name,
        sender_email=sender_email,
        custom_message=request.custom_message,
        custom_subject=request.custom_subject
    )
    
    print(f"✅ Task queued: {task_id} for {len(valid_emails)} recipient(s)")
    
    # 7. Return immediate response
    response_message = f"Dashboard PDF is being generated and will be sent to {len(valid_emails)} recipient(s)"
    if invalid_emails:
        response_message += f". Note: {len(invalid_emails)} invalid email(s) were skipped."
    
    return ShareDashboardPDFResponse(
        success=True,
        message=response_message,
        total_recipients=len(valid_emails),
        valid_emails=valid_emails,
        invalid_emails=invalid_emails if invalid_emails else None,
        task_id=task_id
    )


# =============================================================================
# Dashboard Permissions Endpoints (Chunk 4)
# =============================================================================

@router.put("/dashboards/{dashboard_id}/permissions", tags=["Dashboard"])
async def update_dashboard_permissions(
    dashboard_id: int,
    request: UpdateDashboardPermissionsRequest,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Update dashboard visibility by roles. Owner/Admin only."""
    stmt = select(Dashboard).where(Dashboard.id == dashboard_id)
    result = await db.execute(stmt)
    dashboard = result.scalar_one_or_none()

    if not dashboard:
        raise HTTPException(status_code=404, detail="Dashboard not found")

    # Only owner or admin can change permissions
    if dashboard.user_id != current_user.id and not current_user.is_admin():
        raise HTTPException(status_code=403, detail="Only owner or admin can modify permissions")

    from routers.rbac import PROTECTED_PLATFORM_ROLES

    # Reject protected platform roles from being used as visible_roles
    if request.visible_roles:
        for role in request.visible_roles:
            normalized = role.lower().strip()
            if normalized in PROTECTED_PLATFORM_ROLES:
                raise HTTPException(
                    status_code=403,
                    detail=f"The '{normalized}' role cannot be used as a dashboard permission.",
                )

    before_roles = dashboard.get_visible_roles()
    before_public = dashboard.is_public == 1

    # Store visible roles (role tags)
    dashboard.set_visible_roles(request.visible_roles)
    dashboard.is_public = 1 if request.is_public else 0
    dashboard.updated_at = datetime.now(timezone.utc)

    # Dynamically track novel roles to the Role table (company-scoped)
    if request.visible_roles:
        owner_company_result = await db.execute(
            select(User.company_id).where(User.id == dashboard.user_id)
        )
        owner_company_code = owner_company_result.scalar_one_or_none() or current_user.company_id
        from utils.role_scope import register_company_roles

        await register_company_roles(
            db,
            company_code=owner_company_code,
            role_names=request.visible_roles,
        )

    await create_dashboard_log(
        db, dashboard, current_user,
        action="permissions_updated",
        action_label=f"{current_user.username} updated permissions for \"{dashboard.name}\"",
        before_state={"visible_roles": before_roles, "is_public": before_public},
        after_state={"visible_roles": dashboard.get_visible_roles(), "is_public": dashboard.is_public == 1},
    )

    await db.commit()

    return {
        "message": "Permissions updated",
        "dashboard_id": dashboard_id,
        "visible_roles": dashboard.get_visible_roles(),
        "is_public": dashboard.is_public == 1
    }


# =============================================================================
# Dashboard Versioning Endpoints (Chunk 6)
# =============================================================================

@router.get("/dashboards/{dashboard_id}/versions", response_model=List[DashboardVersionResponse], tags=["Dashboard Versioning"])
async def get_dashboard_versions(
    dashboard_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Get the version history for a specific dashboard."""
    result = await db.execute(
        select(Dashboard).where(Dashboard.id == dashboard_id)
    )
    dashboard = result.scalar_one_or_none()
    if not dashboard:
        raise HTTPException(status_code=404, detail="Dashboard not found.")
        
    permission = await calculate_effective_permission(current_user, dashboard, db)
    if not permission:
        raise HTTPException(status_code=403, detail="Access denied.")
    
    stmt = (
        select(DashboardVersion)
        .where(DashboardVersion.dashboard_id == dashboard_id)
        .order_by(DashboardVersion.created_at.desc())
    )
    result = await db.execute(stmt)
    versions = result.scalars().all()
    
    return [DashboardVersionResponse.from_orm(v) for v in versions]


@router.get("/dashboards/{dashboard_id}/versions/detailed", response_model=DetailedVersionsResponse, tags=["Dashboard Versioning"])
async def get_detailed_dashboard_versions(
    dashboard_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Get detailed version history with change information."""
    result = await db.execute(
        select(Dashboard).where(Dashboard.id == dashboard_id)
    )
    dashboard = result.scalar_one_or_none()
    if not dashboard:
        raise HTTPException(status_code=404, detail="Dashboard not found.")
        
    permission = await calculate_effective_permission(current_user, dashboard, db)
    if not permission:
        raise HTTPException(status_code=403, detail="Access denied.")
    
    stmt = (
        select(DashboardVersion)
        .where(DashboardVersion.dashboard_id == dashboard_id)
        .order_by(DashboardVersion.created_at.desc())
    )
    result = await db.execute(stmt)
    versions = result.scalars().all()
    
    return {
        "versions": versions,
        "total_versions": len(versions),
        "can_undo": len(versions) > 0,
        "dashboard_id": dashboard_id
    }


@router.post("/dashboards/revert/{version_id}", response_model=DashboardResponse, tags=["Dashboard Versioning"])
async def revert_dashboard_to_version(
    version_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Undo the last modification by restoring the previous version."""
    result = await db.execute(
        select(DashboardVersion).where(DashboardVersion.id == version_id)
    )
    latest_version = result.scalar_one_or_none()
    if not latest_version:
        raise HTTPException(status_code=404, detail="Version not found.")
    
    dashboard_id = latest_version.dashboard_id
    
    result = await db.execute(
        select(Dashboard).where(Dashboard.id == dashboard_id)
    )
    dashboard = result.scalar_one_or_none()
    if not dashboard:
        raise HTTPException(status_code=404, detail="Dashboard not found.")
        
    permission = await calculate_effective_permission(current_user, dashboard, db)
    if permission not in ['edit', 'delete']:
        raise HTTPException(status_code=403, detail="Insufficient permissions to revert version")
    
    try:
        await db.execute(
            delete(DashboardWidget).where(DashboardWidget.dashboard_id == dashboard.id)
        )
        
        widgets_snapshot_data = json.loads(latest_version.widgets_snapshot)
        
        for widget_data in widgets_snapshot_data:
            reverted_widget = DashboardWidget(
                dashboard_id=dashboard.id,
                chart_id=widget_data.get("chart_id"),
                widget_type=widget_data.get("widget_type"),
                title=widget_data.get("title"),
                position_x=widget_data.get("position_x"),
                position_y=widget_data.get("position_y"),
                width=widget_data.get("width"),
                height=widget_data.get("height"),
                widget_config=widget_data.get("widget_config")
            )
            db.add(reverted_widget)
        
        dashboard.layout_config = latest_version.layout_config_snapshot
        dashboard.updated_at = datetime.now(timezone.utc)

        await create_dashboard_log(
            db, dashboard, current_user,
            action="dashboard_reverted",
            action_label=f"{current_user.username} reverted \"{dashboard.name}\" to version {latest_version.id}",
            after_state={"version_id": latest_version.id, "widget_count": len(widgets_snapshot_data)},
        )

        await db.commit()

        result = await db.execute(
            select(Dashboard)
            .options(
                selectinload(Dashboard.widgets).selectinload(DashboardWidget.chart),
                selectinload(Dashboard.widgets).selectinload(DashboardWidget.alerts)
            )
            .where(Dashboard.id == dashboard.id)
        )
        undone_dashboard = result.scalar_one()

        return convert_dashboard_to_response(undone_dashboard)

    except Exception as e:
        await db.rollback()
        log_error(f"Error undoing last modification for dashboard {dashboard_id}: {e}")
        raise HTTPException(status_code=500, detail="Could not undo the last modification.")


@router.post("/dashboards/{dashboard_id}/undo", response_model=DashboardResponse, tags=["Dashboard Versioning"])
async def undo_dashboard_modification(
    dashboard_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Undo the last modification by restoring the most recent version."""
    result = await db.execute(
        select(Dashboard).where(Dashboard.id == dashboard_id)
    )
    dashboard = result.scalar_one_or_none()
    if not dashboard:
        raise HTTPException(status_code=404, detail="Dashboard not found.")
        
    permission = await calculate_effective_permission(current_user, dashboard, db)
    if permission not in ['edit', 'delete']:
        raise HTTPException(status_code=403, detail="Insufficient permissions to undo modification")

    result = await db.execute(
        select(DashboardVersion)
        .where(DashboardVersion.dashboard_id == dashboard_id)
        .order_by(DashboardVersion.created_at.desc())
    )
    latest_version = result.scalars().first()
    if not latest_version:
        raise HTTPException(status_code=404, detail="No previous version found to undo to.")

    try:
        await db.execute(
            delete(DashboardWidget).where(DashboardWidget.dashboard_id == dashboard.id)
        )

        widgets_snapshot_data = json.loads(latest_version.widgets_snapshot)
        for widget_data in widgets_snapshot_data:
            reverted_widget = DashboardWidget(
                dashboard_id=dashboard.id,
                chart_id=widget_data.get("chart_id"),
                widget_type=widget_data.get("widget_type"),
                title=widget_data.get("title"),
                position_x=widget_data.get("position_x"),
                position_y=widget_data.get("position_y"),
                width=widget_data.get("width"),
                height=widget_data.get("height"),
                widget_config=widget_data.get("widget_config")
            )
            db.add(reverted_widget)

        dashboard.layout_config = latest_version.layout_config_snapshot
        dashboard.updated_at = datetime.now(timezone.utc)

        await create_dashboard_log(
            db, dashboard, current_user,
            action="dashboard_reverted",
            action_label=f"{current_user.username} undid the last change to \"{dashboard.name}\"",
            after_state={"version_id": latest_version.id, "widget_count": len(widgets_snapshot_data)},
        )

        await db.commit()

        result = await db.execute(
            select(Dashboard)
            .options(
                selectinload(Dashboard.widgets).selectinload(DashboardWidget.chart),
                selectinload(Dashboard.widgets).selectinload(DashboardWidget.alerts)
            )
            .where(Dashboard.id == dashboard.id)
        )
        undone_dashboard = result.scalar_one()

        return convert_dashboard_to_response(undone_dashboard)

    except Exception as e:
        await db.rollback()
        log_error(f"Error undoing last modification for dashboard {dashboard_id}: {e}")
        raise HTTPException(status_code=500, detail="Could not undo the last modification.")


@router.get("/dashboards/{dashboard_id}/can-undo", tags=["Dashboard Versioning"])
async def can_undo_dashboard_modification(
    dashboard_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Check if the dashboard can be undone (has previous versions)."""
    result = await db.execute(
        select(Dashboard).where(Dashboard.id == dashboard_id)
    )
    dashboard = result.scalar_one_or_none()
    if not dashboard:
        raise HTTPException(status_code=404, detail="Dashboard not found")
        
    permission = await calculate_effective_permission(current_user, dashboard, db)
    if permission is None:
        raise HTTPException(status_code=403, detail="Access denied")
    
    count_stmt = select(func.count()).select_from(DashboardVersion).where(
        DashboardVersion.dashboard_id == dashboard_id
    )
    count_result = await db.execute(count_stmt)
    count = count_result.scalar()
    
    return {
        "can_undo": count > 0,
        "version_count": count,
        "dashboard_id": dashboard_id
    }


@router.get("/dashboards/{dashboard_id}/versions/stats", tags=["Dashboard Versioning"])
async def get_dashboard_version_stats(
    dashboard_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Get statistics about versions for a dashboard."""
    stmt = (
        select(DashboardVersion)
        .where(DashboardVersion.dashboard_id == dashboard_id)
        .order_by(DashboardVersion.created_at.asc())
    )
    result = await db.execute(stmt)
    versions = result.scalars().all()
    
    if not versions:
        return {
            "dashboard_id": dashboard_id,
            "total_versions": 0,
            "first_version": None,
            "latest_version": None,
            "version_frequency": "No versions",
            "storage_estimate": "0 KB"
        }
    
    total_versions = len(versions)
    first_version = versions[0]
    latest_version = versions[-1]
    
    total_chars = sum(len(str(v.layout_config_snapshot or "")) for v in versions)
    storage_kb = total_chars / 1024
    storage_estimate = f"{storage_kb:.1f} KB"
    
    return {
        "dashboard_id": dashboard_id,
        "total_versions": total_versions,
        "first_version": {
            "id": first_version.id,
            "created_at": first_version.created_at,
            "triggering_prompt": first_version.triggering_prompt
        },
        "latest_version": {
            "id": latest_version.id,
            "created_at": latest_version.created_at,
            "triggering_prompt": latest_version.triggering_prompt
        },
        "version_frequency": "Regular",
        "storage_estimate": storage_estimate,
        "can_cleanup": total_versions > 10
    }


@router.post("/dashboards/{dashboard_id}/versions/cleanup", tags=["Dashboard Versioning"])
async def cleanup_dashboard_versions(
    dashboard_id: int,
    keep_versions: int = Query(10, description="Number of recent versions to keep"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Clean up old versions, keeping only the most recent ones."""
    stmt = (
        select(DashboardVersion)
        .where(DashboardVersion.dashboard_id == dashboard_id)
        .order_by(DashboardVersion.created_at.desc())
    )
    result = await db.execute(stmt)
    all_versions = result.scalars().all()
    
    if len(all_versions) <= keep_versions:
        return {
            "message": f"No cleanup needed. Dashboard has {len(all_versions)} versions, keeping all.",
            "versions_kept": len(all_versions),
            "versions_deleted": 0
        }
    
    versions_to_keep = all_versions[:keep_versions]
    versions_to_delete = all_versions[keep_versions:]
    
    for version in versions_to_delete:
        await db.delete(version)
    
    await db.commit()
    
    return {
        "message": f"Cleanup completed. Kept {len(versions_to_keep)} recent versions, deleted {len(versions_to_delete)} old versions.",
        "success": True,
        "versions_kept": len(versions_to_keep),
        "versions_deleted": len(versions_to_delete),
        "oldest_version_kept": versions_to_keep[-1].created_at if versions_to_keep else None
    }


@router.delete("/dashboards/{dashboard_id}/versions/{version_id}", tags=["Dashboard Versioning"])
async def delete_dashboard_version(
    dashboard_id: int,
    version_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Delete a specific dashboard version."""
    try:
        result = await db.execute(
            select(DashboardVersion).where(
                DashboardVersion.id == version_id,
                DashboardVersion.dashboard_id == dashboard_id
            )
        )
        version = result.scalar_one_or_none()
        if not version:
            raise HTTPException(status_code=404, detail="Version not found")
        
        await db.delete(version)
        await db.commit()
        
        return {
            "message": "Version deleted successfully",
            "success": True,
            "deleted_version_id": version_id
        }
        
    except HTTPException:
        raise
    except Exception as e:
        await db.rollback()
        log_error(f"Error deleting dashboard version {version_id} for dashboard {dashboard_id}: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to delete version: {str(e)}")


# =============================================================================
# Dashboard Scheduled Emails
# =============================================================================

@router.post(
    "/dashboards/{dashboard_id}/schedule-email",
    response_model=ScheduleDashboardEmailResponse,
    tags=["Dashboards", "Scheduled Emails"],
    summary="Create a scheduled email for a dashboard",
)
async def create_dashboard_email_schedule(
    dashboard_id: int,
    request: ScheduleDashboardEmailRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Schedule periodic PDF delivery of a dashboard to a list of recipients."""
    from models import DashboardEmailSchedule
    from services.scheduled_tasks import calculate_next_run
    from zoneinfo import ZoneInfo

    if request.dashboard_id != dashboard_id:
        raise HTTPException(status_code=400, detail="Dashboard ID mismatch")

    result = await db.execute(
        select(Dashboard).where(Dashboard.id == dashboard_id)
    )
    dashboard = result.scalar_one_or_none()
    if not dashboard:
        raise HTTPException(status_code=404, detail="Dashboard not found")

    permission = await calculate_effective_permission(current_user, dashboard, db)
    if permission not in ("edit", "delete"):
        raise HTTPException(status_code=403, detail="Not authorized to schedule emails for this dashboard")

    valid_emails, invalid_emails = await validate_and_filter_emails(
        request.recipient_emails, check_deliverability=True
    )
    if not valid_emails:
        raise HTTPException(
            status_code=400,
            detail={"message": "No valid email addresses found", "invalid_emails": invalid_emails},
        )

    try:
        tz = ZoneInfo(request.timezone)
    except Exception:
        tz = ZoneInfo("UTC")

    from datetime import timezone as _tz
    now_local = datetime.now(_tz.utc).astimezone(tz)
    day_of_week = now_local.weekday() if request.frequency.value == "weekly" else None
    day_of_month = now_local.day if request.frequency.value == "monthly" else None

    next_run = calculate_next_run(
        frequency=request.frequency.value,
        schedule_time=request.schedule_time,
        timezone_str=request.timezone,
        day_of_week=day_of_week,
        day_of_month=day_of_month,
    )

    schedule = DashboardEmailSchedule(
        dashboard_id=dashboard_id,
        user_id=current_user.id,
        recipient_emails=json.dumps(valid_emails),
        include_sender=1 if request.include_sender else 0,
        frequency=request.frequency.value,
        schedule_time=request.schedule_time,
        day_of_week=day_of_week,
        day_of_month=day_of_month,
        timezone=request.timezone,
        custom_subject=request.custom_subject,
        custom_message=request.custom_message,
        is_active=1,
        next_run_at=next_run,
    )
    db.add(schedule)
    await db.commit()
    await db.refresh(schedule)

    # Enqueue on Celery with ETA — executes on the worker at next_run, not in the API container
    from services.job_dispatcher import dispatch_dashboard_email
    await dispatch_dashboard_email(schedule.id, run_at=next_run)

    return ScheduleDashboardEmailResponse(
        success=True,
        message=f"Dashboard email scheduled. First delivery at {next_run.strftime('%Y-%m-%d %H:%M')} UTC",
        schedule_id=schedule.id,
        next_run_at=next_run,
        valid_emails=valid_emails,
        invalid_emails=invalid_emails or None,
    )


@router.get(
    "/dashboards/{dashboard_id}/schedule-email",
    response_model=List[DashboardScheduleListItem],
    tags=["Dashboards", "Scheduled Emails"],
    summary="List all email schedules for a dashboard",
)
async def get_dashboard_email_schedules(
    dashboard_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    from models import DashboardEmailSchedule

    result = await db.execute(select(Dashboard).where(Dashboard.id == dashboard_id))
    dashboard = result.scalar_one_or_none()
    if not dashboard:
        raise HTTPException(status_code=404, detail="Dashboard not found")

    permission = await calculate_effective_permission(current_user, dashboard, db)
    if permission is None:
        raise HTTPException(status_code=403, detail="Access denied")

    result = await db.execute(
        select(DashboardEmailSchedule)
        .where(DashboardEmailSchedule.dashboard_id == dashboard_id)
        .order_by(DashboardEmailSchedule.created_at.desc())
    )
    schedules = result.scalars().all()

    items = []
    for s in schedules:
        try:
            emails = json.loads(s.recipient_emails)
        except Exception:
            emails = []
        items.append(DashboardScheduleListItem(
            id=s.id,
            dashboard_id=s.dashboard_id,
            dashboard_name=dashboard.name,
            frequency=s.frequency,
            schedule_time=s.schedule_time,
            timezone=s.timezone,
            next_run_at=s.next_run_at,
            last_sent_at=s.last_sent_at,
            is_active=bool(s.is_active),
            recipient_count=len(emails),
            recipient_emails=emails,
        ))
    return items


@router.put(
    "/dashboards/{dashboard_id}/schedule-email/{schedule_id}",
    response_model=ScheduleDashboardEmailResponse,
    tags=["Dashboards", "Scheduled Emails"],
    summary="Update a dashboard email schedule",
)
async def update_dashboard_email_schedule(
    dashboard_id: int,
    schedule_id: int,
    request: UpdateDashboardEmailScheduleRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    from models import DashboardEmailSchedule
    from services.scheduled_tasks import calculate_next_run

    result = await db.execute(
        select(DashboardEmailSchedule).where(
            DashboardEmailSchedule.id == schedule_id,
            DashboardEmailSchedule.dashboard_id == dashboard_id,
            DashboardEmailSchedule.user_id == current_user.id,
        )
    )
    schedule = result.scalar_one_or_none()
    if not schedule:
        raise HTTPException(status_code=404, detail="Schedule not found")

    invalid_emails = []
    if request.recipient_emails is not None:
        valid_emails, invalid_emails = await validate_and_filter_emails(
            request.recipient_emails, check_deliverability=True
        )
        if not valid_emails:
            raise HTTPException(status_code=400, detail="No valid emails provided")
        schedule.recipient_emails = json.dumps(valid_emails)

    if request.include_sender is not None:
        schedule.include_sender = 1 if request.include_sender else 0
    if request.frequency is not None:
        schedule.frequency = request.frequency.value
    if request.schedule_time is not None:
        schedule.schedule_time = request.schedule_time
    if request.timezone is not None:
        schedule.timezone = request.timezone
    if request.custom_subject is not None:
        schedule.custom_subject = request.custom_subject
    if request.custom_message is not None:
        schedule.custom_message = request.custom_message
    if request.is_active is not None:
        schedule.is_active = 1 if request.is_active else 0

    if any([request.frequency, request.schedule_time, request.timezone]):
        schedule.next_run_at = calculate_next_run(
            frequency=schedule.frequency,
            schedule_time=schedule.schedule_time,
            timezone_str=schedule.timezone,
            day_of_week=schedule.day_of_week,
            day_of_month=schedule.day_of_month,
        )

    schedule.updated_at = datetime.now()
    await db.commit()
    await db.refresh(schedule)

    # Re-enqueue with the (possibly new) ETA
    if schedule.is_active and schedule.next_run_at:
        from services.job_dispatcher import dispatch_dashboard_email
        await dispatch_dashboard_email(schedule.id, run_at=schedule.next_run_at)

    try:
        current_emails = json.loads(schedule.recipient_emails)
    except Exception:
        current_emails = []

    return ScheduleDashboardEmailResponse(
        success=True,
        message="Schedule updated successfully",
        schedule_id=schedule.id,
        next_run_at=schedule.next_run_at,
        valid_emails=current_emails,
        invalid_emails=invalid_emails or None,
    )


@router.delete(
    "/dashboards/{dashboard_id}/schedule-email/{schedule_id}",
    tags=["Dashboards", "Scheduled Emails"],
    summary="Delete a dashboard email schedule",
)
async def delete_dashboard_email_schedule(
    dashboard_id: int,
    schedule_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    from models import DashboardEmailSchedule

    result = await db.execute(
        select(DashboardEmailSchedule).where(
            DashboardEmailSchedule.id == schedule_id,
            DashboardEmailSchedule.dashboard_id == dashboard_id,
            DashboardEmailSchedule.user_id == current_user.id,
        )
    )
    schedule = result.scalar_one_or_none()
    if not schedule:
        raise HTTPException(status_code=404, detail="Schedule not found")

    await db.delete(schedule)
    await db.commit()
    return {"message": "Schedule deleted successfully", "schedule_id": schedule_id}


# =============================================================================
# Dashboard Audit Log Endpoints (Chunk 7)
# =============================================================================

@router.get("/dashboards/{dashboard_id}/logs", response_model=DashboardLogsResponse, tags=["Dashboard Audit Log"])
async def get_dashboard_logs(
    dashboard_id: int,
    limit: int = Query(50, ge=1, le=200, description="Max entries to return"),
    offset: int = Query(0, ge=0, description="Pagination offset"),
    action: Optional[str] = Query(None, description="Filter by action type, e.g. widget_added"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Return the full audit trail for a dashboard — who did what and when."""
    result = await db.execute(
        select(Dashboard).where(Dashboard.id == dashboard_id)
    )
    dashboard = result.scalar_one_or_none()
    if not dashboard:
        raise HTTPException(status_code=404, detail="Dashboard not found.")

    permission = await calculate_effective_permission(current_user, dashboard, db)
    if not permission:
        raise HTTPException(status_code=403, detail="Access denied.")

    count_stmt = select(func.count()).select_from(DashboardLog).where(
        DashboardLog.dashboard_id == dashboard_id
    )
    if action:
        count_stmt = count_stmt.where(DashboardLog.action == action)
    count_result = await db.execute(count_stmt)
    total = count_result.scalar() or 0

    stmt = (
        select(DashboardLog)
        .where(DashboardLog.dashboard_id == dashboard_id)
    )
    if action:
        stmt = stmt.where(DashboardLog.action == action)
    stmt = stmt.order_by(DashboardLog.created_at.desc()).offset(offset).limit(limit)

    logs_result = await db.execute(stmt)
    logs = logs_result.scalars().all()

    return DashboardLogsResponse(
        logs=[DashboardLogResponse.from_orm(log) for log in logs],
        total=total,
        dashboard_id=dashboard_id,
    )
