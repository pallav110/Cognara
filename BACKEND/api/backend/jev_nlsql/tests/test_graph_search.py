"""Tests for join-graph search helpers."""

from __future__ import annotations

from jev_nlsql.cards import build_join_card
from jev_nlsql.graph_search import (
    are_tables_connected,
    bridge_paths_depth_two,
    collect_join_candidates,
    filter_redundant_self_edges,
    direct_edges_between,
    order_join_candidates,
    repair_selected_edges,
    tables_touched_by_cross_table_edges,
)
from jev_nlsql.join_compiler import compile_join_graph
from jev_nlsql.tests.catalog_fixtures import name_tier_catalog
from jev_nlsql.tests.test_fk_noun_phrase import _tiny_catalog
from jev_nlsql.types import JoinEdge


def test_direct_edges_keep_parallel_edges_separate():
    graph = compile_join_graph(name_tier_catalog(), enable_inclusion=False)

    edges = direct_edges_between("orders", "customers", graph.adj)

    assert len(edges) == 2
    left_columns = {edge.left_columns[0] for edge in edges}
    assert left_columns == {"customer_id", "customerId"}


def test_collect_join_candidates_adds_bridge_tables():
    graph = compile_join_graph(_tiny_catalog(), enable_inclusion=False)

    candidates, bridge_tables = collect_join_candidates(
        ["contacts", "product_colors"],
        graph.adj,
        catalog_tables=set(_tiny_catalog().tables),
    )

    assert "orders" in bridge_tables
    assert len(candidates) >= 2


def test_bridge_paths_depth_two_finds_one_hop_bridge():
    graph = compile_join_graph(_tiny_catalog(), enable_inclusion=False)

    paths = bridge_paths_depth_two(
        "contacts",
        "product_colors",
        graph.adj,
        allowed_tables=set(_tiny_catalog().tables),
    )

    assert paths
    bridge, edge_a, edge_b = paths[0]
    assert bridge == "orders"
    assert edge_a.predicate()
    assert edge_b.predicate()


def test_phase3_candidate_cards_remain_distinct_for_parallel_edges():
    graph = compile_join_graph(name_tier_catalog(), enable_inclusion=False)
    candidates, _ = collect_join_candidates(
        ["orders", "customers"],
        graph.adj,
        catalog_tables=set(name_tier_catalog().tables),
    )

    order_customer_cards = [
        build_join_card(edge)
        for edge in candidates
        if {edge.left_table, edge.right_table} == {"orders", "customers"}
    ]

    assert len(order_customer_cards) == 2


def _incident_edges() -> list[JoinEdge]:
    return [
        JoinEdge(
            left_table="contacts",
            left_columns=("sales_rep_fk",),
            right_table="contacts",
            right_columns=("contact_id",),
            evidence="name",
            comment="Brand Advisor",
        ),
        JoinEdge(
            left_table="proposals",
            left_columns=("sales_rep_fk",),
            right_table="contacts",
            right_columns=("contact_id",),
            evidence="name",
        ),
        JoinEdge(
            left_table="oim_jobs",
            left_columns=("sales_rep_fk",),
            right_table="contacts",
            right_columns=("contact_id",),
            evidence="name",
        ),
        JoinEdge(
            left_table="oim_jobs",
            left_columns=("proposal_fk",),
            right_table="proposals",
            right_columns=("proposal_id",),
            evidence="declared",
        ),
    ]


def test_order_join_candidates_defers_non_connecting_self_edge():
    candidates = _incident_edges()
    primary, deferred = order_join_candidates(
        candidates,
        ["proposals", "oim_jobs", "contacts"],
    )

    assert any(edge.left_table == edge.right_table == "contacts" for edge in deferred)
    assert all(
        not (edge.left_table == edge.right_table == "contacts")
        for edge in primary
    )


def test_order_join_candidates_keeps_self_edge_when_only_table():
    self_edge = JoinEdge(
        left_table="contacts",
        left_columns=("sales_rep_fk",),
        right_table="contacts",
        right_columns=("contact_id",),
        evidence="name",
    )
    primary, deferred = order_join_candidates([self_edge], ["contacts"])

    assert primary == [self_edge]
    assert deferred == []


