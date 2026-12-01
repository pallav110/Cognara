"""Phase 2 shadow eval harness (mocked decision model)."""
from __future__ import annotations

from document_intelligence.decision_model import DecisionResult
from document_intelligence.query_understanding_eval import (
    DEFAULT_HOLDOUT_GOLD,
    compare_query_understanding_shadow_row,
    load_query_understanding_gold,
    phase2_shadow_approval_gates,
    summarize_shadow_rows,
)


def _fake_evaluate_factory(intent="document", query_type="compare_docs", target="both"):
    def evaluate(state, questions, *, timeout_s=10.0):
        out = {
            "intent": DecisionResult(value=intent, confidence=0.9, raw={}),
            "query_type": DecisionResult(value=query_type, confidence=0.85, raw={}),
            "needs_rewrite": DecisionResult(value=True, confidence=0.8, raw={}),
        }
        if "target_docs" in questions:
            out["target_docs"] = DecisionResult(value=target, confidence=0.75, raw={})
        return out

    return evaluate


def test_gold_loads():
    items = load_query_understanding_gold(DEFAULT_HOLDOUT_GOLD)
    assert len(items) >= 20
    assert any(i.category == "greeting" for i in items)
    assert any(i.category == "compare" for i in items)


def test_shadow_retrieval_unchanged_with_mock_decision():
    items = load_query_understanding_gold(DEFAULT_HOLDOUT_GOLD)
    item = next(i for i in items if i.id == "qu_followup_diff_both")
    row = compare_query_understanding_shadow_row(
        item,
        evaluate_fn=_fake_evaluate_factory(),
    )
    assert row["retrieval_unchanged"] is True
    assert row["called_decision_model"] is True
    assert row["decision_available"] is True
    assert row["greeting_regression"] is False


def test_shadow_greeting_never_calls_decision_model():
    items = load_query_understanding_gold(DEFAULT_HOLDOUT_GOLD)
    item = next(i for i in items if i.id == "qu_greet_hello")
    row = compare_query_understanding_shadow_row(
        item,
        evaluate_fn=_fake_evaluate_factory(intent="greeting"),
    )
    assert row["called_decision_model"] is False
    assert row["retrieval_unchanged"] is True


def test_decision_failure_falls_back_cleanly():
    items = load_query_understanding_gold(DEFAULT_HOLDOUT_GOLD)
    item = next(i for i in items if i.id == "qu_fact_bert_mlm")

    def fail_evaluate(state, questions, *, timeout_s=10.0):
        from document_intelligence.decision_model import DecisionModelError

        raise DecisionModelError("timeout")

    row = compare_query_understanding_shadow_row(item, evaluate_fn=fail_evaluate)
    assert row["called_decision_model"] is True
    assert row["decision_available"] is False
    assert row["retrieval_unchanged"] is True


def test_approval_gates_structure():
    summary = summarize_shadow_rows(
        [
            {
                "called_decision_model": True,
                "decision_available": True,
                "retrieval_unchanged": True,
                "greeting_regression": False,
                "intent_agreement": True,
                "query_type_agreement": True,
                "needs_rewrite_agreement": True,
                "target_docs_agreement": True,
                "unnecessary_rewrite_risk": False,
                "gold_target_docs_match": True,
                "category": "compare",
                "legacy": {"intent": "document"},
            }
        ]
    )
    gates = phase2_shadow_approval_gates(summary)
    assert "no_greeting_regressions" in gates
    assert "retrieval_unchanged" in gates
    assert gates["retrieval_unchanged"] is True
