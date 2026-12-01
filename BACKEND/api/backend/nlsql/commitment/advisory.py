"""Constrained lite-LLM recovery for leftover hard slots.

Deterministic tagging stays the source of truth. This module may only ADD
coverage tags for leftover slot ids on tables already in the candidate
window. It cannot invent tables, invent slots, or override an abstain when
it finds nothing.
"""
from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Sequence
from typing import Any, Awaitable, Optional

from pydantic import BaseModel, Field

from nlsql.commitment.types import RequirementSlot, SchemaCandidate

_log = logging.getLogger("nlsql.commitment.advisory")

AdviseFn = Callable[[str], Awaitable[Any]]


class AdvisoryHit(BaseModel):
    table: str
    slot_id: str
    evidence: str = ""


class AdvisoryCoverage(BaseModel):
    hits: list[AdvisoryHit] = Field(default_factory=list)


_SYSTEM_PROMPT = """\
You judge whether candidate database tables can cover leftover query requirements.

Rules:
- Only use the supplied table names and slot_ids. Never invent either.
- Mark a hit only when the table's purpose or a listed column clearly supports that slot.
- A money metric (revenue, sales, amount, price, gmv) needs a numeric money-like column. A count of a named entity is not a money metric.
- An entity slot needs the table to be about that business object, not a coincidental word in a column.
- If you are not confident, omit the hit. Empty hits are correct.
- Do not pick a table just because it is first or has a generic total/count column.
"""


def apply_advisory_coverage(
    candidates: Sequence[SchemaCandidate],
    hits: Iterable[AdvisoryHit],
    *,
    allowed_slot_ids: Iterable[str],
) -> int:
    """Add lite-LLM evidence to existing candidates. Returns hits applied."""
    allowed = {slot_id for slot_id in allowed_slot_ids if slot_id}
    by_table = {_table_key(candidate.table): candidate for candidate in candidates}
    applied = 0
    for hit in hits:
        candidate = by_table.get(_table_key(hit.table))
        if candidate is None or hit.slot_id not in allowed:
            continue
        if hit.slot_id not in candidate.slots_coverable:
            candidate.slots_coverable.append(hit.slot_id)
        evidence = list(candidate.cover_evidence.get(hit.slot_id) or [])
        if "lite_llm" not in evidence:
            evidence.append("lite_llm")
        candidate.cover_evidence[hit.slot_id] = evidence
        applied += 1
    return applied


async def advise_slot_coverage(
    slots: Sequence[RequirementSlot],
    candidates: Sequence[SchemaCandidate],
    leftover_ids: Sequence[str],
    *,
    invoke: Optional[AdviseFn] = None,
) -> list[AdvisoryHit]:
    """Ask lite LLM which leftover slots the candidate window can cover."""
    leftover = [slot for slot in slots if slot.slot_id in set(leftover_ids)]
    if not leftover or not candidates:
        return []
    prompt = _build_prompt(leftover, candidates)
    try:
        raw = await (invoke or _invoke_lite_llm)(prompt)
    except Exception as exc:
        _log.warning("[commitment-advisory] lite LLM failed: %s", exc)
        return []
    return _sanitize_hits(raw, leftover, candidates)


def _build_prompt(
    leftover: Sequence[RequirementSlot],
    candidates: Sequence[SchemaCandidate],
) -> str:
    slot_lines = []
    for slot in leftover:
        slot_lines.append(
            f"- {slot.slot_id} type={slot.slot_type} value={slot.value!r} "
            f"normalized={slot.normalized!r}"
        )
    table_blocks = []
    for candidate in candidates:
        columns = ", ".join(hit.column for hit in candidate.column_hits) or "(no columns listed)"
        purpose = (candidate.business_purpose or "").strip() or "(none)"
        table_blocks.append(
            f"TABLE {candidate.table}\n"
            f"purpose: {purpose}\n"
            f"columns: {columns}"
        )
    return (
        "Leftover slots:\n"
        + "\n".join(slot_lines)
        + "\n\nCandidate tables:\n"
        + "\n\n".join(table_blocks)
        + "\n\nReturn only hits you are confident about."
    )


def _sanitize_hits(
    raw: Any,
    leftover: Sequence[RequirementSlot],
    candidates: Sequence[SchemaCandidate],
) -> list[AdvisoryHit]:
    allowed_slots = {slot.slot_id for slot in leftover}
    allowed_tables = {_table_key(candidate.table) for candidate in candidates}
    parsed: list[AdvisoryHit] = []
    if isinstance(raw, AdvisoryCoverage):
        parsed = list(raw.hits)
    elif isinstance(raw, dict):
        parsed = AdvisoryCoverage.model_validate(raw).hits
    elif isinstance(raw, list):
        parsed = AdvisoryCoverage.model_validate({"hits": raw}).hits
    else:
        return []

    clean: list[AdvisoryHit] = []
    seen: set[tuple[str, str]] = set()
    for hit in parsed:
        table_key = _table_key(hit.table)
        if table_key not in allowed_tables or hit.slot_id not in allowed_slots:
            continue
        key = (table_key, hit.slot_id)
        if key in seen:
            continue
        seen.add(key)
        clean.append(hit)
    return clean


async def _invoke_lite_llm(prompt: str) -> AdvisoryCoverage:
    from services.llm_provider import get_llm_lite

    llm = get_llm_lite().with_structured_output(
        AdvisoryCoverage,
        method="function_calling",
    )
    return await llm.ainvoke([
        {"role": "system", "content": _SYSTEM_PROMPT},
        {"role": "user", "content": prompt},
    ])


def _table_key(table: str) -> str:
    return (table or "").strip().lower()


__all__ = [
    "AdvisoryCoverage",
    "AdvisoryHit",
    "advise_slot_coverage",
    "apply_advisory_coverage",
]
