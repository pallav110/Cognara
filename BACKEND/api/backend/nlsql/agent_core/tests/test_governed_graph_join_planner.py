"""
Unit tests for Governed NL2SQL Graph Join Planner.

Tests governed graph loading from MySQL rows, MultiDiGraph directed construction,
parallel edge preservation, risk flag filtering, cache invalidation, and strict
governed path planning without Qdrant fallback.
"""

from unittest.mock import AsyncMock, MagicMock, patch
import json
import pytest
import networkx as nx

from knowledge_base.governance.utils import safe_json_dumps
from models import KBKnowledgeRelationship, KBPipelineArtifact
from nlsql.agent_core.graph_join_planner import (
    GovernedGraph,
    JoinPlan,
    get_governed_graph,
    invalidate_graph_cache,
    plan_governed_join_paths,
    plan_join_paths,
    _build_governed_multidigraph,
)
from nlsql.agent_core.kb_types import KBJoinResult


def _create_mock_rel(
    lt: str,
    rt: str,
    lc: str = "id",
    rc: str = "id",
    record_key: str = "",
    is_current: int = 1,
    approval_status: str = "approved",
    governance_state: str = "approved",
    confidence_score: float = 0.95,
    semantics: dict | None = None,
    relationship_type: str = "FK",
) -> KBKnowledgeRelationship:
    key = record_key or f"rel:{lt}_{lc}:{rt}_{rc}"
    rel = KBKnowledgeRelationship(
        company_code="COMP_TEST",
        connection_id=1,
        run_id="run_test_123",
        record_key=key,
        left_table=lt,
        left_column=lc,
        right_table=rt,
        right_column=rc,
        relationship_type=relationship_type,
        join_sql=f"{lt}.{lc} = {rt}.{rc}",
        join_type="INNER",
        confidence_score=confidence_score,
        is_current=is_current,
        approval_status=approval_status,
        governance_state=governance_state,
        version=1,
        relationship_semantics_json=safe_json_dumps(semantics or {}),
    )
    return rel


class TestBuildGovernedMultiDiGraph:
    def test_basic_construction_and_directed_edges(self):
        rel1 = _create_mock_rel("orders", "customers", "customer_id", "customer_id", record_key="rel:orders:customers")
        rel2 = _create_mock_rel("order_items", "orders", "order_id", "order_id", record_key="rel:items:orders")

        G = _build_governed_multidigraph([rel1, rel2])

        assert isinstance(G, nx.MultiDiGraph)
        assert G.has_node("orders")
        assert G.has_node("customers")
        assert G.has_node("order_items")
        assert G.has_edge("orders", "customers", key="rel:orders:customers")
        assert G.has_edge("order_items", "orders", key="rel:items:orders")

    def test_parallel_edges_preserved(self):
        rel_fk = _create_mock_rel("orders", "users", "user_id", "id", record_key="rel:orders:user_fk", confidence_score=0.9)
        rel_owner = _create_mock_rel("orders", "users", "owner_id", "id", record_key="rel:orders:owner_fk", confidence_score=0.7)

        G = _build_governed_multidigraph([rel_fk, rel_owner])

        assert G.number_of_edges() >= 2
        assert G.has_edge("orders", "users", key="rel:orders:user_fk")
        assert G.has_edge("orders", "users", key="rel:orders:owner_fk")

    def test_risk_flags_filter_forbidden_edges(self):
        forbidden_semantics = {"risk_flags": ["forbidden"], "is_forbidden": True}
        rel_valid = _create_mock_rel("orders", "customers", record_key="rel:valid")
        rel_forbidden = _create_mock_rel("orders", "secrets", record_key="rel:forbidden", semantics=forbidden_semantics)

        G = _build_governed_multidigraph([rel_valid, rel_forbidden])

        assert G.has_edge("orders", "customers")
        assert not G.has_edge("orders", "secrets")

    def test_default_relationship_has_no_reverse_edge(self):
        rel_default = _create_mock_rel("orders", "customers", record_key="rel:ord_cust")
        G = _build_governed_multidigraph([rel_default])

        assert G.has_edge("orders", "customers", key="rel:ord_cust")
        assert not G.has_edge("customers", "orders", key="rel:ord_cust_rev")

    def test_explicit_supports_inversion_false_prevents_reverse_edge(self):
        one_way_semantics = {"supports_inversion": False}
        rel_one_way = _create_mock_rel("log_events", "sessions", record_key="rel:log_session", semantics=one_way_semantics)

        G = _build_governed_multidigraph([rel_one_way])

        assert G.has_edge("log_events", "sessions", key="rel:log_session")
        assert not G.has_edge("sessions", "log_events", key="rel:log_session_rev")

    def test_explicit_supports_inversion_true_adds_reverse_edge(self):
        inversion_semantics = {"supports_inversion": True}
        rel_inversion = _create_mock_rel("users", "profiles", record_key="rel:usr_prof", semantics=inversion_semantics)

        G = _build_governed_multidigraph([rel_inversion])

        assert G.has_edge("users", "profiles", key="rel:usr_prof")
        assert G.has_edge("profiles", "users", key="rel:usr_prof_rev")


