"""Build SchemaCandidate rows from mocked RRF hits plus origin overlays.

Used by grounding. Retrieval scores stay on the candidate as try-order;
origins decide hard pre-commit vs soft. Prior-turn tables and feedback SQL
are never hard unless a current-turn hard origin is also present.
"""
from __future__ import annotations

from typing import Any, Iterable, Mapping, Optional, get_args

from nlsql.commitment.types import (
    CandidateOrigin,
    ColumnHit,
    SchemaCandidate,
)

_VALID_ORIGINS: frozenset[str] = frozenset(get_args(CandidateOrigin))
_HARD_ORIGINS: frozenset[str] = frozenset({
    "table_hint",
    "glossary",
    "query_token",
    "metric_definition",
})


def is_hard_precommit(candidate: SchemaCandidate) -> bool:
    """True only for current-turn hard origins. ``prior_entity`` / ``feedback_sql`` are not."""
    return bool(set(candidate.origins) & _HARD_ORIGINS)


def build_candidates(
    rrf_rows: Iterable[Mapping[str, Any]] | None = None,
    *,
    origins: Mapping[str, Iterable[str]] | None = None,
    extra_tables: Iterable[Mapping[str, Any]] | None = None,
    likelihood_by_table: Mapping[str, float] | None = None,
) -> list[SchemaCandidate]:
    """Merge RRF rows with origin overlays into try-ordered SchemaCandidates.

    ``rrf_rows`` default origin is ``retrieval``. Tables that appear only in
    ``origins`` or ``extra_tables`` are still emitted (rrf_score 0).
    """
    merged: dict[str, SchemaCandidate] = {}
    order: list[str] = []

    for rank, row in enumerate(rrf_rows or (), start=1):
        table = _as_table(row.get("table"))
        if not table:
            continue
        key = table.lower()
        cand = _candidate_from_row(row, default_origins=["retrieval"], phrase_rank_default=rank)
        if key not in merged:
            merged[key] = cand
            order.append(key)
        else:
            merged[key] = _merge_candidates(merged[key], cand)

    for row in extra_tables or ():
        table = _as_table(row.get("table"))
        if not table:
            continue
        key = table.lower()
        cand = _candidate_from_row(row, default_origins=[])
        if key not in merged:
            merged[key] = cand
            order.append(key)
        else:
            merged[key] = _merge_candidates(merged[key], cand)

    for table_name, origin_list in (origins or {}).items():
        table = _as_table(table_name)
        if not table:
            continue
        key = table.lower()
        extra_origins = _clean_origins(origin_list)
        if key not in merged:
            merged[key] = SchemaCandidate(table=table, origins=extra_origins)
            order.append(key)
        else:
            merged[key] = merged[key].model_copy(
                update={"origins": _union_origins(merged[key].origins, extra_origins)}
            )

    if likelihood_by_table:
        for table_name, score in likelihood_by_table.items():
            key = (table_name or "").lower()
            if key in merged:
                merged[key] = merged[key].model_copy(update={"likelihood": float(score)})

    cands = [merged[k] for k in order]
    cands.sort(key=_try_order_key)
    return cands


def _try_order_key(cand: SchemaCandidate) -> tuple[float, float, str]:
    return (-cand.rrf_score, -(cand.likelihood or 0.0), cand.table.lower())


def _candidate_from_row(
    row: Mapping[str, Any],
    *,
    default_origins: list[str],
    phrase_rank_default: Optional[int] = None,
) -> SchemaCandidate:
    origins = _clean_origins(row.get("origins") or default_origins)
    phrase_rank = row.get("phrase_rank")
    if phrase_rank is None:
        phrase_rank = phrase_rank_default
    likelihood = row.get("likelihood")
    return SchemaCandidate(
        table=_as_table(row.get("table")) or "",
        rrf_score=float(row.get("rrf_score") or 0.0),
        likelihood=None if likelihood is None else float(likelihood),
        arm_hits=_as_str_list(row.get("arm_hits")),
        phrase_rank=None if phrase_rank is None else int(phrase_rank),
        qdrant_scores=_as_float_dict(row.get("qdrant_scores")),
        origins=origins,
        business_purpose=str(row.get("business_purpose") or ""),
        table_type=str(row.get("table_type") or ""),
        has_time_columns=bool(row.get("has_time_columns", False)),
        has_status_column=bool(row.get("has_status_column", False)),
        primary_key=_as_str_list(row.get("primary_key")),
        foreign_keys=_as_dict_list(row.get("foreign_keys")),
        row_grain=(dict(row.get("row_grain")) if isinstance(row.get("row_grain"), Mapping) else {}),
        column_hits=_as_column_hits(row.get("column_hits")),
        entity_type=str(row.get("entity_type") or ""),
        is_cruft=bool(row.get("is_cruft", False)),
    )


