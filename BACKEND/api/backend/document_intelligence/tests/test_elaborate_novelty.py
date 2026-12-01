"""Elaborate expands the short answer using anchored + additional evidence."""
from __future__ import annotations

from document_intelligence.answer import (
    _elaborate_not_expanded,
    _merge_hits_unique,
    _pick_elaborate_evidence_hits,
    build_prompt,
)
from document_intelligence.llm_answer import llm_answer_rules


def test_elaborate_prompt_asks_to_expand_prior_answer():
    rules = llm_answer_rules(
        "elaborate",
        prior_answer="BERT uses masked language modeling.",
    )
    assert "expand" in rules.lower()
    assert "do not copy verbatim" in rules.lower()
    assert "masked language modeling" in rules


def test_build_prompt_passes_prior_answer():
    prompt = build_prompt(
        "What is BERT?",
        [{"citation": "a.pdf p.1", "text_preview": "More detail about pre-training."}],
        for_llm=True,
        detail_level="elaborate",
        prior_answer="Short summary only.",
    )
    assert "Short summary only." in prompt


def test_pick_elaborate_anchors_prior_chunks_then_adds_more():
    prior = "The Transformer uses attention only."
    hits = [
        {
            "chunk_id": "a",
            "score": 10.0,
            "text_preview": "The Transformer uses attention only for sequence modeling.",
        },
        {
            "chunk_id": "b",
            "score": 8.0,
            "text_preview": (
                "BERT is trained with masked language modeling and next sentence prediction."
            ),
        },
        {
            "chunk_id": "c",
            "score": 7.0,
            "text_preview": "Training used large corpora.",
        },
    ]
    picked = _pick_elaborate_evidence_hits(
        hits,
        "What is BERT?",
        prior,
        prior_chunk_ids=["a"],
        max_hits=2,
    )
    assert picked[0]["chunk_id"] == "a"
    assert picked[1]["chunk_id"] in {"b", "c"}


def test_merge_hits_unique_preserves_anchor_order():
    a = {"chunk_id": "a", "citation": "a.pdf p.1"}
    b = {"chunk_id": "b", "citation": "a.pdf p.2"}
    merged = _merge_hits_unique([a], [b, a], max_hits=3)
    assert [h["chunk_id"] for h in merged] == ["a", "b"]


def test_elaborate_not_expanded_detects_short_rephrase():
    short = "BERT uses masked language modeling for language understanding."
    repeat = "BERT uses masked language modeling for language understanding tasks."
    assert _elaborate_not_expanded(repeat, short) is True
    longer = (
        f"{short} It also uses next sentence prediction during pre-training, "
        "and the model is fine-tuned on downstream tasks with task-specific heads."
    )
    assert _elaborate_not_expanded(longer, short) is False
