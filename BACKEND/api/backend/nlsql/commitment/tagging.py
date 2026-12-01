"""Deterministic slot-coverage tagging for SchemaCandidates.

Used by grounding. No score thresholds, no lite-LLM advisory.
Lazy ``get_columns`` runs only for the next try-order table while a hard
slot is still uncovered.
"""
from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Sequence
from typing import Any, Optional

from nlsql.commitment.candidates import column_hit_from
from nlsql.commitment.lexicon import (
    MEASURE_TOKENS,
    MONEY_MEASURES,
    SCORE_MEASURES,
    VOLUME_COLUMNS,
    VOLUME_PHRASES,
)
from nlsql.commitment.slots import parse_filter_rhs
from nlsql.commitment.types import ColumnHit, RequirementSlot, SchemaCandidate

GetColumns = Callable[[str], Sequence[Any]]

# Copied from grounding_node.py / agent_core.grounding — do not import those modules.
# Token fold: strip non-alnum (normalized_map) plus singular/plural suffix variants.
_TIME_GRAINS: frozenset[str] = frozenset({
    "month", "months", "monthly",
    "year", "years", "yearly", "annual",
    "week", "weeks", "weekly",
    "day", "days", "daily", "date",
    "quarter", "quarters", "quarterly",
    "hour", "hours", "hourly",
    "time", "timestamp",
})
_METRIC_AGGS: frozenset[str] = frozenset({
    "SUM", "AVG", "COUNT", "MIN", "MAX", "COUNT_DISTINCT", "COUNT DISTINCT",
})
_COUNT_NORMS: frozenset[str] = frozenset({"count", "count_star", "star"})
_COLUMN_DEPENDENT_TYPES = frozenset({"metric", "dimension", "filter", "time", "display"})
# Substring tokens for SQL types. "time" is omitted so TIME-of-day is not a range.
_TEMPORAL_DATATYPE_TOKENS = ("timestamp", "datetime", "date")
# Aggregation words in the metric phrase are not the measure column.
_METRIC_CUES: frozenset[str] = frozenset({
    "average", "avg", "mean", "total", "sum",
    "min", "minimum", "max", "maximum",
    "count", "number", "lowest", "highest",
})
# Duration/latency remainders are not money. Tokens only — not table names.
_DURATION_TOKENS: frozenset[str] = frozenset({
    "date", "time", "timestamp", "duration", "delivery", "delivered",
})
# Two-endpoint duration metrics, distinct from a single timestamp field.
_DURATION_METRIC_TOKENS: frozenset[str] = frozenset({
    "duration", "delivery", "delivered", "wait", "waiting", "waited",
    "latency", "delay", "elapsed", "lead", "sla", "turnaround",
})
_TEMPORAL_EVIDENCE_TAGS: frozenset[str] = frozenset({
    "column_role:temporal",
    "column_datatype:temporal",
    "has_time_columns",
})
_SCORE_MEASURES = SCORE_MEASURES
_MONEY_MEASURES = MONEY_MEASURES
_VOLUME_COLUMNS = VOLUME_COLUMNS
_VOLUME_PHRASES = VOLUME_PHRASES
# Line-item fact tables can cover volume with COUNT(*) when no quantity column exists.
_LINE_ITEM_TOKENS: frozenset[str] = frozenset({
    "item", "items", "line", "lines", "lineitem", "lineitems",
})
# Multi-token key_entities that name a column/field, not a table.
_ATTRIBUTE_ENTITY_TOKENS: frozenset[str] = frozenset({
    "date", "dates", "datetime", "time", "timestamp",
    "day", "days", "week", "weeks", "month", "months",
    "year", "years", "hour", "hours",
})


def tag_candidates(
    slots: list[RequirementSlot],
    candidates: list[SchemaCandidate],
    *,
    get_columns: Optional[GetColumns] = None,
) -> list[SchemaCandidate]:
    """Fill ``slots_coverable`` / ``cover_evidence`` using payload already on each row.

    Mutates and returns ``candidates``. Try-order is rrf_score then likelihood.
    """
    ordered = sorted(candidates, key=_try_order_key)
    hard_ids = [s.slot_id for s in slots if s.hardness == "hard"]
    coverable: set[str] = set()

    for cand in ordered:
        _tag_one(cand, slots)
        coverable.update(cand.slots_coverable)

        remaining = [sid for sid in hard_ids if sid not in coverable]
        if (
            remaining
            and get_columns is not None
            and _needs_columns(slots, remaining)
        ):
            fetched = _fetch_column_hits(get_columns, cand.table)
            if fetched:
                cand.column_hits = _merge_column_hits(cand.column_hits, fetched)
                _tag_one(cand, slots)
                coverable.update(cand.slots_coverable)

    return candidates


