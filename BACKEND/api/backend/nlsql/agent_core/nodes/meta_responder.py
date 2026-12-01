"""Meta-responder node — grounded conversational answers about prior turns."""
import logging

from langchain_core.callbacks.manager import adispatch_custom_event

from nlsql.agent_core.conversational import generate_conversational_answer
from nlsql.agent_core.state import SQLAgentState

_log = logging.getLogger("nlsql.agent_core.nodes.meta_responder")


async def meta_responder_node(state: SQLAgentState) -> dict:
    query = state["query"]
    intent_classification = state.get("intent_classification") or {}

    await adispatch_custom_event("meta_responder_start", {})

    try:
        response_text = await generate_conversational_answer(
            user_question=query,
            session_digest=state.get("session_digest"),
            recent_chat_history=state.get("chat_history", []),
            meta_route=state.get("meta_route") or "meta_explain",
            response_style=state.get("response_style") or "normal",
            user_tone=state.get("user_tone") or "professional",
            meta_target_turn=intent_classification.get("meta_target_turn"),
        )
    except Exception as exc:
        _log.error("[meta_responder] conversational answer failed: %s", exc)
        response_text = (
            "I'm sorry, I wasn't able to retrieve the details of that turn. "
            "Please try asking again."
        )

    return {
        "final_response": response_text,
        "sql_executed": True,
        "generated_sql": "",
        "query_result": None,
        "response_mode": "meta",
    }
