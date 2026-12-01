#!/usr/bin/env python3
"""Evaluate the join-compiler pipeline against a DDL + fixture (relationship-normalized)."""

from __future__ import annotations

import argparse
import os
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import _setup  # noqa: F401

from jev_nlsql.ddl_adapter import load_catalog_from_ddl
from jev_nlsql.identifiers import has_structural_token
from jev_nlsql.join_compiler import JoinCompiler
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
class EvalReport:
    tiers: str
    elapsed_ms: float
    emitted: int
    fixture_total: int
    fixture_evaluable: int
    fixture_schema_valid: int
    fixture_schema_invalid: int
    fixture_skipped_alias: int
    true_positives: int
    false_positives: int
    false_negatives: int
    unresolved_reference_like: int
    precision: float
    recall: float
    recall_all_evaluable: float
    evidence_counts: Counter
    sample_false_positives: list[str]
    sample_false_negatives: list[str]


def edge_relationship_key(edge: JoinEdge) -> RelationshipKey:
    return (edge.left_table, edge.left_columns[0], edge.right_table)


def load_fixture(path: Path, catalog: CatalogSnapshot) -> tuple[list[FixtureEdge], int, int]:
    known_tables = set(catalog.tables)
    evaluable: list[FixtureEdge] = []
    skipped_alias = 0
    schema_invalid = 0
    for line in path.read_text(encoding="utf-8").splitlines():
        edge = _parse_fixture_line(line)
        if edge is None:
            continue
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


def _parse_fixture_line(line: str) -> FixtureEdge | None:
    line = line.strip()
    if not line or line.startswith("#") or "=" not in line:
        return None
    left, right = line.split("=", 1)
    left_parts = left.strip().split(".")
    right_parts = right.strip().split(".")
    if len(left_parts) != 2 or len(right_parts) != 2:
        return None
    return FixtureEdge(
        left_table=left_parts[0].strip(),
        left_column=left_parts[1].strip(),
        right_table=right_parts[0].strip(),
        right_column=right_parts[1].strip(),
    )


def oracle_inclusion_factory(
    truth: set[RelationshipKey],
) -> Callable[[str, str, str, str, int], float]:
    def _ratio(left_table: str, left_col: str, right_table: str, right_col: str, n: int) -> float:
        del n, right_col
        return 1.0 if (left_table, left_col, right_table) in truth else 0.0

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


def count_unresolved_reference_like(catalog: CatalogSnapshot, settled: set[tuple[str, str]]) -> int:
    unresolved = 0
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
                unresolved += 1
    return unresolved


def evaluate(
    *,
    catalog: CatalogSnapshot,
    fixture_edges: list[FixtureEdge],
    fixture_total: int,
    skipped_alias: int,
    schema_invalid: int,
    tiers: str,
    inclusion_ratio: Callable[[str, str, str, str, int], float] | None,
    enable_inclusion: bool,
    confirm_name_with_inclusion: bool,
) -> EvalReport:
    started = time.perf_counter()
    compiler = JoinCompiler(
        catalog,
        inclusion_ratio=inclusion_ratio,
        enable_inclusion=enable_inclusion,
        confirm_name_with_inclusion=confirm_name_with_inclusion,
    )
    graph = compiler.compile()
    elapsed_ms = (time.perf_counter() - started) * 1000

    emitted_rel = {edge_relationship_key(edge) for edge in graph.edges}
    valid_truth = [edge for edge in fixture_edges if edge.schema_valid]
    all_truth = fixture_edges
    truth_rel = {edge.relationship_key() for edge in valid_truth}
    all_truth_rel = {edge.relationship_key() for edge in all_truth}

    true_positives = len(emitted_rel & truth_rel)
    false_positives = len(emitted_rel - truth_rel)
    false_negatives = len(truth_rel - emitted_rel)

    precision = true_positives / len(emitted_rel) if emitted_rel else 0.0
    recall = true_positives / len(truth_rel) if truth_rel else 0.0
    recall_all = len(emitted_rel & all_truth_rel) / len(all_truth_rel) if all_truth_rel else 0.0

    settled = {(edge.left_table, edge.left_columns[0]) for edge in graph.edges}
    unresolved = count_unresolved_reference_like(catalog, settled)
    evidence_counts = Counter(edge.evidence for edge in graph.edges)

    sample_fp = sorted(
        f"{edge.left_table}.{edge.left_columns[0]} -> {edge.right_table}.{edge.right_columns[0]} [{edge.evidence}]"
        for edge in graph.edges
        if edge_relationship_key(edge) not in truth_rel
    )[:20]
    sample_fn = sorted(
        f"{child}.{child_col} -> {parent}"
        for child, child_col, parent in sorted(truth_rel - emitted_rel)
    )[:20]

    return EvalReport(
        tiers=tiers,
        elapsed_ms=elapsed_ms,
        emitted=len(graph.edges),
        fixture_total=fixture_total,
        fixture_evaluable=len(fixture_edges),
        fixture_schema_valid=len(valid_truth),
        fixture_schema_invalid=schema_invalid,
        fixture_skipped_alias=skipped_alias,
        true_positives=true_positives,
        false_positives=false_positives,
        false_negatives=false_negatives,
        unresolved_reference_like=unresolved,
        precision=precision,
        recall=recall,
        recall_all_evaluable=recall_all,
        evidence_counts=evidence_counts,
        sample_false_positives=sample_fp,
        sample_false_negatives=sample_fn,
    )


