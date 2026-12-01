import asyncio
import logging
from typing_extensions import TypedDict
from langgraph.graph import StateGraph, START, END
from services.feedback_rules import get_relevant_rules

_log = logging.getLogger("nlsql.supervisor.phase2_agents.feedback_agent")


class FeedbackAgentState(TypedDict, total=False):
    query: str
    company_code: str
    connection_id: str
    feedback_agent_result: list


async def feedback_agent_node(state: FeedbackAgentState) -> dict:
    query = state.get("query", "")
    company_code = state.get("company_code", "")
    connection_id = state.get("connection_id", "")

    if not company_code or not connection_id:
        return {"feedback_agent_result": []}

    try:
        conn_id_int = int(connection_id) if str(connection_id).isdigit() else connection_id
        rules = await get_relevant_rules(
            query=query,
            company_id=company_code,
            connection_id=conn_id_int,
            top_k=5,
            db=None,  # no db session needed — queries Qdrant directly
        )
    except Exception as e:
        _log.warning("[feedback_agent] rule fetch failed: %s", e)
        rules = []

    result = [{"rule_text": r, "is_valid": True} for r in rules if r and len(r.strip()) > 10]
    _log.info("[feedback_agent] retrieved %d feedback rules", len(result))
    return {"feedback_agent_result": result}


def build_feedback_agent():
    builder = StateGraph(FeedbackAgentState)
    builder.add_node("feedback_agent", feedback_agent_node)
    builder.add_edge(START, "feedback_agent")
    builder.add_edge("feedback_agent", END)
    return builder.compile()
