"""NL → SQL plan via workspace LLM (MetaKB catalog in prompt)."""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from pydantic import BaseModel, Field

from services.llm_provider import get_openai_llm
from simple_nlsql.sql.tracing import traceable

_log = logging.getLogger("simple_nlsql.sql.planner")


class SqlQueryPlan(BaseModel):
    sql: str = Field(..., description="Single read-only SELECT statement")
    explanation: str = Field(default="", description="Short explanation for the user")


def _system_prompt(dialect: str) -> str:
    return f"""You are a {dialect} analytics assistant. Given a natural language question and a schema catalog, produce one read-only SQL query.

Rules:
- Output JSON only: {{ "sql": "...", "explanation": "..." }}.
- Only SELECT (or WITH ... SELECT). No INSERT, UPDATE, DELETE, DDL, or multiple statements.
- Use only table and column names that appear in the catalog (schema-qualified when shown).
- Prefer explicit JOINs using foreign-key relationships shown in the catalog.
- Do not invent columns or tables. If a filter label is not a column value, join to the related table that stores labels, using catalog FK hints.
- Use aggregates (COUNT, SUM, etc.) only on catalog columns; you may ORDER BY aliases defined in the same SELECT list.
- Always include LIMIT (max 1000) unless the user asks for a single scalar aggregate.
- Use {dialect}-compatible syntax.
- The sql field must always contain a complete executable query. Do not return only an explanation or refusal.
"""


def _sql_plan_is_executable(sql: str) -> bool:
    text = str(sql or "").strip()
    if not text:
        return False
    return bool(re.search(r"^\s*(with|select)\b", text, re.IGNORECASE))


def _extract_json(text: str) -> dict[str, Any]:
    cleaned = str(text or "").strip()
    fence = re.search(r"```(?:json)?\s*(\{.*\})\s*```", cleaned, re.DOTALL | re.IGNORECASE)
    if fence:
        cleaned = fence.group(1)
    return json.loads(cleaned)


@traceable(name="sql_catalog_planner", run_type="chain")
async def plan_sql_query(
    *,
    question: str,
    catalog_text: str,
    dialect: str,
    chat_history: list[dict[str, Any]] | None = None,
    kb_context_text: str = "",
    repair_context: str = "",
) -> SqlQueryPlan:
    history_snippet = ""
    if chat_history:
        recent = chat_history[-4:]
        history_snippet = "\n".join(
            f"{item.get('role', 'user')}: {item.get('content', '')}" for item in recent
        )

    kb_block = ""
    if str(kb_context_text or "").strip():
        kb_block = (
            "\nOptional business knowledge (prefer catalog columns; use for metrics/synonyms):\n"
            f"{kb_context_text.strip()}\n"
        )

    repair_block = ""
    if str(repair_context or "").strip():
        repair_block = (
            "\nThe previous SQL failed. Fix it using ONLY catalog columns:\n"
            f"{repair_context.strip()}\n"
        )

    user_prompt = f"""Schema catalog:
{catalog_text}
{kb_block}
Recent chat:
{history_snippet or '(none)'}
{repair_block}
Question: {question}
"""

    llm = get_openai_llm()
    messages = [
        {"role": "system", "content": _system_prompt(dialect)},
        {"role": "user", "content": user_prompt},
    ]
    structured = llm.with_structured_output(SqlQueryPlan)
    try:
        result: SqlQueryPlan = await structured.ainvoke(messages)
        if not _sql_plan_is_executable(result.sql):
            raise ValueError("planner returned no executable SELECT")
        return result
    except Exception as exc:
        _log.warning("structured sql plan failed, falling back to JSON parse: %s", exc)
        raw = await llm.ainvoke(
            [
                *messages,
                {
                    "role": "user",
                    "content": 'Respond with a single JSON object: {"sql": "...", "explanation": "..."}.',
                },
            ]
        )
        content = getattr(raw, "content", raw)
        if isinstance(content, list):
            content = "".join(
                part.get("text", "") if isinstance(part, dict) else str(part)
                for part in content
            )
        payload = _extract_json(str(content))
        plan = SqlQueryPlan.model_validate(payload)
        if not _sql_plan_is_executable(plan.sql):
            raise ValueError("planner fallback returned no executable SELECT")
        return plan
