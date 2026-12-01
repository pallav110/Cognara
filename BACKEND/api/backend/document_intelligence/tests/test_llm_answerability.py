"""LLM answerability parser tests."""
from __future__ import annotations

from document_intelligence.llm_answerability import (
    offline_strict_answerable,
    parse_yes_no,
)
from document_intelligence.chunking import chunk_document
from document_intelligence.index import ChunkIndex
from document_intelligence.models import DocumentBlock, ParsedDocument


def _index():
    doc = ParsedDocument(
        document_id="attention_is_all_you_need",
        filename="a.pdf",
        parser_name="docling",
        pages_count=1,
        blocks=[
            DocumentBlock(
                block_id="b1",
                content_type="paragraph",
                text="Attention Is All You Need introduces the Transformer.",
                page_start=1,
                line_start=1,
            ),
        ],
    )
    return ChunkIndex.build(chunk_document(doc, max_chars=4000), with_dense=False)


def test_parse_yes_no():
    assert parse_yes_no("YES") is True
    assert parse_yes_no("NO") is False
    assert parse_yes_no("NO - unrelated") is False


def test_offline_strict_abstains_unrelated():
    idx = _index()
    hits = idx.search("MongoDB sharding replica set", top_k=1, mode="bm25")
    ok, _ = offline_strict_answerable("MongoDB sharding replica set", hits)
    assert ok is False
