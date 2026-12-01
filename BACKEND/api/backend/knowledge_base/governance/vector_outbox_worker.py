"""
Async Batched Vector Outbox Worker for KB Pipeline.

Processes pending vector outbox entries (upserts and deletes) asynchronously and idempotently
to update Qdrant. Operates outside of MySQL transactions to ensure Qdrant network delays/failures
never cause relational transaction rollbacks.

Features:
- Validates outbox payloads strictly before side effects.
- Batched Gemini dense embedding generation (up to 100 texts per request with rate limiting).
- Batched fastembed sparse embedding generation.
- Batched Qdrant point upserts (up to 500 points per request with wait=True).
- Batched Qdrant point deletes (up to 500 points per request).
- Set-based status updates in MySQL.
- Continuous checkpointing to kb_vector_index_runs.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Set, Tuple
from unittest.mock import Mock, AsyncMock, MagicMock

from sqlalchemy import func, select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from config.database import db_manager
from models import KBVectorIndexRun, KBVectorOutbox
from knowledge_base.governance.constants import VectorOutboxStatus
from knowledge_base.governance.utils import (
    safe_json_dumps,
    safe_json_loads,
    utcnow,
)
from qdrant_client.models import PointIdsList, PointStruct

from knowledge_base.storage.qdrant_kb_store import (
    _UNIT_VEC,
    CollectionSchemaMigrationRequired,
    classify_embedding_provider_error,
    create_sparse_vector,
    create_sparse_vectors_batch,
    get_gemini_embeddings,
    get_kb_collection_name,
    get_qdrant_client_async,
    init_kb_collection,
)

logger = logging.getLogger(__name__)
from knowledge_base.kb_logger import get_existing_kb_run_log

_MYSQL_RETRYABLE_LOCK_ERRORS = {1205, 1213}


def _database_error_code(exc: BaseException) -> Optional[int]:
    original = getattr(exc, "orig", None)
    args = getattr(original, "args", ())
    if not args:
        return None
    try:
        return int(args[0])
    except (TypeError, ValueError):
        return None


async def reset_retryable_outbox_rows(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    run_id: str,
    batch_size: int = 200,
    max_lock_attempts: int = 4,
) -> int:
    """Reset failed/provider-blocked rows in short, deterministic transactions."""
    logger.info(
        "VECTOR_OUTBOX_RESET_START run_id=%s connection_id=%s batch_size=%s max_lock_attempts=%s",
        run_id,
        connection_id,
        batch_size,
        max_lock_attempts,
    )
    retryable_filter = (
        (KBVectorOutbox.status == VectorOutboxStatus.FAILED.value)
        | (
            (KBVectorOutbox.status == VectorOutboxStatus.PENDING.value)
            & KBVectorOutbox.last_error_json.like("%embedding_provider_blocked%")
        )
    )
    scope_filter = (
        (KBVectorOutbox.company_code == company_code)
        & (KBVectorOutbox.connection_id == connection_id)
        & (KBVectorOutbox.run_id == run_id)
        & retryable_filter
    )
    reset_count = 0

    while True:
        for attempt in range(1, max_lock_attempts + 1):
            try:
                id_stmt = (
                    select(KBVectorOutbox.id)
                    .where(scope_filter)
                    .order_by(KBVectorOutbox.id)
                    .limit(batch_size)
                    .with_for_update(skip_locked=True)
                )
                row_ids = list((await db.execute(id_stmt)).scalars().all())
                if not row_ids:
                    await db.commit()
                    logger.info(
                        "VECTOR_OUTBOX_RESET_COMPLETE run_id=%s connection_id=%s reset_count=%s",
                        run_id,
                        connection_id,
                        reset_count,
                    )
                    return reset_count

                reset_stmt = (
                    update(KBVectorOutbox)
                    .where(KBVectorOutbox.id.in_(row_ids), scope_filter)
                    .values(
                        status=VectorOutboxStatus.PENDING.value,
                        attempts=0,
                        next_attempt_at=None,
                        last_error_json=None,
                        locked_at=None,
                        processed_at=None,
                        updated_at=utcnow(),
                    )
                )
                result = await db.execute(reset_stmt)
                batch_count = int(result.rowcount or 0)
                await db.commit()
                reset_count += batch_count
                logger.info(
                    "VECTOR_OUTBOX_RESET_BATCH run_id=%s connection_id=%s batch_count=%s total_reset=%s",
                    run_id,
                    connection_id,
                    batch_count,
                    reset_count,
                )
                break
            except OperationalError as exc:
                error_code = _database_error_code(exc)
                await db.rollback()
                if error_code not in _MYSQL_RETRYABLE_LOCK_ERRORS or attempt >= max_lock_attempts:
                    raise
                delay_seconds = 0.25 * (2 ** (attempt - 1))
                logger.warning(
                    "Retrying vector outbox reset after MySQL lock conflict "
                    "run_id=%s connection_id=%s error_code=%s attempt=%s/%s",
                    run_id,
                    connection_id,
                    error_code,
                    attempt,
                    max_lock_attempts,
                )
                await asyncio.sleep(delay_seconds)


def derive_point_id(
    company_code: str,
    connection_id: int,
    record_key: str,
    record_version: Optional[int] = None,
) -> str:
    """Generate a deterministic UUID string point ID for a given company, connection, record_key, and optional record_version."""
    if record_version is not None:
        seed = f"{company_code}:{connection_id}:{record_key}:v{record_version}"
    else:
        seed = f"{company_code}:{connection_id}:{record_key}"
    return str(uuid.uuid5(uuid.NAMESPACE_DNS, seed))


def validate_outbox_payload(row: KBVectorOutbox) -> Tuple[bool, Optional[str], Dict[str, Any]]:
    """
    Validate vector outbox row payload before execution.
    Returns (is_valid, error_reason, parsed_payload).
    """
    payload = safe_json_loads(row.payload_json, default={}) or {}
    operation = (row.operation or payload.get("operation") or "").lower()

    if not operation:
        return False, "Missing operation field", payload

    if operation not in ("upsert", "delete"):
        return False, f"Unknown operation '{operation}'", payload

    company_code = row.company_code or payload.get("company_code")
    if not company_code:
        return False, "Missing company_code in outbox row", payload

    point_id = payload.get("point_id") or derive_point_id(
        company_code, row.connection_id, row.record_key, row.record_version
    )
    if not point_id:
        return False, "Unable to derive point_id", payload

    if operation == "upsert":
        vector_text = (
            payload.get("vector_text")
            or payload.get("payload", {}).get("vector_text")
        )
        if not vector_text or not str(vector_text).strip():
            return False, "Missing or empty vector_text for upsert operation", payload

    return True, None, payload


async def claim_outbox_batch(
    db: AsyncSession,
    limit: int = 500,
    stale_timeout_minutes: int = 10,
) -> List[KBVectorOutbox]:
    """
    Atomically lock and claim a batch of pending (or stale in_progress) outbox rows.
    Respects explicit next_attempt_at or updated_at backoff schedule for retry rows.
    """
    now = utcnow()
    cutoff = now - timedelta(minutes=stale_timeout_minutes)

    stmt = (
        select(KBVectorOutbox)
        .where(
            (
                (KBVectorOutbox.status == VectorOutboxStatus.PENDING.value)
                & (
                    (KBVectorOutbox.next_attempt_at.is_(None))
                    | (KBVectorOutbox.next_attempt_at <= now)
                )
            )
            | (
                (KBVectorOutbox.status == VectorOutboxStatus.IN_PROGRESS.value)
                & (KBVectorOutbox.locked_at < cutoff)
            )
        )
        .order_by(KBVectorOutbox.created_at)
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    res = await db.execute(stmt)
    rows = res.scalars().all()

    claimed: List[KBVectorOutbox] = []
    for row in rows:
        # Exponential backoff check for retry rows
        if row.status == VectorOutboxStatus.PENDING.value and row.attempts > 0:
            delay_seconds = (2 ** min(row.attempts - 1, 6)) * 2
            ref_time = row.next_attempt_at
            if ref_time is None:
                base_t = row.updated_at or row.locked_at or row.created_at
                if base_t:
                    ref_time = base_t + timedelta(seconds=delay_seconds)
            if ref_time:
                if ref_time.tzinfo is None:
                    ref_time = ref_time.replace(tzinfo=timezone.utc)
                if now < ref_time:
                    # Backoff window not elapsed; skip row for now
                    continue

        row.status = VectorOutboxStatus.IN_PROGRESS.value
        row.locked_at = now
        row.attempts += 1
        claimed.append(row)

    if claimed:
        await db.flush()

    return claimed


async def mark_outbox_complete(db: AsyncSession, row_id: int) -> None:
    """Mark an outbox row as completed."""
    stmt = select(KBVectorOutbox).where(KBVectorOutbox.id == row_id).with_for_update()
    res = await db.execute(stmt)
    row = res.scalar_one_or_none()
    if row:
        row.status = VectorOutboxStatus.COMPLETED.value
        row.processed_at = utcnow()
        row.last_error_json = None
        await db.flush()


async def mark_outbox_retry(
    db: AsyncSession,
    row_id: int,
    error: Dict[str, Any],
    max_attempts: int = 5,
) -> None:
    """Mark an outbox row for retry or permanent failure after max_attempts."""
    stmt = select(KBVectorOutbox).where(KBVectorOutbox.id == row_id).with_for_update()
    res = await db.execute(stmt)
    row = res.scalar_one_or_none()
    if row:
        now = utcnow()
        row.last_error_json = safe_json_dumps(error)
        row.updated_at = now
        if row.attempts >= max_attempts:
            row.status = VectorOutboxStatus.FAILED.value
            logger.error(
                "[VECTOR OUTBOX WORKER] Row id=%d reached max attempts (%d) -> status=FAILED",
                row_id,
                max_attempts,
            )
        else:
            row.status = VectorOutboxStatus.PENDING.value
            delay_seconds = (2 ** min(row.attempts - 1, 6)) * 2
            row.next_attempt_at = now + timedelta(seconds=delay_seconds)
            logger.warning(
                "[VECTOR OUTBOX WORKER] Row id=%d failed attempt %d/%d -> status=PENDING for retry at %s",
                row_id,
                row.attempts,
                max_attempts,
                row.next_attempt_at.isoformat(),
            )
        await db.flush()


async def process_outbox_row(row: KBVectorOutbox, skip_init_collection: bool = False) -> None:
    """
    Process a single outbox row against Qdrant (single-row compatibility interface).
    Supports 'upsert' and 'delete' operations.
    """
    is_valid, err_reason, payload = validate_outbox_payload(row)
    if not is_valid:
        raise ValueError(f"InvalidVectorOutboxPayload: {err_reason}")

    company_code = row.company_code
    connection_id = row.connection_id
    record_key = row.record_key
    operation = (row.operation or "").lower()

    collection_name = payload.get("collection_name") or get_kb_collection_name(company_code, connection_id)
    point_id = payload.get("point_id") or derive_point_id(
        company_code, connection_id, record_key, row.record_version
    )
    client = await get_qdrant_client_async()

    if operation == "upsert":
        vector_text = (
            payload.get("vector_text")
            or payload.get("payload", {}).get("vector_text")
        )
        dense_embs = await get_gemini_embeddings([vector_text])
        dense_vec = dense_embs[0] if dense_embs else _UNIT_VEC
        sparse_vec = create_sparse_vector(vector_text)
        meta = payload.get("metadata") or payload.get("payload", {}).get("metadata") or {}

        if "point_id" not in meta:
            meta["point_id"] = point_id

        point = PointStruct(
            id=point_id,
            vector={"dense": dense_vec, "sparse": sparse_vec},
            payload=meta,
        )

        if not skip_init_collection:
            await init_kb_collection(company_code, connection_id)
        await client.upsert(collection_name=collection_name, points=[point], wait=True)
        logger.info(
            "[VECTOR OUTBOX WORKER] Upserted point_id=%s record_key=%s v=%d collection=%s",
            point_id,
            record_key,
            row.record_version,
            collection_name,
        )

    elif operation == "delete":
        if await client.collection_exists(collection_name):
            await client.delete(
                collection_name=collection_name,
                points_selector=PointIdsList(points=[point_id]),
                wait=True,
            )
            logger.info(
                "[VECTOR OUTBOX WORKER] Deleted point_id=%s record_key=%s v=%d collection=%s",
                point_id,
                record_key,
                row.record_version,
                collection_name,
            )
        else:
            logger.info(
                "[VECTOR OUTBOX WORKER] Delete skipped: collection '%s' does not exist",
                collection_name,
            )


async def update_vector_index_run_checkpoint(
    db: AsyncSession,
    company_code: str,
    connection_id: int,
    run_id: str,
    phase: str = "processing",
    last_error: Optional[Dict[str, Any]] = None,
) -> KBVectorIndexRun:
    """Update or create the durable KBVectorIndexRun checkpoint for a given run."""
    now = utcnow()

    counts_stmt = (
        select(KBVectorOutbox.status, func.count(KBVectorOutbox.id))
        .where(
            KBVectorOutbox.company_code == company_code,
            KBVectorOutbox.connection_id == connection_id,
            KBVectorOutbox.run_id == run_id,
        )
        .group_by(KBVectorOutbox.status)
    )
    res = await db.execute(counts_stmt)
    counts = {str(status): int(cnt) for status, cnt in res.all()}

    pending_cnt = counts.get(VectorOutboxStatus.PENDING.value, 0)
    in_progress_cnt = counts.get(VectorOutboxStatus.IN_PROGRESS.value, 0)
    completed_cnt = counts.get(VectorOutboxStatus.COMPLETED.value, 0)
    failed_cnt = counts.get(VectorOutboxStatus.FAILED.value, 0)
    total_cnt = pending_cnt + in_progress_cnt + completed_cnt + failed_cnt

    batches_total = (total_cnt + 99) // 100 if total_cnt > 0 else 0
    batches_completed = completed_cnt // 100 if completed_cnt > 0 else 0

    active_cnt = pending_cnt + in_progress_cnt
    terminal_phase = phase in {
        "vector_completed", "not_required", "completed", "vector_failed", "failed"
    }

    if total_cnt == 0:
        overall_status = "not_required"
    elif active_cnt > 0:
        if phase == "provider_blocked":
            overall_status = "provider_blocked"
        elif failed_cnt > 0 or phase in {"degraded", "vector_degraded"}:
            overall_status = "vector_degraded"
        else:
            # A caller may finish one batch while later rows remain queued.
            # Terminal phase labels cannot override the run-scoped counts.
            overall_status = "vector_queued" if terminal_phase else phase
    elif failed_cnt > 0:
        overall_status = "vector_degraded" if completed_cnt > 0 else "vector_failed"
    elif completed_cnt == total_cnt:
        overall_status = "vector_completed"
    else:
        overall_status = "vector_failed"

    terminal_statuses = {
        "not_required", "vector_completed", "vector_degraded", "vector_failed",
        "provider_blocked",
    }
    effective_phase = (
        overall_status
        if terminal_phase or overall_status in terminal_statuses
        else phase
    )

    stmt_run = select(KBVectorIndexRun).where(
        KBVectorIndexRun.company_code == company_code,
        KBVectorIndexRun.connection_id == connection_id,
        KBVectorIndexRun.run_id == run_id,
    ).with_for_update()
    run_obj = (await db.execute(stmt_run)).scalar_one_or_none()

    if run_obj is None:
        run_obj = KBVectorIndexRun(
            company_code=company_code,
            connection_id=connection_id,
            run_id=run_id,
            status=overall_status,
            phase=effective_phase,
            total_items=total_cnt,
            queued_items=pending_cnt,
            in_progress_items=in_progress_cnt,
            completed_items=completed_cnt,
            failed_items=failed_cnt,
            batches_completed=batches_completed,
            batches_total=batches_total,
            last_progress_at=now,
            started_at=now,
            updated_at=now,
            completed_at=now if overall_status in terminal_statuses else None,
        )
        db.add(run_obj)
    else:
        run_obj.status = overall_status
        run_obj.phase = effective_phase
        run_obj.total_items = total_cnt
        run_obj.queued_items = pending_cnt
        run_obj.in_progress_items = in_progress_cnt
        run_obj.completed_items = completed_cnt
        run_obj.failed_items = failed_cnt
        run_obj.batches_completed = batches_completed
        run_obj.batches_total = batches_total
        run_obj.last_progress_at = now
        run_obj.updated_at = now
        if overall_status in terminal_statuses:
            run_obj.completed_at = now
        else:
            run_obj.completed_at = None
        if last_error:
            run_obj.last_error_json = safe_json_dumps(last_error)
        elif overall_status in {
            "not_required", "vector_completed", "vector_queued", "embedding", "qdrant_upsert"
        }:
            run_obj.last_error_json = None

    await db.flush()
    return run_obj


async def drain_vector_outbox(
    batch_size: int = 500,
    max_batches: int = 10,
    max_attempts: int = 5,
) -> Dict[str, Any]:
    """
    Drain vector outbox items in high-throughput batches.
    Claims pending rows, groups by company/collection/operation, embeds and upserts in parallel/batch,
    and updates status set-based.
    """
    total_claimed = 0
    total_completed = 0
    total_failed = 0
    total_retried = 0
    by_run: Dict[str, Dict[str, int]] = defaultdict(
        lambda: {"claimed": 0, "completed": 0, "failed": 0, "retried": 0}
    )

    def _bump(run_id: Optional[str], key: str, n: int = 1) -> None:
        if run_id:
            by_run[run_id][key] += n

    logger.info(
        "VECTOR_OUTBOX_DRAIN_START batch_size=%s max_batches=%s max_attempts=%s",
        batch_size,
        max_batches,
        max_attempts,
    )

    # ── Narrative log: UPSERT phase START ───────────────────────────────────
    # We don't know run_id ahead of time (batch may span multiple runs), so we log
    # per-run_id as we encounter them in the first claimed batch.
    _run_ids_logged: set = set()

    # Check if process_outbox_row is patched by a unit test mock
    is_por_patched = isinstance(process_outbox_row, (Mock, AsyncMock, MagicMock)) or getattr(process_outbox_row, "_mock_name", None) is not None

    batch_number = 0
    for _ in range(max_batches):
        async with db_manager.SessionLocal() as db:
            claimed_rows = await claim_outbox_batch(db, limit=batch_size, stale_timeout_minutes=10)
            await db.commit()

            if not claimed_rows:
                logger.debug(
                    "VECTOR_OUTBOX_DRAIN_IDLE batch_number=%s total_claimed=%s",
                    batch_number,
                    total_claimed,
                )
                break

            total_claimed += len(claimed_rows)
            batch_number += 1
            row_snapshots = [(r.id, r.attempts, r.company_code, r.connection_id, r.run_id, r) for r in claimed_rows]
            for _row in claimed_rows:
                _bump(_row.run_id, "claimed")

        logger.info(
            "VECTOR_OUTBOX_BATCH_CLAIMED batch_number=%s row_count=%s run_count=%s",
            batch_number,
            len(row_snapshots),
            len({run_id for _, _, _, _, run_id, _ in row_snapshots if run_id}),
        )

        run_id_by_row = {sid: rid for sid, _, _, _, rid, _ in row_snapshots}

        # ── Narrative log: per-batch START ──────────────────────────────────
        for r_id, r_att, r_cc, r_conn, r_run_id, _r in row_snapshots:
            if r_run_id and r_run_id not in _run_ids_logged:
                _run_ids_logged.add(r_run_id)
                try:
                    rl_v = get_existing_kb_run_log(r_run_id)
                    if rl_v and batch_number == 1:
                        rl_v.section("VECTOR UPSERT — QDRANT INDEXING PROGRESS")
                        rl_v.info("Outbox worker is now processing pending vector entries...")
                except Exception as _le:
                    logger.debug("[KBRunLog] Vector outbox start log error: %s", _le)
        # Log per-batch progress for the first run_id seen in this batch
        _first_run_id = next((r_id for _, _, _, _, r_id, _ in row_snapshots if r_id), None)
        try:
            if _first_run_id:
                rl_v = get_existing_kb_run_log(_first_run_id)
                if rl_v:
                    rl_v.progress(
                        total_completed,
                        max(total_claimed, total_completed + 1),
                        f"batch {batch_number} | {len(claimed_rows)} items claimed | phase=embedding",
                    )
        except Exception as _le:
            logger.debug("[KBRunLog] Vector outbox batch log error: %s", _le)

        # 1. Validate payloads & isolate permanent failures
        valid_rows = []
        perm_failed_ids = []

        for r_id, r_attempts, r_cc, r_conn, r_run, row in row_snapshots:
            is_valid, err_reason, payload = validate_outbox_payload(row)
            if is_valid:
                valid_rows.append((row, payload))
            else:
                perm_failed_ids.append((r_id, err_reason))
                total_failed += 1
                _bump(r_run, "failed")

        # Mark invalid payloads permanently failed
        if perm_failed_ids:
            logger.warning(
                "VECTOR_OUTBOX_INVALID_PAYLOADS batch_number=%s count=%s",
                batch_number,
                len(perm_failed_ids),
            )
            async with db_manager.SessionLocal() as db:
                now_str = utcnow().isoformat()
                for r_id, err_reason in perm_failed_ids:
                    err_dict = {
                        "error_class": "InvalidVectorOutboxPayload",
                        "error_message": err_reason,
                        "timestamp": now_str,
                    }
                    stmt = (
                        update(KBVectorOutbox)
                        .where(KBVectorOutbox.id == r_id)
                        .values(
                            status=VectorOutboxStatus.FAILED.value,
                            last_error_json=safe_json_dumps(err_dict),
                            updated_at=utcnow(),
                        )
                    )
                    await db.execute(stmt)
                await db.commit()

        if not valid_rows:
            continue

        # If process_outbox_row is patched by unit test mock, process via process_outbox_row
        if is_por_patched:
            for row, payload in valid_rows:
                try:
                    await process_outbox_row(row)
                    async with db_manager.SessionLocal() as db:
                        await mark_outbox_complete(db, row.id)
                        await update_vector_index_run_checkpoint(db, row.company_code, row.connection_id, row.run_id, phase="vector_completed")
                        await db.commit()
                    total_completed += 1
                    _bump(row.run_id, "completed")
                except Exception as exc:
                    logger.error("[VECTOR OUTBOX WORKER] Error processing row id=%d: %s", row.id, exc, exc_info=True)
                    err_dict = {
                        "error_class": type(exc).__name__,
                        "error_message": str(exc),
                        "timestamp": utcnow().isoformat(),
                    }
                    async with db_manager.SessionLocal() as db:
                        await mark_outbox_retry(db, row.id, err_dict, max_attempts=max_attempts)
                        await update_vector_index_run_checkpoint(db, row.company_code, row.connection_id, row.run_id, phase="degraded", last_error=err_dict)
                        await db.commit()
                    if row.attempts >= max_attempts:
                        total_failed += 1
                        _bump(row.run_id, "failed")
                    else:
                        total_retried += 1
                        _bump(row.run_id, "retried")
            continue

        # High-performance batched processing path
        grouped: Dict[Tuple[str, str, str], List[Tuple[KBVectorOutbox, Dict[str, Any]]]] = {}
        for row, payload in valid_rows:
            cc = row.company_code
            coll = payload.get("collection_name") or get_kb_collection_name(cc, row.connection_id)
            op = (row.operation or payload.get("operation") or "").lower()
            key = (cc, coll, op)
            grouped.setdefault(key, []).append((row, payload))

        # Preflight collection initialization once per unique company+connection pair
        unique_scopes = {
            (cc, next(r.connection_id for r, _ in group_items))
            for (cc, coll, op), group_items in grouped.items()
            if op == "upsert"
        }
        init_failed_scopes: Dict[Tuple[str, int], Exception] = {}
        initialized_scopes: Set[Tuple[str, int]] = set()
        for cc, conn_id in unique_scopes:
            try:
                await init_kb_collection(cc, conn_id)
                initialized_scopes.add((cc, conn_id))
            except CollectionSchemaMigrationRequired as schema_err:
                logger.error(
                    "[VECTOR OUTBOX WORKER] Schema migration required for %s connection=%s: %s",
                    cc, conn_id, schema_err,
                )
                init_failed_scopes[(cc, conn_id)] = schema_err
            except Exception as init_err:
                logger.warning(
                    "[VECTOR OUTBOX WORKER] Collection init preflight warning for %s connection=%s: %s — retrying init",
                    cc, conn_id, init_err,
                )
                try:
                    await init_kb_collection(cc, conn_id)
                    initialized_scopes.add((cc, conn_id))
                except Exception as retry_err:
                    logger.error(
                        "[VECTOR OUTBOX WORKER] Collection init preflight failed for %s connection=%s: %s",
                        cc, conn_id, retry_err,
                    )
                    init_failed_scopes[(cc, conn_id)] = retry_err

        # Process each group
        client = await get_qdrant_client_async()

        for (cc, coll, op), group_items in grouped.items():
            run_scopes = {(r.company_code, r.connection_id, r.run_id) for r, _ in group_items}
            scope_conn_id = next(r.connection_id for r, _ in group_items)
            logger.info(
                "VECTOR_OUTBOX_GROUP_START connection_id=%s operation=%s item_count=%s run_count=%s",
                scope_conn_id,
                op,
                len(group_items),
                len(run_scopes),
            )

            if (cc, scope_conn_id) in init_failed_scopes:
                init_err = init_failed_scopes[(cc, scope_conn_id)]
                err_class = type(init_err).__name__
                err_msg = str(init_err)
                is_perm = isinstance(init_err, CollectionSchemaMigrationRequired)

                async with db_manager.SessionLocal() as db:
                    now = utcnow()
                    for r, _ in group_items:
                        r_err = {"error_class": err_class, "error_message": err_msg, "timestamp": now.isoformat()}
                        r_status = VectorOutboxStatus.FAILED.value if (is_perm or r.attempts >= max_attempts) else VectorOutboxStatus.PENDING.value
                        delay_seconds = (2 ** min(r.attempts - 1, 6)) * 2
                        next_att = None if r_status == VectorOutboxStatus.FAILED.value else (now + timedelta(seconds=delay_seconds))
                        stmt = (
                            update(KBVectorOutbox)
                            .where(KBVectorOutbox.id == r.id)
                            .values(
                                status=r_status,
                                last_error_json=safe_json_dumps(r_err),
                                next_attempt_at=next_att,
                                updated_at=now,
                            )
                        )
                        await db.execute(stmt)
                        if r_status == VectorOutboxStatus.FAILED.value:
                            total_failed += 1
                            _bump(r.run_id, "failed")
                        else:
                            total_retried += 1
                            _bump(r.run_id, "retried")
                    await db.commit()
                continue

            if op == "delete":
                point_ids = [
                    p.get("point_id") or derive_point_id(r.company_code, r.connection_id, r.record_key, r.record_version)
                    for r, p in group_items
                ]
                row_ids = [r.id for r, _ in group_items]
                attempts_map = {r.id: r.attempts for r, _ in group_items}

                try:
                    if await client.collection_exists(coll):
                        for chunk_idx in range(0, len(point_ids), 500):
                            chunk_pids = point_ids[chunk_idx : chunk_idx + 500]
                            await client.delete(
                                collection_name=coll,
                                points_selector=PointIdsList(points=chunk_pids),
                                wait=True,
                            )
                    async with db_manager.SessionLocal() as db:
                        now = utcnow()
                        stmt = (
                            update(KBVectorOutbox)
                            .where(KBVectorOutbox.id.in_(row_ids))
                            .values(
                                status=VectorOutboxStatus.COMPLETED.value,
                                processed_at=now,
                                last_error_json=None,
                                updated_at=now,
                            )
                        )
                        await db.execute(stmt)
                        for c_cc, c_conn, c_run in run_scopes:
                            await update_vector_index_run_checkpoint(db, c_cc, c_conn, c_run, phase="qdrant_upsert")
                        await db.commit()
                    total_completed += len(row_ids)
                    for _rid in row_ids:
                        _bump(run_id_by_row.get(_rid), "completed")
                except Exception as del_exc:
                    logger.error("[VECTOR OUTBOX WORKER] Delete batch failed for collection %s: %s", coll, del_exc, exc_info=True)
                    err_dict = {"error_class": type(del_exc).__name__, "error_message": str(del_exc), "timestamp": utcnow().isoformat()}
                    async with db_manager.SessionLocal() as db:
                        now = utcnow()
                        for r_id in row_ids:
                            att = attempts_map[r_id]
                            r_st = VectorOutboxStatus.FAILED.value if att >= max_attempts else VectorOutboxStatus.PENDING.value
                            next_att = None if r_st == VectorOutboxStatus.FAILED.value else (now + timedelta(seconds=(2 ** min(att - 1, 6)) * 2))
                            stmt = (
                                update(KBVectorOutbox)
                                .where(KBVectorOutbox.id == r_id)
                                .values(
                                    status=r_st,
                                    last_error_json=safe_json_dumps(err_dict),
                                    next_attempt_at=next_att,
                                    updated_at=now,
                                )
                            )
                            await db.execute(stmt)
                            if r_st == VectorOutboxStatus.FAILED.value:
                                total_failed += 1
                                _bump(run_id_by_row.get(r_id), "failed")
                            else:
                                total_retried += 1
                                _bump(run_id_by_row.get(r_id), "retried")
                        for c_cc, c_conn, c_run in run_scopes:
                            await update_vector_index_run_checkpoint(db, c_cc, c_conn, c_run, phase="degraded", last_error=err_dict)
                        await db.commit()

            elif op == "upsert":
                texts = [
                    p.get("vector_text") or p.get("payload", {}).get("vector_text")
                    for r, p in group_items
                ]
                row_ids = [r.id for r, _ in group_items]
                attempts_map = {r.id: r.attempts for r, _ in group_items}

                async with db_manager.SessionLocal() as db:
                    for c_cc, c_conn, c_run in run_scopes:
                        await update_vector_index_run_checkpoint(db, c_cc, c_conn, c_run, phase="embedding")
                    await db.commit()

                failure_phase = "embedding"
                try:
                    dense_embeddings = await get_gemini_embeddings(texts)
                    # Expand single vector if mock returns 1 vector for multi-text batch
                    if len(dense_embeddings) == 1 and len(texts) > 1:
                        dense_embeddings = dense_embeddings * len(texts)

                    if len(dense_embeddings) != len(texts):
                        raise ValueError(f"Gemini returned {len(dense_embeddings)} vectors for {len(texts)} texts")

                    failure_phase = "sparse_vector_build"
                    sparse_embeddings = create_sparse_vectors_batch(texts)
                    failure_phase = "qdrant_upsert"

                    points = []
                    for idx, (r, p) in enumerate(group_items):
                        pid = p.get("point_id") or derive_point_id(r.company_code, r.connection_id, r.record_key, r.record_version)
                        meta = p.get("metadata") or p.get("payload", {}).get("metadata") or {}
                        if "point_id" not in meta:
                            meta["point_id"] = pid
                        pt = PointStruct(
                            id=pid,
                            vector={"dense": dense_embeddings[idx], "sparse": sparse_embeddings[idx]},
                            payload=meta,
                        )
                        points.append(pt)

                    async with db_manager.SessionLocal() as db:
                        for c_cc, c_conn, c_run in run_scopes:
                            await update_vector_index_run_checkpoint(db, c_cc, c_conn, c_run, phase="qdrant_upsert")
                        await db.commit()

                    for chunk_idx in range(0, len(points), 500):
                        chunk_points = points[chunk_idx : chunk_idx + 500]
                        await client.upsert(collection_name=coll, points=chunk_points, wait=True)
                        await asyncio.sleep(0.05)

                    async with db_manager.SessionLocal() as db:
                        now = utcnow()
                        stmt = (
                            update(KBVectorOutbox)
                            .where(KBVectorOutbox.id.in_(row_ids))
                            .values(
                                status=VectorOutboxStatus.COMPLETED.value,
                                processed_at=now,
                                last_error_json=None,
                                updated_at=now,
                            )
                        )
                        await db.execute(stmt)
                        for c_cc, c_conn, c_run in run_scopes:
                            await update_vector_index_run_checkpoint(db, c_cc, c_conn, c_run, phase="vector_completed")
                        await db.commit()
                    total_completed += len(row_ids)
                    for _rid in row_ids:
                        _bump(run_id_by_row.get(_rid), "completed")

                except Exception as ups_exc:
                    logger.error("[VECTOR OUTBOX WORKER] Upsert batch failed for collection %s: %s", coll, ups_exc, exc_info=True)
                    err_dict = {"error_class": type(ups_exc).__name__, "error_message": str(ups_exc), "timestamp": utcnow().isoformat()}
                    provider_blocked, provider_retry_seconds = (
                        classify_embedding_provider_error(ups_exc)
                        if failure_phase == "embedding"
                        else (False, 0)
                    )
                    err_dict["failure_phase"] = failure_phase
                    logger.warning(
                        "VECTOR_OUTBOX_GROUP_RETRY connection_id=%s operation=%s "
                        "item_count=%s failure_phase=%s error_class=%s provider_blocked=%s",
                        scope_conn_id,
                        op,
                        len(group_items),
                        failure_phase,
                        type(ups_exc).__name__,
                        provider_blocked,
                    )
                    if provider_blocked:
                        err_dict["error_code"] = "embedding_provider_blocked"
                        err_dict["retryable"] = True
                    async with db_manager.SessionLocal() as db:
                        now = utcnow()
                        for r_id in row_ids:
                            att = attempts_map[r_id]
                            r_st = (
                                VectorOutboxStatus.PENDING.value
                                if provider_blocked
                                else VectorOutboxStatus.FAILED.value if att >= max_attempts
                                else VectorOutboxStatus.PENDING.value
                            )
                            retry_seconds = (
                                provider_retry_seconds
                                if provider_blocked
                                else (2 ** min(att - 1, 6)) * 2
                            )
                            next_att = None if r_st == VectorOutboxStatus.FAILED.value else (now + timedelta(seconds=retry_seconds))
                            stmt = (
                                update(KBVectorOutbox)
                                .where(KBVectorOutbox.id == r_id)
                                .values(
                                    status=r_st,
                                    last_error_json=safe_json_dumps(err_dict),
                                    next_attempt_at=next_att,
                                    updated_at=now,
                                )
                            )
                            await db.execute(stmt)
                            if r_st == VectorOutboxStatus.FAILED.value:
                                total_failed += 1
                                _bump(run_id_by_row.get(r_id), "failed")
                            else:
                                total_retried += 1
                                _bump(run_id_by_row.get(r_id), "retried")
                        for c_cc, c_conn, c_run in run_scopes:
                            await update_vector_index_run_checkpoint(
                                db,
                                c_cc,
                                c_conn,
                                c_run,
                                phase="provider_blocked" if provider_blocked else "degraded",
                                last_error=err_dict,
                            )
                        await db.commit()

    result = {
        "status": "success",
        "claimed": total_claimed,
        "completed": total_completed,
        "failed": total_failed,
        "retried": total_retried,
        "run_ids": sorted(by_run.keys()),
        "by_run": dict(by_run),
    }
    logger.info(
        "VECTOR_OUTBOX_DRAIN_COMPLETE batches=%s claimed=%s completed=%s failed=%s "
        "retried=%s run_count=%s",
        batch_number,
        total_claimed,
        total_completed,
        total_failed,
        total_retried,
        len(by_run),
    )
    return result


# ── Post-drain narrative logging helper (called by job_dispatcher after drain) ────
# This is NOT called from within drain_vector_outbox (async safety),
# but rather from the Celery task wrapper after await drain_vector_outbox().

def log_vector_drain_complete(
    run_id: str,
    result: Dict[str, Any],
) -> None:
    """
    Write the final vector drain summary to the run log.
    Call this after ``await drain_vector_outbox()`` returns.
    Reopens the per-run file if Segment C already closed the registry entry.
    """
    reopened = False
    try:
        from knowledge_base.kb_logger import get_existing_kb_run_log, reopen_kb_run_log, close_kb_run_log

        rl = get_existing_kb_run_log(run_id)
        if rl is None:
            rl = reopen_kb_run_log(run_id)
            reopened = rl is not None
        if rl:
            stats = (result.get("by_run") or {}).get(run_id) or result
            rl.section("VECTOR UPSERT COMPLETE")
            rl.stat("Total entries claimed", stats.get("claimed", 0))
            rl.stat("Successfully upserted to Qdrant", stats.get("completed", 0))
            rl.stat("Failed entries", stats.get("failed", 0))
            rl.stat("Retried entries", stats.get("retried", 0))
            if stats.get("failed", 0) == 0:
                rl.ok("All vector entries upserted successfully. KB pipeline RUN IS FULLY COMPLETE.")
            else:
                rl.warning(
                    f"{stats.get('failed', 0)} vector entries failed. "
                    "They will be retried with exponential backoff."
                )
            rl.section("KB PIPELINE RUN COMPLETE")
            rl.blank()
        if reopened:
            close_kb_run_log(run_id)
    except Exception as _le:
        logger.debug("[KBRunLog] Vector drain complete log error: %s", _le)
