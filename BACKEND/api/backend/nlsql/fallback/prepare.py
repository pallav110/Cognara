"""Fallback prepare node — thin wrapper over state handoff + question builder."""

from __future__ import annotations

from langchain_core.callbacks.manager import adispatch_custom_event
from langchain_core.runnables import RunnableConfig

from nlsql.fallback.state_handoff import (
    FallbackNotReadyError,
    prepare_fallback_state,
    validate_fallback_readiness,
)
from nlsql.state import NLSQLState


async def fallback_prepare_node(state: NLSQLState, config: RunnableConfig) -> dict:
    try:
        await validate_fallback_readiness(state, config)
    except FallbackNotReadyError as exc:
        return {
            "fallback_attempted": True,
            "fallback_source": "simple_nlsql",
            "final_response": exc.message,
            "fallback_trace": {"aborted": True, "reason": exc.code},
        }

    updates = await prepare_fallback_state(state, config)
    await adispatch_custom_event(
        "fallback_started",
        {
            "trigger": (updates.get("fallback_trace") or {}).get("trigger"),
            "clarification_count": len(state.get("clarification_pairs") or []),
        },
        config=config,
    )
    return updates
