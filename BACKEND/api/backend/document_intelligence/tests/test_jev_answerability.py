"""Jev answerability gate: shadow, live, fail-closed."""
from __future__ import annotations

from document_intelligence.decision_model import DecisionResult
from document_intelligence.llm_answerability import (
    env_llm_answerability_gate_enabled,
    evidence_answerability_gate,
    jev_answerability_mode,
    jev_answerability_threshold,
)


def _hits():
    return [
        {
            "citation": "bert.pdf p.1",
            "score": 5.0,
            "text_preview": "BERT uses masked language modeling.",
            "chunk": None,
        }
    ]


def _fake_jev(probability: float):
    def evaluate(state, questions, *, timeout_s=10.0):
        return {
            "answerable": DecisionResult(
                value=probability,
                confidence=probability,
                raw={"answer": probability},
            )
        }

    return evaluate


def test_env_gate_enabled_when_live(monkeypatch):
    monkeypatch.setenv("DOC_INTEL_DECISION_ANSWERABILITY", "1")
    assert env_llm_answerability_gate_enabled() is True


def test_env_gate_enabled_in_shadow(monkeypatch):
    monkeypatch.setenv("DOC_INTEL_DECISION_ANSWERABILITY", "shadow")
    assert env_llm_answerability_gate_enabled() is True


def test_mode_off_by_default(monkeypatch):
    monkeypatch.delenv("DOC_INTEL_JEV_ANSWERABILITY", raising=False)
    monkeypatch.delenv("DOC_INTEL_DECISION_ANSWERABILITY", raising=False)
    assert jev_answerability_mode() == "off"


def test_threshold_absent_by_default(monkeypatch):
    monkeypatch.delenv("DOC_INTEL_JEV_ANSWERABILITY_THRESHOLD", raising=False)
    monkeypatch.delenv("DOC_INTEL_DECISION_ANSWERABILITY_THRESHOLD", raising=False)
    assert jev_answerability_threshold() is None


def test_generic_answerability_env_overrides_jev_alias(monkeypatch):
    monkeypatch.setenv("DOC_INTEL_JEV_ANSWERABILITY", "0")
    monkeypatch.setenv("DOC_INTEL_DECISION_ANSWERABILITY", "shadow")
    monkeypatch.setenv("DOC_INTEL_JEV_ANSWERABILITY_THRESHOLD", "0.9")
    monkeypatch.setenv("DOC_INTEL_DECISION_ANSWERABILITY_THRESHOLD", "0.4")
    assert jev_answerability_mode() == "shadow"
    assert jev_answerability_threshold() == 0.4


def test_shadow_keeps_legacy_decision(monkeypatch):
    monkeypatch.setenv("DOC_INTEL_DECISION_ANSWERABILITY", "shadow")
    monkeypatch.setenv("DOC_INTEL_JEV_ANSWERABILITY", "shadow")
    monkeypatch.delenv("DOC_INTEL_DECISION_ANSWERABILITY_THRESHOLD", raising=False)
    monkeypatch.delenv("DOC_INTEL_JEV_ANSWERABILITY_THRESHOLD", raising=False)

    def legacy_llm(prompt: str) -> str:
        return "NO"

    answerable, diag = evidence_answerability_gate(
        "What is BERT?",
        _hits(),
        llm_fn=legacy_llm,
        evaluate_fn=_fake_jev(0.95),
    )
    assert answerable is False
    assert diag["jev_answerability"]["mode"] == "shadow"
    assert diag["jev_answerability"]["probability"] == 0.95
    assert diag["jev_answerability"]["legacy_decision"] is False


def test_live_missing_threshold_falls_back_to_legacy(monkeypatch):
    monkeypatch.setenv("DOC_INTEL_DECISION_ANSWERABILITY", "1")
    monkeypatch.setenv("DOC_INTEL_JEV_ANSWERABILITY", "1")
    monkeypatch.delenv("DOC_INTEL_DECISION_ANSWERABILITY_THRESHOLD", raising=False)
    monkeypatch.delenv("DOC_INTEL_JEV_ANSWERABILITY_THRESHOLD", raising=False)

    def legacy_llm(prompt: str) -> str:
        return "YES"

    answerable, diag = evidence_answerability_gate(
        "What is BERT?",
        _hits(),
        llm_fn=legacy_llm,
        evaluate_fn=_fake_jev(0.1),
    )
    assert answerable is True
    assert diag["jev_answerability"]["fallback"] == "missing_threshold"
    assert diag.get("mode") != "jev"


def test_live_with_threshold_uses_jev(monkeypatch):
    monkeypatch.setenv("DOC_INTEL_DECISION_ANSWERABILITY", "live")
    monkeypatch.setenv("DOC_INTEL_JEV_ANSWERABILITY", "live")
    monkeypatch.setenv("DOC_INTEL_DECISION_ANSWERABILITY_THRESHOLD", "0.7")
    monkeypatch.setenv("DOC_INTEL_JEV_ANSWERABILITY_THRESHOLD", "0.7")

    def legacy_llm(prompt: str) -> str:
        return "YES"

    answerable, diag = evidence_answerability_gate(
        "What is BERT?",
        _hits(),
        llm_fn=legacy_llm,
        evaluate_fn=_fake_jev(0.2),
    )
    assert answerable is False
    assert diag["mode"] == "decision_model"
    assert diag["jev_answerability"]["decision"] is False
