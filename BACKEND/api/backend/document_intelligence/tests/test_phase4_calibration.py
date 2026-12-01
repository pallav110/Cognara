"""Phase 4 batch calibration harness."""
from __future__ import annotations

import json
from pathlib import Path

from document_intelligence.models import DocumentBlock, ParsedDocument
from document_intelligence.run_phase4_calibration import (
    AGREED_PASS_RATE,
    MIN_GOLD_FOR_MIN_SCORE_LOCK,
    run_phase4,
)


def _write_parsed(path: Path, doc_id: str, text: str, page: int = 1):
    doc = ParsedDocument(
        document_id=doc_id,
        filename=f"{doc_id}.pdf",
        parser_name="docling",
        pages_count=1,
        blocks=[
            DocumentBlock(
                block_id="b1",
                content_type="paragraph",
                text=text,
                page_start=page,
                line_start=1,
            )
        ],
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"normalized": json.loads(doc.model_dump_json())}),
        encoding="utf-8",
    )


def test_phase4_batch_calibration(tmp_path: Path):
    att_parsed = tmp_path / "att.json"
    bert_parsed = tmp_path / "bert.json"
    _write_parsed(att_parsed, "attention_is_all_you_need", "Attention Is All You Need", 1)
    _write_parsed(bert_parsed, "bert_pretraining", "BERT: Pre-training of Deep Bidirectional Transformers", 1)

    gold_dir = tmp_path / "gold"
    gold_dir.mkdir()
    att_gold = gold_dir / "att.json"
    att_gold.write_text(
        json.dumps(
            [
                {
                    "id": "g1",
                    "query": "title",
                    "document_id": "attention_is_all_you_need",
                    "expected_page": 1,
                    "must_find_phrase": "Attention Is All You Need",
                    "question_type": "heading",
                }
            ]
        ),
        encoding="utf-8",
    )
    bert_gold = gold_dir / "bert.json"
    bert_gold.write_text(
        json.dumps(
            [
                {
                    "id": "g1",
                    "query": "title",
                    "document_id": "bert_pretraining",
                    "expected_page": 1,
                    "must_find_phrase": "BERT: Pre-training",
                    "question_type": "heading",
                }
            ]
        ),
        encoding="utf-8",
    )

    import document_intelligence.run_phase4_calibration as p4

    orig = p4.GOLD_MANIFEST
    p4.GOLD_MANIFEST = [
        {"doc_id": "attention_is_all_you_need", "parsed": att_parsed, "gold": att_gold},
        {"doc_id": "bert_pretraining", "parsed": bert_parsed, "gold": bert_gold},
    ]
    try:
        out = tmp_path / "summary.json"
        summary = run_phase4(out=out)
        assert summary["aggregate"]["gold_n"] == 2
        assert summary["aggregate"]["pass_rate"] == 1.0
        assert summary["aggregate"]["positive_recall_gate_met"] is False  # only 2 gold
        assert summary["aggregate"]["production_min_score_ready"] is False
        assert MIN_GOLD_FOR_MIN_SCORE_LOCK >= 50
        assert AGREED_PASS_RATE == 0.80
    finally:
        p4.GOLD_MANIFEST = orig
