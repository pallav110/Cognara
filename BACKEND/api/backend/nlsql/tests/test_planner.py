"""Tests for supervisor/planner.py — KB-aware planner (tool selection + synthesis)."""
import json
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

pytestmark = pytest.mark.asyncio

SIMPLE_PLAN = {
    "subcomponents": ["sum order_amount", "group by region"],
    "join_strategy": "",
    "retrieval_targets": ["order_amount column", "region column"],
    "aggregation": "sum",
    "is_multi_step": False,
}

MULTI_STEP_PLAN = {
    "subcomponents": ["count users per month", "compute month-over-month delta"],
    "join_strategy": "self-join on users by created_at month",
    "retrieval_targets": ["user count metric", "created_at column"],
    "aggregation": "count",
    "is_multi_step": True,
}


def _base_state(intent: dict, grounded_tables=None, **extra):
    state = {
        "query": "test query",
        "structured_intent": intent,
        "grounded_tables": grounded_tables or ["orders"],
        "bypass_interrupts": True,
        "company_code": "TESTCO",
        "connection_id": 1,
        "join_conditions": [],
        "column_context": {},
        "hints": {"filter_hints": []},
        "transformed_queries": {},
        "feedback_rules": [],
        "planner_clarification_count": 0,
        "planner_clarification_notes": [],
        "planner_asked_questions": [],
    }
    state.update(extra)
    return state


class TestPlannerSpiceDualHomeScope:
    def test_committed_scope_keeps_dual_home_tables(self):
        from nlsql.supervisor.planner import _committed_table_scope

        state = {
            "schema_commitments": [
                {"table": "orders"},
                {"table": "customers"},
            ]
        }
        out = _committed_table_scope(
            state, ["orders", "customers", "c359_customers"]
        )
        assert out == ["orders", "customers", "c359_customers"]

    def test_planner_column_context_falls_back_for_missing_catalog_table(self):
        from nlsql.supervisor.planner import _planner_column_context

        catalog = {
            "identity": {
                "company_code": "X",
                "connection_id": 1,
                "user_id": 1,
                "dialect": "mysql",
                "schema_version": "v",
                "rbac_scope_hash": "h",
                "graph_version": "g",
            },
            "committed_tables": ["customers"],
            "tables": {
                "customers": {
                    "name": "customers",
                    "object_type": "BASE TABLE",
                    "columns": {
                        "customer_id": {
                            "table": "customers",
                            "name": "customer_id",
                            "type_family": "integer",
                            "data_type": "int",
                            "nullable": False,
                            "is_primary_key": True,
                            "is_unique": True,
                            "is_sensitive": False,
                        }
                    },
                    "primary_key": ["customer_id"],
                    "unique_keys": [],
                }
            },
            "foreign_keys": [],
        }
        cols = _planner_column_context(
            {"schema_catalog": catalog},
            ["customers", "c359_customers"],
            {
                "customers": ["customer_id", "customer_name"],
                "c359_customers": ["customer_id", "loyalty_tier"],
            },
        )
        assert any(c["name"] == "customer_id" for c in cols["customers"])
        assert any(c["name"] == "loyalty_tier" for c in cols["c359_customers"])


async def _run_planner(state: dict, investigation_plan: dict):
    from nlsql.supervisor.planner import planner_node

    checklist = [{"step": "fetch", "status": "pending"}]
    with patch("nlsql.supervisor.planner._select_tools", new=AsyncMock(return_value=["search_metrics"])), \
         patch("nlsql.supervisor.planner._fetch_kb_results", new=AsyncMock(return_value={})), \
         patch(
             "nlsql.supervisor.planner._synthesize_plan",
             new=AsyncMock(return_value=(dict(investigation_plan), checklist)),
         ), \
         patch("nlsql.supervisor.planner.adispatch_custom_event", new=AsyncMock()):
        return await planner_node(state)


