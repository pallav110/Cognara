"""
WebSocket connection manager for real-time notifications.
Manages active WebSocket connections mapped by user ID.
"""
import asyncio
from typing import Dict, List

from fastapi import WebSocket, WebSocketDisconnect


class WebSocketConnectionManager:
    """
    Manages active WebSocket connections for real-time alerting.
    Maps user_id -> List[WebSocket] to support multiple tabs per user.
    """
    def __init__(self):
        self.active_connections: Dict[int, List[WebSocket]] = {}
        self.lock = asyncio.Lock()

    async def connect(self, user_id: int, websocket: WebSocket):
        """Accepts a new WebSocket connection and registers it to the user."""
        async with self.lock:
            if user_id not in self.active_connections:
                self.active_connections[user_id] = []
            self.active_connections[user_id].append(websocket)
            print(f"WebSocket connected for user {user_id}. Total connections: {len(self.active_connections[user_id])}")
        
    async def disconnect(self, user_id: int, websocket: WebSocket):
        """Removes a connection when the client disconnects."""
        async with self.lock:
            if user_id in self.active_connections:
                if websocket in self.active_connections[user_id]:
                    self.active_connections[user_id].remove(websocket)
                
                # Clean up empty lists to free memory
                if not self.active_connections[user_id]:
                    del self.active_connections[user_id]
                    print(f"All WebSocket connections closed for user {user_id}")
    
    async def send_alert(self, user_id: int, message: dict):
        """
        Sends a JSON alert to all active connections for a specific user.
        Handles stale connections automatically.
        """
        # Quick check without lock for performance
        if user_id not in self.active_connections:
            return

        async with self.lock:
            # Iterate over a copy to allow safe modification if we need to remove dead sockets
            connections = self.active_connections.get(user_id, [])[:]

            for websocket in connections:
                try:
                    await websocket.send_json(message)
                except (RuntimeError, WebSocketDisconnect):
                    if user_id in self.active_connections:
                        if websocket in self.active_connections[user_id]:
                            self.active_connections[user_id].remove(websocket)
                except Exception as e:
                    print(f"Error sending alert to user {user_id}: {e}")


# Global instance
ws_manager = WebSocketConnectionManager()


# =============================================================================
# Feedback regeneration broadcast channel
# =============================================================================
# The Celery worker (or inline asyncio task in dev) updates feedback rows in
# MySQL during the regeneration job. The admin queue UI subscribes to this
# Redis channel via the per-user WebSocket and refetches the affected row.
#
# Channel naming: feedback_regen:{company_code}
# Message shape (JSON):
#   {
#       "feedback_id": int,
#       "status": "running" | "done" | "failed",
#       "candidate_count": int | None,
#       "error": str | None,
#   }
# =============================================================================

import json as _json
import logging as _logging

_log = _logging.getLogger("websocket_manager.feedback_regen")


def _feedback_regen_channel(company_code: str) -> str:
    return f"feedback_regen:{company_code}"


async def publish_feedback_regen_status(
    company_code: str,
    feedback_id: int,
    status: str,
    *,
    candidates=None,
    error=None,
) -> None:
    """Publish a status update for a feedback regeneration job.

    Best-effort: failures (no Redis, encoding errors) are logged and swallowed.
    The handler is permitted to call this with `candidates` or `error` set to None.
    """
    try:
        from services.cache import redis_manager
    except Exception as exc:  # noqa: BLE001
        _log.warning("publish_feedback_regen_status: cache import failed: %s", exc)
        return

    redis_client = getattr(redis_manager, "redis_client", None)
    if redis_client is None:
        return

    payload = {
        "feedback_id": int(feedback_id),
        "status": status,
        "candidate_count": (len(candidates) if isinstance(candidates, list) else None),
    }
    if error:
        payload["error"] = str(error)[:500]

    try:
        await redis_client.publish(_feedback_regen_channel(company_code), _json.dumps(payload))
    except Exception as exc:  # noqa: BLE001
        _log.warning("publish_feedback_regen_status failed: %s", exc)
