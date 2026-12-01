"""
Request Lifecycle Logger

Tracks the full lifecycle of an HTTP request — auth timing, agent node
execution, and overall request duration — and persists it to the DB.

Usage
-----
The middleware in main.py creates a LifecycleContext and stores it via
set_lifecycle(), which uses a contextvars.ContextVar so the context
propagates transparently through the async call chain without needing
explicit parameter threading.

Any code in the request path can call get_lifecycle() to retrieve the
current context and add events.
"""

import asyncio
import contextvars
import json
import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, AsyncGenerator, Dict, List, Optional

_log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# ContextVar — propagated automatically through the async call chain
# ---------------------------------------------------------------------------
_lifecycle_ctx: contextvars.ContextVar[Optional["LifecycleContext"]] = (
    contextvars.ContextVar("_lifecycle_ctx", default=None)
)


def get_lifecycle() -> Optional["LifecycleContext"]:
    return _lifecycle_ctx.get()


def set_lifecycle(ctx: "LifecycleContext") -> None:
    _lifecycle_ctx.set(ctx)


# ---------------------------------------------------------------------------
# Per-node field capture config:
#   "input"  — fields to capture from the LangGraph state passed INTO the node
#   "output" — fields to capture from the partial-update dict the node returns
# ---------------------------------------------------------------------------
NODE_CAPTURE: Dict[str, Dict[str, List[str]]] = {
    "intent_analyzer": {
        "input":  ["query"],
        "output": ["intent_classification", "structured_intent", "follow_up_type"],
    },
    "clarification_agent": {
        "input":  ["query", "structured_intent"],
        "output": ["clarification_questions", "clarification_answers"],
    },
    "planner": {
        "input":  ["query", "structured_intent", "grounded_tables"],
        "output": ["dynamic_plan"],
    },
    "table_grounder": {
        "input":  ["query", "dynamic_plan"],
        "output": ["grounded_tables"],
    },
    "plan_generator": {
        "input":  ["query", "structured_intent"],
        "output": ["plan"],
    },
    "plan_approval_agent": {
        "input":  ["plan"],
        "output": ["plan_approved"],
    },
    "dynamic_executor": {
        "input":  ["dynamic_plan", "current_step_index"],
        "output": ["executed_steps", "current_step_index"],
    },
    "reflector": {
        "input":  ["dynamic_plan", "executed_steps"],
        "output": ["reflector_decision"],
    },
    "context_assembler": {
        "input":  ["dynamic_plan"],
        "output": [],
    },
    "sql_decomposer": {
        "input":  ["dynamic_plan", "grounded_tables"],
        "output": ["sql_blueprint"],
    },
    "sql_generator": {
        "input":  ["dynamic_plan", "grounded_tables", "sql_dialect"],
        "output": ["generated_sql"],
    },
    "sql_modifier": {
        "input":  ["query", "generated_sql"],
        "output": ["generated_sql"],
    },
    "validator": {
        "input":  ["generated_sql"],
        "output": ["validation_status", "validation_error"],
    },
    "response_synthesizer": {
        "input":  ["generated_sql"],
        "output": ["final_response"],
    },
    "meta_responder": {
        "input":  ["query"],
        "output": ["final_response"],
    },
    "learning_classifier": {
        "input":  ["query"],
        "output": ["is_learning", "learning_type"],
    },
    "learning_responder": {
        "input":  ["query"],
        "output": ["final_response"],
    },
}


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------

@dataclass
class LifecycleEvent:
    event_type: str    # "auth" | "agent_node" | "error"
    stage_name: str    # e.g. "jwt_verification", "intent_analyzer"
    start_time: datetime
    end_time: Optional[datetime] = None
    duration_ms: Optional[float] = None
    input_data: Optional[Dict[str, Any]] = None
    output_data: Optional[Dict[str, Any]] = None
    status: str = "success"
    error_message: Optional[str] = None
    sequence_order: int = 0


@dataclass
class LifecycleContext:
    request_id: str
    endpoint: str
    method: str
    start_time: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    user_id: Optional[int] = None
    company_code: Optional[str] = None
    query: Optional[str] = None
    ip_address: Optional[str] = None
    status_code: Optional[int] = None
    end_time: Optional[datetime] = None
    duration_ms: Optional[float] = None
    events: List[LifecycleEvent] = field(default_factory=list)
    _counter: int = field(default=0, init=False, repr=False)

    def add_event(self, event: LifecycleEvent) -> None:
        self._counter += 1
        event.sequence_order = self._counter
        if event.end_time and event.start_time and event.duration_ms is None:
            delta = event.end_time - event.start_time
            event.duration_ms = delta.total_seconds() * 1000
        self.events.append(event)


