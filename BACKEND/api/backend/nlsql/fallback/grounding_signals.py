"""Shared signals for incomplete grounding when KB embeddings are unavailable."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from nlsql.commitment.tagging import is_sql_derived_slot
from nlsql.commitment.types import RequirementSlot


def _slots_from_state(state: Mapping[str, Any]) -> list[RequirementSlot]:
    slots: list[RequirementSlot] = []
    for raw in state.get("requirement_slots") or []:
        if isinstance(raw, RequirementSlot):
            slots.append(raw)
        elif isinstance(raw, Mapping):
            slots.append(RequirementSlot.model_validate(dict(raw)))
    return slots


def _uncovered_slot_ids_from_state(state: Mapping[str, Any]) -> list[str]:
    uncovered: list[str] = []
    for slot in _slots_from_state(state):
        if slot.status == "uncovered":
            uncovered.append(slot.slot_id)
    if uncovered:
        return uncovered

    failure = state.get("grounding_failure") or {}
    details = failure.get("details") if isinstance(failure, Mapping) else {}
    if isinstance(details, Mapping):
        return [str(slot_id) for slot_id in (details.get("uncovered_slot_ids") or []) if str(slot_id)]
    return []


def blocking_uncovered_slot_ids(
    slots: Sequence[RequirementSlot],
    uncovered_slot_ids: Sequence[str],
) -> list[str]:
    """Hard uncovered slots that still block safe governed-path SQL."""
    uncovered = {str(slot_id) for slot_id in uncovered_slot_ids if str(slot_id)}
    blocking: list[str] = []
    for slot in slots:
        if slot.slot_id not in uncovered:
            continue
        if slot.hardness != "hard":
            continue
        if is_sql_derived_slot(slot):
            continue
        blocking.append(slot.slot_id)
    return blocking


def blocking_uncovered_from_state(state: Mapping[str, Any]) -> list[str]:
    return blocking_uncovered_slot_ids(
        _slots_from_state(state),
        _uncovered_slot_ids_from_state(state),
    )


def kb_embedding_incomplete_grounding(state: Mapping[str, Any]) -> bool:
    """True when KB embeddings failed and token/precommit cover is incomplete."""
    if not state.get("kb_embedding_unavailable"):
        return False
    return bool(blocking_uncovered_from_state(state))


__all__ = [
    "blocking_uncovered_from_state",
    "blocking_uncovered_slot_ids",
    "kb_embedding_incomplete_grounding",
]
