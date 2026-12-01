"""Regression tests for source routing across a document and a database.

`_mentioned()` decides whether the user explicitly named a source, which
short-circuits routing to that source alone. It used to treat a document's
LLM-generated `topics` as a name.

Topics are generic key words ("refunds", "returns"), so any ordinary
question containing one of them was routed to that document only -- a
question like "are refunds above the allowed limit this quarter" never
reached the database that holds the refund numbers, even when the decision
provider would have selected both.

Topics are now a *hint* that biases the heuristic scorer; only a source
name or a filename counts as an explicit mention.
"""
from __future__ import annotations

import asyncio

from proactive_engine import router as engine_router
from proactive_engine.sources import (
    KIND_DATABASE,
    KIND_DOCUMENT,
    READY,
    KnowledgeSource,
)


def _db(cid=1, name="Sales DB"):
    return KnowledgeSource(
        row_id=cid,
        kind=KIND_DATABASE,
        name=name,
        engine="mysql",
        connection_id=cid,
        profile={"tables": ["orders", "customers", "payments"]},
    )


def _doc(cid=9, name="Refund policy.pdf", topics=("refunds", "returns")):
    return KnowledgeSource(
        row_id=cid,
        kind=KIND_DOCUMENT,
        name=name,
        engine="document",
        connection_id=cid,
        readiness=READY,
        profile={
            "documents": [
                {"filename": name, "status": "completed", "topics": list(topics)}
            ]
        },
    )


def test_topic_word_alone_is_not_an_explicit_mention():
    q = "are refunds above the allowed limit this quarter"
    hits = engine_router._mentioned(q, [_db(), _doc()])
    assert [s.key for s in hits] == [], (
        "a topic word must not be treated as naming the document"
    )


def test_filename_still_counts_as_an_explicit_mention():
    hits = engine_router._mentioned(
        "what does Refund policy.pdf say", [_db(), _doc()]
    )
    assert [s.key for s in hits] == ["doc:9"]


def test_source_name_still_counts_as_an_explicit_mention():
    hits = engine_router._mentioned("total revenue in Sales DB", [_db(), _doc()])
    assert [s.key for s in hits] == ["db:1"]


def test_topic_match_still_biases_the_heuristic_score():
    q = "are refunds above the allowed limit this quarter"
    scores = engine_router._heuristic_scores(q, [_db(), _doc()])
    # The document is about refunds, so it must score above the baseline
    # even though the question never names it.
    assert scores["doc:9"] > 0.2
    assert scores["doc:9"] > scores["db:1"]


def test_topical_hits_reports_the_document():
    q = "are refunds above the allowed limit this quarter"
    hits = engine_router._topical_hits(q, [_db(), _doc()])
    assert hits == {"doc:9"}


def test_topical_hits_is_empty_for_an_unrelated_question():
    hits = engine_router._topical_hits(
        "how many orders were placed", [_db(), _doc()]
    )
    assert hits == set()


def test_topic_does_not_stop_the_decision_provider_being_consulted():
    """A question that names no source must reach the decision provider."""
    calls = {"n": 0}

    class _Provider:
        name = "fake"

        def available(self):
            return True

        async def evaluate(self, state, questions):
            calls["n"] += 1
            probs = {q.id: 0.9 for q in questions if q.id.startswith("use__")}
            probs["needs_decomposition"] = 0.9
            probs["ambiguous"] = 0.0
            from proactive_engine.decision import DecisionOutcome

            return DecisionOutcome(probabilities=probs, provider="fake")

    import proactive_engine.decision as decision_mod

    original_provider = engine_router.get_decision_provider
    original_fallback = engine_router.get_fallback_provider
    engine_router.get_decision_provider = lambda settings=None: _Provider()
    engine_router.get_fallback_provider = lambda settings=None: None
    try:
        plan = asyncio.run(
            engine_router.plan_route(
                question="are refunds above the allowed limit this quarter",
                sources=[_db(), _doc()],
                history=[],
                memory_hits=[],
                clarifications_used=0,
                forced_source_keys=None,
            )
        )
    finally:
        engine_router.get_decision_provider = original_provider
        engine_router.get_fallback_provider = original_fallback

    assert calls["n"] == 1, "the decision provider must be consulted"
    assert plan.route == engine_router.ROUTE_MULTI
    assert {t.key for t in plan.targets} == {"db:1", "doc:9"}
    assert plan.decompose is True
