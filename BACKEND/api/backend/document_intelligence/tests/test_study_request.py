"""Tests for the guide (study-request) detection and the study answer rules.

The document assistant has to behave as a *guide* for a reader who wants
to understand the material, and as a lookup for a reader who wants one
fact. Which of the two applies is decided by the reader's INTENT, not by
the reason they give for asking -- an exam, a new job and plain curiosity
all want the same shape of answer.
"""
from __future__ import annotations

import pytest

from document_intelligence.llm_answer import llm_answer_rules
from document_intelligence.query_understanding import looks_like_study_request


# ── Detection ──────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "query",
    [
        # The reader is learning for a reason.
        "I have an upcoming exam",
        "what should I learn for my exam",
        "help me prepare for the midterm",
        "what do I need to know to pass this test",
        "I need to revise this before Friday",
        # The reader wants to understand, with no exam in sight.
        "what can you tell me",
        "what can you tell me more",
        "I want to understand this document",
        "help me understand this",
        "give me an overview",
        "explain the main topics",
        "walk me through this",
        "teach me the key concepts",
        "I need to understand how this works",
        "what should I focus on",
        "explain the overall structure",
        # The reader is new to it, for a reason other than an exam.
        "I am onboarding, what is this",
        "I am new to this team",
        "what does this doc cover",
        "what does the document discuss",
    ],
)
def test_study_requests_are_detected(query):
    assert looks_like_study_request(query), query


@pytest.mark.parametrize(
    "query",
    [
        "What is biasness",
        "what is the default API rate limit",
        "how many rows are in the table",
        "who is the CEO",
        "what does the contract term indemnification mean",
    ],
)
def test_plain_fact_lookups_are_not_study_requests(query):
    """A one-fact question wants a definition, not a guided tour.

    Every one of these still has to be answered -- they just must not be
    answered in the guide's voice.
    """
    assert not looks_like_study_request(query), query


def test_the_reason_for_learning_does_not_change_the_answer_shape():
    """An exam and plain curiosity are the same request.

    Keying the behaviour on "exam" alone would make the assistant worse
    at every other reason to read a document, so both are the same
    intent and the same answer.
    """
    exam = looks_like_study_request("I have an exam, what should I learn")
    curiosity = looks_like_study_request("I want to understand this document")
    assert exam and curiosity


# ── The rules the model is given ───────────────────────────────────────────
def test_guide_rules_ask_for_explanation_not_a_list():
    rules = llm_answer_rules("standard", study_request=True).lower()
    assert "not a table of contents" in rules
    assert "explain what the concepts mean" in rules


def test_guide_rules_do_not_mention_exams():
    """The rules are about understanding, not about exams.

    An exam is one reason to want to understand a document. If the rules
    said "exam", the assistant would give a cramming answer to a reader
    who only wanted to understand the material.
    """
    rules = llm_answer_rules("standard", study_request=True)
    # "exam" as a word -- not as a substring of "example".
    import re

    assert not re.search(r"\bexam\b", rules, re.I)


def test_plain_rules_have_no_guide_instructions():
    rules = llm_answer_rules("standard")
    assert "not a table of contents" not in rules
