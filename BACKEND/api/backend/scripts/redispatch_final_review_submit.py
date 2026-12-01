#!/usr/bin/env python
"""
Reset a zombie/stuck async final-review submit and enqueue worker from scratch.

Keeps the existing submission payload (plan_json + Redis offload). ORM only.

Usage (from api/backend, or via docker compose exec api):
  python scripts/redispatch_final_review_submit.py --run-id RUN_ID
  python scripts/redispatch_final_review_submit.py --run-id RUN_ID --dry-run
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

_BACKEND = Path(__file__).resolve().parents[1]
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from sqlalchemy import select

from config.database import db_manager
from knowledge_base.governance.async_submit_jobs import (
    ASYNC_SUBMIT_PLAN_KEY,
    FINAL_REVIEW_JOB_KEY,
    JOB_STATUS_PENDING,
    clear_submit_progress_redis,
    enqueue_final_review_submit,
    get_async_submit_job,
    resolve_final_review_submission_json,
)
from knowledge_base.governance.constants import WorkflowState
from knowledge_base.governance.utils import safe_json_dumps, safe_json_loads, utcnow
from models import KBPipelineRun


async def redispatch(run_id: str, *, dry_run: bool = False) -> dict:
    if db_manager.SessionLocal is None:
        await db_manager.initialize_connection()

    async with db_manager.SessionLocal() as db:
        res = await db.execute(select(KBPipelineRun).where(KBPipelineRun.run_id == run_id))
        run = res.scalar_one_or_none()
        if run is None:
            return {"ok": False, "reason": "run_not_found", "run_id": run_id}

        if run.workflow_state != WorkflowState.FINAL_REVIEW.value:
            return {
                "ok": False,
                "reason": "wrong_workflow_state",
                "run_id": run_id,
                "workflow_state": run.workflow_state,
            }

        job = get_async_submit_job(run, FINAL_REVIEW_JOB_KEY)
        if not job:
            return {"ok": False, "reason": "no_final_review_async_job", "run_id": run_id}

        submission_raw = await resolve_final_review_submission_json(job)
        if not submission_raw:
            return {
                "ok": False,
                "reason": "submission_payload_missing",
                "run_id": run_id,
                "submission_id": job.get("submission_id"),
                "submission_redis_key": job.get("submission_redis_key"),
            }

        before_status = job.get("status")
        plan = safe_json_loads(run.plan_json, default={}) or {}
        block = plan.get(ASYNC_SUBMIT_PLAN_KEY) or {}
        entry = dict(block.get(FINAL_REVIEW_JOB_KEY) or job)
        entry["status"] = JOB_STATUS_PENDING
        entry["answered_count"] = 0
        entry["error"] = None
        entry["error_code"] = None
        entry["finished_at"] = None
        entry.pop("submit_progress", None)
        entry["submitted_at"] = utcnow().isoformat()
        entry["redispatched_at"] = utcnow().isoformat()
        block[FINAL_REVIEW_JOB_KEY] = entry
        plan[ASYNC_SUBMIT_PLAN_KEY] = block

        preview = {
            "ok": True,
            "dry_run": dry_run,
            "run_id": run_id,
            "company_code": run.company_code,
            "connection_id": run.connection_id,
            "workflow_state": run.workflow_state,
            "previous_status": before_status,
            "submission_id": entry.get("submission_id"),
            "total": entry.get("total"),
            "submission_bytes": len(submission_raw.encode("utf-8")),
        }

        if dry_run:
            return preview

        run.plan_json = safe_json_dumps(plan)
        await db.commit()

    await clear_submit_progress_redis(run_id, FINAL_REVIEW_JOB_KEY)
    dispatch = await enqueue_final_review_submit(run_id)
    preview["dispatch"] = dispatch
    return preview


def main() -> int:
    parser = argparse.ArgumentParser(description="Redispatch stuck final-review async submit")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    result = asyncio.run(redispatch(args.run_id, dry_run=args.dry_run))
    print(result)
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
