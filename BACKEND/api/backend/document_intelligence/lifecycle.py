"""Artifact retention, job expiration, and S3 orphan cleanup helpers.

Retention tiers (env overridable):
  raw source PDF:     DOC_INTEL_RETENTION_SOURCE_DAYS   (default 7)
  parsed/raw/chunks:  DOC_INTEL_RETENTION_PARSED_DAYS   (default 30)
  failed job arts:    DOC_INTEL_RETENTION_FAILED_DAYS   (default 7)
  index: kept until full wipe / job deletion

Never touch active (queued/processing) or recently updated attempts.
"""
from __future__ import annotations

import logging
import os
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from document_intelligence.ingest import (
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_PROCESSING,
    STATUS_QUEUED,
    artifact_dir_for,
    artifact_log_key,
    wipe_artifact_dir,
)
from document_intelligence.observability import log_event
from models import DocIntelIngestJob

logger = logging.getLogger(__name__)

_SOURCE_NAMES = ("source.pdf", "source.docx", "source.doc", "source.pptx", "source.ppt")
_PARSED_NAMES = ("parsed.json", "raw_docling.json", "chunks.json")
_PARSED_DIRS = ("parse_worker", "raw")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _env_days(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    try:
        return int(raw) if raw else default
    except ValueError:
        return default


def retention_days() -> int:
    """Legacy single knob — used as parsed-tier default fallback."""
    return _env_days("DOC_INTEL_RETENTION_DAYS", 30)


def retention_source_days() -> int:
    return _env_days("DOC_INTEL_RETENTION_SOURCE_DAYS", 7)


def retention_parsed_days() -> int:
    return _env_days("DOC_INTEL_RETENTION_PARSED_DAYS", retention_days())


def retention_failed_days() -> int:
    return _env_days("DOC_INTEL_RETENTION_FAILED_DAYS", 7)


def _attempt_dirs(job_root: Path) -> list[Path]:
    if not job_root.is_dir():
        return []
    return sorted(
        p for p in job_root.iterdir() if p.is_dir() and p.name.startswith("a")
    )


def _purge_source(attempt_dir: Path) -> int:
    n = 0
    for name in _SOURCE_NAMES:
        path = attempt_dir / name
        if path.is_file():
            path.unlink(missing_ok=True)
            n += 1
    # Also match source.* with other suffixes written by ingest.
    for path in attempt_dir.glob("source.*"):
        if path.is_file():
            path.unlink(missing_ok=True)
            n += 1
    return n


def _purge_parsed(attempt_dir: Path) -> int:
    n = 0
    for name in _PARSED_NAMES:
        path = attempt_dir / name
        if path.is_file():
            path.unlink(missing_ok=True)
            n += 1
    for name in _PARSED_DIRS:
        path = attempt_dir / name
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
            n += 1
    return n


async def expire_old_jobs(
    db: AsyncSession,
    *,
    older_than_days: Optional[int] = None,
    limit: int = 200,
) -> dict[str, Any]:
    """Backward-compatible: full wipe for terminal jobs older than *parsed* retention."""
    days = older_than_days if older_than_days is not None else retention_parsed_days()
    cutoff = _utcnow() - timedelta(days=days)
    result = await db.execute(
        select(DocIntelIngestJob)
        .where(
            DocIntelIngestJob.status.in_([STATUS_COMPLETED, STATUS_FAILED]),
            DocIntelIngestJob.updated_at < cutoff,
        )
        .limit(limit)
    )
    jobs = list(result.scalars().all())
    wiped = 0
    for job in jobs:
        if wipe_artifact_dir(job.company_code, job.id):
            wiped += 1
            log_event(
                logger,
                "retention_wipe",
                job_id=job.id,
                company=job.company_code,
                artifact_key=artifact_log_key(job.company_code, job.id),
                older_than_days=days,
            )
    return {"scanned": len(jobs), "wiped": wiped, "cutoff": cutoff.isoformat()}


async def apply_retention_tiers(
    db: AsyncSession,
    *,
    limit: int = 200,
) -> dict[str, Any]:
    """Apply tiered local-artifact retention. Keeps index dirs for completed jobs."""
    now = _utcnow()
    source_cut = now - timedelta(days=retention_source_days())
    parsed_cut = now - timedelta(days=retention_parsed_days())
    failed_cut = now - timedelta(days=retention_failed_days())

    result = await db.execute(
        select(DocIntelIngestJob)
        .where(DocIntelIngestJob.status.in_([STATUS_COMPLETED, STATUS_FAILED]))
        .limit(limit)
    )
    jobs = list(result.scalars().all())

    stats = {
        "scanned": len(jobs),
        "failed_wiped": 0,
        "source_purged": 0,
        "parsed_purged": 0,
        "skipped_active_window": 0,
    }

    for job in jobs:
        updated = job.updated_at or job.created_at or now
        # Skip recently touched (e.g. just retried) — protect active attempts.
        if updated >= now - timedelta(hours=1):
            stats["skipped_active_window"] += 1
            continue

        if job.status == STATUS_FAILED and updated < failed_cut:
            if wipe_artifact_dir(job.company_code, job.id):
                stats["failed_wiped"] += 1
                log_event(
                    logger,
                    "retention_failed_wipe",
                    job_id=job.id,
                    company=job.company_code,
                    artifact_key=artifact_log_key(job.company_code, job.id),
                    older_than_days=retention_failed_days(),
                )
            continue

        if job.status != STATUS_COMPLETED:
            continue

        root = artifact_dir_for(job.company_code, job.id)
        for attempt_dir in _attempt_dirs(root):
            if updated < source_cut:
                n = _purge_source(attempt_dir)
                if n:
                    stats["source_purged"] += n
                    log_event(
                        logger,
                        "retention_source_purge",
                        job_id=job.id,
                        company=job.company_code,
                        artifact_key=artifact_log_key(
                            job.company_code, job.id, attempt_dir.name
                        ),
                        files=n,
                    )
            if updated < parsed_cut:
                n = _purge_parsed(attempt_dir)
                if n:
                    stats["parsed_purged"] += n
                    log_event(
                        logger,
                        "retention_parsed_purge",
                        job_id=job.id,
                        company=job.company_code,
                        artifact_key=artifact_log_key(
                            job.company_code, job.id, attempt_dir.name
                        ),
                        files=n,
                    )
            # index/ intentionally retained until full job deletion.

    return {
        **stats,
        "source_days": retention_source_days(),
        "parsed_days": retention_parsed_days(),
        "failed_days": retention_failed_days(),
    }


async def mark_stale_processing_failed(
    db: AsyncSession,
    *,
    stale_seconds: Optional[int] = None,
    limit: int = 100,
) -> dict[str, Any]:
    """Ops helper: mark long-stuck jobs failed so UI retry works.

    Both `processing` and `queued` are swept. A job that was enqueued but
    never picked up by a worker stays `queued` forever otherwise, and the
    UI's retry button only appears for a failed job -- so the document was
    stuck with no way forward.
    """
    from document_intelligence.ingest import _stale_seconds, _utcnow as utc

    seconds = stale_seconds if stale_seconds is not None else _stale_seconds()
    cutoff = utc() - timedelta(seconds=seconds)
    result = await db.execute(
        select(DocIntelIngestJob)
        .where(
            DocIntelIngestJob.status.in_([STATUS_PROCESSING, STATUS_QUEUED]),
            or_(
                DocIntelIngestJob.updated_at.is_(None),
                DocIntelIngestJob.updated_at < cutoff,
            ),
        )
        .limit(limit)
    )
    jobs = list(result.scalars().all())
    marked = 0
    for job in jobs:
        job.status = STATUS_FAILED
        job.step = "stale_expired"
        job.error = (job.error or "stale processing expired by lifecycle sweeper")[:4000]
        job.updated_at = utc()
        job.completed_at = utc()
        # Bump the attempt token. The worker's commit is guarded by
        # `attempt == attempt`, so without this the still-running worker
        # could overwrite the FAILED row with COMPLETED after the sweeper
        # had already given up on it -- and the job would look healthy
        # again with no error.
        job.attempt = int(getattr(job, "attempt", 0) or 0) + 1
        marked += 1
        log_event(
            logger,
            "stale_expired",
            job_id=job.id,
            company=job.company_code,
            stale_seconds=seconds,
            attempt=job.attempt,
        )
    if marked:
        await db.commit()
    return {"marked_failed": marked, "stale_seconds": seconds}


async def sweep_s3_orphans_for_failed_dispatch(
    db: AsyncSession,
    *,
    older_than_hours: int = 24,
    limit: int = 50,
) -> dict[str, Any]:
    """Delete S3 objects for jobs that never left dispatch_failed / early failed.

    The old filter required `status == FAILED` **and** `step == "queued"`, so
    the `"queued"` branch could never match: a queued job is not failed, and
    a failed job's step is `dispatch_failed`. The S3 object of a job stuck in
    `queued` was therefore never cleaned up.
    """
    from document_intelligence.ingest import _delete_s3_best_effort

    cutoff = _utcnow() - timedelta(hours=older_than_hours)
    result = await db.execute(
        select(DocIntelIngestJob)
        .where(
            or_(
                DocIntelIngestJob.status == STATUS_FAILED,
                DocIntelIngestJob.status == STATUS_QUEUED,
            ),
            or_(
                DocIntelIngestJob.step.in_(["dispatch_failed", "queued"]),
                DocIntelIngestJob.status == STATUS_QUEUED,
            ),
            DocIntelIngestJob.updated_at < cutoff,
            DocIntelIngestJob.s3_key != "",
        )
        .limit(limit)
    )
    jobs = list(result.scalars().all())
    deleted = 0
    for job in jobs:
        key = job.s3_key
        await _delete_s3_best_effort(key)
        job.s3_key = ""
        deleted += 1
        log_event(
            logger,
            "s3_orphan_sweep",
            job_id=job.id,
            company=job.company_code,
            artifact_key=key,
        )
    if deleted:
        await db.commit()
    return {"candidates": len(jobs), "cleared_keys": deleted}


async def run_lifecycle_once(db: AsyncSession) -> dict[str, Any]:
    """Single ops pass: stale → S3 orphans → tiered retention. Metrics via logs."""
    stale = await mark_stale_processing_failed(db)
    orphans = await sweep_s3_orphans_for_failed_dispatch(db)
    retention = await apply_retention_tiers(db)
    summary = {
        "stale": stale,
        "s3_orphans": orphans,
        "retention": retention,
    }
    log_event(
        logger,
        "lifecycle_pass",
        stale_marked=stale.get("marked_failed"),
        s3_cleared=orphans.get("cleared_keys"),
        failed_wiped=retention.get("failed_wiped"),
        source_purged=retention.get("source_purged"),
        parsed_purged=retention.get("parsed_purged"),
    )
    return summary
