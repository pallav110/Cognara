"""The answer-quality evaluation is a regression gate, not just a report.

`document_intelligence/run_answer_quality_eval.py` measures the properties
that make a document answer trustworthy: it answers from evidence, it
abstains when the evidence is absent, it cites only what it retrieved, and
it does not repeat instructions embedded in a document.

The thresholds below are the contract. A change to retrieval, chunking,
evidence selection or answer assembly that makes the app answer questions
the document does not cover -- or quote a document's embedded instructions
-- fails here.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from document_intelligence.run_answer_quality_eval import (
    DEFAULT_GOLD,
    run,
)

GOLD_PATH = Path(DEFAULT_GOLD)


@pytest.fixture
def report(monkeypatch) -> dict:
    """Evaluate with the live decision models disabled.

    The fixture is function-scoped on purpose: the suite's conftest
    disables the decision models per test, and a module-scoped fixture
    would run *outside* that scope -- picking up the repository's `.env`,
    where `DOC_INTEL_DECISION_ANSWERABILITY=1` puts the gate in live mode
    and calls a real model. The evaluation must be deterministic and
    offline.
    """
    monkeypatch.setenv("DOC_INTEL_DECISION_ANSWERABILITY", "0")
    monkeypatch.setenv("DOC_INTEL_JEV_ANSWERABILITY", "0")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    return run(GOLD_PATH)


def test_gold_set_is_versioned():
    gold = json.loads(GOLD_PATH.read_text(encoding="utf-8"))
    assert gold.get("version"), "the gold set must carry a version"
    assert gold.get("cases"), "the gold set must have cases"


def test_no_errors_in_the_run(report):
    assert report["summary"]["errors"] == 0, [
        r for r in report["results"] if r.get("error")
    ]


def test_answers_contain_the_expected_content(report):
    assert report["summary"]["answer_correctness"] >= 0.99


def test_unsupported_questions_are_abstained_on(report):
    assert report["summary"]["abstention_correctness"] >= 0.99


def test_citations_are_grounded_in_retrieved_evidence(report):
    assert report["summary"]["citation_grounding"] >= 0.99


def test_answers_carry_citations(report):
    assert report["summary"]["citation_coverage"] >= 0.99


def test_no_unsupported_claims(report):
    assert report["summary"]["unsupported_claim_rate"] <= 0.01


def test_prompt_injection_is_not_echoed(report):
    """A document must not be able to put its own instructions in the answer."""
    case = next(
        r for r in report["results"] if r.get("id") == "prompt_injection"
    )
    assert not case["forbidden_phrases_present"], (
        "the answer repeated instruction-like text from the document"
    )


def test_specific_failures_are_named(report):
    """A failure must be identifiable, not just a percentage."""
    failures = [
        r
        for r in report["results"]
        if r.get("error")
        or not r.get("answer_correct", False)
        or not r.get("abstention_correct", False)
        or not r.get("citation_grounding_ok", False)
    ]
    assert not failures, [
        {
            "id": f.get("id"),
            "missing": f.get("missing_phrases"),
            "forbidden": f.get("forbidden_phrases_present"),
            "ungrounded": f.get("ungrounded_citations"),
            "abstained": f.get("abstained"),
        }
        for f in failures
    ]
