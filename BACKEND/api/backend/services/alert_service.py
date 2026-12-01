from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from sqlalchemy.orm import selectinload
from typing import List, Optional

from config.settings import (
    CACHE_PREFIX_ALERT_CONFIG,
    CACHE_PREFIX_ALERT_STATUS,
    CACHE_PREFIX_ALERT_THROTTLE
)
from models import AlertDefinition, DashboardWidget
from services.cache import redis_manager

async def sync_alert_to_redis(alert: AlertDefinition):
    """Syncs alert configuration to Redis"""
    redis_client = redis_manager.redis_client
    if not redis_client:
        return

    # 1. Calculate Effective Emails (comma-separated for Redis)
    # Use the new method that combines owner + additional recipients
    recipient_emails = alert.get_all_recipient_emails()
    owner_emails = ",".join(recipient_emails) if recipient_emails else ""

    # 2. Extract Widget Metadata
    widget_title = "Unknown Widget"
    dashboard_id = ""
    if alert.widget:
        widget_title = alert.widget.title
        dashboard_id = str(alert.widget.dashboard_id)
        
    key = f"{CACHE_PREFIX_ALERT_CONFIG}{alert.id}"
    data = {
        "id": alert.id,
        "widget_id": alert.widget_id,
        "user_id": alert.user_id,
        "operator": alert.operator,
        "threshold": alert.threshold,
        "cooldown": alert.cooldown_seconds,
        "alert_name": alert.alert_name or "Unnamed Alert",
        "owner_email": owner_emails,
        "send_email": str(alert.send_email), # "1" or "0"
        "widget_title": widget_title,
        "dashboard_id": dashboard_id
    }
    
    await redis_client.hset(key, mapping=data)

    # Add alert ID to widget's alert set
    await redis_client.sadd(f"widget:alerts:{alert.widget_id}", alert.id)
    print(f"Synced Alert {alert.id} to Redis | Emails: {owner_emails}, Send: {alert.send_email}")

async def remove_alert_from_redis(alert_id: int):
    """Removes alert configuration and status from Redis."""
    redis_client = redis_manager.redis_client
    if not redis_client:
        return
    
    keys_to_delete = [
        f"{CACHE_PREFIX_ALERT_CONFIG}{alert_id}",           # Config Hash
        f"{CACHE_PREFIX_ALERT_STATUS}{alert_id}",           # Status String               
        f"{CACHE_PREFIX_ALERT_THROTTLE}{alert_id}",         # WebSocket Cooldown
        f"alert:email_sent:{alert_id}"                      # Email "One-Shot" Flag
    ]

    await redis_client.delete(*keys_to_delete)

async def resync_user_alerts(user_id: int, db: AsyncSession):
    """
    Refreshes all alerts for a specific user. 
    """
    print(f"Resyncing alerts for User {user_id}...")
    try:
        # Fetch all active alerts for this user, eager loading owner and widget
        stmt = (
            select(AlertDefinition)
            .options(
                selectinload(AlertDefinition.owner),
                selectinload(AlertDefinition.widget)
            )
            .where(
                AlertDefinition.user_id == user_id,
                AlertDefinition.is_active == 1
            )
        )
        result = await db.execute(stmt)
        alerts = result.scalars().all()
        
        for alert in alerts:
            await sync_alert_to_redis(alert)
            
        print(f"✅ Resynced {len(alerts)} alerts for User {user_id}")
    except Exception as e:
        print(f"⚠️ Failed to resync user alerts: {e}")
