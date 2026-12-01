"""Conversational Responder node — handles out-of-scope/general knowledge questions.

Runs only when learning_classifier_node sets is_conversational=True.
Generates a friendly response explaining that the question is outside the scope
of the connected database and redirects the user to business data queries.
"""
from __future__ import annotations

import logging

from nlsql.agent_core.state import SQLAgentState
from services.llm_provider import get_llm_lite

_log = logging.getLogger("nlsql.agent_core.nodes.conversational_responder")

_RESPONDER_SYSTEM_PROMPT = """\
You are Ally, a helpful assistant from ProactiveAI. The user asked something outside their connected database.

Answer their EXACT question directly — like ChatGPT would — in 2–4 short sentences.
For weather, sports, trivia, or definitions: be concrete and specific to what they asked.
Do NOT give vague seasonal climate essays when they ask for today's weather.
You may add one short line that this is general knowledge, not live sensor/database data.
Do NOT refuse with only "I don't have live weather."
Do NOT upsell BI on every reply — only if it fits naturally at the end.

Tone: warm, specific, natural. No jargon. No long lists.
"""


async def conversational_responder_node(state: SQLAgentState) -> dict:
    """Generate a conversational response for out-of-scope questions."""
    query = state.get("query", "")

    answer = await _generate_conversational_response(query=query)

    _log.info("[conversational_responder] Response generated for out-of-scope query: %r", query[:100])

    return {
        "final_response": answer,
        "query_result": None,
        "eval_errors": [],
    }


async def _generate_conversational_response(*, query: str) -> str:
    """Call get_llm_lite() to produce a friendly redirect response."""
    user_content = f"User question: {query}"
    try:
        llm = get_llm_lite()
        messages = [
            {"role": "system", "content": _RESPONDER_SYSTEM_PROMPT},
            {"role": "user", "content": user_content},
        ]
        response = await llm.ainvoke(messages)
        answer = (getattr(response, "content", None) or str(response)).strip()
        if answer:
            return answer
    except Exception as exc:
        _log.warning("[conversational_responder] LLM call failed (%s) — using fallback", exc)

    return "I can only answer questions about your connected database. How can I help you explore your business data?"
