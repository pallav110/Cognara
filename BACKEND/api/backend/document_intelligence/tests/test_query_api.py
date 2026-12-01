"""Phase-3 Turn 2 retrieve/answer API tests."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from document_intelligence import query_service
from document_intelligence import router as router_mod
from document_intelligence.chunking import chunk_document
from document_intelligence.index import ChunkIndex
from document_intelligence.ingest import STATUS_COMPLETED, STATUS_QUEUED
from document_intelligence.models import DocumentBlock, ParsedDocument


_USER = SimpleNamespace(id=7, company_id="acme_co")


def _completed_job(tmp_path: Path, monkeypatch) -> SimpleNamespace:
    monkeypatch.setenv("DOC_INTEL_DATA_DIR", str(tmp_path))
    job_id = "job-ready"
    company = "acme_co"
    doc = ParsedDocument(
        document_id=job_id,
        filename="paper.pdf",
        parser_name="docling",
        pages_count=1,
        blocks=[
            DocumentBlock(
                block_id="p1",
                content_type="paragraph",
                text="We use transformers for encoding.",
                page_start=1,
                line_start=2,
                line_end=2,
            )
        ],
    )
    pack = chunk_document(doc, max_chars=4000)
    index_dir = tmp_path / company / job_id / "a1" / "index"
    ChunkIndex.build(pack, with_dense=False).save(index_dir)
    return SimpleNamespace(
        id=job_id,
        company_code=company,
        filename="paper.pdf",
        status=STATUS_COMPLETED,
        attempt=1,
        index_dir=str(index_dir),
    )


def test_retrieve_for_job_includes_table_cell_pins(tmp_path: Path, monkeypatch):
    from document_intelligence.models import DocumentTable, TableCell

    monkeypatch.setenv("DOC_INTEL_DATA_DIR", str(tmp_path))
    job_id = "job-table"
    company = "acme_co"
    table = DocumentTable(
        table_id="table-0",
        page_start=4,
        line_start=5,
        line_end=5,
        rows=2,
        columns=2,
        source_locator="#/tables/0",
        cells=[
            TableCell(row=0, col=0, text="Metric", page=4, line_start=5, line_end=5),
            TableCell(row=0, col=1, text="Value", page=4, line_start=5, line_end=5),
            TableCell(row=1, col=0, text="BLEU", page=4, line_start=5, line_end=5),
            TableCell(row=1, col=1, text="28.4", page=4, line_start=5, line_end=5),
        ],
    )
    doc = ParsedDocument(
        document_id=job_id,
        filename="report.pdf",
        parser_name="docling",
        pages_count=4,
        blocks=[
            DocumentBlock(
                block_id="tb0",
                content_type="table",
                page_start=4,
                line_start=5,
                line_end=5,
                source_locator="#/tables/0",
            ),
        ],
        tables=[table],
    )
    pack = chunk_document(doc, max_chars=4000)
    index_dir = tmp_path / company / job_id / "a1" / "index"
    ChunkIndex.build(pack, with_dense=False).save(index_dir)
    job = SimpleNamespace(
        id=job_id,
        company_code=company,
        filename="report.pdf",
        status=STATUS_COMPLETED,
        attempt=1,
        index_dir="/ignored/poison",
    )
    out = query_service.retrieve_for_job(job, "BLEU", top_k=3, mode="bm25")
    assert out["hits"]
    pins = out["hits"][0]["table_cell_citations"]
    assert pins
    assert any("table:table-0 r1c0" in p and "report.pdf" in p for p in pins)


def test_answer_for_job_includes_sources(tmp_path: Path, monkeypatch):
    job = _completed_job(tmp_path, monkeypatch)
    out = query_service.answer_for_job(job, "transformers", top_k=3, mode="bm25")
    assert out["generator"] == "extractive"
    assert out["citations"]
    assert "Sources" in out["answer"]
    assert out["content"] == out["answer"]
    assert out["response_type"] == "answer"
    assert "index_dir" not in out
    assert "artifact_dir" not in out


def test_retrieve_rejects_incomplete_job(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("DOC_INTEL_DATA_DIR", str(tmp_path))
    job = SimpleNamespace(
        id="job-q",
        company_code="acme_co",
        filename="a.pdf",
        status=STATUS_QUEUED,
        index_dir=None,
    )
    with pytest.raises(query_service.JobNotReadyError):
        query_service.retrieve_for_job(job, "x")


def test_canonical_index_ignores_poisoned_db_path(tmp_path: Path, monkeypatch):
    job = _completed_job(tmp_path, monkeypatch)
    job.index_dir = "/etc/passwd"
    # Still loads from canonical company/job path
    out = query_service.retrieve_for_job(job, "transformers", top_k=1)
    assert out["hits"]


@pytest.mark.asyncio
async def test_answer_endpoint_409_when_not_completed():
    job = SimpleNamespace(
        id="job-1",
        company_code="acme_co",
        filename="a.pdf",
        status=STATUS_QUEUED,
    )
    with patch.object(
        router_mod.ingest_service,
        "get_job_for_company",
        new=AsyncMock(return_value=job),
    ):
        with pytest.raises(Exception) as exc:
            await router_mod.answer_from_ingest(
                job_id="job-1",
                body=router_mod.AnswerRequest(query="hi"),
                current_user=_USER,
                db=AsyncMock(),
            )
    assert getattr(exc.value, "status_code", None) == 409


@pytest.mark.asyncio
async def test_retrieve_endpoint_404_other_company():
    with patch.object(
        router_mod.ingest_service,
        "get_job_for_company",
        new=AsyncMock(return_value=None),
    ):
        with pytest.raises(Exception) as exc:
            await router_mod.retrieve_from_ingest(
                job_id="job-1",
                body=router_mod.RetrieveRequest(query="hi"),
                current_user=_USER,
                db=AsyncMock(),
            )
    assert getattr(exc.value, "status_code", None) == 404


@pytest.mark.asyncio
async def test_answer_endpoint_ok(tmp_path: Path, monkeypatch):
    job = _completed_job(tmp_path, monkeypatch)
    with patch.object(
        router_mod.ingest_service,
        "get_job_for_company",
        new=AsyncMock(return_value=job),
    ):
        resp = await router_mod.answer_from_ingest(
            job_id=job.id,
            body=router_mod.AnswerRequest(query="transformers"),
            current_user=_USER,
            db=AsyncMock(),
        )
    assert resp["answer"]
    assert resp["citations"]
