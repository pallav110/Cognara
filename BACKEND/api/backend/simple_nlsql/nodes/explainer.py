"""Simple NL-SQL explainer wrapper — preserve blocked explorer copy (RC3)."""

from __future__ import annotations

from langchain_core.callbacks.manager import adispatch_custom_event

from simple_nlsql.state import SimpleNLSQLState

_DEFAULT_BLOCKED_MESSAGE = (
    "I couldn't find enough schema evidence to answer that question safely."
)


async def explainer_node_wrapper(state: SimpleNLSQLState) -> dict:
    if state.get("schema_explorer_blocked"):
        msg = (
            state.get("schema_explorer_blocked_message")
            or state.get("final_response")
            or _DEFAULT_BLOCKED_MESSAGE
        )
        await adispatch_custom_event("token", {"content": msg})
        return {"final_response": msg, "response_mode": "data"}

    has_result_rows = int(state.get("rows_count") or 0) > 0 and bool(
        state.get("query_result")
    )
    recovered_best_result = (
        state.get("reflection_decision") == "proceed" and has_result_rows
    )

    if not state.get("validation_passed", True) and not recovered_best_result:
        errors = [
            str(err).strip()
            for err in (state.get("validation_errors") or [])
            if str(err).strip()
        ]
        if errors:
            msg = (
                "I couldn't build a valid SQL query for that question after trying "
                "the available measure paths. "
                + errors[0]
            )
            await adispatch_custom_event("token", {"content": msg})
            return {"final_response": msg, "response_mode": "data"}

    from nlsql.post_graph.explainer import explainer_node

    return await explainer_node(state)