def _try_order_key(cand: SchemaCandidate) -> tuple[float, float, str]:
    return (-cand.rrf_score, -(cand.likelihood or 0.0), cand.table.lower())


def _needs_columns(slots: list[RequirementSlot], remaining_ids: list[str]) -> bool:
    remaining = {sid for sid in remaining_ids}
    for slot in slots:
        if slot.slot_id not in remaining:
            continue
        if slot.slot_type == "metric" and is_count_metric(slot):
            continue
        if slot.slot_type in _COLUMN_DEPENDENT_TYPES:
            return True
    return False


def _fetch_column_hits(get_columns: GetColumns, table: str) -> list[ColumnHit]:
    rows = get_columns(table) or []
    hits: list[ColumnHit] = []
    for item in rows:
        hit = column_hit_from(item)
        if hit is not None:
            hits.append(hit)
    return hits


def _merge_column_hits(
    existing: list[ColumnHit], incoming: list[ColumnHit]
) -> list[ColumnHit]:
    by_name: dict[str, ColumnHit] = {h.column.lower(): h for h in existing}
    for hit in incoming:
        key = hit.column.lower()
        if key not in by_name:
            by_name[key] = hit
            continue
        cur = by_name[key]
        by_name[key] = cur.model_copy(update={
            "role": cur.role or hit.role,
            "datatype": cur.datatype or hit.datatype,
            "aggregation": cur.aggregation or hit.aggregation,
            "is_primary": cur.is_primary or hit.is_primary,
            "is_foreign": cur.is_foreign or hit.is_foreign,
            "semantic_label": cur.semantic_label or hit.semantic_label,
        })
    return list(by_name.values())


def _tag_one(cand: SchemaCandidate, slots: list[RequirementSlot]) -> None:
    coverable: list[str] = []
    evidence: dict[str, list[str]] = {}
    entity_norms: list[str] = []

    for slot in slots:
        if slot.slot_type == "entity":
            tags = _entity_evidence(slot, cand)
            if tags:
                _record(coverable, evidence, slot.slot_id, tags)
                entity_norms.append(slot.normalized)

    entity_covered = bool(entity_norms)
    filter_skip = _filter_rhs_skip_tokens(slots)
    for slot in slots:
        if slot.slot_type == "entity":
            continue
        tags = _slot_evidence(
            slot,
            cand,
            entity_covered=entity_covered,
            entity_norms=entity_norms,
            filter_skip=filter_skip,
        )
        if tags:
            _record(coverable, evidence, slot.slot_id, tags)

    cand.slots_coverable = coverable
    cand.cover_evidence = evidence


def _record(
    coverable: list[str],
    evidence: dict[str, list[str]],
    slot_id: str,
    tags: list[str],
) -> None:
    if slot_id not in coverable:
        coverable.append(slot_id)
    evidence[slot_id] = _unique(tags)


def _slot_evidence(
    slot: RequirementSlot,
    cand: SchemaCandidate,
    *,
    entity_covered: bool,
    entity_norms: list[str],
    filter_skip: set[str],
) -> list[str]:
    if slot.slot_type == "metric":
        return _metric_evidence(
            slot,
            cand,
            entity_covered=entity_covered,
            entity_norms=entity_norms,
            filter_skip=filter_skip,
        )
    if slot.slot_type == "dimension":
        return _dimension_evidence(slot, cand)
    if slot.slot_type == "filter":
        return _filter_evidence(slot, cand)
    if slot.slot_type == "time":
        return _time_evidence(slot, cand)
    if slot.slot_type == "display":
        return _display_evidence(slot, cand)
    return []


def _entity_evidence(slot: RequirementSlot, cand: SchemaCandidate) -> list[str]:
    tags: list[str] = []
    if _purpose_covers(cand.business_purpose, slot.normalized):
        tags.append("business_purpose")
    if _name_covers_concept(cand.table, slot.normalized):
        tags.append("table_name")
    if "glossary" in cand.origins and (
        _same_table(slot.table_hint, cand.table)
        or _purpose_covers(cand.business_purpose, slot.normalized)
        or _name_covers_concept(cand.table, slot.normalized)
    ):
        tags.append("glossary")
    elif _same_table(slot.table_hint, cand.table):
        tags.append("glossary" if slot.source == "glossary" else "table_hint")
    return tags


