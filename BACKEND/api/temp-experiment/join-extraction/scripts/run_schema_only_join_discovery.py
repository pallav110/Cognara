#!/usr/bin/env python3
"""Schema-only join discovery: DDL → CatalogSnapshot → JoinGraph → txt.

No row sampling. Deterministic passes only unless --hybrid (Luna on unsettled).

Usage:
  python temp-experiment/join-extraction/scripts/run_schema_only_join_discovery.py
  python temp-experiment/join-extraction/scripts/run_schema_only_join_discovery.py --hybrid
"""

from __future__ import annotations

import argparse
import time
from collections import Counter
from pathlib import Path

import _setup  # noqa: F401
from paths import DEFAULT_DDL, DEFAULT_SCHEMA_ONLY_OUTPUT

from jev_nlsql.ddl_adapter import load_catalog_from_ddl
from jev_nlsql.identifiers import has_structural_token
from jev_nlsql.join_compiler import compile_join_graph, extend_graph
from jev_nlsql.schema_ranker import rank_unresolved_with_luna
from jev_nlsql.types import JoinEdge

def format_edge(edge: JoinEdge) -> str:
    left_col = edge.left_columns[0]
    right_col = edge.right_columns[0]
    return f"{edge.left_table}.{left_col} = {edge.right_table}.{right_col}"


def write_joins(path: Path, edges: list[JoinEdge], *, catalog_tables: int, elapsed_ms: float) -> None:
    lines = sorted(format_edge(edge) for edge in edges)
    evidence = Counter(edge.evidence for edge in edges)
    header = [
        "# Schema-only join graph (no row sampling)",
        f"# tables={catalog_tables} edges={len(edges)} elapsed_ms={elapsed_ms:.1f}",
        f"# evidence={dict(evidence)}",
        "",
    ]
    path.write_text("\n".join(header + lines) + "\n", encoding="utf-8")


def count_unsettled(catalog, settled: set[tuple[str, str]]) -> int:
    count = 0
    for table_name, table in catalog.tables.items():
        pk_cols = set(table.primary_key)
        for col_name, column in table.columns.items():
            if col_name in pk_cols or column.is_pk:
                continue
            if column.type_family == "bool":
                continue
            if (table_name, col_name) in settled:
                continue
            if has_structural_token(col_name):
                count += 1
    return count


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ddl", type=Path, default=DEFAULT_DDL, help="DDL file path")
    parser.add_argument("--output", type=Path, default=DEFAULT_SCHEMA_ONLY_OUTPUT, help="Output joins txt")
    parser.add_argument(
        "--hybrid",
        action="store_true",
        help="Run Luna on unsettled columns after deterministic passes",
    )
    args = parser.parse_args()

    if not args.ddl.is_file():
        raise SystemExit(f"DDL not found: {args.ddl}")

    catalog = load_catalog_from_ddl(args.ddl)
    started = time.perf_counter()

    graph = compile_join_graph(
        catalog,
        inclusion_ratio=None,
        enable_inclusion=False,
        confirm_name_with_inclusion=False,
    )
    deterministic_edges = len(graph.edges)
    settled = {(e.left_table, e.left_columns[0]) for e in graph.edges}
    unsettled_before = count_unsettled(catalog, settled)

    if args.hybrid:
        luna_edges = rank_unresolved_with_luna(catalog, graph.edges)
        graph = extend_graph(graph, luna_edges)
        settled = {(e.left_table, e.left_columns[0]) for e in graph.edges}

    elapsed_ms = (time.perf_counter() - started) * 1000
    unsettled_after = count_unsettled(catalog, settled)

    args.output.parent.mkdir(parents=True, exist_ok=True)
    write_joins(args.output, graph.edges, catalog_tables=len(catalog.tables), elapsed_ms=elapsed_ms)

    print(f"Catalog: {len(catalog.tables)} tables, {len(catalog.declared_foreign_keys)} declared FKs")
    print(f"Deterministic edges: {deterministic_edges}")
    if args.hybrid:
        print(f"Luna edges added: {len(graph.edges) - deterministic_edges}")
    print(f"Total edges: {len(graph.edges)}")
    print(f"Unsettled structural columns: {unsettled_before} -> {unsettled_after}")
    print(f"Evidence: {dict(Counter(e.evidence for e in graph.edges))}")
    print(f"Wrote {len(graph.edges)} joins to {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
