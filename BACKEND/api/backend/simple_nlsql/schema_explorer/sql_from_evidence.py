"""Generate SQL from explorer evidence only — no tools (Phase 4 preview)."""

from __future__ import annotations

import re

from pydantic import BaseModel, ConfigDict, Field

from nlsql.agent_core.reasoning import ainvoke_with_reasoning_stream
from services.llm_provider import get_llm_reasoning
from simple_nlsql import settings as simple_nlsql_settings
from simple_nlsql.schema_explorer.candidate_grains import CandidateGrain, MAX_CANDIDATE_GRAINS
from simple_nlsql.schema_explorer.contracts import (
    format_relationship_edge_label,
    ExplorerResult,
    GroundedSchemaEvidence,
    ObservedColumn,
    ObservedTable,
    RelationshipCandidate,
)
from simple_nlsql.schema_explorer.grain_structure import format_structural_grain_section
from simple_nlsql.schema_explorer.join_retry_hints import join_guardrail_retry_hints
from simple_nlsql.schema_explorer.snapshot.parse_create import parse_create_table

_MAX_OBSERVED_TABLES = 15  # ExplorerBudgets.max_observed_tables
_MAX_MINI_DDL_COLUMNS = 500

_BLOB_LONGTEXT_RE = re.compile(
    r"\b(?:blob|longtext|mediumtext|tinytext|text)\b",
    re.IGNORECASE,
)
_DEFAULT_CLAUSE_RE = re.compile(r"\s+DEFAULT\s+.+$", re.IGNORECASE | re.DOTALL)
_ENUM_TYPE_RE = re.compile(r"^enum\((.+)\)$", re.IGNORECASE)
_INDEX_LINE_RE = re.compile(
    r"^\s*(?:UNIQUE\s+)?(?:KEY|INDEX)\s+",
    re.IGNORECASE,
)

_DANGLING_SUFFIXES = ("_fk", "_id", "_key")
_LIFECYCLE_COLUMN_HINTS = frozenset(
    {
        "deleted_at",
        "deleted_on",
        "is_deleted",
        "is_cancelled",
        "is_canceled",
        "status",
        "is_active",
        "active",
        "enabled",
        "disabled",
        "void",
    }
)
_MEASURE_NAME_TOKENS = frozenset(
    {
        "total",
        "amount",
        "quantity",
        "qty",
        "count",
        "revenue",
        "sales",
        "profit",
        "margin",
        "gp",
        "gross",
        "subtotal",
        "price",
        "cost",
    }
)