def cover_strength(tags: Iterable[str] | None) -> int:
    """Rank already-emitted evidence tags. Not a numeric retrieval cutoff.

    glossary > column_role:metric > aggregation:* > column_name / semantic_label.
    ``count_star`` and empty tags are 0 — they must not close a money/score slot
    when a column-backed cover exists.
    """
    values = {tag for tag in (tags or ()) if tag}
    if "glossary" in values:
        return 4
    if "column_role:metric" in values:
        return 3
    if any(tag.startswith("aggregation:") for tag in values):
        return 2
    if "column_name" in values or "semantic_label" in values:
        return 1
    return 0


def is_count_metric(slot: RequirementSlot) -> bool:
    """True when the slot is a COUNT(*) / row-count obligation."""
    return _is_count_metric(slot)


def _metric_evidence(
    slot: RequirementSlot,
    cand: SchemaCandidate,
    *,
    entity_covered: bool,
    entity_norms: list[str],
    filter_skip: set[str],
) -> list[str]:
    if slot.binding_authority == "conflicting_approved_metrics":
        return []
    if slot.source == "metric_definition":
        if not _same_table(slot.table_hint, cand.table):
            return []
        matching_column = _matching_column(cand, slot.column_hint or "")
        if not matching_column:
            return []
        tags = ["metric_definition", "column_role:metric", f"column:{matching_column}"]
        if slot.aggregation_hint:
            tags.append(f"aggregation:{slot.aggregation_hint.upper()}")
        return tags
    if is_count_metric(slot) and entity_covered:
        return ["count_star"]
    remainder = _metric_remainder(
        slot.normalized,
        entity_norms,
        extra_skip=filter_skip,
    )
    if entity_covered and not remainder and _has_count_cue(slot):
        return ["count_star"]
    both_families = _remainder_hits_both_measure_families(remainder)
    tags: list[str] = []
    seen_money = False
    seen_score = False
    for hit in cand.column_hits:
        name_hit = _metric_column_matches(hit, slot.normalized, remainder)
        if not name_hit:
            continue
        if (hit.role or "").lower() == "metric":
            tags.append("column_role:metric")
        agg = (hit.aggregation or "").upper().replace("-", "_")
        if agg in _METRIC_AGGS:
            tags.append(f"aggregation:{agg.replace(' ', '_')}")
        if hit.semantic_label and _tokens_match(slot.normalized, hit.semantic_label):
            tags.append("semantic_label")
        tags.append("column_name")
        tags.append(f"column:{hit.column}")
        folded = _fold_tokens(hit.column)
        if hit.semantic_label:
            folded.update(_fold_tokens(hit.semantic_label))
        if folded & _MONEY_MEASURES:
            seen_money = True
        if folded & _SCORE_MEASURES:
            seen_score = True
        # One score/money column must not close a remainder that names both families.
        if not both_families:
            break
    if tags and not (both_families and not (seen_money and seen_score)):
        return _unique(tags)
    # Money/score remainders need a column. Entity membership is not a measure.
    if _remainder_is_money_or_score(remainder):
        return []
    if remainder_is_temporal(remainder):
        if is_duration_metric(slot):
            return _duration_evidence(cand)
        return _time_evidence(slot, cand)
    # Line-item fact tables can cover volume with COUNT(*) when no qty column exists.
    if (
        entity_covered
        and _is_volume_metric(slot, remainder)
        and _is_line_item_table(cand)
    ):
        return ["count_star"]
    return []


