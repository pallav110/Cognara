"""Regression tests for the defects the audit verifiers confirmed.

1. A filename containing a space had the filename prefixed twice:
   "My Report.pdf p.1 l.1" became "My Report.pdf Report.pdf p.1 l.1".
   `namespace_chunk` partitioned the citation on the first space, which cut
   *inside* the filename.

2. A retrieval score was rendered as a percentage whenever it happened to
   fall in [0, 1]. BM25 and RRF are relevance metrics, so a BM25 score of
   0.0 (a weak match) was displayed as "0%". The backend now states
   whether a score is a calibrated probability.
"""
from __future__ import annotations

from document_intelligence.multi_query import namespace_chunk
from document_intelligence.models import DocumentChunk


class _Job:
    id = "job-1"
    filename = "My Report.pdf"


def _chunk(citation: str, filename: str = "My Report.pdf") -> DocumentChunk:
    return DocumentChunk(
        chunk_id="c1",
        document_id="d1",
        filename=filename,
        policy="section",
        text="text",
        char_count=4,
        max_chars_budget=100,
        citation=citation,
    )


def test_a_filename_with_a_space_is_not_duplicated():
    out = namespace_chunk(_Job(), _chunk("My Report.pdf p.1 l.1"))
    assert out.citation == "My Report.pdf p.1 l.1"
    assert out.citation.count("My Report.pdf") == 1


def test_a_plain_filename_is_unchanged():
    job = _Job()
    job.filename = "a.pdf"
    out = namespace_chunk(job, _chunk("a.pdf p.3", filename="a.pdf"))
    assert out.citation == "a.pdf p.3"


def test_a_citation_without_a_filename_gets_one():
    job = _Job()
    job.filename = "a.pdf"
    out = namespace_chunk(job, _chunk("p.3", filename="a.pdf"))
    assert out.citation.startswith("a.pdf")


def test_the_job_filename_wins_over_a_stale_chunk_filename():
    """The document the user uploaded is the one the citation must name."""
    job = _Job()
    out = namespace_chunk(job, _chunk("stale.pdf p.1", filename="stale.pdf"))
    assert out.citation.startswith("My Report.pdf")
    assert out.filename == "My Report.pdf"


def test_the_chunk_id_is_namespaced_by_job():
    out = namespace_chunk(_Job(), _chunk("My Report.pdf p.1"))
    assert out.chunk_id.startswith("job-1::")
    assert out.document_id == "job-1"


def test_a_hit_declares_that_its_score_is_not_a_probability():
    """BM25/RRF are relevance metrics; the client must not show them as %."""
    from document_intelligence.chunking import chunk_document
    from document_intelligence.index import ChunkIndex
    from document_intelligence.models import DocumentBlock, ParsedDocument

    doc = ParsedDocument(
        document_id="d1",
        filename="a.pdf",
        parser_name="docling",
        pages_count=1,
        blocks=[
            DocumentBlock(
                block_id="b1",
                content_type="paragraph",
                text="The maximum operating temperature is 85 degrees Celsius.",
                page_start=1,
                line_start=1,
                line_end=1,
            )
        ],
    )
    index = ChunkIndex.build(chunk_document(doc, max_chars=4000), with_dense=False)
    hits = index.search("maximum operating temperature", top_k=3, mode="bm25")
    assert hits
    for hit in hits:
        assert hit.get("score_is_probability") is False
