"""Tests for networkx graph join planner integration in phase3_assembler.

Verifies that phase3_assembler:
  - Uses the governed MySQL graph when available
  - Fails closed when no governed graph is available
  - Planned join order appears in structured assembled_context.p2_grounded.join_paths
  - Intermediate bridge tables appended to p2_grounded.intermediate_tables + state
  - join_planning_failed=True writes p2_grounded.join_planning_warning + a conflict in phase4
  - Manually performed in phase5_sql_gen prompt streamed to the LLM
  - Fails closed on planner errors without using raw Qdrant joins
"""
from types import SimpleNamespace

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

pytestmark = pytest.mark.asyncio

# ---------------------------------------------------------------------------
# Fake nx graph helpers (no real networkx needed — we mock at plan_join_paths)
# ---------------------------------------------------------------------------

PLANNED_JOINS_2T = [
    {
        "left_table": "orders", "right_table": "customers",
        "join_sql": "orders.customer_id = customers.customer_id",
        "join_type": "INNER JOIN", "edge_type": "fk",
    }
]

PLANNED_JOINS_3T = [
    {
        "left_table": "orders", "right_table": "order_items",
        "join_sql": "orders.order_id = order_items.order_id",
        "join_type": "INNER JOIN", "edge_type": "fk",
    },
    {
        "left_table": "order_items", "right_table": "products",
        "join_sql": "order_items.product_id = products.product_id",
        "join_type": "INNER JOIN", "edge_type": "fk",
    },
]


def _governed_graph(graph=None):
    if graph is None:
        graph = MagicMock()
        graph.number_of_nodes.return_value = 5
        graph.number_of_edges.return_value = 4
    return SimpleNamespace(graph=graph, graph_version="g_test")


def _join_plan(planned_joins, intermediate_tables=None, planning_failed=False):
    return SimpleNamespace(
        status="no_safe_join_path" if planning_failed else "success",
        planned_joins=planned_joins,
        intermediate_tables=intermediate_tables or [],
        planning_failed=planning_failed,
    )


def _base_state(**kw):
    state = {
        "company_code": "co",
        "connection_id": "1",
        "grounded_tables": ["orders", "customers"],
        "schema_agent_result": {
            "orders": {"ddl": "CREATE TABLE orders (order_id INT, customer_id INT)", "columns": [], "derived_logic": []},
        },
        "kb_agent_result": {
            "joins": [{"left_table": "orders", "right_table": "customers", "join_sql": "orders.customer_id = customers.customer_id", "join_type": "INNER JOIN"}],
            "metrics": [], "constraints": [], "business_rules": [], "mandatory_filters": [], "kpis": [],
        },
        "feedback_agent_result": [],
        "structured_intent": {"metric": "revenue", "dimensions": [], "filters": [], "time_range": "", "key_entities": ["orders"], "complexity": "simple"},
    }
    state.update(kw)
    return state


def _proof_backed_state(**kw):
    state = _base_state(
        grounded_tables=["orders", "customers", "uncommitted_table"],
        schema_commitments=[
            {
                "table": "orders",
                "covers_slots": ["entity:orders"],
                "commit_reason": "coverage",
            },
            {
                "table": "customers",
                "covers_slots": ["dimension:customer"],
                "commit_reason": "coverage",
            },
        ],
        schema_catalog={
            "identity": {
                "company_code": "co",
                "connection_id": 1,
                "schema_version": "schema-v1",
                "graph_version": "graph-v1",
            },
            "committed_tables": ["orders", "customers"],
            "tables": {
                "orders": {
                    "name": "orders",
                    "columns": {
                        "order_id": {
                            "table": "orders",
                            "name": "order_id",
                            "data_type": "INT",
                            "type_family": "integer",
                        },
                        "customer_id": {
                            "table": "orders",
                            "name": "customer_id",
                            "data_type": "INT",
                            "type_family": "integer",
                        },
                    },
                },
                "customers": {
                    "name": "customers",
                    "columns": {
                        "customer_id": {
                            "table": "customers",
                            "name": "customer_id",
                            "data_type": "INT",
                            "type_family": "integer",
                        },
                    },
                },
            },
            "foreign_keys": [],
        },
        join_proofs={
            "status": "success",
            "proofs": [{
                "proof_id": "proof-orders-customers",
                "left_table": "orders",
                "right_table": "customers",
                "predicates": [{
                    "left_table": "orders",
                    "left_column": "customer_id",
                    "right_table": "customers",
                    "right_column": "customer_id",
                }],
                "join_sql": "orders.customer_id = customers.customer_id",
                "join_type": "INNER",
                "authority": "live_fk",
                "edge_id": "fk-orders-customers",
                "schema_version": "schema-v1",
                "graph_version": "graph-v1",
                "authorized": True,
            }],
        },
    )
    state.update(kw)
    return state


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