def _dimension_evidence(slot: RequirementSlot, cand: SchemaCandidate) -> list[str]:
    if slot.binding_authority == "user_clarification":
        if not _same_table(slot.table_hint, cand.table):
            return []
        matching_column = _matching_column(cand, slot.column_hint or "")
        if not matching_column:
            return []
        return ["user_clarification", f"column:{matching_column}"]
    if _is_time_grain(slot.normalized):
        return _time_evidence(slot, cand)
    tags: list[str] = []
    matching_hit: ColumnHit | None = None
    for hit in cand.column_hits:
        if _tokens_match(slot.normalized, hit.column):
            tags.append("column_name")
            tags.append(f"column:{hit.column}")
            matching_hit = hit
            break
        if hit.semantic_label and _tokens_match(slot.normalized, hit.semantic_label):
            tags.append("semantic_label")
            tags.append(f"column:{hit.column}")
            matching_hit = hit
            break
    if tags and slot.owner_entity and matching_hit is not None:
        owner_slot = RequirementSlot(
            slot_type="entity",
            value=slot.owner_entity,
            normalized=slot.owner_entity,
        )
        owner_matches_table = bool(_entity_evidence(owner_slot, cand))
        dimension_tokens = _fold_tokens(slot.normalized)
        column_tokens = _fold_tokens(matching_hit.semantic_label or matching_hit.column)
        qualified_by_other_entity = bool(column_tokens - dimension_tokens) and not bool(
            column_tokens & _fold_tokens(slot.owner_entity)
        )
        if not owner_matches_table and qualified_by_other_entity:
            return []
    return tags


def _display_evidence(slot: RequirementSlot, cand: SchemaCandidate) -> list[str]:
    table_tokens = (
        _fold_tokens(cand.table)
        | _fold_tokens(cand.table_type)
        | _fold_tokens(cand.business_purpose)
    )
    if not table_tokens & {"lookup", "translation", "localized", "label", "display"}:
        return []
    for hit in cand.column_hits:
        if _tokens_match(slot.normalized, hit.semantic_label or hit.column):
            return ["display_lookup", f"column:{hit.column}"]
    return []


def _filter_evidence(slot: RequirementSlot, cand: SchemaCandidate) -> list[str]:
    tags: list[str] = []
    if _same_table(slot.table_hint, cand.table):
        tags.append("table_hint")
    if _same_table(slot.join_table, cand.table):
        tags.append("join_table")
    col = slot.column_hint or slot.normalized
    matching_column = _matching_column(cand, col) if col else None
    if matching_column:
        tags.append("lhs_column")
        tags.append(f"column:{matching_column}")
    return tags


_PREFERRED_TIME_COLS = (
    "job_date", "document_date", "invoice_date", "order_date",
    "created_at", "updated_at",
)
_AUDIT_TIME_COLS = frozenset({
    "created_at", "updated_at", "deleted_at", "create_date", "update_date",
    "created_on", "updated_on", "cancelled_date", "canceled_date",
    "cancelled_at", "canceled_at",
})


def _is_audit_time_column(name: str) -> bool:
    return (name or "").lower() in _AUDIT_TIME_COLS


def _time_name_overlap(hit: ColumnHit, cand: SchemaCandidate) -> int:
    table_tokens = {
        tok for tok in re.findall(r"[a-z0-9]+", (cand.table or "").lower())
        if len(tok) > 2
    }
    purpose_tokens = {
        tok for tok in re.findall(
            r"[a-z0-9]+",
            f"{cand.business_purpose} {cand.table_type}".lower(),
        )
        if len(tok) > 2
    }
    col_tokens = {
        tok for tok in re.findall(
            r"[a-z0-9]+",
            f"{hit.column} {hit.semantic_label}".lower(),
        )
        if len(tok) > 2
    }
    return len(col_tokens & (table_tokens | purpose_tokens))


def _time_column_rank(hit: ColumnHit, cand: SchemaCandidate | None = None) -> tuple[int, int, int, int]:
    name = (hit.column or "").lower()
    temporal = (hit.role or "").lower() == "temporal" or _datatype_is_temporal(hit.datatype)
    named = name in _PREFERRED_TIME_COLS or name.endswith("_at") or "date" in name
    if not temporal and not named:
        return (2, 1, 99, 0)
    try:
        pref = _PREFERRED_TIME_COLS.index(name)
    except ValueError:
        pref = 40
    audit = 1 if _is_audit_time_column(name) else 0
    overlap = -_time_name_overlap(hit, cand) if cand is not None else 0
    return (0 if temporal or named else 1, audit, pref, overlap)


def is_sql_derived_slot(slot: RequirementSlot) -> bool:
    """True when SQL can derive the slot from a committed entity table.

    Time-range filters and time-grain dimensions (month, year, ...) do not
    require a dedicated column or a second table. Leftover hard slots of
    this kind must not veto an otherwise committed entity cover.
    """
    if slot.slot_type == "time":
        return True
    if slot.slot_type == "metric" and is_count_metric(slot):
        return True
    return slot.slot_type == "dimension" and _is_time_grain(slot.normalized)


