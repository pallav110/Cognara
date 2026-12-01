"""Branch on ExplorerResult.outcome and map evidence for SQL generation."""

from __future__ import annotations

import logging

from langchain_core.callbacks.manager import adispatch_custom_event
from langgraph.types import interrupt

from simple_nlsql.schema_explorer.adapters.standalone import map_explorer_result_to_state
from simple_nlsql.schema_explorer.candidate_grains import filter_grains_excluding_tried
from simple_nlsql.schema_explorer.contracts import ExplorerResult
from simple_nlsql.schema_explorer.grounded_evidence import primary_candidate_grains
from simple_nlsql.state import SimpleNLSQLState

logger = logging.getLogger(__name__)

_BLOCKED_OUTCOMES = {"schema_insufficient", "budget_exhausted", "error"}


def _explorer_question(state: SimpleNLSQLState) -> str:
    enriched = str(state.get("explorer_question") or "").strip()
    if enriched:
        return enriched
    return str(state.get("query") or "")


def _append_clarification(text: str, answer_text: str) -> str:
    base = str(text or "").strip()
    answer = str(answer_text or "").strip()
    if not answer:
        return base
    clarification = f"\n\nClarification: {answer}"
    return f"{base}{clarification}" if base else answer


def _blocked_message(result: ExplorerResult) -> str:
    if result.outcome == "budget_exhausted":
        return (
            "I couldn't finish exploring the schema within the allowed budget. "
            "Try a narrower question or fewer entities."
        )
    if result.outcome == "error":
        detail = (result.error_message or "").strip()
        if detail:
            return f"I ran into a problem while exploring the schema: {detail}"
        return "I ran into a problem while exploring the schema. Please try again."
    return (
        "I couldn't find enough schema evidence to answer that question safely. "
        "Try naming a specific table or metric, or narrow the question."
    )


async def bridge_sql_node(state: SimpleNLSQLState) -> dict:
    payload = state.get("schema_explorer_result") or {}
    result = ExplorerResult.model_validate(payload)
    outcome = result.outcome
    effective_tables = list(state.get("effective_tables") or [])

    if outcome == "ready_for_sql":
        if not result.observed_catalog:
            message = _blocked_message(
                result.model_copy(update={"outcome": "schema_insufficient"})
            )
            await adispatch_custom_event(
                "schema_explorer_blocked",
                {"outcome": "schema_insufficient", "reason": "empty observed_catalog"},
            )
            return {
                "explorer_outcome": "schema_insufficient",
                "schema_explorer_blocked": True,
                "schema_explorer_blocked_message": message,
                "final_response": message,
                "response_mode": "data",
            }

        mapped = map_explorer_result_to_state(
            result,
            effective_tables=effective_tables,
            join_execution_policy=str(state.get("join_execution_policy") or "strict"),
        )
        grains = primary_candidate_grains(
            result,
            question=_explorer_question(state),
            structured_intent=state.get("structured_intent"),
        )
        is_reexplore = bool(state.get("grain_reexplore"))
        tried_grains = list(state.get("tried_grains") or [])
        if is_reexplore or tried_grains:
            grains = filter_grains_excluding_tried(grains, tried_grains)
            mapped["candidate_grains"] = [grain.model_dump() for grain in grains]
            mapped["active_grain_index"] = 0 if grains else int(state.get("active_grain_index") or 0)
            mapped["tried_grains"] = tried_grains
            mapped["best_result_snapshot"] = dict(state.get("best_result_snapshot") or {})
            mapped["grain_reexplore"] = False
        else:
            mapped["candidate_grains"] = [grain.model_dump() for grain in grains]
            mapped["active_grain_index"] = 0
            mapped["tried_grains"] = []
            mapped["best_result_snapshot"] = {}
        if result.grounded_evidence is not None:
            mapped["grounded_evidence"] = result.grounded_evidence.model_dump()
        mapped["schema_explorer_blocked"] = False
        return mapped

    if outcome == "clarify":
        question = (
            result.clarification.question
            if result.clarification and result.clarification.question
            else "Could you clarify your question?"
        )
        await adispatch_custom_event(
            "schema_explorer_blocked",
            {"outcome": "clarify", "question": question},
        )
        answer = interrupt(
            {
                "type": "clarification",
                "question": question,
                "source": "schema_explorer",
            }
        )
        answer_text = str(answer or "").strip()
        clarified_query = _append_clarification(str(state.get("query") or ""), answer_text)
        updates: dict = {
            "query": clarified_query,
            "explorer_outcome": "",
            "schema_explorer_result": {},
            "schema_explorer_blocked": False,
            "explorer_rerun": True,
        }
        if str(state.get("explorer_question") or "").strip():
            updates["explorer_question"] = _append_clarification(
                state.get("explorer_question") or "",
                answer_text,
            )
        return updates

    if outcome in _BLOCKED_OUTCOMES:
        message = _blocked_message(result)
        await adispatch_custom_event(
            "schema_explorer_blocked",
            {"outcome": outcome, "message": message},
        )
        logger.info("[bridge_sql] blocked outcome=%s", outcome)
        return {
            "explorer_outcome": outcome,
            "schema_explorer_blocked": True,
            "schema_explorer_blocked_message": message,
            "final_response": message,
            "response_mode": "data",
        }

    message = _blocked_message(result)
    await adispatch_custom_event(
        "schema_explorer_blocked",
        {"outcome": outcome, "message": message},
    )
    return {
        "explorer_outcome": outcome,
        "schema_explorer_blocked": True,
        "schema_explorer_blocked_message": message,
        "final_response": message,
        "response_mode": "data",
    }