def print_report(report: EvalReport) -> None:
    print(f"\n=== Join compiler onboarding eval ({report.tiers}) ===")
    print(f"Compile time: {report.elapsed_ms:.1f} ms")
    print(f"Emitted edges: {report.emitted}")
    print(
        f"Fixture: {report.fixture_total} total, "
        f"{report.fixture_evaluable} evaluable (both tables in DDL), "
        f"{report.fixture_schema_valid} schema-valid relationships, "
        f"{report.fixture_schema_invalid} schema-invalid endpoints, "
        f"{report.fixture_skipped_alias} skipped (unknown table aliases)"
    )
    print(f"Evidence mix: {dict(report.evidence_counts)}")
    print(
        f"Precision: {report.precision:.3f} "
        f"({report.true_positives}/{report.emitted or 0} emitted match fixture rels)"
    )
    print(
        f"Recall (schema-valid rels): {report.recall:.3f} "
        f"({report.true_positives}/{report.fixture_schema_valid})"
    )
    print(
        f"Recall (all evaluable fixture rels): {report.recall_all_evaluable:.3f}"
    )
    print(f"False positives: {report.false_positives}")
    print(f"False negatives: {report.false_negatives}")
    print(f"Unresolved structural columns: {report.unresolved_reference_like}")

    if report.sample_false_positives:
        print("\nSample extras (not in fixture):")
        for line in report.sample_false_positives:
            print(f"  - {line}")

    if report.sample_false_negatives:
        print("\nSample missed fixture relationships:")
        for line in report.sample_false_negatives:
            print(f"  - {line}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ddl", required=True, help="Path to SQL DDL export")
    parser.add_argument("--fixture", required=True, help="Ground-truth join lines (table.col = table.col)")
    parser.add_argument(
        "--tiers",
        choices=("ab", "abc-oracle", "abc-live"),
        default="ab",
        help="ab = declare+name offline. abc-oracle/abc-live add inclusion tier.",
    )
    parser.add_argument("--db-host", default=os.getenv("DB_HOST", ""))
    parser.add_argument("--db-port", type=int, default=int(os.getenv("DB_PORT", "3306")))
    parser.add_argument("--db-user", default=os.getenv("DB_USER", ""))
    parser.add_argument("--db-password", default=os.getenv("DB_PASSWORD", ""))
    parser.add_argument("--db-name", default=os.getenv("DB_NAME", ""))
    args = parser.parse_args()

    ddl_path = Path(args.ddl)
    fixture_path = Path(args.fixture)
    if not ddl_path.is_file():
        raise SystemExit(f"DDL file not found: {ddl_path}")
    if not fixture_path.is_file():
        raise SystemExit(f"Fixture file not found: {fixture_path}")

    catalog = load_catalog_from_ddl(ddl_path)
    fixture_edges, skipped_alias, schema_invalid = load_fixture(fixture_path, catalog)
    fixture_total = sum(
        1
        for line in fixture_path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    )
    truth_rel = {edge.relationship_key() for edge in fixture_edges if edge.schema_valid}

    reports: list[EvalReport] = [
        evaluate(
            catalog=catalog,
            fixture_edges=fixture_edges,
            fixture_total=fixture_total,
            skipped_alias=skipped_alias,
            schema_invalid=schema_invalid,
            tiers="declare+name (offline)",
            inclusion_ratio=None,
            enable_inclusion=False,
            confirm_name_with_inclusion=False,
        )
    ]

    if args.tiers in {"abc-oracle", "abc-live"}:
        if args.tiers == "abc-oracle":
            inclusion = oracle_inclusion_factory(truth_rel)
            tier_label = "declare+name+inclusion (oracle)"
        else:
            if not all([args.db_host, args.db_user, args.db_name]):
                raise SystemExit("abc-live requires DB_HOST, DB_USER, DB_NAME (and usually DB_PASSWORD)")
            inclusion = live_inclusion_factory(
                host=args.db_host,
                port=args.db_port,
                user=args.db_user,
                password=args.db_password,
                database=args.db_name,
            )
            tier_label = "declare+name+inclusion (live sampling)"
        reports.append(
            evaluate(
                catalog=catalog,
                fixture_edges=fixture_edges,
                fixture_total=fixture_total,
                skipped_alias=skipped_alias,
                schema_invalid=schema_invalid,
                tiers=tier_label,
                inclusion_ratio=inclusion,
                enable_inclusion=True,
                confirm_name_with_inclusion=True,
            )
        )

    for report in reports:
        print_report(report)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