class TestPhase3GraphPlanner:

    async def test_proofs_serialize_without_steiner_or_extra_intermediates(self):
        """Commitment proofs are copied exactly and replace all graph replanning."""
        with patch(
            "nlsql.supervisor.phase3_assembler.get_governed_graph",
            new=AsyncMock(),
        ) as mock_get, patch(
            "nlsql.supervisor.phase3_assembler.plan_governed_join_paths",
        ) as mock_plan, patch(
            "nlsql.supervisor.phase3_assembler.collect_grounded_join_paths",
        ) as mock_collect, patch(
            "nlsql.supervisor.phase3_assembler.adispatch_custom_event",
            new=AsyncMock(),
        ):
            from nlsql.supervisor.phase3_assembler import phase3_assembler_node
            result = await phase3_assembler_node(_proof_backed_state())

        mock_get.assert_not_awaited()
        mock_plan.assert_not_called()
        mock_collect.assert_not_called()
        assert result["join_planning_failed"] is False
        assert result["intermediate_tables"] == []

        p2 = result["assembled_context"]["p2_grounded"]
        assert p2["tables"] == ["orders", "customers"]
        assert "uncommitted_table" not in p2["tables"]
        assert "intermediate_tables" not in p2
        assert p2["join_paths"] == [{
            "join_type": "INNER",
            "from_table": "orders",
            "to_table": "customers",
            "condition": "orders.customer_id = customers.customer_id",
            "authority": "live_fk",
            "companion_predicates": [],
        }]
        assert p2["join_proofs"]["status"] == "success"
        assert p2["schema_version"] == "schema-v1"
        assert p2["graph_version"] == "graph-v1"

    async def test_unproved_commitment_join_keeps_subject_table(self):
        state = _proof_backed_state(
            join_proofs={"status": "unproved_join", "proofs": []},
        )
        with patch(
            "nlsql.supervisor.phase3_assembler.plan_governed_join_paths",
        ) as mock_plan, patch(
            "nlsql.supervisor.phase3_assembler.adispatch_custom_event",
            new=AsyncMock(),
        ):
            from nlsql.supervisor.phase3_assembler import phase3_assembler_node
            result = await phase3_assembler_node(state)

        mock_plan.assert_not_called()
        assert result["join_planning_failed"] is False
        p2 = result["assembled_context"]["p2_grounded"]
        assert p2["tables"] == ["orders"]
        assert p2["join_paths"] == []
        assert p2["join_proofs"]["status"] == "not_needed"
        assert "join_planning_warning" not in p2

    async def test_empty_schema_catalog_does_not_fail_closed_when_tables_populated(self):
        state = _proof_backed_state(
            schema_catalog={},
            join_proofs={"status": "unproved_join", "proofs": []},
            grounded_tables=["orders", "customers"],
            column_context={
                "orders": ["order_id", "customer_id"],
                "customers": ["customer_id"],
            },
        )
        with patch(
            "nlsql.supervisor.phase3_assembler.plan_governed_join_paths",
        ) as mock_plan, patch(
            "nlsql.supervisor.phase3_assembler.adispatch_custom_event",
            new=AsyncMock(),
        ):
            from nlsql.supervisor.phase3_assembler import phase3_assembler_node
            result = await phase3_assembler_node(state)

        mock_plan.assert_not_called()
        p2 = result["assembled_context"]["p2_grounded"]
        assert p2["tables"] == ["orders"]
        assert result["join_planning_failed"] is False
        assert "identity Field required" not in str(p2)

    async def test_mysql_graph_used_when_available(self):
        """The authoritative graph is passed to governed path planning."""
        mock_G = MagicMock()
        mock_G.number_of_nodes.return_value = 5
        mock_G.number_of_edges.return_value = 4
        governed = _governed_graph(mock_G)

        with patch("nlsql.supervisor.phase3_assembler.get_governed_graph", new=AsyncMock(return_value=governed)), \
             patch("nlsql.supervisor.phase3_assembler.plan_governed_join_paths",
                   return_value=_join_plan(PLANNED_JOINS_2T)) as mock_plan, \
             patch("nlsql.supervisor.phase3_assembler.adispatch_custom_event", new=AsyncMock()):

            from nlsql.supervisor.phase3_assembler import phase3_assembler_node
            result = await phase3_assembler_node(_base_state())

        mock_plan.assert_called_once_with(governed, ["orders", "customers"])

    async def test_no_governed_graph_fails_closed(self):
        """Raw Qdrant joins are not treated as an authoritative fallback."""
        with patch("nlsql.supervisor.phase3_assembler.get_governed_graph", new=AsyncMock(return_value=None)), \
             patch("nlsql.supervisor.phase3_assembler.adispatch_custom_event", new=AsyncMock()):

            from nlsql.supervisor.phase3_assembler import phase3_assembler_node
            result = await phase3_assembler_node(_base_state())

        assert result["join_planning_failed"] is True
        assert result["assembled_context"]["p2_grounded"]["join_paths"] == []

    async def test_planned_joins_in_context(self):
        """assemble: planned joins → structured p2_grounded.join_paths contract."""
        with patch("nlsql.supervisor.phase3_assembler.get_governed_graph", new=AsyncMock(return_value=_governed_graph())), \
             patch("nlsql.supervisor.phase3_assembler.plan_governed_join_paths",
                   return_value=_join_plan(PLANNED_JOINS_2T)), \
             patch("nlsql.supervisor.phase3_assembler.adispatch_custom_event", new=AsyncMock()):

            from nlsql.supervisor.phase3_assembler import phase3_assembler_node
            result = await phase3_assembler_node(_base_state())

        p2 = result["assembled_context"]["p2_grounded"]
        assert isinstance(p2["join_paths"], list) and len(p2["join_paths"]) == 1
        norm = p2["join_paths"][0]
        assert norm["from_table"] == "orders"
        assert norm["to_table"] == "customers"
        assert norm["condition"] == "orders.customer_id = customers.customer_id"
        assert norm["join_type"] == "INNER JOIN"

    async def test_intermediate_tables_in_state_and_context(self):
        """Bridge table returned by planner → in state + structured p2_grounded.intermediate_tables."""
        with patch("nlsql.supervisor.phase3_assembler.get_governed_graph", new=AsyncMock(return_value=_governed_graph())), \
             patch("nlsql.supervisor.phase3_assembler.plan_governed_join_paths",
                   return_value=_join_plan(PLANNED_JOINS_3T, ["order_items"])), \
             patch("nlsql.supervisor.phase3_assembler.adispatch_custom_event", new=AsyncMock()):

            from nlsql.supervisor.phase3_assembler import phase3_assembler_node
            result = await phase3_assembler_node(_base_state(grounded_tables=["orders", "products"]))

        assert result["intermediate_tables"] == ["order_items"]
        p2 = result["assembled_context"]["p2_grounded"]
        assert p2["intermediate_tables"] == ["order_items"]
        assert "order_items" in p2["join_paths"][0]["to_table"] or any(
            j["to_table"] == "order_items" or j["from_table"] == "order_items"
            for j in p2["join_paths"]
        )

    async def test_join_planning_failed_state(self):
        """Governed planning failure becomes a structured downstream warning."""
        with patch("nlsql.supervisor.phase3_assembler.get_governed_graph", new=AsyncMock(return_value=_governed_graph())), \
             patch("nlsql.supervisor.phase3_assembler.plan_governed_join_paths",
                   return_value=_join_plan([], planning_failed=True)), \
             patch("nlsql.supervisor.phase3_assembler.adispatch_custom_event", new=AsyncMock()):

            from nlsql.supervisor.phase3_assembler import phase3_assembler_node
            result = await phase3_assembler_node(_base_state())

        assert result["join_planning_failed"] is True
        p2 = result["assembled_context"]["p2_grounded"]
        warning = p2.get("join_planning_warning")
        assert warning, "p2_grounded.join_planning_warning must be present when planning fails"
        assert "No approved join path found" in warning
        assert "Generate best SQL" not in warning
        assert "orders" in warning and "customers" in warning

    async def test_planner_exception_fails_closed(self):
        """A graph load error cannot promote raw vector joins to authority."""
        with patch("nlsql.supervisor.phase3_assembler.get_governed_graph", new=AsyncMock(side_effect=Exception("DB down"))), \
             patch("nlsql.supervisor.phase3_assembler.adispatch_custom_event", new=AsyncMock()):

            from nlsql.supervisor.phase3_assembler import phase3_assembler_node
            result = await phase3_assembler_node(_base_state())

        assert "assembled_context" in result
        assert result["join_planning_failed"] is True
        assert result["assembled_context"]["p2_grounded"]["join_paths"] == []

    async def test_single_table_skips_planning(self):
        """Only 1 grounded table does not require governed path planning."""
        with patch("nlsql.supervisor.phase3_assembler.get_governed_graph", new=AsyncMock(return_value=_governed_graph())) as mock_get, \
             patch("nlsql.supervisor.phase3_assembler.plan_governed_join_paths") as mock_plan, \
             patch("nlsql.supervisor.phase3_assembler.adispatch_custom_event", new=AsyncMock()):

            from nlsql.supervisor.phase3_assembler import phase3_assembler_node
            result = await phase3_assembler_node(_base_state(grounded_tables=["orders"]))

        mock_plan.assert_not_called()
        mock_get.assert_not_awaited()

    async def test_no_company_code_skips_mysql_fetch(self):
        """Missing tenant scope cannot load or plan a governed graph."""
        with patch("nlsql.supervisor.phase3_assembler.get_governed_graph", new=AsyncMock(return_value=None)) as mock_get, \
             patch("nlsql.supervisor.phase3_assembler.adispatch_custom_event", new=AsyncMock()):

            from nlsql.supervisor.phase3_assembler import phase3_assembler_node
            result = await phase3_assembler_node(_base_state(company_code=""))

        mock_get.assert_not_awaited()
        assert result["join_planning_failed"] is True


