"""
Audit Service - Centralized audit logging mechanism.

This service handles all audit log creation and management. It:
1. Captures before/after state changes
2. Detects which fields actually changed
3. Stores only meaningful changes (excluding unchanged fields)
4. Executes asynchronously to not block main request flow
5. Handles failures gracefully without affecting main operations

Integration Pattern:
Services call audit_service functions AFTER their main operation succeeds.
This ensures we're logging actual state changes, not attempted changes.

Example:
    # In a service method after successful update:
    await audit_service.log_action(
        user_id=current_user.id,
        action_type="UPDATE",
        resource_type="dashboard",
        resource_id=dashboard.id,
        before_state={"name": "Old Name"},
        after_state={"name": "New Name"},
        module_name="dashboards"
    )
"""

import json
from typing import Dict, Optional, Any
from datetime import datetime, timezone
import logging

try:
    from sqlalchemy import insert
except Exception:  # pragma: no cover
    def insert(x):
        return x

try:
    from models import AuditLog
except Exception:  # pragma: no cover
    AuditLog = None

try:
    from config.database import db_manager
except Exception:  # pragma: no cover
    db_manager = None


logger = logging.getLogger(__name__)


# Action type constants
ACTION_CREATE = "CREATE"
ACTION_UPDATE = "UPDATE"
ACTION_DELETE = "DELETE"

# Resource type constants
RESOURCE_DASHBOARD = "dashboard"
RESOURCE_WIDGET = "widget"
RESOURCE_CHART = "chart"
RESOURCE_REPORT = "report"

# Module name constants
MODULE_DASHBOARDS = "dashboards"
MODULE_WIDGETS = "widgets"
MODULE_CHARTS = "charts"
MODULE_REPORTS = "reports"

# Operation status constants
STATUS_SUCCESS = "SUCCESS"
STATUS_FAILURE = "FAILURE"


