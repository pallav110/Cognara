"""Phase 9: multi-document retrieve/answer."""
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
from document_intelligence.multi_query import (
    JobsNotReadyError,
    collect_per_job_hits,
    merge_job_indexes,
    merge_ranked_hits,
)

_USER = SimpleNamespace(id=7, company_id="acme_co")


def _job(
    tmp_path: Path,
    monkeypatch,
    *,
    job_id: str,
    filename: str,
    text: str,
    company: str = "acme_co",
    paragraphs: list[str] | None = None,
) -> SimpleNamespace:
    monkeypatch.setenv("DOC_INTEL_DATA_DIR", str(tmp_path))
    texts = paragraphs if paragraphs is not None else [text]
    doc = ParsedDocument(
        document_id=job_id,
        filename=filename,
        parser_name="docling",
        pages_count=1,
        blocks=[
            DocumentBlock(
                block_id=f"p{i}",
                content_type="paragraph",
                text=para,
                page_start=1,
                line_start=i + 1,
                line_end=i + 1,
            )
            for i, para in enumerate(texts)
        ],
    )
    pack = chunk_document(doc, max_chars=4000)
    index_dir = tmp_path / company / job_id / "a1" / "index"
    ChunkIndex.build(pack, with_dense=False).save(index_dir)
    return SimpleNamespace(
        id=job_id,
        company_code=company,
        filename=filename,
        status=STATUS_COMPLETED,
        attempt=1,
        index_dir=str(index_dir),
    )


def test_merge_ranked_hits_dedupes_and_caps():
    hits = merge_ranked_hits(
        [
            {"chunk_id": "a", "score": 1.0, "filename": "a.pdf"},
            {"chunk_id": "a", "score": 0.9, "filename": "a.pdf"},
            {"chunk_id": "b", "score": 0.8, "filename": "b.pdf"},
            {"chunk_id": "c", "score": 0.7, "filename": "c.pdf"},
        ],
        top_k=2,
    )
    assert [h["chunk_id"] for h in hits] == ["a", "b"]
    assert hits[0]["rank"] == 1


def test_doc_specific_query_ranks_target_filename_in_top_three(
    tmp_path: Path, monkeypatch
):
    """Per-job pool prevents one document from crowding out the other."""
    filler = (
        "Transformer model architecture encoder decoder model layers use "
        "self-attention model blocks on sequence model inputs."
    )
    j_att = _job(
        tmp_path,
        monkeypatch,
        job_id="job-att",
        filename="attention.pdf",
        text="",
        paragraphs=[filler, filler, filler, filler, filler],
    )
    j_bert = _job(
        tmp_path,
        monkeypatch,
        job_id="job-bert",
        filename="bert.pdf",
        text="BERT pre-training uses masked language modeling and next sentence prediction.",
    )
    loaded = [
        (j_att, query_service.load_index_for_job(j_att)),
        (j_bert, query_service.load_index_for_job(j_bert)),
    ]
    merged = merge_job_indexes(loaded)
    global_hits = merged.search(
        "BERT masked language modeling pre-training", top_k=3, mode="bm25"
    )
    global_files = [h.get("citation", "").split()[0] for h in global_hits]
    assert global_files.count("bert.pdf") < len(global_files)

    out = query_service.retrieve_for_jobs(
        [j_att, j_bert],
        "BERT masked language modeling pre-training",
        top_k=3,
        top_k_per_doc=2,
    )
    top_files = [h["filename"] for h in out["hits"][:3]]
    assert "bert.pdf" in top_files


def test_per_job_pool_includes_both_documents(tmp_path: Path, monkeypatch):
    j_att = _job(
        tmp_path,
        monkeypatch,
        job_id="job-att",
        filename="attention.pdf",
        text="Scaled dot-product attention divides scores by sqrt d_k.",
    )
    j_bert = _job(
        tmp_path,
        monkeypatch,
        job_id="job-bert",
        filename="bert.pdf",
        text="BERT uses masked language modeling.",
    )
    out = query_service.retrieve_for_jobs(
        [j_att, j_bert],
        "transformers",
        top_k=4,
        top_k_per_doc=2,
    )
    filenames = {h["filename"] for h in out["hits"]}
    assert "attention.pdf" in filenames
    assert "bert.pdf" in filenames


def test_collect_per_job_hits_preserves_job_attribution(tmp_path: Path, monkeypatch):
    j1 = _job(
        tmp_path,
        monkeypatch,
        job_id="job-att",
        filename="attention.pdf",
        text="attention",
    )
    j2 = _job(
        tmp_path,
        monkeypatch,
        job_id="job-bert",
        filename="bert.pdf",
        text="bert",
    )
    loaded = [
        (j1, query_service.load_index_for_job(j1)),
        (j2, query_service.load_index_for_job(j2)),
    ]
    raw = collect_per_job_hits(loaded, "attention", top_k_per_doc=1, mode="bm25")
    assert len(raw) == 2
    assert {h["job_id"] for h in raw} == {"job-att", "job-bert"}


