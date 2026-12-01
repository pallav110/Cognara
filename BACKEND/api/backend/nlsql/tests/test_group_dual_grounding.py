"""Fixture tests for group dual-grounding → single vs multi-hop routing."""

from __future__ import annotations

import pytest

from nlsql.group_grounding import (
    apply_group_post_grounding,
    grounded_connection_ids_from_bindings,
    has_approved_join_path,
    resolve_grounded_bindings,
    route_group_after_grounding,
    route_outer_after_supervisor_group,
    tag_kb_rows,
)
from nlsql.supervisor.group_hop_planner import _fallback_hop_plan


def _schema_card(*, with_edge: bool = True) -> dict:
    edges = []
    if with_edge:
        edges.append(
            {
                "from_connection_id": 1,
                "from_table": "orders",
                "from_field": "user_id",
                "to_connection_id": 2,
                "to_table": "users",
                "to_field": "id",
                "status": "auto_approved",
            }
        )
    return {
        "members": [
            {
                "connection_id": 1,
                "engine": "mysql",
                "tables": {"orders": {"columns": ["id", "user_id"]}},
            },
            {
                "connection_id": 2,
                "engine": "mongodb",
                "tables": {"users": {"columns": ["id", "name"]}},
            },
        ],
        "join_edges": edges,
    }


class TestGroupGroundingHelpers:
    def test_tag_and_distinct_connection_ids(self):
        a = tag_kb_rows([{"table": "orders", "score": 0.9}], connection_id=1, engine="mysql")
        b = tag_kb_rows([{"table": "users", "score": 0.8}], connection_id=2, engine="mongodb")
        # Only committed grounded tables count — retrieval hits on other tables ignored
        bindings = resolve_grounded_bindings(
            ["orders", "users"],
            schema_card=_schema_card(),
            preexisting_bindings=a + b,
        )
        ids = grounded_connection_ids_from_bindings(bindings)
        assert ids == [1, 2]
        assert all("connection_id" in row for row in bindings)

    def test_bindings_ignore_uncommitted_retrieval_hits(self):
        preexisting = [
            {"table": "orders", "connection_id": 1, "engine": "mysql"},
            {"table": "customer_summary", "connection_id": 2, "engine": "mysql"},
            {"table": "sales", "connection_id": 2, "engine": "mysql"},
        ]
        bindings = resolve_grounded_bindings(
            ["orders"],
            schema_card=_schema_card(),
            preexisting_bindings=preexisting,
        )
        assert [b["table"] for b in bindings] == ["orders"]
        assert grounded_connection_ids_from_bindings(bindings) == [1]
        out = apply_group_post_grounding(
            {
                "group_id": 9,
                "grounded_connection_ids": grounded_connection_ids_from_bindings(bindings),
                "group_member_connection_ids": [1, 2],
                "group_schema_card": _schema_card(),
            }
        )
        assert out["group_execution_mode"] == "single"
        assert out["connection_id"] == "1"

    def test_join_path_requires_approved_edge(self):
        assert has_approved_join_path([1, 2], _schema_card(with_edge=True)) is True
        assert has_approved_join_path([1, 2], _schema_card(with_edge=False)) is False

    def test_single_ground_pins_connection(self):
        state = {
            "group_id": 9,
            "grounded_connection_ids": [1],
            "group_member_connection_ids": [1, 2],
            "group_schema_card": _schema_card(),
        }
        out = apply_group_post_grounding(state)
        assert out["group_execution_mode"] == "single"
        assert out["connection_id"] == "1"
        assert out.get("group_join_blocked") is None

    def test_dual_ground_with_edge_is_multi_hop(self):
        state = {
            "group_id": 9,
            "grounded_connection_ids": [1, 2],
            "group_schema_card": _schema_card(with_edge=True),
        }
        out = apply_group_post_grounding(state)
        assert out["group_execution_mode"] == "multi_hop"
        assert out.get("group_join_blocked") is None

    def test_dual_ground_without_edge_blocks(self):
        state = {
            "group_id": 9,
            "grounded_connection_ids": [1, 2],
            "group_schema_card": _schema_card(with_edge=False),
        }
        out = apply_group_post_grounding(state)
        assert out["group_join_blocked"]["code"] == "NO_JOIN_PATH"
        assert out["final_response"]
        assert out["generated_sql"] == ""
        assert out["hop_plan"] == []

    def test_non_group_noop(self):
        assert apply_group_post_grounding({"grounded_connection_ids": [1, 2]}) == {}


