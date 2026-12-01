"""Re-extract structured intent after user clarifications anywhere in the pipeline."""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from langchain_core.callbacks.manager import adispatch_custom_event

from nlsql.agent_core.reasoning import stream_reasoning
from nlsql.intent_csv_logger import append_intent_to_csv
from nlsql.prompts_v2 import (
    INTENT_RATIONALE_INSTRUCTION_SUFFIX,
    INTENT_RATIONALE_SYSTEM_PROMPT,
    INTENT_SYSTEM_PROMPT,
)
from nlsql.state import NLSQLState
from services.llm_provider import get_llm, get_llm_lite

_log = logging.getLogger("nlsql.intent_refresh")


def append_clarification(existing: str, new: str) -> str:
    new = (new or "").strip()
    if not new:
        return (existing or "").strip()
    existing = (existing or "").strip()
    return f"{existing}; {new}" if existing else new


def merge_preserved_constraints(
    previous: dict[str, Any],
    refreshed: dict[str, Any],
) -> dict[str, Any]:
    """Keep prior hard constraints unless the clarification replaces them."""
    merged = dict(refreshed)
    for field in ("time_range", "metric", "user_goal", "comparison_intent"):
        if not merged.get(field) and previous.get(field):
            merged[field] = previous[field]
    for field in ("key_entities", "dimensions"):
        merged[field] = _merge_unique(previous.get(field), merged.get(field))
    merged["filters"] = _merge_filters(
        previous.get("filters") or [],
        merged.get("filters") or [],
    )
    return merged


def _merge_unique(previous: Any, refreshed: Any) -> list[Any]:
    values: list[Any] = []
    seen: set[str] = set()
    for item in list(previous or []) + list(refreshed or []):
        key = str(item).strip().casefold()
        if key and key not in seen:
            seen.add(key)
            values.append(item)
    return values


def _merge_filters(previous: list[Any], refreshed: list[Any]) -> list[Any]:
    def filter_key(value: Any) -> str:
        text = str(value or "").strip()
        match = re.match(r"^([a-zA-Z_][a-zA-Z0-9_.]*)\s*(?:=|!=|<>|>=|<=|>|<|\bin\b|\bis\b|\bbetween\b)", text, re.I)
        return (match.group(1) if match else text).casefold()

    refreshed_keys = {filter_key(item) for item in refreshed}
    result = [item for item in previous if filter_key(item) not in refreshed_keys]
    result.extend(refreshed)
    return _merge_unique([], result)


def build_conversation_context(state: NLSQLState) -> str:
    conv_lines: list[str] = []
    chat_history = state.get("chat_history") or []
    for t in chat_history:
        role = t.get("role", "user")
        content = t.get("content", "")
        conv_lines.append(f"{role}: {content}")

    conv_ctx = "\n".join(conv_lines) if conv_lines else "No prior context"

    # Log to memory_logs.txt
    try:
        from nlsql.agent_core.memory import log_memory_action
        log_memory_action(
            action_type="USE_BY_INTENT_REFRESH",
            session_id=state.get("db_session_id") or 0,
            details={
                "query": state.get("query", ""),
                "chat_history_length": len(chat_history),
                "conversation_context": conv_ctx,
            }
        )
    except Exception:
        pass

    return conv_ctx


def build_clarification_context(state: NLSQLState) -> str:
    parts: list[str] = []
    si = state.get("structured_intent") or {}
    clar = (si.get("clarification") or "").strip()
    if clar:
        parts.append(f"Structured clarification: {clar}")

    notes = state.get("planner_clarification_notes") or []
    if notes:
        parts.append("Planner / validator clarifications:")
        parts.extend(f"  - {n}" for n in notes)

    if not parts:
        return ""
    return (
        "\n\nUSER CLARIFICATIONS (authoritative — apply to metric, filters, dimensions, time_range):\n"
        + "\n".join(parts)
    )


def _parse_intent_response(content: str, query: str) -> tuple[dict[str, Any], str]:
    session_goal = ""
    try:
        clean = re.sub(r"```[a-z]*", "", content).strip().strip("```")
        data = json.loads(clean)
        session_goal = data.get("session_goal", "") or ""
        si = {
            "query_shape":        data.get("query_shape", "new_data"),
            "metric":             data.get("metric", ""),
            "dimensions":         data.get("dimensions", []),
            "filters":            data.get("filters", []),
            "time_range":         data.get("time_range", ""),
            "key_entities":       data.get("key_entities", []),
            "complexity":         data.get("complexity", "simple"),
            "is_ambiguous":       False,
            "user_goal":          data.get("user_goal", ""),
            "comparison_intent":  data.get("comparison_intent", ""),
            "output_preference":  data.get("output_preference", "table"),
            "intent_summary":     data.get("intent_summary", ""),
        }
    except Exception:
        _log.warning("[intent_refresh] failed to parse LLM JSON — using empty intent")
        si = {
            "query_shape": "new_data",
            "metric": query,
            "dimensions": [],
            "filters": [],
            "time_range": "",
            "key_entities": [],
            "complexity": "simple",
            "is_ambiguous": False,
            "user_goal": "",
            "comparison_intent": "",
            "output_preference": "table",
            "intent_summary": "",
        }
    return si, session_goal


