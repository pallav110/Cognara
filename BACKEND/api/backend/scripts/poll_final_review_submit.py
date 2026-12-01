#!/usr/bin/env python
"""Poll async final-review submit until ready/failed or stall timeout."""
from __future__ import annotations

import argparse
import asyncio
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

_BACKEND = Path(__file__).resolve().parents[1]
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from sqlalchemy import select

from config.database import db_manager
from knowledge_base.governance.async_submit_jobs import (
    FINAL_REVIEW_JOB_KEY,
    read_submit_progress_redis,
)
from knowledge_base.governance.utils import safe_json_loads
from models import KBPipelineRun

RUN_DEFAULT = "run_1aa78301183341df"


def _ts() -> str:
    return datetime.now(timezone.utc).strftime("%H:%M:%S UTC")


async def _snapshot(run_id: str) -> dict:
    await db_manager.initialize_connection()
    wf = None
    fr: dict = {}
    async with db_manager.SessionLocal() as db:
        res = await db.execute(select(KBPipelineRun).where(KBPipelineRun.run_id == run_id))
        run = res.scalar_one_or_none()
        if run:
            wf = run.workflow_state
            plan = safe_json_loads(run.plan_json, default={}) or {}
            fr = (plan.get("async_submit_jobs") or {}).get("final_review") or {}
    redis_prog = await read_submit_progress_redis(run_id, FINAL_REVIEW_JOB_KEY)
    return {"workflow": wf, "job": fr, "redis": redis_prog}


def _progress_key(snap: dict) -> str:
    fr = snap.get("job") or {}
    rp = snap.get("redis") or {}
    if isinstance(rp, dict) and rp:
        return f"{rp.get('phase')}|{rp.get('completed_units')}|{rp.get('percent')}"
    sp = fr.get("submit_progress") if isinstance(fr.get("submit_progress"), dict) else {}
    return f"{sp.get('phase')}|{sp.get('completed_units')}|{sp.get('percent')}|status={fr.get('status')}"


async def poll(
    run_id: str,
    *,
    interval_sec: int = 45,
    max_minutes: int = 150,
    stall_minutes: int = 25,
) -> int:
    if db_manager.SessionLocal is None:
        await db_manager.initialize_connection()

    start = time.monotonic()
    last_key = None
    last_change = time.monotonic()
    print(f"[{_ts()}] polling run_id={run_id} every {interval_sec}s (max {max_minutes}m, stall warn {stall_minutes}m)")

    while True:
        elapsed_min = (time.monotonic() - start) / 60.0
        if elapsed_min > max_minutes:
            print(f"[{_ts()}] STOP max_minutes={max_minutes}")
            return 2

        snap = await _snapshot(run_id)
        fr = snap.get("job") or {}
        status = str(fr.get("status") or "")
        rp = snap.get("redis") or {}
        wf = snap.get("workflow")

        if isinstance(rp, dict) and rp:
            line = (
                f"[{_ts()}] workflow={wf} job={status} "
                f"phase={rp.get('phase')} {rp.get('completed_units')}/{rp.get('total_units')} "
                f"pct={rp.get('percent')} redis_at={rp.get('updated_at')}"
            )
        else:
            sp = fr.get("submit_progress") if isinstance(fr.get("submit_progress"), dict) else {}
            line = (
                f"[{_ts()}] workflow={wf} job={status} "
                f"plan_phase={sp.get('phase')} {sp.get('completed_units')}/{sp.get('total_units')} "
                f"pct={sp.get('percent')}"
            )
        print(line, flush=True)

        if status in ("ready", "failed"):
            print(f"[{_ts()}] DONE status={status} workflow={wf} error={fr.get('error')}")
            return 0 if status == "ready" else 1

        key = _progress_key(snap)
        if key != last_key:
            last_key = key
            last_change = time.monotonic()
        elif (time.monotonic() - last_change) / 60.0 >= stall_minutes:
            print(
                f"[{_ts()}] WARN no progress change for {stall_minutes}m "
                f"(last={last_key}) — check kb-worker / celery active"
            )
            last_change = time.monotonic()

        await asyncio.sleep(interval_sec)


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--run-id", default=RUN_DEFAULT)
    p.add_argument("--interval", type=int, default=45)
    p.add_argument("--max-minutes", type=int, default=150)
    p.add_argument("--stall-minutes", type=int, default=25)
    args = p.parse_args()
    return asyncio.run(
        poll(
            args.run_id,
            interval_sec=args.interval,
            max_minutes=args.max_minutes,
            stall_minutes=args.stall_minutes,
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())
