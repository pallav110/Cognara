"""LLM abstain phrase must not return misleading citations."""
from __future__ import annotations

from document_intelligence.answer import answer_question
from document_intelligence.index import ChunkIndex
from document_intelligence.tests.test_llm_answer import _attention_pack


def test_llm_abstain_phrase_returns_no_citations(monkeypatch):
    index = ChunkIndex.build(_attention_pack(), with_dense=False)
    hits = index.search("ceo home address", top_k=3)

    monkeypatch.setattr(
        "document_intelligence.answer.select_llm_evidence_hits",
        lambda _hits, _query, **kwargs: (hits[:1], {"mode": "test"}),
    )

    def always_abstain(_prompt: str) -> str:
        return "The document does not state this."

    result = answer_question(
        "What is the CEO home address?",
        index,
        hits=hits,
        generator="llm",
        llm=always_abstain,
    )
    assert result.abstained is True
    assert result.citations == []
    assert "does not state" in result.answer.lower()
    assert "**Sources**" not in result.answer
