#!/usr/bin/env python3
"""Experiment: catalog + inclusion join compiler pipeline (declare → name → inclusion).

Scores fixture edges by relationship key (child_table, child_column, parent_table),
ignoring fixture parent-column names when the catalog primary key differs.

Usage:
  python temp-experiment/join-extraction/scripts/experiment_join_compiler_pipeline.py mavenerp
  python temp-experiment/join-extraction/scripts/experiment_join_compiler_pipeline.py mavenerp --hybrid
"""

from __future__ import annotations

import argparse
import os
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import _setup  # noqa: F401
from paths import DEFAULT_DDL, DEFAULT_JOINS_FIXTURE, JOIN_FIXTURES

from jev_nlsql.ddl_adapter import load_catalog_from_ddl
from jev_nlsql.identifiers import has_structural_token
from jev_nlsql.candidate_retriever import build_bundles
from jev_nlsql.join_compiler import JoinCompiler, extend_graph
from jev_nlsql.schema_ranker import rank_unresolved_with_luna
from jev_nlsql.semantic_join_resolver import resolve_unsettled_semantic
from jev_nlsql.types import CatalogSnapshot, JoinEdge

RelationshipKey = tuple[str, str, str]


@dataclass(frozen=True)
class FixtureEdge:
    left_table: str
    left_column: str
    right_table: str
    right_column: str
    schema_valid: bool = True

    def relationship_key(self) -> RelationshipKey:
        return (self.left_table, self.left_column, self.right_table)


@dataclass
class Scenario:
    name: str
    ddl_path: Path
    fixture_path: Path | None = None


@dataclass
class EvalReport:
    mode: str
    scenario: str
    elapsed_ms: float
    emitted: int
    fixture_evaluable: int
    fixture_schema_valid: int
    fixture_schema_invalid: int
    fixture_skipped_alias: int
    true_positives: int
    false_positives: int
    false_negatives: int
    unresolved: int
    precision: float
    recall: float
    evidence_counts: Counter
    sample_false_positives: list[str]
    sample_false_negatives: list[str]
    sample_unresolved: list[str]


SCENARIOS: dict[str, Scenario] = {
    "mavenerp": Scenario(
        name="mavenerp",
        ddl_path=DEFAULT_DDL,
        fixture_path=DEFAULT_JOINS_FIXTURE,
    ),
    "tiny-name-tier": Scenario(
        name="tiny-name-tier",
        ddl_path=JOIN_FIXTURES / "join_compiler_tiny_name_tier.sql",
        fixture_path=JOIN_FIXTURES / "join_compiler_tiny_name_tier_joins.txt",
    ),
    "declared-fk": Scenario(
        name="declared-fk",
        ddl_path=JOIN_FIXTURES / "join_compiler_declared_fk.sql",
        fixture_path=JOIN_FIXTURES / "join_compiler_declared_fk_joins.txt",
    ),
}


def edge_relationship_key(edge: JoinEdge) -> RelationshipKey:
    return (edge.left_table, edge.left_columns[0], edge.right_table)


def load_fixture(path: Path, catalog: CatalogSnapshot) -> tuple[list[FixtureEdge], int, int]:
    known_tables = set(catalog.tables)
    evaluable: list[FixtureEdge] = []
    skipped_alias = 0
    schema_invalid = 0
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        left, right = line.split("=", 1)
        left_parts = left.strip().split(".")
        right_parts = right.strip().split(".")
        if len(left_parts) != 2 or len(right_parts) != 2:
            continue
        edge = FixtureEdge(
            left_table=left_parts[0].strip(),
            left_column=left_parts[1].strip(),
            right_table=right_parts[0].strip(),
            right_column=right_parts[1].strip(),
        )
        if edge.left_table not in known_tables or edge.right_table not in known_tables:
            skipped_alias += 1
            continue
        left_ok = edge.left_column in catalog.tables[edge.left_table].columns
        right_ok = edge.right_column in catalog.tables[edge.right_table].columns
        schema_valid = left_ok and right_ok
        if not schema_valid:
            schema_invalid += 1
        evaluable.append(
            FixtureEdge(
                left_table=edge.left_table,
                left_column=edge.left_column,
                right_table=edge.right_table,
                right_column=edge.right_column,
                schema_valid=schema_valid,
            )
        )
    return evaluable, skipped_alias, schema_invalid


