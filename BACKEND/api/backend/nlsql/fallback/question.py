"""Clarification-aware explorer question builder for fallback handoff."""

from __future__ import annotations

from typing import Any

from nlsql.state import NLSQLState

_GENERIC_AFFIRMATIONS = frozenset(
    {"yes", "yep", "yeah", "yup", "sure", "ok", "okay", "correct", "right", "nope", "no"}
)


def _is_generic_affirmation(answer: str) -> bool:
    normalized = str(answer or "").strip().casefold()
    if not normalized:
        return False
    if normalized in _GENERIC_AFFIRMATIONS:
        return True
    return len(normalized) <= 4 and normalized.endswith("!")


def _is_choice_clarification_question(question: str) -> bool:
    lowered = str(question or "").casefold()
    return " or " in lowered or " vs " in lowered or " versus " in lowered


def _dedupe_preserve_order(items: list[str]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for item in items:
        text = str(item or "").strip()
        if not text:
            continue
        key = text.casefold()
        if key in seen:
            continue
        seen.add(key)
        ordered.append(text)
    return ordered


def _format_filters(filters: Any) -> str:
    if not filters:
        return ""
    if isinstance(filters, str):
        return filters.strip()
    if isinstance(filters, list):
        parts: list[str] = []
        for item in filters:
            if isinstance(item, dict):
                field = str(item.get("field") or item.get("column") or "").strip()
                op = str(item.get("operator") or item.get("op") or "=").strip()
                value = item.get("value")
                if field and value is not None:
                    parts.append(f"{field} {op} {value}")
                elif field:
                    parts.append(field)
            else:
                text = str(item).strip()
                if text:
                    parts.append(text)
        return "; ".join(parts)
    if isinstance(filters, dict):
        parts = [f"{key}: {value}" for key, value in filters.items() if str(value).strip()]
        return "; ".join(parts)
    return str(filters).strip()


def build_fallback_explorer_question(state: NLSQLState) -> str:
    """Compose an explorer-ready question from query + clarifications + intent (§3.10)."""
    query = str(state.get("query") or "").strip()
    sections: list[str] = []
    seen_fragments: set[str] = set()

    def _track_fragment(text: str) -> None:
        cleaned = str(text or "").strip()
        if cleaned:
            seen_fragments.add(cleaned.casefold())

    def _append_section(text: str, *, value_fragment: str | None = None) -> None:
        cleaned = str(text or "").strip()
        if not cleaned:
            return
        fragment = str(value_fragment or cleaned).strip()
        if fragment and fragment.casefold() in seen_fragments:
            return
        if cleaned.casefold() in seen_fragments:
            return
        _track_fragment(fragment or cleaned)
        sections.append(cleaned)

    for pair in state.get("clarification_pairs") or []:
        if not isinstance(pair, dict):
            continue
        question = str(pair.get("question") or "").strip()
        answer = str(pair.get("answer") or "").strip()
        if question and answer:
            _track_fragment(answer)
            sections.append(f"Q: {question}\nA: {answer}")
            if _is_generic_affirmation(answer) and _is_choice_clarification_question(question):
                _append_section(
                    "Note: The user gave a generic affirmation without choosing between options. "
                    "Proceed with the primary standard convention (e.g. gross order revenue via "
                    "standard total/amount) and state your assumption explicitly; do not re-ask."
                )

    structured_intent = state.get("structured_intent") or {}
    if isinstance(structured_intent, dict):
        intent_clarification = str(structured_intent.get("clarification") or "").strip()
        if intent_clarification:
            _append_section(
                f"Clarification: {intent_clarification}",
                value_fragment=intent_clarification,
            )

        metric = str(structured_intent.get("metric") or "").strip()
        if metric:
            _append_section(f"Metric: {metric}")

        filters_text = _format_filters(structured_intent.get("filters"))
        if filters_text:
            _append_section(f"Filters: {filters_text}")

        time_range = str(structured_intent.get("time_range") or "").strip()
        if time_range:
            _append_section(f"Time range: {time_range}")

    session_goal = str(state.get("session_goal") or "").strip()
    if session_goal:
        _append_section(f"Session goal: {session_goal}")

    planner_notes = _dedupe_preserve_order(
        [str(note) for note in (state.get("planner_clarification_notes") or [])]
    )
    for note in planner_notes:
        _append_section(f"Planner note: {note}")

    if not sections:
        return query
    if not query:
        return "\n\n".join(sections)
    return "\n\n".join([query, *sections])
