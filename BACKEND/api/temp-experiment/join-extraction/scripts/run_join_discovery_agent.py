#!/usr/bin/env python3
"""Prototype: Layer-3 join discovery agent (compiler → optional Luna rank → tool agent).

Usage:
  python temp-experiment/join-extraction/scripts/run_join_discovery_agent.py --dry-run
  python temp-experiment/join-extraction/scripts/run_join_discovery_agent.py --limit 5
"""

from __future__ import annotations

import argparse
import time
from collections import Counter
from pathlib import Path

import _setup  # noqa: F401
from paths import DEFAULT_AGENT_OUTPUT, DEFAULT_DDL

from jev_nlsql.ddl_adapter import load_catalog_from_ddl
from jev_nlsql.join_compiler import compile_join_graph
from jev_nlsql.join_discovery_agent import (
    JoinDiscoverySession,
    discover_joins_with_agent,
    format_tool_demo,
    list_unsettled_columns,
)
from jev_nlsql.types import JoinEdge

def format_edge(edge: JoinEdge) -> str:
    return f"{edge.left_table}.{edge.left_columns[0]} = {edge.right_table}.{edge.right_columns[0]}"


def write_joins(path: Path, edges: list[JoinEdge], *, catalog_tables: int, elapsed_ms: float) -> None:
    lines = sorted(format_edge(edge) for edge in edges)
    evidence = Counter(edge.evidence for edge in edges)
    header = [
        "# Join graph (compiler + optional rank + agent prototype)",
        f"# tables={catalog_tables} edges={len(edges)} elapsed_ms={elapsed_ms:.1f}",
        f"# evidence={dict(evidence)}",
        "",
    ]
    path.write_text("\n".join(header + lines) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ddl", type=Path, default=DEFAULT_DDL)
    parser.add_argument("--output", type=Path, default=DEFAULT_AGENT_OUTPUT)
    parser.add_argument("--dry-run", action="store_true", help="Exercise tools only; no LLM")
    parser.add_argument(
        "--hybrid",
        action="store_true",
        help="Run Luna rank (Layer 2) before the agent",
    )
    parser.add_argument("--limit", type=int, default=5, help="Max unsettled columns for the agent")
    parser.add_argument("--max-calls", type=int, default=12, help="Max LLM turns in the agent loop")
    parser.add_argument(
        "--column",
        action="append",
        default=[],
        metavar="TABLE.COLUMN",
        help="Target specific unsettled column(s)",
    )
    args = parser.parse_args()

    if not args.ddl.is_file():
        raise SystemExit(f"DDL not found: {args.ddl}")

    catalog = load_catalog_from_ddl(args.ddl)
    started = time.perf_counter()

    if args.dry_run:
        graph = compile_join_graph(catalog)
        settled = {(e.left_table, e.left_columns[0]) for e in graph.edges}
        unsettled = list_unsettled_columns(catalog, settled, limit=10)
        session = JoinDiscoverySession(catalog=catalog, base_edges=list(graph.edges))
        print(f"Catalog: {len(catalog.tables)} tables")
        print(f"Compiler edges: {len(graph.edges)}")
        print(f"Unsettled structural columns: {len(unsettled)}")
        if unsettled:
            print("Sample unsettled:")
            for col in unsettled[:10]:
                suffix = f'  # "{col.comment}"' if col.comment else ""
                print(f"  - {col.label()} ({col.type_family}){suffix}")
        print("\n--- tool smoke ---")
        sample = args.column[0] if args.column else None
        print(format_tool_demo(session, sample_column=sample))
        return 0

    graph, session = discover_joins_with_agent(
        catalog,
        run_luna_rank=args.hybrid,
        unsettled_limit=args.limit,
        max_model_calls=args.max_calls,
        target_columns=args.column or None,
    )
    elapsed_ms = (time.perf_counter() - started) * 1000

    args.output.parent.mkdir(parents=True, exist_ok=True)
    write_joins(args.output, graph.edges, catalog_tables=len(catalog.tables), elapsed_ms=elapsed_ms)

    agent_edges = [e for e in graph.edges if e.evidence == "agent"]
    print(f"Total edges: {len(graph.edges)} (agent added {len(agent_edges)})")
    print(f"Evidence: {dict(Counter(e.evidence for e in graph.edges))}")
    print(f"Tool calls: {len(session.tool_log)}")
    for line in session.tool_log[-15:]:
        print(f"  {line}")
    if agent_edges:
        print("Agent edges:")
        for edge in agent_edges[:20]:
            print(f"  - {format_edge(edge)}")
    print(f"Wrote {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
