"""
Alert monitor shared state and background tasks.
"""
import asyncio
import time
from datetime import datetime
from typing import Awaitable, Callable, Optional

from sqlalchemy import select
from sqlalchemy.orm import selectinload
from sqlalchemy.ext.asyncio import AsyncSession

from config.database import db_manager
from config.settings import FRONTEND_URL
from core.websocket_manager import ws_manager
from models import AlertDefinition
from services.alert_service import sync_alert_to_redis
from services.cache import redis_manager
from services.chart_refresh import run_chart_refresh_task


# Used to wake up the Cooldown Monitor immediately when a new alert is created
alerts_refresh_signal = asyncio.Event()


async def reload_alerts_to_redis(db: AsyncSession):
    """Hydrate Redis with active alerts from SQL on startup."""
    if not redis_manager.redis_client:
        return

    try:
        result = await db.execute(
            select(AlertDefinition)
            .options(
                selectinload(AlertDefinition.owner),
                selectinload(AlertDefinition.widget)
            )
            .where(AlertDefinition.is_active == 1)
        )
        alerts = result.scalars().all()

        print(f"Hydrating {len(alerts)} active alerts into Redis...")
        for alert in alerts:
            await sync_alert_to_redis(alert)
        print("Alert hydration complete")
    except Exception as e:
        print(f"Alert hydration failed: {e}")