def leftover_slot_blocks(
    slot: RequirementSlot,
    coverable_ids: Iterable[str],
    candidates: Sequence[SchemaCandidate] | None = None,
) -> bool:
    """True when an uncovered hard slot should veto commitment success.

    A leftover slot is blocking only when some candidate in the window can
    cover it — that is a missing table or join, not a tagging miss. Column
    phrases echoed as entities ("delivery dates") must not discard an
    already committed cover. Time/count leftovers never block.

    An uncoverable leftover non-count metric still blocks when some window
    candidate already has a metric-role or money/score column — grow or
    abstain must run instead of succeeding with an entity-only set.
    """
    if is_sql_derived_slot(slot):
        return False
    if slot.slot_id in set(coverable_ids):
        return True
    if (
        slot.slot_type == "metric"
        and not is_count_metric(slot)
        and candidates
        and any(has_metric_fact_column(candidate) for candidate in candidates)
    ):
        return True
    return False


def subject_entity_slots(
    hard_slots: Sequence[RequirementSlot],
) -> list[RequirementSlot]:
    """Hard entity slots that name a countable business object, not a field."""
    return [
        slot
        for slot in hard_slots
        if slot.hardness == "hard"
        and slot.slot_type == "entity"
        and not _is_measure_entity(slot)
        and not _is_attribute_entity(slot)
    ]


def leftover_subject_missing(
    slots: Sequence[RequirementSlot],
    uncovered: Iterable[str],
) -> bool:
    """True when every countable entity subject is still uncovered.

    Attribute leftovers (dates, measures) are not the question's subject.
    This is an annotation for SQL-gen hints, not an abstain gate.
    """
    leftover = set(uncovered)
    subjects = [slot.slot_id for slot in subject_entity_slots(slots)]
    return bool(subjects) and all(slot_id in leftover for slot_id in subjects)


def _is_measure_entity(slot: RequirementSlot) -> bool:
    parts = [tok for tok in (slot.normalized or "").split("_") if tok]
    return bool(parts) and all(tok in MEASURE_TOKENS for tok in parts)


def _is_attribute_entity(slot: RequirementSlot) -> bool:
    """True when the entity phrase names a field, not a business object."""
    parts = [tok for tok in (slot.normalized or "").split("_") if tok]
    if len(parts) < 2:
        return False
    return any(tok in _ATTRIBUTE_ENTITY_TOKENS for tok in parts)


def has_business_time_column(cand: SchemaCandidate) -> bool:
    """True when a non-audit event date is already on the candidate."""
    return any(
        _time_column_rank(hit, cand)[0] == 0 and not _is_audit_time_column(hit.column)
        for hit in cand.column_hits
    )


def _time_evidence(slot: RequirementSlot, cand: SchemaCandidate) -> list[str]:
    tags: list[str] = []
    ranked = sorted(cand.column_hits, key=lambda hit: _time_column_rank(hit, cand))
    best = next((hit for hit in ranked if _time_column_rank(hit, cand)[0] == 0), None)
    if best is not None:
        if (best.role or "").lower() == "temporal":
            tags.append("column_role:temporal")
        if _datatype_is_temporal(best.datatype) or "date" in (best.column or "").lower() or (best.column or "").lower().endswith("_at"):
            tags.append("column_datatype:temporal")
        tags.append(f"column:{best.column}")
    if cand.has_time_columns:
        tags.append("has_time_columns")
    return tags


def _temporal_column_names(cand: SchemaCandidate) -> list[str]:
    names: list[str] = []
    seen: set[str] = set()
    for hit in cand.column_hits:
        if (hit.role or "").lower() != "temporal" and not _datatype_is_temporal(
            hit.datatype
        ):
            continue
        key = (hit.column or "").lower()
        if not key or key in seen:
            continue
        seen.add(key)
        names.append(hit.column)
    return names


def _duration_evidence(cand: SchemaCandidate) -> list[str]:
    """Duration slots need two temporal endpoints on the same table."""
    columns = _temporal_column_names(cand)
    if len(columns) < 2:
        return []
    tags = ["column_role:temporal", "column_datatype:temporal"]
    for column in columns[:2]:
        tags.append(f"column:{column}")
    return tags


def _datatype_is_temporal(datatype: str) -> bool:
    value = (datatype or "").lower()
    return any(token in value for token in _TEMPORAL_DATATYPE_TOKENS)


