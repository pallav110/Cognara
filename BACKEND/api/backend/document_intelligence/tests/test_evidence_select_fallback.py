"""Regression: the LLM evidence selector must not throw away usable evidence.

`llm_select_evidence_hits` asks the LLM to pick which retrieved passages
answer the question. When the model replies "NONE" (or an unparseable
answer) the selector returns an empty list, tagged `reason="none_selected"`.

`answer_question` treated that empty list as "no evidence at all" and
abstained — even though the BM25/dense retrieval stage had already returned
matching passages. A single unlucky LLM reply therefore turned a
well-supported question into "Not enough evidence in the document to answer."

The fix keeps abstention for genuinely low-scoring retrievals, but when
retrieval produced relevant hits, an over-strict selector must fall back to
the reranked candidates instead of discarding the evidence.
"""
from __future__ import annotations

from document_intelligence.answer import answer_question
from document_intelligence.chunking import chunk_document
from document_intelligence.index import ChunkIndex
from document_intelligence.models import DocumentBlock, ParsedDocument


def _index():
    doc = ParsedDocument(
        document_id="d1",
        filename="spec.pdf",
        parser_name="docling",
        pages_count=1,
        blocks=[
            DocumentBlock(
                block_id="p0",
                content_type="paragraph",
                text="The maximum operating temperature of the assembly is 85 degrees Celsius.",
                page_start=1,
                line_start=1,
                line_end=1,
            ),
            DocumentBlock(
                block_id="p1",
                content_type="paragraph",
                text="Calibration is performed once every twelve months.",
                page_start=1,
                line_start=2,
                line_end=2,
            ),
        ],
    )
    return ChunkIndex.build(chunk_document(doc, max_chars=2000), with_dense=False)


def test_none_selected_still_answers_from_retrieved_evidence(monkeypatch):
    """A 'NONE' reply must not discard evidence that retrieval already found."""
    index = _index()

    def fake_select(hits, query, **kwargs):
        return [], {"mode": "llm", "reason": "none_selected", "selected_indices": []}

    monkeypatch.setattr(
        "document_intelligence.answer.select_llm_evidence_hits",
        fake_select,
    )

    result = answer_question(
        "What is the maximum operating temperature of the assembly?",
        index,
        generator="llm",
        llm=lambda prompt: "The maximum operating temperature is 85 degrees Celsius.",
    )

    assert result.abstained is False, (
        "retrieval found the passage but the LLM selector's NONE reply "
        "abstained anyway -- usable evidence was discarded"
    )
    assert "85" in (result.answer or "")


def test_none_selected_keeps_hits_available_to_caller(monkeypatch):
    """The hits list must still expose the retrieved passages for the UI."""
    index = _index()

    def fake_select(hits, query, **kwargs):
        return [], {"mode": "llm", "reason": "none_selected", "selected_indices": []}

    monkeypatch.setattr(
        "document_intelligence.answer.select_llm_evidence_hits",
        fake_select,
    )

    result = answer_question(
        "What is the maximum operating temperature of the assembly?",
        index,
        generator="llm",
        llm=lambda prompt: "The maximum operating temperature is 85 degrees Celsius.",
    )

    assert result.hits, "retrieved hits must not be dropped from the response"


def test_genuinely_empty_retrieval_still_abstains(monkeypatch):
    """Abstention must still happen when retrieval really found nothing."""
    index = _index()

    def fake_select(hits, query, **kwargs):
        return [], {"mode": "llm", "reason": "none_selected", "selected_indices": []}

    monkeypatch.setattr(
        "document_intelligence.answer.select_llm_evidence_hits",
        fake_select,
    )

    # A query with no lexical overlap with either block -> BM25 returns nothing.
    result = answer_question(
        "zzzz qqqq unrelated gibberish token",
        index,
        generator="llm",
        llm=lambda prompt: "I don't know.",
    )

    assert result.abstained is True
