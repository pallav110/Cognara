"""
Unit tests for nlsql.agent_core.graph_join_planner.

No Qdrant, no LLM, no async — pure Python graph operations.
"""
import pytest
from nlsql.agent_core.graph_join_planner import (
    build_nx_graph,
    plan_join_paths,
)
from nlsql.agent_core.kb_types import KBJoinResult


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _join(lt: str, rt: str, lc: str = "id", rc: str = "id",
          edge_type: str = "FK", join_type: str = "INNER") -> KBJoinResult:
    return KBJoinResult(
        left_table=lt,
        right_table=rt,
        left_column=lc,
        right_column=rc,
        join_sql=f"{lt}.{lc} = {rt}.{rc}",
        cardinality_ratio=f"{edge_type}/{join_type}",
        edge_type=edge_type,
        join_type=join_type,
    )


# ---------------------------------------------------------------------------
# build_nx_graph
# ---------------------------------------------------------------------------

class TestBuildNxGraph:
    def test_basic_graph_has_correct_nodes_and_edges(self):
        joins = [
            _join("orders", "customers", "customer_id", "customer_id"),
            _join("orders", "order_items", "order_id", "order_id"),
        ]
        G = build_nx_graph(joins)
        assert G.has_node("orders")
        assert G.has_node("customers")
        assert G.has_node("order_items")
        assert G.has_edge("orders", "customers")
        assert G.has_edge("orders", "order_items")

    def test_empty_joins_returns_empty_graph(self):
        G = build_nx_graph([])
        assert G.number_of_nodes() == 0
        assert G.number_of_edges() == 0

    def test_lower_weight_edge_wins_for_same_pair(self):
        joins = [
            _join("orders", "customers", edge_type="SEMANTIC"),   # weight 0.50
            _join("orders", "customers", edge_type="FK"),          # weight 0.05
        ]
        G = build_nx_graph(joins)
        assert G.number_of_edges() == 1
        edge_data = list(G["orders"]["customers"].values())[0]
        assert edge_data["weight"] == pytest.approx(0.05)
        assert edge_data["edge_type"] == "FK"

    def test_invalid_joins_skipped(self):
        joins = [
            KBJoinResult(left_table="", right_table="customers", left_column="",
                         right_column="", join_sql="", cardinality_ratio="",
                         edge_type="FK", join_type="INNER"),
            _join("orders", "customers"),
        ]
        G = build_nx_graph(joins)
        assert G.number_of_edges() == 1


# ---------------------------------------------------------------------------
# plan_join_paths — guard / bail-out cases
# ---------------------------------------------------------------------------

class TestPlanJoinPathsGuards:
    def test_empty_joins_returns_empty(self):
        planned, intermediates, _ = plan_join_paths([], ["orders", "customers"])
        assert planned == []
        assert intermediates == []

    def test_single_grounded_table_returns_original(self):
        joins = [_join("orders", "customers")]
        planned, intermediates, _ = plan_join_paths(joins, ["orders"])
        assert planned == joins
        assert intermediates == []

    def test_no_grounded_tables_returns_original(self):
        joins = [_join("orders", "customers")]
        planned, intermediates, _ = plan_join_paths(joins, [])
        assert planned == joins
        assert intermediates == []

    def test_tables_not_in_graph_falls_back(self):
        # grounded tables not present as any join endpoint
        joins = [_join("orders", "customers")]
        planned, intermediates, _ = plan_join_paths(joins, ["invoices", "payments"])
        assert planned == joins
        assert intermediates == []


# ---------------------------------------------------------------------------
# plan_join_paths — 2 tables
# ---------------------------------------------------------------------------

