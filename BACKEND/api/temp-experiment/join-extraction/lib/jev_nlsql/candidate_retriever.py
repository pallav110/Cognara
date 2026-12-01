"""Build per-table.column resolution bundles for Layer 2 semantic join resolver.

One bundle per ``(source_table, source_column)`` — never grouped by column name alone.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import asdict, dataclass
from typing import Any

from jev_nlsql.fk_noun_phrase import classify_column
from jev_nlsql.identifiers import discover_namespace_tokens, has_structural_token, stem_tokens
from jev_nlsql.join_discovery_agent import UnsettledColumn, list_unsettled_columns
from jev_nlsql.schema_ranker import _candidates_for
from jev_nlsql.types import CatalogSnapshot, JoinEdge

_SAMPLE_COL_LIMIT = 8
_MAX_PARENT_CANDIDATES = 10


@dataclass(frozen=True)
class ParentCandidate:
    table: str
    pk_column: str
    kind: str
    residual: int
    sample_columns: tuple[str, ...]


@dataclass(frozen=True)
class SettledSiblingJoin:
    column: str
    parent_table: str
    parent_column: str


@dataclass(frozen=True)
class ResolutionBundle:
    source_table: str
    source_column: str
    type_family: str
    comment: str
    sibling_columns: tuple[str, ...]
    settled_sibling_joins: tuple[SettledSiblingJoin, ...]
    candidate_parents: tuple[ParentCandidate, ...]

    def label(self) -> str:
        return f"{self.source_table}.{self.source_column}"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _sample_non_pk_columns(table, limit: int = _SAMPLE_COL_LIMIT) -> tuple[str, ...]:
    pk_cols = set(table.primary_key)
    names = [
        name
        for name, col in table.columns.items()
        if name not in pk_cols and not col.is_pk
    ]
    return tuple(names[:limit])


def _sibling_columns(catalog: CatalogSnapshot, table_name: str, exclude: str) -> tuple[str, ...]:
    table = catalog.tables[table_name]
    pk_cols = set(table.primary_key)
    siblings = [
        col_name
        for col_name, column in table.columns.items()
        if col_name != exclude
        and col_name not in pk_cols
        and not column.is_pk
        and column.type_family != "bool"
        and has_structural_token(col_name)
    ]
    return tuple(sorted(siblings))


def _settled_sibling_joins(
    edges: list[JoinEdge],
    table_name: str,
    sibling_columns: tuple[str, ...],
) -> tuple[SettledSiblingJoin, ...]:
    sibling_set = set(sibling_columns)
    rows: list[SettledSiblingJoin] = []
    for edge in edges:
        if edge.left_table != table_name or not edge.left_columns:
            continue
        col = edge.left_columns[0]
        if col not in sibling_set:
            continue
        rows.append(
            SettledSiblingJoin(
                column=col,
                parent_table=edge.right_table,
                parent_column=edge.right_columns[0],
            )
        )
    return tuple(sorted(rows, key=lambda item: item.column))


def _pk_index(catalog: CatalogSnapshot) -> list[tuple[str, str]]:
    return [
        (name, table.primary_key[0])
        for name, table in catalog.tables.items()
        if len(table.primary_key) == 1 and table.primary_key[0] in table.columns
    ]


def build_bundle(
    catalog: CatalogSnapshot,
    edges: list[JoinEdge],
    unsettled: UnsettledColumn,
    *,
    pk_index: list[tuple[str, str]] | None = None,
    namespaces: frozenset[str] | None = None,
    in_degree: Counter[str] | None = None,
) -> ResolutionBundle | None:
    """Build a single resolution bundle for one unsettled column."""
    if pk_index is None:
        pk_index = _pk_index(catalog)
    if namespaces is None:
        namespaces = discover_namespace_tokens(
            catalog.tables,
            (column_name for table in catalog.tables.values() for column_name in table.columns),
        )
    if in_degree is None:
        in_degree = Counter(edge.right_table for edge in edges)

    candidates = _candidates_for(
        unsettled.column,
        unsettled.type_family,
        pk_index,
        catalog,
        namespaces,
        in_degree,
    )
    if not candidates:
        return None

    siblings = _sibling_columns(catalog, unsettled.table, unsettled.column)
    parent_rows: list[ParentCandidate] = []
    for candidate in candidates[:_MAX_PARENT_CANDIDATES]:
        parent_table = catalog.tables.get(candidate.table)
        if parent_table is None:
            continue
        kind = "hub" if candidate.residual >= 50 else "name"
        parent_rows.append(
            ParentCandidate(
                table=candidate.table,
                pk_column=candidate.pk_column,
                kind=kind,
                residual=candidate.residual,
                sample_columns=_sample_non_pk_columns(parent_table),
            )
        )
    if not parent_rows:
        return None

    return ResolutionBundle(
        source_table=unsettled.table,
        source_column=unsettled.column,
        type_family=unsettled.type_family,
        comment=unsettled.comment,
        sibling_columns=siblings,
        settled_sibling_joins=_settled_sibling_joins(edges, unsettled.table, siblings),
        candidate_parents=tuple(parent_rows),
    )


# Generic role/modifier vocabulary — column *stems*, not table names.
_ROLE_STEMS = frozenset(
    {
        "sales",
        "rep",
        "leader",
        "team",
        "manager",
        "owner",
        "assignee",
        "handler",
        "bill",
        "ship",
        "billing",
        "shipping",
        "advisor",
        "purchasing",
        "coordinator",
        "supervisor",
        "approver",
        "reviewer",
    }
)
# Signals for people/party/user entity tables — inferred from names in the catalog bundle.
_PEOPLE_SIGNAL_STEMS = frozenset(
    {
        "email",
        "name",
        "display",
        "first",
        "last",
        "username",
        "phone",
        "person",
        "people",
        "employee",
        "staff",
        "user",
        "member",
        "party",
        "account",
        "contact",
    }
)
_MIN_PEOPLE_HUB_SIGNALS = 2


def _parent_signal_tokens(parent: ParentCandidate) -> set[str]:
    tokens = set(stem_tokens(parent.table))
    for column_name in parent.sample_columns:
        tokens.update(stem_tokens(column_name))
    return tokens


def people_hub_score(parent: ParentCandidate) -> int:
    """Count people/user/party signals in a candidate parent's table + sample columns."""
    return len(_parent_signal_tokens(parent) & _PEOPLE_SIGNAL_STEMS)