class TestGroupRouteAfterGrounding:
    def test_single_routes_to_planner(self):
        assert (
            route_group_after_grounding(
                {
                    "group_id": 9,
                    "grounded_tables": ["orders"],
                    "grounded_connection_ids": [1],
                    "group_execution_mode": "single",
                }
            )
            == "planner"
        )

    def test_multi_hop_routes_to_hop_planner(self):
        assert (
            route_group_after_grounding(
                {
                    "group_id": 9,
                    "grounded_tables": ["orders", "users"],
                    "grounded_connection_ids": [1, 2],
                    "group_execution_mode": "multi_hop",
                }
            )
            == "group_hop_planner"
        )

    def test_no_edge_routes_to_end(self):
        assert (
            route_group_after_grounding(
                {
                    "group_id": 9,
                    "grounded_tables": ["orders", "users"],
                    "grounded_connection_ids": [1, 2],
                    "group_execution_mode": "multi_hop",
                    "group_join_blocked": {"code": "NO_JOIN_PATH", "message": "blocked"},
                }
            )
            == "end"
        )

    def test_non_group_still_none(self):
        assert (
            route_group_after_grounding(
                {
                    "grounded_tables": ["orders"],
                    "connection_id": "1",
                }
            )
            is None
        )


class TestOuterMultiHopRoute:
    def test_hop_plan_routes_to_group_hop_executer(self):
        assert (
            route_outer_after_supervisor_group(
                {
                    "group_execution_mode": "multi_hop",
                    "hop_plan": [{"connection_id": 1, "sql_or_query": "SELECT 1"}],
                }
            )
            == "group_hop_executer"
        )

    def test_blocked_does_not_route_to_executer(self):
        assert (
            route_outer_after_supervisor_group(
                {
                    "group_execution_mode": "multi_hop",
                    "group_join_blocked": {"code": "NO_JOIN_PATH"},
                    "final_response": "cannot combine",
                    "generated_sql": "",
                    "hop_plan": [],
                }
            )
            is None
        )


class TestFallbackHopPlan:
    def test_builds_two_hops_along_edge(self):
        plan = _fallback_hop_plan(
            query="orders for users",
            bindings=[
                {"table": "orders", "connection_id": 1, "engine": "mysql"},
                {"table": "users", "connection_id": 2, "engine": "mongodb"},
            ],
            schema_card=_schema_card(with_edge=True),
            grounded_connection_ids=[1, 2],
        )
        assert plan is not None
        assert len(plan["hops"]) == 2
        assert {h["connection_id"] for h in plan["hops"]} == {1, 2}
        assert plan["join_edge"]["from_field"] == "user_id"

    def test_no_edge_returns_none(self):
        plan = _fallback_hop_plan(
            query="x",
            bindings=[],
            schema_card=_schema_card(with_edge=False),
            grounded_connection_ids=[1, 2],
        )
        assert plan is None


class TestHopMerge:
    def test_merge_frames_on_keys(self):
        from nlsql.post_graph.group_hop_executer import _merge_frames

        left = [{"id": 1, "name": "A"}, {"id": 2, "name": "B"}]
        right = [{"user_id": 1, "total": 10}, {"user_id": 1, "total": 20}]
        merged = _merge_frames(left, right, left_key="id", right_key="user_id")
        # left-join style: unmatched left row kept; matched expands to 2
        assert len(merged) == 3
        assert merged[0]["a_name"] == "A"
        assert merged[0]["b_total"] == 10
        assert merged[1]["b_total"] == 20
        assert "left_id" in merged[2]

    def test_merge_keys_prefer_the_hop_fields(self):
        from nlsql.post_graph.group_hop_executer import _merge_keys

        left, right = _merge_keys(
            [{"key_field": "customer_id"}, {"key_field": "id"}],
            {"from_field": "user_id", "to_field": "id"},
        )
        assert left == "customer_id"
        assert right == "id"


class TestHopPlannerGroundedScope:
    @pytest.mark.asyncio
    async def test_an_ungrounded_member_is_dropped_from_the_plan(self, monkeypatch):
        from nlsql.supervisor import group_hop_planner as planner

        async def _no_event(*args, **kwargs):
            return None

        class _LLM:
            async def ainvoke(self, _messages):
                class _R:
                    content = (
                        '{"hops": ['
                        '{"connection_id": 1, "engine": "mysql", "key_field": "id",'
                        ' "sql_or_query": "SELECT 1"},'
                        '{"connection_id": 2, "engine": "mysql", "key_field": "id",'
                        ' "sql_or_query": "SELECT 2"}'
                        "], \"join_edge\": {}}"
                    )

                return _R()

        monkeypatch.setattr(planner, "adispatch_custom_event", _no_event)
        monkeypatch.setattr("services.llm_provider.get_llm", lambda: _LLM())

        out = await planner.group_hop_planner_node(
            {
                "query": "orders",
                "group_schema_card": _schema_card(with_edge=True),
                "grounded_table_bindings": [
                    {"table": "orders", "connection_id": 1, "engine": "mysql"}
                ],
                "grounded_connection_ids": [1],
            }
        )

        assert out["group_execution_mode"] == "single"
        assert out["hop_plan"] == []
        assert out["connection_id"] == "1"
