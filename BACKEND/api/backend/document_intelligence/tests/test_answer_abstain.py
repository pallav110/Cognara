"""Greeting handling and vague follow-up abstain retry."""
from __future__ import annotations

from document_intelligence.answer import answer_question, build_prompt
from document_intelligence.chunking import chunk_document
from document_intelligence.index import ChunkIndex
from document_intelligence.models import DocumentBlock, ParsedDocument
from document_intelligence.query_understanding import greeting_response, understand_query


def _tiny_index():
    doc = ParsedDocument(
        document_id="d1",
        filename="bert.pdf",
        parser_name="docling",
        pages_count=1,
        blocks=[
            DocumentBlock(
                block_id="p0",
                content_type="paragraph",
                text="BERT uses masked language modeling for language understanding.",
                page_start=1,
                line_start=1,
                line_end=1,
            ),
            DocumentBlock(
                block_id="p1",
                content_type="paragraph",
                text="The Transformer uses self-attention without recurrence.",
                page_start=2,
                line_start=1,
                line_end=1,
            ),
        ],
    )
    return ChunkIndex.build(chunk_document(doc, max_chars=2000), with_dense=False)


def test_greeting_understanding_not_document_abstain():
    result = understand_query("hello", documents=["bert.pdf"])
    assert result.intent == "greeting"
    assert "document" in greeting_response("hello").lower()


def test_standard_prompt_includes_summary_sections():
    prompt = build_prompt(
        "what is bert?",
        [{"citation": "bert.pdf p.1", "text_preview": "BERT uses MLM."}],
        for_llm=True,
        detail_level="standard",
    )
    assert "Summary" in prompt
    assert "Key excerpts" in prompt


def test_vague_followup_retries_with_fallback_query(monkeypatch):
    index = _tiny_index()
    calls: list[str] = []

    def fake_select(hits, query, **kwargs):
        calls.append(query)
        if len(calls) == 1:
            return [], {"mode": "llm", "reason": "none_selected", "selected_indices": []}
        return hits[:1], {"mode": "llm", "selected_indices": [1]}

    monkeypatch.setattr(
        "document_intelligence.answer.select_llm_evidence_hits",
        fake_select,
    )

    fallback = (
        "Compare bert and attention: key differences in architecture and training."
    )
    result = answer_question(
        "diff btw both",
        index,
        generator="llm",
        llm=lambda prompt: "BERT and the Transformer differ in architecture.",
        fallback_retrieval_query=fallback,
    )
    assert len(calls) >= 2
    assert result.abstained is False
