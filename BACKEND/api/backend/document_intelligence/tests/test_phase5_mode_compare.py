"""Phase 5 batch harness smoke test (BM25-only path)."""
from __future__ import annotations

import json
from pathlib import Path

from document_intelligence.models import DocumentBlock, ParsedDocument
from document_intelligence.run_phase5_mode_compare import run_phase5


def test_phase5_batch_bm25_only(tmp_path: Path, monkeypatch):
    parsed = ParsedDocument(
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
        ],
    )
    reports = tmp_path / "reports"
    parsed_dir = reports / "docling_test" / "per_doc"
    parsed_dir.mkdir(parents=True)
    parsed_path = parsed_dir / "attention_is_all_you_need.json"
    parsed_path.write_text(
        json.dumps(
            {
                "document_id": "attention_is_all_you_need",
                "filename": "a.pdf",
                "normalized": parsed.model_dump(),
            }
        ),
        encoding="utf-8",
    )
    gold_dir = tmp_path / "gold"
    gold_dir.mkdir()
    gold_path = gold_dir / "attention_retrieval.json"
    gold_path.write_text(
        json.dumps(
            [
                {
                    "id": "g1",
                    "query": "Attention Is All You Need title",
                    "document_id": "attention_is_all_you_need",
                    "expected_page": 1,
                    "must_find_phrase": "Attention Is All You Need",
                }
            ]
        ),
        encoding="utf-8",
    )

    import document_intelligence.run_phase5_mode_compare as phase5

    monkeypatch.setattr(
        phase5,
        "GOLD_MANIFEST",
        [
            {
                "doc_id": "attention_is_all_you_need",
                "parsed": parsed_path,
                "gold": gold_path,
            }
        ],
    )
    out = tmp_path / "phase5_summary.json"
    summary = run_phase5(out=out, with_dense=False)
    assert summary["aggregate"]["recommendation"] == "keep_bm25"
    assert summary["aggregate"]["pass_rates"]["bm25"] == 1.0
    assert out.is_file()
