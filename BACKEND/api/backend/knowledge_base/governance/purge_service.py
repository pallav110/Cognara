"""
Run Purge Service for the governed KB Pipeline.

Destroys every MySQL row and Qdrant vector point created by a specific run so the
next run for the same (company_code, connection_id) starts completely fresh.

Safety contract:
  - The run row is locked (FOR UPDATE) before anything is deleted.
  - Only terminal runs (completed / failed / expired) may be purged
    unconditionally.  Stuck-but-dispatched states (created / *_queued) require
    ``force=True``.  Active states (*_running / *_executing / publishing) require
    ``force=True`` AND no progress for ``STALE_RUN_TIMEOUT`` so a live worker is
    never racing a delete.  Clarification gates and final_review always block.
  - Required Qdrant and Redis cleanup is verified before MySQL deletion. A purge
    never reports success while customer vectors remain. The operation remains
    retryable because vector and cache deletion are idempotent.
  - Connection-scoped tables (kb_pipeline_artifacts, kb_pipeline_state,
    connection_table_preferences.joins_json) are only touched when it is safe to
    do so (this run owns the artifact row / is the latest run for the connection).
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from knowledge_base.governance.constants import WorkflowState
from knowledge_base.governance.run_service import lock_scoped_run
from models import (
    ConnectionTablePreference,
    KBPipelineArtifact,
    KBPipelineRun,
    KBPipelineState,
    KBHitlQueue,
    KBKnowledgeClaim,
    KBKnowledgeEntity,
    KBKnowledgeRelationship,
    KBKnowledgeRule,
    KBVectorIndexRun,
    KBVectorOutbox,
)

logger = logging.getLogger(__name__)


class PurgeConflictError(Exception):
    """Raised when a run cannot be purged in its current workflow state."""
    pass


class PurgeStorageError(Exception):
    """Raised when a required backing store cannot be purged completely."""

    def __init__(self, store: str, error: str):
        super().__init__(f"Required purge failed for {store}: {error}")
        self.store = store
        self.error = error


# Terminal states are the only ones safe to purge without racing a worker.
_TERMINAL_STATES = frozenset({
    WorkflowState.COMPLETED.value,
    WorkflowState.FAILED.value,
    WorkflowState.EXPIRED.value,
    WorkflowState.CANCELLED.value,
})

# Stuck-but-dispatched states: a worker was expected to claim them but never did,
# so no live process can write. Safe to purge, but only with explicit force=true
# (they are not terminal, so we err on the side of requiring confirmation).
_FORCE_PURGEABLE_STATES = frozenset({
    WorkflowState.CREATED.value,
    WorkflowState.SEGMENT_B1_QUEUED.value,
    WorkflowState.SEGMENT_B2_QUEUED.value,
    WorkflowState.PUBLISH_QUEUED.value,
})

# Active states where a worker COULD still be writing. Never purged unless the
# run is provably dead: no progress for STALE_RUN_TIMEOUT, plus force=true.
_ACTIVE_STATES = frozenset({
    WorkflowState.SEGMENT_A_RUNNING.value,
    WorkflowState.SEGMENT_A_EXECUTING.value,
    WorkflowState.SEGMENT_B1_RUNNING.value,
    WorkflowState.SEGMENT_B1_EXECUTING.value,
    WorkflowState.SEGMENT_B2_RUNNING.value,
    WorkflowState.SEGMENT_B2_EXECUTING.value,
    WorkflowState.PUBLISHING.value,
})

# A run that has not recorded any progress in this window is presumed dead
# (crashed worker, lost container), so it is safe to force-purge.
STALE_RUN_TIMEOUT = timedelta(minutes=60)

# Run-scoped tables, deleted in dependency-safe order (outbox & index-runs first).
_RUN_SCOPED_MODELS = (
    (KBVectorOutbox, "kb_vector_outbox"),
    (KBVectorIndexRun, "kb_vector_index_runs"),
    (KBKnowledgeClaim, "kb_knowledge_claims"),
    (KBKnowledgeEntity, "kb_knowledge_entities"),
    (KBKnowledgeRelationship, "kb_knowledge_relationships"),
    (KBKnowledgeRule, "kb_knowledge_rules"),
    (KBHitlQueue, "kb_hitl_queue"),
)


def _extract_point_ids_from_doc_record_map(doc_record_map: Any) -> List[str]:
    """
    Flatten {doc_hash: {agent_key: [point_id, ...] | [{point_id, join_id, ...}]}}
    into plain Qdrant point-ID strings.  Mirrors the shape written by
    publication_service and consumed by superadmin doc deletion.
    """
    point_ids: List[str] = []
    if not isinstance(doc_record_map, dict):
        return point_ids
    for doc_entry in doc_record_map.values():
        if not isinstance(doc_entry, dict):
            continue
        for agent_key, agent_val in doc_entry.items():
            if agent_key == "document_name":
                continue
            if not isinstance(agent_val, list):
                continue
            for item in agent_val:
                if isinstance(item, str):
                    point_ids.append(item)
                elif isinstance(item, dict) and item.get("point_id"):
                    point_ids.append(str(item["point_id"]))
    return list(dict.fromkeys(point_ids))


async def _collect_record_keys(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    run_id: str,
) -> List[str]:
    """Collect every record_key a run wrote to the governed master tables."""
    record_keys: List[str] = []
    for model in (KBKnowledgeEntity, KBKnowledgeRelationship, KBKnowledgeRule):
        result = await db.execute(
            select(model.record_key).where(
                model.company_code == company_code,
                model.connection_id == connection_id,
                model.run_id == run_id,
            )
        )
        record_keys.extend(k for k in result.scalars().all() if k)
    return list(dict.fromkeys(record_keys))


async def _load_latest_run_id(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
) -> Optional[str]:
    """Return the run_id of the most recent run for the connection."""
    result = await db.execute(
        select(KBPipelineRun.run_id)
        .where(
            KBPipelineRun.company_code == company_code,
            KBPipelineRun.connection_id == connection_id,
        )
        .order_by(KBPipelineRun.created_at.desc(), KBPipelineRun.id.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


async def _invalidate_redis_cache(connection_id: int) -> int:
    """Delete per-connection schema/table caches; failures abort purge."""
    try:
        from config.settings import (
            CACHE_PREFIX_SCHEMA,
            CACHE_PREFIX_TABLE_METADATA,
            CACHE_PREFIX_TABLE_NAMES,
            CACHE_PREFIX_TABLE_SCHEMA,
        )
        from services.cache import redis_manager

        if redis_manager.redis_client is None:
            await redis_manager.connect()
        client = redis_manager.redis_client
        if client is None:
            raise RuntimeError("Redis client is unavailable")
        patterns = (
            f"{CACHE_PREFIX_SCHEMA}*{connection_id}*",
            f"{CACHE_PREFIX_TABLE_METADATA}*:{connection_id}",
            f"{CACHE_PREFIX_TABLE_NAMES}*:{connection_id}",
            f"{CACHE_PREFIX_TABLE_SCHEMA}*:{connection_id}:*",
        )
        keys_to_delete = set()
        for pattern in patterns:
            async for key in client.scan_iter(match=pattern):
                keys_to_delete.add(key)
        deleted = (
            int(await client.delete(*keys_to_delete))
            if keys_to_delete
            else 0
        )
    except Exception as exc:
        logger.exception(
            "[PURGE] Redis cache invalidation failed for connection_id=%s",
            connection_id,
        )
        raise PurgeStorageError("redis", str(exc)) from exc
    return deleted


def _is_stale(run) -> bool:
    """True when the run has not recorded progress within STALE_RUN_TIMEOUT."""
    updated_at = getattr(run, "updated_at", None)
    if not updated_at:
        created_at = getattr(run, "created_at", None)
        if not created_at:
            return True
        return datetime.utcnow() - created_at > STALE_RUN_TIMEOUT
    return datetime.utcnow() - updated_at > STALE_RUN_TIMEOUT


async def purge_run(
    db: AsyncSession,
    *,
    run_id: str,
    company_code: str,
    connection_id: int,
    force: bool = False,
) -> Dict[str, Any]:
    """
    Purge every MySQL row and Qdrant point created by ``run_id``.

    Raises PurgeConflictError when the run is in an active workflow state.
    """
    run = await lock_scoped_run(
        db,
        run_id=run_id,
        company_code=company_code,
        connection_id=connection_id,
    )

    state = run.workflow_state
    if state in _TERMINAL_STATES:
        pass  # always allowed
    elif state in _FORCE_PURGEABLE_STATES and force:
        pass  # stale/stuck run — allowed only with explicit force=true
    elif state in _ACTIVE_STATES and force and _is_stale(run):
        pass  # active but provably dead — allowed only with explicit force=true
    else:
        stale_hint = ""
        if state in _ACTIVE_STATES:
            stale_hint = f" Active states require force=true AND no progress for {STALE_RUN_TIMEOUT}."
        raise PurgeConflictError(
            f"Run '{run_id}' is in state '{state}'. Only terminal states "
            f"({sorted(_TERMINAL_STATES)}) may be purged unconditionally; stuck "
            f"states ({sorted(_FORCE_PURGEABLE_STATES)}) require force=true."
            f"{stale_hint}"
        )

    latest_run_id = await _load_latest_run_id(
        db, company_code=company_code, connection_id=connection_id
    )

    # ── Collect diagnostic targets BEFORE deleting MySQL rows ────────────────
    record_keys = await _collect_record_keys(
        db, company_code=company_code, connection_id=connection_id, run_id=run_id
    )
    point_ids: List[str] = []
    state_row = (
        await db.execute(
            select(KBPipelineState).where(
                KBPipelineState.company_code == company_code,
                KBPipelineState.connection_id == connection_id,
            )
        )
    ).scalar_one_or_none()
    if state_row and state_row.doc_record_map:
        point_ids = _extract_point_ids_from_doc_record_map(state_row.doc_record_map)
    logger.info(
        "[PURGE] run=%s state=%s record_keys=%d doc_record_map_point_ids=%d",
        run_id, state, len(record_keys), len(point_ids),
    )

    # Required external-store cleanup happens before persistent metadata is
    # removed. Latest-run purge resets both connection-scoped collections;
    # historical-run purge only removes payloads carrying that exact run ID.
    try:
        from knowledge_base.storage.qdrant_kb_store import (
            delete_kb_points_by_run_strict,
            delete_kb_values_by_source_version_strict,
            purge_connection_kb_collections_strict,
        )

        if latest_run_id == run_id:
            qdrant_counts = await purge_connection_kb_collections_strict(
                company_code, connection_id
            )
            qdrant_mode = "connection_reset"
        else:
            qdrant_counts = {
                "knowledge_base": await delete_kb_points_by_run_strict(
                    company_code, connection_id, run_id
                ),
                "kb_values": await delete_kb_values_by_source_version_strict(
                    company_code, connection_id, run_id
                ),
            }
            qdrant_mode = "run_scoped"
    except Exception as exc:
        await db.rollback()
        logger.exception(
            "[PURGE] Required Qdrant cleanup failed company=%s connection=%s run=%s",
            company_code,
            connection_id,
            run_id,
        )
        raise PurgeStorageError("qdrant", str(exc)) from exc

    redis_deleted = await _invalidate_redis_cache(connection_id)

    # ── MySQL: run-scoped deletes ────────────────────────────────────────────
    mysql_counts: Dict[str, int] = {}
    for model, table_name in _RUN_SCOPED_MODELS:
        result = await db.execute(
            delete(model).where(
                model.company_code == company_code,
                model.connection_id == connection_id,
                model.run_id == run_id,
            )
        )
        mysql_counts[table_name] = result.rowcount or 0

    # ── MySQL: connection-scoped cleanup (only when safe) ───────────────────
    artifacts_deleted = 0
    artifact_row = (
        await db.execute(
            select(KBPipelineArtifact).where(
                KBPipelineArtifact.company_code == company_code,
                KBPipelineArtifact.connection_id == connection_id,
            )
        )
    ).scalar_one_or_none()
    if artifact_row and artifact_row.run_id == run_id:
        artifacts_deleted = (
            await db.execute(
                delete(KBPipelineArtifact).where(KBPipelineArtifact.id == artifact_row.id)
            )
        ).rowcount or 0
    mysql_counts["kb_pipeline_artifacts"] = artifacts_deleted

    state_deleted = 0
    if state_row is not None and latest_run_id == run_id:
        state_deleted = (
            await db.execute(delete(KBPipelineState).where(KBPipelineState.id == state_row.id))
        ).rowcount or 0
    mysql_counts["kb_pipeline_state"] = state_deleted

    joins_json_cleared = False
    prefs_result = await db.execute(
        select(ConnectionTablePreference).where(
            ConnectionTablePreference.connection_id == connection_id,
        )
    )
    for pref in prefs_result.scalars().all():
        if pref.joins_json and pref.joins_json not in ("[]", "null"):
            pref.joins_json = "[]"
            joins_json_cleared = True

    run_deleted = (
        await db.execute(
            delete(KBPipelineRun).where(
                KBPipelineRun.run_id == run_id,
                KBPipelineRun.company_code == company_code,
                KBPipelineRun.connection_id == connection_id,
            )
        )
    ).rowcount or 0
    mysql_counts["kb_pipeline_runs"] = run_deleted

    await db.commit()
    logger.info(
        "[PURGE] MySQL commit OK run=%s counts=%s joins_json_cleared=%s",
        run_id, mysql_counts, joins_json_cleared,
    )

    return {
        "success": True,
        "stores": {
            "mysql": {"success": True, "tables": mysql_counts},
            "redis": {"success": True, "keys_deleted": redis_deleted},
            "qdrant_knowledge_base": {
                "success": True,
                "points_deleted": qdrant_counts["knowledge_base"],
            },
            "qdrant_kb_values": {
                "success": True,
                "points_deleted": qdrant_counts["kb_values"],
            },
        },
        "mysql_tables": mysql_counts,
        "qdrant": qdrant_counts,
        "qdrant_mode": qdrant_mode,
        "joins_json_cleared": joins_json_cleared,
        "redis_cache_keys_deleted": redis_deleted,
    }
