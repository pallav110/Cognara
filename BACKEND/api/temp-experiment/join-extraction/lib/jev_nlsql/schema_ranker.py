"""Rank unresolved reference columns with GPT-5.6 Luna.

The model only chooses an index into a candidate list built from the catalog.
A choice outside that list is discarded. Luna never adds a table or column.
"""

from __future__ import annotations

import json
import os
import re
from collections import Counter, defaultdict
from dataclasses import dataclass

from jev_nlsql.identifiers import (
    discover_namespace_tokens,
    effective_table_stems,
    has_structural_token,
    stem_affinity_and_residual,
    stem_tokens,
    table_initials,
)
from jev_nlsql.types import CatalogSnapshot, JoinEdge

_JSON_OBJECT_RE = re.compile(r"\{.*\}", re.DOTALL)
_MAX_CANDIDATES = 12
_BATCH_SIZE = 20


@dataclass(frozen=True)
class RankCandidate:
    table: str
    pk_column: str
    residual: int


@dataclass(frozen=True)
class RankQuery:
    column_name: str
    type_family: str
    comments: tuple[str, ...]
    table_count: int
    candidates: tuple[RankCandidate, ...]

    def key(self) -> str:
        return f"{self.column_name}|{self.type_family}"


def _loose_affinity_residual(column_stems: list[str], table_stems: list[str]) -> tuple[float, int]:
    from jev_nlsql.identifiers import stem_affinity_and_residual_loose

    return stem_affinity_and_residual_loose(column_stems, table_stems)


def build_rank_queries(catalog: CatalogSnapshot, edges: list[JoinEdge]) -> list[RankQuery]:
    namespaces = discover_namespace_tokens(
        catalog.tables,
        (column_name for table in catalog.tables.values() for column_name in table.columns),
    )
    pk_index = [
        (name, table.primary_key[0])
        for name, table in catalog.tables.items()
        if len(table.primary_key) == 1 and table.primary_key[0] in table.columns
    ]
    in_degree: Counter[str] = Counter(edge.right_table for edge in edges)
    settled = {(edge.left_table, edge.left_columns[0]) for edge in edges if edge.left_columns}

    grouped: dict[tuple[str, str], list[tuple[str, object]]] = defaultdict(list)
    for table_name, table in catalog.tables.items():
        pk_cols = set(table.primary_key)
        for col_name, column in table.columns.items():
            if col_name in pk_cols or column.is_pk or column.type_family == "bool":
                continue
            if (table_name, col_name) in settled:
                continue
            if not has_structural_token(col_name):
                continue
            grouped[(col_name, column.type_family)].append((table_name, column))

    queries: list[RankQuery] = []
    for (col_name, type_family), owners in sorted(grouped.items()):
        candidates = _candidates_for(
            col_name,
            type_family,
            pk_index,
            catalog,
            namespaces,
            in_degree,
        )
        if not candidates:
            continue
        comments = tuple(
            sorted({column.comment.strip() for _table_name, column in owners if column.comment.strip()})
        )[:3]
        queries.append(
            RankQuery(
                column_name=col_name,
                type_family=type_family,
                comments=comments,
                table_count=len(owners),
                candidates=tuple(candidates),
            )
        )
    return queries


