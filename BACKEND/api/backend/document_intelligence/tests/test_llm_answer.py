"""LLM answer generator (opt-in) — synthesis, fallback, citations."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from document_intelligence.answer import (
    answer_question,
    build_prompt,
    select_llm_evidence_hits,
    strip_model_sources_section,
)
from document_intelligence.chunking import chunk_document
from document_intelligence.index import ChunkIndex
from document_intelligence.llm_answer import LlmAnswerError, invoke_answer_llm
from document_intelligence.models import DocumentBlock, ParsedDocument

GOLD = Path(__file__).parent / "fixtures" / "attention_answer_llm_gold.json"


def _attention_pack():
    doc = ParsedDocument(
        document_id="attention",
        filename="attention_is_all_you_need.pdf",
        parser_name="docling",
        pages_count=3,
        blocks=[
            DocumentBlock(
                block_id="h0",
                content_type="heading",
                text="Abstract",
                page_start=1,
                line_start=1,
                line_end=1,
            ),
            DocumentBlock(
                block_id="p0",
                content_type="paragraph",
                text=(
                    "We propose the Transformer, an encoder-decoder architecture based "
                    "solely on attention mechanisms, dispensing with recurrence and "
                    "convolutions entirely."
                ),
                page_start=1,
                line_start=2,
                line_end=4,
            ),
            DocumentBlock(
                block_id="h1",
                content_type="heading",
                text="Why Self-Attention",
                page_start=2,
                line_start=1,
                line_end=1,
            ),
            DocumentBlock(
                block_id="p1",
                content_type="paragraph",
                text=(
                    "Self-attention layers connect all positions with a constant number "
                    "of sequentially executed operations and enable much more parallelization."
                ),
                page_start=2,
                line_start=2,
                line_end=4,
            ),
            DocumentBlock(
                block_id="h2",
                content_type="heading",
                text="Model Architecture",
                page_start=3,
                line_start=1,
                line_end=1,
            ),
            DocumentBlock(
                block_id="p2",
                content_type="paragraph",
                text="The encoder is composed of a stack of N = 6 identical layers.",
                page_start=3,
                line_start=2,
                line_end=2,
            ),
            DocumentBlock(
                block_id="h3",
                content_type="heading",
                text="Results",
                page_start=4,
                line_start=1,
                line_end=1,
            ),
            DocumentBlock(
                block_id="p3",
                content_type="paragraph",
                text="Our model achieved 28.4 BLEU on WMT 2014 English-to-German.",
                page_start=4,
                line_start=2,
                line_end=2,
            ),
        ],
    )
    return chunk_document(doc, max_chars=4000)


def test_build_llm_prompt_omits_sources_instruction():
    prompt = build_prompt("why?", [{"citation": "a.pdf p.1", "text_preview": "x"}], for_llm=True)
    assert "Sources list" not in prompt
    assert "Summary" in prompt
    assert "Key excerpts" in prompt


def test_elaborate_prompt_is_verbatim_prose_only():
    from document_intelligence.answer import strip_structured_answer_sections
    from document_intelligence.llm_answer import llm_answer_rules

    rules = llm_answer_rules("elaborate")
    assert "plain prose" in rules.lower()
    assert "verbatim" in rules.lower()
    assert "summary" in rules.lower()
    assert "Do NOT add headings" in rules
    cleaned = strip_structured_answer_sections(
        "Summary\nShort text.\n\n**Key excerpts**\n- \"quote one\""
    )
    assert "Summary" not in cleaned
    assert "Key excerpts" not in cleaned
    assert "Short text." in cleaned


def test_strip_model_sources_section():
    raw = "Answer body.\n\nSources:\n- fake.pdf p.99"
    assert "fake.pdf" not in strip_model_sources_section(raw)
    assert "Answer body." in strip_model_sources_section(raw)


def test_select_llm_evidence_hits_caps_supporting():
    hits = [
        {
            "chunk_id": "a",
            "score": 10.0,
            "text_preview": "noise <pad> fig",
            "heading_text": "Fig",
            "page_start": 13,
        },
        {
            "chunk_id": "b",
            "score": 5.0,
            "text_preview": "Transformer encoder decoder",
            "heading_text": "Abstract",
            "page_start": 1,
        },
        {
            "chunk_id": "c",
            "score": 4.0,
            "text_preview": "extra context",
            "heading_text": "Intro",
            "page_start": 1,
        },
        {
            "chunk_id": "d",
            "score": 3.0,
            "text_preview": "more context",
            "heading_text": "Intro",
            "page_start": 2,
        },
    ]
    picked, _diag = select_llm_evidence_hits(
        hits,
        "What architecture?",
        max_hits=3,
        llm_fn=lambda _prompt: "1",
    )
    assert len(picked) == 1
    assert picked[0]["chunk_id"] == "b"


def test_llm_generator_synthesizes_not_extractive(monkeypatch):
    index = ChunkIndex.build(_attention_pack(), with_dense=False)

    def fake_llm(prompt: str) -> str:
        return (
            "The paper introduces the Transformer, an encoder-decoder model "
            "built only on attention.\n\nSources:\n- invented.pdf p.99"
        )

    monkeypatch.setattr(
        "document_intelligence.answer.select_llm_evidence_hits",
        lambda hits, query, **kwargs: (hits[:1], {"mode": "test"}),
    )

    result = answer_question(
        "What architecture does the paper introduce?",
        index,
        generator="llm",
        llm=fake_llm,
    )
    assert result.generator == "llm"
    assert "invented.pdf" not in result.answer
    assert "attention_is_all_you_need.pdf" in result.answer
    assert len(result.citations) >= 1
    assert "Transformer" in result.answer
    assert result.answer_meta.get("requested_generator") == "llm"


def test_llm_cross_document_answer_cites_all_evidence_documents(monkeypatch):
    hits = [
        {
            "filename": "attention.pdf",
            "citation": "attention.pdf p.1",
            "text_preview": "The Transformer uses attention for sequence transduction.",
            "heading_text": "Abstract",
            "score": 5.0,
            "page_start": 1,
        },
        {
            "filename": "bert.pdf",
            "citation": "bert.pdf p.2",
            "text_preview": "BERT uses masked language modeling for language understanding.",
            "heading_text": "Pre-training",
            "score": 4.0,
            "page_start": 2,
        },
    ]

    monkeypatch.setattr(
        "document_intelligence.answer.select_llm_evidence_hits",
        lambda _hits, _query, **kwargs: (hits, {"mode": "test"}),
    )

    result = answer_question(
        "How do these papers use attention and language modeling?",
        index=ChunkIndex.build(_attention_pack(), with_dense=False),
        hits=hits,
        generator="llm",
        llm=lambda _prompt: "Together, the papers use attention and language modeling.",
    )
    assert "attention.pdf p.1" in result.citations
    assert "bert.pdf p.2" in result.citations


def test_llm_fallback_to_extractive_on_provider_error():
    index = ChunkIndex.build(_attention_pack(), with_dense=False)

    def boom_factory():
        raise RuntimeError("provider down")

    result = answer_question(
        "What architecture does the paper introduce?",
        index,
        generator="llm",
        llm_model_factory=boom_factory,
    )
    assert result.generator == "extractive_fallback"
    assert "Transformer" in result.answer or "encoder" in result.answer.lower()
    assert result.answer_meta.get("llm_fallback_reason")


def test_default_generator_stays_extractive():
    index = ChunkIndex.build(_attention_pack(), with_dense=False)
    result = answer_question("Transformer architecture", index)
    assert result.generator == "extractive"


def test_attention_llm_gold_offline_with_fake_llm(monkeypatch):
    gold = json.loads(GOLD.read_text(encoding="utf-8"))
    index = ChunkIndex.build(_attention_pack(), with_dense=False)

    monkeypatch.setattr(
        "document_intelligence.answer.select_llm_evidence_hits",
        lambda hits, query, **kwargs: (hits[:3], {"mode": "test"}),
    )

    passed = 0
    for item in gold["items"]:
        q = item["query"].lower()

        def fake_llm(prompt: str, *, _q=q) -> str:
            if "ceo" in _q or "home address" in _q:
                return "The document does not state this."
            if "encoder layers" in _q or "how many" in _q:
                return "The base Transformer uses 6 encoder layers."
            if "why" in _q and "self-attention" in _q:
                return "Self-attention enables more parallelization during training."
            if "bleu" in _q:
                return "The model achieved 28.4 BLEU on English-to-German."
            return "The paper introduces the Transformer architecture."

        result = answer_question(
            item["query"],
            index,
            generator="llm",
            llm=fake_llm,
        )
        body = result.answer.lower()
        must = item.get("must_contain") or []
        must_any = item.get("must_contain_any") or []
        must_not = item.get("must_not_contain") or []
        ok = all(m.lower() in body for m in must)
        if must_any:
            ok = ok and any(m.lower() in body for m in must_any)
        ok = ok and all(m.lower() not in body for m in must_not)
        if ok:
            passed += 1
    assert passed >= 4, f"offline llm gold passed {passed}/{len(gold['items'])}"


def test_invoke_answer_llm_timeout(monkeypatch):
    class Slow:
        model_name = "slow"

        def invoke(self, _prompt: str):
            import time

            time.sleep(2)
            return type("R", (), {"content": "late", "response_metadata": {}})()

    monkeypatch.setenv("DOC_INTEL_LLM_TIMEOUT_S", "0.05")
    with pytest.raises(LlmAnswerError):
        invoke_answer_llm("hi", llm=Slow(), timeout_s=0.05)