def _merge_candidates(base: SchemaCandidate, extra: SchemaCandidate) -> SchemaCandidate:
    hits = list(base.column_hits)
    seen = {h.column.lower() for h in hits}
    for hit in extra.column_hits:
        if hit.column.lower() not in seen:
            hits.append(hit)
            seen.add(hit.column.lower())
    qdrant = dict(base.qdrant_scores)
    qdrant.update(extra.qdrant_scores)
    return base.model_copy(update={
        "rrf_score": max(base.rrf_score, extra.rrf_score),
        "likelihood": extra.likelihood if extra.likelihood is not None else base.likelihood,
        "arm_hits": _union_str(base.arm_hits, extra.arm_hits),
        "phrase_rank": base.phrase_rank if base.phrase_rank is not None else extra.phrase_rank,
        "qdrant_scores": qdrant,
        "origins": _union_origins(base.origins, extra.origins),
        "business_purpose": base.business_purpose or extra.business_purpose,
        "table_type": base.table_type or extra.table_type,
        "has_time_columns": base.has_time_columns or extra.has_time_columns,
        "has_status_column": base.has_status_column or extra.has_status_column,
        "primary_key": base.primary_key or extra.primary_key,
        "foreign_keys": base.foreign_keys or extra.foreign_keys,
        "row_grain": base.row_grain or extra.row_grain,
        "column_hits": hits,
        "entity_type": base.entity_type or extra.entity_type,
        "is_cruft": base.is_cruft or extra.is_cruft,
    })


def _clean_origins(raw: Iterable[str] | None) -> list[CandidateOrigin]:
    out: list[CandidateOrigin] = []
    for item in raw or ():
        name = str(item).strip()
        if name in _VALID_ORIGINS and name not in out:
            out.append(name)  # type: ignore[arg-type]
    return out


def _union_origins(
    left: Iterable[str], right: Iterable[str]
) -> list[CandidateOrigin]:
    return _clean_origins(list(left) + list(right))


def _union_str(left: Iterable[str], right: Iterable[str]) -> list[str]:
    out: list[str] = []
    for item in list(left) + list(right):
        if item and item not in out:
            out.append(item)
    return out


def _as_table(value: Any) -> Optional[str]:
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    return text or None


def _as_str_list(value: Any) -> list[str]:
    if not value:
        return []
    out: list[str] = []
    for item in value:
        text = str(item).strip()
        if text and text not in out:
            out.append(text)
    return out


def _as_float_dict(value: Any) -> dict[str, float]:
    if not isinstance(value, Mapping):
        return {}
    out: dict[str, float] = {}
    for key, raw in value.items():
        name = str(key).strip()
        if not name:
            continue
        try:
            out[name] = float(raw)
        except (TypeError, ValueError):
            continue
    return out


def _as_dict_list(value: Any) -> list[dict[str, Any]]:
    if not value:
        return []
    return [dict(item) for item in value if isinstance(item, Mapping)]


def _as_column_hits(value: Any) -> list[ColumnHit]:
    if not value:
        return []
    hits: list[ColumnHit] = []
    seen: set[str] = set()
    for item in value:
        hit = column_hit_from(item)
        if hit is None:
            continue
        key = hit.column.lower()
        if key in seen:
            continue
        seen.add(key)
        hits.append(hit)
    return hits


def column_hit_from(item: Any) -> Optional[ColumnHit]:
    if isinstance(item, ColumnHit):
        return item
    if not isinstance(item, Mapping):
        return None
    column = str(item.get("column") or "").strip()
    if not column:
        return None
    return ColumnHit(
        column=column,
        role=str(item.get("role") or ""),
        datatype=str(item.get("datatype") or ""),
        aggregation=str(item.get("aggregation") or ""),
        is_primary=bool(item.get("is_primary", False)),
        is_foreign=bool(item.get("is_foreign", False)),
        semantic_label=str(item.get("semantic_label") or ""),
    )
