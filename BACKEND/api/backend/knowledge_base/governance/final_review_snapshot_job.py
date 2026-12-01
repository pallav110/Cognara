"""
Build Final Review UI snapshot off the GET /review path (Issues 3 & 4).

Status and payload live in run.plan_json under ``final_review_snapshot`` — no migration.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from knowledge_base.governance.business_language_service import rewrite_review_displays
from knowledge_base.governance.review_service import (
    FINAL_REVIEW_SNAPSHOT_KEY,
    _plan_dict_from_run,
    build_review_items,
    business_safe_review_items,
    load_final_review_snapshot,
    persist_final_review_snapshot,
)
from knowledge_base.governance.utils import safe_json_dumps, utcnow
from models import KBPipelineRun

logger = logging.getLogger(__name__)

SNAPSHOT_STATUS_PENDING = "pending"
SNAPSHOT_STATUS_BUILDING = "building"
SNAPSHOT_STATUS_READY = "ready"
SNAPSHOT_STATUS_FAILED = "failed"


def compute_review_items_fingerprint(items: List[Dict[str, Any]]) -> str:
    material = sorted(
        f"{item.get('item_id') or ''}:{item.get('record_key') or ''}:{item.get('status_label') or ''}"
        for item in items
    )
    digest = hashlib.sha256("\n".join(material).encode("utf-8")).hexdigest()
    return digest[:32]


def get_final_review_snapshot_status(run: Any) -> Dict[str, Any]:
    snap = load_final_review_snapshot(run)
    if not snap:
        return {}
    status = str(snap.get("status") or "").strip()
    if not status and snap.get("items"):
        status = SNAPSHOT_STATUS_READY
    build_progress = snap.get("build_progress") if isinstance(snap.get("build_progress"), dict) else None
    out: Dict[str, Any] = {
        "status": status or SNAPSHOT_STATUS_READY,
        "built_at": snap.get("built_at"),
        "count": snap.get("count"),
        "fingerprint": snap.get("fingerprint"),
        "error": snap.get("error"),
    }
    if build_progress:
        out["build_progress"] = build_progress
    display_rewrite = snap.get("display_rewrite") if isinstance(snap.get("display_rewrite"), dict) else None
    if display_rewrite:
        out["display_rewrite"] = display_rewrite
    summary = snap.get("summary") if isinstance(snap.get("summary"), dict) else None
    if summary:
        if summary.get("auto_resolved_skipped") is not None:
            out["auto_resolved_skipped"] = summary.get("auto_resolved_skipped")
        if summary.get("human_review_total") is not None:
            out["human_review_total"] = summary.get("human_review_total")
    return out


def _write_snapshot_build_progress(
    run: KBPipelineRun,
    *,
    percent: int,
    phase: str,
    completed_units: int,
    total_units: int,
) -> None:
    plan = _plan_dict_from_run(run)
    existing = plan.get(FINAL_REVIEW_SNAPSHOT_KEY) if isinstance(plan.get(FINAL_REVIEW_SNAPSHOT_KEY), dict) else {}
    existing_status = str(existing.get("status") or "").strip()
    progress_status = (
        existing_status
        if existing_status == SNAPSHOT_STATUS_READY
        else SNAPSHOT_STATUS_BUILDING
    )
    plan[FINAL_REVIEW_SNAPSHOT_KEY] = {
        **existing,
        "status": progress_status,
        "build_progress": {
            "percent": max(0, min(100, int(percent))),
            "phase": phase,
            "completed_units": int(completed_units),
            "total_units": int(total_units),
            "excludes_relationships": True,
            "updated_at": utcnow().isoformat(),
        },
        "updated_at": utcnow().isoformat(),
    }
    run.plan_json = safe_json_dumps(plan)


def mark_final_review_snapshot_pending(run: KBPipelineRun) -> None:
    plan = _plan_dict_from_run(run)
    plan[FINAL_REVIEW_SNAPSHOT_KEY] = {
        "status": SNAPSHOT_STATUS_PENDING,
        "built_at": None,
        "items": [],
        "summary": {"total": 0, "actionable": 0, "read_only": 0, "by_reason": {}},
        "count": 0,
        "updated_at": utcnow().isoformat(),
    }
    run.plan_json = safe_json_dumps(plan)


def mark_final_review_snapshot_building(run: KBPipelineRun) -> None:
    plan = _plan_dict_from_run(run)
    existing = plan.get(FINAL_REVIEW_SNAPSHOT_KEY) if isinstance(plan.get(FINAL_REVIEW_SNAPSHOT_KEY), dict) else {}
    plan[FINAL_REVIEW_SNAPSHOT_KEY] = {
        **existing,
        "status": SNAPSHOT_STATUS_BUILDING,
        "updated_at": utcnow().isoformat(),
    }
    run.plan_json = safe_json_dumps(plan)


async def _load_run(db: AsyncSession, run_id: str) -> Optional[KBPipelineRun]:
    result = await db.execute(select(KBPipelineRun).where(KBPipelineRun.run_id == run_id))
    return result.scalar_one_or_none()


def _parse_snapshot_activity_ts(snap: Optional[Dict[str, Any]]) -> Optional[datetime]:
    if not snap:
        return None
    build_progress = snap.get("build_progress") if isinstance(snap.get("build_progress"), dict) else {}
    raw = (
        build_progress.get("updated_at")
        or snap.get("updated_at")
        or snap.get("built_at")
    )
    if not raw:
        return None
    try:
        text = str(raw).replace("Z", "+00:00")
        return datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None


def snapshot_build_timed_out(snap: Optional[Dict[str, Any]]) -> bool:
    from config import settings

    stale_seconds = float(getattr(settings, "KB_FINAL_REVIEW_BUILD_STALE_SECONDS", 1200) or 1200)
    if stale_seconds <= 0:
        return False
    if str((snap or {}).get("status") or "") != SNAPSHOT_STATUS_BUILDING:
        return False
    activity = _parse_snapshot_activity_ts(snap)
    if activity is None:
        return False
    now = utcnow()
    if activity.tzinfo is None:
        activity = activity.replace(tzinfo=now.tzinfo)
    age = (now - activity).total_seconds()
    return age >= stale_seconds


def snapshot_is_servable(snap: Optional[Dict[str, Any]]) -> bool:
    """True when GET /review may return HTTP 200 (ready; items may be empty)."""
    if not snap or not isinstance(snap.get("items"), list):
        return False
    status = str(snap.get("status") or "").strip()
    if not status and snap.get("items") is not None:
        status = SNAPSHOT_STATUS_READY
    return status == SNAPSHOT_STATUS_READY


async def execute_build_final_review_snapshot(
    *,
    run_id: str,
    force: bool = False,
) -> Dict[str, Any]:
    from config import settings
    from config.database import db_manager

    if db_manager.SessionLocal is None:
        await db_manager.initialize_connection()

    mode = str(getattr(settings, "KB_FINAL_REVIEW_SNAPSHOT_MODE", "single_phase") or "single_phase").strip().lower()
    two_phase = mode == "two_phase"

    async with db_manager.SessionLocal() as db:
        run = await _load_run(db, run_id)
        if run is None:
            return {"status": "error", "reason": "run_not_found", "run_id": run_id}

        company_code = run.company_code
        connection_id = run.connection_id
        snap = load_final_review_snapshot(run) or {}
        if snapshot_is_servable(snap) and not force:
            return {
                "status": "skipped",
                "reason": "already_ready",
                "run_id": run_id,
                "built_at": snap.get("built_at"),
            }

        mark_final_review_snapshot_building(run)
        _write_snapshot_build_progress(run, percent=0, phase="entities", completed_units=0, total_units=0)
        await db.commit()

        try:
            build_stats: Dict[str, Any] = {}
            last_persisted_pct = -1

            async def _progress_callback(done: int, total: int, phase: str) -> None:
                nonlocal last_persisted_pct
                if total <= 0:
                    return
                # Assembly uses ~5–44% of the bar; rewriting uses 45–99%.
                assembly_pct = 5 + min(39, int(39 * done / total))
                pct = assembly_pct if done < total else 44
                if pct == last_persisted_pct and done < total:
                    return
                last_persisted_pct = pct
                _write_snapshot_build_progress(
                    run,
                    percent=pct,
                    phase=phase,
                    completed_units=done,
                    total_units=total,
                )
                await db.commit()

            items = business_safe_review_items(
                await build_review_items(
                    db,
                    company_code=company_code,
                    connection_id=connection_id,
                    run_id=run_id,
                    rewrite_display=False,
                    progress_callback=_progress_callback,
                    build_stats=build_stats,
                )
            )
            await db.commit()

            if not two_phase:
                rewrite_last_pct = -1

                async def _rewrite_progress(done: int, total: int) -> None:
                    nonlocal rewrite_last_pct
                    if total <= 0:
                        return
                    pct = 45 + min(54, int(54 * done / total))
                    if pct == rewrite_last_pct and done < total:
                        return
                    rewrite_last_pct = pct
                    _write_snapshot_build_progress(
                        run,
                        percent=pct,
                        phase="rewriting",
                        completed_units=done,
                        total_units=total,
                    )
                    await db.commit()

                await rewrite_review_displays(items, progress_callback=_rewrite_progress)
                display_rewrite_state = {
                    "status": "ready",
                    "updated_at": utcnow().isoformat(),
                }
            else:
                display_rewrite_state = {
                    "status": "pending",
                    "updated_at": utcnow().isoformat(),
                }

            reason_counts: Dict[str, int] = {}
            for item in items:
                for reason in item.get("review_reasons", []):
                    reason_counts[reason] = reason_counts.get(reason, 0) + 1
            summary = {
                "total": len(items),
                "human_review_total": len(items),
                "auto_resolved_skipped": int(build_stats.get("auto_resolved_skipped") or 0),
                "actionable": sum(bool(item.get("allowed_actions")) for item in items),
                "read_only": sum(not item.get("allowed_actions") for item in items),
                "by_reason": reason_counts,
            }
            fingerprint = compute_review_items_fingerprint(items)
            run = await _load_run(db, run_id)
            if run is not None:
                persist_final_review_snapshot(
                    run,
                    items=items,
                    summary=summary,
                    status=SNAPSHOT_STATUS_READY,
                    fingerprint=fingerprint,
                    display_rewrite=display_rewrite_state,
                )
            await db.commit()

            if two_phase and getattr(settings, "KB_FINAL_REVIEW_DISPLAY_REWRITE_ENABLED", True):
                from knowledge_base.governance.final_review_display_rewrite import (
                    enqueue_final_review_display_rewrite,
                )

                await enqueue_final_review_display_rewrite(run_id)

            logger.info(
                "final_review_snapshot: complete run_id=%s items=%s mode=%s",
                run_id,
                len(items),
                mode,
            )
            return {
                "status": SNAPSHOT_STATUS_READY,
                "run_id": run_id,
                "count": len(items),
                "fingerprint": fingerprint,
                "mode": mode,
            }
        except Exception as exc:
            logger.warning(
                "final_review_snapshot: failed run_id=%s error=%s",
                run_id,
                type(exc).__name__,
                exc_info=True,
            )
            run = await _load_run(db, run_id)
            if run is not None:
                persist_final_review_snapshot(
                    run,
                    items=[],
                    summary={
                        "total": 0,
                        "actionable": 0,
                        "read_only": 0,
                        "by_reason": {},
                    },
                    status=SNAPSHOT_STATUS_FAILED,
                    error=str(exc)[:500],
                )
            await db.commit()
            return {
                "status": SNAPSHOT_STATUS_FAILED,
                "run_id": run_id,
                "error": type(exc).__name__,
            }


async def enqueue_final_review_snapshot(run_id: str, *, force: bool = False) -> None:
    from services.job_dispatcher import dispatch_kb_final_review_snapshot

    await dispatch_kb_final_review_snapshot(run_id, force=force)


def snapshot_is_ready_with_items(snap: Optional[Dict[str, Any]]) -> bool:
    """Backward-compatible alias: servable ready snapshot (including empty items)."""
    return snapshot_is_servable(snap)


async def _reload_run_and_snapshot(run_id: str) -> Tuple[Optional[KBPipelineRun], Optional[Dict[str, Any]]]:
    from config.database import db_manager

    if db_manager.SessionLocal is None:
        await db_manager.initialize_connection()
    async with db_manager.SessionLocal() as db:
        run = await _load_run(db, run_id)
        if run is None:
            return None, None
        return run, load_final_review_snapshot(run)


async def wait_for_final_review_snapshot_ready(
    run_id: str,
    *,
    timeout_seconds: float,
    poll_interval: float = 0.75,
) -> Optional[Dict[str, Any]]:
    """
    Poll plan_json until snapshot status is ready (with items) or failed, or timeout.
    Used by GET /review so the first tab open can return 200 without client polling.
    """
    deadline = time.monotonic() + max(0.0, timeout_seconds)
    while time.monotonic() < deadline:
        _run, snap = await _reload_run_and_snapshot(run_id)
        if snapshot_is_servable(snap):
            return snap
        status = str((snap or {}).get("status") or "").strip()
        if status == SNAPSHOT_STATUS_FAILED:
            return snap
        await asyncio.sleep(max(0.1, poll_interval))
    _run, snap = await _reload_run_and_snapshot(run_id)
    if snapshot_is_servable(snap):
        return snap
    return snap


async def ensure_final_review_snapshot_queued(
    run_id: str,
    snap: Optional[Dict[str, Any]],
) -> None:
    """Enqueue background build when no usable snapshot exists or build failed."""
    status = str((snap or {}).get("status") or "").strip()
    if snapshot_is_servable(snap):
        return
    if status == SNAPSHOT_STATUS_BUILDING:
        if not snapshot_build_timed_out(snap):
            return
        logger.warning(
            "final_review_snapshot: re-enqueue stale building snapshot run_id=%s",
            run_id,
        )
        await enqueue_final_review_snapshot(run_id, force=True)
        return
    force = status == SNAPSHOT_STATUS_FAILED
    await enqueue_final_review_snapshot(run_id, force=force)


async def request_final_review_snapshot_refresh(run_id: str) -> None:
    """
    Stale-while-revalidate: queue a rebuild without clearing plan_json.
    GET continues to return the previous ready items until the worker overwrites them.
    """
    await enqueue_final_review_snapshot(run_id, force=True)