# ---------------------------------------------------------------------------
# Context-manager helper for instrumenting arbitrary code sections
# ---------------------------------------------------------------------------

@asynccontextmanager
async def timed_stage(
    event_type: str,
    stage_name: str,
    input_data: Optional[Dict[str, Any]] = None,
) -> AsyncGenerator[Dict[str, Any], None]:
    """Async context manager that records a named stage in the lifecycle log.

    Usage::

        async with timed_stage("router", "schema_loading", {"connection_id": cid}) as out:
            tables = await get_cached_table_names(...)
            out["table_count"] = len(tables)

    The ``out`` dict is used as ``output_data`` for the lifecycle event.
    If the block raises, the event is recorded with status="error".
    """
    lc = get_lifecycle()
    start = datetime.now(timezone.utc)
    output: Dict[str, Any] = {}
    status = "success"
    error_msg: Optional[str] = None
    try:
        yield output
    except Exception as exc:
        status = "error"
        error_msg = str(exc)
        raise
    finally:
        if lc:
            end = datetime.now(timezone.utc)
            lc.add_event(LifecycleEvent(
                event_type=event_type,
                stage_name=stage_name,
                start_time=start,
                end_time=end,
                input_data=input_data or None,
                output_data=output if output else None,
                status=status,
                error_message=error_msg,
            ))


# ---------------------------------------------------------------------------
# Serialization helper — keeps DB payloads small and safe
# ---------------------------------------------------------------------------

def _safe_val(obj: Any, max_str: int = 500, max_list: int = 10, depth: int = 4) -> Any:
    if depth <= 0:
        return "..."
    if obj is None:
        return None
    if isinstance(obj, bool):
        return obj
    if isinstance(obj, (int, float)):
        return obj
    if isinstance(obj, str):
        return obj[:max_str] + "…" if len(obj) > max_str else obj
    if isinstance(obj, dict):
        return {
            k: _safe_val(v, max_str, max_list, depth - 1)
            for k, v in list(obj.items())[:20]
        }
    if isinstance(obj, (list, tuple)):
        trimmed = list(obj)[:max_list]
        return [_safe_val(i, max_str, max_list, depth - 1) for i in trimmed]
    return str(obj)[:max_str]


def _to_json(data: Optional[Dict[str, Any]]) -> Optional[str]:
    if not data:
        return None
    try:
        return json.dumps(_safe_val(data), default=str)
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Persistence — fire-and-forget via asyncio.create_task()
# ---------------------------------------------------------------------------

async def persist_lifecycle(ctx: LifecycleContext) -> None:
    """Persist a completed request lifecycle log + events to the database."""
    try:
        from config.database import db_manager
        from models import RequestLifecycleLog, RequestLifecycleEvent

        if db_manager.SessionLocal is None:
            return

        async with db_manager.SessionLocal() as session:
            log_row = RequestLifecycleLog(
                request_id=ctx.request_id,
                user_id=ctx.user_id,
                endpoint=ctx.endpoint,
                method=ctx.method,
                query=ctx.query,
                company_code=ctx.company_code,
                ip_address=ctx.ip_address,
                status_code=ctx.status_code,
                start_time=ctx.start_time,
                end_time=ctx.end_time,
                duration_ms=ctx.duration_ms,
            )
            session.add(log_row)
            await session.flush()

            for ev in ctx.events:
                session.add(RequestLifecycleEvent(
                    request_log_id=log_row.id,
                    event_type=ev.event_type,
                    stage_name=ev.stage_name,
                    sequence_order=ev.sequence_order,
                    start_time=ev.start_time,
                    end_time=ev.end_time,
                    duration_ms=ev.duration_ms,
                    input_json=_to_json(ev.input_data),
                    output_json=_to_json(ev.output_data),
                    status=ev.status,
                    error_message=ev.error_message,
                ))

            await session.commit()
    except Exception:
        _log.exception(
            "[lifecycle] Failed to persist lifecycle for request %s", ctx.request_id
        )
