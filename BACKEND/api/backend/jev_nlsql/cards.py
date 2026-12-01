"""Table cards, join cards, and SQL slice projections for the query pipeline."""

from __future__ import annotations

from typing import Iterable

from jev_nlsql.identifiers import stem_tokens
from jev_nlsql.types import CatalogSnapshot, Column, JoinEdge, Table

EVIDENCE_ORDER = {"declared": 0, "name": 1, "inclusion": 2}

MAX_TABLE_CARD_COLUMNS = 25
MAX_TABLE_CARD_NEIGHBORS = 4
DEFAULT_SQL_SLICE_COLUMN_BUDGET = 80
COMMENT_TRUNCATE = 80


def _edge_other_table(edge: JoinEdge, table_name: str) -> str:
    if edge.left_table == table_name:
        return edge.right_table
    return edge.left_table


def _edge_child_column(edge: JoinEdge, table_name: str) -> str:
    if edge.left_table == table_name:
        return edge.left_columns[0]
    return edge.right_columns[0]


def _column_display(column: Column, *, include_comment: bool = True) -> str:
    if include_comment and column.comment:
        comment = column.comment.strip()
        if len(comment) > COMMENT_TRUNCATE:
            comment = comment[: COMMENT_TRUNCATE - 3] + "..."
        return f"{column.name} ({comment})"
    if column.enum_values:
        labels = "|".join(column.enum_values)
        return f"{column.name}: {labels}"
    return column.name


def _sorted_table_edges(table_name: str, edges: Iterable[JoinEdge]) -> list[JoinEdge]:
    seen: set[tuple[str, str, str, str]] = set()
    ordered: list[JoinEdge] = []
    for edge in sorted(
        edges,
        key=lambda item: (
            EVIDENCE_ORDER.get(item.evidence, 99),
            item.left_table,
            item.left_columns,
            item.right_table,
            item.right_columns,
        ),
    ):
        if edge.left_table != table_name and edge.right_table != table_name:
            continue
        key = (
            edge.left_table,
            edge.left_columns[0],
            edge.right_table,
            edge.right_columns[0],
        )
        if key in seen:
            continue
        seen.add(key)
        ordered.append(edge)
    return ordered


def _neighbor_label(table_name: str, edge: JoinEdge) -> str:
    other = _edge_other_table(edge, table_name)
    via = _edge_child_column(edge, table_name)
    comment = (edge.comment or "").strip()
    if comment:
        return f"{other} via {via} ({comment})"
    return f"{other} via {via}"


def _select_table_card_columns(table: Table, edges: list[JoinEdge]) -> list[str]:
    edge_columns: set[str] = set()
    for edge in edges:
        if edge.left_table == table.name:
            edge_columns.update(edge.left_columns)
        if edge.right_table == table.name:
            edge_columns.update(edge.right_columns)

    selected: list[str] = []
    seen: set[str] = set()

    def add(column_name: str, *, include_comment: bool = True) -> None:
        if column_name in seen or len(selected) >= MAX_TABLE_CARD_COLUMNS:
            return
        column = table.columns.get(column_name)
        if column is None:
            return
        seen.add(column_name)
        selected.append(_column_display(column, include_comment=include_comment))

    for pk_name in table.primary_key:
        add(pk_name, include_comment=False)

    for column_name in sorted(
        table.columns,
        key=lambda name: (table.columns[name].ordinal, name),
    ):
        column = table.columns[column_name]
        if column.comment:
            add(column_name)

    for column_name in sorted(
        table.columns,
        key=lambda name: (table.columns[name].ordinal, name),
    ):
        column = table.columns[column_name]
        if column.enum_values:
            add(column_name)

    for column_name in sorted(edge_columns):
        add(column_name)

    delete_column = next(
        (
            name
            for name, column in sorted(
                table.columns.items(),
                key=lambda item: (item[1].ordinal, item[0]),
            )
            if "delet" in name.lower() and column.nullable
        ),
        None,
    )
    if delete_column:
        add(delete_column, include_comment=False)

    for column_name in sorted(
        table.columns,
        key=lambda name: (table.columns[name].ordinal, name),
    ):
        add(column_name, include_comment=False)

    return selected


def build_table_card(
    table: Table,
    edges: Iterable[JoinEdge],
) -> str:
    """Render a fixed-budget table card for Jev table scoring."""
    table_edges = _sorted_table_edges(table.name, edges)
    lines: list[str] = []
    if table.comment.strip():
        lines.append(f"{table.name} — {table.comment.strip()}")
    else:
        lines.append(table.name)

    if table.primary_key:
        lines.append(f"pk: {', '.join(table.primary_key)}")

    columns = _select_table_card_columns(table, table_edges)
    if columns:
        lines.append(f"cols: {', '.join(columns)}")

    neighbors = [_neighbor_label(table.name, edge) for edge in table_edges[:MAX_TABLE_CARD_NEIGHBORS]]
    if neighbors:
        lines.append(f"joins: {'; '.join(neighbors)}")

    return "\n".join(lines)


