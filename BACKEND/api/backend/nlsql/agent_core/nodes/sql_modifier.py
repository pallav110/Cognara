"""SQL Modifier node — shortcut path for repeat/refine/extend follow-ups.

When the follow-up classifier identifies a turn as "repeat", "refine", or
"extend" and the most recent prior turn was successful with generated SQL:
- repeat: returns the prior SQL verbatim (zero LLM calls)
- refine/extend: modifies the prior SQL minimally via LLM

On failure (validator rejects the modified SQL), the graph falls back to the
full pipeline path with reset retry counters.
"""
import logging

from langchain_core.callbacks.manager import adispatch_custom_event
from langgraph.types import Command

from nlsql.agent_core.state import SQLAgentState
from nlsql.agent_core.reasoning import stream_reasoning
from services.llm_provider import get_llm

_log = logging.getLogger("nlsql.agent_core.nodes.sql_modifier")

SQL_MODIFIER_PROMPT = """You are a SQL modification expert. You will receive a working SQL query from the previous turn and a new user request that is a variation of the prior question.

Your job: modify the SQL minimally to satisfy the NEW request. Preserve table choice, joins, and mandatory filters unless the change specifically requires modifying them.

RULES:
- Output ONLY the raw modified SQL query — no markdown fences, no explanations, no commentary.
- Keep all existing JOINs and mandatory WHERE filters unless the new request explicitly removes them.
- For "extend" (entities/limit/order changed): adjust SELECT columns, ORDER BY, LIMIT, or GROUP BY as needed.
- For "refine" (filters/time_range changed): adjust WHERE conditions, date ranges, or HAVING clauses.
- Maintain proper SQL syntax for the given dialect.
- Always include a LIMIT clause (default 1000 unless specified otherwise).
- If you cannot confidently modify the SQL, output UNABLE_TO_MODIFY: <reason>
"""


def _is_reusable_turn(turn) -> bool:
    """Clarified turns are still valid successful bases for SQL reuse."""
    return bool(
        turn
        and getattr(turn, "outcome", None) in ("success", "clarified")
        and getattr(turn, "generated_sql", "")
    )


async def sql_modifier_node(state: SQLAgentState) -> dict | Command:
    """Modify prior SQL based on new intent — shortcut for refine/extend queries."""
    query = state["query"]
    follow_up_type = state.get("follow_up_type", "new")
    session_digest = state.get("session_digest")
    structured_intent = state.get("structured_intent") or {}

    # Get prior SQL from most recent successful turn
    prior_sql = ""
    prior_intent = {}
    if session_digest:
        search_pool = []
        if getattr(session_digest, "reusable_turns", None):
            search_pool.extend(session_digest.reusable_turns)
        if getattr(session_digest, "recent_turns", None):
            search_pool.extend(session_digest.recent_turns)

        seen_turns = set()
        for turn in search_pool:
            turn_index = getattr(turn, "turn_index", None)
            if turn_index in seen_turns:
                continue
            seen_turns.add(turn_index)
            if _is_reusable_turn(turn):
                prior_sql = turn.generated_sql
                prior_intent = turn.structured_intent
                break

    if not prior_sql:
        _log.warning("[sql_modifier] No prior SQL found — falling back to full path")
        return Command(
            update={
                "generated_sql": "",
                "follow_up_type": "new",
                "retry_count": 0,
                "execution_retry_count": 0,
            },
            goto="clarification_agent",
        )

    await adispatch_custom_event("sql_modifier_start", {
        "follow_up_type": follow_up_type,
    })

    # ── Repeat shortcut: return prior SQL verbatim (no LLM call) ─────────────
    if follow_up_type == "repeat":
        _log.info("[sql_modifier] Repeat detected — returning prior SQL verbatim")
        await stream_reasoning("sql_modifier", "sql_modifier",
            "This is the same question as before — reusing the exact same SQL."
        )
        await adispatch_custom_event("sql_modifier_complete", {
            "follow_up_type": "repeat",
            "sql_length": len(prior_sql),
        })
        return {
            "generated_sql": prior_sql,
            "retry_count": 0,
            "execution_retry_count": 0,
        }

    await stream_reasoning("sql_modifier", "sql_modifier",
        f"This looks like a '{follow_up_type}' on your previous query. "
        "I'll modify the existing SQL rather than replanning from scratch."
    )

    # Build modification prompt
    user_message = f"""PRIOR SQL (working, from previous turn):
{prior_sql}

PRIOR INTENT:
- Metric: {prior_intent.get('metric', 'unknown')}
- Entities: {', '.join(prior_intent.get('key_entities', []))}
- Filters: {', '.join(prior_intent.get('filters', []))}
- Time range: {prior_intent.get('time_range', '')}
- Dimensions: {', '.join(prior_intent.get('dimensions', []))}

NEW USER REQUEST: {query}

NEW INTENT:
- Metric: {structured_intent.get('metric', 'unknown')}
- Entities: {', '.join(structured_intent.get('key_entities', []))}
- Filters: {', '.join(structured_intent.get('filters', []))}
- Time range: {structured_intent.get('time_range', '')}
- Dimensions: {', '.join(structured_intent.get('dimensions', []))}

MODIFICATION TYPE: {follow_up_type}
SQL DIALECT: {state.get('sql_dialect', 'mysql')}

Modify the PRIOR SQL to satisfy the NEW USER REQUEST. Output only the modified SQL."""

    try:
        llm = get_llm()
        response = await llm.ainvoke([
            {"role": "system", "content": SQL_MODIFIER_PROMPT},
            {"role": "user", "content": user_message},
        ])

        modified_sql = (response.content or "").strip()

        # Strip markdown fences if present
        if modified_sql.startswith("```"):
            lines = modified_sql.split("\n")
            lines = [l for l in lines if not l.startswith("```")]
            modified_sql = "\n".join(lines).strip()

        if not modified_sql or modified_sql.startswith("UNABLE_TO_MODIFY"):
            _log.info(f"[sql_modifier] Modification failed: {modified_sql[:200]}")
            await stream_reasoning("sql_modifier", "sql_modifier",
                "The modification didn't work — falling back to the full pipeline."
            )
            return Command(
                update={
                    "generated_sql": "",
                    "follow_up_type": "new",
                    "retry_count": 0,
                    "execution_retry_count": 0,
                },
                goto="clarification_agent",
            )

        _log.info(f"[sql_modifier] Successfully modified SQL ({follow_up_type})")
        await adispatch_custom_event("sql_modifier_complete", {
            "follow_up_type": follow_up_type,
            "sql_length": len(modified_sql),
        })

        return {
            "generated_sql": modified_sql,
            "retry_count": 0,
            "execution_retry_count": 0,
        }

    except Exception as e:
        _log.error(f"[sql_modifier] LLM call failed: {e}")
        await stream_reasoning("sql_modifier", "sql_modifier",
            "Something went wrong modifying the SQL — falling back to the full pipeline."
        )
        return Command(
            update={
                "generated_sql": "",
                "follow_up_type": "new",
                "retry_count": 0,
                "execution_retry_count": 0,
            },
            goto="clarification_agent",
        )
