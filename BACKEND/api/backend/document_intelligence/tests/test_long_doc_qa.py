"""Long-doc QA runner unit tests (no Docling / no live PDFs required)."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from document_intelligence.models import ParsedDocument
from document_intelligence.run_long_doc_qa import run_long_doc_qa, run_one


def test_missing_pdf_is_skipped(tmp_path: Path):
    row = run_one(
        {"id": "gone", "path": "no_such.pdf", "tags": [], "gold": {}},
        work_root=tmp_path,
        timeout_s=5,
    )
    assert row["success"] is False
    assert row["failure_kind"] == "missing_input"


def test_run_long_doc_qa_report_shape(tmp_path: Path):
    pdf = tmp_path / "tiny.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    manifest = tmp_path / "m.json"
    manifest.write_text(
        json.dumps(
            [
                {
                    "id": "tiny",
                    "path": str(pdf),
                    "tags": ["synthetic"],
                    "gold": {"expected_pages": 1, "must_find_text": ["Hi"]},
                }
            ]
        ),
        encoding="utf-8",
    )
    from document_intelligence.models import DocumentBlock

    parsed = ParsedDocument(
        document_id="tiny",
        filename="tiny.pdf",
        parser_name="docling",
        pages_count=1,
        blocks=[
            DocumentBlock(
                block_id="b1",
                content_type="paragraph",
                text="Hi there",
                page_start=1,
                line_start=1,
            )
        ],
    )

    with patch(
        "document_intelligence.run_long_doc_qa.parse_document_isolated",
        return_value=(parsed, None, {"peak_rss_mb": 50.0, "wall_seconds": 0.2}),
    ):
        report = run_long_doc_qa(
            manifest=manifest,
            out=tmp_path / "out.json",
            work_dir=tmp_path / "work",
            timeout_s=30,
        )

    assert report["summary"]["ok"] == 1
    row = report["documents"][0]
    assert row["success"] is True
    assert row["pages_count"] == 1
    assert row["chunk_count"] >= 1
    assert row["citation_coverage"] is not None
    assert "parse_latency_s" in row
    assert "index_latency_s" in row
    assert (tmp_path / "out.json").is_file()