_SQL_FROM_EVIDENCE_SYSTEM = """You write read-only SQL from an evidence pack produced by a schema explorer.

Output contract:
1. Read the hypothesis menu, structured intent, and mini-DDL.
2. Fill hypothesis first — pick fact_table + metric_column from read DDL only.
3. Write sql that implements exactly that hypothesis.
4. Use assumptions for label columns, soft-delete, and time bounds — not for
   contradicting the hypothesis.

Grain selection (before SQL):
1. From the hypothesis menu and read mini-DDL, identify 2–3 competing
   (fact_table, metric_column) paths that could answer the question.
2. Pick the path where:
   - the fact table holds rows at the grain the question asks about
   - the metric column name/type/comment best matches the asked measure
   - join edges are evidenced in read DDL or join candidates (fewest hops wins)
3. List rejected paths in hypothesis.rejected_alternatives with schema evidence.
4. Do not prefer a table because of its English name alone — use column types,
   comments, FK structure, and row grain visible in CREATE blocks.
5. Do not build multi-hop chains through tables unless each hop is in join
   candidates or dangling-key evidence.
6. Header vs line: use parent table for entity-level counts; use line tables
   (*_items, *_lines, *_details, *_entries) only when the question asks for
   line/item detail or no parent metric exists.
7. If a hypothesis from the menu fits, adopt it; explain in join_strategy if
   you deviate.
8. When retry_same_grain is indicated, keep the locked fact_table and
   metric_column; repair joins and filters only.

SQL rules:
1. Use ONLY tables and columns present in the mini-DDL. Do not invent names.
2. Join candidates are name/type guesses. Do not treat them as proven grain.
3. Prefer computing SUM/COUNT/AVG from operational amount/qty/count columns over
   pre-aggregated or cached columns (names suggesting rank, ttm, cached, snapshot,
   rollup, score) when both appear in the mini-DDL. If only a cached column exists,
   use it and say so in assumptions.
4. Unread candidates are not in the mini-DDL — do not reference them. If the answer
   likely needs one, say so in assumptions.
5. Lifecycle and status filters (apply only when those columns appear on a table
   you use in FROM/JOIN):
   - Soft delete: nullable delete/tombstone timestamps or flags
     (e.g. deleted_at, deleted_on, is_deleted) → exclude deleted rows.
   - Record status enums/strings: when values clearly mean inactive/closed/cancelled,
     exclude them if the question implies active/current records — unless the
     question names that state.
   - Active flags (is_active, active, enabled, disabled, is_cancelled, …):
     prefer the value that means "still in force" for operational metrics.
   Do not invent filters for columns that are not in the mini-DDL.
6. If a read table is marked polymorphic (module/module_id or type+id),
   do not join module_id as if it were a typed entity fk.
   Prefer a read line table that has a direct item fk and a qty/quantity column
   when both were read. Name the rejected table in assumptions.
7. Satellite / budget worksheets: do not SUM/AVG from *_details, *_items,
   *_lines, or tables whose names suggest budget, plan, forecast, quota, or
   target for an actual/total company-wide KPI unless the question explicitly
   names budget, plan, forecast, line, or qty/sold/units. Prefer the production
   header table when both are read.
8. Dimension display labels: when grouping or ranking by a person, org, or product
   and multiple label columns exist (display_name, name, title, label, description),
   prefer the most human-readable non-empty column; combine first/last name only
   when no single display column exists. State the choice in assumptions if ambiguous.
9. Time: use a date/timestamp column that matches the question intent (trend,
   period, as-of today, same period last year). Prefer columns whose names suggest
   business/reporting dates over created_at/updated_at when both exist and the
   question is about reporting periods. Apply bounds only when the question implies
   a window; write dialect-correct date logic for the given dialect.
10. Write dialect-correct read-only SELECT only. Return SQL in the sql field (no fences).
11. Aggregates: wrap SUM(...) and AVG(...) with COALESCE(..., 0) (or dialect equivalent)
    so empty groups return zero, not NULL.
12. Counting parents from children: when the question counts parent entities but you
    query from a child/line table, use COUNT(DISTINCT parent_fk) or query FROM the
    parent. Do not COUNT(*) on child rows unless the question asks for child-row counts.
13. One-to-many joins: when a parent joins to children, stats, logs, or role tables
    that can have multiple rows per parent, aggregate and GROUP BY the parent key
    before ORDER BY / LIMIT for rankings or totals.
14. Paraphrase matching: when the question names a fee, status, queue, or type in
    plain English, prefer the column whose COMMENT, enum values, or name best matches
    that paraphrase (including abbreviations). Put the English→column mapping in assumptions.
15. Actual vs expected / budget: when the question contrasts actual/realized vs
    expected/estimated/forecast measures and both column families exist in the
    mini-DDL, do not mix them. Prefer columns whose names contain actual, realized,
    or gp over names containing estimated, budget, forecast, plan, proforma, or target
    when both families exist.
16. Mixed-grain / multi-metric queries: when the question combines measures defined at
    different grains (detail/line vs header/event vs entity rollup), compute each
    measure in its own CTE at the grain where that measure lives. When entity A reaches
    metric B through an intermediate bridge key K (A→K is one-to-many), build DISTINCT
    or GROUP BY (entity_key, K) before joining B — never join the finest fact table
    directly to B and dedupe with DISTINCT afterward. Join aggregated CTEs only on
    shared rollup keys (entity, period, etc.). Prefer aggregate-then-join over
    join-then-deduplicate.
17. Approved join topology: the evidence pack lists enforced join paths. Every explicit
    physical JOIN must use one of those table pairs — not a shortcut edge. When a CTE
    or subquery derives from table A and you need columns from table C, route through
    the hub table B from the approved list (A↔B and B↔C). Never ON-join CTE(A) directly
    to C on a bridge key, even when the key column names match.
"""


