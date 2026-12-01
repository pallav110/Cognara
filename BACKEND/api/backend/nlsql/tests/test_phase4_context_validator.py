"""Tests for supervisor/phase4_context_validator.py — fix #8 (merge_conflicts)."""
import json
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

pytestmark = pytest.mark.asyncio


async def _run_phase4(state_kw: dict, llm_content=None, intent_refresh_result=None):
    from nlsql.supervisor.phase4_context_validator import phase4_context_validator_node

    state = {
        "replan_count": 0,
        "structured_intent": {"metric": "revenue", "complexity": "simple"},
        "schema_agent_result": {"orders": {"ddl": "CREATE TABLE orders...", "columns": [], "derived_logic": []}},
        "kb_agent_result": {"joins": [], "metrics": [], "constraints": [], "business_rules": [], "mandatory_filters": [], "kpis": []},
        "assembled_context": "context text",
        "merge_conflicts": [],
        "grounded_tables": ["orders"],
        "feedback_agent_result": [],
    }
    state.update(state_kw)

    mock_llm = AsyncMock()
    if llm_content:
        msg = MagicMock(); msg.content = llm_content
        mock_llm.ainvoke.return_value = msg

    classified = {
        "gap_class": "UNRESOLVED_GOVERNED_CONTEXT",
        "code": "UNRESOLVED_GOVERNED_CONTEXT",
        "blocking_reasons": [],
        "force_reground": False,
        "force_tables": [],
        "metric_options": [],
        "user_message": (
            "I found relevant schema, but I still cannot prove a safe query after "
            "the allowed clarification attempts. Please name the measure, breakdown, "
            "or relationship you want to use."
        ),
        "phase4_block_reason": "UNRESOLVED_GOVERNED_CONTEXT",
    }

    with patch("nlsql.supervisor.phase4_context_validator.get_llm_lite", return_value=mock_llm), \
         patch("nlsql.supervisor.phase4_context_validator.adispatch_custom_event", new=AsyncMock()), \
         patch("nlsql.supervisor.phase4_context_validator.request_clarification", new=AsyncMock(return_value="user answer")), \
         patch("nlsql.supervisor.phase4_context_validator.refresh_intent_after_clarification", new=AsyncMock(return_value=intent_refresh_result or {})), \
         patch("nlsql.intent_refresh.adispatch_custom_event", new=AsyncMock()), \
         patch(
             "nlsql.supervisor.phase4_failure.classify_phase4_failure_lite",
             new=AsyncMock(return_value=classified),
         ):
        return await phase4_context_validator_node(state)


