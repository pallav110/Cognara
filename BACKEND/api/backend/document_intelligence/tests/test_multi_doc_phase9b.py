"""Phase 9b exit criteria: rerank, extractive pick, multi-doc gold gate."""
from __future__ import annotations

from pathlib import Path

import pytest

from document_intelligence import query_service
from document_intelligence.answer import answer_question, extractive_answer
from document_intelligence.index import ChunkIndex
from document_intelligence.multi_doc_eval import PASS_RATE_GATE, run_phase9b_eval
from document_intelligence.multi_rerank import pick_best_hit, rerank_hit_candidates
from document_intelligence.tests.test_multi_query import _job

GOLD = Path(__file__).parent / "fixtures" / "multi_doc_gold.json"


def test_rerank_ignores_filename_and_uses_chunk_text():
    hits = [
        {
            "filename": "wrong_name.pdf",
            "text_preview": "Generic paper summary table.",
            "citation": "wrong_name.pdf sheet:QA Prompts",
            "score": 20.0,
        },
        {
            "filename": "also_wrong.pdf",
            "text_preview": "BERT is a language representation model pre-trained on unlabeled text.",
            "citation": "also_wrong.pdf p.1",
            "score": 2.0,
        },
    ]
    ordered = rerank_hit_candidates("What is the BERT paper about?", hits)
    assert ordered[0]["text_preview"].startswith("BERT is a language")


def test_rerank_prefers_query_overlap_over_zero_bm25(tmp_path, monkeypatch):
    j_att = _job(
        tmp_path,
        monkeypatch,
        job_id="job-att",
        filename="attention.pdf",
        text="Scaled dot-product attention divides scores by sqrt d_k in transformers.",
    )
    j_bert = _job(
        tmp_path,
        monkeypatch,
        job_id="job-bert",
        filename="bert.pdf",
        text="BERT uses masked language modeling and next sentence prediction.",
    )
    loaded = [
        (j_att, query_service.load_index_for_job(j_att)),
        (j_bert, query_service.load_index_for_job(j_bert)),
    ]
    from document_intelligence.multi_query import collect_per_job_hits

    raw = collect_per_job_hits(
        loaded, "scaled dot-product attention sqrt d_k", top_k_per_doc=2, mode="bm25"
    )
    ranked = rerank_hit_candidates("scaled dot-product attention sqrt d_k", raw)
    assert ranked[0]["filename"] == "attention.pdf"


def test_doc_specific_queries_rank_correct_file_first(tmp_path, monkeypatch):
    filler = (
        "Transformer model architecture encoder decoder model layers use "
        "self-attention model blocks on sequence model inputs."
    )
    j_att = _job(
        tmp_path,
        monkeypatch,
        job_id="job-att",
        filename="attention.pdf",
        text="",
        paragraphs=[filler, filler, filler, filler, filler],
    )
    j_bert = _job(
        tmp_path,
        monkeypatch,
        job_id="job-bert",
        filename="bert.pdf",
        text="BERT pre-training uses masked language modeling and next sentence prediction.",
    )
    out = query_service.retrieve_for_jobs(
        [j_att, j_bert],
        "BERT masked language modeling pre-training",
        top_k=3,
        top_k_per_doc=2,
    )
    assert out["hits"][0]["filename"] == "bert.pdf"

    out2 = query_service.retrieve_for_jobs(
        [j_att, j_bert],
        "scaled dot-product attention sqrt d_k",
        top_k=3,
        top_k_per_doc=2,
    )
    assert out2["hits"][0]["filename"] == "attention.pdf"


def test_extractive_answer_uses_best_hit_not_rank_one():
    hits = [
        {
            "filename": "bert.pdf",
            "score": 0.0,
            "text_preview": "Unrelated gardening tips about soil.",
            "heading_text": "",
            "citation": "bert.pdf p.1",
            "chunk": None,
        },
        {
            "filename": "attention.pdf",
            "score": -1.5,
            "text_preview": "Scaled dot-product attention divides by sqrt d_k.",
            "heading_text": "",
            "citation": "attention.pdf p.1",
            "chunk": None,
        },
    ]
    text = extractive_answer("scaled dot-product attention sqrt d_k", hits)
    assert "sqrt d_k" in text
    assert text.index("sqrt d_k") < text.index("**Sources**")


def test_answer_for_jobs_cites_expected_document(tmp_path, monkeypatch):
    j_att = _job(
        tmp_path,
        monkeypatch,
        job_id="job-att",
        filename="attention.pdf",
        text="Multi-head attention runs in parallel across heads.",
    )
    j_bert = _job(
        tmp_path,
        monkeypatch,
        job_id="job-bert",
        filename="bert.pdf",
        text="BERT masked language modeling pre-trains bidirectional encoders.",
    )
    out = query_service.answer_for_jobs(
        [j_att, j_bert],
        "BERT masked language modeling",
        top_k=3,
        top_k_per_doc=2,
    )
    assert "masked language" in out["answer"].lower()
    assert any("bert.pdf" in c for c in out["citations"])


def test_pick_best_hit_single_doc_reranks_by_quality():
    hits = [
        {
            "filename": "a.pdf",
            "text_preview": "It\nis\n<pad>\n<pad>\nFigure 4",
            "heading_text": "Attention Visualizations",
            "score": 10.0,
            "page_start": 13,
        },
        {
            "filename": "a.pdf",
            "text_preview": "Transformer encoder decoder architecture",
            "heading_text": "Abstract",
            "score": 3.0,
            "page_start": 1,
        },
    ]
    best = pick_best_hit("What architecture does the paper introduce?", hits)
    assert "Transformer" in best["text_preview"]


def test_phase9b_gold_eval_meets_gate(tmp_path):
    report = run_phase9b_eval(GOLD, data_dir=tmp_path / "eval")
    assert report["retrieval"]["summary"]["pass_rate"] >= PASS_RATE_GATE, report
    assert report["exit_criteria"]["retrieval_meets_gate"]
    assert report["exit_criteria"]["answers_meets_gate"]


def test_single_doc_answer_unchanged(tmp_path, monkeypatch):
    j = _job(
        tmp_path,
        monkeypatch,
        job_id="job1",
        filename="solo.pdf",
        text="We use transformers for encoding.",
    )
    index = query_service.load_index_for_job(j)
    result = answer_question("transformers encoding", index, top_k=3, mode="bm25")
    assert result.generator == "extractive"
    assert "transformers" in result.answer.lower()
