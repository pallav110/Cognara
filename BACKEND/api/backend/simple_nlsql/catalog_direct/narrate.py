"""Short narrative after catalog-direct execute (issue 4)."""

from __future__ import annotations

import logging
from typing import Any

from services.llm_provider import get_llm_lite

_log = logging.getLogger("simple_nlsql.catalog_direct.narrate")

_NARRATE_SYSTEM = """You are Ally, a BI assistant. The user asked an analytical question and you already ran a query.
Write 2-4 sentences that answer the question in plain language using ONLY facts supported by the sample rows.
Lead with the main insight. Do not mention SQL, pipelines, or internal steps.
If the sample is too small to fully answer, say what the data shows so far and what pattern stands out."""


async def narrate_analytical_answer(
    *,
    question: str,
    rows: list[dict[str, Any]],
    columns: list[str],
    plan_explanation: str = "",
) -> str:
    if not rows:
        return plan_explanation.strip()
    sample_lines = [str(row) for row in rows[:8]]
    if len(rows) > 8:
        sample_lines.append(f"... ({len(rows)} rows total)")
    user = f"""Question: {question}

Planner note: {plan_explanation or "(none)"}

Columns: {", ".join(columns[:20])}
Sample rows:
{chr(10).join(sample_lines)}"""
    try:
        llm = get_llm_lite()
        response = await llm.ainvoke(
            [{"role": "system", "content": _NARRATE_SYSTEM}, {"role": "user", "content": user}]
        )
        text = str(getattr(response, "content", None) or response).strip()
        return text or plan_explanation.strip()
    except Exception as exc:
        _log.warning("catalog narrate failed: %s", exc)
        return plan_explanation.strip()