def _candidates_for(
    col_name: str,
    type_family: str,
    pk_index: list[tuple[str, str]],
    catalog: CatalogSnapshot,
    namespaces: frozenset[str],
    in_degree: Counter[str],
) -> list[RankCandidate]:
    col_stems = stem_tokens(col_name)
    scored: list[tuple[int, int, str, str]] = []
    for table_name, pk_col in pk_index:
        pk_column = catalog.tables[table_name].columns.get(pk_col)
        if pk_column is None or pk_column.type_family != type_family:
            continue
        table_stems = effective_table_stems(table_name, namespaces)
        affinity, residual = _loose_affinity_residual(col_stems, table_stems)
        if affinity != 1.0:
            continue
        scored.append((residual, -in_degree[table_name], table_name, pk_col))

    if not scored and len(col_stems) == 1 and len(col_stems[0]) in {2, 3}:
        token = col_stems[0]
        for table_name, pk_col in pk_index:
            pk_column = catalog.tables[table_name].columns.get(pk_col)
            if pk_column is None or pk_column.type_family != type_family:
                continue
            if table_initials(table_name) == token:
                scored.append((0, -in_degree[table_name], table_name, pk_col))

    if len(col_stems) >= 2:
        last = [col_stems[-1]]
        for table_name, pk_col in pk_index:
            pk_column = catalog.tables[table_name].columns.get(pk_col)
            if pk_column is None or pk_column.type_family != type_family:
                continue
            affinity, residual = _loose_affinity_residual(
                last,
                effective_table_stems(table_name, namespaces),
            )
            if affinity == 1.0 and residual == 0:
                scored.append((0, -in_degree[table_name], table_name, pk_col))

    seen = {table for _residual, _degree, table, _pk in scored}
    for table_name, degree in in_degree.most_common(8):
        if table_name in seen:
            continue
        table = catalog.tables.get(table_name)
        if table is None or len(table.primary_key) != 1:
            continue
        pk_col = table.primary_key[0]
        pk_column = table.columns.get(pk_col)
        if pk_column is None or pk_column.type_family != type_family:
            continue
        scored.append((50, -degree, table_name, pk_col))
        seen.add(table_name)

    scored.sort()
    unique: list[RankCandidate] = []
    used: set[str] = set()
    for residual, _degree, table_name, pk_col in scored:
        if table_name in used:
            continue
        used.add(table_name)
        unique.append(RankCandidate(table=table_name, pk_column=pk_col, residual=residual))
        if len(unique) >= _MAX_CANDIDATES:
            break
    return unique


def known_name_patterns(edges: list[JoinEdge], limit: int = 20) -> list[tuple[str, str, int]]:
    grouped: dict[str, Counter[str]] = defaultdict(Counter)
    for edge in edges:
        if edge.evidence != "name" or not edge.left_columns:
            continue
        grouped[edge.left_columns[0]][edge.right_table] += 1
    patterns: list[tuple[str, str, int]] = []
    for column_name, parents in grouped.items():
        parent, count = parents.most_common(1)[0]
        if len(parents) == 1:
            patterns.append((column_name, parent, count))
    patterns.sort(key=lambda item: (-item[2], item[0]))
    return patterns[:limit]


def render_prompt(queries: list[RankQuery], patterns: list[tuple[str, str, int]]) -> str:
    lines = [
        "Map each reference column to the parent table whose primary key it stores.",
        "Reply with one JSON object and nothing else.",
        "Keys are the column names (the text before |). Values are the parent table name copied from that column's list, or null.",
        "Use null when no candidate is the parent. A missing join is better than a wrong one.",
        "A kind=name candidate that adds extra suffix tokens (log, item, detail, line) is usually not the parent.",
        "Among kind=name candidates, prefer the shortest table name that still names the entity.",
        "A kind=hub candidate is a table other foreign keys already point at.",
        "Modifier FK columns (multiple name tokens) often share the same parent as single-token entity FKs in the same table.",
        "",
        "Joins already decided in this database:",
    ]
    for column_name, parent, count in patterns:
        lines.append(f"- {column_name} -> {parent} ({count})")
    lines.append("")
    lines.append("Unresolved columns:")
    for query in queries:
        comment = "; ".join(query.comments) if query.comments else ""
        lines.append(
            f"{query.key()} type={query.type_family} tables={query.table_count} comment={comment}"
        )
        for index, candidate in enumerate(query.candidates):
            kind = "hub" if candidate.residual >= 50 else "name"
            lines.append(f"  {index} {candidate.table}.{candidate.pk_column} kind={kind}")
    return "\n".join(lines)


def parse_rank_response(text: str) -> dict[str, int | str | None]:
    match = _JSON_OBJECT_RE.search(text or "")
    if not match:
        return {}
    try:
        payload = json.loads(match.group(0))
    except json.JSONDecodeError:
        return {}
    if not isinstance(payload, dict):
        return {}
    parsed: dict[str, int | str | None] = {}
    for key, value in payload.items():
        if value is None:
            parsed[str(key)] = None
        elif isinstance(value, int) and not isinstance(value, bool):
            parsed[str(key)] = value
        elif isinstance(value, str):
            token = value.strip()
            parsed[str(key)] = int(token) if token.isdigit() else token
    return parsed