class MeasureHypothesis(BaseModel):
    # OpenAI Responses strict JSON schema requires additionalProperties=false.
    model_config = ConfigDict(extra="forbid")

    grain_id: str = Field(
        description="grain id from the hypothesis menu, or custom if none fit"
    )
    fact_table: str
    metric_column: str
    dimension_entity: str = Field(
        description="plain English dimension from structured intent"
    )
    join_strategy: str = Field(
        description="which read tables + FK columns; 1–3 sentences"
    )
    rejected_alternatives: list[str] = Field(
        default_factory=list,
        description="contrastive: why other paths were not chosen",
    )


class SQLFromEvidenceOutput(BaseModel):
    # OpenAI Responses strict JSON schema requires additionalProperties=false.
    model_config = ConfigDict(extra="forbid")

    hypothesis: MeasureHypothesis
    sql: str = Field(description="Read-only SELECT query")
    assumptions: list[str] = Field(
        default_factory=list,
        description="presentation choices only (labels, soft-delete, time)",
    )


def sql_from_evidence_system_prompt() -> str:
    """System prompt for SQL-from-evidence (exported for isolation tests)."""
    return _SQL_FROM_EVIDENCE_SYSTEM


def _path_tables(result: ExplorerResult) -> set[str]:
    tables: set[str] = set()
    for edge in result.canonical_path:
        tables.add(edge.left_table)
        tables.add(edge.right_table)
    return tables


def _pack_catalog_tables(result: ExplorerResult) -> dict[str, ObservedTable]:
    """Mini-DDL tables for the SQL pack; keep all read tables."""
    catalog = dict(result.observed_catalog)

    cap = _MAX_OBSERVED_TABLES
    if len(catalog) <= cap:
        return catalog
    preferred = _path_tables(result)
    kept: dict[str, ObservedTable] = {}
    for name in sorted(preferred):
        if name in catalog and len(kept) < cap:
            kept[name] = catalog[name]
    for name in sorted(catalog):
        if name not in kept and len(kept) < cap:
            kept[name] = catalog[name]
    return kept


def _join_candidate_edges(result: ExplorerResult) -> list[RelationshipCandidate]:
    """All non-rejected relationships — not limited to canonical_path."""
    return [rel for rel in result.relationships if rel.status != "rejected"]


def _relationship_pack_label(rel: RelationshipCandidate) -> str:
    if rel.authority == "declared_fk" and rel.status == "validated":
        return "declared FK"
    if rel.authority in {"suffix_pk_type", "role_comment", "model_hypothesis", "shared_business_key"}:
        return "name/type candidate"
    if rel.status == "untrusted":
        return "name/type candidate"
    return rel.status


def _format_edge_line(edge: RelationshipCandidate) -> str:
    return (
        f"- {format_relationship_edge_label(edge)} "
        f"({edge.authority}, {_relationship_pack_label(edge)})"
    )


def _format_approved_join_paths_section(result: ExplorerResult) -> list[str]:
    """Validated declared-FK edges enforced by join-topology validation."""
    edges = [
        rel
        for rel in _join_candidate_edges(result)
        if rel.status == "validated" and rel.authority == "declared_fk"
    ]
    if not edges:
        return []

    seen: set[tuple[str, str]] = set()
    lines = [
        "## Approved join paths (enforced — every explicit JOIN must match one of these edges)",
        "When a CTE derives from table A and you need table C, route A → hub B → C using "
        "these edges; never join CTE(A) directly to C on a bridge key.",
    ]
    for edge in edges:
        pair = tuple(sorted((edge.left_table, edge.right_table)))
        if pair in seen:
            continue
        seen.add(pair)
        left, right = pair
        lines.append(f"  - {left} ↔ {right}")
    lines.append("")
    return lines


def _coerce_grain(active_grain: CandidateGrain | dict | None) -> CandidateGrain | None:
    if active_grain is None:
        return None
    if isinstance(active_grain, CandidateGrain):
        return active_grain
    return CandidateGrain.model_validate(active_grain)


def _coerce_grain_list(
    grains: list[CandidateGrain | dict] | None,
) -> list[CandidateGrain]:
    if not grains:
        return []
    return [
        grain if isinstance(grain, CandidateGrain) else CandidateGrain.model_validate(grain)
        for grain in grains
    ]


