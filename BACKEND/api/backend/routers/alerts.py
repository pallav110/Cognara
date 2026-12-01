"""
Alerts Router - Core CRUD Operations

Extracted from main.py as part of refactoring (Chunk 2).
"""
import json
import math
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from sqlalchemy.orm import selectinload
from typing import List

from config.database import get_db
from core.dependencies import get_current_user
from models import AlertDefinition, Dashboard, DashboardWidget, User
from schemas import AlertCreate, AlertResponse
from services.alert_service import sync_alert_to_redis
from utils.permissions import calculate_effective_permission
from services.alert_monitor import alerts_refresh_signal
from services.cache import redis_manager
from services.chart_refresh import run_chart_refresh_task, publish_widget_data_update
from services.email import AlertEmailService


router = APIRouter(tags=["Alerts"])


# get all alerts for the current user
@router.get("/alerts", response_model=List[AlertResponse], tags=["Alerts"])
async def get_alerts(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Get all alerts for the current user."""
    stmt = select(AlertDefinition).where(AlertDefinition.user_id == current_user.id)
    result = await db.execute(stmt)
    alerts = result.scalars().all()
    return alerts


@router.post("/alerts", response_model=AlertResponse, tags=["Alerts"])
async def create_alerts(
    alert_data: AlertCreate,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Create a new alert, promote chart to Fast Lane, and trigger instant monitoring.
    """
    stmt = (
        select(DashboardWidget)
        .options(
            selectinload(DashboardWidget.chart),
            selectinload(DashboardWidget.dashboard)
        )
        .where(DashboardWidget.id == alert_data.widget_id)
    )
    result = await db.execute(stmt)
    widget = result.scalar_one_or_none()

    if not widget or not widget.dashboard:
        raise HTTPException(status_code=404, detail="Widget or Dashboard not found")
        
    permission = await calculate_effective_permission(current_user, widget.dashboard, db)
    if permission not in ['edit', 'delete']:
        raise HTTPException(status_code=403, detail="Not authorized to create alerts for this widget")

    chart = widget.chart
    if not chart:
        raise HTTPException(status_code=400, detail="Widget is not linked to a chart")

    # Capture before db.commit() — async SQLAlchemy expires all fields after commit
    chart_data_snapshot = chart.chart_data

    # 2. Create Alert Definition
    new_alert = AlertDefinition(
        user_id=current_user.id,
        widget_id=alert_data.widget_id,
        operator=alert_data.operator,
        threshold=alert_data.threshold,
        cooldown_seconds=alert_data.cooldown_seconds,
        alert_name=alert_data.alert_name,
        send_email=alert_data.send_email,
        is_active=1,
        recipient_emails=json.dumps(alert_data.recipient_emails) if alert_data.recipient_emails else None,
    )
    db.add(new_alert)

    # 3. Promote to Fast Lane
    if chart.is_high_priority == 0:
        chart.is_high_priority = 1
        print(f"Promoting Chart {chart.id} to Fast Lane")

    # 3b. Auto-adjust chart refresh interval to match cooldown if data would be stale
    # Effective refresh = existing custom interval (secs) OR 60s (fast lane default)
    existing_interval_secs = (chart.refresh_interval_minutes * 60) if chart.refresh_interval_minutes else 60
    _refresh_warning = None
    if alert_data.cooldown_seconds < existing_interval_secs:
        new_interval_min = max(1, math.ceil(alert_data.cooldown_seconds / 60))
        chart.refresh_interval_minutes = new_interval_min
        _refresh_warning = (
            f"Chart refresh auto-adjusted to every {new_interval_min} minute(s) "
            f"to match your {alert_data.cooldown_seconds}s cooldown and ensure fresh data on each notification."
        )
        print(f"[ALERT_CREATE] Chart {chart.id}: refresh_interval_minutes set to {new_interval_min} (cooldown={alert_data.cooldown_seconds}s)")

    await db.commit()
    await db.refresh(new_alert)

    # Clear any stale throttle/status keys from a previous alert that held this ID
    # Without this, a recycled MySQL auto-increment ID inherits an old cooldown and delays first email
    if redis_manager.redis_client:
        pre_ttl = await redis_manager.redis_client.ttl(f"alert:throttle:{new_alert.id}")
        print(f"[ALERT_CREATE] Alert {new_alert.id}: throttle key TTL before clear = {pre_ttl} (-2=gone, -1=no-expiry, >0=active)")
        deleted = await redis_manager.redis_client.delete(
            f"alert:throttle:{new_alert.id}",
            f"alert:status:{new_alert.id}",
            f"alert:email_sent:{new_alert.id}",
        )
        post_ttl = await redis_manager.redis_client.ttl(f"alert:throttle:{new_alert.id}")
        print(f"[ALERT_CREATE] Alert {new_alert.id}: stale keys deleted={deleted}, throttle TTL after clear = {post_ttl}")

    stmt = (
        select(AlertDefinition)
        .options(
            selectinload(AlertDefinition.owner),
            selectinload(AlertDefinition.widget)
        )
        .where(AlertDefinition.id == new_alert.id)
    )
    result = await db.execute(stmt)
    full_alert = result.scalar_one()

    # Sync to Redis
    await sync_alert_to_redis(full_alert)

    # 4. Sync to Redis & Trigger Data Refresh
    await sync_alert_to_redis(new_alert)

    # Fix 1: seed Redis immediately from existing chart_data so monitor evaluates on next 1s poll
    # (avoids waiting for the background refresh task to complete)
    if chart_data_snapshot:
        try:
            raw = json.loads(chart_data_snapshot) if isinstance(chart_data_snapshot, str) else chart_data_snapshot
            rows = raw.get("data", raw) if isinstance(raw, dict) else raw
            await publish_widget_data_update(widget.id, rows)
        except Exception:
            pass  # non-fatal — background task writes fresh value within seconds

    # Fix 2: force=True when chart_data was None (chart never refreshed before)
    # bypasses is_refreshing lock so a concurrent refresh can't block the initial seed
    background_tasks.add_task(run_chart_refresh_task, chart.id, chart_data_snapshot is None)

    # 5. SIGNAL THE MONITOR
    # Wakes up the background loop instantly to start tracking this new alert
    alerts_refresh_signal.set()
    print("Signal sent to Alert Monitor to refresh list immediately.")

    # Attach warning so AlertResponse can surface it to the caller
    new_alert.warning = _refresh_warning
    return new_alert


@router.get("/alerts/states", tags=["Alerts"])
async def get_alert_states(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Fetches real-time status as a list.
    Returns: [{"alert_id": 123, "status": "TRIGGERED"}, ...]
    """
    if not redis_manager.redis_client:
        return []

    stmt = select(AlertDefinition.id).where(AlertDefinition.user_id == current_user.id)
    result = await db.execute(stmt)
    alert_ids = result.scalars().all()

    if not alert_ids:
        return []

    results = []
    try:
        for aid in alert_ids:
            # Check Redis for status (Red/Green light)
            status_key = f"alert:status:{aid}"
            status = await redis_manager.redis_client.get(status_key)
            state_str = status.decode('utf-8') if isinstance(status, bytes) else str(status)

            results.append({
                "alert_id": aid,
                "status": state_str
            })
    except Exception as e:
        print(f"Error fetching states: {e}")
        return []

    return results


@router.delete("/alerts/{alert_id}", tags=["Alerts"])
async def delete_alert(
    alert_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Deletes an alert, cleans up Redis keys, demotes chart priority if needed,
    and signals the monitor to update its list immediately.
    """
    # 1. Fetch the alert
    stmt = select(AlertDefinition).options(selectinload(AlertDefinition.widget)).where(
        AlertDefinition.id == alert_id,
        AlertDefinition.user_id == current_user.id
    )
    result = await db.execute(stmt)
    alert = result.scalar_one_or_none()

    if not alert:
        raise HTTPException(status_code=404, detail="Alert not found")

    widget_id = alert.widget_id

    # 2. Delete from Database
    await db.delete(alert)
    await db.commit()

    # 3. Clean up Redis Keys (Config, Status, Throttle)
    try:
        keys_to_delete = [
            f"alert:config:{alert_id}",        # Old config
            f"alert:status:{alert_id}",        # Red/Green light
            f"alert:throttle:{alert_id}",      # Cooldown timer
            f"alert:email_sent:{alert_id}",    # Email sent flag
            f"alert:last_notified:{alert_id}"  # Legacy key (just in case)
        ]
        await redis_manager.redis_client.delete(*keys_to_delete)
    except Exception as e:
        print(f"Failed to clean Redis keys for alert {alert_id}: {e}")

    # 4. Check for Demotion (Slow Lane)
    # If this was the LAST alert for this widget, remove "High Priority" status
    stmt = select(AlertDefinition).where(AlertDefinition.widget_id == widget_id)
    result = await db.execute(stmt)
    remaining_alerts = result.scalars().all()

    if not remaining_alerts and alert.widget:
        # Fetch the chart to update priority
        chart_stmt = select(DashboardWidget).options(selectinload(DashboardWidget.chart)).where(DashboardWidget.id == widget_id)
        w_result = await db.execute(chart_stmt)
        widget = w_result.scalar_one_or_none()

        if widget and widget.chart:
            widget.chart.is_high_priority = 0
            await db.commit()
            print(f"Demoting Chart {widget.chart.id} to Standard Lane (No alerts active)")

    # 5. SIGNAL THE MONITOR
    # Tell the background loop to refresh its list NOW so it stops checking this deleted alert.
    alerts_refresh_signal.set()
    print(f"Alert {alert_id} deleted. Signal sent to Monitor.")

    return {"message": "Alert deleted successfully"}


@router.get("/alerts/debug/{alert_id}", tags=["Alerts"])
async def debug_alert_redis(
    alert_id: int,
    current_user: User = Depends(get_current_user)
):
    """Temporary: inspect Redis state for a specific alert."""
    if not redis_manager.redis_client:
        return {"error": "Redis unavailable"}
    r = redis_manager.redis_client
    throttle_ttl = await r.ttl(f"alert:throttle:{alert_id}")
    throttle_val = await r.get(f"alert:throttle:{alert_id}")
    status = await r.get(f"alert:status:{alert_id}")
    email_sent = await r.get(f"alert:email_sent:{alert_id}")
    widget_val = None
    # Fetch widget_id from DB to check widget value too
    from sqlalchemy import select as sa_select
    from config.database import get_db as _get_db
    return {
        "alert_id": alert_id,
        "throttle_ttl_seconds": throttle_ttl,  # -1 = no expiry, -2 = key gone, >0 = seconds left
        "throttle_value": throttle_val.decode() if throttle_val else None,
        "status": status.decode() if status else None,
        "email_sent_flag": email_sent.decode() if email_sent else None,
    }


@router.delete("/alerts/debug/clear-throttle/{alert_id}", tags=["Alerts"])
async def clear_alert_throttle(
    alert_id: int,
    current_user: User = Depends(get_current_user)
):
    """Temporary: force-clear throttle key so next breach fires immediately."""
    if not redis_manager.redis_client:
        return {"error": "Redis unavailable"}
    r = redis_manager.redis_client
    deleted = await r.delete(f"alert:throttle:{alert_id}", f"alert:email_sent:{alert_id}")
    return {"alert_id": alert_id, "keys_deleted": deleted}


@router.post("/alerts/debug/send-test-email", tags=["Alerts"])
async def send_test_email(
    current_user: User = Depends(get_current_user)
):
    """Debug: fire a test alert email directly to current user's notification address(es)."""
    from models import User as UserModel
    context = {
        "alert_id": 0,
        "alert_name": "TEST ALERT — Email Delivery Check",
        "value": 42.0,
        "operator": "<",
        "threshold": 1000.0,
        "widget_title": "Test Widget",
        "dashboard_url": "http://localhost:3000",
    }
    recipient_emails = current_user.get_notification_emails()
    recipient_str = ",".join(recipient_emails) if recipient_emails else None
    print(f"[TEST_EMAIL] Sending to: {recipient_emails}")
    if not recipient_str:
        return {"success": False, "error": "No notification emails on your account", "recipients": []}
    try:
        await AlertEmailService.send_alert_email(recipient_str, context, "triggered")
        return {"success": True, "recipients": recipient_emails, "message": "Email sent — check inbox/spam"}
    except Exception as e:
        print(f"[TEST_EMAIL] FAILED: {e}")
        return {"success": False, "error": str(e), "recipients": recipient_emails}


@router.get("/widgets/{widget_id}/alerts", response_model=List[AlertResponse], tags=["Alerts"])
async def get_widget_alerts(
    widget_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """List all alerts configured for a specific widget."""
    # Verify Ownership
    stmt = (
        select(DashboardWidget)
        .options(selectinload(DashboardWidget.dashboard))
        .where(DashboardWidget.id == widget_id)
    )
    result = await db.execute(stmt)
    widget = result.scalar_one_or_none()
    
    if not widget or not widget.dashboard:
        raise HTTPException(status_code=404, detail="Widget not found")

    permission = await calculate_effective_permission(current_user, widget.dashboard, db)
    if permission is None:
        raise HTTPException(status_code=403, detail="Access denied")

    # Fetch alerts
    stmt = select(AlertDefinition).where(AlertDefinition.widget_id == widget_id)
    result = await db.execute(stmt)
    alerts = result.scalars().all()

    return alerts
