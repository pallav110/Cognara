"""Layer 2: batched semantic resolver for unsettled FK columns.

The model picks a parent from each column's short candidate list. Post-LLM validation
rejects choices outside the list, type mismatches, LOW confidence, and no_fk.
"""

from __future__ import annotations

import json
import re
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError

from jev_nlsql.candidate_retriever import ResolutionBundle
from jev_nlsql.schema_ranker import get_luna
from jev_nlsql.types import CatalogSnapshot, JoinEdge

_JSON_ARRAY_RE = re.compile(r"\[.*\]", re.DOTALL)
_JSON_OBJECT_RE = re.compile(r"\{.*\}", re.DOTALL)

_SYSTEM_PROMPT = """You resolve foreign-key-like columns the deterministic join compiler left unsettled.

For each bundle you receive:
- source_table.source_column with its SQL type family
- sibling_columns: other FK-like columns in the same child table
- settled_sibling_joins: joins already decided for siblings in that table (use as strong hints)
- candidate_parents: short list of possible parent tables (each with pk_column and sample columns)

Universal rules:
1. Role and attribute columns are resolved deterministically before this step — do not guess them here.
2. Only entity columns with tied name-tier parents (short candidate list) need a choice.
3. Self-references: when the column semantically refers to another row in the same table,
   set target_table to source_table and relationship_type to self_fk.
4. Disambiguation: prefer the parent whose sample columns and name best match the column semantics.
5. Conservatism: use relationship_type=no_fk and confidence=LOW when uncertain.
   A missing join is better than a wrong one.
6. Only choose target_table from that bundle's candidate_parents list.
7. target_column must be the pk_column shown for the chosen parent.
8. Only HIGH confidence answers are accepted.

Reply with a JSON array only. Each object must include:
source_table, source_column, target_table, target_column, relationship_type, confidence, reasoning
"""


class SemanticJoinResult(BaseModel):
    source_table: str
    source_column: str
    target_table: str
    target_column: str
    relationship_type: Literal["fk", "self_fk", "no_fk"]
    confidence: Literal["HIGH", "MEDIUM", "LOW"]
    reasoning: str = ""


class SemanticBatchResponse(BaseModel):
    resolutions: list[SemanticJoinResult] = Field(default_factory=list)


def _bundle_lookup(bundles: list[ResolutionBundle]) -> dict[str, ResolutionBundle]:
    return {bundle.label(): bundle for bundle in bundles}


def _candidate_map(bundle: ResolutionBundle) -> dict[str, str]:
    return {parent.table: parent.pk_column for parent in bundle.candidate_parents}


def render_batch_prompt(bundles: list[ResolutionBundle]) -> str:
    lines = [
        "Resolve each bundle below. Return one JSON array with one object per bundle.",
        "",
        "Bundles:",
    ]
    for bundle in bundles:
        lines.append(json.dumps(bundle.to_dict(), separators=(",", ":")))
    return "\n".join(lines)


def _message_text(response: Any) -> str:
    content = response.content if hasattr(response, "content") else str(response)
    if isinstance(content, list):
        return "".join(
            block.get("text", "") if isinstance(block, dict) else str(block)
            for block in content
        )
    return str(content)


def parse_batch_response(text: str) -> list[SemanticJoinResult]:
    raw = (text or "").strip()
    if not raw:
        return []
    for pattern in (_JSON_ARRAY_RE, _JSON_OBJECT_RE):
        match = pattern.search(raw)
        if not match:
            continue
        try:
            payload = json.loads(match.group(0))
        except json.JSONDecodeError:
            continue
        if isinstance(payload, list):
            return _coerce_results(payload)
        if isinstance(payload, dict):
            if "resolutions" in payload:
                return _coerce_results(payload["resolutions"])
            return _coerce_results([payload])
    return []


_FK_ALIASES = frozenset({"fk", "foreign_key", "many_to_one", "one_to_many", "reference"})
_SELF_ALIASES = frozenset({"self_fk", "self_reference", "self_ref", "recursive"})
_NO_FK_ALIASES = frozenset({"no_fk", "none", "unknown", "skip"})


def _normalize_relationship_type(raw: Any) -> str:
    token = str(raw or "").strip().lower()
    if token in _FK_ALIASES:
        return "fk"
    if token in _SELF_ALIASES:
        return "self_fk"
    if token in _NO_FK_ALIASES:
        return "no_fk"
    return token