def oracle_inclusion_factory(
    truth: set[RelationshipKey],
    catalog: CatalogSnapshot,
) -> Callable[[str, str, str, str, int], float]:
    def _ratio(left_table: str, left_col: str, right_table: str, right_col: str, n: int) -> float:
        del n, right_col
        rel = (left_table, left_col, right_table)
        if rel not in truth:
            return 0.0
        table = catalog.tables.get(right_table)
        if table is None or not table.primary_key:
            return 0.0
        return 1.0

    return _ratio


def live_inclusion_factory(
    *,
    host: str,
    port: int,
    user: str,
    password: str,
    database: str,
) -> Callable[[str, str, str, str, int], float]:
    import pymysql

    connection = pymysql.connect(
        host=host,
        port=port,
        user=user,
        password=password,
        database=database,
        connect_timeout=10,
        read_timeout=30,
        cursorclass=pymysql.cursors.DictCursor,
    )

    def _ratio(left_table: str, left_col: str, right_table: str, right_col: str, n: int) -> float:
        sample_sql = (
            f"SELECT `{left_col}` AS v FROM `{left_table}` "
            f"WHERE `{left_col}` IS NOT NULL LIMIT %s"
        )
        with connection.cursor() as cursor:
            cursor.execute(sample_sql, (n,))
            sample_rows = cursor.fetchall()
            if not sample_rows:
                return 0.0
            sample_values = [row["v"] for row in sample_rows if row.get("v") is not None]
            if not sample_values:
                return 0.0
            placeholders = ",".join(["%s"] * len(sample_values))
            cursor.execute(
                f"SELECT COUNT(DISTINCT `{right_col}`) AS c FROM `{right_table}` "
                f"WHERE `{right_col}` IN ({placeholders})",
                sample_values,
            )
            hit_row = cursor.fetchone() or {"c": 0}
            hits = int(hit_row.get("c") or 0)
            return hits / len(sample_values)

    return _ratio


def list_unresolved_columns(catalog: CatalogSnapshot, settled: set[tuple[str, str]]) -> list[str]:
    unresolved: list[str] = []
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
                unresolved.append(f"{table_name}.{col_name}")
    return sorted(unresolved)


