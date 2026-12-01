"""Stable clarify-option identity and resume matching helpers."""
from __future__ import annotations

from typing import Any, Mapping


def clarify_option_id(
    slot_id: str,
    table: str,
    column: str = "",
    bind: str = "",
) -> str:
    """Deterministic wire id for a structured commitment clarify option."""
    slot = str(slot_id or "").strip()
    table_name = str(table or "").strip()
    column_name = str(column or "").strip()
    bind_name = str(bind or "").strip()
    if column_name:
        target = f"{table_name}.{column_name}"
    elif table_name:
        target = table_name
    else:
        target = "unknown"
    if bind_name:
        return f"{slot}::{target}::{bind_name}"
    return f"{slot}::{target}"


def enrich_clarify_option(option: Mapping[str, Any]) -> dict[str, Any]:
    """Return a copy of *option* with a stable ``option_id`` when missing."""
    payload = dict(option)
    slot_id = str(payload.get("slot_id") or "").strip()
    table = str(payload.get("table") or "").strip()
    column = str(payload.get("column") or "").strip()
    bind = str(payload.get("bind") or "").strip()
    if not payload.get("option_id"):
        payload["option_id"] = clarify_option_id(slot_id, table, column, bind)
    return payload


def commitment_clarification_signature(
    slot_id: str,
    options: list[dict] | None,
) -> tuple[str, tuple[str, ...]]:
    """Stable signature for a clarify interrupt: ``(slot_id, sorted option_ids)``."""
    ids = tuple(
        sorted(
            str(item.get("option_id") or "")
            for item in (options or [])
            if item.get("option_id")
        )
    )
    return str(slot_id or "").strip(), ids


def match_resolved_option(
    options: list[dict],
    resolved_commitments: Mapping[str, Mapping[str, Any]] | None,
) -> dict | None:
    """Return the option matching a durable slot resolution, if any."""
    if not options or not resolved_commitments:
        return None
    slot_id = str(options[0].get("slot_id") or "").strip()
    resolved = resolved_commitments.get(slot_id)
    if not resolved:
        return None

    resolved_id = str(resolved.get("option_id") or "").strip()
    if resolved_id:
        for option in options:
            if str(option.get("option_id") or "").strip() == resolved_id:
                return option

    resolved_table = str(resolved.get("table") or "").strip().lower()
    resolved_column = str(resolved.get("column") or "").strip().lower()
    matches = [
        option
        for option in options
        if str(option.get("table") or "").strip().lower() == resolved_table
        and str(option.get("column") or "").strip().lower() == resolved_column
    ]
    if len(matches) == 1:
        return matches[0]
    return None