def test_merge_job_indexes_search_across_documents(tmp_path: Path, monkeypatch):
    j1 = _job(
        tmp_path,
        monkeypatch,
        job_id="job-att",
        filename="attention.pdf",
        text="Scaled dot-product attention divides scores by sqrt d_k.",
    )
    j2 = _job(
        tmp_path,
        monkeypatch,
        job_id="job-bert",
        filename="bert.pdf",
        text="BERT uses masked language modeling and next sentence prediction.",
    )
    idx1 = query_service.load_index_for_job(j1)
    idx2 = query_service.load_index_for_job(j2)
    merged = merge_job_indexes([(j1, idx1), (j2, idx2)])
    hits = merged.search("BERT masked language", top_k=3, mode="bm25")
    assert hits
    assert any("bert.pdf" in (h.get("citation") or "") for h in hits)


def test_retrieve_for_jobs_returns_job_attribution(tmp_path: Path, monkeypatch):
    j1 = _job(
        tmp_path,
        monkeypatch,
        job_id="job-att",
        filename="attention.pdf",
        text="Multi-head attention runs in parallel.",
    )
    j2 = _job(
        tmp_path,
        monkeypatch,
        job_id="job-bert",
        filename="bert.pdf",
        text="Transformers are bidirectional encoders.",
    )
    out = query_service.retrieve_for_jobs([j1, j2], "attention parallel", top_k=2)
    assert len(out["job_ids"]) == 2
    assert out["hits"]
    assert out["hits"][0]["job_id"] in {"job-att", "job-bert"}
    assert out["hits"][0]["filename"]


def test_answer_for_jobs_cites_multiple_filenames(tmp_path: Path, monkeypatch):
    j1 = _job(
        tmp_path,
        monkeypatch,
        job_id="job-att",
        filename="attention.pdf",
        text="Attention is all you need for sequence transduction.",
    )
    j2 = _job(
        tmp_path,
        monkeypatch,
        job_id="job-bert",
        filename="bert.pdf",
        text="BERT pre-training uses deep bidirectional transformers.",
    )
    out = query_service.answer_for_jobs([j1, j2], "transformers", top_k=2)
    assert out["answer"]
    assert out["hits"]
    assert any(h.get("filename") for h in out["hits"])


def test_load_ready_job_indexes_rejects_incomplete():
    job = SimpleNamespace(id="x", status=STATUS_QUEUED, attempt=1, company_code="acme")
    with pytest.raises(JobsNotReadyError):
        from document_intelligence.multi_query import load_ready_job_indexes

        load_ready_job_indexes([job])


def test_load_ready_job_indexes_skips_missing_index_when_another_is_ready(tmp_path, monkeypatch):
    ready = _job(tmp_path, monkeypatch, job_id="job-ready", filename="ok.pdf", text="attention is all you need")
    missing = SimpleNamespace(
        id="job-missing",
        company_code="acme_co",
        filename="gone.pdf",
        status=STATUS_COMPLETED,
        attempt=1,
        index_dir=str(tmp_path / "nope"),
    )
    from document_intelligence.multi_query import load_ready_job_indexes

    loaded = load_ready_job_indexes([missing, ready])
    assert [j.id for j, _ in loaded] == ["job-ready"]


@pytest.mark.asyncio
async def test_multi_retrieve_endpoint_404_missing_job():
    body = router_mod.MultiQueryRequest(job_ids=["missing"], query="hi")
    with patch.object(
        router_mod.ingest_service,
        "get_jobs_for_company",
        new=AsyncMock(side_effect=ValueError("ingest jobs not found: missing")),
    ):
        with pytest.raises(Exception) as exc:
            await router_mod.retrieve_across_jobs(
                body=body, current_user=_USER, db=AsyncMock()
            )
    assert getattr(exc.value, "status_code", None) == 404


@pytest.mark.asyncio
async def test_multi_answer_endpoint_ok(tmp_path: Path, monkeypatch):
    j1 = _job(
        tmp_path,
        monkeypatch,
        job_id="job-att",
        filename="attention.pdf",
        text="Encoder decoder stacks use attention.",
    )
    body = router_mod.MultiQueryRequest(
        job_ids=[j1.id], query="encoder decoder attention", top_k=2
    )
    with patch.object(
        router_mod.ingest_service,
        "get_jobs_for_company",
        new=AsyncMock(return_value=[j1]),
    ):
        resp = await router_mod.answer_across_jobs(
            body=body, current_user=_USER, db=AsyncMock()
        )
    assert resp["answer"]
    assert resp["job_ids"] == [j1.id]
