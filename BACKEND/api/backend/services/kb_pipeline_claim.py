"""Database-level claim for a company's KB pipeline run.

The pipeline is dispatched with a Redis NX lock, and the worker takes a
second Redis NX key before it starts. Both live inside
`if redis_client is not None:` — so when Redis is unreachable the lock is
silently skipped and two workers can run the full 13-agent pipeline for the
same company at once. They then double-index into Qdrant and double-write
the pipeline artifacts.

This claim does not depend on Redis. It uses the pipeline artifact row's
`started_at` as a durable marker: a run that started recently and has not
finished blocks a second worker.
"""
from __future__ import annotations

import logging
from datetime import timedelta
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

# A run is considered in flight for this long. The pipeline's own Redis key
# uses 3600s; the same window is used here so the two guards agree.
DEFAULT_CLAIM_TTL_SECONDS = 3600


async def claim_kb_pipeline(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    now=None,
    ttl_seconds: int = DEFAULT_CLAIM_TTL_SECONDS,
) -> bool:
    """Try to claim the pipeline for this company.

    Returns True when the caller owns the run, False when another worker
    already holds it. The claim is *advisory*: it is a best-effort guard
    against a duplicate run, not a lock, so a crashed holder blocks only
    until the TTL expires.
    """
    from models import KBPipelineArtifact, utcnow

    stamp = now or utcnow()
    cutoff = stamp - timedelta(seconds=max(1, int(ttl_seconds)))

    try:
        result = await db.execute(
            select(KBPipelineArtifact).where(
                KBPipelineArtifact.company_code == company_code,
                KBPipelineArtifact.connection_id == int(connection_id or 0),
            )
        )
        artifact = result.scalar_one_or_none()
    except Exception as exc:  # noqa: BLE001
        # The guard must never stop the pipeline from running.
        logger.warning(
            "[kb_pipeline_claim] could not read the artifact row: %s", exc
        )
        return True

    if artifact is None:
        return True

    started_at = getattr(artifact, "started_at", None)
    completed_at = getattr(artifact, "completed_at", None)
    status = str(getattr(artifact, "pipeline_status", "") or "")

    if started_at is not None and completed_at is None and started_at > cutoff:
        logger.info(
            "[kb_pipeline_claim] a pipeline started at %s is still in flight; skipping",
            started_at,
        )
        return False

    if status in {"running", "started", "in_progress"} and started_at is not None:
        if started_at > cutoff:
            return False

    return True


async def release_kb_pipeline_claim(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
) -> None:
    """Mark the artifact row as no longer in flight."""
    from models import KBPipelineArtifact, utcnow

    try:
        result = await db.execute(
            select(KBPipelineArtifact).where(
                KBPipelineArtifact.company_code == company_code,
                KBPipelineArtifact.connection_id == int(connection_id or 0),
            )
        )
        artifact = result.scalar_one_or_none()
        if artifact is None:
            return
        artifact.completed_at = utcnow()
        await db.commit()
    except Exception as exc:  # noqa: BLE001
        logger.warning("[kb_pipeline_claim] could not release the claim: %s", exc)
