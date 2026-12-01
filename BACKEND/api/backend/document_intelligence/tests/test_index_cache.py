"""The loaded index must be reused across requests.

`ChunkIndex.load` rebuilds BM25 from scratch -- tokenizing and stemming
every chunk. On the 680-chunk Deep Learning book that measured 20s of a
~27s answer, against a 6ms search. It was done on every single request.

These tests pin the two properties that make the cache correct: a second
load of an unchanged index is free, and a *changed* index is not served
from the cache.
"""
from pathlib import Path

from document_intelligence import query_service
from document_intelligence.chunking import chunk_document
from document_intelligence.index import ChunkIndex
from document_intelligence.models import DocumentBlock, ParsedDocument


class _Job:
    """The parts of DocIntelIngestJob that load_index_for_job reads."""

    def __init__(self, company_code: str, job_id: str, *, attempt: int = 1, status: str = "completed"):
        self.company_code = company_code
        self.id = job_id
        self.attempt = attempt
        self.status = status
        self.filename = "a.pdf"
        self.timing_json = {}


def _pack(text: str = "We use transformers for encoding."):
    doc = ParsedDocument(
        document_id="doc1",
        filename="a.pdf",
        parser_name="docling",
        pages_count=1,
        blocks=[
            DocumentBlock(
                block_id="p1",
                content_type="paragraph",
                text=text,
                page_start=1,
                line_start=1,
                line_end=1,
            )
        ],
    )
    return chunk_document(doc, max_chars=4000)


def _write_index(index_dir: Path, text: str = "We use transformers for encoding.") -> None:
    ChunkIndex.build(_pack(text), with_dense=False).save(index_dir)


def _install(monkeypatch, tmp_path: Path, job_id: str = "job-1") -> str:
    """Point the canonical index dir at tmp_path and clear the cache."""
    index_dir = tmp_path / "index"
    monkeypatch.setattr(query_service, "canonical_index_dir", lambda job: index_dir)
    query_service._INDEX_CACHE.clear()
    return job_id


def test_second_load_is_served_from_cache(monkeypatch, tmp_path: Path):
    job_id = _install(monkeypatch, tmp_path)
    _write_index(tmp_path / "index")
    job = _Job("TESTCO", job_id)

    calls = {"n": 0}
    real_load = ChunkIndex.load

    def counting_load(index_dir):
        calls["n"] += 1
        return real_load(index_dir)

    monkeypatch.setattr(query_service.ChunkIndex, "load", staticmethod(counting_load))

    first = query_service.load_index_for_job(job)
    second = query_service.load_index_for_job(job)

    assert calls["n"] == 1, "an unchanged index must not be read twice"
    assert first is second


def test_changed_index_is_not_served_from_cache(monkeypatch, tmp_path: Path):
    """A re-ingest rewrites chunks.json; the new content must be read.

    The cache key carries mtime_ns and size, so a rewrite is a new key. This
    is the property that would break if the key were the path alone.
    """
    job_id = _install(monkeypatch, tmp_path)
    _write_index(tmp_path / "index", "We use transformers for encoding.")
    job = _Job("TESTCO", job_id)

    first = query_service.load_index_for_job(job)
    assert any("transformers" in c.text for c in first.pack.chunks)

    # Rewrite the index with different content, as a re-ingest would.
    _write_index(tmp_path / "index", "Entirely different lecture on beekeeping.")

    second = query_service.load_index_for_job(job)
    assert any("beekeeping" in c.text for c in second.pack.chunks)
    assert not any("transformers" in c.text for c in second.pack.chunks)


def test_cache_does_not_grow_without_bound(monkeypatch, tmp_path: Path):
    for i in range(query_service._INDEX_CACHE_MAX + 3):
        index_dir = tmp_path / f"index{i}"
        index_dir.mkdir(parents=True, exist_ok=True)
        _write_index(index_dir)
        monkeypatch.setattr(query_service, "canonical_index_dir", lambda job, d=index_dir: d)
        query_service.load_index_for_job(_Job("TESTCO", f"job-{i}"))

    assert len(query_service._INDEX_CACHE) <= query_service._INDEX_CACHE_MAX


def test_missing_index_raises(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(query_service, "canonical_index_dir", lambda job: tmp_path / "nope")
    query_service._INDEX_CACHE.clear()
    import pytest

    with pytest.raises(query_service.JobIndexMissingError):
        query_service.load_index_for_job(_Job("TESTCO", "job-1"))


def test_not_ready_job_raises(monkeypatch, tmp_path: Path):
    _install(monkeypatch, tmp_path)
    _write_index(tmp_path / "index")
    import pytest

    with pytest.raises(query_service.JobNotReadyError):
        query_service.load_index_for_job(_Job("TESTCO", "job-1", status="running"))