def _candidate_for(query: RankQuery, choice: int | str | None) -> RankCandidate | None:
    if choice is None:
        return None
    if isinstance(choice, int):
        if 0 <= choice < len(query.candidates):
            return query.candidates[choice]
        return None
    for candidate in query.candidates:
        if candidate.table == choice:
            return candidate
    return None


def edges_from_choices(
    catalog: CatalogSnapshot,
    edges: list[JoinEdge],
    queries: list[RankQuery],
    choices: dict[str, int | str | None],
) -> list[JoinEdge]:
    settled = {(edge.left_table, edge.left_columns[0]) for edge in edges if edge.left_columns}
    by_key = {query.key(): query for query in queries}
    built: list[JoinEdge] = []
    for table_name, table in catalog.tables.items():
        pk_cols = set(table.primary_key)
        for col_name, column in table.columns.items():
            if col_name in pk_cols or column.is_pk:
                continue
            if (table_name, col_name) in settled:
                continue
            query = by_key.get(f"{col_name}|{column.type_family}")
            if query is None:
                continue
            choice = choices.get(query.key())
            if choice is None and query.column_name in choices:
                choice = choices[query.column_name]
            candidate = _candidate_for(query, choice)
            if candidate is None:
                continue
            parent = catalog.tables.get(candidate.table)
            if parent is None or candidate.pk_column not in parent.columns:
                continue
            if parent.columns[candidate.pk_column].type_family != column.type_family:
                continue
            built.append(
                JoinEdge(
                    left_table=table_name,
                    left_columns=(col_name,),
                    right_table=candidate.table,
                    right_columns=(candidate.pk_column,),
                    evidence="ranked",
                    comment=column.comment or None,
                )
            )
    return built


def get_luna():
    from pathlib import Path

    from dotenv import dotenv_values
    from langchain_openai import ChatOpenAI

    try:
        from paths import ENV_FILE

        env_path = ENV_FILE
    except ImportError:
        repo_root = Path(__file__).resolve().parents[4]
        env_path = repo_root / "backend" / ".env"
    env = dotenv_values(str(env_path))
    api_key = env.get("OPENAI_API_KEY") or os.getenv("OPENAI_API_KEY")
    if not api_key:
        raise SystemExit("OPENAI_API_KEY not found. Set it in backend/.env.")
    return ChatOpenAI(
        model="gpt-5.6-luna",
        api_key=api_key,
        temperature=0,
        reasoning_effort="none",
        max_retries=2,
        timeout=180,
    )


def _message_text(response) -> str:
    content = response.content if hasattr(response, "content") else str(response)
    if isinstance(content, list):
        return "".join(
            block.get("text", "") if isinstance(block, dict) else str(block)
            for block in content
        )
    return str(content)


def _worth_ranking(query: RankQuery) -> bool:
    if not query.candidates:
        return False
    best = query.candidates[0].residual
    # Name, tie, and sibling-hub passes already handle residual 0/1.
    if best <= 1:
        return False
    # Only ask Luna for columns with no lexical signal left (hub-only candidates).
    return best >= 50 and query.table_count >= 5


def rank_unresolved_with_luna(catalog: CatalogSnapshot, edges: list[JoinEdge]) -> list[JoinEdge]:
    queries = [query for query in build_rank_queries(catalog, edges) if _worth_ranking(query)]
    if not queries:
        return []
    patterns = known_name_patterns(edges)
    llm = get_luna()
    choices: dict[str, int | None] = {}
    for start in range(0, len(queries), _BATCH_SIZE):
        batch = queries[start : start + _BATCH_SIZE]
        response = llm.invoke(render_prompt(batch, patterns))
        choices.update(parse_rank_response(_message_text(response)))
    return edges_from_choices(catalog, edges, queries, choices)