class TestPlanGovernedJoinPaths:
    def test_successful_two_table_path(self):
        rel = _create_mock_rel("orders", "customers", "customer_id", "customer_id", record_key="rel:orders:customers")
        G = _build_governed_multidigraph([rel])
        gov_graph = GovernedGraph(graph=G, graph_version="g_test_v1", graph_checksum="chk123", company_code="COMP_TEST", connection_id=1)

        plan = plan_governed_join_paths(gov_graph, ["orders", "customers"])

        assert plan.status == "success"
        assert not plan.planning_failed
        assert len(plan.planned_joins) == 1
        assert plan.planned_joins[0]["left_table"] in ("orders", "customers")
        assert plan.planned_joins[0]["right_table"] in ("orders", "customers")
        assert plan.graph_version == "g_test_v1"

    def test_disconnected_tables_returns_no_safe_join_path_without_qdrant_fallback(self):
        rel1 = _create_mock_rel("orders", "customers", record_key="rel:orders:customers")
        rel2 = _create_mock_rel("invoices", "payments", record_key="rel:inv:pay")
        G = _build_governed_multidigraph([rel1, rel2])
        gov_graph = GovernedGraph(graph=G, graph_version="g_test_v1", graph_checksum="chk123", company_code="COMP_TEST", connection_id=1)

        plan = plan_governed_join_paths(gov_graph, ["orders", "invoices"])

        assert plan.status == "no_safe_join_path"
        assert plan.planning_failed
        assert plan.planned_joins == []
        assert plan.intermediate_tables == []

    def test_none_governed_graph_returns_no_governed_graph(self):
        plan = plan_governed_join_paths(None, ["orders", "customers"])

        assert plan.status == "no_governed_graph"
        assert plan.planning_failed
        assert plan.planned_joins == []

    def test_plan_join_paths_with_governed_graph_object(self):
        rel = _create_mock_rel("orders", "customers", record_key="rel:orders:customers")
        G = _build_governed_multidigraph([rel])
        gov_graph = GovernedGraph(graph=G, graph_version="g_test_v1", graph_checksum="chk123", company_code="COMP_TEST", connection_id=1)

        planned, intermediates, failed = plan_join_paths([], ["orders", "customers"], G=gov_graph)

        assert not failed
        assert len(planned) == 1
        assert intermediates == []

    def test_plan_join_paths_is_governed_flag_prevents_qdrant_fallback(self):
        # Even if kb_joins has vector items, when is_governed=True and path fails, returns failed=True and empty joins
        dummy_kb_join = KBJoinResult(
            left_table="orders", right_table="invoices", left_column="id", right_column="id",
            join_sql="orders.id = invoices.id", cardinality_ratio="FK/INNER", edge_type="FK", join_type="INNER",
        )
        planned, intermediates, failed = plan_join_paths(
            kb_joins=[dummy_kb_join],
            grounded_tables=["orders", "invoices"],
            G=None,
            is_governed=True,
        )

        assert failed
        assert planned == []
        assert intermediates == []


