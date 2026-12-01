"""Follow-up chips for the document path.

A document answer that leaves the reader with nothing to click reads like a
search result rather than a helper. These tests pin the wiring that carries
the suggestions from the document answer all the way to the chat client:
answer -> branch result -> engine payload -> persisted turn.
"""
import pytest

from proactive_engine.engine import (
    _compat_payload,
    _follow_ups_from_results,
)
from proactive_engine.executors import ANSWERED, ABSTAINED, BranchResult
from proactive_engine.sources import KIND_DOCUMENT, KnowledgeSource


def _doc_source():
    return KnowledgeSource(
        row_id=9,
        kind=KIND_DOCUMENT,
        name="aurora_brief.pdf",
        engine="document",
        connection_id=9,
    )


def _branch(status=ANSWERED, follow_ups=None, text="An answer."):
    return BranchResult(
        source=_doc_source(),
        question="what is this doc about",
        status=status,
        text=text,
        meta={"follow_ups": follow_ups or []},
    )


def test_follow_ups_reach_the_client_payload():
    """The chips have to be in the final_answer payload the client reads."""
    chips = [
        {"label": "What are the rate limits?", "query": "What are the rate limits?", "kind": "document"},
    ]
    payload = _compat_payload([], "An answer.", chips)
    assert payload["follow_ups"] == chips


def test_follow_ups_are_collected_from_the_branch():
    chips = [
        {"label": "Q one?", "query": "Q one?", "kind": "document"},
        {"label": "Q two?", "query": "Q two?", "kind": "document"},
    ]
    assert _follow_ups_from_results([_branch(follow_ups=chips)]) == chips


def test_follow_ups_are_deduped_across_branches():
    same = {"label": "Q one?", "query": "Q one?", "kind": "document"}
    other = {"label": "Q two?", "query": "Q two?", "kind": "document"}
    collected = _follow_ups_from_results([_branch(follow_ups=[same]), _branch(follow_ups=[same, other])])
    assert [c["query"] for c in collected] == ["Q one?", "Q two?"]


def test_an_abstained_branch_suggests_nothing():
    """A chip that leads nowhere is worse than no chip."""
    chips = [{"label": "Q?", "query": "Q?", "kind": "document"}]
    assert _follow_ups_from_results([_branch(status=ABSTAINED, follow_ups=chips)]) == []


def test_a_branch_without_suggestions_contributes_none():
    assert _follow_ups_from_results([_branch()]) == []


def test_malformed_suggestions_are_ignored():
    """A junk chip must not reach the client as an empty button."""
    chips = [
        {"label": "", "query": "", "kind": "document"},
        "not-a-dict",
        {"query": "Real question?", "label": "Real question?"},
    ]
    collected = _follow_ups_from_results([_branch(follow_ups=chips)])
    assert [c["query"] for c in collected] == ["Real question?"]


def test_the_chip_count_is_bounded():
    chips = [
        {"label": f"Q {i}?", "query": f"Q {i}?", "kind": "document"} for i in range(10)
    ]
    assert len(_follow_ups_from_results([_branch(follow_ups=chips)])) <= 4


def test_the_payload_defaults_to_no_chips():
    """An answer with nothing to suggest still has to be a valid payload."""
    payload = _compat_payload([], "An answer.")
    assert payload["follow_ups"] == []
    assert payload["content"] == "An answer."
