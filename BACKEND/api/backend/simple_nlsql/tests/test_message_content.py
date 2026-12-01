"""Tests for reasoning-model message content extraction."""

from __future__ import annotations

from langchain_core.messages import AIMessage

from simple_nlsql.schema_explorer.message_content import (
    clarification_text,
    extract_user_visible_text,
)
from simple_nlsql.schema_explorer.outcome import determine_outcome
from simple_nlsql.schema_explorer.contracts import ExplorerStats
from simple_nlsql.schema_explorer.state import ExplorerState
from simple_nlsql.tests.test_explorer_evidence import _outcome_request, new_merge_state


def test_extract_user_visible_text_keeps_only_text_blocks():
    content = [
        {
            "id": "rs_test",
            "type": "reasoning",
            "summary": [
                {
                    "type": "summary_text",
                    "text": "Internal reasoning that must not surface.",
                }
            ],
            "encrypted_content": "gAAAAAB...",
        },
        {
            "type": "text",
            "text": "Should customer states use order origin or seller location?",
        },
    ]

    visible = extract_user_visible_text(content)

    assert "Internal reasoning" not in visible
    assert "encrypted_content" not in visible
    assert visible == "Should customer states use order origin or seller location?"


def test_clarification_text_from_tool_string():
    assert clarification_text("Gross or net revenue?") == "Gross or net revenue?"


def test_clarification_text_from_text_blocks():
    content = [
        {"type": "reasoning", "summary": [{"text": "ignored"}]},
        {"type": "text", "text": "Which date field should I use?"},
    ]

    assert clarification_text(content) == "Which date field should I use?"


def test_outcome_does_not_clarify_on_free_form_model_prose():
    merge_state = new_merge_state("abc123")
    state: ExplorerState = ExplorerState(
        messages=[
            AIMessage(
                content=[
                    {
                        "type": "reasoning",
                        "summary": [{"text": "internal thought"}],
                        "encrypted_content": "gAAAAAB...",
                    },
                    {
                        "type": "text",
                        "text": "Verified analytical grain:\n- Fact table: orders",
                    },
                ]
            )
        ],
    )

    outcome = determine_outcome(
        state=state,
        merge_state=merge_state,
        request=_outcome_request("abc123"),
        stats=ExplorerStats(),
    )

    assert outcome != "clarify"
    assert "clarification_question" not in state


def test_outcome_clarifies_only_when_tool_set_question():
    merge_state = new_merge_state("abc123")
    merge_state.clarification_question = "Gross or net revenue?"
    state: ExplorerState = ExplorerState(messages=[])

    outcome = determine_outcome(
        state=state,
        merge_state=merge_state,
        request=_outcome_request("abc123"),
        stats=ExplorerStats(),
    )

    assert outcome == "clarify"
    assert state["clarification_question"] == "Gross or net revenue?"
