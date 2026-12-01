"""Chunk noise detection and evidence-selection regressions."""
from document_intelligence.answer import extractive_answer
from document_intelligence.chunk_quality import (
    figure_noise_ratio,
    is_noisy_index_chunk,
    chunk_quality_multiplier,
)
from document_intelligence.chunking import chunk_document
from document_intelligence.models import DocumentBlock, ParsedDocument
from document_intelligence.multi_rerank import pick_best_hit


def test_figure_noise_detects_pad_token_grid():
    text = (
        "It\nis\nin\nthis\nspirit\n<EOS>\n<pad>\n<pad>\n<pad>\n"
        "Figure 4: Two attention heads"
    )
    assert figure_noise_ratio(text, heading_text="Attention Visualizations") >= 0.75
    assert is_noisy_index_chunk(text, heading_text="Attention Visualizations")


def test_chunking_skips_noisy_visualization_chunk():
    doc = ParsedDocument(
        document_id="doc1",
        filename="attention.pdf",
        parser_name="docling",
        pages_count=2,
        blocks=[
            DocumentBlock(
                block_id="h1",
                content_type="heading",
                text="Attention Visualizations",
                page_start=13,
                line_start=1,
                line_end=1,
            ),
            DocumentBlock(
                block_id="p1",
                content_type="paragraph",
                text="It\nis\nin\n<EOS>\n<pad>\n<pad>\n<pad>\nFigure 4: caption",
                page_start=13,
                line_start=2,
                line_end=20,
            ),
            DocumentBlock(
                block_id="h2",
                content_type="heading",
                text="Abstract",
                page_start=1,
                line_start=1,
                line_end=1,
            ),
            DocumentBlock(
                block_id="p2",
                content_type="paragraph",
                text=(
                    "We propose the Transformer, an encoder-decoder architecture "
                    "based solely on attention mechanisms."
                ),
                page_start=1,
                line_start=2,
                line_end=3,
            ),
        ],
    )
    pack = chunk_document(doc, max_chars=4000)
    texts = " ".join(c.text for c in pack.chunks)
    assert "<pad>" not in texts
    assert "Transformer" in texts


def test_extractive_prefers_prose_over_visualization_tokens():
    hits = [
        {
            "score": 20.0,
            "heading_text": "Attention Visualizations",
            "text_preview": (
                "It\nis\nin\n<EOS>\n<pad>\n<pad>\nFigure 4: Two attention heads"
            ),
            "citation": "attention.pdf p.13",
            "page_start": 13,
            "chunk_id": "bad",
        },
        {
            "score": 8.0,
            "heading_text": "Abstract",
            "text_preview": (
                "We propose the Transformer, an encoder-decoder architecture "
                "based solely on attention mechanisms."
            ),
            "citation": "attention.pdf p.1",
            "page_start": 1,
            "chunk_id": "good",
        },
    ]
    text = extractive_answer("What architecture does the paper introduce?", hits)
    assert "Transformer" in text
    assert "<pad>" not in text
    assert "attention.pdf p.1" in text
    assert "p.13" not in text


def test_pick_best_hit_reranks_within_single_document():
    hits = [
        {
            "filename": "attention.pdf",
            "text_preview": "It\nis\n<pad>\n<pad>\nFigure 4",
            "heading_text": "Attention Visualizations",
            "score": 10.0,
            "page_start": 13,
        },
        {
            "filename": "attention.pdf",
            "text_preview": "Why Self-Attention section explains parallel computation.",
            "heading_text": "Why Self-Attention",
            "score": 3.0,
            "page_start": 6,
        },
    ]
    best = pick_best_hit("Why self-attention?", hits)
    assert "parallel" in best["text_preview"].lower()


def test_configuration_query_boosts_encoder_layer_evidence():
    query = "How many encoder layers does the base Transformer have?"
    config = chunk_quality_multiplier(
        "The encoder is composed of a stack of N = 6 identical layers.",
        heading_text="3 Model Architecture",
        query=query,
        page_start=3,
    )
    generic = chunk_quality_multiplier(
        "Most competitive sequence transduction models have an encoder-decoder structure.",
        heading_text="3 Model Architecture",
        query=query,
        page_start=2,
    )
    assert config > generic
