"""Shared helpers for deciding when the pipeline must re-run grounding."""
from __future__ import annotations

import re
from typing import Any, Mapping, Sequence

_SCHEMA_GAP_RE = re.compile(
    r"\b(?:"
    r"table(?:s)?|schema|column(?:s)?|join(?:\s+path)?|line[\s_-]?item(?:s)?|"
    r"grounded|not\s+available|quantity\s+column|identifier\s+column"
    r")\b",
    re.IGNORECASE,
)

_KB_ONLY_GAP_RE = re.compile(
    r"\b(?:"
    r"kpi|business[\s_-]?rule|mandatory[\s_-]?filter|derived[\s_-]?logic|"
    r"metric[\s_-]?definition|role[\s_-]?mapping|user[\s_-]?flow"
    r")\b",
    re.IGNORECASE,
)

_TABLE_TOKEN_RE = re.compile(r"\b[a-z][a-z0-9_]*(?:_[a-z0-9_]+)+\b", re.IGNORECASE)


def grounding_inputs_changed(previous: Mapping[str, Any], refreshed: Mapping[str, Any]) -> bool:
    """Whether a clarification changed schema-commitment inputs (metric or entities)."""
    def _metric(intent: Mapping[str, Any]) -> str:
        return str(intent.get("metric") or "").strip().casefold()

    def _entities(intent: Mapping[str, Any]) -> set[str]:
        return {
            str(entity).strip().casefold()
            for entity in (intent.get("key_entities") or [])
            if str(entity).strip()
        }

    return _metric(previous) != _metric(refreshed) or _entities(previous) != _entities(refreshed)


def _combined_gap_text(
    gaps: Sequence[str],
    gap_fill: str,
    execution_checklist: Sequence[Mapping[str, Any]],
    uncovered_steps: Sequence[Any],
) -> str:
    parts: list[str] = [str(g) for g in gaps if str(g).strip()]
    if gap_fill:
        parts.append(str(gap_fill))
    for step_no in uncovered_steps or []:
        for item in execution_checklist:
            if item.get("step") == step_no:
                objective = str(item.get("objective") or "")
                required = item.get("required_context") or []
                req_text = "; ".join(str(r) for r in required)
                parts.append(f"{objective} {req_text}")
    return " ".join(parts)


def _mentions_ungrounded_tables(text: str, grounded_tables: Sequence[str]) -> bool:
    grounded = {str(t).strip().casefold() for t in grounded_tables if str(t).strip()}
    if not grounded:
        return bool(text.strip())

    for token in _TABLE_TOKEN_RE.findall(text):
        normalized = token.casefold()
        if normalized in grounded:
            continue
        for table in grounded:
            if normalized in table or table in normalized:
                return True
        # Multi-word business concepts like sales_order_items are table-like hints.
        if "_" in normalized and any(
            part in normalized
            for part in ("order", "sale", "item", "invoice", "product", "line", "payment")
        ):
            return True
    return False


def needs_regrounding(
    state: Mapping[str, Any],
    *,
    gaps: Sequence[str] | None = None,
    gap_fill: str = "",
    uncovered_steps: Sequence[Any] | None = None,
) -> bool:
    """True when gaps indicate missing tables/schema that only grounding can fix."""
    gap_list = list(gaps if gaps is not None else (state.get("context_gaps") or []))
    gap_fill_text = gap_fill or str(state.get("gap_fill_instructions") or "")
    uncovered = list(
        uncovered_steps if uncovered_steps is not None else []
    )
    execution_checklist = list(state.get("execution_checklist") or [])
    grounded_tables = list(state.get("grounded_tables") or [])

    if not gap_list and not gap_fill_text and not uncovered:
        return False

    combined = _combined_gap_text(gap_list, gap_fill_text, execution_checklist, uncovered)
    if not combined.strip():
        return False

    if _KB_ONLY_GAP_RE.search(combined) and not _SCHEMA_GAP_RE.search(combined):
        return False

    if _SCHEMA_GAP_RE.search(combined):
        return True

    if _mentions_ungrounded_tables(combined, grounded_tables):
        return True

    return False


def _known_table_names(state: Mapping[str, Any]) -> dict[str, str]:
    """Map lowercased table name → canonical name from catalog scope."""
    names: dict[str, str] = {}
    for source in (
        state.get("available_tables") or [],
        state.get("grounded_tables") or [],
    ):
        for raw in source:
            table = str(raw).strip()
            if table:
                names[table.casefold()] = table
    return names


def _tables_mentioned_in_text(text: str, known_tables: Mapping[str, str]) -> list[str]:
    """Return catalog table names literally mentioned in free-form diagnostic text."""
    if not text.strip() or not known_tables:
        return []
    lowered = text.casefold()
    found: list[str] = []
    seen: set[str] = set()
    for key, canonical in sorted(known_tables.items(), key=lambda item: -len(item[0])):
        if key in lowered and key not in seen:
            seen.add(key)
            found.append(canonical)
    return found


def build_reground_hints(
    state: Mapping[str, Any],
    *,
    gap_fill: str = "",
    extra_notes: Sequence[str] | None = None,
) -> dict[str, list[str]]:
    """Merge reground signals into hints for grounding_node.

    Only authoritative table names are injected — never regex-extracted column
    tokens or descriptive phrases from diagnostic strings.
    """
    hints = dict(state.get("hints") or {})
    table_hints = list(hints.get("table_hints") or [])
    seen = {str(t).casefold() for t in table_hints}

    known_tables = _known_table_names(state)

    def _append_table(name: str) -> None:
        table = str(name).strip()
        if not table:
            return
        key = table.casefold()
        if key in seen:
            return
        canonical = known_tables.get(key, table)
        seen.add(canonical.casefold())
        table_hints.append(canonical)

    for entity in (state.get("structured_intent") or {}).get("key_entities") or []:
        _append_table(str(entity))

    texts = [gap_fill or str(state.get("gap_fill_instructions") or "")]
    texts.extend(str(g) for g in (state.get("context_gaps") or []))
    texts.extend(extra_notes or [])

    for text in texts:
        for table in _tables_mentioned_in_text(str(text), known_tables):
            _append_table(table)

    return {**hints, "table_hints": table_hints}


def reground_state_updates(
    state: Mapping[str, Any],
    *,
    gap_fill: str = "",
    extra_notes: Sequence[str] | None = None,
) -> dict[str, Any]:
    """State patch applied when routing back to grounding."""
    return {
        "context_decision": "replan_grounding",
        "hints": build_reground_hints(state, gap_fill=gap_fill, extra_notes=extra_notes),
        "planner_reviewed_plan_fingerprint": "",
        "plan_approved": False,
    }
