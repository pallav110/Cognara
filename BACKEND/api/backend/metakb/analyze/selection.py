"""Pure helpers for analyze table and field selection."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence

from metakb.analyze.entity_types import is_analyzable_entity_type
from metakb.analyze.fingerprint_versions import (
    field_needs_fingerprint_update,
    field_needs_opportunistic_refingerprint,
)
from metakb.constants import (
    FIELD_METADATA_BATCH_SIZE,
    FINGERPRINT_MAX_FIELDS_PER_TABLE,
    MAX_REFINGERPRINT_FIELD_COUNT,
)

def field_needs_fingerprint(field: Any, *, refingerprint: bool = False) -> bool:
    """Return True when a field should be included in the analyze worklist."""
    return field_needs_fingerprint_update(field, refingerprint=refingerprint)


def sort_fields_for_analysis(fields: Sequence[Any]) -> list[Any]:
    """Deterministic field ordering for wide-table caps."""
    return sorted(
        fields,
        key=lambda field: (
            int(getattr(field, "database_position", 0) or 0),
            str(getattr(field, "name", "") or ""),
        ),
    )


def filter_fields_for_generation(
    fields: Sequence[Any],
    *,
    generation: int | None,
) -> tuple[list[Any], int]:
    """Keep only fields observed in the requested generation."""
    if generation is None:
        return list(fields), 0
    current: list[Any] = []
    skipped = 0
    for field in fields:
        if int(getattr(field, "observed_generation", 0) or 0) == int(generation):
            current.append(field)
        else:
            skipped += 1
    return current, skipped


def select_fields_for_analysis(
    fields: Sequence[Any],
    *,
    max_fields: int = FINGERPRINT_MAX_FIELDS_PER_TABLE,
    refingerprint: bool = False,
    generation: int | None = None,
) -> tuple[list[Any], int]:
    """Return fields scheduled for analysis and a skip count.

    Skip count includes fields already fingerprinted and fields beyond the cap.
    """
    generation_filtered, generation_skipped = filter_fields_for_generation(
        fields,
        generation=generation,
    )
    ordered = sort_fields_for_analysis(generation_filtered)
    needing = [
        field
        for field in ordered
        if field_needs_fingerprint(field, refingerprint=refingerprint)
    ]
    already_complete = len(ordered) - len(needing)
    if len(needing) <= max_fields:
        return needing, already_complete + generation_skipped
    selected = needing[:max_fields]
    over_cap = len(needing) - len(selected)
    return selected, already_complete + over_cap + generation_skipped


def select_fields_for_refingerprint(
    fields: Sequence[Any],
    *,
    max_fields: int = MAX_REFINGERPRINT_FIELD_COUNT,
    generation: int | None = None,
) -> tuple[list[Any], int]:
    """Select complete fields for opportunistic refingerprinting (bounded)."""
    generation_filtered, generation_skipped = filter_fields_for_generation(
        fields,
        generation=generation,
    )
    ordered = sort_fields_for_analysis(generation_filtered)
    eligible = [field for field in ordered if field_needs_opportunistic_refingerprint(field)]
    selected = eligible[:max_fields]
    skipped = len(ordered) - len(selected) + generation_skipped
    return selected, skipped


def chunk_fields(
    fields: Sequence[Any],
    *,
    batch_size: int = FIELD_METADATA_BATCH_SIZE,
) -> list[list[Any]]:
    if not fields:
        return []
    size = max(1, int(batch_size))
    return [list(fields[index : index + size]) for index in range(0, len(fields), size)]


@dataclass(frozen=True, slots=True)
class AnalyzeTablePlan:
    table: Any
    field_batches: tuple[tuple[Any, ...], ...]
    fields_skipped: int
    fields_selected: int


def build_analyze_table_plan(
    table: Any,
    fields: Sequence[Any],
    *,
    max_fields: int = FINGERPRINT_MAX_FIELDS_PER_TABLE,
    batch_size: int = FIELD_METADATA_BATCH_SIZE,
    refingerprint: bool = False,
    generation: int | None = None,
) -> AnalyzeTablePlan | None:
    """Build a bounded analyze plan for one table, or None when skipped."""
    if not is_analyzable_entity_type(getattr(table, "entity_type", None)):
        return None

    selected, skipped = select_fields_for_analysis(
        fields,
        max_fields=max_fields,
        refingerprint=refingerprint,
        generation=generation,
    )
    batches = tuple(tuple(batch) for batch in chunk_fields(selected, batch_size=batch_size))
    return AnalyzeTablePlan(
        table=table,
        field_batches=batches,
        fields_skipped=skipped,
        fields_selected=len(selected),
    )