def test_order_join_candidates_defers_hierarchy_self_edge_when_cross_table_exists():
    team_leader_self = JoinEdge(
        left_table="contacts",
        left_columns=("team_leader_fk",),
        right_table="contacts",
        right_columns=("contact_id",),
        evidence="name",
    )
    cross_edge = JoinEdge(
        left_table="oim_jobs",
        left_columns=("sales_rep_fk",),
        right_table="contacts",
        right_columns=("contact_id",),
        evidence="name",
    )
    primary, deferred = order_join_candidates(
        [team_leader_self, cross_edge],
        ["oim_jobs", "contacts"],
    )

    assert cross_edge in primary
    assert team_leader_self in deferred


def test_filter_redundant_self_edges_drops_same_role_keeps_other_hierarchy():
    edges = _incident_edges()
    sales_self = edges[0]
    team_self = JoinEdge(
        left_table="contacts",
        left_columns=("team_leader_fk",),
        right_table="contacts",
        right_columns=("contact_id",),
        evidence="name",
    )
    selected = [edges[2], edges[3]]  # oim_jobs.sales_rep_fk -> contacts, jobs -> proposals

    kept = filter_redundant_self_edges([sales_self, team_self], selected)

    assert kept == [team_self]


def test_order_join_candidates_handles_parent_id_self_edge_structurally():
    category_self = JoinEdge(
        left_table="categories",
        left_columns=("parent_id",),
        right_table="categories",
        right_columns=("id",),
        evidence="declared",
    )
    cross_edge = JoinEdge(
        left_table="orders",
        left_columns=("category_id",),
        right_table="categories",
        right_columns=("id",),
        evidence="declared",
    )
    primary, deferred = order_join_candidates(
        [category_self, cross_edge],
        ["orders", "categories"],
    )

    assert cross_edge in primary
    assert category_self in deferred


def test_repair_selected_edges_adds_bridge_when_components_disconnected():
    proposals_oim = JoinEdge(
        left_table="oim_jobs",
        left_columns=("proposal_fk",),
        right_table="proposals",
        right_columns=("proposal_id",),
        evidence="declared",
    )
    contacts_status = JoinEdge(
        left_table="contacts",
        left_columns=("status_fk",),
        right_table="status",
        right_columns=("status_id",),
        evidence="declared",
    )
    bridge = JoinEdge(
        left_table="oim_jobs",
        left_columns=("sales_rep_fk",),
        right_table="contacts",
        right_columns=("contact_id",),
        evidence="name",
    )
    ranked = [
        (proposals_oim, 0.9),
        (contacts_status, 0.85),
        (bridge, 0.8),
    ]
    repaired = repair_selected_edges(
        [proposals_oim, contacts_status],
        ranked,
        {"proposals", "oim_jobs", "contacts", "status"},
    )

    assert bridge in repaired
    assert are_tables_connected(repaired, ["proposals", "oim_jobs", "contacts", "status"])


def test_repair_selected_edges_ignores_over_grounded_tables():
    proposals_oim = JoinEdge(
        left_table="oim_jobs",
        left_columns=("proposal_fk",),
        right_table="proposals",
        right_columns=("proposal_id",),
        evidence="declared",
    )
    bridge_to_contacts = JoinEdge(
        left_table="oim_jobs",
        left_columns=("sales_rep_fk",),
        right_table="contacts",
        right_columns=("contact_id",),
        evidence="name",
    )
    selected = [proposals_oim]
    tables_touched = tables_touched_by_cross_table_edges(selected)

    repaired = repair_selected_edges(
        selected,
        [(proposals_oim, 0.9), (bridge_to_contacts, 0.8)],
        tables_touched,
    )

    assert tables_touched == {"proposals", "oim_jobs"}
    assert repaired == selected


def test_repair_selected_edges_unchanged_when_no_bridge_exists():
    edge_a = JoinEdge(
        left_table="a",
        left_columns=("a_id",),
        right_table="b",
        right_columns=("b_id",),
        evidence="declared",
    )
    edge_b = JoinEdge(
        left_table="c",
        left_columns=("c_id",),
        right_table="d",
        right_columns=("d_id",),
        evidence="declared",
    )
    selected = [edge_a, edge_b]
    repaired = repair_selected_edges(
        selected,
        [(edge_a, 0.9), (edge_b, 0.8)],
        {"a", "b", "c", "d"},
    )

    assert repaired == selected
