"""Overview / 'what is this paper about' retrieval fixes."""
from __future__ import annotations

from document_intelligence.answer import (
    _is_llm_abstain_phrase,
    _pick_overview_evidence_hits,
    answer_question,
    build_prompt,
)
from document_intelligence.index import ChunkIndex
from document_intelligence.query_understanding import (
    expand_overview_query,
    looks_like_overview_query,
)
from document_intelligence.tests.test_llm_answer import _attention_pack


def test_looks_like_overview_query():
    assert looks_like_overview_query("whats this attention is all you need paper about")
    assert looks_like_overview_query("what is this bert paper about")
    assert not looks_like_overview_query("how many encoder layers")


def test_expand_overview_query_adds_abstract_terms():
    expanded = expand_overview_query("what is this paper about")
    assert "abstract" in expanded.lower()
    assert "introduction" in expanded.lower()


def test_overview_prompt_allows_abstract_evidence():
    prompt = build_prompt(
        "what is this paper about?",
        [{"citation": "a.pdf p.1", "text_preview": "Abstract We propose..."}],
        for_llm=True,
    )
    assert "abstract" in prompt.lower()
    assert "overview" in prompt.lower()


def test_pick_overview_evidence_prefers_abstract():
    hits = [
        {
            "chunk_id": "title",
            "text_preview": "Attention Is All You Need\nAshish Vaswani",
            "page_start": 1,
            "score": 10.0,
        },
        {
            "chunk_id": "abs",
            "heading_text": "Abstract",
            "text_preview": "We propose the Transformer architecture.",
            "page_start": 1,
            "score": 5.0,
        },
    ]
    picked = _pick_overview_evidence_hits(hits, "what is this paper about")
    assert picked[0]["chunk_id"] == "abs"


def test_overview_question_answers_from_abstract(monkeypatch):
    index = ChunkIndex.build(_attention_pack(), with_dense=False)
    monkeypatch.setattr(
        "document_intelligence.answer.select_llm_evidence_hits",
        lambda hits, query, **kwargs: (hits[:1], {"mode": "test"}),
    )

    def fake_llm(prompt: str) -> str:
        if _is_llm_abstain_phrase(prompt):
            return "The document does not state this."
        if "Abstract" in prompt or "Transformer" in prompt:
            return (
                "Summary\n"
                "The paper introduces the Transformer, built entirely on attention.\n\n"
                "**Key excerpts**\n"
                "- \"We propose the Transformer...\""
            )
        return "The document does not state this."

    result = answer_question(
        "whats this attention is all you need paper about",
        index,
        generator="llm",
        llm=fake_llm,
    )
    assert "Transformer" in result.answer
    assert "does not state" not in result.answer.lower()
