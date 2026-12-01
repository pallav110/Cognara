"""Regression tests: the structured citations must line up with the Sources list.

The client resolves an inline `[PDF + N]` marker by indexing into the
rendered Sources list. The backend numbers that list. So the structured
`citation_details` array has to have the *same membership and the same
order* as the rendered Sources list -- otherwise a marker binds to the
wrong passage.

Two problems existed:

1. The Sources block can contain table-cell pins as well as chunk
   citations, but the structured array held only chunk citations. A cell
   pin occupied an index in the rendered list with no structured entry
   behind it.

2. `citations` held only label *strings*, so the client could not recover
   the page, score, chunk id or stored geometry and had to re-parse the
   label.

`ordered_source_citations` now builds the structured list from the same
lines, in the same order.
"""
from __future__ import annotations

from document_intelligence.answer import (
    all_source_lines,
    ordered_source_citations,
)


class _Chunk:
    """A real `DocumentChunk` -- the helpers type-check for it."""


def _make_chunk(filename, citation, text, cell_citations=None, chunk_id="c1"):
    from document_intelligence.models import DocumentChunk

    return DocumentChunk(
        chunk_id=chunk_id,
        document_id="doc1",
        filename=filename,
        citation=citation,
        policy="section",
        text=text,
        char_count=len(text),
        max_chars_budget=4000,
        page_start=1,
        page_end=1,
        heading_text="",
        table_cell_citations=cell_citations or [],
    )


def _hit(chunk, *, score=1.0, rank=1, chunk_id="c1"):
    return {
        "rank": rank,
        "score": score,
        "chunk_id": chunk_id,
        "citation": chunk.citation,
        "page_start": chunk.page_start,
        "page_end": chunk.page_end,
        "heading_text": "",
        "text_preview": chunk.text,
        "table_cell_citations": list(chunk.table_cell_citations),
        "chunk": chunk,
    }


def _hits_with_a_cell_pin():
    from document_intelligence.models import TableCellCitation

    cell = TableCellCitation(
        table_id="table-0",
        row=1,
        col=0,
        text="28.4",
        page=4,
        line_start=5,
        line_end=5,
    )
    a = _make_chunk("a.pdf", "a.pdf p.3", "The warranty is 24 months.", chunk_id="c1")
    b = _make_chunk("b.pdf", "b.pdf p.9", "Support is available weekdays.", chunk_id="c2")
    # A chunk whose own citation is the page; the cell pin is a *separate*
    # line the Sources block adds, not the chunk's citation.
    c = _make_chunk(
        "a.pdf",
        "a.pdf p.4",
        "BLEU 28.4",
        cell_citations=[cell],
        chunk_id="c3",
    )
    return [_hit(a, score=1.2, rank=1, chunk_id="c1"),
            _hit(b, score=0.8, rank=2, chunk_id="c2"),
            _hit(c, score=0.4, rank=3, chunk_id="c3")]


def test_structured_citations_match_the_sources_list_one_for_one():
    hits = _hits_with_a_cell_pin()
    lines = all_source_lines(hits, query="BLEU")
    details = ordered_source_citations(hits, query="BLEU")

    assert len(details) == len(lines), (
        "the structured citations and the rendered Sources list must have the "
        "same length, or a `[PDF + N]` marker binds to the wrong entry"
    )
    for line, detail in zip(lines, details):
        assert detail["citation"] == line


def test_a_chunk_citation_keeps_its_page_score_and_chunk_id():
    hits = _hits_with_a_cell_pin()
    details = ordered_source_citations(hits, query="BLEU")

    first = details[0]
    assert first["citation"] == "a.pdf p.3"
    assert first["page_start"] == 1
    assert first["score"] == 1.2
    assert first["chunk_id"] == "c1"


def test_a_cell_pin_is_marked_and_claims_no_page_or_chunk():
    hits = _hits_with_a_cell_pin()
    details = ordered_source_citations(hits, query="BLEU")

    pin = details[-1]
    assert pin["citation"].startswith("a.pdf p.4")
    assert "r1c0" in pin["citation"]
    assert pin.get("is_table_cell_pin") is True
    assert pin["chunk_id"] is None
    assert pin["score"] is None
    assert pin["page_start"] is None


def test_no_hits_produces_no_details():
    assert ordered_source_citations([], query="x") == []


def test_the_sources_block_and_the_details_agree():
    """The rendered Sources block and the structured list must not diverge."""
    from document_intelligence.answer import sources_block

    hits = _hits_with_a_cell_pin()
    block = sources_block(hits, query="BLEU")
    details = ordered_source_citations(hits, query="BLEU")

    bullets = [
        line.lstrip("- ").strip()
        for line in block.splitlines()
        if line.strip().startswith("- ")
    ]
    assert bullets == [d["citation"] for d in details]