def _is_count_metric(slot: RequirementSlot) -> bool:
    norm = (slot.normalized or "").lower()
    if norm in _COUNT_NORMS or norm == "count":
        return True
    value = (slot.value or "").strip().lower()
    return value in {"count", "count(*)", "count (*)"} or bool(
        re.match(r"^count\s*\(\s*\*\s*\)$", value)
    )


def _has_count_cue(slot: RequirementSlot) -> bool:
    folded = _fold_tokens(slot.normalized) | _fold_tokens(slot.value)
    return bool(folded & {"total", "count", "number", "many", "star"})


def _is_time_grain(normalized: str) -> bool:
    """True when every content token is a grain, or the whole alnum string is.

    ``month`` / ``by month`` are grains. ``delivery_time`` is not: it contains
    a non-grain token. ``times`` folds to ``time`` and is a grain by itself.
    """
    if _alnum(normalized) in _TIME_GRAINS:
        return True
    raw = _raw_content_tokens(normalized)
    if not raw:
        return False
    return all(bool(_fold_tokens(tok) & _TIME_GRAINS) for tok in raw)


def remainder_is_temporal(remainder: Sequence[str]) -> bool:
    """True when leftover metric tokens name a duration or timestamp concept."""
    folded: set[str] = set()
    for tok in remainder:
        folded.update(_fold_tokens(tok))
    return bool(folded & (_TIME_GRAINS | _DURATION_TOKENS))


def is_duration_metric(slot: RequirementSlot) -> bool:
    """True when a metric names a two-endpoint duration, not a single date."""
    if slot.slot_type != "metric" or is_count_metric(slot):
        return False
    remainder = _metric_remainder(slot.normalized, [])
    tokens = remainder or _raw_content_tokens(slot.normalized)
    folded: set[str] = set()
    for tok in tokens:
        folded.update(_fold_tokens(tok))
    return bool(folded & _DURATION_METRIC_TOKENS) and not _remainder_is_money_or_score(
        remainder
    )


def is_temporal_grow_slot(slot: RequirementSlot) -> bool:
    """Time range, time-grain dimension, or duration metric."""
    if slot.slot_type == "time":
        return True
    if slot.slot_type == "dimension" and _is_time_grain(slot.normalized):
        return True
    return is_duration_metric(slot)


def has_temporal_evidence(cand: SchemaCandidate) -> bool:
    """True when the candidate can supply a timestamp without a phrase match.

    ``has_time_columns`` alone qualifies — completeness grow must not require
    a ``column:`` tag for temporal owners.
    """
    if cand.has_time_columns:
        return True
    for tags in cand.cover_evidence.values():
        if _TEMPORAL_EVIDENCE_TAGS & set(tags):
            return True
    for hit in cand.column_hits:
        if (hit.role or "").lower() == "temporal":
            return True
        if _datatype_is_temporal(hit.datatype):
            return True
        if _fold_tokens(hit.column) & _TIME_GRAINS:
            return True
    return False


def has_metric_role_column(cand: SchemaCandidate) -> bool:
    return any((hit.role or "").lower() == "metric" for hit in cand.column_hits)


def has_metric_fact_column(cand: SchemaCandidate) -> bool:
    """True when the candidate has a metric-role or money/score column."""
    if has_metric_role_column(cand):
        return True
    for hit in cand.column_hits:
        folded = _fold_tokens(hit.column)
        if hit.semantic_label:
            folded.update(_fold_tokens(hit.semantic_label))
        if folded & (_MONEY_MEASURES | _SCORE_MEASURES):
            return True
    return False


def has_score_column(cand: SchemaCandidate) -> bool:
    """True when a column name or label is a score/rating measure."""
    for hit in cand.column_hits:
        folded = _fold_tokens(hit.column)
        if hit.semantic_label:
            folded.update(_fold_tokens(hit.semantic_label))
        if folded & _SCORE_MEASURES:
            return True
    return False


def is_score_metric(slot: RequirementSlot) -> bool:
    if slot.slot_type != "metric" or is_count_metric(slot):
        return False
    remainder = _metric_remainder(slot.normalized, [])
    tokens = remainder or _raw_content_tokens(slot.normalized)
    folded: set[str] = set()
    for tok in tokens:
        folded.update(_fold_tokens(tok))
    return bool(folded & _SCORE_MEASURES)


