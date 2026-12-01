"""Phase-2 exit harness tests (synthetic ParsedDocument; no Docling)."""
import json
from pathlib import Path

from document_intelligence.models import DocumentBlock, ParsedDocument
from document_intelligence.run_phase2 import (
    AGREED_RETRIEVAL_PASS_RATE,
    LONG_DOC_NOTE,
    run_phase2,
)
from document_intelligence.retrieval_eval import load_gold


def test_attention_and_bert_gold_files_load():
    root = Path(__file__).resolve().parents[1] / "gold"
    att = load_gold(root / "attention_retrieval.json")
    bert = load_gold(root / "bert_retrieval.json")
    assert len(att) >= 5
    assert len(bert) >= 5
    assert all(i.expected_page >= 1 and i.must_find_phrase for i in att + bert)


def test_run_phase2_exit_on_synthetic(tmp_path: Path):
    doc = ParsedDocument(
        document_id="mini_doc",
        filename="mini.pdf",
        parser_name="docling",
        pages_count=1,
        blocks=[
            DocumentBlock(
                block_id="h1",
                content_type="heading",
                text="Methods",
                page_start=1,
                line_start=1,
                line_end=1,
            ),
            DocumentBlock(
                block_id="p1",
                content_type="paragraph",
                text="We use transformers for encoding.",
                page_start=1,
                line_start=2,
                line_end=2,
            ),
        ],
    )
    parsed = tmp_path / "parsed.json"
    parsed.write_text(doc.model_dump_json(indent=2), encoding="utf-8")
    gold = tmp_path / "gold.json"
    gold.write_text(
        json.dumps(
            [
                {
                    "id": "g1",
                    "query": "transformers encoding",
                    "document_id": "mini_doc",
                    "expected_page": 1,
                    "must_find_phrase": "We use transformers for encoding.",
                }
            ]
        ),
        encoding="utf-8",
    )
    out = tmp_path / "exit.json"
    report = run_phase2(
        parsed=parsed,
        gold_path=gold,
        out=out,
        query="transformers encoding",
        index_dir=tmp_path / "idx",
        mode="bm25",
        min_pass_rate=AGREED_RETRIEVAL_PASS_RATE,
    )
    assert out.exists()
    assert report["exit_pass"] is True
    assert report["criteria"]["retrieval_gold"]["pass_rate"] >= AGREED_RETRIEVAL_PASS_RATE
    assert report["criteria"]["e2e_answer_with_page_citation"]["pass"] is True
    assert any("p." in c for c in report["criteria"]["e2e_answer_with_page_citation"]["citations"])
    assert LONG_DOC_NOTE in report["criteria"]["long_doc_async_noted"]["note"]
