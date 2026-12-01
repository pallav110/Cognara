#!/usr/bin/env python3
"""Layer 2 semantic join resolver: compiler → bundles → Luna batch → validate → graph.

Usage:
  python temp-experiment/join-extraction/scripts/run_semantic_join_resolver.py --dry-run --limit 5
  python temp-experiment/join-extraction/scripts/run_semantic_join_resolver.py \\
    --column orders.assigned_rep_fk --column people.manager_fk
  python temp-experiment/join-extraction/scripts/run_semantic_join_resolver.py --batch-size 10
"""

from __future__ import annotations

import argparse
import time
from collections import Counter
from pathlib import Path

import _setup  # noqa: F401
from paths import DEFAULT_DDL, DEFAULT_JOINS_FIXTURE, DEFAULT_SEMANTIC_OUTPUT

from jev_nlsql.candidate_retriever import build_bundles, format_bundle
from jev_nlsql.ddl_adapter import load_catalog_from_ddl
from jev_nlsql.join_compiler import compile_join_graph, extend_graph
from jev_nlsql.semantic_join_resolver import resolve_unsettled_semantic
from jev_nlsql.types import JoinEdge


def format_edge(edge: JoinEdge) -> str:
    return f"{edge.left_table}.{edge.left_columns[0]} = {edge.right_table}.{edge.right_columns[0]}"


def write_joins(
    path: Path,
    edges: list[JoinEdge],
    *,
    catalog_tables: int,
    elapsed_ms: float,
) -> None:
    lines = sorted(format_edge(edge) for edge in edges)
    evidence = Counter(edge.evidence for edge in edges)
    header = [
        "# Join graph (compiler + semantic resolver)",
        f"# tables={catalog_tables} edges={len(edges)} elapsed_ms={elapsed_ms:.1f}",
        f"# evidence={dict(evidence)}",
        "",
    ]
    path.write_text("\n".join(header + lines) + "\n", encoding="utf-8")


def score_against_fixture(
    edges: list[JoinEdge],
    fixture_path: Path,
    catalog_tables: set[str],
) -> None:
    truth: set[tuple[str, str, str]] = set()
    for line in fixture_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        left, right = line.split("=", 1)
        left_parts = left.strip().split(".")
        right_parts = right.strip().split(".")
        if len(left_parts) != 2 or len(right_parts) != 2:
            continue
        child_table, child_col = left_parts[0].strip(), left_parts[1].strip()
        parent_table = right_parts[0].strip()
        if child_table not in catalog_tables or parent_table not in catalog_tables:
            continue
        truth.add((child_table, child_col, parent_table))

    emitted = {
        (edge.left_table, edge.left_columns[0], edge.right_table) for edge in edges
    }
    true_positives = len(emitted & truth)
    false_positives = len(emitted - truth)
    false_negatives = len(truth - emitted)
    precision = true_positives / len(emitted) if emitted else 0.0
    recall = true_positives / len(truth) if truth else 0.0

    print(
        f"\nFixture score ({fixture_path.name}): "
        f"precision={precision:.1%} ({true_positives}/{len(emitted)}), "
        f"recall={recall:.1%} ({true_positives}/{len(truth)})"
    )
    print(f"False positives: {false_positives}, false negatives: {false_negatives}")
    semantic_edges = [edge for edge in edges if edge.evidence == "semantic"]
    if semantic_edges:
        print(f"Semantic edges added: {len(semantic_edges)}")
        for edge in semantic_edges[:20]:
            print(f"  - {format_edge(edge)} [{edge.evidence}]")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ddl", type=Path, default=DEFAULT_DDL)
    parser.add_argument("--output", type=Path, default=DEFAULT_SEMANTIC_OUTPUT)
    parser.add_argument("--fixture", type=Path, default=DEFAULT_JOINS_FIXTURE)
    parser.add_argument("--dry-run", action="store_true", help="Print bundles only; no LLM")
    parser.add_argument("--limit", type=int, default=5, help="Max bundles in dry-run mode")
    parser.add_argument("--batch-size", type=int, default=10, help="Bundles per LLM call")
    parser.add_argument(
        "--column",
        action="append",
        default=[],
        metavar="TABLE.COLUMN",
        help="Target specific unsettled column(s)",
    )
    parser.add_argument(
        "--score",
        action="store_true",
        help="Print precision/recall against the fixture after resolving",
    )
    args = parser.parse_args()

    if not args.ddl.is_file():
        raise SystemExit(f"DDL not found: {args.ddl}")

    catalog = load_catalog_from_ddl(args.ddl)
    started = time.perf_counter()
    graph = compile_join_graph(catalog)
    target_columns = set(args.column) if args.column else None
    bundles = build_bundles(
        catalog,
        graph.edges,
        limit=None if target_columns else 10_000,
        target_columns=target_columns,
        semantic_only=not target_columns,
    )

    print(f"Catalog: {len(catalog.tables)} tables")
    print(f"Layer 1 edges: {len(graph.edges)}")
    print(f"Resolution bundles: {len(bundles)}")

    if args.dry_run:
        sample = bundles[: args.limit]
        for bundle in sample:
            print(f"\n--- {bundle.label()} ---")
            print(format_bundle(bundle))
        elapsed_ms = (time.perf_counter() - started) * 1000
        print(f"\nDry-run complete ({elapsed_ms:.1f} ms)")
        return 0

    semantic_edges = resolve_unsettled_semantic(
        catalog,
        graph.edges,
        bundles,
        batch_size=args.batch_size,
    )
    graph = extend_graph(graph, semantic_edges)
    elapsed_ms = (time.perf_counter() - started) * 1000

    args.output.parent.mkdir(parents=True, exist_ok=True)
    write_joins(
        args.output,
        graph.edges,
        catalog_tables=len(catalog.tables),
        elapsed_ms=elapsed_ms,
    )

    print(f"Total edges: {len(graph.edges)} (semantic added {len(semantic_edges)})")
    print(f"Evidence: {dict(Counter(edge.evidence for edge in graph.edges))}")
    print(f"Elapsed: {elapsed_ms:.1f} ms")
    print(f"Wrote {args.output}")

    if args.score or args.fixture.is_file():
        if args.fixture.is_file():
            score_against_fixture(graph.edges, args.fixture, set(catalog.tables))
        else:
            print(f"Fixture not found: {args.fixture}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
