"""Regression test: a refusal must be treated as an abstention.

The LLM is told to reply exactly "The document does not state this." when
the evidence is insufficient. The detection was an *exact* match, so a
refusal the model had prefixed with a section heading
("**Summary** The document does not state this.") was not recognised. It
was returned as a normal answer **with citations** -- which reads as if
the document had said it, and is exactly what the module's own test file
("LLM abstain phrase must not return misleading citations") forbids.
"""
from __future__ import annotations

import pytest

from document_intelligence.answer import _is_llm_abstain_phrase


@pytest.mark.parametrize(
    "text",
    [
        "The document does not state this.",
        "the document does not state this",
        "**Summary**\nThe document does not state this.",
        "**Summary** The document does not state this.",
        "Answer: The document does not state this.",
        "_The document does not state this._",
        "  The document does not state this.  ",
        "The document does not state this [1].",
    ],
)
def test_a_refusal_is_detected(text):
    assert _is_llm_abstain_phrase(text) is True


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "The document states that the warranty is 24 months.",
        "Here is the answer to your question.",
    ],
)
def test_a_real_answer_is_not_a_refusal(text):
    assert _is_llm_abstain_phrase(text) is False


def test_a_long_answer_mentioning_the_phrase_is_not_a_refusal():
    """A long answer that quotes the phrase is discussing it, not refusing."""
    text = (
        "The document does not state this for most of the metrics. "
        + "Here is the detailed analysis of what it does contain. " * 6
    )
    assert _is_llm_abstain_phrase(text) is False
