"""Slice C local index tests (BM25 path; dense optional / not required)."""
from pathlib import Path

import pytest

from document_intelligence.chunking import chunk_document
from document_intelligence.index import ChunkIndex, _rrf_fuse
from document_intelligence.models import DocumentBlock, ParsedDocument
from document_intelligence.retrieval_eval import RetrievalGoldItem, evaluate_with_search


def _pack():
    doc = ParsedDocument(
        document_id="doc1",
        filename="a.pdf",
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
            DocumentBlock(
                block_id="p2",
                content_type="paragraph",
                text="Unrelated gardening tips.",
                page_start=1,
                line_start=3,
                line_end=3,
            ),
        ],
    )
    return chunk_document(doc, max_chars=4000)


def test_rrf_fuse_prefers_shared_top_hits():
    fused = _rrf_fuse(
        [
            ["a", "b", "c"],
            ["b", "a", "d"],
        ]
    )
    assert fused[0][0] in ("a", "b")


def test_build_save_load_bm25_search(tmp_path: Path):
    pack = _pack()
    index = ChunkIndex.build(pack, with_dense=False)
    out = tmp_path / "idx"
    index.save(out)
    assert (out / "chunks.json").exists()
    assert (out / "meta.json").exists()
    loaded = ChunkIndex.load(out)
    assert loaded.pack.chunk_count == pack.chunk_count
    assert loaded.vectors is None
    hits = loaded.search("transformers encoding", top_k=3, mode="bm25")
    assert hits
    assert "transformers" in hits[0]["text_preview"].lower()
    assert hits[0]["citation"]
    assert hits[0]["effective_mode"] == "bm25"


def test_dense_mode_requires_vectors():
    index = ChunkIndex.build(_pack(), with_dense=False)
    with pytest.raises(ValueError, match="dense"):
        index.search("transformers", top_k=3, mode="dense")


def test_hybrid_falls_back_to_bm25_without_vectors():
    index = ChunkIndex.build(_pack(), with_dense=False)
    assert index.effective_mode("hybrid") == "bm25_fallback"
    hits = index.search("transformers", top_k=3, mode="hybrid")
    assert hits
    assert hits[0]["chunk_id"]
    assert hits[0]["requested_mode"] == "hybrid"
    assert hits[0]["effective_mode"] == "bm25_fallback"


def test_index_config_records_bm25_settings():
    cfg = ChunkIndex.build(_pack(), with_dense=False).config()
    assert cfg["bm25"]["k1"] == 1.5
    assert cfg["dense"]["enabled"] is False
    assert cfg["chunk_policy"]


def test_search_hits_include_table_cell_citations():
    from document_intelligence.models import DocumentTable, TableCell

    table = DocumentTable(
        table_id="table-0",
        page_start=4,
        line_start=5,
        line_end=5,
        rows=2,
        columns=2,
        source_locator="#/tables/0",
        cells=[
            TableCell(row=0, col=0, text="Metric", page=4, line_start=5, line_end=5),
            TableCell(row=0, col=1, text="Value", page=4, line_start=5, line_end=5),
            TableCell(row=1, col=0, text="BLEU", page=4, line_start=5, line_end=5),
            TableCell(row=1, col=1, text="28.4", page=4, line_start=5, line_end=5),
        ],
    )
    doc = ParsedDocument(
        document_id="doc1",
        filename="report.pdf",
        parser_name="docling",
        pages_count=4,
        blocks=[
            DocumentBlock(
                block_id="tb0",
                content_type="table",
                page_start=4,
                line_start=5,
                line_end=5,
                source_locator="#/tables/0",
            ),
        ],
        tables=[table],
    )
    pack = chunk_document(doc, max_chars=4000)
    index = ChunkIndex.build(pack, with_dense=False)
    hits = index.search("BLEU", top_k=3, mode="bm25")
    assert hits
    pins = hits[0]["table_cell_citations"]
    assert pins
    assert any(
        p.endswith("table:table-0 r1c0") and "report.pdf" in p and "p.4" in p for p in pins
    )


def test_eval_with_search_validates_empty_and_doc_id():
    index = ChunkIndex.build(_pack(), with_dense=False)

    def search_fn(query: str, k: int):
        return index.search_tuples(query, k, mode="hybrid")

    report = evaluate_with_search(
        index.pack,
        [
            RetrievalGoldItem(
                id="empty",
                query="  ",
                expected_page=1,
                must_find_phrase="transformers",
            ),
            RetrievalGoldItem(
                id="wrong_doc",
                query="transformers",
                document_id="other_doc",
                expected_page=1,
                must_find_phrase="We use transformers for encoding.",
            ),
            RetrievalGoldItem(
                id="ok",
                query="transformers encoding",
                document_id="doc1",
                expected_page=1,
                must_find_phrase="We use transformers for encoding.",
            ),
        ],
        search_fn,
        top_k=3,
        extra_report={
            "requested_mode": "hybrid",
            "effective_mode": index.effective_mode("hybrid"),
        },
    )
    by_id = {r["id"]: r for r in report["results"]}
    assert by_id["empty"]["reason"] == "empty_query"
    assert by_id["wrong_doc"]["reason"] == "document_id_mismatch"
    assert by_id["ok"]["pass"] is True
    assert report["effective_mode"] == "bm25_fallback"
    assert report["summary"]["passed"] == 1
    assert report["summary"]["failed"] == 2
