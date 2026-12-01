"""SSE ingest status stream unit tests (no live DB)."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from document_intelligence import router as router_mod


_USER = SimpleNamespace(id=7, company_id="acme_co")


@pytest.mark.asyncio
async def test_sse_404_other_company():
    with patch.object(
        router_mod,
        "_sse_poll_job",
        new=AsyncMock(return_value=None),
    ):
        with pytest.raises(Exception) as exc:
            await router_mod.stream_ingest_status(
                job_id="job-1",
                current_user=_USER,
                last_event_id=None,
            )
    assert getattr(exc.value, "status_code", None) == 404


@pytest.mark.asyncio
async def test_sse_emits_status_and_closes_on_completed(monkeypatch):
    monkeypatch.setenv("DOC_INTEL_SSE_MAX_SECONDS", "30")
    job = SimpleNamespace(
        id="job-1",
        company_code="acme_co",
        filename="a.pdf",
        status="completed",
        percent=100,
        step="completed",
        error=None,
        chunk_count=3,
        pages_count=1,
        completed_pages=1,
        timing_json={"request_id": "abc"},
        created_at=None,
        completed_at=None,
    )

    with patch.object(
        router_mod,
        "_sse_poll_job",
        new=AsyncMock(return_value=job),
    ):
        resp = await router_mod.stream_ingest_status(
            job_id="job-1",
            current_user=_USER,
            last_event_id="2",
        )
        chunks: list[str] = []
        async for chunk in resp.body_iterator:
            chunks.append(chunk if isinstance(chunk, str) else chunk.decode())

    body = "".join(chunks)
    assert "event: ingest_status" in body
    assert '"status":"completed"' in body
    assert "id: 3" in body  # last_event_id=2 → next id 3
    assert "event: ingest_error" not in body
