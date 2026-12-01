"""Phase 2: decision-model query understanding (borderline cases only)."""
from __future__ import annotations

from document_intelligence.decision_model import DecisionResult
from document_intelligence.query_understanding import (
    classify_intent,
    decision_query_understanding,
    decision_query_understanding_mode,
    needs_decision_query_understanding,
    understand_query,
)


def _fake_evaluate_compare():
    def evaluate(state, questions, *, timeout_s=10.0):
        return {
            "intent": DecisionResult(value="document", confidence=0.9, raw={}),
            "query_type": DecisionResult(value="compare_docs", confidence=0.85, raw={}),
            "needs_rewrite": DecisionResult(value=True, confidence=0.8, raw={}),
            "target_docs": DecisionResult(value="both", confidence=0.75, raw={}),
        }

    return evaluate


def _fake_evaluate_greeting():
    def evaluate(state, questions, *, timeout_s=10.0):
        return {
            "intent": DecisionResult(value="greeting", confidence=0.95, raw={}),
            "query_type": DecisionResult(value="specific_fact", confidence=0.5, raw={}),
            "needs_rewrite": DecisionResult(value=False, confidence=0.5, raw={}),
        }

    return evaluate


def test_mode_off_by_default(monkeypatch):
    monkeypatch.delenv("DOC_INTEL_JEV_QUERY_UNDERSTANDING", raising=False)
    monkeypatch.delenv("DOC_INTEL_DECISION_QUERY_UNDERSTANDING", raising=False)
    assert decision_query_understanding_mode() == "off"


def test_generic_env_overrides_jev_alias(monkeypatch):
    monkeypatch.setenv("DOC_INTEL_JEV_QUERY_UNDERSTANDING", "0")
    monkeypatch.setenv("DOC_INTEL_DECISION_QUERY_UNDERSTANDING", "shadow")
    assert decision_query_understanding_mode() == "shadow"


def test_greeting_never_needs_decision_model():
    assert classify_intent("hello") == "greeting"
    assert needs_decision_query_understanding("hello", documents=["a.pdf", "b.pdf"]) is False


def test_multi_doc_borderline_needs_decision():
    docs = ["bert.pdf", "attention.pdf"]
    assert needs_decision_query_understanding("what is BERT?", documents=docs) is True


def test_obvious_single_doc_skips_decision():
    assert (
        needs_decision_query_understanding(
            "what is the masked language modeling objective in BERT?",
            documents=["bert.pdf"],
        )
        is False
    )


def test_shadow_logs_decision_but_keeps_legacy_rewrite(monkeypatch):
    monkeypatch.setenv("DOC_INTEL_DECISION_QUERY_UNDERSTANDING", "shadow")

    result = understand_query(
        "diff btw the both",
        documents=["bert.pdf", "attention.pdf"],
        session_messages=[
            {"role": "user", "content": "what is BERT?"},
            {"role": "assistant", "content": "BERT uses MLM."},
        ],
        evaluate_fn=_fake_evaluate_compare(),
    )
    assert result.intent == "document"
    qu = result.meta["query_understanding_decision"]
    assert qu["mode"] == "shadow"
    assert qu["decision"]["query_type"] == "compare_docs"
    assert result.retrieval_query != "diff btw the both"


def test_live_uses_decision_greeting_short_circuit(monkeypatch):
    monkeypatch.setenv("DOC_INTEL_DECISION_QUERY_UNDERSTANDING", "live")

    result = understand_query(
        "diff btw both",
        documents=["bert.pdf", "attention.pdf"],
        evaluate_fn=_fake_evaluate_greeting(),
    )
    assert result.intent == "greeting"
    assert result.greeting_reply
    assert result.retrieval_query == ""


def test_live_compare_docs_rewrite(monkeypatch):
    monkeypatch.setenv("DOC_INTEL_DECISION_QUERY_UNDERSTANDING", "live")

    result = understand_query(
        "diff btw the both",
        documents=["bert.pdf", "attention.pdf"],
        session_messages=[
            {"role": "user", "content": "what is BERT?"},
            {"role": "assistant", "content": "BERT uses MLM."},
        ],
        evaluate_fn=_fake_evaluate_compare(),
    )
    assert result.intent == "document"
    assert (
        "compare" in result.retrieval_query.lower()
        or "difference" in result.retrieval_query.lower()
    )
    assert result.meta["query_understanding_decision"]["mode"] == "live"
    assert result.meta.get("target_docs") == ["bert.pdf", "attention.pdf"]


def test_decision_query_understanding_parses_target_docs():
    decision, diag = decision_query_understanding(
        "compare them",
        documents=["bert.pdf", "attention.pdf"],
        evaluate_fn=_fake_evaluate_compare(),
    )
    assert decision is not None
    assert decision.query_type == "compare_docs"
    assert decision.target_docs == ["bert.pdf", "attention.pdf"]
    assert diag["latency_ms"] >= 0
