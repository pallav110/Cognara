"""Join compiler integration tests."""

from __future__ import annotations

from jev_nlsql.join_compiler import JoinCompiler, compile_join_graph
from jev_nlsql.tests.catalog_fixtures import declared_fk_catalog, name_tier_catalog
from jev_nlsql.types import JoinEdge


def _edge_keys(edges: list[JoinEdge]) -> set[tuple[str, str, str, str]]:
    return {
        (edge.left_table, edge.left_columns[0], edge.right_table, edge.right_columns[0])
        for edge in edges
    }


def test_declared_fk_catalog_emits_only_declared_edges():
    graph = compile_join_graph(declared_fk_catalog(), enable_inclusion=False)

    assert len(graph.edges) == 1
    edge = graph.edges[0]
    assert edge.evidence == "declared"
    assert edge.predicate() == "employees.department_id = departments.id"
    assert _edge_keys(graph.edges) == {
        ("employees", "department_id", "departments", "id"),
    }


def test_declared_fk_catalog_does_not_require_inclusion_callback():
    compiler = JoinCompiler(
        declared_fk_catalog(),
        enable_inclusion=False,
        inclusion_ratio=None,
    )
    graph = compiler.compile()
    assert len(graph.edges) == 1


def test_name_tier_catalog_resolves_snake_and_camel_case():
    graph = compile_join_graph(name_tier_catalog(), enable_inclusion=False)

    keys = _edge_keys(graph.edges)
    assert ("orders", "customer_id", "customers", "id") in keys
    assert ("orders", "customerId", "customers", "id") in keys
    assert all(edge.evidence == "name" for edge in graph.edges)


def test_parallel_edges_remain_separate_in_adjacency():
    graph = compile_join_graph(name_tier_catalog(), enable_inclusion=False)

    orders_edges = [edge for edge in graph.adj["orders"] if edge.left_table == "orders"]
    assert len(orders_edges) == 2
    left_columns = {edge.left_columns[0] for edge in orders_edges}
    assert left_columns == {"customer_id", "customerId"}