class TestPhase4JoinPlanningFailed:

    async def test_join_planning_failed_requests_clarification(self):
        """An unproved join cannot proceed to SQL generation."""
        from nlsql.supervisor.phase4_context_validator import phase4_context_validator_node

        state = {
            "replan_count": 0,
            "structured_intent": {"metric": "x", "complexity": "simple"},
            "schema_agent_result": {"orders": {"ddl": "...", "columns": [], "derived_logic": []}},
            "kb_agent_result": {},
            "assembled_context": "ctx",
            "merge_conflicts": [],
            "grounded_tables": ["orders", "customers"],
            "feedback_agent_result": [],
            "join_planning_failed": True,
        }

        with patch("nlsql.supervisor.phase4_context_validator.get_llm_lite", return_value=MagicMock()), \
             patch("nlsql.supervisor.phase4_context_validator.adispatch_custom_event", new=AsyncMock()), \
             patch("nlsql.supervisor.phase4_context_validator.request_clarification", new=AsyncMock(return_value="x")):
            result = await phase4_context_validator_node(state)

        assert result["context_decision"] == "replan_grounding"
        assert result.get("replan_count") == 1
        assert "join" in (result.get("gap_fill_instructions") or "").lower()

    async def test_join_planning_not_failed_no_extra_conflict(self):
        """join_planning_failed=False → no extra conflict injected."""
        from nlsql.supervisor.phase4_context_validator import phase4_context_validator_node

        state = {
            "replan_count": 0,
            "structured_intent": {"metric": "x", "complexity": "simple"},
            "schema_agent_result": {"orders": {}},
            "kb_agent_result": {},
            "assembled_context": "ctx",
            "merge_conflicts": [],
            "grounded_tables": ["orders"],
            "feedback_agent_result": [],
            "join_planning_failed": False,
        }

        with patch("nlsql.supervisor.phase4_context_validator.get_llm_lite", return_value=MagicMock()), \
             patch("nlsql.supervisor.phase4_context_validator.adispatch_custom_event", new=AsyncMock()), \
             patch("nlsql.supervisor.phase4_context_validator.request_clarification", new=AsyncMock(return_value="x")):
            result = await phase4_context_validator_node(state)

        assert result["context_decision"] == "proceed"
        assert len(result.get("context_conflicts", [])) == 0


