"""User navigation context for intent classification and agent prompts.

Mirrors Metabase Metabot's viewing_context + recent_views injection pattern:
optional FE-supplied current focus and last N opened assets, formatted into a
text block for the unified router classifier and early graph nodes.
"""

from __future__ import annotations

from typing import Any, Literal, Optional

from pydantic import BaseModel, Field, field_validator

ViewType = Literal["dashboard", "chart", "report", "table", "ask_data"]

MAX_RECENT_VIEWS = 4


class ViewingContext(BaseModel):
    """What the user is looking at right now (0 or 1 focus)."""

    type: ViewType
    id: Optional[str] = None
    name: Optional[str] = None
    description: Optional[str] = None
    metrics: list[str] = Field(default_factory=list)
    dimensions: list[str] = Field(default_factory=list)
    filters: Optional[dict[str, Any]] = None
    last_sql: Optional[str] = None

    @field_validator("id", mode="before")
    @classmethod
    def _coerce_id(cls, value: Any) -> Optional[str]:
        if value is None or value == "":
            return None
        return str(value)


class RecentViewItem(BaseModel):
    """A single recently opened asset (FE Phase 1; max 4 on the wire)."""

    type: ViewType
    id: Optional[str] = None
    name: Optional[str] = None
    description: Optional[str] = None

    @field_validator("id", mode="before")
    @classmethod
    def _coerce_id(cls, value: Any) -> Optional[str]:
        if value is None or value == "":
            return None
        return str(value)


def _format_viewing_context(viewing: Optional[ViewingContext | dict]) -> str:
    if not viewing:
        return ""
    if isinstance(viewing, dict):
        try:
            viewing = ViewingContext.model_validate(viewing)
        except Exception:
            return ""

    lead = {
        "dashboard": "The user is currently looking at a dashboard:",
        "chart": "The user is currently looking at a chart:",
        "report": "The user is currently looking at a report:",
        "table": "The user is currently looking at a table:",
        "ask_data": "The user is currently in Ask Data chat:",
    }.get(viewing.type, "The user is currently looking at:")

    lines = [lead]
    if viewing.name:
        lines.append(f"- name: {viewing.name}")
    if viewing.id:
        lines.append(f"- id: {viewing.id}")
    lines.append(f"- type: {viewing.type}")
    if viewing.description:
        lines.append(f"- description: {viewing.description}")
    if viewing.metrics:
        lines.append(f"- metrics: {', '.join(viewing.metrics)}")
    if viewing.dimensions:
        lines.append(f"- dimensions: {', '.join(viewing.dimensions)}")
    if viewing.filters:
        lines.append(f"- filters: {viewing.filters}")
    if viewing.last_sql:
        sql = viewing.last_sql.strip()
        if len(sql) > 800:
            sql = sql[:800] + "…"
        lines.append(f"- last_sql:\n{sql}")
    return "\n".join(lines)


def _format_recent_views(recents: Optional[list[RecentViewItem | dict]]) -> str:
    if not recents:
        return ""

    items: list[RecentViewItem] = []
    for raw in recents[:MAX_RECENT_VIEWS]:
        if isinstance(raw, RecentViewItem):
            items.append(raw)
            continue
        if isinstance(raw, dict):
            try:
                items.append(RecentViewItem.model_validate(raw))
            except Exception:
                continue

    if not items:
        return ""

    lines = ["Here are some items the user has recently viewed:"]
    for item in items:
        label = item.name or item.id or "(unnamed)"
        parts = [f"- {item.type}: {label}"]
        if item.id and item.name:
            parts[0] = f"- {item.type}: {item.name} (id {item.id})"
        elif item.id and not item.name:
            parts[0] = f"- {item.type}: id {item.id}"
        if item.description:
            parts.append(f"  description: {item.description}")
        lines.extend(parts)

    lines.extend(
        [
            "",
            "**Important:** These items might be relevant for answering the user's request.",
            "Short follow-ups like \"why?\", \"break that down\", or \"and by month?\" often refer to the current viewing context or these recent views.",
            "Prefer data_query or meta over conversational when the message clearly refers to them.",
        ]
    )
    return "\n".join(lines)


def build_nav_context_block(
    viewing_context: Optional[ViewingContext | dict] = None,
    recent_views: Optional[list[RecentViewItem | dict]] = None,
) -> str:
    """Combine viewing + recent views into one prompt block (empty if neither)."""
    parts = [
        p
        for p in (
            _format_viewing_context(viewing_context),
            _format_recent_views(recent_views),
        )
        if p
    ]
    if not parts:
        return ""
    return "USER NAVIGATION CONTEXT:\n" + "\n\n".join(parts)


def coerce_viewing_context(raw: Any) -> Optional[dict]:
    if raw is None:
        return None
    try:
        return ViewingContext.model_validate(raw).model_dump(exclude_none=True)
    except Exception:
        return None


def coerce_recent_views(raw: Any) -> list[dict]:
    if not raw or not isinstance(raw, list):
        return []
    out: list[dict] = []
    for item in raw:
        if len(out) >= MAX_RECENT_VIEWS:
            break
        try:
            out.append(RecentViewItem.model_validate(item).model_dump(exclude_none=True))
        except Exception:
            continue
    return out
