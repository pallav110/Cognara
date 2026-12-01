"""Regression tests: the KB pipeline dedup must not depend on Redis.

The dispatch lock and the worker lock both live inside
`if redis_client is not None:`. With Redis unreachable the lock was
silently skipped and two workers could run the full 13-agent pipeline for
the same company at once -- double-indexing into Qdrant and double-writing
the pipeline artifacts.

The database claim uses the artifact row's `started_at` as a durable
marker, so it still holds when Redis is down.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from services.kb_pipeline_claim import claim_kb_pipeline


class _Artifact:
    def __init__(self, *, started_at=None, completed_at=None, status="success"):
        self.started_at = started_at
        self.completed_at = completed_at
        self.pipeline_status = status


class _Result:
    def __init__(self, artifact):
        self._artifact = artifact

    def scalar_one_or_none(self):
        return self._artifact


class _Db:
    def __init__(self, artifact):
        self._artifact = artifact

    async def execute(self, stmt):
        return _Result(self._artifact)


NOW = datetime(2026, 10, 21, 12, 0, 0, tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_a_fresh_run_blocks_a_second_worker():
    artifact = _Artifact(
        started_at=NOW - timedelta(minutes=5),
        completed_at=None,
        status="running",
    )
    ok = await claim_kb_pipeline(
        _Db(artifact),
        company_code="acme",
        connection_id=1,
        now=NOW,
    )
    assert ok is False, "a pipeline that started 5 minutes ago is still in flight"


@pytest.mark.asyncio
async def test_a_finished_run_does_not_block():
    artifact = _Artifact(
        started_at=NOW - timedelta(minutes=5),
        completed_at=NOW - timedelta(minutes=4),
        status="success",
    )
    ok = await claim_kb_pipeline(
        _Db(artifact),
        company_code="acme",
        connection_id=1,
        now=NOW,
    )
    assert ok is True


@pytest.mark.asyncio
async def test_a_long_stale_run_does_not_block_forever():
    """A crashed holder must not block the pipeline permanently."""
    artifact = _Artifact(
        started_at=NOW - timedelta(hours=3),
        completed_at=None,
        status="running",
    )
    ok = await claim_kb_pipeline(
        _Db(artifact),
        company_code="acme",
        connection_id=1,
        now=NOW,
        ttl_seconds=3600,
    )
    assert ok is True


@pytest.mark.asyncio
async def test_no_artifact_row_means_no_claim():
    ok = await claim_kb_pipeline(
        _Db(None),
        company_code="acme",
        connection_id=1,
        now=NOW,
    )
    assert ok is True


@pytest.mark.asyncio
async def test_a_database_error_never_stops_the_pipeline():
    class _BrokenDb:
        async def execute(self, stmt):
            raise RuntimeError("database unavailable")

    ok = await claim_kb_pipeline(
        _BrokenDb(),
        company_code="acme",
        connection_id=1,
        now=NOW,
    )
    assert ok is True, "the guard must never block the pipeline from running"