class TestPhase5DownstreamConsumption:

    async def test_phase5_consumes_structured_join_paths(self):
        """Phase5 receives joins plus unbound slot-to-live-column guidance."""
        from nlsql.supervisor.phase3_assembler import phase3_assembler_node
        from nlsql.supervisor.phase5_sql_gen import phase5_sql_gen_node

        with patch("nlsql.supervisor.phase3_assembler.get_governed_graph", new=AsyncMock(return_value=_governed_graph())), \
             patch("nlsql.supervisor.phase3_assembler.plan_governed_join_paths",
                   return_value=_join_plan(PLANNED_JOINS_2T)), \
             patch("nlsql.supervisor.phase3_assembler.adispatch_custom_event", new=AsyncMock()):
            phase3 = await phase3_assembler_node(_base_state(
                column_context={
                    "orders": ["order_id", "total_amount", "created_at"],
                    "customers": ["customer_id"],
                },
                requirement_slots=[{
                    "slot_id": "metric:revenue",
                    "slot_type": "metric",
                    "value": "revenue",
                    "normalized": "revenue",
                    "aggregation_hint": "sum",
                    "status": "uncovered",
                    "covered_column": None,
                }],
            ))

        slot_hints = phase3["assembled_context"]["p4_intent"]["unbound_requirement_slots"]
        assert slot_hints == [{
            "slot_id": "metric:revenue",
            "slot_type": "metric",
            "value": "revenue",
            "normalized": "revenue",
            "aggregation_hint": "sum",
        }]

        class _FakeLLM:
            def __init__(self):
                self.prompt = ""
            async def astream(self, messages):
                self.prompt = messages[1]["content"]
                yield type("_Chunk", (), {"content": "SELECT 1"})

        fake = _FakeLLM()
        state = _base_state()
        state.update(phase3)
        state["investigation_plan"] = {}

        with patch("nlsql.supervisor.phase5_sql_gen.get_llm", return_value=fake), \
             patch("nlsql.supervisor.phase5_sql_gen.adispatch_custom_event", new=AsyncMock()):
            await phase5_sql_gen_node(state)

        # LLM prompt must carry the structured join path, not a raw-string section
        assert "join_paths" in fake.prompt
        assert 'metric "revenue": no covered_column was committed' in fake.prompt
        assert "orders (order_id, total_amount, created_at)" in fake.prompt


