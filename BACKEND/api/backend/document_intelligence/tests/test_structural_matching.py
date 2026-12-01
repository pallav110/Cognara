"""Tests for matching the model's structural answer back onto the document.

The model was asked to write each topic as
`<heading> -- <one sentence explaining it>`, and to lead with a sentence
saying what the document is. It writes the heading in BOLD, which is the
natural way to write a list.

That broke the match: the document's heading carries no emphasis, so
"**2.12 Example: Principal Components Analysis**" never equalled
"2.12 Example: Principal Components Analysis". Every line failed, the
model's whole answer was thrown away, and the deterministic outline --
bare titles, no explanations, no opener -- took its place.
"""
from __future__ import annotations

from document_intelligence.answer import (
    _match_headings_to_model_output,
    _structural_opener,
)

HEADINGS = [
    {"heading": "2.12 Example: Principal Components Analysis", "page_start": 59},
    {"heading": "3.11 Bayes' Rule", "page_start": 81},
    {"heading": "5.2 Capacity, Overfitting and Underfitting", "page_start": 119},
]


def test_bolded_headings_are_matched():
    raw = (
        "This document is a comprehensive textbook on deep learning, "
        "organized from mathematical foundations through to advanced "
        "probabilistic models.\n\n"
        "1. **2.12 Example: Principal Components Analysis** -- Learn how "
        "linear algebra supports dimensionality reduction.\n"
        "2. **3.11 Bayes' Rule** -- Understand how to update beliefs using "
        "evidence.\n"
    )
    chosen = _match_headings_to_model_output(raw, HEADINGS)
    assert len(chosen) == 2
    assert chosen[0]["heading"] == "2.12 Example: Principal Components Analysis"
    assert chosen[1]["heading"] == "3.11 Bayes' Rule"


def test_the_explanation_is_kept():
    raw = (
        "1. **2.12 Example: Principal Components Analysis** -- Learn how "
        "linear algebra supports dimensionality reduction.\n"
    )
    chosen = _match_headings_to_model_output(raw, HEADINGS)
    assert "dimensionality reduction" in chosen[0]["explanation"]


def test_the_opener_is_kept_separately():
    raw = (
        "This document is a comprehensive textbook on deep learning, "
        "organized from mathematical foundations through to advanced "
        "probabilistic models.\n\n"
        "1. **2.12 Example: Principal Components Analysis** -- Learn how "
        "linear algebra supports dimensionality reduction.\n"
    )
    opener = _structural_opener(raw)
    assert opener.startswith("This document is a comprehensive textbook")
    assert "Principal Components" not in opener


def test_a_bolded_line_is_not_mistaken_for_the_opener():
    """A bolded topic line is prose-shaped; it must not become the opener."""
    raw = (
        "1. **2.12 Example: Principal Components Analysis** -- Learn how "
        "linear algebra supports dimensionality reduction.\n"
    )
    assert _structural_opener(raw) == ""


def test_unbolded_headings_still_match():
    raw = (
        "1. 2.12 Example: Principal Components Analysis -- Learn how "
        "linear algebra supports dimensionality reduction.\n"
    )
    chosen = _match_headings_to_model_output(raw, HEADINGS)
    assert len(chosen) == 1


def test_an_invented_heading_is_still_rejected():
    """The model cannot add a topic the document does not have."""
    raw = (
        "1. **17.4 Quantum Machine Learning** -- Learn about qubits.\n"
    )
    chosen = _match_headings_to_model_output(raw, HEADINGS)
    assert chosen == []
