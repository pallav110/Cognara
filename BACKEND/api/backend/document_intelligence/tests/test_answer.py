"""Slice D thin answer path — extractive + citation enforcement."""
from pathlib import Path

import pytest

from document_intelligence.answer import (
    CITATION_POLICY,
    AnswerResult,
    answer_question,
    build_prompt,
    enforce_sources,
    extractive_answer,
    relevant_table_cell_citations,
    sources_block,
)
from document_intelligence.chunking import chunk_document
from document_intelligence.index import ChunkIndex
from document_intelligence.models import (
    DocumentBlock,
    DocumentTable,
    ParsedDocument,
    TableCell,
)


def _pack():
    doc = ParsedDocument(
        document_id="doc1",
        filename="a.pdf",
        parser_name="docling",
        pages_count=1,
        blocks=[
            DocumentBlock(
                block_id="h1",
                content_type="heading",
                text="Methods",
                page_start=1,
                line_start=1,
                line_end=1,
            ),
            DocumentBlock(
                block_id="p1",
                content_type="paragraph",
                text="We use transformers for encoding.",
                page_start=1,
                line_start=2,
                line_end=2,
            ),
            DocumentBlock(
                block_id="p2",
                content_type="paragraph",
                text="Unrelated gardening tips.",
                page_start=1,
                line_start=3,
                line_end=3,
            ),
        ],
    )
    return chunk_document(doc, max_chars=4000)


def _table_pack():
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
        document_id="doc1",
        filename="report.pdf",
        parser_name="docling",
        pages_count=4,
        blocks=[
            DocumentBlock(
                block_id="h1",
                content_type="heading",
                text="Results",
                page_start=4,
                line_start=4,
                line_end=4,
            ),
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
    return chunk_document(doc, max_chars=4000)


def test_extractive_answer_includes_forced_sources():
    index = ChunkIndex.build(_pack(), with_dense=False)
    result = answer_question("transformers encoding", index, top_k=3, mode="bm25")
    assert isinstance(result, AnswerResult)
    assert result.generator == "extractive"
    assert result.citations
    assert "Sources" in result.answer
    assert result.content == result.answer
    assert result.response_type == "answer"
    for cite in result.citations:
        assert cite in result.answer
        assert "p." in cite or "a.pdf" in cite
    assert result.chunk_ids
    assert result.hits[0]["citation"]
    assert result.citation_policy == CITATION_POLICY


def test_table_cell_citations_exposed_and_in_sources():
    index = ChunkIndex.build(_table_pack(), with_dense=False)
    result = answer_question("BLEU score", index, top_k=3, mode="bm25")
    assert result.citations
    assert any("table:table-0" in c for c in result.citations)
    assert result.table_cell_citations
    assert any(
        c.endswith("table:table-0 r1c0") and "report.pdf" in c and "p.4" in c
        for c in result.table_cell_citations
    )
    for pin in result.table_cell_citations:
        assert pin in result.answer
        assert "table:table-0" in pin
    assert result.hits[0]["table_cell_citations"]


def test_relevant_cells_prefer_query_overlap():
    pack = _table_pack()
    index = ChunkIndex.build(pack, with_dense=False)
    hits = index.search("BLEU", top_k=3, mode="bm25")
    pins = relevant_table_cell_citations(
        hits, "BLEU", evidence_text=hits[0]["chunk"].text
    )
    # Query hit on BLEU expands to the same row (value 28.4), not header row.
    assert pins == [
        "report.pdf p.4 l.5 table:table-0 r1c0",
        "report.pdf p.4 l.5 table:table-0 r1c1",
    ]


def test_empty_query_rejected():
    index = ChunkIndex.build(_pack(), with_dense=False)
    with pytest.raises(ValueError, match="query"):
        answer_question("  ", index)


def test_llm_path_overwrites_invented_sources():
    index = ChunkIndex.build(_pack(), with_dense=False)

    def fake_llm(_prompt: str) -> str:
        return (
            "Transformers are used for encoding.\n\n"
            "Sources:\n- invented.pdf p.99 l.1"
        )

    result = answer_question(
        "transformers", index, top_k=2, mode="bm25", llm=fake_llm
    )
    assert result.generator == "llm"
    assert "invented.pdf" not in result.answer
    assert "Sources" in result.answer
    for cite in result.citations:
        assert cite in result.answer
    assert "controlled_sources" in result.citation_policy


def test_enforce_sources_replaces_trailing_block():
    hits = [
        {
            "citation": "a.pdf p.1 l.2",
            "chunk_id": "c1",
            "text_preview": "hello",
        }
    ]
    text = enforce_sources("Body text.\n\nSources:\n- fake.pdf p.9", hits)
    assert "fake.pdf" not in text
    assert "a.pdf p.1 l.2" in text


def test_build_prompt_embeds_citation_strings():
    hits = [
        {
            "citation": "a.pdf p.1 l.2-2",
            "text_preview": "We use transformers.",
            "chunk": None,
        }
    ]
    prompt = build_prompt("what encoding?", hits)
    assert "a.pdf p.1 l.2-2" in prompt
    assert "ONLY the evidence" in prompt or "only" in prompt.lower()


def test_hybrid_effective_mode_on_answer():
    index = ChunkIndex.build(_pack(), with_dense=False)
    result = answer_question("transformers", index, mode="hybrid")
    assert result.requested_mode == "hybrid"
    assert result.effective_mode == "bm25_fallback"


def test_min_score_abstains():
    index = ChunkIndex.build(_pack(), with_dense=False)
    result = answer_question("transformers", index, mode="bm25", min_score=1e9)
    assert result.abstained is True
    assert result.generator == "abstain"
    assert result.citations == []
    assert result.table_cell_citations == []
    assert "enough evidence" in result.answer.lower()
    assert result.top_score is not None
    assert result.top_score < 1e9


def test_extractive_skips_question_heading_for_markdown_answer():
    hits = [
        {
            "score": 15.5,
            "heading_text": "Q1 - What is the price of the NovaPhone X2?",
            "text_preview": "Q1 - What is the price of the NovaPhone X2?",
            "citation": "source.pdf p.4 l.3",
            "chunk_id": "a",
        },
        {
            "score": 8.2,
            "heading_text": "A3 - Compare phones",
            "text_preview": (
                "A3 - Compare the NovaPhone X2 and NovaBook Air 14.\n\n"
                "Answer: NovaPhone X2: n39,999, 1-year warranty."
            ),
            "citation": "source.pdf p.8 l.6-7",
            "chunk_id": "b",
        },
    ]
    text = extractive_answer("What is the price of the NovaPhone X2?", hits)
    assert "Q1 -" not in text
    assert "39,999" in text
    assert "**" in text
    assert "**Sources**" in text


def test_no_hits_still_has_sources_none():
    text = extractive_answer("q", [])
    assert "couldn't find" in text.lower()
    assert sources_block([]) == "**Sources**\n- (none)"


def test_cli_writes_json(tmp_path: Path):
    from document_intelligence import answer as answer_mod

    pack = _pack()
    idx_dir = tmp_path / "idx"
    ChunkIndex.build(pack, with_dense=False).save(idx_dir)
    out = tmp_path / "ans.json"
    rc = answer_mod.main(
        [
            "--index",
            str(idx_dir),
            "--query",
            "transformers",
            "--mode",
            "bm25",
            "--out",
            str(out),
        ]
    )
    assert rc == 0
    data = out.read_text(encoding="utf-8")
    assert "Sources:" in data or "citations" in data