def is_money_metric(slot: RequirementSlot) -> bool:
    if slot.slot_type != "metric" or is_count_metric(slot):
        return False
    remainder = _metric_remainder(slot.normalized, [])
    tokens = remainder or _raw_content_tokens(slot.normalized)
    folded: set[str] = set()
    for tok in tokens:
        folded.update(_fold_tokens(tok))
    return bool(folded & _MONEY_MEASURES)


def committed_has_temporal_column_tag(
    candidates: Sequence[SchemaCandidate],
) -> bool:
    """True when a committed table already tagged a temporal ``column:``."""
    for cand in candidates:
        if cand.status != "committed":
            continue
        for tags in cand.cover_evidence.values():
            tagset = set(tags)
            if not any(tag.startswith("column:") for tag in tagset):
                continue
            if (
                "column_role:temporal" in tagset
                or "column_datatype:temporal" in tagset
            ):
                return True
    return False


def _purpose_covers(purpose: str, concept: str) -> bool:
    """True when every concept token appears in the purpose.

    A single-token concept must appear as that word (``products`` does not
    match a purpose that only says ``product reviews``). Multi-token concepts
    may stem-match (``product_categories`` vs purpose ``... category ...``).
    """
    if not purpose or not concept:
        return False
    raw = _raw_content_tokens(concept)
    if not raw:
        return False
    purpose_folded = _fold_tokens(purpose)
    if len(raw) == 1:
        return raw[0] in purpose_folded
    return all(_fold_tokens(tok) & purpose_folded for tok in raw)


def _name_covers_concept(table: str, concept: str) -> bool:
    c = _alnum(concept)
    if not c or len(c) < 3:
        return False
    t = _alnum(table)
    if t == c or c in t:
        return True
    return _all_content_tokens_covered(concept, table)


def _column_matches_concept(hit: ColumnHit, concept: str) -> bool:
    if _tokens_match(concept, hit.column):
        return True
    if hit.semantic_label and _tokens_match(concept, hit.semantic_label):
        return True
    return False


def _metric_column_matches(
    hit: ColumnHit,
    metric_normalized: str,
    remainder: list[str],
) -> bool:
    if remainder and _all_tokens_in_text(remainder, hit.column):
        return True
    if hit.semantic_label and remainder and _all_tokens_in_text(remainder, hit.semantic_label):
        return True
    if _column_matches_concept(hit, metric_normalized):
        return True
    if remainder and _column_matches_concept(hit, "_".join(remainder)):
        return True
    # "customer ratings" must still cover review_score / rating: the subject
    # qualifier is not a measure column, but the leftover token is.
    return bool(remainder) and _measure_family_matches(hit, remainder)


def _measure_family_matches(hit: ColumnHit, remainder: list[str]) -> bool:
    remainder_folded: set[str] = set()
    for tok in remainder:
        remainder_folded.update(_fold_tokens(tok))
    texts = [hit.column]
    if hit.semantic_label:
        texts.append(hit.semantic_label)
    for text in texts:
        text_folded = _fold_tokens(text)
        if remainder_folded & _SCORE_MEASURES and text_folded & _SCORE_MEASURES:
            return True
        if remainder_folded & _MONEY_MEASURES and text_folded & _MONEY_MEASURES:
            return True
        if remainder_folded & _VOLUME_PHRASES and text_folded & _VOLUME_COLUMNS:
            return True
    return False


def _remainder_is_money_or_score(remainder: list[str]) -> bool:
    folded: set[str] = set()
    for tok in remainder:
        folded.update(_fold_tokens(tok))
    return bool(folded & (_MONEY_MEASURES | _SCORE_MEASURES))


def _remainder_hits_both_measure_families(remainder: list[str]) -> bool:
    folded: set[str] = set()
    for tok in remainder:
        folded.update(_fold_tokens(tok))
    return bool(folded & _MONEY_MEASURES) and bool(folded & _SCORE_MEASURES)


def _is_volume_metric(slot: RequirementSlot, remainder: list[str]) -> bool:
    folded: set[str] = set()
    tokens = remainder or _raw_content_tokens(slot.normalized)
    for tok in tokens:
        folded.update(_fold_tokens(tok))
    return bool(folded & _VOLUME_PHRASES)


def _is_line_item_table(cand: SchemaCandidate) -> bool:
    return bool(_fold_tokens(cand.table) & _LINE_ITEM_TOKENS)