def _format_structured_intent_section(structured_intent: dict | None) -> list[str]:
    if not structured_intent:
        return []
    lines = ["## Structured intent"]
    metric = structured_intent.get("metric")
    if metric is not None:
        lines.append(f"  metric: {metric}")
    dimensions = structured_intent.get("dimensions")
    if dimensions is not None:
        lines.append(f"  dimensions: {dimensions}")
    for key in ("output_preference", "time_range", "complexity"):
        value = structured_intent.get(key)
        if value is not None:
            lines.append(f"  {key}: {value}")
    lines.append("")
    return lines


def _format_join_chain(grain: CandidateGrain) -> str:
    if not grain.join_edges:
        return ""
    parts: list[str] = []
    for edge in grain.join_edges:
        parts.append(f"{edge.left_table}.{edge.left_column}")
        parts.append(f"{edge.right_table}.{edge.right_column}")
    if len(parts) <= 2:
        return " → ".join(parts)
    chain = [parts[0]]
    for index in range(1, len(parts), 2):
        chain.append(" → ".join(parts[index : index + 2]))
    return " → ".join(chain)


def _format_grain_line(grain: CandidateGrain) -> str:
    metric = grain.metric_column or "(none — use COUNT or best available)"
    dimension = grain.dimension_table or "(none)"
    joins = _format_join_chain(grain)
    line = (
        f"  {grain.grain_id}  score={grain.score}  "
        f"fact={grain.fact_table}.{metric}  dimension={dimension}"
    )
    if joins:
        line += f"\n       joins: {joins}"
    if grain.notes:
        line += f"\n       notes: {grain.notes}"
    return line


def _format_hypothesis_menu_section(
    candidate_grains: list[CandidateGrain | dict] | None,
) -> list[str]:
    grains = _coerce_grain_list(candidate_grains)
    if not grains:
        return []
    lines = [
        "## Measure hypotheses (from read catalog — pick ONE)",
    ]
    for grain in grains[:MAX_CANDIDATE_GRAINS]:
        lines.append(_format_grain_line(grain))
    lines.append("")
    return lines


def _format_tried_grains_section(tried_grains: list[dict] | None) -> list[str]:
    if not tried_grains:
        return []
    lines = ["## Already tried (do not repeat this fact+metric pair)"]
    for entry in tried_grains:
        if not isinstance(entry, dict):
            continue
        grain_id = str(entry.get("grain_id") or "").strip()
        fact_table = str(entry.get("fact_table") or "").strip()
        metric_column = str(entry.get("metric_column") or "").strip()
        rows_count = entry.get("rows_count")
        reason = str(entry.get("reason") or "").strip()
        metric = f"{fact_table}.{metric_column}" if metric_column else fact_table
        suffix_parts: list[str] = []
        if rows_count is not None:
            suffix_parts.append(f"{rows_count} rows")
        if reason:
            suffix_parts.append(reason)
        suffix = f" — {', '.join(suffix_parts)}" if suffix_parts else ""
        prefix = f"{grain_id}  " if grain_id else ""
        lines.append(f"  {prefix}{metric}{suffix}")
    lines.append("")
    return lines


def _format_locked_hypothesis_section(locked_hypothesis: dict | None) -> list[str]:
    if not locked_hypothesis:
        return []
    fact_table = str(locked_hypothesis.get("fact_table") or "").strip()
    metric_column = str(locked_hypothesis.get("metric_column") or "").strip()
    if not fact_table:
        return []
    lines = [
        "## Locked hypothesis (retry_same_grain — repair joins/filters only)",
        f"  fact_table={fact_table}",
        f"  metric_column={metric_column or '(none — use COUNT or best available)'}",
    ]
    grain_id = str(locked_hypothesis.get("grain_id") or "").strip()
    if grain_id:
        lines.append(f"  grain_id={grain_id}")
    join_strategy = str(locked_hypothesis.get("join_strategy") or "").strip()
    if join_strategy:
        lines.append(f"  join_strategy={join_strategy}")
    lines.append("")
    return lines


