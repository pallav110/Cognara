"""Per-turn explorer system prompt builder (C5 — testable without LangChain requests)."""

from __future__ import annotations

from typing import Iterable

from simple_nlsql.schema_explorer.structural_gaps import format_structural_gap_nudge
from simple_nlsql.schema_explorer.merge import MergeState, render_scratchpad_for_model
from simple_nlsql.schema_explorer.prompts import EXPLORER_SYSTEM, PIVOT_PROMPT, TRACE_JOIN_PLAYBOOK
from simple_nlsql.schema_explorer.term_expand import prioritize_subject_terms
from simple_nlsql.schema_explorer.unread_candidates import (
    format_unread_candidates_section,
    list_unread_candidates,
)


MAX_SYNONYM_HINTS = 6


def _format_search_patterns(patterns: Iterable[str]) -> str:
    items = [p.strip() for p in patterns if p and p.strip()]
    if not items:
        return "(none)"
    return "\n".join(f"  - {pattern}" for pattern in items)


def _format_synonym_hints(search_terms: list[str]) -> str:
    terms = [t.strip() for t in search_terms if t and t.strip()]
    if not terms:
        return ""
    capped = terms[:MAX_SYNONYM_HINTS]
    line = f"Optional synonym hints: {', '.join(capped)}"
    if len(terms) > MAX_SYNONYM_HINTS:
        line += f" (+{len(terms) - MAX_SYNONYM_HINTS} more)"
    return line + "\n"


def build_turn_system_prompt(
    *,
    base: str | None = None,
    phase: str,
    merge_state: MergeState,
    question: str,
    search_terms: list[str],
    search_patterns: Iterable[str],
    pivot: bool,
    structured_intent: dict | None,
    effective_tables: Iterable[str] | None = None,
) -> str:
    """Assemble explorer system prompt with scratchpad, gaps, and turn instructions."""
    system_prompt = base or EXPLORER_SYSTEM
    if phase == "TRACE":
        system_prompt = f"{system_prompt}\n{TRACE_JOIN_PLAYBOOK}"
    if pivot:
        system_prompt = f"{system_prompt}\n{PIVOT_PROMPT}"

    notebook = merge_state.to_notebook()
    scratchpad = render_scratchpad_for_model(merge_state)
    unread = list_unread_candidates(
        merge_state=merge_state,
        effective_tables=effective_tables or [],
        question=question,
        search_terms=search_terms,
    )
    unread_text = format_unread_candidates_section(unread)
    gap_lines = format_structural_gap_nudge(
        notebook,
        effective_tables=effective_tables or [],
        unread_candidates=unread,
        merge_state=merge_state,
    )
    gap_text = "\n".join(f"- {line}" for line in gap_lines) if gap_lines else "(none listed)"
    search_patterns_text = _format_search_patterns(search_patterns)
    hint_terms = search_terms
    if effective_tables:
        hint_terms = prioritize_subject_terms(
            search_terms,
            question,
            effective_tables,
            structured_intent=structured_intent,
        )
    synonym_hints = _format_synonym_hints(hint_terms)

    turn_instructions = (
        "This turn — follow the Trace & Gap protocol:\n"
        "1. Anchor: which table is your current anchor?\n"
        "2. Trace & audit: what does each read CREATE prove about grain, measures, and dimensions?\n"
        "3. State the gap: what is still missing, in plain terms?\n"
        "4. Expand & verify: call search_schema/read_schema to close the gap, then "
        "emit_grounded_evidence when grounded, or stop when budgets block further calls.\n"
        "Hard stops are only budget exhaustion or repeated zero-result searches — "
        "not an empty hint list.\n"
        "Do not grep a pattern listed under Already used searches.\n"
        "Do not write final SQL.\n"
        "If two hubs compete, contrast them in your reasoning and read an unread candidate "
        "or stop with an explicit assumption."
    )

    system_prompt = (
        f"{system_prompt}\n\n"
        f"User question: {question}\n"
        f"{synonym_hints}\n"
        f"## Scratchpad (confirmed reads only)\n{scratchpad}\n\n"
        f"## Unread candidates (search hits and index names matching the question)\n{unread_text}\n\n"
        f"## Possible remaining slots (hints — you decide)\n{gap_text}\n\n"
        f"## Already used searches\n{search_patterns_text}\n\n"
        "## This turn\n"
        f"{turn_instructions}"
    )
    return system_prompt
