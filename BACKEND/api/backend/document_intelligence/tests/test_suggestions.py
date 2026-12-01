"""Document follow-up suggestions.

The suggestions are the difference between a document answer that reads like
a lookup and one that reads like a helper. They have to be grounded in the
document, they must not repeat the question that was just asked, and a
failure to produce them must never cost the reader their answer.

Generation and verification are separate calls: the verifier is what
catches a repeat that is reworded rather than retyped, which is the case
that no string comparison handles reliably.
"""
import pytest

from document_intelligence.suggestions import (
    _asks_the_same_thing,
    _parse_kept_indices,
    _parse_suggestions,
    _to_chips,
    document_suggestions,
)


def test_lines_are_parsed_into_questions():
    raw = "What are the rate limits?\nHow is the limit enforced?\n"
    assert _parse_suggestions(raw) == [
        "What are the rate limits?",
        "How is the limit enforced?",
    ]


def test_numbered_and_bulleted_lines_are_cleaned():
    raw = "- What are the rate limits?\n2. How is it enforced?\n"
    assert _parse_suggestions(raw) == [
        "What are the rate limits?",
        "How is it enforced?",
    ]


def test_a_json_array_is_accepted():
    """The model sometimes answers with JSON despite the instruction."""
    raw = '["What are the rate limits?", "How is it enforced?"]'
    assert _parse_suggestions(raw) == [
        "What are the rate limits?",
        "How is it enforced?",
    ]


def test_fragments_are_dropped():
    """A one-word line is not a question a reader can click."""
    assert _parse_suggestions("Ok\nYes\nWhat are the rate limits?\n") == [
        "What are the rate limits?"
    ]


def test_the_verifier_reply_is_parsed():
    assert _parse_kept_indices("[1,3]", 4) == [1, 3]


def test_an_unparseable_verifier_reply_means_no_verdict():
    """None means "the verifier did not answer" -- not "keep everything"."""
    assert _parse_kept_indices("I think they are all fine", 3) is None
    assert _parse_kept_indices("", 3) is None


def test_out_of_range_verifier_numbers_are_ignored():
    assert _parse_kept_indices("[1,2,9]", 2) == [1, 2]


def test_the_backspot_notices_a_reworded_repeat():
    """The backstop for a missing verification call."""
    assert _asks_the_same_thing(
        "What is this document about?", "What is this doc about?"
    )


def test_the_backstop_keeps_a_genuinely_different_question():
    assert not _asks_the_same_thing(
        "What are the rate limits?", "What should clients do after a 429?"
    )


def test_exact_duplicates_become_one_chip():
    chips = _to_chips(
        ["What are the rate limits?", "what are the rate limits?"],
        query="something else",
    )
    assert len(chips) == 1


def test_a_chip_carries_a_label_and_a_query():
    chips = _to_chips(["What are the rate limits?"], query="something else")
    assert chips[0]["label"] == "What are the rate limits?"
    assert chips[0]["query"] == "What are the rate limits?"
    assert chips[0]["kind"] == "document"


def test_an_llm_failure_returns_no_chips():
    """A missing model must not break the answer the reader already got."""
    def _boom(_prompt):
        raise RuntimeError("no model")

    assert document_suggestions(
        query="what is this doc about",
        answer="An answer.",
        llm_fn=_boom,
    ) == []


def test_an_empty_answer_returns_no_chips():
    assert document_suggestions(
        query="what is this doc about",
        answer="   ",
        llm_fn=lambda _p: "What are the rate limits?",
    ) == []


def test_an_empty_query_returns_no_chips():
    assert document_suggestions(
        query="  ",
        answer="An answer.",
        llm_fn=lambda _p: "What are the rate limits?",
    ) == []


def test_the_suggestions_use_the_answer_and_the_headings():
    """The prompt is what grounds the questions in this document."""
    seen = {}

    def _capture(prompt):
        seen["prompt"] = prompt
        return "What are the rate limits?"

    document_suggestions(
        query="what is this doc about",
        answer="The Zephyr Gateway enforces a 750 requests per minute cap.",
        headings=["Rate limits", "Storage retention"],
        llm_fn=_capture,
        verify_fn=lambda _p: "[1]",
    )
    prompt = seen["prompt"]
    assert "750 requests per minute" in prompt
    assert "Rate limits" in prompt
    assert "what is this doc about" in prompt


def test_the_verifier_sees_the_question_and_the_candidates():
    """The verifier rejects a reworded repeat from the question + candidates."""
    seen = {}

    def _verify(prompt):
        seen["prompt"] = prompt
        return "[1]"

    document_suggestions(
        query="what is this doc about",
        answer="An answer about Aurora.",
        headings=["Overview"],
        llm_fn=lambda _p: "What are the rate limits?\nWho owns the platform?",
        verify_fn=_verify,
    )
    prompt = seen["prompt"]
    assert "what is this doc about" in prompt
    assert "1. What are the rate limits?" in prompt
    assert "2. Who owns the platform?" in prompt


def test_the_verifier_can_reject_a_reworded_repeat():
    """This is the case a string comparison cannot catch."""
    chips = document_suggestions(
        query="what is this doc about",
        answer="An answer.",
        llm_fn=lambda _p: "What is this document about?\nWho owns the platform?",
        verify_fn=lambda _p: "[2]",
    )
    assert [c["query"] for c in chips] == ["Who owns the platform?"]


def test_the_verifier_can_reject_everything():
    chips = document_suggestions(
        query="what is this doc about",
        answer="An answer.",
        llm_fn=lambda _p: "What is this document about?",
        verify_fn=lambda _p: "[]",
    )
    assert chips == []


def test_without_a_verifier_the_backstop_drops_the_repeat():
    """A failed verification must not leave a repeat chip behind."""
    chips = document_suggestions(
        query="what is this doc about",
        answer="An answer.",
        llm_fn=lambda _p: "What is this document about?\nWho owns the platform?",
        verify_fn=lambda _p: "I could not decide",
    )
    assert [c["query"] for c in chips] == ["Who owns the platform?"]


def test_a_verifier_that_raises_falls_back_to_the_backstop():
    def _boom(_prompt):
        raise RuntimeError("no model")

    chips = document_suggestions(
        query="what is this doc about",
        answer="An answer.",
        llm_fn=lambda _p: "What is this document about?\nWho owns the platform?",
        verify_fn=_boom,
    )
    assert [c["query"] for c in chips] == ["Who owns the platform?"]


def test_the_chip_count_is_bounded():
    many = "\n".join(f"Question number {i} about the document?" for i in range(20))
    chips = document_suggestions(
        query="what is this doc about",
        answer="An answer.",
        llm_fn=lambda _p: many,
        verify_fn=lambda _p: "[1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16,17,18,19,20]",
    )
    assert len(chips) <= 4
