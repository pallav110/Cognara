"""dual_interrupt — when two tables are neck-and-neck, run BOTH SQL paths and let the user pick.

Flow (two graph entries + resume):
  1) No dual_path_results yet → run both arms → return results (loop back here)
  2) Have results → interrupt with dual result cards
  3) Resume with pick → promote winner into state, write hints, optional feedback upsert

bypass_interrupts: auto-pick option_a without hanging.
"""
from __future__ import annotations

import logging

from langchain_core.callbacks.manager import adispatch_custom_event
from langgraph.types import interrupt

from nlsql.intent_refresh import refresh_intent_after_clarification
from nlsql.state import NLSQLState
from nlsql.supervisor.dual_path_runner import run_both_arms

_log = logging.getLogger("nlsql.supervisor.dual_interrupt")


def _preview_rows(rows: list, limit: int = 5) -> list:
    if not isinstance(rows, list):
        return []
    return rows[:limit]


def _resolve_choice(answer: str, results: dict) -> str | None:
    """Map user answer → 'option_a' | 'option_b'."""
    option_a = results.get("option_a") or ""
    option_b = results.get("option_b") or ""
    raw = str(answer or "").strip()
    lower = raw.lower()
    if lower in ("option_a", "a", "1", "first"):
        return "option_a"
    if lower in ("option_b", "b", "2", "second"):
        return "option_b"
    if option_a and (lower == option_a.lower() or option_a.lower() in lower):
        return "option_a"
    if option_b and (lower == option_b.lower() or option_b.lower() in lower):
        return "option_b"
    return None