class TestPhase4ContextValidator:
    async def test_simple_with_schema_fast_proceeds(self):
        result = await _run_phase4({})
        assert result["context_decision"] == "proceed"

    async def test_max_replan_forces_proceed(self):
        result = await _run_phase4({"replan_count": 1})
        assert result["context_decision"] == "proceed"

    async def test_max_replan_with_join_planning_failed_blocks(self):
        result = await _run_phase4({
            "replan_count": 1,
            "join_planning_failed": True,
            "grounded_tables": ["orders", "customers"],
        })
        assert result["context_decision"] == "blocked"
        assert result["validation_errors"] == ["UNRESOLVED_GOVERNED_CONTEXT"]
        assert "phase4_pending_clarification" not in result

    async def test_join_planning_failed_first_attempt_regrounds(self):
        result = await _run_phase4({
            "replan_count": 0,
            "join_planning_failed": True,
            "grounded_tables": ["orders", "customers"],
            "structured_intent": {"metric": "revenue", "complexity": "complex"},
        })
        assert result["context_decision"] == "replan_grounding"
        assert result["replan_count"] == 1
        assert "phase4_pending_clarification" not in result

    async def test_max_replan_ignores_stale_gaps_after_successful_commitment(self):
        result = await _run_phase4({
            "replan_count": 1,
            "commitment_status": "success",
            "context_gaps": ["old metric was unresolved"],
            "context_conflicts": ["old conflict"],
            "gap_fill_instructions": "old instructions",
        })
        assert result["context_decision"] == "proceed"
        assert result["context_gaps"] == []
        assert result["context_conflicts"] == []

    @pytest.mark.parametrize("status", ["abstain", "unproved_join"])
    async def test_max_replan_keeps_unproved_commitments_blocked(self, status):
        result = await _run_phase4({
            "replan_count": 1,
            "commitment_status": status,
            "grounded_tables": ["products", "order_items"],
        })
        assert result["context_decision"] == "blocked"

    async def test_merge_conflicts_trigger_replan_without_llm(self):
        # #8: deterministic — conflicts from phase2 must trigger replan immediately
        result = await _run_phase4({
            "merge_conflicts": ["Tables with no join path: customers"],
            "structured_intent": {"metric": "revenue", "complexity": "complex"},  # force non-fast path
        })
        assert result["context_decision"] == "replan"
        assert result["replan_count"] == 1
        assert "gap_fill_instructions" in result
        assert "customers" in result["gap_fill_instructions"]

    async def test_merge_conflicts_produce_context_conflicts(self):
        result = await _run_phase4({
            "merge_conflicts": ["Tables with no join path: customers"],
            "structured_intent": {"metric": "x", "complexity": "complex"},
        })
        assert len(result["context_conflicts"]) > 0

    async def test_llm_replan_decision(self):
        llm_resp = json.dumps({
            "gaps": ["missing join path for products"],
            "conflicts": [],
            "decision": "replan",
            "gap_fill_instructions": "fetch joins for products table",
            "clarification_question": "",
            "reasoning": "need join",
        })
        result = await _run_phase4(
            {"structured_intent": {"metric": "x", "complexity": "complex"}, "merge_conflicts": []},
            llm_content=llm_resp,
        )
        assert result["context_decision"] == "replan_grounding"
        assert result["planner_reviewed_plan_fingerprint"] == ""

    async def test_llm_replan_kb_gap_stays_on_planner(self):
        llm_resp = json.dumps({
            "gaps": ["missing KPI definition for net revenue"],
            "conflicts": [],
            "decision": "replan",
            "gap_fill_instructions": "fetch KPI metadata for net revenue",
            "clarification_question": "",
            "reasoning": "need KPI",
        })
        result = await _run_phase4(
            {"structured_intent": {"metric": "x", "complexity": "complex"}, "merge_conflicts": []},
            llm_content=llm_resp,
        )
        assert result["context_decision"] == "replan"

    async def test_llm_schema_gap_matches_trace_units_sold(self):
        llm_resp = json.dumps({
            "gaps": [
                "step 1: missing sales or order line item table schema, "
                "product identifier column, and units sold quantity column"
            ],
            "conflicts": [],
            "uncovered_steps": [1],
            "decision": "replan",
            "gap_fill_instructions": "ground sales_order_items for units sold",
            "clarification_question": "",
            "reasoning": "missing fact table",
        })
        result = await _run_phase4(
            {
                "structured_intent": {"metric": "units sold", "complexity": "complex"},
                "grounded_tables": ["products"],
                "available_tables": ["products", "sales_order_items", "orders"],
                "merge_conflicts": [],
            },
            llm_content=llm_resp,
        )
        assert result["context_decision"] == "replan_grounding"
        joined_hints = " ".join(result["hints"]["table_hints"]).casefold()
        assert "sales_order_items" in joined_hints or "products" in joined_hints

    async def test_max_replan_blocks_unresolved_schema_gaps(self):
        result = await _run_phase4({
            "replan_count": 1,
            "commitment_status": "success",
            "grounded_tables": ["products"],
            "context_gaps": [
                "step 1: missing sales or order line item table schema"
            ],
        })
        assert result["context_decision"] == "blocked"
        assert result["validation_errors"] == ["UNRESOLVED_GOVERNED_CONTEXT"]

    async def test_llm_proceed_decision(self):
        llm_resp = json.dumps({
            "gaps": [],
            "conflicts": [],
            "decision": "proceed",
            "gap_fill_instructions": "",
            "clarification_question": "",
            "reasoning": "all good",
        })
        result = await _run_phase4(
            {"structured_intent": {"metric": "x", "complexity": "complex"}, "merge_conflicts": []},
            llm_content=llm_resp,
        )
        assert result["context_decision"] == "proceed"

    async def test_llm_failure_defaults_to_proceed(self):
        from nlsql.supervisor.phase4_context_validator import phase4_context_validator_node

        mock_llm = AsyncMock()
        mock_llm.ainvoke.side_effect = Exception("LLM timeout")

        state = {
            "replan_count": 0,
            "structured_intent": {"metric": "x", "complexity": "complex"},
            "schema_agent_result": {"orders": {}},
            "kb_agent_result": {},
            "assembled_context": "ctx",
            "merge_conflicts": [],
            "grounded_tables": ["orders"],
            "feedback_agent_result": [],
        }

        with patch("nlsql.supervisor.phase4_context_validator.get_llm_lite", return_value=mock_llm), \
             patch("nlsql.supervisor.phase4_context_validator.adispatch_custom_event", new=AsyncMock()), \
             patch("nlsql.supervisor.phase4_context_validator.request_clarification", new=AsyncMock(return_value="x")):
            result = await phase4_context_validator_node(state)

        assert result["context_decision"] == "proceed"

    # ── Phase 4: Bound Phase4 Replan Planner Loops ─────────────────────────────

    async def test_pending_clarification_returns_replan_planner(self):
        # complexity=complex to bypass fast-proceed; pending fires before LLM
        result = await _run_phase4({
            "structured_intent": {"metric": "revenue", "complexity": "complex"},
            "phase4_pending_clarification": {
                "question": "Did you mean gross or net revenue?",
                "context": {"gaps": [], "conflicts": []},
            },
            "planner_clarification_notes": [],
        })
        assert result["context_decision"] == "replan_planner"
        assert result["phase4_pending_clarification"] is None
        assert result["plan_approved"] is False

    async def test_pending_clarification_increments_replan_count(self):
        result = await _run_phase4({
            "replan_count": 0,
            "structured_intent": {"metric": "revenue", "complexity": "complex"},
            "phase4_pending_clarification": {
                "question": "Which date range?",
                "context": {},
            },
        })
        assert result["replan_count"] == 1

    async def test_replan_cap_blocks_unresolved_pending_clarification(self):
        result = await _run_phase4({
            "replan_count": 1,
            "structured_intent": {"metric": "revenue", "complexity": "complex"},
            "phase4_pending_clarification": {
                "question": "Which date range?",
                "context": {},
            },
        })
        assert result["context_decision"] == "blocked"

    async def test_pending_clarification_increments_replan_count_from_zero(self):
        result = await _run_phase4({
            "replan_count": 0,
            "structured_intent": {"metric": "revenue", "complexity": "complex"},
            "phase4_pending_clarification": {
                "question": "What metric?",
                "context": {},
            },
        })
        assert result["replan_count"] == 1

    async def test_join_clarification_resolved_keeps_replan_count(self):
        result = await _run_phase4({
            "replan_count": 1,
            "join_planning_failed": True,
            "grounded_tables": ["orders", "customers"],
            "structured_intent": {"metric": "revenue", "complexity": "complex"},
            "phase4_pending_clarification": {
                "question": "Which tables did you mean?",
                "context": {
                    "reason": "join_planning_failed",
                    "tables": ["orders", "customers"],
                },
            },
        })
        assert result["context_decision"] == "replan_planner"
        assert result["replan_count"] == 1

    async def test_metric_or_entity_clarification_regrounds_before_planning(self):
        """A clarification expands customers through orders to order_payments."""
        refreshed = {
            "structured_intent": {
                "metric": "customer payment value",
                "key_entities": ["customers", "orders", "order_payments"],
                "complexity": "complex",
            },
        }
        result = await _run_phase4({
            "structured_intent": {
                "metric": "customers",
                "key_entities": ["customers"],
                "complexity": "complex",
            },
            "phase4_pending_clarification": {
                "question": "Which customer metric?",
                "context": {},
            },
            "context_gaps": ["old incomplete grounding"],
            "context_conflicts": ["old conflict"],
            "gap_fill_instructions": "old instructions",
        }, intent_refresh_result=refreshed)
        assert result["context_decision"] == "replan_grounding"
        assert result["structured_intent"] == refreshed["structured_intent"]
        assert result["context_gaps"] == []
        assert result["context_conflicts"] == []
        assert result["gap_fill_instructions"] == ""

    async def test_units_sold_clarification_regrounds_products_and_order_items(self):
        refreshed = {
            "structured_intent": {
                "metric": "number of units sold",
                "key_entities": ["products", "order_items"],
                "complexity": "medium",
            },
        }
        result = await _run_phase4({
            "structured_intent": {
                "metric": "sales",
                "key_entities": ["products"],
                "complexity": "medium",
            },
            "phase4_pending_clarification": {
                "question": "What do you mean by sales?",
                "context": {},
            },
        }, intent_refresh_result=refreshed)
        assert result["context_decision"] == "replan_grounding"

    async def test_phase4_clarification_pending_does_not_increment_replan_count(self):
        # LLM returns replan_planner → node stores pending clarification and returns
        # phase4_clarification_pending WITHOUT incrementing replan_count (routes back
        # to phase4 only, not to planner).
        llm_resp = json.dumps({
            "gaps": [],
            "conflicts": ["plan references metric not in context"],
            "uncovered_steps": [],
            "decision": "replan_planner",
            "gap_fill_instructions": "",
            "clarification_question": "Did you mean gross or net revenue?",
            "reasoning": "conflict found",
        })
        result = await _run_phase4(
            {
                "replan_count": 0,
                "structured_intent": {"metric": "revenue", "complexity": "complex"},
                "merge_conflicts": [],
            },
            llm_content=llm_resp,
        )
        assert result["context_decision"] == "phase4_clarification_pending"
        # replan_count must NOT be incremented at this stage
        assert result.get("replan_count") in (None, 0)

    async def test_max_replan_guard_fires_before_pending_clarification(self):
        # An unanswered clarification is unsafe context.  At the bounded retry
        # cap the path must stop rather than silently continue to SQL.
        result = await _run_phase4({
            "replan_count": 1,
            "phase4_pending_clarification": {
                "question": "Some question",
                "context": {},
            },
        })
        assert result["context_decision"] == "blocked"

    async def test_clarification_pairs_included_in_llm_prompt(self):
        llm_resp = json.dumps({
            "gaps": [],
            "conflicts": [],
            "decision": "proceed",
        })
        with patch("nlsql.supervisor.phase4_context_validator.get_llm_lite") as mock_get_llm:
            mock_llm = AsyncMock()
            msg = MagicMock()
            msg.content = llm_resp
            mock_llm.ainvoke.return_value = msg
            mock_get_llm.return_value = mock_llm

            state_kw = {
                "structured_intent": {"metric": "revenue", "complexity": "complex"},
                "execution_checklist": [{"step": 1, "objective": "do something"}],
                "clarification_pairs": [{"question": "What should top 10 mean?", "answer": "revenue"}],
                "planner_clarification_notes": [],
            }

            from nlsql.supervisor.phase4_context_validator import phase4_context_validator_node
            state = {
                "replan_count": 0,
                "schema_agent_result": {"orders": {"ddl": "CREATE TABLE orders...", "columns": [], "derived_logic": []}},
                "kb_agent_result": {"joins": [], "metrics": [], "constraints": [], "business_rules": [], "mandatory_filters": [], "kpis": []},
                "assembled_context": "context text",
                "merge_conflicts": [],
                "grounded_tables": ["orders"],
                "feedback_agent_result": [],
            }
            state.update(state_kw)

            with patch("nlsql.supervisor.phase4_context_validator.adispatch_custom_event", new=AsyncMock()):
                await phase4_context_validator_node(state)

            assert mock_llm.ainvoke.called
            prompt_user_msg = mock_llm.ainvoke.call_args[0][0][1]["content"]
            assert "Question: What should top 10 mean? | User Answer: revenue" in prompt_user_msg


