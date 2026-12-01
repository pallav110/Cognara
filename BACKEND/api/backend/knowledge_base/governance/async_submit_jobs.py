"""
Async HITL answer batches and Final Review submit (Issue 2).

Payload and status live on run.plan_json under ``async_submit_jobs`` — no migration.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any, Awaitable, Callable, Dict, List, Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from knowledge_base.governance.constants import Gate, WorkflowState
from knowledge_base.governance.utils import safe_json_dumps, safe_json_loads, utcnow
from models import KBHitlQueue, KBPipelineRun

logger = logging.getLogger(__name__)

ASYNC_SUBMIT_PLAN_KEY = "async_submit_jobs"

JOB_STATUS_PENDING = "pending"
JOB_STATUS_BUILDING = "building"
JOB_STATUS_READY = "ready"
JOB_STATUS_FAILED = "failed"

HITL_GATES = frozenset(
    {
        Gate.JOIN_CLARIFICATION.value,
        Gate.SEMANTIC_CLARIFICATION.value,
    }
)
FINAL_REVIEW_JOB_KEY = "final_review"

ProgressCallback = Callable[[str, int, int], Awaitable[None]]


def compute_final_review_submit_progress_percent(
    phase: str,
    completed_units: int,
    total_units: int,
) -> int:
    """Map worker phase + units to 0–99% for async final-review submit UI."""
    phase_key = str(phase or "").strip().lower()
    total = max(0, int(total_units or 0))
    done = max(0, int(completed_units or 0))
    if phase_key == "prepare":
        return 5
    if phase_key == "loading":
        return 7 if done else 6
    if phase_key == "locking":
        return 9 if done else 8
    if phase_key == "staging":
        if total <= 0:
            return 10
        return 10 + min(34, int(34 * done / total))
    if phase_key == "validating":
        if total <= 0:
            return 45
        return 45 + min(34, int(34 * done / total))
    if phase_key == "applying":
        if total <= 0:
            return 80
        return 80 + min(17, int(17 * done / total))
    if phase_key == "finalizing":
        return 98
    return 0


def _plan_dict(run: Any) -> Dict[str, Any]:
    plan = safe_json_loads(getattr(run, "plan_json", None), default={}) or {}
    return plan if isinstance(plan, dict) else {}


def _write_plan(run: Any, plan: Dict[str, Any]) -> None:
    run.plan_json = safe_json_dumps(plan)


def get_async_submit_job(run: Any, job_key: str) -> Dict[str, Any]:
    block = _plan_dict(run).get(ASYNC_SUBMIT_PLAN_KEY) or {}
    if not isinstance(block, dict):
        return {}
    entry = block.get(job_key)
    return entry if isinstance(entry, dict) else {}


def _submit_progress_redis_key(run_id: str, job_key: str) -> str:
    return f"kb:async_submit_progress:{run_id}:{job_key}"


async def write_submit_progress_redis(
    run_id: str,
    job_key: str,
    progress: Dict[str, Any],
) -> None:
    """Out-of-band progress while the worker holds FOR UPDATE on the run row."""
    from config import settings

    ttl = int(getattr(settings, "KB_FINAL_REVIEW_SUBMIT_REDIS_TTL_SECONDS", 86400) or 86400)
    key = _submit_progress_redis_key(run_id, job_key)
    try:
        from services.cache import redis_manager

        await redis_manager.connect()
        client = redis_manager.redis_client
        if client is None:
            return
        await client.setex(key, ttl, safe_json_dumps(progress))
    except Exception:
        logger.debug(
            "async_submit: redis progress write failed run_id=%s job=%s",
            run_id,
            job_key,
            exc_info=True,
        )


async def read_submit_progress_redis(run_id: str, job_key: str) -> Optional[Dict[str, Any]]:
    key = _submit_progress_redis_key(run_id, job_key)
    try:
        from services.cache import redis_manager

        await redis_manager.connect()
        client = redis_manager.redis_client
        if client is None:
            return None
        raw = await client.get(key)
        if not raw:
            return None
        text = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
        loaded = safe_json_loads(text, default=None)
        return loaded if isinstance(loaded, dict) else None
    except Exception:
        logger.debug(
            "async_submit: redis progress read failed run_id=%s job=%s",
            run_id,
            job_key,
            exc_info=True,
        )
        return None


async def clear_submit_progress_redis(run_id: str, job_key: str) -> None:
    key = _submit_progress_redis_key(run_id, job_key)
    try:
        from services.cache import redis_manager

        await redis_manager.connect()
        client = redis_manager.redis_client
        if client is None:
            return
        await client.delete(key)
    except Exception:
        logger.debug(
            "async_submit: redis progress clear failed run_id=%s job=%s",
            run_id,
            job_key,
            exc_info=True,
        )


async def merge_async_submit_jobs_for_response(
    run_id: str,
    public: Dict[str, Any],
) -> Dict[str, Any]:
    """Overlay live submit_progress from Redis when plan_json is uncommitted in the worker."""
    if not public:
        return public
    merged: Dict[str, Any] = {}
    for key, entry in public.items():
        if not isinstance(entry, dict):
            merged[key] = entry
            continue
        out_entry = dict(entry)
        if job_is_in_flight(out_entry):
            redis_prog = await read_submit_progress_redis(run_id, str(key))
            if isinstance(redis_prog, dict) and redis_prog:
                out_entry["submit_progress"] = redis_prog
        merged[key] = out_entry
    return merged


def get_async_submit_jobs_for_response(run: Any) -> Dict[str, Any]:
    block = _plan_dict(run).get(ASYNC_SUBMIT_PLAN_KEY) or {}
    if not isinstance(block, dict):
        return {}
    public: Dict[str, Any] = {}
    for key, entry in block.items():
        if not isinstance(entry, dict):
            continue
        public[key] = {
            "status": entry.get("status"),
            "submission_id": entry.get("submission_id"),
            "total": entry.get("total"),
            "answered_count": entry.get("answered_count"),
            "error": entry.get("error"),
            "error_code": entry.get("error_code"),
            "submitted_at": entry.get("submitted_at"),
            "finished_at": entry.get("finished_at"),
            "submit_progress": entry.get("submit_progress"),
        }
    return public


def job_is_in_flight(entry: Optional[Dict[str, Any]]) -> bool:
    if not entry:
        return False
    return str(entry.get("status") or "") in (JOB_STATUS_PENDING, JOB_STATUS_BUILDING)


async def count_pending_hitl_questions(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    run_id: str,
    gate: str,
    round_num: int,
) -> int:
    stmt = (
        select(func.count())
        .select_from(KBHitlQueue)
        .where(
            KBHitlQueue.company_code == company_code,
            KBHitlQueue.connection_id == connection_id,
            KBHitlQueue.run_id == run_id,
            KBHitlQueue.gate == gate,
            KBHitlQueue.round == round_num,
            KBHitlQueue.status == "pending",
            KBHitlQueue.blocking == 1,
        )
    )
    result = await db.execute(stmt)
    return int(result.scalar() or 0)


def persist_hitl_answer_submission(
    run: KBPipelineRun,
    *,
    gate: str,
    submission_json: str,
    answered_by: int,
    total: int,
) -> str:
    submission_id = f"asub_{uuid.uuid4().hex[:16]}"
    plan = _plan_dict(run)
    block = plan.setdefault(ASYNC_SUBMIT_PLAN_KEY, {})
    if not isinstance(block, dict):
        block = {}
        plan[ASYNC_SUBMIT_PLAN_KEY] = block
    block[gate] = {
        "status": JOB_STATUS_PENDING,
        "submission_id": submission_id,
        "gate": gate,
        "submission_json": submission_json,
        "answered_by": answered_by,
        "total": total,
        "answered_count": 0,
        "submitted_at": utcnow().isoformat(),
        "finished_at": None,
        "error": None,
    }
    _write_plan(run, plan)
    return submission_id


def persist_final_review_submission(
    run: KBPipelineRun,
    *,
    submission_json: str,
    answered_by: int,
    decision_count: int,
    submission_redis_key: Optional[str] = None,
    submission_id: Optional[str] = None,
) -> str:
    submission_id = submission_id or f"frsub_{uuid.uuid4().hex[:16]}"
    plan = _plan_dict(run)
    block = plan.setdefault(ASYNC_SUBMIT_PLAN_KEY, {})
    if not isinstance(block, dict):
        block = {}
        plan[ASYNC_SUBMIT_PLAN_KEY] = block
    entry: Dict[str, Any] = {
        "status": JOB_STATUS_PENDING,
        "submission_id": submission_id,
        "answered_by": answered_by,
        "total": decision_count,
        "answered_count": 0,
        "submitted_at": utcnow().isoformat(),
        "finished_at": None,
        "error": None,
        "error_code": None,
    }
    if submission_redis_key:
        entry["submission_redis_key"] = submission_redis_key
    else:
        entry["submission_json"] = submission_json
    block[FINAL_REVIEW_JOB_KEY] = entry
    _write_plan(run, plan)
    return submission_id


async def maybe_offload_final_review_submission_json(
    submission_id: str,
    submission_json: str,
    decision_count: int,
) -> Optional[str]:
    """Store large submit bodies in Redis; return key or None to keep inline plan_json."""
    from config import settings

    threshold = int(getattr(settings, "KB_FINAL_REVIEW_ASYNC_SUBMIT_REDIS_THRESHOLD", 500) or 500)
    if decision_count < threshold:
        return None
    ttl = int(getattr(settings, "KB_FINAL_REVIEW_SUBMIT_REDIS_TTL_SECONDS", 86400) or 86400)
    key = f"kb:fr_submit:{submission_id}"
    try:
        from services.cache import redis_manager

        await redis_manager.connect()
        client = redis_manager.redis_client
        if client is None:
            return None
        await client.setex(key, ttl, submission_json)
        return key
    except Exception:
        logger.warning(
            "final_review_submit: redis offload failed submission_id=%s",
            submission_id,
            exc_info=True,
        )
        return None


async def resolve_final_review_submission_json(job: Dict[str, Any]) -> str:
    redis_key = job.get("submission_redis_key")
    if redis_key:
        try:
            from services.cache import redis_manager

            await redis_manager.connect()
            client = redis_manager.redis_client
            if client is not None:
                raw = await client.get(redis_key)
                if raw:
                    return raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
        except Exception:
            logger.warning(
                "final_review_submit: redis load failed key=%s",
                redis_key,
                exc_info=True,
            )
    return str(job.get("submission_json") or "")


def _set_job_status(
    run: KBPipelineRun,
    job_key: str,
    *,
    status: str,
    answered_count: Optional[int] = None,
    error: Optional[str] = None,
    extra: Optional[Dict[str, Any]] = None,
) -> None:
    plan = _plan_dict(run)
    block = plan.get(ASYNC_SUBMIT_PLAN_KEY) or {}
    if not isinstance(block, dict):
        return
    entry = block.get(job_key)
    if not isinstance(entry, dict):
        return
    entry["status"] = status
    entry["updated_at"] = utcnow().isoformat()
    if answered_count is not None:
        entry["answered_count"] = answered_count
    if error is not None:
        entry["error"] = (error or "")[:500]
    if status in (JOB_STATUS_READY, JOB_STATUS_FAILED):
        entry["finished_at"] = utcnow().isoformat()
    if extra:
        entry.update(extra)
    block[job_key] = entry
    plan[ASYNC_SUBMIT_PLAN_KEY] = block
    _write_plan(run, plan)


async def _load_run(db: AsyncSession, run_id: str) -> Optional[KBPipelineRun]:
    result = await db.execute(select(KBPipelineRun).where(KBPipelineRun.run_id == run_id))
    return result.scalar_one_or_none()


def _write_async_submit_progress_on_run(
    run: KBPipelineRun,
    job_key: str,
    *,
    phase: str,
    completed_units: int,
    total_units: int,
) -> bool:
    """Update submit_progress on an loaded run row. Returns True when plan_json changed."""
    percent = compute_final_review_submit_progress_percent(phase, completed_units, total_units)
    plan = _plan_dict(run)
    block = plan.get(ASYNC_SUBMIT_PLAN_KEY) or {}
    if not isinstance(block, dict):
        return False
    entry = block.get(job_key)
    if not isinstance(entry, dict):
        return False
    if str(entry.get("status") or "") not in (JOB_STATUS_PENDING, JOB_STATUS_BUILDING):
        return False
    prev = entry.get("submit_progress") if isinstance(entry.get("submit_progress"), dict) else {}
    prev_pct = int(prev.get("percent") or -1)
    if prev_pct == percent and str(prev.get("phase") or "") == str(phase):
        return False
    entry["submit_progress"] = {
        "phase": phase,
        "completed_units": int(completed_units),
        "total_units": int(total_units),
        "percent": percent,
        "updated_at": utcnow().isoformat(),
    }
    block[job_key] = entry
    plan[ASYNC_SUBMIT_PLAN_KEY] = block
    _write_plan(run, plan)
    return True


async def persist_async_submit_progress(
    run_id: str,
    job_key: str,
    *,
    phase: str,
    completed_units: int,
    total_units: int,
    db: Optional[AsyncSession] = None,
) -> None:
    """
    Persist in-flight progress on async_submit_jobs.

    Live UI progress is written to Redis (same pattern as large submission offload).

    When ``db`` is the worker session that already holds ``FOR UPDATE`` on the run,
    only Redis is written: a separate session would block on MySQL lock wait (error 1205),
    and re-reading/flushing the multi-MB plan_json on the locked session is invisible to
    readers until commit while dominating submit wall-clock time.
    """
    from config.database import db_manager

    progress_payload = {
        "phase": phase,
        "completed_units": int(completed_units),
        "total_units": int(total_units),
        "percent": compute_final_review_submit_progress_percent(
            phase, completed_units, total_units
        ),
        "updated_at": utcnow().isoformat(),
    }
    await write_submit_progress_redis(run_id, job_key, progress_payload)

    async def _apply(session: AsyncSession, *, commit: bool) -> None:
        run = await _load_run(session, run_id)
        if run is None:
            return
        if not _write_async_submit_progress_on_run(
            run,
            job_key,
            phase=phase,
            completed_units=completed_units,
            total_units=total_units,
        ):
            return
        if commit:
            await session.commit()
        else:
            await session.flush()

    if db is not None:
        return

    if db_manager.SessionLocal is None:
        await db_manager.initialize_connection()

    async with db_manager.SessionLocal() as session:
        await _apply(session, commit=True)


async def execute_process_hitl_answer_batch(run_id: str, gate: str) -> Dict[str, Any]:
    from config.database import db_manager
    from knowledge_base.governance.answer_service import BatchValidationError, submit_gate1_answers, submit_gate2_answers
    from knowledge_base.hitl.schemas import ClarificationAnswerBatch
    from services.job_dispatcher import dispatch_kb_segment_b1, dispatch_kb_segment_b2

    if gate not in HITL_GATES:
        return {"status": "error", "reason": "invalid_gate", "gate": gate}

    if db_manager.SessionLocal is None:
        await db_manager.initialize_connection()

    async with db_manager.SessionLocal() as db:
        run = await _load_run(db, run_id)
        if run is None:
            return {"status": "error", "reason": "run_not_found", "run_id": run_id}

        job = get_async_submit_job(run, gate)
        if not job or not job.get("submission_json"):
            return {"status": "error", "reason": "no_submission", "run_id": run_id, "gate": gate}

        _set_job_status(run, gate, status=JOB_STATUS_BUILDING)
        await db.commit()

        company_code = run.company_code
        connection_id = run.connection_id
        answered_by = int(job.get("answered_by") or 0)
        try:
            batch = ClarificationAnswerBatch.model_validate_json(job["submission_json"])
            if gate == Gate.JOIN_CLARIFICATION.value:
                result = await submit_gate1_answers(
                    db,
                    company_code=company_code,
                    connection_id=connection_id,
                    run_id=run_id,
                    submission=batch,
                    answered_by=answered_by,
                )
                await db.commit()
                dispatch_status = "failed"
                try:
                    dispatch_result = await dispatch_kb_segment_b1(run_id)
                    dispatch_status = dispatch_result.get("status", "failed")
                except Exception:
                    logger.warning(
                        "[async_submit] B1 dispatch failed run_id=%s", run_id, exc_info=True
                    )
                run = await _load_run(db, run_id)
                if run:
                    _set_job_status(
                        run,
                        gate,
                        status=JOB_STATUS_READY,
                        answered_count=result.answered_count,
                        extra={"next_state": result.next_state, "dispatch_status": dispatch_status},
                    )
                    await db.commit()
                return {
                    "status": JOB_STATUS_READY,
                    "run_id": run_id,
                    "gate": gate,
                    "answered_count": result.answered_count,
                    "dispatch_status": dispatch_status,
                }

            result = await submit_gate2_answers(
                db,
                company_code=company_code,
                connection_id=connection_id,
                run_id=run_id,
                submission=batch,
                answered_by=answered_by,
            )
            await db.commit()
            changed_keys = list(getattr(result, "changed_record_keys", []) or [])
            dispatch_status = "failed"
            try:
                dispatch_result = await dispatch_kb_segment_b2(
                    run_id=run_id,
                    changed_record_keys=changed_keys,
                )
                dispatch_status = dispatch_result.get("status", "failed")
            except Exception:
                logger.warning(
                    "[async_submit] B2 dispatch failed run_id=%s", run_id, exc_info=True
                )
            run = await _load_run(db, run_id)
            if run:
                _set_job_status(
                    run,
                    gate,
                    status=JOB_STATUS_READY,
                    answered_count=result.answered_count,
                    extra={
                        "workflow_state": result.workflow_state,
                        "dispatch_status": dispatch_status,
                    },
                )
                await db.commit()
            return {
                "status": JOB_STATUS_READY,
                "run_id": run_id,
                "gate": gate,
                "answered_count": result.answered_count,
                "dispatch_status": dispatch_status,
            }
        except BatchValidationError as exc:
            await db.rollback()
            run = await _load_run(db, run_id)
            if run:
                _set_job_status(run, gate, status=JOB_STATUS_FAILED, error=str(exc))
                await db.commit()
            return {"status": JOB_STATUS_FAILED, "run_id": run_id, "gate": gate, "error": str(exc)}
        except Exception as exc:
            await db.rollback()
            logger.warning(
                "[async_submit] hitl batch failed run_id=%s gate=%s",
                run_id,
                gate,
                exc_info=True,
            )
            run = await _load_run(db, run_id)
            if run:
                _set_job_status(run, gate, status=JOB_STATUS_FAILED, error=type(exc).__name__)
                await db.commit()
            return {
                "status": JOB_STATUS_FAILED,
                "run_id": run_id,
                "gate": gate,
                "error": type(exc).__name__,
            }


async def execute_process_final_review_submit(run_id: str) -> Dict[str, Any]:
    from config.database import db_manager
    from knowledge_base.governance.review_service import (
        ReviewConflictError,
        ReviewValidationError,
        submit_final_review,
    )
    from knowledge_base.hitl.schemas import FinalReviewSubmission
    from services.job_dispatcher import dispatch_kb_segment_c

    if db_manager.SessionLocal is None:
        await db_manager.initialize_connection()

    async with db_manager.SessionLocal() as db:
        run = await _load_run(db, run_id)
        if run is None:
            return {"status": "error", "reason": "run_not_found", "run_id": run_id}

        job = get_async_submit_job(run, FINAL_REVIEW_JOB_KEY)
        submission_raw = await resolve_final_review_submission_json(job or {})
        if not job or not submission_raw:
            return {"status": "error", "reason": "no_submission", "run_id": run_id}

        _set_job_status(run, FINAL_REVIEW_JOB_KEY, status=JOB_STATUS_BUILDING)
        await db.commit()

        answered_by = int(job.get("answered_by") or 0)
        try:
            submission = FinalReviewSubmission.model_validate_json(submission_raw)
            decision_total = len(submission.decisions or [])

            async def _progress(phase: str, completed_units: int, total_units: int) -> None:
                await persist_async_submit_progress(
                    run_id,
                    FINAL_REVIEW_JOB_KEY,
                    phase=phase,
                    completed_units=completed_units,
                    total_units=total_units or decision_total,
                    db=db,
                )

            await _progress("prepare", 0, decision_total)
            result = await submit_final_review(
                db,
                company_code=run.company_code,
                connection_id=run.connection_id,
                run_id=run_id,
                submission=submission,
                actor_id=answered_by,
                progress_callback=_progress,
            )
            await _progress("finalizing", decision_total, decision_total)
            await db.commit()

            dispatch_status = None
            next_state = result.get("state")
            if next_state == WorkflowState.PUBLISH_QUEUED.value:
                dispatch_status = "failed"
                try:
                    dispatch_result = await dispatch_kb_segment_c(run_id=run_id)
                    dispatch_status = dispatch_result.get("status", "failed")
                except Exception:
                    logger.warning(
                        "[async_submit] Segment C dispatch failed run_id=%s",
                        run_id,
                        exc_info=True,
                    )

            run = await _load_run(db, run_id)
            if run:
                _set_job_status(
                    run,
                    FINAL_REVIEW_JOB_KEY,
                    status=JOB_STATUS_READY,
                    answered_count=len(submission.decisions or []),
                    extra={"state": next_state, "dispatch_status": dispatch_status},
                )
                await db.commit()
            await clear_submit_progress_redis(run_id, FINAL_REVIEW_JOB_KEY)
            return {
                "status": JOB_STATUS_READY,
                "run_id": run_id,
                "state": next_state,
                "dispatch_status": dispatch_status,
            }
        except (ReviewValidationError, ReviewConflictError) as exc:
            await db.rollback()
            run = await _load_run(db, run_id)
            if run:
                code = getattr(exc, "code", None) or (
                    "validation_error" if isinstance(exc, ReviewValidationError) else "conflict"
                )
                _set_job_status(
                    run,
                    FINAL_REVIEW_JOB_KEY,
                    status=JOB_STATUS_FAILED,
                    error=str(exc),
                    extra={"error_code": code},
                )
                await db.commit()
            await clear_submit_progress_redis(run_id, FINAL_REVIEW_JOB_KEY)
            return {
                "status": JOB_STATUS_FAILED,
                "run_id": run_id,
                "error": str(exc),
                "error_code": getattr(exc, "code", None),
            }
        except Exception as exc:
            await db.rollback()
            logger.warning(
                "[async_submit] final review submit failed run_id=%s",
                run_id,
                exc_info=True,
            )
            run = await _load_run(db, run_id)
            if run:
                err_text = str(exc).strip() or type(exc).__name__
                _set_job_status(
                    run,
                    FINAL_REVIEW_JOB_KEY,
                    status=JOB_STATUS_FAILED,
                    error=err_text[:500],
                    extra={"error_code": "worker_error"},
                )
                await db.commit()
            await clear_submit_progress_redis(run_id, FINAL_REVIEW_JOB_KEY)
            err_text = str(exc).strip() or type(exc).__name__
            return {"status": JOB_STATUS_FAILED, "run_id": run_id, "error": err_text[:500]}


async def enqueue_hitl_answer_batch(run_id: str, gate: str) -> Dict[str, Any]:
    from services.job_dispatcher import dispatch_kb_hitl_answer_batch

    result = await dispatch_kb_hitl_answer_batch(run_id, gate=gate)
    return result if isinstance(result, dict) else {"status": "unknown"}


async def enqueue_final_review_submit(run_id: str) -> Dict[str, Any]:
    from services.job_dispatcher import dispatch_kb_final_review_submit

    result = await dispatch_kb_final_review_submit(run_id)
    return result if isinstance(result, dict) else {"status": "unknown"}