async def dual_interrupt_node(state: NLSQLState) -> dict:
    dual = state.get("grounding_dual_candidates") or {}
    results = state.get("dual_path_results")

    # ── Phase 1: compute both SQL answers ────────────────────────────────────
    if not results:
        if state.get("bypass_interrupts"):
            # Background jobs: skip 2× cost — hint option_a and re-ground once.
            option_a = dual.get("option_a") or ""
            option_b = dual.get("option_b") or ""
            shared = list(dual.get("shared_tables") or [])
            hints = dict(state.get("hints") or {})
            table_hints = list(hints.get("table_hints") or [])
            exclude = list(hints.get("exclude_tables") or [])
            for t in shared + ([option_a] if option_a else []):
                if t and t not in table_hints:
                    table_hints.append(t)
            if option_b and option_b not in exclude:
                exclude.append(option_b)
            hints["table_hints"] = [t for t in table_hints if t != option_b]
            hints["exclude_tables"] = exclude
            _log.info("[dual_interrupt] bypass_interrupts → auto-hint option_a=%r", option_a)
            return {
                "hints": hints,
                "grounding_dual_candidates": None,
                "dual_path_results": None,
                "dual_path_resolved": False,
            }

        _log.info(
            "[dual_interrupt] running dual SQL arms a=%r b=%r",
            dual.get("option_a"), dual.get("option_b"),
        )
        results = await run_both_arms(dict(state), dual)
        return {
            "dual_path_results": results,
            "grounding_dual_candidates": dual,  # keep routing here for interrupt pass
        }

    # ── Phase 2: present both answers / resume pick ──────────────────────────
    option_a = results.get("option_a") or dual.get("option_a") or ""
    option_b = results.get("option_b") or dual.get("option_b") or ""
    paths = results.get("paths") or {}
    scores = results.get("scores") or dual.get("scores") or {}
    shared = results.get("shared_tables") or dual.get("shared_tables") or []

    path_a = paths.get("option_a") or {}
    path_b = paths.get("option_b") or {}

    options = [o for o in [option_a, option_b] if o]
    question = (
        "Two data sources produced different answers. Which result should I use?\n"
        f"A) {option_a}"
        + (f" ({scores[option_a]:.0%})" if option_a in scores else "")
        + (" — error: " + path_a["error"] if path_a.get("error") else f" — {path_a.get('rows_count', 0)} rows")
        + f"\nB) {option_b}"
        + (f" ({scores[option_b]:.0%})" if option_b in scores else "")
        + (" — error: " + path_b["error"] if path_b.get("error") else f" — {path_b.get('rows_count', 0)} rows")
    )

    card_payload = {
        "type": "grounding_dual_results",
        "question": question,
        "options": options,
        "scores": scores,
        "shared_tables": shared,
        "source": "dual_interrupt",
        "paths": {
            "option_a": {
                "table": option_a,
                "grounded_tables": path_a.get("grounded_tables") or [],
                "sql": path_a.get("sql") or "",
                "query_result_preview": _preview_rows(path_a.get("query_result") or []),
                "rows_count": path_a.get("rows_count") or 0,
                "error": path_a.get("error"),
            },
            "option_b": {
                "table": option_b,
                "grounded_tables": path_b.get("grounded_tables") or [],
                "sql": path_b.get("sql") or "",
                "query_result_preview": _preview_rows(path_b.get("query_result") or []),
                "rows_count": path_b.get("rows_count") or 0,
                "error": path_b.get("error"),
            },
        },
    }

    await adispatch_custom_event("clarification_request", {
        "question": question,
        "source": "dual_interrupt",
        "options": options,
        "scores": scores,
        "shared_tables": shared,
        "interrupt_type": "grounding_dual_results",
        "paths": card_payload["paths"],
    })

    answer = interrupt(card_payload)
    chosen_key = _resolve_choice(str(answer), results)
    if chosen_key is None:
        _log.info("[dual_interrupt] unrecognized choice=%r; asking again", str(answer)[:80])
        return {
            "grounding_dual_candidates": dual,
            "dual_path_results": results,
            "dual_path_resolved": False,
        }
    winner = paths.get(chosen_key) or path_a
    chosen_table = option_a if chosen_key == "option_a" else option_b
    discarded = option_b if chosen_key == "option_a" else option_a

    hints = dict(state.get("hints") or {})
    table_hints = list(hints.get("table_hints") or [])
    exclude = list(hints.get("exclude_tables") or [])
    for t in list(shared) + ([chosen_table] if chosen_table else []):
        if t and t not in table_hints:
            table_hints.append(t)
    if discarded and discarded not in exclude:
        exclude.append(discarded)
    table_hints = [t for t in table_hints if t != discarded]
    hints["table_hints"] = table_hints
    hints["exclude_tables"] = exclude

    feedback_proposal = {
        "status": "proposed",
        "source": "dual_interrupt",
        "query": (state.get("query") or "").strip(),
        "chosen_table": chosen_table,
        "discarded_table": discarded,
        "sql": (winner.get("sql") or "").strip(),
    }

    intent_update = await refresh_intent_after_clarification(
        state,
        "dual_interrupt",
        new_clarification=(
            f"User preferred dual-path answer from '{chosen_table}'"
            + (f" over '{discarded}'" if discarded else "")
        ),
    )

    _log.info(
        "[dual_interrupt] chose=%s table=%r rows=%s err=%r",
        chosen_key, chosen_table, winner.get("rows_count"), winner.get("error"),
    )

    return {
        "hints": hints,
        "grounding_dual_candidates": None,
        "dual_path_results": None,
        "dual_path_resolved": True,
        "generated_sql": winner.get("sql") or "",
        "query_result": winner.get("query_result") or [],
        "rows_count": int(winner.get("rows_count") or 0),
        "execution_error": winner.get("error"),
        "grounded_tables": winner.get("grounded_tables") or ([chosen_table] if chosen_table else []),
        "column_context": winner.get("column_context") or {},
        "join_conditions": winner.get("join_conditions") or [],
        "assembled_context": winner.get("assembled_context") or state.get("assembled_context") or "",
        "validation_passed": not bool(winner.get("error")),
        "plan_approved": True,
        "dual_feedback_proposal": feedback_proposal,
        "structured_intent": intent_update.get("structured_intent", state.get("structured_intent")),
        "session_goal": intent_update.get("session_goal", state.get("session_goal", "")),
        "final_response": (
            f"Using results from **{chosen_table}** "
            f"({winner.get('rows_count') or 0} rows)."
            if not winner.get("error")
            else f"Selected **{chosen_table}** but execution reported: {winner.get('error')}"
        ),
        "response_type": "answer",
    }
