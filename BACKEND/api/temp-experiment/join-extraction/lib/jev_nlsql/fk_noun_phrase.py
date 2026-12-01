"""Schema-agnostic FK resolution from column noun phrases (between Layer 1 and LLM).

Classifies structural columns by head token, discovers a person hub from column
signatures, and resolves entity / role / attribute heads with deterministic rules.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from typing import Literal

from jev_nlsql.identifiers import (
    effective_table_stems,
    lexical_token_match,
    stem_tokens,
)
from jev_nlsql.types import CatalogSnapshot, JoinEdge, Table, TypeFamily

ColumnClass = Literal["entity", "role", "attribute"]

ROLE_HEADS = frozenset(
    {
        "rep",
        "leader",
        "manager",
        "owner",
        "assignee",
        "csr",
        "advisor",
        "coordinator",
        "supervisor",
        "approver",
        "reviewer",
        "handler",
        "member",
    }
)

# Role heads that may resolve to the discovered person hub (rep/leader/manager lineage).
HUB_ROLE_HEADS = frozenset(
    {
        "rep",
        "leader",
        "manager",
        "owner",
        "supervisor",
        "assignee",
        "coordinator",
    }
)

ATTRIBUTE_HEADS = frozenset(
    {
        "color",
        "size",
        "status",
        "type",
        "priority",
        "level",
        "hex",
    }
)

PERSON_ENTITY_NOUNS = frozenset(
    {
        "contact",
        "user",
        "person",
        "employee",
        "party",
        "member",
    }
)

GENERIC_TABLE_SUFFIXES = frozenset(
    {
        "master",
        "main",
        "data",
        "info",
        "list",
        "lookup",
        "dim",
        "ref",
    }
)

_EMAIL_TOKENS = frozenset({"email"})
_PHONE_TOKENS = frozenset({"phone", "mobile", "cell", "telephone"})
_FIRST_NAME_TOKENS = frozenset({"first", "given", "fname"})
_LAST_NAME_TOKENS = frozenset({"last", "family", "surname", "lname"})


@dataclass(frozen=True)
class PkMatch:
    table: str
    pk_column: str


def column_head(column_name: str) -> str:
    stems = stem_tokens(column_name)
    return stems[-1] if stems else ""


def classify_column(column_name: str) -> ColumnClass:
    head = column_head(column_name)
    if head in ATTRIBUTE_HEADS:
        return "attribute"
    if head in ROLE_HEADS:
        return "role"
    return "entity"


def is_hub_role_column(column_name: str) -> bool:
    return column_head(column_name) in HUB_ROLE_HEADS


def _fold_plural(token: str) -> str:
    if len(token) > 4 and token.endswith("ies"):
        return token[:-3] + "y"
    if len(token) > 4 and token.endswith("es"):
        return token[:-2]
    if len(token) > 3 and token.endswith("s") and not token.endswith("ss"):
        return token[:-1]
    return token


def _head_matches_stem(head: str, stem: str) -> bool:
    if not head or not stem:
        return False
    return lexical_token_match(_fold_plural(head), _fold_plural(stem))


def person_table_signal_count(table: Table) -> int:
    """Independent person-like signals from non-key columns (need >= 2 to qualify)."""
    pk_cols = set(table.primary_key)
    has_email = False
    has_phone = False
    has_first = False
    has_last = False
    has_display_name = False

    for col_name, column in table.columns.items():
        if col_name in pk_cols or column.is_pk:
            continue
        stems = set(stem_tokens(col_name))
        if stems & _EMAIL_TOKENS:
            has_email = True
        if stems & _PHONE_TOKENS:
            has_phone = True
        if stems & _FIRST_NAME_TOKENS:
            has_first = True
        if stems & _LAST_NAME_TOKENS:
            has_last = True
        if "display" in stems and "name" in stems:
            has_display_name = True

    signals = 0
    if has_email:
        signals += 1
    if has_phone:
        signals += 1
    if has_display_name or (has_first and has_last):
        signals += 1
    return signals


def discover_person_hub(
    catalog: CatalogSnapshot,
    prior_edges: list[JoinEdge],
) -> str | None:
    """Return zero or one person hub table discovered from column signatures."""
    qualifying = [
        name
        for name, table in catalog.tables.items()
        if person_table_signal_count(table) >= 2
    ]
    if not qualifying:
        return None
    if len(qualifying) == 1:
        return qualifying[0]

    edge_counts: Counter[str] = Counter()
    for edge in prior_edges:
        if edge.right_table not in qualifying:
            continue
        head = column_head(edge.left_columns[0])
        if head in PERSON_ENTITY_NOUNS:
            edge_counts[edge.right_table] += 1

    if not edge_counts:
        return None

    ranked = edge_counts.most_common()
    top_table, top_count = ranked[0]
    second_count = ranked[1][1] if len(ranked) > 1 else 0
    if top_count - second_count <= 1:
        signal_ranked = sorted(
            qualifying,
            key=lambda name: (
                edge_counts.get(name, 0),
                person_table_signal_count(catalog.tables[name]),
            ),
            reverse=True,
        )
        best = signal_ranked[0]
        second = signal_ranked[1] if len(signal_ranked) > 1 else None
        if second is None:
            return best
        best_edges = edge_counts.get(best, 0)
        second_edges = edge_counts.get(second, 0)
        best_signals = person_table_signal_count(catalog.tables[best])
        second_signals = person_table_signal_count(catalog.tables[second])
        if best_edges == second_edges and best_signals == second_signals:
            return None
        if best_edges > second_edges or (
            best_edges == second_edges and best_signals > second_signals
        ):
            return best
        return None
    return top_table


def match_pk_stem(
    head: str,
    type_family: TypeFamily,
    pk_index: list[tuple[str, tuple[str, ...]]],
    catalog: CatalogSnapshot,
) -> PkMatch | None:
    """Matcher A: head equals another table's single-column PK stem (plural-folded)."""
    if not head:
        return None

    matches: list[PkMatch] = []
    for table_name, pk_columns in pk_index:
        pk_col = pk_columns[0]
        pk_column = catalog.tables[table_name].columns.get(pk_col)
        if pk_column is None or pk_column.type_family != type_family:
            continue
        pk_stems = stem_tokens(pk_col)
        if not pk_stems:
            continue
        pk_head = _fold_plural(pk_stems[-1])
        if _fold_plural(head) != pk_head:
            continue
        matches.append(PkMatch(table=table_name, pk_column=pk_col))

    if len(matches) != 1:
        return None
    return matches[0]


