"""
Background business-language rewrite for Final Review snapshot rows (two_phase mode).

Patches ``plan_json.final_review_snapshot.items[].display`` — no DB migration.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Dict, List, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from knowledge_base.governance.business_language_service import rewrite_review_displays
from knowledge_base.governance.final_review_snapshot_job import (
    SNAPSHOT_STATUS_READY,
    _write_snapshot_build_progress,
)
from knowledge_base.governance.review_service import (
    load_final_review_snapshot,
    persist_final_review_snapshot,
)
from knowledge_base.governance.utils import utcnow
from models import KBPipelineRun

logger = logging.getLogger(__name__)

DISPLAY_REWRITE_PENDING = "pending"
DISPLAY_REWRITE_BUILDING = "building"
DISPLAY_REWRITE_READY = "ready"
DISPLAY_REWRITE_FAILED = "failed"


def get_display_rewrite_status(run: Any) -> Dict[str, Any]:
    snap = load_final_review_snapshot(run)
    if not snap:
        return {}
    block = snap.get("display_rewrite")
    return block if isinstance(block, dict) else {}


def _set_display_rewrite_status(run: KBPipelineRun, *, status: str, error: Optional[str] = None) -> None:
    snap = load_final_review_snapshot(run)
    if not snap:
        return
    block = {
        "status": status,
        "updated_at": utcnow().isoformat(),
    }
    if error:
        block["error"] = error[:500]
    persist_final_review_snapshot(
        run,
        items=list(snap.get("items") or []),
        summary=dict(snap.get("summary") or {}),
        status=str(snap.get("status") or SNAPSHOT_STATUS_READY),
        fingerprint=snap.get("fingerprint"),
        display_rewrite=block,
        preserve_display_rewrite=False,
    )


async def _load_run(db: AsyncSession, run_id: str) -> Optional[KBPipelineRun]:
    result = await db.execute(select(KBPipelineRun).where(KBPipelineRun.run_id == run_id))
    return result.scalar_one_or_none()


async def execute_final_review_display_rewrite(
    *,
    run_id: str,
    force: bool = False,
) -> Dict[str, Any]:
    from config import settings
    from config.database import db_manager

    if not getattr(settings, "KB_FINAL_REVIEW_DISPLAY_REWRITE_ENABLED", True):
        return {"status": "skipped", "reason": "disabled", "run_id": run_id}

    if db_manager.SessionLocal is None:
        await db_manager.initialize_connection()

    async with db_manager.SessionLocal() as db:
        run = await _load_run(db, run_id)
        if run is None:
            return {"status": "error", "reason": "run_not_found", "run_id": run_id}

        snap = load_final_review_snapshot(run)
        if not snap or str(snap.get("status") or "") != SNAPSHOT_STATUS_READY:
            return {"status": "skipped", "reason": "snapshot_not_ready", "run_id": run_id}

        dr = snap.get("display_rewrite") if isinstance(snap.get("display_rewrite"), dict) else {}
        if dr.get("status") == DISPLAY_REWRITE_READY and not force:
            return {"status": "skipped", "reason": "already_ready", "run_id": run_id}

        items: List[Dict[str, Any]] = list(snap.get("items") or [])
        _set_display_rewrite_status(run, status=DISPLAY_REWRITE_BUILDING)
        await db.commit()

        try:
            last_pct = -1

            async def _progress(done: int, total: int) -> None:
                nonlocal last_pct
                if total <= 0:
                    return
                # Map rewrite progress into 45–99% band on snapshot build_progress.
                pct = 45 + min(54, int(54 * done / total))
                if pct == last_pct and done < total:
                    return
                last_pct = pct
                _write_snapshot_build_progress(
                    run,
                    percent=pct,
                    phase="rewriting",
                    completed_units=done,
                    total_units=total,
                )
                await db.commit()

            await rewrite_review_displays(items, progress_callback=_progress)

            run = await _load_run(db, run_id)
            if run is not None:
                snap = load_final_review_snapshot(run) or snap
                persist_final_review_snapshot(
                    run,
                    items=items,
                    summary=dict(snap.get("summary") or {}),
                    status=SNAPSHOT_STATUS_READY,
                    fingerprint=snap.get("fingerprint"),
                    display_rewrite={
                        "status": DISPLAY_REWRITE_READY,
                        "updated_at": utcnow().isoformat(),
                    },
                )
            await db.commit()
            logger.info(
                "final_review_display_rewrite: complete run_id=%s items=%s",
                run_id,
                len(items),
            )
            return {"status": DISPLAY_REWRITE_READY, "run_id": run_id, "count": len(items)}
        except Exception as exc:
            logger.warning(
                "final_review_display_rewrite: failed run_id=%s error=%s",
                run_id,
                type(exc).__name__,
                exc_info=True,
            )
            run = await _load_run(db, run_id)
            if run is not None:
                _set_display_rewrite_status(run, status=DISPLAY_REWRITE_FAILED, error=str(exc))
            await db.commit()
            return {"status": DISPLAY_REWRITE_FAILED, "run_id": run_id, "error": type(exc).__name__}


async def enqueue_final_review_display_rewrite(run_id: str, *, force: bool = False) -> None:
    from services.job_dispatcher import dispatch_kb_final_review_display_rewrite

    await dispatch_kb_final_review_display_rewrite(run_id, force=force)
