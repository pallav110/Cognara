# DEPRECATED — This node is NOT wired into the current graph.
# Classification is handled by mini_explainer_node instead.
# Retained for historical reference only. Do not import or call.
import logging
from langchain_core.callbacks.manager import adispatch_custom_event
from nlsql.state import NLSQLState
from nlsql.agent_core.router import unified_router_classifier

_log = logging.getLogger("nlsql.nodes.pre_graph_classifier")


async def pre_graph_classifier_node(state: NLSQLState) -> dict:
    query = state.get("query", "")
    chat_history = state.get("chat_history") or []

    conv_lines = []
    for t in chat_history:
        role = t.get("role", "?")
        content = t.get("content", "")
        conv_lines.append(f"{role}: {str(content)[:300]}")

    conv_ctx = "\n".join(conv_lines)
    has_history = bool(chat_history)

    # Log to memory_logs.txt
    try:
        from nlsql.agent_core.memory import log_memory_action
        log_memory_action(
            action_type="USE_BY_PRE_GRAPH_CLASSIFIER",
            session_id=state.get("db_session_id") or 0,
            details={
                "query": query,
                "has_history": has_history,
                "chat_history_length": len(chat_history),
                "conversation_context": conv_ctx,
            }
        )
    except Exception:
        pass

    await adispatch_custom_event("classifier_start", {"query": query[:100]})

    try:
        decision = await unified_router_classifier(
            query=query,
            conversation_context=conv_ctx,
            has_session_history=has_history,
        )
        intent = getattr(decision, "intent", "data_query") or "data_query"
        follow_up = getattr(decision, "follow_up_type", "new") or "new"
        meta_route = getattr(decision, "meta_route", "") or ""
        complexity = getattr(decision, "complexity", "simple") or "simple"
        needs_clarification = getattr(decision, "needs_clarification", False)

        is_data = intent in ("data_query", "informational")
        is_meta = intent == "meta" or ("meta" in meta_route if meta_route else False)

        classification = {
            "intent": intent,
            "is_data_query": is_data,
            "is_meta": is_meta,
            "is_conversational": intent == "conversational",
            "is_learning": intent == "learning",
            # arch #12: distinct company/platform intents (handled in meta_agent)
            "is_company_query": intent in ("company", "company_query"),
            "is_platform_query": intent in ("platform", "platform_query"),
            "follow_up_type": follow_up,
            "meta_route": meta_route,
            "complexity": complexity,
            "needs_clarification": needs_clarification,
        }
    except Exception as e:
        _log.warning("[classifier] failed, defaulting data_query: %s", e)
        follow_up = "new"
        meta_route = ""
        classification = {
            "intent": "data_query",
            "is_data_query": True,
            "is_meta": False,
            "is_conversational": False,
            "is_learning": False,
            "follow_up_type": "new",
            "meta_route": "",
            "complexity": "simple",
            "needs_clarification": False,
        }

    await adispatch_custom_event("classifier_complete", {"intent": classification["intent"]})
    return {
        "intent_classification": classification,
        "follow_up_type": classification["follow_up_type"],
        "meta_route": classification["meta_route"],
    }