def match_generic_suffix(
    head: str,
    type_family: TypeFamily,
    pk_index: list[tuple[str, tuple[str, ...]]],
    catalog: CatalogSnapshot,
    namespaces: frozenset[str],
) -> PkMatch | None:
    """Matcher B: head matches a table stem; other stems are generic suffixes only."""
    if not head:
        return None

    matches: list[PkMatch] = []
    for table_name, pk_columns in pk_index:
        pk_col = pk_columns[0]
        pk_column = catalog.tables[table_name].columns.get(pk_col)
        if pk_column is None or pk_column.type_family != type_family:
            continue
        table_stems = effective_table_stems(table_name, namespaces)
        if not table_stems:
            continue

        head_hit = False
        ok = True
        for stem in table_stems:
            if _head_matches_stem(head, stem):
                head_hit = True
            elif stem not in GENERIC_TABLE_SUFFIXES:
                ok = False
                break
        if not head_hit or not ok:
            continue
        matches.append(PkMatch(table=table_name, pk_column=pk_col))

    if len(matches) != 1:
        return None
    return matches[0]


def entity_parent_from_matchers(
    *,
    column_name: str,
    type_family: TypeFamily,
    pk_index: list[tuple[str, tuple[str, ...]]],
    catalog: CatalogSnapshot,
    namespaces: frozenset[str],
    unique_residual_zero_parent: str | None,
) -> str | None:
    """Entity parent via matcher A, B, or existing Layer 1 residual-0 (C)."""
    head = column_head(column_name)
    pk_match = match_pk_stem(head, type_family, pk_index, catalog)
    if pk_match is not None:
        return pk_match.table
    suffix_match = match_generic_suffix(head, type_family, pk_index, catalog, namespaces)
    if suffix_match is not None:
        return suffix_match.table
    return unique_residual_zero_parent


def attribute_parent(
    *,
    column_name: str,
    type_family: TypeFamily,
    pk_index: list[tuple[str, tuple[str, ...]]],
    catalog: CatalogSnapshot,
) -> str | None:
    """Attribute columns accept matcher A only."""
    head = column_head(column_name)
    pk_match = match_pk_stem(head, type_family, pk_index, catalog)
    return pk_match.table if pk_match is not None else None


def _person_entity_siblings(table: Table) -> list[str]:
    pk_cols = set(table.primary_key)
    siblings: list[str] = []
    for col_name, column in table.columns.items():
        if col_name in pk_cols or column.is_pk or column.type_family == "bool":
            continue
        if column_head(col_name) in PERSON_ENTITY_NOUNS:
            siblings.append(col_name)
    return siblings


def role_sibling_evidence(
    *,
    child_table: str,
    person_hub: str,
    catalog: CatalogSnapshot,
    pk_index: list[tuple[str, tuple[str, ...]]],
    namespaces: frozenset[str],
    residual_zero_lookup: dict[tuple[str, str], str],
) -> bool:
    """Rule 1: same-table person sibling whose entity matcher selects the hub."""
    table = catalog.tables.get(child_table)
    if table is None:
        return False

    for sibling_col in _person_entity_siblings(table):
        sibling_column = table.columns.get(sibling_col)
        if sibling_column is None:
            continue
        parent = entity_parent_from_matchers(
            column_name=sibling_col,
            type_family=sibling_column.type_family,
            pk_index=pk_index,
            catalog=catalog,
            namespaces=namespaces,
            unique_residual_zero_parent=residual_zero_lookup.get((child_table, sibling_col)),
        )
        if parent == person_hub:
            return True
    return False


def role_consensus_parents(
    rule1_edges: list[JoinEdge],
    *,
    min_tables: int = 3,
) -> dict[str, str]:
    """Rule 2: column names settled by rule 1 on >= min_tables tables to one hub."""
    by_column: dict[str, Counter[str]] = defaultdict(Counter)
    for edge in rule1_edges:
        if not edge.left_columns:
            continue
        by_column[edge.left_columns[0]][edge.right_table] += 1

    consensus: dict[str, str] = {}
    for column_name, parents in by_column.items():
        if len(parents) != 1:
            continue
        parent, count = parents.most_common(1)[0]
        if count >= min_tables:
            consensus[column_name] = parent
    return consensus
