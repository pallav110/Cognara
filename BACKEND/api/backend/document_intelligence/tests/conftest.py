"""Test isolation for document-intelligence configuration."""

import pytest


@pytest.fixture(autouse=True)
def _disable_external_decision_models(monkeypatch):
    """Keep offline tests deterministic despite live modes in the local .env."""
    monkeypatch.setenv("DOC_INTEL_DECISION_ANSWERABILITY", "0")
    monkeypatch.setenv("DOC_INTEL_DECISION_QUERY_UNDERSTANDING", "0")
    monkeypatch.setenv("DOC_INTEL_JEV_ANSWERABILITY", "0")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