def evaluate_scenario(
    *,
    scenario: Scenario,
    mode: str,
    inclusion_ratio: Callable[[str, str, str, str, int], float] | None,
    enable_inclusion: bool,
    confirm_name_with_inclusion: bool,
    hybrid: bool = False,
    semantic: bool = False,
    semantic_batch_size: int = 10,
) -> EvalReport:
    catalog = load_catalog_from_ddl(scenario.ddl_path)
    fixture_edges: list[FixtureEdge] = []
    skipped_alias = 0
    schema_invalid = 0
    if scenario.fixture_path is not None:
        fixture_edges, skipped_alias, schema_invalid = load_fixture(scenario.fixture_path, catalog)

    # Parent column names in the fixture are often logical (purchase_order_id) while
    # the catalog primary key is id. Score the relationship, not that column name.
    truth_valid = {
        edge.relationship_key()
        for edge in fixture_edges
        if edge.left_column in catalog.tables[edge.left_table].columns
    }

    started = time.perf_counter()
    compiler = JoinCompiler(
        catalog,
        inclusion_ratio=inclusion_ratio,
        enable_inclusion=enable_inclusion,
        confirm_name_with_inclusion=confirm_name_with_inclusion,
    )
    graph = compiler.compile()
    if hybrid:
        graph = extend_graph(graph, rank_unresolved_with_luna(catalog, graph.edges))
    if semantic:
        bundles = build_bundles(catalog, graph.edges, semantic_only=True)
        semantic_edges = resolve_unsettled_semantic(
            catalog,
            graph.edges,
            bundles,
            batch_size=semantic_batch_size,
        )
        graph = extend_graph(graph, semantic_edges)
    elapsed_ms = (time.perf_counter() - started) * 1000

    emitted_rel = {edge_relationship_key(edge) for edge in graph.edges}
    true_positives = len(emitted_rel & truth_valid)
    false_positives = len(emitted_rel - truth_valid)
    false_negatives = len(truth_valid - emitted_rel)
    precision = true_positives / len(emitted_rel) if emitted_rel else 0.0
    recall = true_positives / len(truth_valid) if truth_valid else 0.0

    settled = {(edge.left_table, edge.left_columns[0]) for edge in graph.edges}
    unresolved_cols = list_unresolved_columns(catalog, settled)

    sample_fp = sorted(
        f"{edge.left_table}.{edge.left_columns[0]} -> {edge.right_table}.{edge.right_columns[0]} [{edge.evidence}]"
        for edge in graph.edges
        if edge_relationship_key(edge) not in truth_valid
    )[:15]
    sample_fn = sorted(
        f"{child}.{child_col} -> {parent}"
        for child, child_col, parent in sorted(truth_valid - emitted_rel)
    )[:15]

    return EvalReport(
        mode=mode,
        scenario=scenario.name,
        elapsed_ms=elapsed_ms,
        emitted=len(graph.edges),
        fixture_evaluable=len(fixture_edges),
        fixture_schema_valid=len(truth_valid),
        fixture_schema_invalid=schema_invalid,
        fixture_skipped_alias=skipped_alias,
        true_positives=true_positives,
        false_positives=false_positives,
        false_negatives=false_negatives,
        unresolved=len(unresolved_cols),
        precision=precision,
        recall=recall,
        evidence_counts=Counter(edge.evidence for edge in graph.edges),
        sample_false_positives=sample_fp,
        sample_false_negatives=sample_fn,
        sample_unresolved=unresolved_cols[:15],
    )


def print_report(report: EvalReport) -> None:
    print(f"\n=== {report.scenario} / {report.mode} ===")
    print(f"Compile time: {report.elapsed_ms:.1f} ms")
    print(f"Emitted edges: {report.emitted}")
    print(
        f"Fixture evaluable: {report.fixture_evaluable} "
        f"(relationship truth: {report.fixture_schema_valid}, "
        f"fixture parent-column mismatches: {report.fixture_schema_invalid}, "
        f"skipped aliases: {report.fixture_skipped_alias})"
    )
    print(f"Evidence mix: {dict(report.evidence_counts)}")
    print(
        f"Precision: {report.precision:.1%} "
        f"({report.true_positives}/{report.emitted or 0})"
    )
    print(
        f"Recall: {report.recall:.1%} "
        f"({report.true_positives}/{report.fixture_schema_valid})"
    )
    print(f"False positives: {report.false_positives}")
    print(f"False negatives: {report.false_negatives}")
    print(f"Unresolved structural columns: {report.unresolved}")

    if report.sample_false_positives:
        print("\nSample extras (not in fixture, may be real joins):")
        for line in report.sample_false_positives:
            print(f"  - {line}")
    if report.sample_false_negatives:
        print("\nSample missed fixture relationships:")
        for line in report.sample_false_negatives:
            print(f"  - {line}")
    if report.sample_unresolved:
        print("\nSample unresolved structural columns:")
        for line in report.sample_unresolved:
            print(f"  - {line}")


