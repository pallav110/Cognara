"""Generate a concise learnable rule from a completed NL→SQL interaction."""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

_RULE_PROMPT = """\
You are a learning assistant for an NL-to-SQL system.
Given the full conversation history and the latest Q&A interaction, extract ONE concise rule (2-3 lines max) that captures the key learning.

The rule must:
- Be actionable for future SQL generation (e.g. table preference, filter logic, join pattern, business definition)
- Be specific enough to apply to similar future queries
- NOT repeat generic SQL syntax advice

Format: plain text, no bullet points, no headers. Just the rule itself.

Conversation history:
{history}

Latest interaction:
User question: {question}
Generated SQL: {sql_query}
Response summary: {response_summary}

Write the rule now:"""


async def generate_context_rule(
    chat_history: List[Dict[str, Any]],
    question: str,
    sql_query: str,
    response_summary: str,
) -> Optional[str]:
    """Call the lite LLM to produce a 2-3 line rule from this interaction.

    Returns the rule string, or None on failure.
    """
    try:
        from services.llm_provider import get_llm_lite

        history_lines = []
        for msg in chat_history[-10:]:
            role = msg.get("role", msg.get("message_type", ""))
            content = msg.get("content", "")
            if role and content:
                history_lines.append(f"{role.capitalize()}: {content[:300]}")
        history_text = "\n".join(history_lines) if history_lines else "No prior history."

        prompt = _RULE_PROMPT.format(
            history=history_text,
            question=question,
            sql_query=sql_query[:800],
            response_summary=(response_summary or "")[:400],
        )

        llm = get_llm_lite()
        result = await llm.ainvoke([{"role": "user", "content": prompt}])
        rule_text = (result.content or "").strip()
        if not rule_text or len(rule_text) < 10:
            return None
        # Cap to 3 lines
        lines = [l.strip() for l in rule_text.splitlines() if l.strip()][:3]
        return " ".join(lines)
    except Exception as e:
        logger.error("Context rule generation failed: %s", e)
        return None