_NON_DATA_SHAPES = frozenset({"greeting", "conversational", "platform", "learning", "meta"})
_JSON_KEY_PATTERN = re.compile(r'"[A-Za-z_]+"\s*:\s*["\[{]')


def _rationale_output_is_structured_json(text: str) -> bool:
    """True when rationale text is JSON or fenced output rather than prose."""
    stripped = (text or "").lstrip()
    if not stripped:
        return False
    if stripped.startswith(("{", "[", "`")):
        return True
    return bool(_JSON_KEY_PATTERN.search(stripped))


def _chunk_text(chunk: Any) -> str:
    content = getattr(chunk, "content", "")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            str(block.get("text") or "")
            for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        )
    return ""


def _join_terms(values: Any) -> str:
    terms = [str(v).strip() for v in (values or []) if str(v).strip()]
    if len(terms) <= 1:
        return "".join(terms)
    return ", ".join(terms[:-1]) + f" and {terms[-1]}"


def _as_sentence(text: str) -> str:
    text = text.strip()
    return text if text.endswith((".", "!", "?")) else f"{text}."


def build_user_visible_intent_plan(si: dict[str, Any], session_goal: str = "") -> str:
    """One readable paragraph describing the extracted intent, for the phase1 reasoning block."""
    sentences: list[str] = []
    summary = str(si.get("intent_summary") or "").strip()
    if summary:
        sentences.append(summary)

    metric = str(si.get("metric") or "").strip()
    if metric and si.get("query_shape") not in _NON_DATA_SHAPES:
        detail = f"I'll look up {metric}"
        dimensions = _join_terms(si.get("dimensions"))
        if dimensions:
            detail += f" broken down by {dimensions}"
        filters = _join_terms(si.get("filters"))
        if filters:
            detail += f", filtered to {filters}"
        time_range = str(si.get("time_range") or "").strip()
        if time_range:
            detail += f", for {time_range}"
        sentences.append(detail)

    comparison = str(si.get("comparison_intent") or "").strip()
    if comparison:
        sentences.append(f"Comparing against {comparison}")
    user_goal = str(si.get("user_goal") or "").strip()
    if user_goal:
        sentences.append(f"Goal: {user_goal}")
    if session_goal.strip():
        sentences.append(f"Across this conversation: {session_goal.strip()}")
    return " ".join(_as_sentence(s) for s in sentences)


def _coerce_rationale_text_to_prose(text: str, query: str = "") -> str:
    """Turn lite-model rationale into user-visible prose (never JSON)."""
    stripped = (text or "").strip()
    if not stripped:
        return ""
    if not _rationale_output_is_structured_json(stripped):
        return stripped
    clean = re.sub(r"```[a-z]*", "", stripped).strip().strip("```")
    try:
        si, session_goal = _parse_intent_response(clean, query)
    except Exception:
        _log.warning("[intent_refresh] phase1 rationale JSON could not be parsed")
        return ""
    plan = build_user_visible_intent_plan(si, session_goal)
    if plan:
        return plan
    summary = str(si.get("intent_summary") or "").strip()
    return summary


async def _stream_intent_rationale(messages: list[dict[str, str]], query: str = "") -> bool:
    """Stream phase1 rationale as prose reasoning tokens; True if any reached the UI.

    The lite model reply is buffered first so JSON or fenced output is never tokenized.
    """
    parts: list[str] = []
    async for chunk in get_llm_lite().astream(messages):
        text = _chunk_text(chunk)
        if text:
            parts.append(text)
    prose = _coerce_rationale_text_to_prose("".join(parts), query=query)
    if not prose:
        if parts:
            _log.warning("[intent_refresh] phase1 rationale empty or structured-only — using plan fallback")
        return False
    await stream_reasoning("phase1", "analysis", prose)
    return True