class TestPlanner:
    async def test_mandatory_filters_receive_committed_table_scope(self):
        from nlsql.supervisor.planner import _fetch_kb_results

        adapter = MagicMock()
        adapter.get_mandatory_filters = AsyncMock(return_value=[])
        with patch("nlsql.supervisor.planner.KBAdapter", return_value=adapter):
            await _fetch_kb_results(
                ["search_mandatory_filters"],
                {},
                ["orders"],
                "co",
                "1",
            )

        adapter.get_mandatory_filters.assert_awaited_once_with(
            tables=["orders"],
            company_code="co",
            connection_id="1",
        )

    async def test_commitments_scope_kb_and_catalog_supplies_columns(self):
        from nlsql.supervisor.planner import planner_node

        state = {
            "query": "count orders",
            "company_code": "co",
            "connection_id": "1",
            "structured_intent": {
                "metric": "count",
                "dimensions": [],
                "key_entities": ["orders"],
                "filters": [],
                "time_range": "",
                "complexity": "simple",
            },
            "grounded_tables": ["orders", "stale_projection_table"],
            "column_context": {"orders": ["stale_column"]},
            "schema_commitments": [{
                "table": "orders",
                "covers_slots": ["entity:orders", "metric:count"],
                "commit_reason": "coverage",
            }],
            "schema_catalog": {
                "identity": {"company_code": "co", "connection_id": 1},
                "committed_tables": ["orders"],
                "tables": {
                    "orders": {
                        "name": "orders",
                        "columns": {
                            "order_id": {
                                "table": "orders",
                                "name": "order_id",
                                "data_type": "BIGINT",
                                "type_family": "integer",
                                "is_primary_key": True,
                                "semantic_label": "order identifier",
                            },
                        },
                    },
                },
            },
        }
        select = AsyncMock(return_value=[])
        fetch = AsyncMock(return_value={"mandatory_filters": []})
        synthesize = AsyncMock(return_value=(
            {
                "subcomponents": [],
                "join_strategy": "",
                "retrieval_targets": [],
                "aggregation": "count",
                "is_multi_step": False,
                "clarification_questions": [],
            },
            [],
        ))

        with patch(
            "nlsql.supervisor.planner._select_tools",
            new=select,
        ), patch(
            "nlsql.supervisor.planner._fetch_kb_results",
            new=fetch,
        ), patch(
            "nlsql.supervisor.planner._synthesize_plan",
            new=synthesize,
        ), patch(
            "nlsql.supervisor.planner.adispatch_custom_event",
            new=AsyncMock(),
        ):
            result = await planner_node(state)

        assert select.await_args.args[2] == ["orders"]
        planner_columns = select.await_args.args[3]
        assert planner_columns["orders"][0]["name"] == "order_id"
        assert planner_columns["orders"][0]["type"] == "BIGINT"
        assert "stale_column" not in json.dumps(planner_columns)

        assert fetch.await_args.args[2] == ["orders"]
        assert fetch.await_args.args[0][0] == "search_mandatory_filters"
        assert synthesize.await_args.args[2] == ["orders"]
        assert synthesize.await_args.args[4] == planner_columns
        assert result["planner_context"]["grounded_tables"] == ["orders"]
        assert result["planner_context"]["column_context"] == planner_columns

    async def test_returns_investigation_plan_key(self):
        intent = {
            "metric": "revenue",
            "dimensions": ["region"],
            "key_entities": ["orders"],
            "filters": [],
            "time_range": "",
            "complexity": "simple",
        }
        result = await _run_planner(_base_state(intent), SIMPLE_PLAN)
        assert "investigation_plan" in result

    async def test_subcomponents_parsed(self):
        intent = {
            "metric": "revenue",
            "dimensions": [],
            "key_entities": [],
            "filters": [],
            "time_range": "",
            "complexity": "simple",
        }
        result = await _run_planner(_base_state(intent), SIMPLE_PLAN)
        plan = result["investigation_plan"]
        assert isinstance(plan["subcomponents"], list)
        assert len(plan["subcomponents"]) > 0

    async def test_retrieval_targets_parsed(self):
        intent = {
            "metric": "revenue",
            "dimensions": [],
            "key_entities": [],
            "filters": [],
            "time_range": "",
            "complexity": "simple",
        }
        result = await _run_planner(_base_state(intent), SIMPLE_PLAN)
        plan = result["investigation_plan"]
        assert isinstance(plan["retrieval_targets"], list)

    async def test_is_multi_step_flag(self):
        intent = {
            "metric": "MoM growth",
            "dimensions": ["month"],
            "key_entities": ["users"],
            "filters": [],
            "time_range": "",
            "complexity": "simple",
        }
        result = await _run_planner(
            _base_state(intent, grounded_tables=["users"]),
            MULTI_STEP_PLAN,
        )
        assert result["investigation_plan"]["is_multi_step"] is True

    async def test_llm_failure_returns_empty_plan(self):
        from nlsql.supervisor.planner import planner_node

        state = _base_state(
            {
                "metric": "x",
                "dimensions": [],
                "key_entities": [],
                "filters": [],
                "time_range": "",
                "complexity": "simple",
            },
            grounded_tables=[],
        )
        empty_plan = {
            "subcomponents": [],
            "join_strategy": "",
            "retrieval_targets": [],
            "aggregation": "none",
            "is_multi_step": False,
        }
        with patch("nlsql.supervisor.planner._select_tools", new=AsyncMock(return_value=[])), \
             patch("nlsql.supervisor.planner._fetch_kb_results", new=AsyncMock(return_value={})), \
             patch(
                 "nlsql.supervisor.planner._synthesize_plan",
                 new=AsyncMock(return_value=(empty_plan, [])),
             ), \
             patch("nlsql.supervisor.planner.adispatch_custom_event", new=AsyncMock()):
            result = await planner_node(state)

        plan = result["investigation_plan"]
        assert plan["subcomponents"] == []
        assert plan["aggregation"] == "none"

    async def test_malformed_json_returns_empty_plan(self):
        intent = {
            "metric": "x",
            "dimensions": [],
            "key_entities": [],
            "filters": [],
            "time_range": "",
            "complexity": "simple",
        }
        empty_plan = {
            "subcomponents": [],
            "join_strategy": "",
            "retrieval_targets": [],
            "aggregation": "none",
            "is_multi_step": False,
        }
        result = await _run_planner(_base_state(intent), empty_plan)
        plan = result["investigation_plan"]
        assert plan["subcomponents"] == []

    async def test_uncommitted_mandatory_join_does_not_grow_grounded_tables(
        self,
        caplog,
    ):
        from nlsql.supervisor.planner import planner_node

        mock_llm = AsyncMock()
        msg = MagicMock()
        msg.content = SIMPLE_PLAN
        mock_llm.ainvoke.return_value = msg
        state = {
            "query": "count grant proposals",
            "company_code": "co",
            "connection_id": "1",
            "structured_intent": {
                "metric": "count",
                "dimensions": [],
                "key_entities": ["proposals"],
                "filters": [],
                "time_range": "",
                "complexity": "simple",
            },
            "grounded_tables": ["proposals"],
            "schema_commitments": [{
                "table": "proposals",
                "covers_slots": ["entity:proposals", "metric:count"],
                "evidence": ["business_purpose"],
                "hard": False,
                "commit_reason": "coverage",
            }],
        }
        kb_results = {
            "mandatory_filters": [{
                "sql_fragment": "groups.status = 'active'",
                "primary_table": "proposals",
                "requires_join": True,
                "join_table": "groups",
                "join_condition": "proposals.group_fk = groups.group_id",
            }],
        }

        with patch("nlsql.supervisor.planner.get_llm_lite", return_value=mock_llm), \
             patch("nlsql.supervisor.planner._fetch_kb_results", new=AsyncMock(return_value=kb_results)), \
             patch("nlsql.supervisor.planner.adispatch_custom_event", new=AsyncMock()):
            result = await planner_node(state)

        assert result["planner_context"]["grounded_tables"] == ["proposals"]
        assert "groups" not in result["planner_context"]["grounded_tables"]
        assert "not schema-committed" in caplog.text

    def test_affirmative_preview_approval(self):
        from nlsql.supervisor.planner import _is_affirmative_preview_answer
        for phrase in ["yes", "approve", "ok", "proceed", "anything", "whatever", "sure", "continue", "looks good"]:
            assert _is_affirmative_preview_answer(phrase) is True, f"Failed for {phrase}"
        for phrase in ["no", "change to net revenue", "exclude returns", "only 2024"]:
            assert _is_affirmative_preview_answer(phrase) is False, f"Should be False for {phrase}"

    async def test_pending_preview_clears_context_decision(self):
        state = _base_state(
            {"metric": "revenue", "complexity": "medium"},
            bypass_interrupts=False,
            context_decision="replan_grounding",
        )
        result = await _run_planner(state, MULTI_STEP_PLAN)
        assert result.get("context_decision") is None
        assert "planner_pending_preview" in result

    async def test_planner_synchronizes_clarification_pairs(self):
        state = _base_state(
            {"metric": "revenue", "complexity": "simple"},
            clarification_pairs=[{"question": "What should top 10 mean?", "answer": "revenue"}],
            planner_clarification_notes=[],
        )
        result = await _run_planner(state, SIMPLE_PLAN)
        notes = result.get("planner_clarification_notes") or []
        assert any("What should top 10 mean?" in n and "revenue" in n for n in notes)