def _format_suggested_next_section(
    suggested_next: CandidateGrain | dict | None,
) -> list[str]:
    grain = _coerce_grain(suggested_next)
    if grain is None:
        return []
    metric = grain.metric_column or "(none)"
    lines = [
        "## Auditor note (hint only — not a requirement)",
        f"  Suggested next: {grain.grain_id} ({grain.fact_table}.{metric})",
        "",
    ]
    return lines


def _is_enum_type(data_type: str) -> bool:
    return bool(_ENUM_TYPE_RE.match(data_type.strip()))


def _is_measure_column(column_name: str) -> bool:
    lowered = column_name.lower()
    return any(token in lowered for token in _MEASURE_NAME_TOKENS)


def _is_fk_column(column_name: str) -> bool:
    lowered = column_name.lower()
    return any(lowered.endswith(suffix) for suffix in _DANGLING_SUFFIXES)


def _simplify_column_type(data_type: str) -> str:
    text = data_type.strip()
    if _BLOB_LONGTEXT_RE.search(text):
        text = _DEFAULT_CLAUSE_RE.sub("", text).strip()
    enum_match = _ENUM_TYPE_RE.match(text)
    if enum_match:
        return f"enum({enum_match.group(1)})"
    return text


def _table_columns(table: ObservedTable) -> list[ObservedColumn]:
    if table.columns:
        return list(table.columns)
    parsed = parse_create_table(table.create_ddl)
    if not parsed:
        return []
    return [
        ObservedColumn(
            name=col.name,
            data_type=col.data_type,
            nullable=col.nullable,
            comment=col.comment,
        )
        for col in parsed.columns
    ]


def _column_keep_priority(col: ObservedColumn, pk_set: set[str]) -> int:
    if col.name in pk_set:
        return 100
    name_lower = col.name.lower()
    if _is_fk_column(col.name):
        return 90
    if _is_enum_type(col.data_type):
        return 85
    if col.comment:
        return 80
    if _is_measure_column(name_lower):
        return 75
    if name_lower in _LIFECYCLE_COLUMN_HINTS:
        return 70
    return 10


def _select_columns_for_mini_ddl(table: ObservedTable) -> list[ObservedColumn]:
    columns = _table_columns(table)
    if len(columns) <= _MAX_MINI_DDL_COLUMNS:
        return columns

    pk_set = set(table.primary_key)
    selected_names = {name for name in pk_set}
    droppable = [col for col in columns if col.name not in selected_names]
    droppable.sort(key=lambda col: (_column_keep_priority(col, pk_set), col.name))
    while len(selected_names) + len(droppable) > _MAX_MINI_DDL_COLUMNS:
        droppable.pop(0)
    selected_names |= {col.name for col in droppable}
    return [col for col in columns if col.name in selected_names]


def _format_mini_ddl_column(col: ObservedColumn, *, is_pk: bool) -> str:
    type_text = _simplify_column_type(col.data_type)
    parts = [f"  `{col.name}` {type_text}"]
    if not col.nullable and "NOT NULL" not in type_text.upper():
        parts.append("NOT NULL")
    if col.comment:
        parts.append(f"COMMENT {col.comment!r}")
    if is_pk:
        parts.append("-- PK")
    return " ".join(parts)


def _fk_lines_for_table(
    table_name: str,
    join_edges: list[RelationshipCandidate],
) -> list[str]:
    lines: list[str] = []
    seen: set[tuple[str, str, str]] = set()
    for edge in join_edges:
        if edge.left_table != table_name:
            continue
        key = (edge.left_column, edge.right_table, edge.right_column)
        if key in seen:
            continue
        seen.add(key)
        lines.append(
            "  "
            f"-- FK candidate: {edge.left_column} -> "
            f"{edge.right_table}.{edge.right_column} "
            f"({_relationship_pack_label(edge)})"
        )
    return lines


def _strip_index_lines_from_ddl(ddl: str) -> str:
    kept: list[str] = []
    for line in ddl.splitlines():
        stripped = line.strip()
        if stripped and _INDEX_LINE_RE.match(stripped):
            continue
        kept.append(line)
    return "\n".join(kept).strip()


