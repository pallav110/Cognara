"""NL → MongoDB aggregation plan via workspace LLM."""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from pydantic import BaseModel, Field

from services.llm_provider import get_openai_llm
from simple_nlsql.mongo.guardrails import normalize_mongo_timezone
from simple_nlsql.mongo.tracing import traceable

_log = logging.getLogger("simple_nlsql.mongo.planner")


class MongoQueryPlan(BaseModel):
    collection: str = Field(..., description="Target collection name")
    pipeline: list[dict[str, Any]] = Field(
        default_factory=list,
        description="MongoDB aggregation pipeline stages",
    )
    explanation: str = Field(default="", description="Short explanation for the user")


_SYSTEM = """You are a MongoDB analytics assistant. Given a natural language question and a catalog of collections/fields, produce a read-only aggregation pipeline.

Rules:
- Output JSON only matching the schema: collection, pipeline (array of stages), explanation.
- Use only these stage operators: $match, $project, $group, $sort, $limit, $count, $unwind, $addFields, $set, $lookup.
- For cross-collection questions, use $lookup with from set to a catalog collection name, plus localField, foreignField, and as.
- $lookup may include a short sub-pipeline (match/project/limit only) when filtering joined docs.
- Always include $limit (max 1000) on the main pipeline unless $count is the final stage.
- Use field paths exactly as listed in the catalog (dotted paths for nested fields).
- Do not use $out, $merge, or any write stages.
- Relative time windows (today, yesterday, last N days, this month): use $$NOW as startDate in $dateSubtract / $dateTrunc (JSON string "$$NOW", not a hard-coded ISO timestamp).
- When the catalog marks a field as string/text but the question needs dates, add an early $set or $addFields that coerces that path with $convert (to: "date", onError: "$field", onNull: null) or $dateFromString before $match or $group on year/month/day.
- For calendar-day grouping, prefer $dateTrunc on the coerced date; use the exact IANA timezone from the prompt (e.g. Asia/Kolkata, not Asia/Calcutta).
- Use ONLY field paths that appear in the Catalog. Never invent columns (e.g. do not use senderId unless it is listed).
- For who / person / most active / most chatted questions: $group by a user identifier from the catalog (often dotted paths like sender.user_id); carry sender.name in $group when listed; $match is_deleted ne true when is_deleted exists; $sort by count desc; $limit 1; $project with human-readable name and count columns (not only Mongo _id).
"""


def _extract_json(text: str) -> dict[str, Any]:
    cleaned = str(text or "").strip()
    fence = re.search(r"```(?:json)?\s*(\{.*\})\s*```", cleaned, re.DOTALL | re.IGNORECASE)
    if fence:
        cleaned = fence.group(1)
    return json.loads(cleaned)


@traceable(name="mongo_planner", run_type="chain")
async def plan_mongo_query(
    *,
    question: str,
    catalog_text: str,
    chat_history: list[dict[str, Any]] | None = None,
    kb_context_text: str = "",
    user_tz: str | None = None,
    user_localtime: str | None = None,
    repair_context: str = "",
) -> MongoQueryPlan:
    history_snippet = ""
    if chat_history:
        recent = chat_history[-4:]
        history_snippet = "\n".join(
            f"{item.get('role', 'user')}: {item.get('content', '')}" for item in recent
        )

    kb_block = ""
    if str(kb_context_text or "").strip():
        kb_block = f"\nOptional business knowledge (prefer catalog field paths; use for synonyms/metrics):\n{kb_context_text.strip()}\n"

    tz_block = ""
    mongo_tz = normalize_mongo_timezone(user_tz)
    if mongo_tz:
        tz_block += f"User timezone for $dateTrunc (use exactly this IANA id): {mongo_tz}\n"
    lt = str(user_localtime or "").strip()
    if lt:
        tz_block += f"User local time: {lt}\n"

    repair_block = ""
    if str(repair_context or "").strip():
        repair_block = (
            f"\nPrevious attempt returned 0 rows. Fix the pipeline:\n{repair_context.strip()}\n"
        )

    user_prompt = f"""Catalog:
{catalog_text}
{kb_block}
{tz_block}
Recent chat:
{history_snippet or '(none)'}
{repair_block}
Question: {question}
"""

    # JSON-only planning: MongoQueryPlan.pipeline is list[dict] and breaks OpenAI strict schema.
    llm = get_openai_llm()
    messages = [
        {"role": "system", "content": _SYSTEM},
        {"role": "user", "content": user_prompt},
        {
            "role": "user",
            "content": (
                'Respond with ONLY a JSON object: {"collection": "...", '
                '"pipeline": [...], "explanation": "..."}. No markdown fences.'
            ),
        },
    ]
    raw = await llm.ainvoke(messages)
    content = getattr(raw, "content", raw)
    if isinstance(content, list):
        content = "".join(
            part.get("text", "") if isinstance(part, dict) else str(part)
            for part in content
        )
    try:
        payload = _extract_json(str(content))
        return MongoQueryPlan.model_validate(payload)
    except Exception as exc:
        _log.warning("mongo JSON plan parse failed: %s", exc)
        raise
