"""MERGE clerk: copy tool results into the evidence notebook (Phase 2)."""

from __future__ import annotations

import hashlib
import re
from typing import Iterable, Optional

from simple_nlsql.schema_explorer.contracts import (
    DanglingKeyFact,
    EvidenceNotebook,
    GroundedSchemaEvidence,
    Hypothesis,
    MergeResult,
    Observation,
    ObservedColumn,
    ObservedTable,
    ReadResponse,
    RejectedPath,
    RelationshipAuthority,
    RelationshipCandidate,
    SearchResponse,
    format_relationship_edge_label,
)
from simple_nlsql.schema_explorer.snapshot.parse_create import extract_indexes, parse_create_table

from simple_nlsql.schema_explorer.completeness import _METRIC_COLUMN_HINTS
from simple_nlsql.schema_explorer.inbound_tokens import inbound_search_tokens

_DANGLING_SUFFIXES = ("_fk", "_id", "_key")
_POLYMORPHIC_PAIRS = (
    ("module", "module_id"),
    ("entity_type", "entity_id"),
)
_POLYMORPHIC_SUFFIX = "_type"


def _digest_payload(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _column_ref(table: str, column: str | None) -> str:
    return f"{table}.{column}" if column else table


def _extract_dangling_stem(column: str) -> str | None:
    lowered = column.lower()
    for suffix in _DANGLING_SUFFIXES:
        if lowered.endswith(suffix) and len(column) > len(suffix):
            return column[: -len(suffix)].rstrip("_").lower()
    return None


def _is_polymorphic_pair(columns: list[str], left_col: str, right_col: str) -> bool:
    col_set = {name.lower() for name in columns}
    left_lower = left_col.lower()
    right_lower = right_col.lower()
    for type_col, id_col in _POLYMORPHIC_PAIRS:
        if {type_col, id_col}.issubset(col_set) and id_col in {left_lower, right_lower}:
            return True
    if left_lower.endswith(_POLYMORPHIC_SUFFIX) or right_lower.endswith(_POLYMORPHIC_SUFFIX):
        return True
    return False


def table_has_polymorphic_pair(column_names: list[str]) -> bool:
    """True when a read table carries a module/type + id polymorphic pair."""
    col_set = {name.lower() for name in column_names}
    for type_col, id_col in _POLYMORPHIC_PAIRS:
        if {type_col, id_col}.issubset(col_set):
            return True
    return False


def _polymorphic_scratchpad_line(column_names: list[str]) -> str | None:
    col_set = {name.lower() for name in column_names}
    for type_col, id_col in _POLYMORPHIC_PAIRS:
        if {type_col, id_col}.issubset(col_set):
            return (
                f"  polymorphic: {type_col} + {id_col} — not a normal FK; "
                "product/qty may live on the typed target"
            )
    return None


class MergeState:
    """Mutable notebook state updated after each tool result."""

    def __init__(self, snapshot_id: str) -> None:
        self.snapshot_id = snapshot_id
        self.observations: list[Observation] = []
        self.observed_catalog: dict[str, ObservedTable] = {}
        self.seen_tables: set[str] = set()
        self.seen_columns: set[str] = set()
        self.dangling_keys: dict[tuple[str, str], DanglingKeyFact] = {}
        self.hypotheses: list[Hypothesis] = []
        self.relationships: dict[str, RelationshipCandidate] = {}
        self.rejected_paths: list[RejectedPath] = []
        self.canonical_path: list[RelationshipCandidate] = []
        self._observation_ids: set[str] = set()
        self._prior_catalog_size = 0
        self._prior_observation_count = 0
        self._prior_relationship_keys: set[str] = set()
        self._prior_rejected_count = 0
        self._prior_seen_tables: set[str] = set()
        self._prior_seen_columns: set[str] = set()
        self.decision_summaries: list[str] = []
        self.parent_auto_reads = 0
        self.grounded_evidence: GroundedSchemaEvidence | None = None
        self.clarification_question: str | None = None

    def to_notebook(self, *, notebook_text: str = "") -> EvidenceNotebook:
        return EvidenceNotebook(
            snapshot_id=self.snapshot_id,
            observations=list(self.observations),
            observed_catalog=dict(self.observed_catalog),
            seen_tables=sorted(self.seen_tables),
            seen_columns=sorted(self.seen_columns),
            dangling_keys=list(self.dangling_keys.values()),
            hypotheses=list(self.hypotheses),
            relationships=list(self.relationships.values()),
            rejected_paths=list(self.rejected_paths),
            notebook_text=notebook_text or render_notebook_text(self),
        )

    def compute_information_gain(self) -> int:
        new_reads = len(self.observed_catalog) - self._prior_catalog_size
        current_rel_keys = {
            key
            for key, edge in self.relationships.items()
            if edge.status in {"validated", "untrusted"}
        }
        new_rels = len(current_rel_keys - self._prior_relationship_keys)
        new_tables = len(self.seen_tables - self._prior_seen_tables)
        new_columns = len(self.seen_columns - self._prior_seen_columns)
        gain = new_reads + new_rels + new_tables + new_columns
        self._prior_observation_count = len(self.observations)
        self._prior_catalog_size = len(self.observed_catalog)
        self._prior_relationship_keys = current_rel_keys
        self._prior_rejected_count = len(self.rejected_paths)
        self._prior_seen_tables = set(self.seen_tables)
        self._prior_seen_columns = set(self.seen_columns)
        return gain


_MAX_NOTEBOOK_COLUMNS = 80


def _enum_values(data_type: str) -> str | None:
    match = re.search(r"\benum\s*\(([^)]+)\)", data_type.strip(), re.IGNORECASE)
    if not match:
        return None
    return f"enum({match.group(1)})"


def _column_index_hints(
    column_name: str,
    indexes: list[tuple[str, list[str]]],
) -> str | None:
    for _index_name, columns in indexes:
        if column_name not in columns:
            continue
        if len(columns) >= 2:
            partners = [col for col in columns if col != column_name]
            if partners:
                return f"indexed with {', '.join(partners)}"
        return "indexed"
    return None


def _format_column_line(
    col: ObservedColumn,
    *,
    indexes: list[tuple[str, list[str]]],
) -> str:
    type_text = col.data_type.strip()
    if not col.nullable and "NOT NULL" not in type_text.upper():
        type_text = f"{type_text} NOT NULL"

    enum_text = _enum_values(col.data_type)
    if enum_text:
        type_text = enum_text

    line = f"    - {col.name} ({type_text})"
    index_hint = _column_index_hints(col.name, indexes)
    if index_hint:
        line += f" — {index_hint}"
    if col.comment:
        line += f" — comment: {col.comment!r}"
    return line


def render_notebook_text(state: MergeState | EvidenceNotebook) -> str:
    """Human-readable notebook summary for traces and SQL pack."""
    if isinstance(state, EvidenceNotebook):
        catalog = state.observed_catalog
        dangling = state.dangling_keys
        seen = state.seen_tables
    else:
        catalog = state.observed_catalog
        dangling = list(state.dangling_keys.values())
        seen = sorted(state.seen_tables)

    dangling_by_table: dict[str, list[DanglingKeyFact]] = {}
    for fact in dangling:
        dangling_by_table.setdefault(fact.table, []).append(fact)

    lines = ["# Evidence notebook", ""]
    if catalog:
        lines.append("## Read tables")
        for table_name, table in sorted(catalog.items()):
            pk = ", ".join(table.primary_key) or "(none)"
            lines.append(f"- {table_name} (PK: {pk})")
            lines.append(f"  evidence_id={table.evidence_id}")
            indexes = extract_indexes(table.create_ddl)
            columns = table.columns
            lines.append("  columns:")
            shown = columns[:_MAX_NOTEBOOK_COLUMNS]
            for col in shown:
                lines.append(_format_column_line(col, indexes=indexes))
            if len(columns) > _MAX_NOTEBOOK_COLUMNS:
                lines.append(f"    - +{len(columns) - _MAX_NOTEBOOK_COLUMNS} more")
            table_dangling = dangling_by_table.get(table_name, [])
            if table_dangling:
                dangling_bits = [
                    f"{fact.column} → stem {fact.stem!r}" for fact in table_dangling
                ]
                lines.append(f"  dangling keys: {', '.join(dangling_bits)}")
    if seen and not catalog:
        lines.append("## Seen (search only)")
        for table_name in sorted(seen):
            lines.append(f"- {table_name}")
    if dangling and not catalog:
        lines.append("")
        lines.append("## Dangling keys")
        for fact in dangling:
            lines.append(f"- {fact.table}.{fact.column} ({fact.data_type}) stem={fact.stem!r}")
    return "\n".join(lines).strip()


MAX_SCRATCHPAD_KEY_COLUMNS = 12

_STATUS_FILTER_NAMES = frozenset({"deleted_at", "is_cancelled", "status"})
_DATE_NAME_HINTS = frozenset({"date", "time", "month", "year"})


_NUMERIC_MEASURE_TYPES = frozenset({"decimal", "numeric", "float", "double", "real"})


def _scratchpad_column_priority(col: ObservedColumn) -> tuple[int, str]:
    name_lower = col.name.lower()
    type_lower = col.data_type.lower()
    priority = 50
    if _enum_values(col.data_type):
        priority = 3
    elif col.comment:
        priority = 2
    elif name_lower.endswith(_DANGLING_SUFFIXES):
        priority = 4
    elif any(token in type_lower for token in _NUMERIC_MEASURE_TYPES):
        priority = 5
    elif any(hint in name_lower for hint in _METRIC_COLUMN_HINTS):
        priority = 5
    elif any(token in type_lower for token in ("date", "timestamp", "datetime", "time")):
        priority = 6
    elif any(token in name_lower for token in _DATE_NAME_HINTS):
        priority = 6
    elif name_lower in _STATUS_FILTER_NAMES:
        priority = 7
    return priority, name_lower


def _select_scratchpad_columns(
    table: ObservedTable,
    *,
    max_columns: int = MAX_SCRATCHPAD_KEY_COLUMNS,
) -> list[ObservedColumn]:
    pk_set = set(table.primary_key)
    pk_cols = [col for col in table.columns if col.name in pk_set]
    other_cols = sorted(
        [col for col in table.columns if col.name not in pk_set],
        key=lambda col: (_scratchpad_column_priority(col), col.name),
    )
    selected = pk_cols + other_cols
    return selected[:max_columns]


def render_scratchpad_for_model(state: MergeState | EvidenceNotebook) -> str:
    """Compact TRACE memory: names, PK, key columns, dangling keys, joins."""
    if isinstance(state, EvidenceNotebook):
        catalog = state.observed_catalog
        dangling = state.dangling_keys
        relationships = state.relationships
        rejected = state.rejected_paths
    else:
        catalog = state.observed_catalog
        dangling = list(state.dangling_keys.values())
        relationships = list(state.relationships.values())
        rejected = state.rejected_paths

    dangling_by_table: dict[str, list[DanglingKeyFact]] = {}
    for fact in dangling:
        dangling_by_table.setdefault(fact.table, []).append(fact)

    lines: list[str] = []
    if catalog:
        lines.append("## Read tables")
        for table_name, table in sorted(catalog.items()):
            pk = ", ".join(table.primary_key) or "(none)"
            lines.append(f"- {table_name} (PK: {pk})")
            for col in _select_scratchpad_columns(table):
                type_text = col.data_type.strip()
                enum_text = _enum_values(col.data_type)
                if enum_text:
                    type_text = enum_text
                bit = f"  {col.name}: {type_text}"
                if col.comment:
                    bit += f" — {col.comment!r}"
                lines.append(bit)
            table_dangling = dangling_by_table.get(table_name, [])
            if table_dangling:
                dangling_bits = [
                    f"{fact.column} → stem {fact.stem!r}" for fact in table_dangling
                ]
                lines.append(f"  dangling: {', '.join(dangling_bits)}")
            polymorphic_line = _polymorphic_scratchpad_line([col.name for col in table.columns])
            if polymorphic_line:
                lines.append(polymorphic_line)
            if table.safe_value_hints:
                hint_bits = []
                for hint in table.safe_value_hints[:6]:
                    preview = ", ".join(hint.values[:4])
                    suffix = "…" if hint.has_more or len(hint.values) > 4 else ""
                    hint_bits.append(f"{hint.column}=[{preview}{suffix}]")
                lines.append(f"  safe values: {'; '.join(hint_bits)}")
            if table.primary_key:
                inbound = inbound_search_tokens(table_name, table.primary_key)
                if inbound:
                    lines.append(f"  inbound search tokens: {', '.join(inbound)}")

    if relationships:
        lines.append("")
        lines.append("## Join candidates")
        for edge in relationships[:20]:
            lines.append(
                f"- {format_relationship_edge_label(edge)} "
                f"({edge.status}/{edge.authority})"
            )

    if rejected:
        lines.append("")
        lines.append("## Rejected paths")
        for path in rejected:
            lines.append(f"- {path.reason}")

    return "\n".join(lines).strip() or "(no confirmed reads yet)"


def merge_decision_record(
    state: MergeState,
    *,
    highest_gap: str,
    thinking_summary: str,
    rejected_paths: list[str],
    open_questions: list[str],
    hypotheses: list[str],
) -> None:
    """MERGE model deliberation from record_decision (clerk — no validated joins)."""
    if thinking_summary.strip():
        summary = thinking_summary.strip()
        if highest_gap.strip():
            summary = f"[{highest_gap.strip()}] {summary}"
        state.decision_summaries.append(summary)

    for reason in rejected_paths:
        text = reason.strip()
        if text:
            state.rejected_paths.append(RejectedPath(reason=text, edge_keys=[]))

    hypothesis_models: list[Hypothesis] = []
    for claim in hypotheses:
        text = claim.strip()
        if not text:
            continue
        kind: str = "join" if "->" in text or " join " in text.lower() else "table_role"
        hypothesis_models.append(
            Hypothesis(
                claim=text,
                kind=kind,  # type: ignore[arg-type]
                confidence_by_model="medium",
                status="untrusted",
            )
        )
    if hypothesis_models:
        merge_hypotheses(state, hypothesis_models)

    for question in open_questions:
        text = question.strip()
        if text:
            state.decision_summaries.append(f"open: {text}")


def _append_observation(
    state: MergeState,
    *,
    evidence_id: str,
    kind: str,
    table: str | None,
    column: str | None,
    payload_digest: str,
) -> None:
    if evidence_id in state._observation_ids:
        return
    state._observation_ids.add(evidence_id)
    state.observations.append(
        Observation(
            evidence_id=evidence_id,
            kind=kind,  # type: ignore[arg-type]
            table=table,
            column=column,
            payload_digest=payload_digest,
            snapshot_id=state.snapshot_id,
        )
    )


def _upsert_search_observations(state: MergeState, response: SearchResponse) -> None:
    digest = _digest_payload(response.model_dump_json())
    for hit in response.hits:
        state.seen_tables.add(hit.table)
        if hit.column:
            state.seen_columns.add(_column_ref(hit.table, hit.column))
        _append_observation(
            state,
            evidence_id=hit.evidence_id,
            kind="search",
            table=hit.table,
            column=hit.column,
            payload_digest=digest,
        )


def _extract_dangling_keys(
    state: MergeState,
    *,
    table_name: str,
    columns: list[ObservedColumn],
    primary_key: list[str],
    evidence_id: str,
) -> None:
    pk_set = set(primary_key)
    for col in columns:
        if col.name in pk_set:
            continue
        stem = _extract_dangling_stem(col.name)
        if not stem:
            continue
        key = (table_name, col.name)
        state.dangling_keys[key] = DanglingKeyFact(
            table=table_name,
            column=col.name,
            stem=stem,
            data_type=col.data_type,
            evidence_id=evidence_id,
        )


_AUTHORITY_RANK: dict[RelationshipAuthority, int] = {
    "declared_fk": 100,
    "shared_business_key": 80,
    "bridge_composition": 70,
    "role_comment": 60,
    "suffix_pk_type": 50,
    "model_hypothesis": 10,
}


def _should_replace_relationship(
    existing: RelationshipCandidate | None,
    candidate: RelationshipCandidate,
) -> bool:
    if existing is None:
        return True
    existing_rank = _AUTHORITY_RANK.get(existing.authority, 0)
    candidate_rank = _AUTHORITY_RANK.get(candidate.authority, 0)
    if candidate_rank > existing_rank:
        return True
    if candidate_rank < existing_rank:
        return False
    return candidate.authority == "declared_fk"


def _upsert_relationship_candidate(
    state: MergeState,
    candidate: RelationshipCandidate,
) -> None:
    existing = state.relationships.get(candidate.edge_key)
    if _should_replace_relationship(existing, candidate):
        state.relationships[candidate.edge_key] = candidate


def _add_declared_fk_candidates(
    state: MergeState,
    *,
    table_name: str,
    create_ddl: str,
    evidence_id: str,
) -> None:
    parsed = parse_create_table(create_ddl)
    if not parsed:
        return
    for fk in parsed.foreign_keys:
        for local_col, remote_col in zip(fk.columns, fk.referenced_columns):
            candidate = RelationshipCandidate(
                left_table=table_name,
                left_column=local_col,
                right_table=fk.referenced_table,
                right_column=remote_col,
                authority="declared_fk",
                confidence="high",
                status="untrusted",
                reasons=["declared_fk_extracted"],
                evidence_ids=[evidence_id],
            )
            _upsert_relationship_candidate(state, candidate)


def _add_declared_fk_candidates_from_response(
    state: MergeState,
    response: ReadResponse,
) -> None:
    if response.relationships:
        for relationship in response.relationships:
            pairs = [list(pair) for pair in relationship.pairs if len(pair) == 2]
            if not pairs:
                continue
            local_col, remote_col = pairs[0][0], pairs[0][1]
            candidate = RelationshipCandidate(
                left_table=response.table,
                left_column=local_col,
                right_table=relationship.to_table,
                right_column=remote_col,
                authority=relationship.authority,
                confidence="high",
                status="untrusted",
                reasons=[f"declared_fk:{relationship.constraint}"],
                evidence_ids=[response.evidence_id],
                constraint=relationship.constraint,
                pairs=pairs,
            )
            _upsert_relationship_candidate(state, candidate)
        return
    if response.create_ddl:
        _add_declared_fk_candidates(
            state,
            table_name=response.table,
            create_ddl=response.create_ddl,
            evidence_id=response.evidence_id,
        )


def _add_suffix_candidates_from_dangling(
    state: MergeState,
    *,
    table_index: dict,
) -> None:
    """Seed suffix_pk_type candidates from dangling keys against the table index."""
    for fact in state.dangling_keys.values():
        if fact.table not in state.observed_catalog:
            continue
        for parent_name, entry in table_index.items():
            if parent_name == fact.table:
                continue
            if not stem_matches_table(fact.stem, parent_name):
                continue
            parent = state.observed_catalog.get(parent_name)
            if not parent or not parent.primary_key:
                continue
            parent_pk = parent.primary_key[0]
            candidate = RelationshipCandidate(
                left_table=fact.table,
                left_column=fact.column,
                right_table=parent_name,
                right_column=parent_pk,
                authority="suffix_pk_type",
                confidence="medium",
                status="untrusted",
                reasons=[f"dangling_key_stem:{fact.stem}"],
                evidence_ids=[fact.evidence_id, parent.evidence_id],
            )
            _upsert_relationship_candidate(state, candidate)


_DETAIL_SUFFIXES = frozenset({"items", "lines", "details", "entries"})


def _normalize_stem_token(token: str) -> str:
    lowered = token.lower().strip("_")
    if lowered.endswith("ies") and len(lowered) > 3:
        return lowered[:-3] + "y"
    if lowered.endswith("s") and len(lowered) > 3:
        return lowered[:-1]
    return lowered


def _compound_stem_matches(stem: str, tokens: list[str]) -> bool:
    """Match multi-part stems like job_item → oim_job_items (detail-suffix tables only)."""
    parts = [part for part in stem.lower().strip("_").split("_") if part]
    if len(parts) < 2 or len(tokens) < 2:
        return False
    if tokens[-1] not in _DETAIL_SUFFIXES:
        return False

    aligned = tokens[-len(parts) :]
    if len(aligned) != len(parts):
        return False
    return all(
        _normalize_stem_token(part) == _normalize_stem_token(token)
        for part, token in zip(parts, aligned)
    )


def stem_matches_table(stem: str, table_name: str) -> bool:
    """Schema-agnostic stem → table matching (token-based, no substring)."""
    stem = stem.lower().strip("_")
    bare = table_name.lower().strip("`")
    tokens = bare.split("_")
    table_core = tokens[-1] if tokens else bare

    if "_" in stem and _compound_stem_matches(stem, tokens):
        return True

    if bare in {stem, f"{stem}s"}:
        return True
    if tokens and tokens[-1] in {stem, f"{stem}s"}:
        return True
    if (
        len(tokens) >= 2
        and tokens[-2] == stem
        and tokens[-1] in _DETAIL_SUFFIXES
    ):
        return False
    if table_core in {stem, f"{stem}s"}:
        return True
    return False


def _parse_enum_literals(data_type: str) -> list[str]:
    match = re.match(r"^enum\((.+)\)$", data_type.strip(), re.IGNORECASE)
    if not match:
        return []
    return [
        value.strip().strip("'").strip('"')
        for value in match.group(1).split(",")
        if value.strip()
    ]


def _polymorphic_columns(column_names: list[str]) -> tuple[str, str] | None:
    col_set = {name.lower() for name in column_names}
    for type_col, id_col in _POLYMORPHIC_PAIRS:
        if {type_col, id_col}.issubset(col_set):
            type_name = next(name for name in column_names if name.lower() == type_col)
            id_name = next(name for name in column_names if name.lower() == id_col)
            return type_name, id_name
    return None


def _add_polymorphic_typed_candidates(state: MergeState) -> None:
    """Seed module/type-specific join hints for polymorphic id columns."""
    for table_name, table in state.observed_catalog.items():
        column_names = [col.name for col in table.columns]
        pair = _polymorphic_columns(column_names)
        if pair is None:
            continue
        type_col, id_col = pair
        type_column = next(col for col in table.columns if col.name == type_col)
        for enum_value in _parse_enum_literals(type_column.data_type):
            for target_name, target in state.observed_catalog.items():
                if target_name == table_name or not target.primary_key:
                    continue
                if not stem_matches_table(enum_value, target_name):
                    continue
                candidate = RelationshipCandidate(
                    left_table=table_name,
                    left_column=id_col,
                    right_table=target_name,
                    right_column=target.primary_key[0],
                    authority="suffix_pk_type",
                    confidence="medium",
                    status="untrusted",
                    reasons=[f"polymorphic_typed:{enum_value}"],
                    evidence_ids=[table.evidence_id, target.evidence_id],
                    discriminator=enum_value,
                )
                existing = state.relationships.get(candidate.edge_key)
                if existing is None or existing.authority == "model_hypothesis":
                    state.relationships[candidate.edge_key] = candidate


def _upsert_read_observation(state: MergeState, response: ReadResponse, table_index: dict) -> None:
    digest_source = response.create_ddl or response.model_dump_json()
    digest = _digest_payload(digest_source)
    _append_observation(
        state,
        evidence_id=response.evidence_id,
        kind="read",
        table=response.table,
        column=None,
        payload_digest=digest,
    )
    state.seen_tables.add(response.table)

    lifecycle = str((table_index.get(response.table) or {}).get("lifecycle") or "production")
    columns = [
        ObservedColumn(
            name=col.name,
            data_type=col.data_type,
            nullable=col.nullable,
            comment=col.comment,
        )
        for col in response.columns
    ]
    state.observed_catalog[response.table] = ObservedTable(
        table=response.table,
        create_ddl=response.create_ddl,
        evidence_id=response.evidence_id,
        primary_key=list(response.primary_key),
        columns=columns,
        display_name=response.display_name,
        relationships=list(response.relationships),
        safe_value_hints=list(response.safe_value_hints),
        lifecycle=lifecycle,
    )
    for col in columns:
        state.seen_columns.add(_column_ref(response.table, col.name))

    _extract_dangling_keys(
        state,
        table_name=response.table,
        columns=columns,
        primary_key=list(response.primary_key),
        evidence_id=response.evidence_id,
    )
    _add_declared_fk_candidates_from_response(state, response)
    _add_suffix_candidates_from_dangling(state, table_index=table_index)
    _add_polymorphic_typed_candidates(state)


def merge_search_result(
    state: MergeState,
    response: SearchResponse,
) -> None:
    """Upsert search hits into the notebook."""
    if not response.ok:
        return
    _upsert_search_observations(state, response)


def merge_read_result(
    state: MergeState,
    response: ReadResponse,
    *,
    table_index: dict,
) -> None:
    """Upsert a read CREATE block and extract FK / dangling-key facts."""
    if not response.ok:
        return
    _upsert_read_observation(state, response, table_index)


def merge_hypotheses(
    state: MergeState,
    hypotheses: Iterable[Hypothesis],
) -> None:
    """Record model-proposed joins / filters separately from observations."""
    for hypothesis in hypotheses:
        if hypothesis.kind == "join" and hypothesis.left_table and hypothesis.right_table:
            candidate = RelationshipCandidate(
                left_table=hypothesis.left_table,
                left_column=hypothesis.left_column or "",
                right_table=hypothesis.right_table,
                right_column=hypothesis.right_column or "",
                authority="model_hypothesis",
                confidence=hypothesis.confidence_by_model,
                status="untrusted",
                reasons=["model_proposed"],
                evidence_ids=list(hypothesis.evidence_ids),
            )
            _upsert_relationship_candidate(state, candidate)
        state.hypotheses.append(hypothesis)


def _merge_streak_eligible(
    tool_name: str,
    response: SearchResponse | ReadResponse,
    *,
    information_gain: int,
) -> bool:
    """Whether a zero-gain tool turn should count toward the kill streak."""
    if not response.ok:
        return True
    if tool_name == "search_schema" and isinstance(response, SearchResponse):
        return not response.hits
    return information_gain <= 0


def merge_tool_result(
    state: MergeState,
    tool_name: str,
    response: SearchResponse | ReadResponse,
    *,
    table_index: dict | None = None,
    hypotheses: Optional[Iterable[Hypothesis]] = None,
) -> MergeResult:
    """Apply MERGE after a single tool call."""
    if tool_name == "search_schema" and isinstance(response, SearchResponse):
        merge_search_result(state, response)
    elif tool_name == "read_schema" and isinstance(response, ReadResponse):
        merge_read_result(state, response, table_index=table_index or {})
    if hypotheses:
        merge_hypotheses(state, hypotheses)

    gain = state.compute_information_gain()
    notebook = state.to_notebook()
    return MergeResult(
        notebook=notebook,
        information_gain=gain,
        streak_eligible=_merge_streak_eligible(tool_name, response, information_gain=gain),
    )


def new_merge_state(snapshot_id: str) -> MergeState:
    return MergeState(snapshot_id=snapshot_id)


def inject_table_index(
    state: MergeState,
    table_names: Iterable[str],
    *,
    table_index: dict | None = None,
) -> None:
    """Inject authorized table-name list as an index observation before the first LLM turn."""
    names = sorted({str(name) for name in table_names})
    digest = _digest_payload(",".join(names))
    evidence_id = f"index:{state.snapshot_id}:{digest}"
    _append_observation(
        state,
        evidence_id=evidence_id,
        kind="index",
        table=None,
        column=None,
        payload_digest=digest,
    )
    if table_index is not None:
        from simple_nlsql.schema_explorer.index_message import _table_index_contains

        index_check = _table_index_contains
    else:
        index_check = None

    for name in names:
        if index_check is None or index_check(table_index, name):
            state.seen_tables.add(name)