def _render_table_mini_ddl(
    table: ObservedTable,
    *,
    join_edges: list[RelationshipCandidate],
) -> str:
    columns = _select_columns_for_mini_ddl(table)
    if not columns:
        return _strip_index_lines_from_ddl(table.create_ddl.strip())

    pk_set = set(table.primary_key)
    body_lines = [
        _format_mini_ddl_column(col, is_pk=col.name in pk_set) for col in columns
    ]
    body_lines.extend(_fk_lines_for_table(table.table, join_edges))

    lines = [f"CREATE TABLE `{table.table}` ("]
    lines.append(",\n".join(body_lines))
    lines.append(");")

    omitted = len(_table_columns(table)) - len(columns)
    if omitted > 0:
        lines.append(f"-- ... {omitted} low-priority columns omitted ...")
    return "\n".join(lines)


def _format_excluded_measures_section(
    excluded_measures: list[tuple[str, str]] | None,
) -> list[str]:
    if not excluded_measures:
        return []
    lines = [
        "## Excluded measures (already tried — do not use as the measure)",
    ]
    for fact_table, metric_column in excluded_measures:
        if metric_column:
            lines.append(f"  - {fact_table}.{metric_column}")
        else:
            lines.append(f"  - {fact_table}")
    lines.append("")
    return lines


def _format_grounded_evidence_section(evidence: GroundedSchemaEvidence) -> list[str]:
    lines = [
        "## Grounded schema evidence (explorer default — implement this first)",
        f"fact_table: {evidence.fact_table}",
        f"metric_column: {evidence.metric_column or '(row count)'}",
        f"aggregation: {evidence.aggregation_function}",
    ]
    if evidence.join_path:
        lines.append("join_path:")
        for path in evidence.join_path:
            lines.append(f"  - {path}")
    if evidence.dimension_columns:
        lines.append(f"dimensions: {', '.join(evidence.dimension_columns)}")
    if evidence.filters_observed:
        lines.append("filters_observed:")
        for filt in evidence.filters_observed:
            lines.append(f"  - {filt}")
    if evidence.evidence_reasoning:
        lines.append(f"reasoning: {evidence.evidence_reasoning}")
    lines.append("")
    return lines


def build_sql_pack(
    question: str,
    result: ExplorerResult,
    *,
    dialect: str = "mysql",
    candidate_grains: list[CandidateGrain | dict] | None = None,
    tried_grains: list[dict] | None = None,
    excluded_measures: list[tuple[str, str]] | None = None,
    structured_intent: dict | None = None,
    locked_hypothesis: dict | None = None,
    suggested_next_grain: CandidateGrain | dict | None = None,
) -> str:
    """Pretty-print the SQL pack sent to the LLM (no ToolMessages)."""
    lines = [
        f"Question: {question}",
        f"Dialect: {dialect}",
        f"Outcome: {result.outcome}",
        "",
    ]

    lines.extend(_format_structured_intent_section(structured_intent))
    if result.grounded_evidence is not None:
        lines.extend(_format_grounded_evidence_section(result.grounded_evidence))
    if locked_hypothesis:
        lines.extend(_format_locked_hypothesis_section(locked_hypothesis))
    else:
        lines.extend(_format_hypothesis_menu_section(candidate_grains))
    lines.extend(_format_tried_grains_section(tried_grains))
    lines.extend(_format_excluded_measures_section(excluded_measures))
    if suggested_next_grain is not None:
        lines.extend(_format_suggested_next_section(suggested_next_grain))

    lines.extend(_format_approved_join_paths_section(result))

    join_candidates = _join_candidate_edges(result)
    if join_candidates:
        lines.append("## Join candidates (supplemental — enforced list above)")
        for rel in join_candidates:
            lines.append(_format_edge_line(rel))
        lines.append("")

    if result.rejected_paths:
        lines.append("## Rejected paths")
        for path in result.rejected_paths:
            lines.append(f"- {path.reason}")
        lines.append("")

    if result.unread_candidates:
        lines.append("## Unread candidates (not in mini-DDL — do not use these names)")
        for table_name in result.unread_candidates:
            lines.append(f"- {table_name}")
        lines.append("")

    lines.extend(
        format_structural_grain_section(
            result.observed_catalog,
            result.dangling_keys,
            question,
            structured_intent=structured_intent,
        )
    )

    pack_catalog = _pack_catalog_tables(result)
    lines.append("## Tables read (mini-DDL)")
    if not pack_catalog:
        lines.append("- (no tables read)")
    for table_name, table in sorted(pack_catalog.items()):
        lines.append(f"\n### {table_name}")
        lines.append(f"PK: {', '.join(table.primary_key) or '(none)'}")
        table_edges = [
            rel
            for rel in join_candidates
            if rel.left_table == table_name or rel.right_table == table_name
        ]
        lines.append(_render_table_mini_ddl(table, join_edges=table_edges))
    lines.append("")

    return "\n".join(lines)