class TestGovernedGraphDBLoaderAndCache:
    @pytest.mark.asyncio
    async def test_get_governed_graph_queries_db_and_caches(self):
        rel_approved = _create_mock_rel("orders", "customers", record_key="rel:ord:cust", is_current=1, approval_status="approved", governance_state="approved")

        mock_scalars = MagicMock()
        mock_scalars.all.return_value = [rel_approved]

        mock_rel_res = MagicMock()
        mock_rel_res.scalars.return_value = mock_scalars

        mock_art = MagicMock(
            company_code="COMP_TEST", connection_id=1, graph_version="g_run_123_abc", graph_checksum="chk123456789", graph_data=None
        )
        mock_art_res = MagicMock()
        mock_art_res.scalars.return_value.all.return_value = []
        mock_art_res.scalar_one_or_none.return_value = mock_art

        mock_session = AsyncMock()
        mock_session.execute.side_effect = [mock_rel_res, mock_art_res, mock_rel_res, mock_art_res]

        mock_cm = MagicMock()
        mock_cm.__aenter__ = AsyncMock(return_value=mock_session)
        mock_cm.__aexit__ = AsyncMock(return_value=None)

        with patch("config.database.db_manager.SessionLocal", return_value=mock_cm):
            invalidate_graph_cache("COMP_TEST", 1)

            gov_graph1 = await get_governed_graph("COMP_TEST", 1)
            assert gov_graph1 is not None
            assert gov_graph1.graph_version == "g_run_123_abc"
            assert gov_graph1.graph.has_edge("orders", "customers")

            # Second call should use in-memory cache and not execute DB queries again
            mock_session.execute.reset_mock()
            gov_graph2 = await get_governed_graph("COMP_TEST", 1)
            assert gov_graph2 is gov_graph1
            mock_session.execute.assert_not_called()

            # Invalidate cache
            invalidate_graph_cache("COMP_TEST", 1)
            gov_graph3 = await get_governed_graph("COMP_TEST", 1)
            assert mock_session.execute.call_count == 2


class TestGovernedGraphPlannerRules:
    def test_companion_predicates_included_in_plan(self):
        rel = _create_mock_rel(
            "orders",
            "customers",
            record_key="rel:ord:cust",
            semantics={
                "companion_predicates": [{"sql": "orders.tenant_id = customers.tenant_id", "required": True}]
            },
        )
        G = _build_governed_multidigraph([rel])
        gov_graph = GovernedGraph(G, "v1", "c1", "COMP", 1)
        plan = plan_governed_join_paths(gov_graph, ["orders", "customers"])
        assert plan.status == "success"
        assert len(plan.planned_joins) == 1
        assert "companion_predicates" in plan.planned_joins[0]
        assert plan.planned_joins[0]["companion_predicates"] == [{"sql": "orders.tenant_id = customers.tenant_id", "required": True}]

    def test_unsafe_many_to_many_without_bridge_excluded(self):
        rel = _create_mock_rel(
            "users",
            "roles",
            record_key="rel:usr:rol",
            relationship_type="many_to_many",
            semantics={"cardinality": "many_to_many"},
        )
        G = _build_governed_multidigraph([rel])
        assert not G.has_edge("users", "roles")

    def test_many_to_many_with_bridge_included(self):
        rel = _create_mock_rel(
            "users",
            "roles",
            record_key="rel:usr:rol",
            relationship_type="many_to_many",
            semantics={"cardinality": "many_to_many", "bridge_table": "user_roles"},
        )
        G = _build_governed_multidigraph([rel])
        assert G.has_edge("users", "roles")
