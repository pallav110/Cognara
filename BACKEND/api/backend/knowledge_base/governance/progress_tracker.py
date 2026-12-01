"""Sub-step progress for long-running governed pipeline segments.

``workflow_state`` only changes a handful of times per run, so a segment that
takes twenty minutes reports a single frozen percentage. The LangGraph node
wrapper already emits an event per agent; this module folds those events into a
completed-node fraction that the status payload interpolates across the band
between the current state and the next milestone.

Progress is advisory and lives in Redis under a TTL. If Redis is unavailable the
readers degrade to the coarse state-based percentage rather than failing.
"""

from __future__ import annotations

import logging
from typing import Any

from knowledge_base.governance.constants import WorkflowState
from knowledge_base.governance.utils import utcnow

logger = logging.getLogger(__name__)

_KEY_PREFIX = "kb_run_progress"
_TTL_SECONDS = 6 * 60 * 60
_DONE_FIELD_PREFIX = "done:"

# Ordered node manifests per segment. Order supplies the human label while a node
# is running; the completed count supplies the percentage, so the Segment B1
# fan-out agents contribute correctly regardless of the order they finish in.
SEGMENT_A_NODES: tuple[tuple[str, str], ...] = (
    ("agent0", "Detecting schema capabilities"),
    ("agent1", "Profiling tables"),
    ("agent2_structural", "Profiling columns"),
    ("categorical_profiler", "Sampling categorical values"),
    ("agent2_enricher", "Enriching column semantics"),
    ("agent3", "Constructing join candidates"),
    ("value_sampling", "Sampling representative values"),
    ("technical_understanding", "Validating technical evidence"),
)

SEGMENT_B1_NODES: tuple[tuple[str, str], ...] = (
    ("table_recommendations", "Selecting relevant tables"),
    ("agent4", "Extracting constraints"),
    ("agent5", "Extracting metrics"),
    ("agent6", "Extracting derived logic"),
    ("agent7", "Extracting business rules"),
    ("agent8", "Mapping roles"),
    ("agent9", "Mapping flows"),
    ("agent10", "Synthesising KPIs"),
    ("agent12", "Validating proposals"),
)

SEGMENT_NODES: dict[str, tuple[tuple[str, str], ...]] = {
    WorkflowState.SEGMENT_A_EXECUTING.value: SEGMENT_A_NODES,
    WorkflowState.SEGMENT_B1_EXECUTING.value: SEGMENT_B1_NODES,
}

_TRACKED_EVENTS = {"agent_start", "agent_complete"}


def _key(run_id: str) -> str:
    return f"{_KEY_PREFIX}:{run_id}"


def _node_labels(segment: str) -> dict[str, str]:
    return {node: label for node, label in SEGMENT_NODES.get(segment, ())}


