"""Tests for Jev snapshot serialization and RBAC filtering."""

from __future__ import annotations

from jev_nlsql.join_compiler import COMPILER_VERSION, compile_join_graph
from jev_nlsql.store import (
    build_join_graph,
    catalog_from_dict,
    catalog_to_dict,
    compute_catalog_fingerprint,
    edges_from_dict,
    edges_to_dict,
    filter_for_effective_tables,
    snapshot_needs_recompile,
)
from jev_nlsql.tests.test_fk_noun_phrase import _tiny_catalog
from jev_nlsql.types import JoinEdge


def test_catalog_round_trip_is_stable():
    catalog = _tiny_catalog()
    first = catalog_to_dict(catalog)
    restored = catalog_from_dict(first)
    second = catalog_to_dict(restored)

    assert first == second
    assert compute_catalog_fingerprint(catalog) == compute_catalog_fingerprint(restored)


def test_edges_round_trip_preserves_parallel_edges():
    edges = [
        JoinEdge(
            left_table="oim_jobs",
            left_columns=("sales_rep_fk",),
            right_table="contacts",
            right_columns=("contact_id",),
            evidence="name",
            comment="Brand Advisor",
        ),
        JoinEdge(
            left_table="oim_jobs",
            left_columns=("bill_to_contact_fk",),
            right_table="contacts",
            right_columns=("contact_id",),
            evidence="name",
            comment="Bill To",
        ),
    ]

    restored = edges_from_dict(edges_to_dict(edges))
    assert len(restored) == 2
    assert {edge.left_columns[0] for edge in restored} == {
        "sales_rep_fk",
        "bill_to_contact_fk",
    }


def test_snapshot_needs_recompile_on_version_or_fingerprint_change():
    fingerprint = "abc123"
    assert snapshot_needs_recompile(
        existing_fingerprint=None,
        existing_compiler_version=None,
        new_fingerprint=fingerprint,
    )
    assert snapshot_needs_recompile(
        existing_fingerprint=fingerprint,
        existing_compiler_version="jev-compiler-0",
        new_fingerprint=fingerprint,
        new_compiler_version=COMPILER_VERSION,
    )
    assert not snapshot_needs_recompile(
        existing_fingerprint=fingerprint,
        existing_compiler_version=COMPILER_VERSION,
        new_fingerprint=fingerprint,
        new_compiler_version=COMPILER_VERSION,
    )


def test_filter_for_effective_tables_rebuilds_adjacency():
    catalog = _tiny_catalog()
    graph = compile_join_graph(catalog)
    filtered_catalog, filtered_graph = filter_for_effective_tables(
        catalog,
        graph.edges,
        {"orders", "contacts"},
    )

    assert set(filtered_catalog.tables) == {"orders", "contacts"}
    assert all(
        edge.left_table in {"orders", "contacts"}
        and edge.right_table in {"orders", "contacts"}
        for edge in filtered_graph.edges
    )
    assert "orders" in filtered_graph.adj
    assert "contacts" in filtered_graph.adj


def test_build_join_graph_matches_compiler_adjacency():
    graph = compile_join_graph(_tiny_catalog())
    rebuilt = build_join_graph(graph.edges)
    assert rebuilt.adj.keys() == graph.adj.keys()
    for table_name in graph.adj:
        assert len(rebuilt.adj[table_name]) == len(graph.adj[table_name])