class AuditService:
    """
    Service for creating and managing audit log entries.
    
    Responsible for:
    - Capturing state changes
    - Detecting which fields changed
    - Storing only meaningful changes
    - Asynchronous execution (via background tasks)
    """
    
    @staticmethod
    def detect_changes(before_state: Dict[str, Any], after_state: Dict[str, Any]) -> Dict[str, Any]:
        """
        Compare before and after states and return only fields that changed.
        
        Returns a dict with only the fields that have different values:
        {
            "field_name": {
                "before": old_value,
                "after": new_value
            },
            ...
        }
        
        This ensures we don't log unchanged fields, reducing noise and storage.
        
        Args:
            before_state: Dictionary of entity state before change
            after_state: Dictionary of entity state after change
        
        Returns:
            Dictionary containing only changed fields
        """
        changes = {}
        
        if not before_state:
            before_state = {}
        if not after_state:
            after_state = {}
        
        # Check for fields that changed
        all_keys = set(before_state.keys()) | set(after_state.keys())
        
        for key in all_keys:
            before_val = before_state.get(key)
            after_val = after_state.get(key)
            
            # Only record if values differ
            if before_val != after_val:
                changes[key] = {
                    "before": before_val,
                    "after": after_val
                }
        
        return changes

    @staticmethod
    def _validate_action(action_type: str) -> bool:
        """Return True if action_type is a supported audit action."""
        return action_type in [ACTION_CREATE, ACTION_UPDATE, ACTION_DELETE]
    
    @staticmethod
    async def log_action(
        user_id: Optional[int],
        action_type: str,
        resource_type: str,
        resource_id: int,
        module_name: str,
        before_state: Optional[Dict[str, Any]] = None,
        after_state: Optional[Dict[str, Any]] = None,
        request_metadata: Optional[Dict[str, Any]] = None,
        error_message: Optional[str] = None
    ) -> Optional[int]:
        """
        MAIN ENTRY POINT FOR AUDIT LOGGING
        ====================================
        
        Create an audit log entry for tracking user actions (CREATE/UPDATE/DELETE).
        
        This is the core function that records all user-driven changes to the system.
        Call this AFTER your service completes a successful operation.
        
        EXECUTION:
        - This function is ASYNCHRONOUS (does not block main request)
        - Should be called via background tasks (Celery, etc.)
        - Failures in logging are silently caught (won't break main operation)
        
        WHAT IT DOES:
        1. Validates the action_type and resource_type
        2. Determines success/failure based on error_message
        3. Stores appropriate state based on action type:
           - CREATE:  stores only AFTER state (what was created)
           - UPDATE:  stores both BEFORE and AFTER (what changed)
           - DELETE:  stores only BEFORE state (what was deleted)
        4. Creates database entry with all metadata
        5. Returns the audit log entry ID
        
        BEHAVIOR BY ACTION TYPE:
        - CREATE:  Log captures what was created (after_state only)
        - UPDATE:  Log captures what changed (before_state → after_state)
        - DELETE:  Log captures what was deleted (before_state only)
        
        IMPORTANT FIELDS:
        - before_state: Dict of entity fields before change (for UPDATE/DELETE)
        - after_state:  Dict of entity fields after change (for CREATE/UPDATE)
        - request_metadata: Contextual data like IP address, request_id
        - error_message: If operation failed, what went wrong
        
        Args:
            user_id: ID of the user who performed this action (nullable)
            action_type: One of: "CREATE", "UPDATE", "DELETE"
            resource_type: One of: "dashboard", "widget", "chart", "report"
            resource_id: Unique ID of the affected resource/entity
            module_name: Module that owns this resource (dashboards, widgets, charts, reports)
            before_state: Dict of entity state BEFORE change (optional)
                         Required for UPDATE and DELETE actions
                         Example: {"name": "Old Name", "description": "Old Desc"}
            after_state: Dict of entity state AFTER change (optional)
                        Required for CREATE and UPDATE actions
                        Example: {"name": "New Name", "description": "New Desc"}
            request_metadata: Dict of contextual data (optional)
                             Example: {"ip_address": "192.168.1.1", "request_id": "req-123"}
            error_message: If operation FAILED, the error message (optional)
                          Example: "Dashboard not found" or "Permission denied"
        
        Returns:
            ID of created audit log entry (Integer), or None if creation failed
            
        Example Usage:
            await audit_service.log_action(
                user_id=user.id,
                action_type="UPDATE",
                resource_type="dashboard",
                resource_id=dashboard.id,
                module_name="dashboards",
                before_state={"name": "April Dashboard", "description": "Q2 Sales"},
                after_state={"name": "May Dashboard", "description": "Q2 Sales"},
            )
        """
        try:
            logger.info(
                "AuditService.log_action called: %s %s#%s by user#%s",
                action_type, resource_type, resource_id, user_id,
            )

            if action_type not in [ACTION_CREATE, ACTION_UPDATE, ACTION_DELETE]:
                logger.warning(f"Invalid action_type: {action_type}")
                return None

            operation_status = STATUS_FAILURE if error_message else STATUS_SUCCESS

            stored_before_state = None
            stored_after_state = None

            if action_type == ACTION_CREATE:
                stored_after_state = after_state or {}

            elif action_type == ACTION_UPDATE:
                changes = AuditService.detect_changes(before_state or {}, after_state or {})
                if not changes:
                    logger.info(
                        "AuditService.log_action: no changes detected for %s#%s",
                        resource_type, resource_id,
                    )
                    return None
                stored_before_state = {k: v["before"] for k, v in changes.items()}
                stored_after_state = {k: v["after"] for k, v in changes.items()}

            elif action_type == ACTION_DELETE:
                stored_before_state = before_state or {}

            audit_log_data = {
                "user_id": user_id,
                "action_type": action_type,
                "resource_type": resource_type,
                "resource_id": resource_id,
                "timestamp": datetime.now(timezone.utc),
                "before_state": json.dumps(stored_before_state) if stored_before_state else None,
                "after_state": json.dumps(stored_after_state) if stored_after_state else None,
                "module_name": module_name,
                "operation_status": operation_status,
                "error_message": error_message,
                "request_metadata": json.dumps(request_metadata) if request_metadata else None,
                "created_at": datetime.now(timezone.utc)
            }

            # Open a fresh session — background tasks run after the request session closes
            async with db_manager.SessionLocal() as session:
                stmt = insert(AuditLog).values(**audit_log_data)
                result = await session.execute(stmt)
                await session.commit()

            logger.info(
                "Audit log created: %s on %s#%s by user#%s (status: %s)",
                action_type, resource_type, resource_id, user_id, operation_status,
            )

            return result.inserted_primary_key[0]

        except Exception as e:
            logger.error(f"Failed to create audit log: {str(e)}", exc_info=True)
            return None


# Singleton instance
audit_service = AuditService()


# ============================================================================
# Helper functions for common audit tasks
# ============================================================================

async def log_dashboard_created(
    user_id: int,
    dashboard_id: int,
    dashboard_data: Dict[str, Any],
    request_metadata: Optional[Dict[str, Any]] = None
) -> Optional[int]:
    return await audit_service.log_action(
        user_id=user_id, action_type=ACTION_CREATE,
        resource_type=RESOURCE_DASHBOARD, resource_id=dashboard_id,
        module_name=MODULE_DASHBOARDS, after_state=dashboard_data,
        request_metadata=request_metadata
    )


async def log_dashboard_updated(
    user_id: int,
    dashboard_id: int,
    before_state: Dict[str, Any],
    after_state: Dict[str, Any],
    request_metadata: Optional[Dict[str, Any]] = None
) -> Optional[int]:
    return await audit_service.log_action(
        user_id=user_id, action_type=ACTION_UPDATE,
        resource_type=RESOURCE_DASHBOARD, resource_id=dashboard_id,
        module_name=MODULE_DASHBOARDS, before_state=before_state,
        after_state=after_state, request_metadata=request_metadata
    )


