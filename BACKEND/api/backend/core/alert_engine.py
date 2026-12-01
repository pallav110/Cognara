"""
Alert Evaluation Engine for real-time alerting.
Listens to Redis Pub/Sub for data updates, evaluates thresholds,
and pushes alerts via WebSockets and email.
"""
import asyncio
from datetime import datetime
from typing import TYPE_CHECKING

import redis.asyncio as redis

from config.settings import (
    CACHE_PREFIX_WIDGET_VALUE,
    CACHE_PREFIX_ALERT_CONFIG,
    CACHE_PREFIX_ALERT_STATUS,
    CACHE_PREFIX_ALERT_THROTTLE,
    CACHE_PREFIX_ALERT_EMAIL_SENT,
    REDIS_CHANNEL_ALERT_TRIGGER,
    FRONTEND_URL
)
from services.cache import redis_manager
from core.websocket_manager import WebSocketConnectionManager

if TYPE_CHECKING:
    pass  # For future type hints


class AlertEvaluationEngine:
    """
    Background worker that listens for data updates on Redis Pub/Sub,
    evaluates thresholds, and pushes alerts via WebSockets.
    """
    def __init__(self, redis_client: redis.Redis, ws_manager: WebSocketConnectionManager):
        self.redis = redis_manager.redis_client
        self.ws_manager = ws_manager
        self.pubsub = None
        self.is_running = False

    async def start(self):
        """Start the Redis Pub/Sub listener loop."""
        if not self.redis:
            print("Redis client not available - cannot start AlertEvaluationEngine")
            return
        
        self.is_running = True
        self.pubsub = self.redis.pubsub()
        await self.pubsub.subscribe(REDIS_CHANNEL_ALERT_TRIGGER)
        print("AlertEvaluationEngine started and listening for alerts...")

        try:
            async for message in self.pubsub.listen():
                if not self.is_running:
                    break

                if message['type'] == 'message':
                    try:
                        widget_id = int(message['data'])
                        asyncio.create_task(self.evaluate_widget(widget_id))
                    
                    except (ValueError, TypeError) as e:
                        print(f"Alert Engine: Invalid message format: {e}")
                    except Exception as e:
                        print(f"Alert Engine: Error processing message: {e}")
        except Exception as e:
            print(f"Alert Engine: Listener crashed: {e}")

    async def stop(self):
        self.is_running = False
        if self.pubsub:
            await self.pubsub.unsubscribe()
            await self.pubsub.close()
        print("AlertEvaluationEngine stopped.")

    async def evaluate_widget(self, widget_id: int):
        """
        1. Fetches current value from Redis.
        2. Fetches linked alerts.
        3. Evaluates logic & Cooldown.
        4. Notifies user.
        """
        # 1. Get current value (Materialized View)
        val_key = f"{CACHE_PREFIX_WIDGET_VALUE}{widget_id}"
        current_val_str = await self.redis.get(val_key)

        if current_val_str is None:
            return
        
        try:
            current_value = float(current_val_str)
        except ValueError:
            return
        
        # 2. Get all alerts configured for this widget
        alert_ids = await self.redis.smembers(f"widget:alerts:{widget_id}")

        if not alert_ids:
            return
        
        for alert_id in alert_ids:
            await self.process_single_alert(int(alert_id), current_value, widget_id)
        
    async def process_single_alert(self, alert_id: int, current_value: float, widget_id: int):
        """
        Evaluates an alert against the current metric value.
        Handles both WebSocket notifications (throttled) and Email notifications (one-shot).
        """
        # 1. Fetch Configuration
        config_key = f"{CACHE_PREFIX_ALERT_CONFIG}{alert_id}"
        config = await self.redis.hgetall(config_key)

        if not config:
            # Stale ID in set, cleanup
            await self.redis.srem(f"widget:alerts:{widget_id}", alert_id)
            return
        
        # Helper to handle bytes decoding
        def decode(val): 
            return val.decode('utf-8') if isinstance(val, bytes) else str(val)

        try:
            threshold = float(decode(config['threshold']))
            operator = decode(config['operator'])
            user_id = int(decode(config['user_id']))
            cooldown = int(decode(config['cooldown']))
            alert_name = decode(config.get(b'alert_name', config.get('alert_name', 'Alert')))
            send_email = int(decode(config.get(b'send_email', config.get('send_email', '0'))))
            owner_email = decode(config.get(b'owner_email', config.get('owner_email', '')))
            widget_title = decode(config.get(b'widget_title', config.get('widget_title', 'Unknown Widget')))
            dashboard_id = decode(config.get(b'dashboard_id', config.get('dashboard_id', '')))
        except (KeyError, ValueError) as e:
            print(f"Alert Config Error: {e}")
            return 

        # 2. Logic Evaluation
        is_breach = False
        if operator == '>' and current_value > threshold: is_breach = True
        elif operator == '<' and current_value < threshold: is_breach = True
        elif operator == '>=' and current_value >= threshold: is_breach = True
        elif operator == '<=' and current_value <= threshold: is_breach = True
        elif operator == '==' and current_value == threshold: is_breach = True

        # 3. Define Redis Keys
        status_key = f"{CACHE_PREFIX_ALERT_STATUS}{alert_id}"
        throttle_key = f"{CACHE_PREFIX_ALERT_THROTTLE}{alert_id}"
        email_sent_key = f"{CACHE_PREFIX_ALERT_EMAIL_SENT}{alert_id}"
        
        prev_state_bytes = await self.redis.get(status_key)
        prev_state = decode(prev_state_bytes) if prev_state_bytes else "OK"
        email_already_sent = await self.redis.exists(email_sent_key)

        # 4. Prepare Context
        context = {
            "alert_name": alert_name,
            "value": round(current_value, 2),
            "operator": operator,
            "threshold": threshold,
            "widget_title": widget_title,
            "dashboard_url": f"{FRONTEND_URL}/dashboards/{dashboard_id}" if dashboard_id else FRONTEND_URL
        }

        # LOGIC BRANCH 1: ALERT IS TRIGGERING
        if is_breach:
            # A. Update Status
            await self.redis.set(status_key, "TRIGGERED")

            # B. WebSocket Notification (Throttled)
            # Send if no throttle key exists
            is_throttled = await self.redis.exists(throttle_key)
            if not is_throttled:
                print(f"WebSocket Alert: Widget {widget_id} | Val {current_value}")
                
                payload = {
                    "type": "ALERT_TRIGGERED",
                    "alert_id": alert_id,
                    "widget_id": widget_id,
                    "value": current_value,
                    "threshold": threshold,
                    "operator": operator,
                    "message": f"{alert_name}: {current_value} {operator} {threshold}",
                    "timestamp": datetime.now().isoformat()
                }
                await self.ws_manager.send_alert(user_id, payload)
                
                # Reset Throttle (Expires in 'cooldown' seconds)
                await self.redis.setex(throttle_key, cooldown, "1")

            # C. Email Notification (State-Based / One-Shot)
            # Send ONLY if email is enabled AND we haven't sent one for this cycle yet
            if send_email == 1 and not email_already_sent:
                print(f"Sending Trigger Email for Alert {alert_id} to {owner_email}")
                
                # Late import to avoid circular dependency
                from services.email import AlertEmailService
                
                # Fire-and-forget task (don't await, so we don't block the loop)
                asyncio.create_task(
                    AlertEmailService.send_alert_email(owner_email, context, alert_type="triggered")
                )
                
                # Set Flag: Mark email as sent (NO TTL - persists until resolved)
                await self.redis.set(email_sent_key, "1")

        # LOGIC BRANCH 2: ALERT IS RESOLVED
        elif not is_breach and prev_state == "TRIGGERED":
            # A. Update Status
            print(f"Alert Resolved: Widget {widget_id}")
            await self.redis.set(status_key, "OK")
            
            # B. Cleanup Throttle (Allow immediate re-alerting if it spikes again)
            await self.redis.delete(throttle_key)

            # C. Notify WebSocket of Resolution
            payload = {
                "type": "ALERT_RESOLVED",
                "alert_id": alert_id,
                "widget_id": widget_id,
                "value": current_value,
                "message": "Metric returned to normal levels.",
                "timestamp": datetime.now().isoformat()
            }
            await self.ws_manager.send_alert(user_id, payload)

            # D. Resolution Email
            # Send ONLY if we previously sent a trigger email
            if send_email == 1 and email_already_sent:
                print(f"Sending Resolution Email for Alert {alert_id}")
                
                # Late import to avoid circular dependency
                from services.email import AlertEmailService
                
                asyncio.create_task(
                    AlertEmailService.send_alert_email(owner_email, context, alert_type="resolved")
                )
                
                # Remove Flag: Allows the next breach to trigger a new email
                await self.redis.delete(email_sent_key)


# Global Instance (initialized in main.py lifespan)
alert_engine = None
