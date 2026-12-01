"""Phase 6 evidence answerability tests."""
from __future__ import annotations

from document_intelligence.answer import answer_question
from document_intelligence.answerability import evidence_answerable, evidence_term_coverage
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
                text="Scaled Dot-Product Attention divides scores by sqrt d_k.",
                page_start=1,
                line_start=2,
            ),
        ],
    )
    return chunk_document(doc, max_chars=4000)


def test_evidence_term_coverage():
    index = ChunkIndex.build(_pack(), with_dense=False)
    hits = index.search("scaled dot-product attention", top_k=1, mode="bm25")
    cov = evidence_term_coverage("scaled dot-product attention", hits)
    assert cov["terms_found"] >= 2
    assert cov["coverage_ratio"] > 0


def test_evidence_gate_abstains_unrelated():
    index = ChunkIndex.build(_pack(), with_dense=False)
    result = answer_question(
        "MongoDB replica set sharding",
        index,
        evidence_gate=True,
        min_distinctive_terms=2,
        min_coverage_ratio=0.5,
    )
    assert result.abstained is True
    assert result.generator == "abstain_evidence"


def test_evidence_gate_answers_supported():
    index = ChunkIndex.build(_pack(), with_dense=False)
    result = answer_question(
        "Attention Is All You Need",
        index,
        evidence_gate=True,
        min_distinctive_terms=1,
        min_coverage_ratio=0.25,
    )
    assert result.abstained is False
    assert result.citations


# ── The term floor scales with the question ────────────────────────────────
# The floor used to be a flat 3, which meant a question with fewer than
# three distinctive terms could never be answered however good the
# evidence was. "what is a confusion matrix" has two (confusion, matrix),
# so it was always rejected -- in a book that has a section on evaluation
# metrics. A question with two terms that are BOTH in the evidence is
# better grounded than a question with six of which two are.
def test_required_terms_scales_with_the_question():
    from document_intelligence.answerability import required_distinctive_terms

    assert required_distinctive_terms(1) == 1
    assert required_distinctive_terms(2) == 2
    assert required_distinctive_terms(3) == 3
    assert required_distinctive_terms(4) == 3
    assert required_distinctive_terms(6) == 3
    assert required_distinctive_terms(8) == 4
    assert required_distinctive_terms(0) == 0


def test_a_two_term_question_can_be_answered():
    """Both terms in the evidence is enough, whatever the flat floor said."""
    from document_intelligence.answerability import (
        evidence_answerable,
        required_distinctive_terms,
    )

    hits = [{"text_preview": "A confusion matrix summarises classification results."}]
    answerable, diag = evidence_answerable("confusion matrix", hits)
    assert diag["coverage"]["terms_total"] == 2
    assert diag["required_distinctive_terms"] == 2
    assert answerable is True


def test_a_two_term_question_with_no_overlap_is_still_rejected():
    from document_intelligence.answerability import evidence_answerable

    hits = [{"text_preview": "Pooling reduces the spatial dimensions."}]
    answerable, _diag = evidence_answerable("confusion matrix", hits)
    assert answerable is False