def run_determinism_check(scenario: Scenario, runs: int = 2) -> None:
    catalog = load_catalog_from_ddl(scenario.ddl_path)
    signatures: list[tuple] = []
    for _ in range(runs):
        graph = JoinCompiler(catalog, inclusion_ratio=None, enable_inclusion=False).compile()
        sig = tuple(sorted(edge_relationship_key(edge) for edge in graph.edges))
        signatures.append(sig)
    if signatures[0] == signatures[1]:
        print(f"\nDeterminism OK: {len(signatures[0])} edges identical across {runs} offline runs")
    else:
        print("\nDeterminism FAIL: offline edge sets differ between runs")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "scenario",
        nargs="?",
        default="mavenerp",
        choices=sorted(SCENARIOS),
        help="Which built-in DDL/fixture pair to evaluate",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="Run all built-in scenarios",
    )
    parser.add_argument(
        "--hybrid",
        action="store_true",
        help="After the name tier, ask GPT-5.6 Luna to rank unresolved columns among catalog candidates",
    )
    parser.add_argument(
        "--semantic",
        action="store_true",
        help="After Layer 1, run batched semantic resolver on unsettled columns",
    )
    parser.add_argument(
        "--semantic-batch-size",
        type=int,
        default=10,
        help="Bundles per LLM call when --semantic is set",
    )
    parser.add_argument(
        "--oracle",
        action="store_true",
        help="Also run inclusion tier with oracle inclusion (perfect fixture truth)",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="Also run inclusion tier with live DB sampling",
    )
    parser.add_argument("--db-host", default=os.getenv("DB_HOST", ""))
    parser.add_argument("--db-port", type=int, default=int(os.getenv("DB_PORT", "3306")))
    parser.add_argument("--db-user", default=os.getenv("DB_USER", ""))
    parser.add_argument("--db-password", default=os.getenv("DB_PASSWORD", ""))
    parser.add_argument("--db-name", default=os.getenv("DB_NAME", ""))
    args = parser.parse_args()

    selected = list(SCENARIOS.values()) if args.all else [SCENARIOS[args.scenario]]

    for scenario in selected:
        if not scenario.ddl_path.is_file():
            raise SystemExit(f"DDL not found: {scenario.ddl_path}")
        if scenario.fixture_path is not None and not scenario.fixture_path.is_file():
            raise SystemExit(f"Fixture not found: {scenario.fixture_path}")

        if args.semantic:
            mode = "semantic (declare + name + batched Luna resolver)"
        elif args.hybrid:
            mode = "hybrid (name + gpt-5.6-luna rank)"
        else:
            mode = "offline (declare + name)"

        reports = [
            evaluate_scenario(
                scenario=scenario,
                mode=mode,
                inclusion_ratio=None,
                enable_inclusion=False,
                confirm_name_with_inclusion=False,
                hybrid=args.hybrid,
                semantic=args.semantic,
                semantic_batch_size=args.semantic_batch_size,
            )
        ]

        if args.oracle and scenario.fixture_path is not None:
            catalog = load_catalog_from_ddl(scenario.ddl_path)
            fixture_edges, _, _ = load_fixture(scenario.fixture_path, catalog)
            truth = {edge.relationship_key() for edge in fixture_edges}
            reports.append(
                evaluate_scenario(
                    scenario=scenario,
                    mode="oracle inclusion (declare + name + inclusion)",
                    inclusion_ratio=oracle_inclusion_factory(truth, catalog),
                    enable_inclusion=True,
                    confirm_name_with_inclusion=True,
                )
            )

        if args.live:
            if not all([args.db_host, args.db_user, args.db_name]):
                raise SystemExit(" --live requires DB_HOST, DB_USER, DB_NAME")
            inclusion = live_inclusion_factory(
                host=args.db_host,
                port=args.db_port,
                user=args.db_user,
                password=args.db_password,
                database=args.db_name,
            )
            reports.append(
                evaluate_scenario(
                    scenario=scenario,
                    mode="live inclusion (declare + name + inclusion)",
                    inclusion_ratio=inclusion,
                    enable_inclusion=True,
                    confirm_name_with_inclusion=True,
                )
            )

        for report in reports:
            print_report(report)

        if scenario.name == "mavenerp":
            run_determinism_check(scenario)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
