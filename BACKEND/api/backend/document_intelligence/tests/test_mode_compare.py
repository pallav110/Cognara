"""Mode compare harness unit test (BM25 only; dense optional)."""
from __future__ import annotations

import json
from pathlib import Path

from document_intelligence.models import DocumentBlock, ParsedDocument
from document_intelligence.run_mode_compare import compare_modes


def test_mode_compare_bm25_only(tmp_path: Path):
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
            DocumentBlock(
                block_id="b2",
                content_type="paragraph",
                text="Scaled Dot-Product Attention is defined here.",
                page_start=1,
                line_start=2,
            ),
        ],
    )
    parsed_path = tmp_path / "parsed.json"
    parsed_path.write_text(parsed.model_dump_json(), encoding="utf-8")
    gold_path = tmp_path / "gold.json"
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
    out = tmp_path / "report.json"
    report = compare_modes(
        parsed=parsed_path,
        gold_path=gold_path,
        out=out,
        with_dense=False,
    )
    assert report["recommendation"] == "keep_bm25"
    assert "bm25" in report["modes"]
    assert report["modes"]["bm25"]["pass_rate"] is not None
    assert out.is_file()