class TestPlanJoinPathsTwoTables:
    def test_direct_edge_returns_one_join_no_intermediates(self):
        joins = [_join("orders", "customers", "customer_id", "customer_id")]
        planned, intermediates, _ = plan_join_paths(joins, ["orders", "customers"])
        assert len(planned) == 1
        assert intermediates == []
        assert planned[0]["left_table"] in ("orders", "customers")
        assert planned[0]["right_table"] in ("orders", "customers")

    def test_two_hop_path_discovers_intermediate(self):
        # orders --[FK]--> order_items --[FK]--> products
        # grounded: [orders, products] → intermediate: order_items
        joins = [
            _join("orders",      "order_items", "order_id",   "order_id"),
            _join("order_items", "products",    "product_id", "product_id"),
        ]
        planned, intermediates, _ = plan_join_paths(joins, ["orders", "products"])

        assert len(planned) == 2
        assert "order_items" in intermediates

        # Joins must form the path orders → order_items → products
        tables_in_path = set()
        for j in planned:
            tables_in_path.add(j["left_table"])
            tables_in_path.add(j["right_table"])
        assert "orders" in tables_in_path
        assert "order_items" in tables_in_path
        assert "products" in tables_in_path

    def test_disconnected_tables_fallback(self):
        # orders and invoices have no connecting path
        joins = [
            _join("orders",   "customers", "customer_id", "customer_id"),
            _join("invoices", "payments",  "invoice_id",  "invoice_id"),
        ]
        planned, intermediates, failed = plan_join_paths(joins, ["orders", "invoices"])
        # No path → fall back to original flat list with failed=True
        assert planned == joins
        assert intermediates == []
        assert failed is True

    def test_join_sql_preserved(self):
        joins = [_join("orders", "customers", "customer_id", "customer_id")]
        planned, _, _ = plan_join_paths(joins, ["orders", "customers"])
        assert planned[0]["join_sql"] == "orders.customer_id = customers.customer_id"

    def test_join_sql_constructed_when_empty(self):
        j = KBJoinResult(
            left_table="orders", right_table="customers",
            left_column="customer_id", right_column="customer_id",
            join_sql="",   # intentionally empty
            cardinality_ratio="FK/INNER", edge_type="FK", join_type="INNER",
        )
        planned, _, _ = plan_join_paths([j], ["orders", "customers"])
        assert "customer_id" in planned[0]["join_sql"]

    def test_fk_preferred_over_semantic_for_same_pair(self):
        # Two joins between same pair with different edge types
        joins = [
            _join("orders", "customers", "customer_id", "customer_id", edge_type="SEMANTIC"),
            _join("orders", "customers", "customer_id", "customer_id", edge_type="FK"),
        ]
        planned, _, _ = plan_join_paths(joins, ["orders", "customers"])
        assert len(planned) == 1
        assert planned[0]["edge_type"] == "FK"


# ---------------------------------------------------------------------------
# plan_join_paths — 3+ tables (Steiner tree)
# ---------------------------------------------------------------------------

class TestPlanJoinPathsSteiner:
    def test_three_tables_connected_via_hub(self):
        # orders is the hub: orders↔customers, orders↔order_items, order_items↔products
        joins = [
            _join("orders",      "customers",   "customer_id", "customer_id"),
            _join("orders",      "order_items", "order_id",    "order_id"),
            _join("order_items", "products",    "product_id",  "product_id"),
        ]
        grounded = ["orders", "customers", "products"]
        planned, intermediates, _ = plan_join_paths(joins, grounded)

        assert len(planned) >= 2  # at minimum need 2 joins
        tables_in_path = set()
        for j in planned:
            tables_in_path.add(j["left_table"])
            tables_in_path.add(j["right_table"])

        # All 3 grounded tables must be covered
        assert "orders" in tables_in_path
        assert "customers" in tables_in_path
        assert "products" in tables_in_path
        # order_items is the intermediate
        assert "order_items" in intermediates

    def test_fully_direct_three_way_no_intermediates(self):
        # All three tables directly connected to each other
        joins = [
            _join("a", "b"),
            _join("b", "c"),
            _join("a", "c"),
        ]
        planned, intermediates, _ = plan_join_paths(joins, ["a", "b", "c"])
        assert intermediates == []
        # a→b and b→c or a→c are enough (2 joins to span 3 nodes)
        assert len(planned) >= 1

    def test_steiner_deduplicates_edges(self):
        # Redundant paths shouldn't produce duplicate joins
        joins = [
            _join("orders", "customers",   "customer_id", "customer_id"),
            _join("orders", "order_items", "order_id",    "order_id"),
            _join("order_items", "products", "product_id", "product_id"),
        ]
        planned, _, _ = plan_join_paths(joins, ["orders", "customers", "products"])
        # Check no duplicate (left_table, right_table) pairs
        pairs = [(j["left_table"], j["right_table"]) for j in planned]
        canonical = [tuple(sorted(p)) for p in pairs]
        assert len(canonical) == len(set(canonical))


# ---------------------------------------------------------------------------
# Resilience
# ---------------------------------------------------------------------------

class TestPlanJoinPathsResilience:
    def test_never_raises_on_exception(self):
        # Pass deliberately bad data — must not raise
        result = plan_join_paths(None, ["orders", "customers"])  # type: ignore[arg-type]
        # Should return something (the fallback path) or (None, []) — but not raise
        assert isinstance(result, tuple)

    def test_returns_tuple_of_three(self):
        planned, intermediates, failed = plan_join_paths([], [])
        assert isinstance(planned, list)
        assert isinstance(intermediates, list)
        assert isinstance(failed, bool)