def _strip_markdown_sql(text: str) -> str:
    cleaned = text.strip()
    fence = re.search(r"```(?:sql)?\s*([\s\S]*?)```", cleaned, re.IGNORECASE)
    if fence:
        return fence.group(1).strip()
    return cleaned


async def generate_sql_from_evidence(
    question: str,
    result: ExplorerResult,
    *,
    dialect: str = "mysql",
    retry_hints: list[str] | None = None,
    candidate_grains: list[CandidateGrain | dict] | None = None,
    tried_grains: list[dict] | None = None,
    excluded_measures: list[tuple[str, str]] | None = None,
    structured_intent: dict | None = None,
    locked_hypothesis: dict | None = None,
    suggested_next_grain: CandidateGrain | dict | None = None,
    reflection_strategy: str = "",
) -> tuple[str | None, list[str], str, dict | None]:
    """Return (sql, assumptions, sql_pack, hypothesis_dict) or (None, [], pack, None)."""
    pack = build_sql_pack(
        question,
        result,
        dialect=dialect,
        candidate_grains=candidate_grains,
        tried_grains=tried_grains,
        excluded_measures=excluded_measures,
        structured_intent=structured_intent,
        locked_hypothesis=locked_hypothesis,
        suggested_next_grain=suggested_next_grain,
    )
    if result.outcome not in {"ready_for_sql"}:
        return None, [], pack, None

    if not result.observed_catalog:
        return None, [], pack, None

    user_parts = [f"Write SQL for this evidence pack:\n\n{pack}"]
    if reflection_strategy == "retry_same_grain":
        user_parts.append(
            "\n\nretry_same_grain: keep the locked fact_table and metric_column; "
            "repair joins and filters only. If the prior attempt timed out or inflated "
            "rows across grains, rewrite with separate per-metric CTEs at the correct "
            "grain, dedupe bridge keys before joining secondary metrics, and join "
            "aggregated CTEs on shared keys only (aggregate-then-join, not "
            "join-then-DISTINCT)."
        )
    if reflection_strategy == "retry_alt_grain":
        user_parts.append(
            "\n\nGrain switch retry: pick a fresh hypothesis from the remaining menu. "
            "Do not reuse excluded or already-tried fact+metric pairs. "
            "Do not add lifecycle/status filters beyond soft-delete unless the "
            "question names them."
        )
    if retry_hints:
        user_parts.append(
            "\n\nPrevious attempt issues (fix these):\n"
            + "\n".join(f"- {hint}" for hint in retry_hints if str(hint).strip())
        )
        join_hints = join_guardrail_retry_hints(retry_hints)
        if join_hints:
            user_parts.append(
                "\n\nJoin-topology retry:\n"
                + "\n".join(f"- {hint}" for hint in join_hints)
            )

    llm = get_llm_reasoning(effort="high")
    output: SQLFromEvidenceOutput = await ainvoke_with_reasoning_stream(
        llm,
        [
            {"role": "system", "content": _SQL_FROM_EVIDENCE_SYSTEM},
            {
                "role": "user",
                "content": "".join(user_parts),
            },
        ],
        SQLFromEvidenceOutput,
        node="sql_from_evidence",
        step="sql_generation",
        stream_reasoning=simple_nlsql_settings.SIMPLE_NLSQL_STREAM_REASONING,
    )
    sql = _strip_markdown_sql(output.sql)
    hypothesis = output.hypothesis.model_dump()
    return sql, list(output.assumptions), pack, hypothesis