def _normalize_confidence(raw: Any) -> str:
    token = str(raw or "").strip().upper()
    if token in {"HIGH", "MEDIUM", "LOW"}:
        return token
    return "LOW"


def _normalize_row(row: dict[str, Any]) -> dict[str, Any]:
    normalized = dict(row)
    if "relationship_type" in normalized:
        normalized["relationship_type"] = _normalize_relationship_type(
            normalized["relationship_type"]
        )
    if "confidence" in normalized:
        normalized["confidence"] = _normalize_confidence(normalized["confidence"])
    return normalized


def _coerce_results(rows: list[Any]) -> list[SemanticJoinResult]:
    parsed: list[SemanticJoinResult] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            parsed.append(SemanticJoinResult.model_validate(_normalize_row(row)))
        except ValidationError:
            continue
    return parsed


def validate_resolution(
    catalog: CatalogSnapshot,
    bundle: ResolutionBundle,
    result: SemanticJoinResult,
) -> JoinEdge | None:
    label = f"{result.source_table}.{result.source_column}"
    if label != bundle.label():
        return None
    if result.relationship_type == "no_fk" or result.confidence != "HIGH":
        return None

    allowed = _candidate_map(bundle)
    if result.target_table not in allowed:
        return None
    expected_pk = allowed[result.target_table]
    if result.target_column != expected_pk:
        return None

    child_table = catalog.tables.get(result.source_table)
    parent_table = catalog.tables.get(result.target_table)
    if child_table is None or parent_table is None:
        return None
    if result.source_column not in child_table.columns:
        return None
    if result.target_column not in parent_table.columns:
        return None

    child_col = child_table.columns[result.source_column]
    parent_col = parent_table.columns[result.target_column]
    if child_col.type_family != parent_col.type_family:
        return None

    return JoinEdge(
        left_table=result.source_table,
        left_columns=(result.source_column,),
        right_table=result.target_table,
        right_columns=(result.target_column,),
        evidence="semantic",
        comment=child_col.comment or None,
    )


def edges_from_results(
    catalog: CatalogSnapshot,
    bundles: list[ResolutionBundle],
    results: list[SemanticJoinResult],
    *,
    settled: set[tuple[str, str]] | None = None,
) -> list[JoinEdge]:
    by_label = _bundle_lookup(bundles)
    if settled is None:
        settled = set()
    built: list[JoinEdge] = []
    for result in results:
        key = (result.source_table, result.source_column)
        if key in settled:
            continue
        bundle = by_label.get(f"{result.source_table}.{result.source_column}")
        if bundle is None:
            continue
        edge = validate_resolution(catalog, bundle, result)
        if edge is None:
            continue
        built.append(edge)
        settled.add(key)
    return built


def resolve_bundles(
    catalog: CatalogSnapshot,
    bundles: list[ResolutionBundle],
    *,
    llm: Any | None = None,
) -> tuple[list[JoinEdge], list[SemanticJoinResult]]:
    if not bundles:
        return [], []
    model = llm or get_luna()
    prompt = render_batch_prompt(bundles)
    response = model.invoke(
        [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ]
    )
    results = parse_batch_response(_message_text(response))
    edges = edges_from_results(catalog, bundles, results)
    return edges, results


def resolve_unsettled_semantic(
    catalog: CatalogSnapshot,
    edges: list[JoinEdge],
    bundles: list[ResolutionBundle],
    *,
    batch_size: int = 10,
    llm: Any | None = None,
) -> list[JoinEdge]:
    """Resolve bundles in batches and return validated semantic edges."""
    if not bundles:
        return []
    model = llm or get_luna()
    settled = {(edge.left_table, edge.left_columns[0]) for edge in edges if edge.left_columns}
    semantic_edges: list[JoinEdge] = []
    for start in range(0, len(bundles), batch_size):
        batch = bundles[start : start + batch_size]
        batch_edges, _results = resolve_bundles(catalog, batch, llm=model)
        for edge in batch_edges:
            key = (edge.left_table, edge.left_columns[0])
            if key in settled:
                continue
            semantic_edges.append(edge)
            settled.add(key)
    return semantic_edges