def _decode(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


async def _client():
    from services.cache import redis_manager

    if redis_manager.redis_client is None:
        try:
            await redis_manager.connect()
        except Exception as exc:
            logger.debug("[KB PROGRESS] Redis connect failed: %s", exc)
            return None
    return redis_manager.redis_client


async def reset_segment_progress(run_id: str, segment: str) -> None:
    """Drop any progress from a previous attempt before a segment starts.

    Recovery can re-dispatch the same run, and stale node counts from the
    abandoned attempt would otherwise make the percentage start mid-band.
    """
    client = await _client()
    if client is None:
        return
    try:
        await client.delete(_key(run_id))
        await client.hset(
            _key(run_id),
            mapping={
                "segment": segment,
                "total": str(len(SEGMENT_NODES.get(segment, ()))),
                "updated_at": utcnow().isoformat(),
            },
        )
        await client.expire(_key(run_id), _TTL_SECONDS)
    except Exception as exc:
        logger.debug("[KB PROGRESS] reset failed run_id=%s: %s", run_id, exc)


async def record_node_event(run_id: str, segment: str, event: Any) -> None:
    """Fold a single LangGraph node event into the run's progress hash.

    Unknown events and unknown node names are ignored so callers can forward the
    raw callback stream without filtering.
    """
    if not isinstance(event, dict):
        return
    name = event.get("event")
    node = event.get("agent")
    if name not in _TRACKED_EVENTS or not node:
        return
    labels = _node_labels(segment)
    if node not in labels:
        return

    client = await _client()
    if client is None:
        return

    # Per-field HSET keeps concurrent fan-out agents from clobbering each other.
    mapping = {
        "segment": segment,
        "total": str(len(SEGMENT_NODES.get(segment, ()))),
        "updated_at": utcnow().isoformat(),
    }
    if name == "agent_start":
        mapping["current_node"] = node
        mapping["current_label"] = labels[node]
    else:
        mapping[f"{_DONE_FIELD_PREFIX}{node}"] = str(event.get("elapsed") or 0)

    try:
        await client.hset(_key(run_id), mapping=mapping)
        await client.expire(_key(run_id), _TTL_SECONDS)
    except Exception as exc:
        logger.debug("[KB PROGRESS] record failed run_id=%s node=%s: %s", run_id, node, exc)


async def record_unit_progress(
    run_id: str,
    segment: str,
    *,
    node: str,
    label: str,
    completed: int,
    total: int,
) -> None:
    """Record safe counters for a long operation inside one segment node."""
    if node not in _node_labels(segment) or total <= 0:
        return
    client = await _client()
    if client is None:
        return
    completed = max(0, min(int(completed), int(total)))
    try:
        await client.hset(
            _key(run_id),
            mapping={
                "segment": segment,
                "total": str(len(SEGMENT_NODES.get(segment, ()))),
                "current_node": node,
                "current_label": label,
                "unit_completed": str(completed),
                "unit_total": str(total),
                "updated_at": utcnow().isoformat(),
            },
        )
        await client.expire(_key(run_id), _TTL_SECONDS)
    except Exception as exc:
        logger.debug("[KB PROGRESS] unit record failed run_id=%s node=%s: %s", run_id, node, exc)


async def read_segment_progress(run_id: str, segment: str) -> dict[str, Any] | None:
    """Return the stored fraction for ``segment``, or ``None`` when unavailable.

    Progress recorded for a different segment is discarded so a payload can never
    interpolate Segment A counts into the Segment B1 band.
    """
    nodes = SEGMENT_NODES.get(segment)
    if not nodes:
        return None

    client = await _client()
    if client is None:
        return None

    try:
        raw = await client.hgetall(_key(run_id))
    except Exception as exc:
        logger.debug("[KB PROGRESS] read failed run_id=%s: %s", run_id, exc)
        return None
    if not raw:
        return None

    stored = {_decode(k): _decode(v) for k, v in raw.items()}
    if stored.get("segment") != segment:
        return None

    total = len(nodes)
    valid_nodes = {node for node, _ in nodes}
    completed = sum(
        1
        for field in stored
        if field.startswith(_DONE_FIELD_PREFIX)
        and field[len(_DONE_FIELD_PREFIX):] in valid_nodes
    )
    completed = min(completed, total)

    unit_completed = int(stored.get("unit_completed") or 0)
    unit_total = int(stored.get("unit_total") or 0)
    current_node = stored.get("current_node")
    unit_fraction = (
        min(unit_completed, unit_total) / unit_total
        if unit_total > 0 and current_node in valid_nodes and f"{_DONE_FIELD_PREFIX}{current_node}" not in stored
        else 0.0
    )

    return {
        "segment": segment,
        "completed_nodes": completed,
        "total_nodes": total,
        "fraction": (completed + unit_fraction) / total if total else 0.0,
        "current_node": current_node,
        "current_label": stored.get("current_label"),
        "unit_completed": unit_completed,
        "unit_total": unit_total,
        "updated_at": stored.get("updated_at"),
    }


async def clear_run_progress(run_id: str) -> None:
    client = await _client()
    if client is None:
        return
    try:
        await client.delete(_key(run_id))
    except Exception as exc:
        logger.debug("[KB PROGRESS] clear failed run_id=%s: %s", run_id, exc)


def make_progress_callback(run_id: str, segment: str):
    """Build the callback the segment pipelines invoke per node transition."""

    async def _callback(event: Any) -> None:
        await record_node_event(run_id=run_id, segment=segment, event=event)

    return _callback
