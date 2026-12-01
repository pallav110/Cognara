"""stale_interrupt — pause when a feedback hint references a table that no longer exists.

Raised when hints.table_hints contains a name that is absent from the live DB
(langchain_db.get_usable_table_names()). Grounding already ran get_tables() to
find candidate replacements and stored them in stale_hint.candidates.

Presents the user with replacement candidates (or asks for a free-form answer
when no candidates were found). Updates hints.table_hints with the chosen name
and clears stale_hint so grounding re-runs with the corrected hint.
"""
from __future__ import annotations

import logging

from langchain_core.callbacks.manager import adispatch_custom_event
from langgraph.types import interrupt

from nlsql.intent_refresh import refresh_intent_after_clarification
from nlsql.state import NLSQLState
from nlsql.supervisor.conflict_interrupt import (
    _is_unsure,
    _offer_question,
    _only_real_tables,
    _plausible_table_names,
    _wants_tables,
)

_log = logging.getLogger("nlsql.supervisor.stale_interrupt")


async def stale_interrupt_node(state: NLSQLState) -> dict:
    stale = state.get("stale_hint") or {}
    hints = dict(state.get("hints") or {})

    hint_table = stale.get("hint_table", "")
    candidates = stale.get("candidates") or []

    if candidates:
        question = (
            f"The saved rule for '{hint_table}' references a data source that is no longer "
            f"available. Which replacement should be used? "
            f"Options: {', '.join(candidates)}"
        )
    else:
        question = (
            f"The saved rule for '{hint_table}' references a data source that is no longer "
            f"available and no similar sources were found automatically. "
            f"Please specify which data source to use instead."
        )

    await adispatch_custom_event("clarification_request", {
        "question":   question,
        "source":     "stale_interrupt",
        "options":    candidates,
        "stale_name": hint_table,
    })

    answer = interrupt({
        "type":       "stale_hint",
        "question":   question,
        "options":    candidates,
        "stale_name": hint_table,
        "source":     "stale_interrupt",
    })

    replacement = str(answer).strip()
    table_hints = list(hints.get("table_hints") or [])
    if _is_unsure(replacement) or _wants_tables(replacement) or (
        replacement and candidates and replacement not in candidates
        and not _plausible_table_names(replacement, candidates)
    ):
        if candidates:
            retry_q = _offer_question(candidates)
            await adispatch_custom_event("clarification_request", {
                "question":   retry_q,
                "source":     "stale_interrupt",
                "options":    candidates,
                "stale_name": hint_table,
            })
            answer = interrupt({
                "type":       "stale_hint",
                "question":   retry_q,
                "options":    candidates,
                "stale_name": hint_table,
                "source":     "stale_interrupt",
            })
            replacement = str(answer).strip()
            named = _plausible_table_names(replacement, candidates)
            if named:
                replacement = named[0]
            elif _is_unsure(replacement) or _wants_tables(replacement) or not named:
                replacement = candidates[0]
        else:
            replacement = ""

    # Replace stale name with chosen replacement in-place (preserves order)
    safe = _only_real_tables([replacement], candidates) if candidates else []
    replacement = safe[0] if safe else ""
    if hint_table in table_hints:
        idx = table_hints.index(hint_table)
        if replacement:
            table_hints[idx] = replacement
        else:
            table_hints.pop(idx)
    elif replacement and replacement not in table_hints:
        table_hints.append(replacement)

    hints["table_hints"] = table_hints

    _log.info(
        "[stale_interrupt] stale=%r → replacement=%r table_hints=%s",
        hint_table, replacement, table_hints,
    )
    intent_update = await refresh_intent_after_clarification(
        state,
        "stale_interrupt",
        new_clarification=f"Replace stale table '{hint_table}' with '{replacement}'",
    )
    return {
        "hints": hints,
        "stale_hint": None,
        "structured_intent": intent_update.get("structured_intent", state.get("structured_intent")),
        "session_goal": intent_update.get("session_goal", state.get("session_goal", "")),
    }