def build_join_card(
    edge: JoinEdge,
    *,
    grounded_tables: list[str] | None = None,
    include_topology: bool = False,
) -> str:
    """Render a join card for Jev join scoring."""
    lines = [edge.predicate()]
    if edge.comment:
        lines.append(f"column comment: {edge.comment}")
    lines.append(f"evidence: {edge.evidence}")
    if include_topology:
        if edge.left_table == edge.right_table:
            lines.append(f"self-reference within {edge.left_table} (hierarchy lookup)")
        else:
            lines.append(f"connects {edge.left_table} to {edge.right_table}")
        if grounded_tables:
            grounded_set = set(grounded_tables)
            touched = {edge.left_table, edge.right_table} & grounded_set
            other_count = len(grounded_set - touched)
            if other_count:
                lines.append(f"other grounded tables not directly touched: {other_count}")
    return "\n".join(lines)


def _sentence_stem_tokens(expanded_sentence: str) -> set[str]:
    tokens: set[str] = set()
    for word in expanded_sentence.lower().replace("-", " ").split():
        cleaned = word.strip(".,;:!?()[]\"'")
        if cleaned:
            tokens.add(cleaned)
    return tokens


def _column_matches_sentence(column_name: str, expanded_sentence: str) -> bool:
    sentence_tokens = _sentence_stem_tokens(expanded_sentence)
    for stem in stem_tokens(column_name):
        if len(stem) < 3:
            continue
        if any(token == stem or stem in token or token in stem for token in sentence_tokens):
            return True
    return False


def _select_sql_slice_columns(
    table: Table,
    edges: list[JoinEdge],
    expanded_sentence: str,
    *,
    column_budget: int,
) -> list[Column]:
    edge_columns: set[str] = set()
    for edge in edges:
        if edge.left_table == table.name:
            edge_columns.update(edge.left_columns)
        if edge.right_table == table.name:
            edge_columns.update(edge.right_columns)

    selected: list[Column] = []
    seen: set[str] = set()

    def add(column_name: str) -> None:
        if column_name in seen or len(selected) >= column_budget:
            return
        column = table.columns.get(column_name)
        if column is None:
            return
        seen.add(column_name)
        selected.append(column)

    for pk_name in table.primary_key:
        add(pk_name)

    for column_name in sorted(edge_columns):
        add(column_name)

    for column_name in sorted(
        table.columns,
        key=lambda name: (table.columns[name].ordinal, name),
    ):
        if table.columns[column_name].comment:
            add(column_name)

    for column_name in sorted(
        table.columns,
        key=lambda name: (table.columns[name].ordinal, name),
    ):
        if table.columns[column_name].enum_values:
            add(column_name)

    for column_name, column in sorted(
        table.columns.items(),
        key=lambda item: (item[1].ordinal, item[0]),
    ):
        if "delet" in column_name.lower():
            add(column_name)

    for column_name in sorted(
        table.columns,
        key=lambda name: (table.columns[name].ordinal, name),
    ):
        if _column_matches_sentence(column_name, expanded_sentence):
            add(column_name)

    for column_name in sorted(
        table.columns,
        key=lambda name: (table.columns[name].ordinal, name),
    ):
        add(column_name)

    return selected


def _format_slice_column(column: Column) -> str:
    nullability = "nullable" if column.nullable else "not null"
    parts = [f"{column.name} ({column.type_family}, {nullability})"]
    if column.is_pk:
        parts.append("pk")
    if column.comment:
        parts.append(f"comment={column.comment.strip()}")
    if column.enum_values:
        parts.append("enum=" + "|".join(column.enum_values))
    if "delet" in column.name.lower():
        parts.append("soft-delete column present")
    return " ".join(parts)


def build_sql_slice(
    catalog: CatalogSnapshot,
    table_names: Iterable[str],
    edges: Iterable[JoinEdge],
    expanded_sentence: str,
    *,
    column_budget: int = DEFAULT_SQL_SLICE_COLUMN_BUDGET,
) -> tuple[str, list[str]]:
    """Build the Phase 4 SQL slice and the kept predicate strings."""
    active_tables = [name for name in dict.fromkeys(table_names) if name in catalog.tables]
    edge_list = list(edges)
    predicates = [edge.predicate() for edge in edge_list]

    sections: list[str] = []
    for table_name in active_tables:
        table = catalog.tables[table_name]
        table_edges = [
            edge
            for edge in edge_list
            if edge.left_table == table_name or edge.right_table == table_name
        ]
        columns = _select_sql_slice_columns(
            table,
            table_edges,
            expanded_sentence,
            column_budget=column_budget,
        )
        lines = [f"Table `{table_name}`:"]
        if table.comment.strip():
            lines.append(f"  comment: {table.comment.strip()}")
        for column in columns:
            lines.append(f"  - {_format_slice_column(column)}")
        sections.append("\n".join(lines))

    slice_body = "\n\n".join(sections)
    if predicates:
        predicate_block = (
            "Join predicates (use these column pairings; substitute your table aliases "
            "for the table names when you alias tables):\n"
            + "\n".join(f"- {pred}" for pred in predicates)
        )
        return f"{slice_body}\n\n{predicate_block}", predicates
    return slice_body, predicates