class TestRouteAfterPhase4:
    def test_replan_planner_routes_to_planner(self):
        from nlsql.supervisor.graph import _route_after_phase4
        assert _route_after_phase4({"context_decision": "replan_planner"}) == "planner"

    def test_phase4_clarification_pending_routes_to_phase4(self):
        from nlsql.supervisor.graph import _route_after_phase4
        assert _route_after_phase4({"context_decision": "phase4_clarification_pending"}) == "phase4_context_validator"

    def test_blocked_routes_to_end(self):
        from langgraph.graph import END
        from nlsql.supervisor.graph import _route_after_phase4
        assert _route_after_phase4({"context_decision": "blocked"}) == END

    def test_replan_routes_to_planner(self):
        from nlsql.supervisor.graph import _route_after_phase4
        assert _route_after_phase4({"context_decision": "replan", "replan_count": 1}) == "planner"

    def test_replan_grounding_routes_to_grounding(self):
        from nlsql.supervisor.graph import _route_after_phase4
        assert _route_after_phase4({"context_decision": "replan_grounding"}) == "grounding"

    def test_proceed_routes_to_phase5(self):
        from nlsql.supervisor.graph import _route_after_phase4
        assert _route_after_phase4({"context_decision": "proceed"}) == "phase5_sql_gen"

    def test_proceed_with_join_planning_failed_ends_without_sql(self):
        from nlsql.supervisor.graph import _route_after_phase4
        from langgraph.graph import END
        assert _route_after_phase4({
            "context_decision": "proceed",
            "join_planning_failed": True,
        }) == END

    def test_replan_planner_cap_with_join_failed_ends_without_sql(self):
        from nlsql.supervisor.graph import _route_after_phase4
        from langgraph.graph import END
        assert _route_after_phase4({
            "context_decision": "replan_planner",
            "replan_count": 3,
            "join_planning_failed": True,
        }) == END
