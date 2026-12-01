"""Learning Responder node — generates a natural acknowledgment for teaching messages.

Runs only when learning_classifier_node sets is_learning=True. Uses get_llm_lite()
to produce a varied, conversational confirmation that echoes back what was learned.
"""
from __future__ import annotations

import logging

from nlsql.agent_core.state import SQLAgentState
from services.llm_provider import get_llm_lite

_log = logging.getLogger("nlsql.agent_core.nodes.learning_responder")

_RESPONDER_SYSTEM_PROMPT = """\
The user just taught you a rule about how to interpret their future database queries.
Your job: confirm what you understood in a single, friendly, conversational sentence.

Rules:
- Be specific — echo back the exact mapping, definition, or rule the user gave you.
- Vary your phrasing every time — don't start with the same word or use the same sentence structure.
- Keep it to one sentence, natural and concise.
- Do NOT say "Got it" every time. Mix openers: "Understood", "Sure", "Noted", "Makes sense", "Absolutely", "Of course", etc.
- Do NOT ask any follow-up questions.
- Do NOT explain what you will do in detail — just confirm you understood the rule.\
"""


async def learning_responder_node(state: SQLAgentState) -> dict:
    """Generate a varied LLM acknowledgment and write it as the final response."""
    query = state.get("query", "")
    extracted_rule = state.get("extracted_rule", "") or query
    learning_type = state.get("learning_type", "none")

    ack = await _generate_acknowledgment(
        original_message=query,
        extracted_rule=extracted_rule,
        learning_type=learning_type,
    )

    _log.info("[learning_responder] Acknowledgment generated for learning_type=%s", learning_type)

    return {
        "final_response": ack,
        "query_result": None,
        "learning_type": learning_type,
    }


async def _generate_acknowledgment(
    *,
    original_message: str,
    extracted_rule: str,
    learning_type: str,
) -> str:
    """Call get_llm_lite() to produce a natural, varied acknowledgment sentence."""
    user_content = (
        f"Original message: {original_message}\n"
        f"Rule understood: {extracted_rule}\n"
        f"Rule type: {learning_type}"
    )
    try:
        llm = get_llm_lite()
        messages = [
            {"role": "system", "content": _RESPONDER_SYSTEM_PROMPT},
            {"role": "user", "content": user_content},
        ]
        response = await llm.ainvoke(messages)
        ack = (getattr(response, "content", None) or str(response)).strip()
        if ack:
            return ack
    except Exception as exc:
        _log.warning("[learning_responder] LLM call failed (%s) — using fallback", exc)

    return f"Understood — I'll keep that in mind for your future queries."