class TestCollectGroundedJoinPaths:
    def test_expands_shortest_path_edges_for_all_grounded_pairs(self):
        import networkx as nx
        from nlsql.agent_core.graph_join_planner import collect_grounded_join_paths

        G = nx.MultiGraph()
        G.add_edge("customers", "orders", weight=0.1)
        G.add_edge("orders", "order_items", weight=0.1)
        G.add_edge("orders", "order_payments", weight=0.1)

        expanded = collect_grounded_join_paths(
            G, ["customers", "orders", "order_items", "order_payments"]
        )
        pairs = {
            tuple(sorted([j["left_table"], j["right_table"]]))
            for j in expanded
        }
        assert ("customers", "orders") in pairs
        assert ("order_items", "orders") in pairs
        assert ("order_payments", "orders") in pairs
        assert ("customers", "order_items") not in pairs  # path hops, not a direct graph edge

    def test_directed_star_still_expands_undirected_allowlist(self):
        """Governed MultiDiGraph edges are one-way; allowlist must still cover the star."""
        import networkx as nx
        from nlsql.agent_core.graph_join_planner import collect_grounded_join_paths

        G = nx.MultiDiGraph()
        for dst in ("customers", "order_items", "order_payments", "order_reviews"):
            G.add_edge(
                "orders",
                dst,
                weight=0.1,
                left_table="orders",
                right_table=dst,
                join_sql=f"orders.id = {dst}.order_or_customer_id",
            )

        expanded = collect_grounded_join_paths(
            G, ["customers", "orders", "order_items", "order_payments", "order_reviews"]
        )
        pairs = {
            tuple(sorted([j["left_table"], j["right_table"]]))
            for j in expanded
        }
        assert ("customers", "orders") in pairs
        assert ("order_payments", "orders") in pairs
        assert ("order_items", "orders") in pairs
        assert ("order_reviews", "orders") in pairs

    def test_connected_component_does_not_allow_shortcut_join(self):
        from services.sql_guardrails import validate_sql_joins

        approved = [
            {"from_table": "customers", "to_table": "orders"},
            {"from_table": "orders", "to_table": "order_items"},
        ]
        sql = (
            "SELECT c.id FROM customers c "
            "INNER JOIN order_items oi ON c.customer_id = oi.customer_id "
            "INNER JOIN orders o ON oi.order_id = o.order_id"
        )
        errors = validate_sql_joins(
            sql,
            approved,
            grounded_tables=["customers", "orders", "order_items"],
            allow_connected_grounded=True,
        )
        assert any("customers ↔ order_items" in error for error in errors)

    async def test_phase3_expands_allowlist_beyond_steiner_plan(self):
        import networkx as nx
        from nlsql.supervisor.phase3_assembler import phase3_assembler_node

        G = nx.MultiGraph()
        G.add_edge("customers", "orders", weight=0.1)
        G.add_edge("orders", "order_items", weight=0.1)

        steiner_only = [{
            "left_table": "customers", "right_table": "orders",
            "join_sql": "orders.customer_id = customers.customer_id",
            "join_type": "INNER JOIN",
        }]

        with patch("nlsql.supervisor.phase3_assembler.get_governed_graph", new=AsyncMock(return_value=_governed_graph(G))), \
             patch("nlsql.supervisor.phase3_assembler.plan_governed_join_paths",
                   return_value=_join_plan(steiner_only)), \
             patch("nlsql.supervisor.phase3_assembler.adispatch_custom_event", new=AsyncMock()):
            result = await phase3_assembler_node(_base_state(
                grounded_tables=["customers", "orders", "order_items"],
            ))

        join_paths = result["assembled_context"]["p2_grounded"]["join_paths"]
        pairs = {
            tuple(sorted([j["from_table"], j["to_table"]]))
            for j in join_paths
        }
        assert ("customers", "orders") in pairs
        assert ("order_items", "orders") in pairs
