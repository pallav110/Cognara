"""Tests for generic Jev decision_model adapter."""
from __future__ import annotations

from document_intelligence.decision_model import (
    DecisionModelError,
    DecisionResult,
    jev_model_id,
    jev_evaluate,
    normalize_questions_for_gateway,
    parse_jev_response,
)


def test_parse_boolean_probability():
    body = {"answers": {"answerable": 0.82}}
    results = parse_jev_response(body, {"answerable": {"type": "boolean"}})
    assert results["answerable"].confidence == 0.82
    assert results["answerable"].value == 0.82


def test_parse_boolean_dict_shape():
    body = {"answers": {"answerable": {"probability": 0.15}}}
    results = parse_jev_response(body, {"answerable": {"type": "boolean"}})
    assert results["answerable"].confidence == 0.15


def test_parse_typesafe_noul_shape():
    body = {"answers": {"needs_rewrite": {"type": "noul", "noul": 0.86}}}
    results = parse_jev_response(body, {"needs_rewrite": {"type": "boolean"}})
    assert results["needs_rewrite"].confidence == 0.86


def test_typesafe_key_defaults_to_native_api(monkeypatch):
    monkeypatch.delenv("AI_GATEWAY_API_KEY", raising=False)
    monkeypatch.delenv("DOC_INTEL_DECISION_API_URL", raising=False)
    monkeypatch.setenv("TYPESAFE_API_KEY", "apikey_test")
    from document_intelligence.decision_model import decision_api_url, decision_model_id

    assert decision_api_url() == "https://api.typesafe.ai/v1/systemone"
    assert decision_model_id() == "jev-latest"


def test_jev_evaluate_uses_injected_fn():
    def fake_evaluate(state, questions, *, timeout_s=10.0):
        assert "query" in state
        return {
            "answerable": DecisionResult(value=0.9, confidence=0.9, raw={}),
        }

    out = jev_evaluate(
        {"query": "What is BERT?", "evidence": "BERT uses MLM."},
        {"answerable": {"type": "boolean"}},
        evaluate_fn=fake_evaluate,
    )
    assert out["answerable"].confidence == 0.9


def test_http_evaluate_missing_key_raises():
    import os

    old = os.environ.pop("AI_GATEWAY_API_KEY", None)
    old2 = os.environ.pop("TYPESAFE_API_KEY", None)
    old3 = os.environ.pop("VERCEL_AI_GATEWAY_API_KEY", None)
    try:
        from document_intelligence.decision_model import _http_evaluate

        try:
            _http_evaluate({"q": "x"}, {"a": {"type": "boolean"}}, timeout_s=1.0)
            assert False, "expected DecisionModelError"
        except DecisionModelError as exc:
            assert "missing_api_key" in str(exc)
    finally:
        if old is not None:
            os.environ["AI_GATEWAY_API_KEY"] = old
        if old2 is not None:
            os.environ["TYPESAFE_API_KEY"] = old2
        if old3 is not None:
            os.environ["VERCEL_AI_GATEWAY_API_KEY"] = old3


def test_normalize_options_to_criteria():
    out = normalize_questions_for_gateway(
        {
            "intent": {
                "type": "choice",
                "instructions": "Pick one",
                "options": ["document", "greeting"],
            }
        }
    )
    assert "criteria" in out["intent"]
    assert set(out["intent"]["criteria"]) == {"document", "greeting"}
    assert "options" not in out["intent"]


def test_generic_decision_model_env_overrides_jev_alias(monkeypatch):
    monkeypatch.setenv("DOC_INTEL_JEV_MODEL", "typesafe-ai/jev")
    monkeypatch.setenv("DOC_INTEL_DECISION_MODEL", "typesafe-ai/laya")
    assert jev_model_id() == "typesafe-ai/laya"