async def run_alert_cooldown_monitor(
    send_alert_email: Optional[Callable[[str, dict, str], Awaitable[None]]] = None
):
    """
    Event-Driven Monitor:
    1. Polls Redis every 1s for breaches.
    2. Refreshes DB list every 30s OR immediately if 'alerts_refresh_signal' is set.
    3. Manages Cooldowns (Throttling) AND Email Notification.
    """
    print("🛡️ Starting Alert Cooldown Monitor (Event-Driven)...")

    cached_alerts = []
    last_db_fetch_time = 0
    DB_REFRESH_INTERVAL = 30  # Normal polling rate

    while True:
        try:
            current_time = time.time()

            # Refresh if 30s passed OR signal flag was raised
            should_refresh = (
                (current_time - last_db_fetch_time > DB_REFRESH_INTERVAL) or
                alerts_refresh_signal.is_set()
            )

            if should_refresh:
                if alerts_refresh_signal.is_set():
                    print("⚡ Monitor received signal! Refreshing alert list instantly...")
                    alerts_refresh_signal.clear()  # Reset flag

                async with db_manager.SessionLocal() as db:
                    stmt = (
                        select(AlertDefinition)
                        .options(
                            selectinload(AlertDefinition.owner),
                            selectinload(AlertDefinition.widget)
                        )
                        .where(AlertDefinition.is_active == 1)
                    )
                    result = await db.execute(stmt)
                    cached_alerts = result.scalars().all()
                    print(f"[ALERT_MONITOR] Loaded {len(cached_alerts)} active alerts from database")

                last_db_fetch_time = current_time

            if not cached_alerts:
                await asyncio.sleep(1)
                continue

            # FAST LOGIC (Every 1s) - Only log on email events
            for alert in cached_alerts:
                # 1. Fetch latest data from Redis
                value_key = f"widget:value:{alert.widget_id}"
                current_val_str = await redis_manager.redis_client.get(value_key)

                if current_val_str is None:
                    continue

                try:
                    val = float(current_val_str)
                except ValueError:
                    continue

                # 2. Check Breach
                is_breach = False
                if alert.operator == '>' and val > alert.threshold:
                    is_breach = True
                elif alert.operator == '<' and val < alert.threshold:
                    is_breach = True
                elif alert.operator == '>=' and val >= alert.threshold:
                    is_breach = True
                elif alert.operator == '<=' and val <= alert.threshold:
                    is_breach = True
                elif alert.operator == '==' and val == alert.threshold:
                    is_breach = True

                # Debug: Log every alert check
                if alert.widget_id in [9136, 9147, 9150]:  # Your test widgets
                    print(f"[ALERT_MONITOR] Alert {alert.id}: Widget {alert.widget_id} = {val}, Threshold = {alert.threshold}, Operator = {alert.operator}, Breach = {is_breach}, send_email={alert.send_email!r}(type={type(alert.send_email).__name__})")

                # Redis Keys
                status_key = f"alert:status:{alert.id}"          # Visual (Red/Green)
                throttle_key = f"alert:throttle:{alert.id}"      # Cooldown Timer
                email_sent_key = f"alert:email_sent:{alert.id}"  # Email Sent Flag

                if is_breach:
                    # Always set status to TRIGGERED
                    await redis_manager.redis_client.set(status_key, "TRIGGERED")

                    # Check Cooldown
                    is_throttled = await redis_manager.redis_client.exists(throttle_key)
                    if alert.widget_id in [9136, 9147, 9150]:
                        throttle_ttl = await redis_manager.redis_client.ttl(throttle_key)
                        print(f"[ALERT_MONITOR] Alert {alert.id}: throttle={is_throttled} TTL={throttle_ttl}s key={throttle_key}")

                    if not is_throttled:
                        print(f"[ALERT_MONITOR] FIRE: Alert {alert.id} widget {alert.widget_id} send_email={alert.send_email} send_fn={send_alert_email is not None}")

                        # Refresh chart with fresh data before notifying so alert fires on current values
                        chart_id = alert.widget.chart_id if alert.widget else None
                        if chart_id:
                            try:
                                print(f"[ALERT_MONITOR] Alert {alert.id}: Refreshing chart {chart_id} before notification...")
                                await asyncio.wait_for(run_chart_refresh_task(chart_id), timeout=15.0)
                                fresh_str = await redis_manager.redis_client.get(f"widget:value:{alert.widget_id}")
                                if fresh_str is not None:
                                    try:
                                        fresh_val = float(fresh_str)
                                        print(f"[ALERT_MONITOR] Alert {alert.id}: Fresh value after refresh = {fresh_val} (was {val})")
                                        val = fresh_val
                                    except ValueError:
                                        pass
                            except asyncio.TimeoutError:
                                print(f"[ALERT_MONITOR] Alert {alert.id}: Chart refresh timed out, using cached value {val}")
                            except Exception as e:
                                print(f"[ALERT_MONITOR] Alert {alert.id}: Chart refresh failed ({e}), using cached value {val}")

                        # Re-evaluate breach with fresh value
                        is_breach_fresh = False
                        if alert.operator == '>' and val > alert.threshold:
                            is_breach_fresh = True
                        elif alert.operator == '<' and val < alert.threshold:
                            is_breach_fresh = True
                        elif alert.operator == '>=' and val >= alert.threshold:
                            is_breach_fresh = True
                        elif alert.operator == '<=' and val <= alert.threshold:
                            is_breach_fresh = True
                        elif alert.operator == '==' and val == alert.threshold:
                            is_breach_fresh = True

                        if not is_breach_fresh:
                            print(f"[ALERT_MONITOR] Alert {alert.id}: No longer in breach after refresh (val={val}), skipping notification")
                            await redis_manager.redis_client.set(status_key, "OK")
                            continue

                        # FIRST NOTIFICATION (Immediate) - Only log if email will be sent
                        if alert.widget_id in [9136, 9147, 9150]:
                            print(f"[ALERT_MONITOR] Alert {alert.id}: Not throttled — send_email={alert.send_email!r}, will_notify={alert.send_email == 1}")
                        if alert.send_email == 1:
                            print(
                                f"🔔 Alert {alert.id} ({alert.alert_name}): Breach detected | Val: {val} {alert.operator} {alert.threshold}"
                            )

                        payload = {
                            "type": "ALERT_TRIGGERED",
                            "alert_id": alert.id,
                            "alert_name": alert.alert_name,
                            "value": val,
                            "threshold": alert.threshold,
                            "operator": alert.operator,
                            "message": f"{alert.alert_name}: {val} {alert.operator} {alert.threshold}",
                            "timestamp": datetime.now().isoformat()
                        }
                        await ws_manager.send_alert(alert.user_id, payload)

                        # Set Cooldown (Silence for X seconds)
                        await redis_manager.redis_client.setex(throttle_key, alert.cooldown_seconds, "active")

                        # Send Email (If enabled)
                        if alert.send_email == 1 and send_alert_email:
                            context = {
                                "alert_id": alert.id,
                                "alert_name": alert.alert_name,
                                "value": round(val, 2),
                                "operator": alert.operator,
                                "threshold": alert.threshold,
                                "widget_title": alert.widget.title if alert.widget else "Unknown",
                                "dashboard_url": (
                                    f"{FRONTEND_URL}/dashboard/{alert.widget.dashboard_id}"
                                    if alert.widget else FRONTEND_URL
                                )
                            }

                            # Get all recipients (owner + additional)
                            recipient_emails = alert.get_all_recipient_emails()
                            print(f"[ALERT_MONITOR] Alert {alert.id}: Attempting email to recipients={recipient_emails}")
                            recipient_email_str = ",".join(recipient_emails) if recipient_emails else None

                            if recipient_email_str:
                                try:
                                    await send_alert_email(recipient_email_str, context, "triggered")
                                    # Mark as "Active Incident" for recovery logic
                                    await redis_manager.redis_client.set(email_sent_key, "1")
                                    print(f"✅ Alert {alert.id}: Email sent to {len(recipient_emails)} recipient(s): {recipient_emails}")
                                except Exception as e:
                                    print(f"❌ Alert {alert.id}: Email failed - {e}")
                            else:
                                print(f"[ALERT_MONITOR] Alert {alert.id}: No recipient emails found — owner={alert.owner.email if alert.owner else None}")

                else:
                    # RECOVERY
                    prev_status = await redis_manager.redis_client.get(status_key)
                    if prev_status and prev_status.decode('utf-8') == "TRIGGERED":
                        # Clear Red Light
                        await redis_manager.redis_client.set(status_key, "OK")
                        # Kill Cooldown immediately so next breach is instant
                        await redis_manager.redis_client.delete(throttle_key)

                        msg = f"✅ Alert {alert.id} ({alert.alert_name}): RESOLVED | Val: {val}"
                        print(msg)

                        # Notify Resolution
                        payload = {
                            "type": "ALERT_RESOLVED",
                            "alert_id": alert.id,
                            "alert_name": alert.alert_name,
                            "value": val,
                            "message": "Metric returned to normal levels.",
                            "timestamp": datetime.now().isoformat()
                        }
                        await ws_manager.send_alert(alert.user_id, payload)

                        email_was_sent = await redis_manager.redis_client.get(email_sent_key)
                        if alert.send_email == 1 and email_was_sent and send_alert_email:
                            context = {
                                "alert_id": alert.id,
                                "alert_name": alert.alert_name,
                                "value": round(val, 2),
                                "operator": alert.operator,
                                "threshold": alert.threshold,
                                "widget_title": alert.widget.title if alert.widget else "Unknown",
                                "dashboard_url": (
                                    f"{FRONTEND_URL}/dashboard/{alert.widget.dashboard_id}"
                                    if alert.widget else FRONTEND_URL
                                )
                            }

                            # Get all recipients (owner + additional)
                            recipient_emails = alert.get_all_recipient_emails()
                            recipient_email_str = ",".join(recipient_emails) if recipient_emails else None

                            if recipient_email_str:
                                try:
                                    await send_alert_email(recipient_email_str, context, "resolved")
                                    print(f"✅ Alert {alert.id}: Resolution email sent to {len(recipient_emails)} recipient(s)")
                                except Exception as e:
                                    print(f"❌ Alert {alert.id}: Resolution email failed - {e}")

                            await redis_manager.redis_client.delete(email_sent_key)

                    else:
                        pass

                # End of Alert Loop

            # Ensure consistent 1s polling rate
            await asyncio.sleep(1)

        except asyncio.CancelledError:
            print("🛑 Alert Monitor task cancelled.")
            break
        except Exception as e:
            print(f"Monitor Error: {e}")
            await asyncio.sleep(5)  # Backoff on error
