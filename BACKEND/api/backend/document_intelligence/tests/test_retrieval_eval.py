"""Slice B retrieval eval — page-specific provenance, not phrase-anywhere."""
import json
from pathlib import Path

import pytest

from document_intelligence.chunking import chunk_document
from document_intelligence.models import DocumentBlock, ParsedDocument
from document_intelligence.retrieval_eval import (
    Bm25ChunkIndex,
    RetrievalGoldItem,
    chunk_covers_page,
    evaluate_retrieval,
    load_gold,
    phrase_on_expected_page,
)


def _pack():
    doc = ParsedDocument(
        document_id="doc1",
        filename="a.pdf",
        parser_name="docling",
        pages_count=2,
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
                text="We use transformers.",
                page_start=1,
                line_start=2,
                line_end=2,
            ),
            DocumentBlock(
                block_id="p2",
                content_type="paragraph",
                text="Unrelated appendix material.",
                page_start=2,
                line_start=1,
                line_end=1,
            ),
        ],
    )
    return chunk_document(doc, max_chars=4000)


def _multipage_pack():
    """One chunk spanning pages 1–2; phrase only on page 1."""
    doc = ParsedDocument(
        document_id="doc1",
        filename="a.pdf",
        parser_name="docling",
        pages_count=2,
        blocks=[
            DocumentBlock(
                block_id="p1",
                content_type="paragraph",
                text="UniquePhraseOnlyOnPageOne appears here.",
                page_start=1,
                line_start=1,
                line_end=1,
            ),
            DocumentBlock(
                block_id="p2",
                content_type="paragraph",
                text="Different content on page two.",
                page_start=2,
                line_start=1,
                line_end=1,
            ),
        ],
    )
    return chunk_document(doc, max_chars=4000)


def test_phrase_on_expected_page_not_anywhere():
    pack = _pack()
    chunk = next(c for c in pack.chunks if "transformers" in c.text)
    assert any(bc.text for bc in chunk.block_citations)
    assert phrase_on_expected_page(chunk, "We use transformers.", 1) is True
    assert phrase_on_expected_page(chunk, "We use transformers.", 9) is False
    assert chunk_covers_page(chunk, 1) is True


def test_multipage_chunk_does_not_false_pass_wrong_page():
    pack = _multipage_pack()
    assert pack.chunk_count == 1
    chunk = pack.chunks[0]
    assert chunk.page_start == 1 and chunk.page_end == 2
    assert chunk_covers_page(chunk, 2) is True
    # Phrase is in chunk.text and chunk covers page 2 — old metric would pass; new must fail.
    assert "UniquePhraseOnlyOnPageOne" in chunk.text
    assert phrase_on_expected_page(chunk, "UniquePhraseOnlyOnPageOne", 2) is False
    assert phrase_on_expected_page(chunk, "UniquePhraseOnlyOnPageOne", 1) is True

    report = evaluate_retrieval(
        pack,
        [
            RetrievalGoldItem(
                id="wrong_page",
                query="UniquePhraseOnlyOnPageOne",
                expected_page=2,
                must_find_phrase="UniquePhraseOnlyOnPageOne",
            ),
            RetrievalGoldItem(
                id="right_page",
                query="UniquePhraseOnlyOnPageOne",
                expected_page=1,
                must_find_phrase="UniquePhraseOnlyOnPageOne",
            ),
        ],
        top_k=5,
    )
    by_id = {r["id"]: r for r in report["results"]}
    assert by_id["wrong_page"]["pass"] is False
    assert by_id["right_page"]["pass"] is True
    assert by_id["right_page"]["first_matching_rank"] == 1


def test_evaluate_retrieval_pass_and_fail():
    pack = _pack()
    gold = [
        RetrievalGoldItem(
            id="ok",
            query="transformers methods",
            document_id="doc1",
            expected_page=1,
            must_find_phrase="We use transformers.",
        ),
        RetrievalGoldItem(
            id="bad_page",
            query="transformers methods",
            document_id="doc1",
            expected_page=9,
            must_find_phrase="We use transformers.",
        ),
    ]
    report = evaluate_retrieval(pack, gold, top_k=5)
    assert report["config"]["retriever"] in ("bm25_okapi", "token_overlap")
    assert report["config"]["embedding_model"] is None
    assert report["config"]["top_k"] == 5
    assert report["config"]["bm25"]["k1"] == 1.5
    assert report["config"]["bm25"]["b"] == 0.75
    by_id = {r["id"]: r for r in report["results"]}
    assert by_id["ok"]["pass"] is True
    assert by_id["ok"]["first_matching_rank"] is not None
    assert by_id["ok"]["phrase_on_expected_page_in_topk"] is True
    assert by_id["bad_page"]["pass"] is False
    assert by_id["bad_page"]["first_matching_rank"] is None
    assert report["summary"]["passed"] == 1
    assert report["summary"]["failed"] == 1


def test_expected_chunk_id_required_when_set():
    pack = _pack()
    good_id = next(c.chunk_id for c in pack.chunks if "transformers" in c.text)
    report = evaluate_retrieval(
        pack,
        [
            RetrievalGoldItem(
                id="need_chunk",
                query="Methods transformers",
                expected_page=1,
                must_find_phrase="We use transformers.",
                expected_chunk_id="not-a-real-chunk",
            ),
            RetrievalGoldItem(
                id="need_chunk_ok",
                query="Methods transformers",
                expected_page=1,
                must_find_phrase="We use transformers.",
                expected_chunk_id=good_id,
            ),
        ],
        top_k=5,
    )
    by_id = {r["id"]: r for r in report["results"]}
    assert by_id["need_chunk"]["pass"] is False
    assert by_id["need_chunk_ok"]["pass"] is True


def test_load_gold_fixture():
    path = Path(__file__).parent / "fixtures" / "retrieval_gold_sample.json"
    items = load_gold(path)
    assert len(items) == 2
    assert items[0].expected_page == 1


def test_bm25_index_returns_ranked_hits():
    pack = _pack()
    index = Bm25ChunkIndex(pack.chunks)
    hits = index.search("transformers", top_k=3)
    assert hits
    assert "transformers" in hits[0][0].text.lower() or hits[0][1] >= 0


def test_rejects_empty_query_and_bad_top_k():
    pack = _pack()
    index = Bm25ChunkIndex(pack.chunks)
    with pytest.raises(ValueError):
        index.search("   ", top_k=5)
    with pytest.raises(ValueError):
        index.search("transformers", top_k=0)
    with pytest.raises(ValueError):
        evaluate_retrieval(pack, [], top_k=0)
    report = evaluate_retrieval(
        pack,
        [RetrievalGoldItem(id="empty", query="", expected_page=1, must_find_phrase="x")],
        top_k=5,
    )
    assert report["results"][0]["reason"] == "empty_query"
    mismatch = evaluate_retrieval(
        pack,
        [
            RetrievalGoldItem(
                id="wrong_doc",
                query="transformers",
                document_id="other",
                expected_page=1,
                must_find_phrase="We use transformers.",
            )
        ],
        top_k=5,
    )
    assert mismatch["results"][0]["reason"] == "document_id_mismatch"