def _has_people_hub_candidate(bundle: ResolutionBundle) -> bool:
    return any(people_hub_score(parent) >= _MIN_PEOPLE_HUB_SIGNALS for parent in bundle.candidate_parents)


def _role_fk_needs_semantic(bundle: ResolutionBundle) -> bool:
    """Role/modifier FK columns that may resolve to a people hub from the candidate list."""
    if not (set(stem_tokens(bundle.source_column)) & _ROLE_STEMS):
        return False
    if _has_people_hub_candidate(bundle):
        return True
    sibling_parents = {join.parent_table for join in bundle.settled_sibling_joins}
    hub_tables = {parent.table for parent in bundle.candidate_parents if parent.kind == "hub"}
    return bool(sibling_parents & hub_tables)


def worth_semantic_resolution(bundle: ResolutionBundle) -> bool:
    """True when Layer 2 should run — entity ties only, never role or attribute columns."""
    parents = bundle.candidate_parents
    if not parents:
        return False

    col_class = classify_column(bundle.source_column)
    if col_class in {"role", "attribute"}:
        return False

    name_parents = [parent for parent in parents if parent.kind == "name"]
    if len(name_parents) < 2:
        return False
    if len(parents) > 3:
        return False

    best_residual = name_parents[0].residual
    tied_at_best = [parent for parent in name_parents if parent.residual == best_residual]
    return len(tied_at_best) >= 2


def build_bundles(
    catalog: CatalogSnapshot,
    edges: list[JoinEdge],
    *,
    limit: int | None = None,
    target_columns: set[str] | None = None,
    semantic_only: bool = False,
) -> list[ResolutionBundle]:
    """Build resolution bundles for all unsettled columns after Layer 1."""
    settled = {(edge.left_table, edge.left_columns[0]) for edge in edges if edge.left_columns}
    unsettled_list = list_unsettled_columns(catalog, settled, limit=limit or 10_000)
    if target_columns:
        unsettled_list = [col for col in unsettled_list if col.label() in target_columns]

    pk_index = _pk_index(catalog)
    namespaces = discover_namespace_tokens(
        catalog.tables,
        (column_name for table in catalog.tables.values() for column_name in table.columns),
    )
    in_degree = Counter(edge.right_table for edge in edges)

    bundles: list[ResolutionBundle] = []
    for unsettled in unsettled_list:
        bundle = build_bundle(
            catalog,
            edges,
            unsettled,
            pk_index=pk_index,
            namespaces=namespaces,
            in_degree=in_degree,
        )
        if bundle is None:
            continue
        if semantic_only and not worth_semantic_resolution(bundle):
            continue
        bundles.append(bundle)
    return bundles


def format_bundle(bundle: ResolutionBundle, *, indent: int = 2) -> str:
    return json.dumps(bundle.to_dict(), indent=indent)


def format_bundles(bundles: list[ResolutionBundle], *, indent: int = 2) -> str:
    payload = [bundle.to_dict() for bundle in bundles]
    return json.dumps(payload, indent=indent)
