"""
Charts Router - Core CRUD Operations

Extracted from main.py as part of refactoring (Chunk 2).
"""
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
import logging
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from datetime import datetime
import json

from config.database import get_db
from core.dependencies import get_current_user
from models import Chart, User
from schemas import ChartResponse, ChartData, ScheduleRequest
from services.chart_refresh import run_chart_refresh_task
from services.chart_suggestions import (
    get_chart_suggestion,
    get_fallback_chart_suggestion
)
from services.llm_provider import get_llm
from services.audit_service import (
    log_chart_created,
    log_chart_updated,
    log_chart_deleted,
)

logger = logging.getLogger(__name__)


router = APIRouter(tags=["Charts"])


def log_error(message: str, error: Exception = None) -> None:
    """Log error messages to console."""
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if error:
        print(f"[{timestamp}] ERROR: {message} - {str(error)}")
    else:
        print(f"[{timestamp}] ERROR: {message}")


@router.get("/charts", response_model=list[ChartResponse])
async def get_user_charts(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Get all charts for the current user."""
    try:
        stmt = select(Chart).where(
            Chart.user_id == current_user.id
        ).order_by(Chart.created_at.desc())
        result = await db.execute(stmt)
        charts = result.scalars().all()

        chart_responses = []
        for chart in charts:
            try:
                response = ChartResponse.from_orm(chart)
                chart_responses.append(response)
            except Exception as e:
                log_error(f"Error converting chart {chart.id}", e)
                continue

        return chart_responses

    except Exception as e:
        log_error("Error fetching charts", e)
        return []


@router.get("/charts/{chart_id}", response_model=ChartResponse)
async def get_chart_by_id(
    chart_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Get a specific chart by ID."""
    try:
        stmt = select(Chart).where(
            Chart.id == chart_id,
            Chart.user_id == current_user.id
        )
        result = await db.execute(stmt)
        chart = result.scalar_one_or_none()

        if not chart:
            raise HTTPException(status_code=404, detail="Chart not found")

        return ChartResponse.from_orm(chart)

    except Exception as e:
        print(f"Error getting chart {chart_id}: {e}")
        raise HTTPException(status_code=500, detail=f"Error retrieving chart: {str(e)}")


@router.post("/charts", response_model=ChartResponse, status_code=201)
async def save_chart(
    chart_data: ChartData,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Saves a new chart to the database."""
    try:
        final_chart_data_obj = chart_data.chart_data

        if isinstance(final_chart_data_obj, list):
            final_chart_data_obj = {
                "type": chart_data.chart_type,
                "data": final_chart_data_obj,
                "title": chart_data.title
            }

        new_chart = Chart(
            title=chart_data.title or f"Chart from {chart_data.prompt[:50]}...",
            chart_type=chart_data.chart_type,
            chart_data=json.dumps(final_chart_data_obj, default=str),
            table_name=chart_data.table_name,
            user_id=current_user.id,
            connection_id=chart_data.connection_id,
            prompt=chart_data.prompt,
            sql_query=chart_data.sql_query
        )

        db.add(new_chart)
        await db.commit()
        await db.refresh(new_chart)

        # ✅ AUDIT: Log chart creation asynchronously
        after_state = {
            "title": new_chart.title,
            "chart_type": new_chart.chart_type,
            "sql_query": new_chart.sql_query,
            "prompt": new_chart.prompt,
            "connection_id": new_chart.connection_id,
        }
        logger.info("Scheduling audit log: CREATE chart#%s by user#%s", new_chart.id, current_user.id)
        background_tasks.add_task(
            log_chart_created,
            current_user.id, new_chart.id, after_state
        )

        return ChartResponse.from_orm(new_chart)

    except Exception as e:
        await db.rollback()
        log_error("Error saving chart", e)
        raise HTTPException(status_code=500, detail=f"Failed to save chart: {str(e)}")


@router.delete("/charts/{chart_id}")
async def delete_chart(
    chart_id: int,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Delete a chart."""
    stmt = select(Chart).where(
        Chart.id == chart_id,
        Chart.user_id == current_user.id
    )
    result = await db.execute(stmt)
    chart = result.scalar_one_or_none()

    if not chart:
        raise HTTPException(status_code=404, detail="Chart not found")

    try:
        await db.delete(chart)
        await db.commit()

        # ✅ AUDIT: Capture BEFORE state
        before_state = {
            "title": chart.title,
            "chart_type": chart.chart_type,
            "sql_query": chart.sql_query,
            "prompt": chart.prompt,
            "connection_id": chart.connection_id,
        }

        logger.info("Scheduling audit log: DELETE chart#%s by user#%s", chart_id, current_user.id)
        background_tasks.add_task(
            log_chart_deleted,
            current_user.id, chart_id, before_state
        )

        return {"message": "Chart deleted successfully"}
    except Exception as e:
        await db.rollback()
        raise HTTPException(status_code=500, detail=f"Failed to delete chart: {str(e)}")


@router.put("/charts/{chart_id}/title")
async def update_chart_title(
    chart_id: int,
    title_update: dict,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Update chart title."""
    stmt = select(Chart).where(
        Chart.id == chart_id,
        Chart.user_id == current_user.id
    )
    result = await db.execute(stmt)
    chart = result.scalar_one_or_none()

    if not chart:
        raise HTTPException(status_code=404, detail="Chart not found")

    if "title" not in title_update:
        raise HTTPException(status_code=400, detail="'title' is required")

    try:
        # capture BEFORE state
        before_title = chart.title

        chart.title = title_update["title"]

        await db.commit()
        await db.refresh(chart)

        # ✅ AUDIT: Capture AFTER state and schedule logging
        before_state = {"title": before_title}
        after_state = {"title": chart.title}
        logger.info("Scheduling audit log: UPDATE chart#%s by user#%s", chart.id, current_user.id)
        background_tasks.add_task(
            log_chart_updated,
            current_user.id, chart.id, before_state, after_state
        )

        return {
            "message": "Chart title updated successfully",
            "chart": ChartResponse.from_orm(chart)
        }

    except Exception as e:
        await db.rollback()
        log_error(f"Error updating chart title {chart_id}", e)
        raise HTTPException(status_code=500, detail="Failed to update chart title")


# Manual Chart Refresh
@router.post("/charts/{chart_id}/refresh")
async def refresh_chart_endpoint(
    chart_id: int,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    # Verify ownership using the request session
    result = await db.execute(
        select(Chart).where(
            Chart.id == chart_id,
            Chart.user_id == current_user.id
        )
    )
    if not result.scalar_one_or_none():
        raise HTTPException(404, "Chart not found")

    # Pass the ID to the wrapper, NOT the service object
    background_tasks.add_task(run_chart_refresh_task, chart_id)
    return {"status": "queued", "message": "Refresh started"}


# Schedule Configuration
@router.put("/charts/{chart_id}/schedule")
async def set_schedule(
    chart_id: int,
    req: ScheduleRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    # Ownership predicate -- matches every sibling handler in this router.
    # Without it, any authenticated user of any tenant could set the
    # auto-refresh interval on another tenant's chart, which also changes
    # when the background scheduler re-runs that chart's stored SQL.
    stmt = select(Chart).where(
        Chart.id == chart_id,
        Chart.user_id == current_user.id
    )
    result = await db.execute(stmt)
    chart = result.scalar_one_or_none()
    if not chart:
        raise HTTPException(404, "Chart not found")

    chart.refresh_interval_minutes = req.interval_minutes
    await db.commit()
    return {"status": "updates", "interval": chart.refresh_interval_minutes}


# Test Chart Prompt Endpoint
@router.post("/test-chart-prompt")
async def test_chart_prompt(
    current_user: User = Depends(get_current_user)
):
    """Test endpoint for chart prompt functionality"""
    try:
        # Test chart suggestion with sample data
        question = "Show me sales by region"
        columns = ["region", "sales_amount", "order_count"]

        chart_suggestion, error = get_chart_suggestion(get_llm(), question, columns)

        if error:
            chart_suggestion = get_fallback_chart_suggestion(columns)

        return {
            "success": True,
            "question": question,
            "columns": columns,
            "chart_suggestion": chart_suggestion,
            "error": error
        }

    except Exception as e:
        return {
            "success": False,
            "error": str(e)
        }