async def extract_structured_intent(
    state: NLSQLState,
    *,
    stream_rationale: bool = False,
) -> tuple[dict[str, Any], str, bool]:
    query = state.get("query", "")
    conv_ctx = build_conversation_context(state)
    gap_fill = state.get("gap_fill_instructions", "")
    gap_ctx = f"\n\nContext validator notes: {gap_fill}" if gap_fill else ""
    clarification_ctx = build_clarification_context(state)

    rationale_streamed = False
    if stream_rationale:
        rationale_streamed = await _stream_intent_rationale(
            [
                {"role": "system", "content": INTENT_RATIONALE_SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": f"Conversation:\n{conv_ctx}{gap_ctx}{clarification_ctx}"
                    + INTENT_RATIONALE_INSTRUCTION_SUFFIX.format(query=query),
                },
            ],
            query=query,
        )

    user_msg = (
        f"Conversation context:\n{conv_ctx}{gap_ctx}{clarification_ctx}"
        f"\n\nQuery: {query}\n\nExtract structured intent."
    )
    response = await get_llm().ainvoke([
        {"role": "system", "content": INTENT_SYSTEM_PROMPT},
        {"role": "user", "content": user_msg},
    ])
    content = getattr(response, "content", "") or ""
    si, session_goal = _parse_intent_response(content, query)

    if stream_rationale and not rationale_streamed:
        plan = build_user_visible_intent_plan(si, session_goal)
        if plan:
            await stream_reasoning("phase1", "analysis", plan)
            rationale_streamed = True
    return si, session_goal, rationale_streamed


async def emit_intent_enriched(
    si: dict[str, Any],
    session_goal: str,
    follow_up_type: str,
    *,
    source: str = "",
) -> None:
    await adispatch_custom_event("intent_enriched", {
        "metric":            si.get("metric", ""),
        "intent_summary":    si.get("intent_summary", "") or si.get("metric", ""),
        "user_goal":         si.get("user_goal", ""),
        "comparison_intent": si.get("comparison_intent", ""),
        "output_preference": si.get("output_preference", ""),
        "session_goal":      session_goal,
        "follow_up_type":    follow_up_type,
        "complexity":        si.get("complexity", ""),
        "clarification_source": source,
    })


def log_intent_fields(si: dict[str, Any], session_goal: str, follow_up_type: str, *, source: str = "") -> None:
    _log.info(
        "[INTENT] ─────────────────────────────────────────────────────────\n"
        "[INTENT]  source           : %r\n"
        "[INTENT]  metric           : %r\n"
        "[INTENT]  user_goal        : %r\n"
        "[INTENT]  comparison_intent: %r\n"
        "[INTENT]  output_preference: %r\n"
        "[INTENT]  session_goal     : %r\n"
        "[INTENT]  follow_up_type   : %r\n"
        "[INTENT]  complexity       : %r\n"
        "[INTENT]  clarification    : %r\n"
        "[INTENT] ─────────────────────────────────────────────────────────",
        source,
        si.get("metric", ""),
        si.get("user_goal", ""),
        si.get("comparison_intent", ""),
        si.get("output_preference", ""),
        session_goal,
        follow_up_type,
        si.get("complexity", ""),
        (si.get("clarification") or "")[:120],
    )


async def refresh_intent_after_clarification(
    state: NLSQLState,
    source: str,
    *,
    new_clarification: str = "",
    log_csv: bool = True,
) -> dict[str, Any]:
    """Re-run intent extraction after a user clarification and optionally log CSV."""
    existing_si = dict(state.get("structured_intent") or {})
    if new_clarification:
        existing_si["clarification"] = append_clarification(
            existing_si.get("clarification", ""),
            new_clarification,
        )

    refresh_state: NLSQLState = {**state, "structured_intent": existing_si}
    si, session_goal, _ = await extract_structured_intent(refresh_state, stream_rationale=False)
    si = merge_preserved_constraints(existing_si, si)

    if existing_si.get("clarification"):
        si["clarification"] = existing_si["clarification"]
    if existing_si.get("pre_clarification"):
        si["pre_clarification"] = existing_si["pre_clarification"]
    si["last_clarification_source"] = source

    follow_up_type = state.get("follow_up_type", "new")
    if log_csv:
        append_intent_to_csv(
            query=state.get("query", ""),
            structured_intent=si,
            session_goal=session_goal,
            follow_up_type=follow_up_type,
            clarification_source=source,
            clarification=si.get("clarification", ""),
        )

    await emit_intent_enriched(si, session_goal, follow_up_type, source=source)
    log_intent_fields(si, session_goal, follow_up_type, source=source)

    return {
        "structured_intent": si,
        "session_goal":      session_goal,
    }