def _metric_remainder(
    normalized: str,
    entity_norms: list[str],
    extra_skip: Iterable[str] = (),
) -> list[str]:
    raw = _raw_content_tokens(normalized)
    skip: set[str] = set(_METRIC_CUES)
    for token in extra_skip:
        skip.update(_fold_tokens(token))
        skip.add(_alnum(token))
    for ent in entity_norms:
        skip.update(_fold_tokens(ent))
        skip.add(_alnum(ent))
    rest = [tok for tok in raw if tok not in skip and _alnum(tok) not in skip]
    return rest


def _filter_rhs_skip_tokens(slots: Sequence[RequirementSlot]) -> set[str]:
    skip: set[str] = set()
    for slot in slots:
        if slot.slot_type != "filter":
            continue
        rhs = parse_filter_rhs(slot.value or "")
        if not rhs:
            continue
        skip.update(_fold_tokens(rhs))
        skip.add(_alnum(rhs))
    return skip


def _has_column(cand: SchemaCandidate, column: str) -> bool:
    return _matching_column(cand, column) is not None


def _matching_column(cand: SchemaCandidate, column: str) -> Optional[str]:
    want = _alnum(column)
    if not want:
        return None
    for hit in cand.column_hits:
        if _alnum(hit.column) == want or hit.column.lower() == column.lower():
            return hit.column
    # Compound filter LHS (shipment_status) → status when table name matches prefix.
    parts = [p for p in re.split(r"[_\s]+", (column or "").lower()) if p]
    if len(parts) >= 2 and parts[-1] in {"status", "tier", "type", "state", "level"}:
        suffix = parts[-1]
        prefix = parts[:-1]
        table_fold = _fold_tokens(cand.table)
        if any(p in table_fold for p in prefix):
            for hit in cand.column_hits:
                if _alnum(hit.column) == _alnum(suffix) or hit.column.lower() == suffix:
                    return hit.column
    return None


def _same_table(left: Optional[str], right: Optional[str]) -> bool:
    if not left or not right:
        return False
    return left.lower() == right.lower() or _alnum(left) == _alnum(right)


def _tokens_match(concept: str, text: str) -> bool:
    """True when every concept token appears as a folded word in ``text``.

    Raw alnum substring matching is rejected: ``count`` must not hit
    ``discount``, and ``art`` must not hit ``quarter``.
    """
    if not concept or not text:
        return False
    return _all_content_tokens_covered(concept, text)


def _all_content_tokens_covered(concept: str, text: str) -> bool:
    raw = _raw_content_tokens(concept)
    if not raw:
        return False
    return _all_tokens_in_text(raw, text)


def _all_tokens_in_text(tokens: list[str], text: str) -> bool:
    text_folded = _fold_tokens(text)
    return bool(tokens) and all(_token_in_folded(tok, text_folded) for tok in tokens)


def _token_in_folded(tok: str, text_folded: set[str]) -> bool:
    if _fold_tokens(tok) & text_folded:
        return True
    if tok in _SCORE_MEASURES:
        return bool(_SCORE_MEASURES & text_folded)
    if tok in _MONEY_MEASURES:
        return bool(_MONEY_MEASURES & text_folded)
    if tok in _VOLUME_COLUMNS:
        return bool(_VOLUME_COLUMNS & text_folded)
    return False


def _raw_content_tokens(text: str) -> list[str]:
    return [t for t in re.findall(r"[a-z0-9]+", (text or "").lower()) if len(t) >= 3]


def _alnum(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


def _fold_tokens(text: str) -> set[str]:
    """Singular/plural suffix fold used by grounding column-token matching."""
    raw = re.findall(r"[a-z0-9]+", (text or "").lower())
    tokens: set[str] = set(raw)
    for t in raw:
        if t.endswith("ies") and len(t) > 4:
            tokens.add(t[:-3] + "y")
        if t.endswith("ers") and len(t) > 5:
            tokens.add(t[:-3])
        elif t.endswith("er") and len(t) > 4:
            tokens.add(t[:-2])
        elif t.endswith("ing") and len(t) > 5:
            tokens.add(t[:-3])
        elif t.endswith("s") and len(t) > 4:
            tokens.add(t[:-1])
    return tokens


def _unique(items: Iterable[str]) -> list[str]:
    out: list[str] = []
    for item in items:
        if item and item not in out:
            out.append(item)
    return out