async def log_dashboard_deleted(
    user_id: int,
    dashboard_id: int,
    dashboard_data: Dict[str, Any],
    request_metadata: Optional[Dict[str, Any]] = None
) -> Optional[int]:
    return await audit_service.log_action(
        user_id=user_id, action_type=ACTION_DELETE,
        resource_type=RESOURCE_DASHBOARD, resource_id=dashboard_id,
        module_name=MODULE_DASHBOARDS, before_state=dashboard_data,
        request_metadata=request_metadata
    )


async def log_widget_created(
    user_id: int,
    widget_id: int,
    widget_data: Dict[str, Any],
    request_metadata: Optional[Dict[str, Any]] = None
) -> Optional[int]:
    return await audit_service.log_action(
        user_id=user_id, action_type=ACTION_CREATE,
        resource_type=RESOURCE_WIDGET, resource_id=widget_id,
        module_name=MODULE_WIDGETS, after_state=widget_data,
        request_metadata=request_metadata
    )


async def log_widget_updated(
    user_id: int,
    widget_id: int,
    before_state: Dict[str, Any],
    after_state: Dict[str, Any],
    request_metadata: Optional[Dict[str, Any]] = None
) -> Optional[int]:
    return await audit_service.log_action(
        user_id=user_id, action_type=ACTION_UPDATE,
        resource_type=RESOURCE_WIDGET, resource_id=widget_id,
        module_name=MODULE_WIDGETS, before_state=before_state,
        after_state=after_state, request_metadata=request_metadata
    )


async def log_widget_deleted(
    user_id: int,
    widget_id: int,
    widget_data: Dict[str, Any],
    request_metadata: Optional[Dict[str, Any]] = None
) -> Optional[int]:
    return await audit_service.log_action(
        user_id=user_id, action_type=ACTION_DELETE,
        resource_type=RESOURCE_WIDGET, resource_id=widget_id,
        module_name=MODULE_WIDGETS, before_state=widget_data,
        request_metadata=request_metadata
    )


async def log_chart_created(
    user_id: int,
    chart_id: int,
    chart_data: Dict[str, Any],
    request_metadata: Optional[Dict[str, Any]] = None
) -> Optional[int]:
    return await audit_service.log_action(
        user_id=user_id, action_type=ACTION_CREATE,
        resource_type=RESOURCE_CHART, resource_id=chart_id,
        module_name=MODULE_CHARTS, after_state=chart_data,
        request_metadata=request_metadata
    )


async def log_chart_updated(
    user_id: int,
    chart_id: int,
    before_state: Dict[str, Any],
    after_state: Dict[str, Any],
    request_metadata: Optional[Dict[str, Any]] = None
) -> Optional[int]:
    return await audit_service.log_action(
        user_id=user_id, action_type=ACTION_UPDATE,
        resource_type=RESOURCE_CHART, resource_id=chart_id,
        module_name=MODULE_CHARTS, before_state=before_state,
        after_state=after_state, request_metadata=request_metadata
    )


async def log_chart_deleted(
    user_id: int,
    chart_id: int,
    chart_data: Dict[str, Any],
    request_metadata: Optional[Dict[str, Any]] = None
) -> Optional[int]:
    return await audit_service.log_action(
        user_id=user_id, action_type=ACTION_DELETE,
        resource_type=RESOURCE_CHART, resource_id=chart_id,
        module_name=MODULE_CHARTS, before_state=chart_data,
        request_metadata=request_metadata
    )


async def log_report_created(
    user_id: int,
    report_id: int,
    report_data: Dict[str, Any],
    request_metadata: Optional[Dict[str, Any]] = None
) -> Optional[int]:
    return await audit_service.log_action(
        user_id=user_id, action_type=ACTION_CREATE,
        resource_type=RESOURCE_REPORT, resource_id=report_id,
        module_name=MODULE_REPORTS, after_state=report_data,
        request_metadata=request_metadata
    )


async def log_report_updated(
    user_id: int,
    report_id: int,
    before_state: Dict[str, Any],
    after_state: Dict[str, Any],
    request_metadata: Optional[Dict[str, Any]] = None
) -> Optional[int]:
    return await audit_service.log_action(
        user_id=user_id, action_type=ACTION_UPDATE,
        resource_type=RESOURCE_REPORT, resource_id=report_id,
        module_name=MODULE_REPORTS, before_state=before_state,
        after_state=after_state, request_metadata=request_metadata
    )


async def log_report_deleted(
    user_id: int,
    report_id: int,
    report_data: Dict[str, Any],
    request_metadata: Optional[Dict[str, Any]] = None
) -> Optional[int]:
    return await audit_service.log_action(
        user_id=user_id, action_type=ACTION_DELETE,
        resource_type=RESOURCE_REPORT, resource_id=report_id,
        module_name=MODULE_REPORTS, before_state=report_data,
        request_metadata=request_metadata
    )
