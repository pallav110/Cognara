"""Abstention evaluation unit tests."""
from __future__ import annotations

import json
from pathlib import Path

from document_intelligence.abstention_eval import (
    evaluate_abstention_at_threshold,
    load_abstention_gold,
    pick_best_threshold,
)
from document_intelligence.chunking import chunk_document
from document_intelligence.index import ChunkIndex
from document_intelligence.models import DocumentBlock, ParsedDocument


def _pack():
    doc = ParsedDocument(
        document_id="attention_is_all_you_need",
        filename="a.pdf",
        parser_name="docling",
        pages_count=1,
        blocks=[
            DocumentBlock(
                block_id="b1",
                content_type="heading",
                text="Attention Is All You Need",
                page_start=1,
                line_start=1,
            ),
            DocumentBlock(
                block_id="b2",
                content_type="paragraph",
                text="Scaled Dot-Product Attention divides by sqrt(d_k).",
                page_start=1,
                line_start=2,
            ),
        ],
    )
    return chunk_document(doc, max_chars=4000)


def test_load_and_evaluate_abstention(tmp_path: Path):
    gold = tmp_path / "gold.json"
    gold.write_text(
        json.dumps(
            [
                {
                    "id": "neg1",
                    "query": "MongoDB sharding replica set",
                    "document_id": "attention_is_all_you_need",
                    "gold_kind": "negative_unsupported",
                    "expect_abstain": True,
                },
                {
                    "id": "pos1",
                    "query": "Attention Is All You Need title",
                    "document_id": "attention_is_all_you_need",
                    "gold_kind": "positive_low_score",
                    "expect_abstain": False,
                    "expected_page": 1,
                    "must_find_phrase": "Attention Is All You Need",
                },
            ]
        ),
        encoding="utf-8",
    )
    items = load_abstention_gold(gold)
    index = ChunkIndex.build(_pack(), with_dense=False)

    # A loose score threshold does not make an unsupported question
    # answerable: the coverage gate still abstains when the evidence does
    # not cover the question's subject. The negative case ("MongoDB
    # sharding replica set") is about a topic the document never mentions,
    # so it is a false acceptance only if the system answers it.
    low = evaluate_abstention_at_threshold(index, items, min_score=-2.0)
    assert low["false_abstention_rate"] == 0.0
    assert low["false_acceptance_rate"] == 0.0

    # A strict threshold abstains on everything.
    high = evaluate_abstention_at_threshold(index, items, min_score=1e9)
    assert high["false_abstention_rate"] == 1.0
    assert high["false_acceptance_rate"] == 0.0


def test_pick_best_threshold():
    sweep = [
        {
            "min_score": 2.0,
            "false_acceptance_rate": 0.2,
            "false_abstention_rate": 0.0,
            "citation_support_precision": 1.0,
            "answered_n": 1,
        },
        {
            "min_score": 5.0,
            "false_acceptance_rate": 0.04,
            "false_abstention_rate": 0.03,
            "citation_support_precision": 0.95,
            "answered_n": 2,
        },
    ]
    best = pick_best_threshold(
        sweep,
        max_false_acceptance=0.05,
        max_false_abstention=0.05,
        min_citation_precision=0.90,
    )
    assert best is not None
    assert best["min_score"] == 5.0
