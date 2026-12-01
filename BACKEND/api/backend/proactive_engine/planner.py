"""Split a multi-part question into per-source sub-questions (one lite-LLM call).

Runs only when the router selected 2+ sources AND flagged decomposition, so
single-source turns never pay for it. Any failure falls back to sending the
full question to every selected source.
"""
from __future__ import annotations

from dataclasses import dataclass

from pydantic import BaseModel, Field

from proactive_engine.config import get_engine_settings
from proactive_engine.router import _describe
from proactive_engine.sources import KnowledgeSource
from proactive_engine.tracing import log_stage, timed_stage


@dataclass
class SubTask:
    source: KnowledgeSource
    question: str


class _PlannedStep(BaseModel):
    source_key: str
    sub_question: str = Field(description="Self-contained question for that source only")


class _Plan(BaseModel):
    steps: list[_PlannedStep]


def _fan_out(question: str, sources: list[KnowledgeSource]) -> list[SubTask]:
    return [SubTask(source=s, question=question) for s in sources]


async def plan_subtasks(
    question: str,
    sources: list[KnowledgeSource],
    *,
    decompose: bool,
    history_hint: str = "",
) -> list[SubTask]:
    if not decompose or len(sources) < 2:
        return _fan_out(question, sources)
    settings = get_engine_settings()
    by_key = {s.key: s for s in sources}
    catalog = "\n".join(f"- {s.key}: {_describe(s)[:600]}" for s in sources)
    prompt = (
        "Break the user's question into the smallest set of self-contained sub-questions, each "
        "answerable from exactly one listed source. Keep the user's wording, filters, dates and "
        "units. Do not invent parts the user did not ask for. Use each source at most once unless "
        f"the question truly needs two separate lookups from it. Max {settings.max_subquestions} steps.\n\n"
        f"SOURCES:\n{catalog}\n\n"
        + (f"RECENT CONTEXT:\n{history_hint}\n\n" if history_hint else "")
        + f"QUESTION: {question}"
    )
    try:
        from proactive_engine.llm_pool import get_engine_lite_llm

        with timed_stage("plan_decompose", sources=len(sources)) as extra:
            plan: _Plan = await get_engine_lite_llm().with_structured_output(_Plan).ainvoke(prompt)
            tasks = [
                SubTask(source=by_key[step.source_key], question=step.sub_question.strip())
                for step in plan.steps[: settings.max_subquestions]
                if step.source_key in by_key and step.sub_question.strip()
            ]
            extra["steps"] = [f"{t.source.key}: {t.question[:80]}" for t in tasks]
    except Exception as exc:  # noqa: BLE001
        log_stage("plan_decompose_fallback", error=f"{type(exc).__name__}: {exc}")
        return _fan_out(question, sources)
    return tasks or _fan_out(question, sources)
