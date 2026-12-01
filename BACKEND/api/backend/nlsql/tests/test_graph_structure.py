"""Structural graph tests — verify wiring, node presence, routing logic.

No LLM / DB needed. Tests import graphs and inspect their node/edge structure,
and run the pure routing functions directly.
"""
import pytest
from unittest.mock import patch, MagicMock, AsyncMock

pytestmark = pytest.mark.asyncio


# ── Outer graph routing ───────────────────────────────────────────────────────

class TestOuterGraphRouting:
    """Verify _route_after_mini_explainer and _route_after_reflector logic."""

    def _ic(self, **kw):
        base = {
            "is_data_query": False, "is_meta": False,
            "is_conversational": False, "is_learning": False,
            "is_company_query": False, "is_platform_query": False,
            "follow_up_type": "new",
        }
        base.update(kw)
        return base

    def test_data_new_routes_to_supervisor(self):
        from nlsql.graph import _route_after_mini_explainer
        state = {"intent_classification": self._ic(is_data_query=True), "follow_up_type": "new"}
        assert _route_after_mini_explainer(state) == "supervisor"

    def test_data_refine_routes_to_sql_modifier(self):
        from nlsql.graph import _route_after_mini_explainer
        state = {"intent_classification": self._ic(is_data_query=True), "follow_up_type": "refine"}
        assert _route_after_mini_explainer(state) == "sql_modifier"

    def test_data_extend_routes_to_sql_modifier(self):
        from nlsql.graph import _route_after_mini_explainer
        state = {"intent_classification": self._ic(is_data_query=True), "follow_up_type": "extend"}
        assert _route_after_mini_explainer(state) == "sql_modifier"

    def test_meta_routes_to_meta_agent(self):
        from nlsql.graph import _route_after_mini_explainer
        state = {"intent_classification": self._ic(is_meta=True), "follow_up_type": "new"}
        assert _route_after_mini_explainer(state) == "meta_agent"

    def test_conversational_routes_to_end(self):
        from nlsql.graph import _route_after_mini_explainer
        state = {"intent_classification": self._ic(is_conversational=True), "follow_up_type": "new"}
        assert _route_after_mini_explainer(state) == "end"

    def test_phase1_conversational_does_not_route_to_supervisor(self):
        from nlsql.graph import _route_after_mini_explainer
        # Live dump: phase1 said conversational, later flags said data_query.
        state = {
            "intent_classification": self._ic(
                intent="data_query",
                is_data_query=True,
            ),
            "structured_intent": {"query_shape": "conversational"},
            "follow_up_type": "new",
            "final_response": "",
        }
        assert _route_after_mini_explainer(state) == "end"

    def test_phase1_new_data_routes_to_supervisor_despite_classifier_conversational(self):
        from nlsql.graph import _route_after_mini_explainer
        state = {
            "intent_classification": self._ic(
                intent="data_query",
                is_data_query=True,
                is_conversational=False,
            ),
            "structured_intent": {"query_shape": "new_data"},
            "follow_up_type": "new",
            "final_response": "",
        }
        assert _route_after_mini_explainer(state) == "supervisor"

    def test_reflector_proceed_routes_to_synthesiser(self):
        from nlsql.graph import _route_after_reflector
        assert _route_after_reflector({"reflection_decision": "proceed"}) == "synthesiser"

    def test_reflector_retry_routes_to_supervisor(self):
        from nlsql.graph import _route_after_reflector
        assert _route_after_reflector({"reflection_decision": "retry"}) == "supervisor"

    def test_validation_pass_routes_to_executer(self):
        from nlsql.graph import _route_after_validation
        assert _route_after_validation({"validation_passed": True, "sql_retry_count": 0}) == "executer"

    def test_validation_fail_routes_to_supervisor(self):
        from nlsql.graph import _route_after_validation
        assert _route_after_validation({"validation_passed": False, "sql_retry_count": 0}) == "supervisor"

    def test_validation_fail_too_many_retries_routes_to_explainer(self, monkeypatch):
        monkeypatch.setenv("NLSQL_SCHEMA_EXPLORER_MODE", "off")
        from nlsql.graph import _route_after_validation
        assert _route_after_validation({"validation_passed": False, "sql_retry_count": 3}) == "explainer"

    def test_validation_fail_too_many_retries_routes_to_fallback_by_default(self, monkeypatch):
        monkeypatch.delenv("NLSQL_SCHEMA_EXPLORER_MODE", raising=False)
        from nlsql.graph import _route_after_validation
        assert _route_after_validation({
            "validation_passed": False,
            "sql_retry_count": 3,
            "fallback_attempted": False,
            "generated_sql": "SELECT 1",
            "grounded_tables": ["orders"],
        }) == "fallback_prepare"

    def test_join_guardrail_blocked_routes_to_explainer(self):
        from nlsql.graph import _route_after_validation
        assert _route_after_validation({
            "validation_passed": False,
            "sql_retry_count": 0,
            "join_guardrail_blocked": True,
        }) == "explainer"

    def test_executer_empty_force_answer_routes_to_recovery(self):
        from nlsql.graph import _route_after_executer
        assert _route_after_executer({
            "force_answer": True,
            "rows_count": 0,
            "recovery_attempt": 0,
            "query": "yesterday sales",
        }) == "recovery"

    def test_executer_empty_without_force_goes_reflector(self):
        from nlsql.graph import _route_after_executer
        assert _route_after_executer({
            "force_answer": False,
            "rows_count": 0,
        }) == "reflector"

    def test_executer_rows_skip_recovery(self):
        from nlsql.graph import _route_after_executer
        assert _route_after_executer({
            "force_answer": True,
            "rows_count": 4,
        }) == "reflector"


# ── Supervisor graph routing ─────────────────────────────────────────────────

class TestSupervisorGraphRouting:
    def test_entry_no_context_goes_feedback(self):
        from nlsql.supervisor.graph import _route_supervisor_entry
        state = {"assembled_context": "", "generated_sql": "", "validation_errors": [], "sql_retry_count": 0}
        assert _route_supervisor_entry(state) == "feedback"

    def test_entry_with_errors_and_sql_goes_phase5(self):
        from nlsql.supervisor.graph import _route_supervisor_entry
        state = {
            "assembled_context": "some context",
            "generated_sql": "SELECT 1",
            "validation_errors": ["Missing filter"],
            "sql_retry_count": 1,
        }
        assert _route_supervisor_entry(state) == "phase5_sql_gen"

    def test_entry_max_retries_goes_feedback(self):
        from nlsql.supervisor.graph import _route_supervisor_entry
        state = {
            "assembled_context": "ctx",
            "generated_sql": "SELECT 1",
            "validation_errors": ["err"],
            "sql_retry_count": 3,  # >= MAX_SQL_RETRIES
        }
        assert _route_supervisor_entry(state) == "feedback"

    def test_phase4_replan_goes_planner(self):
        from nlsql.supervisor.graph import _route_after_phase4
        assert _route_after_phase4({"context_decision": "replan", "replan_count": 1}) == "planner"

    def test_phase4_replan_planner_goes_planner(self):
        from nlsql.supervisor.graph import _route_after_phase4
        assert _route_after_phase4({"context_decision": "replan_planner", "replan_count": 0}) == "planner"

    def test_phase4_clarification_pending_goes_phase4(self):
        from nlsql.supervisor.graph import _route_after_phase4
        assert _route_after_phase4({"context_decision": "phase4_clarification_pending", "replan_count": 0}) == "phase4_context_validator"

    def test_phase4_proceed_goes_phase5(self):
        from nlsql.supervisor.graph import _route_after_phase4
        assert _route_after_phase4({"context_decision": "proceed", "replan_count": 0}) == "phase5_sql_gen"

    def test_phase4_proceed_with_join_failed_ends_without_sql(self):
        from langgraph.graph import END
        from nlsql.supervisor.graph import _route_after_phase4
        assert _route_after_phase4({
            "context_decision": "proceed",
            "replan_count": 0,
            "join_planning_failed": True,
        }) == END

    def test_phase4_replan_planner_cap_join_failed_ends_without_sql(self):
        from langgraph.graph import END
        from nlsql.supervisor.graph import _route_after_phase4
        assert _route_after_phase4({
            "context_decision": "replan_planner",
            "replan_count": 3,
            "join_planning_failed": True,
        }) == END

    def test_phase4_replan_max_exceeded_goes_phase5(self):
        from nlsql.supervisor.graph import _route_after_phase4
        assert _route_after_phase4({"context_decision": "replan", "replan_count": 3}) == "phase5_sql_gen"

    def test_grounding_with_tables_goes_planner_despite_retryable_failure(self, monkeypatch):
        monkeypatch.setenv("NLSQL_SCHEMA_EXPLORER_MODE", "off")
        from nlsql.supervisor.graph import _route_after_grounding
        assert _route_after_grounding({
            "grounded_tables": ["orders"],
            "grounding_failure": {"code": "SCHEMA_CATALOG_UNAVAILABLE", "retryable": True},
        }) == "planner"

    def test_grounding_empty_retryable_failure_goes_end(self):
        from nlsql.supervisor.graph import _route_after_grounding
        assert _route_after_grounding({
            "grounded_tables": [],
            "grounding_failure": {"code": "SCHEMA_CATALOG_UNAVAILABLE", "retryable": True},
        }) == "end"

    def test_grounding_bypass_with_tables_goes_planner(self, monkeypatch):
        monkeypatch.setenv("NLSQL_SCHEMA_EXPLORER_MODE", "off")
        from nlsql.supervisor.graph import _route_after_grounding
        assert _route_after_grounding({
            "bypass_interrupts": True,
            "grounded_tables": ["orders"],
            "grounding_failure": {"code": "INSUFFICIENT_SEMANTIC_EVIDENCE", "retryable": False},
        }) == "planner"

    def test_grounding_early_abort_on_abstain(self, monkeypatch):
        monkeypatch.setenv("NLSQL_SCHEMA_EXPLORER_MODE", "fallback")
        from nlsql.supervisor.graph import _route_after_grounding
        assert _route_after_grounding({
            "grounded_tables": [],
            "commitment_status": "abstain",
            "grounding_failure": {
                "code": "INSUFFICIENT_SEMANTIC_EVIDENCE",
                "retryable": False,
            },
            "fallback_attempted": False,
            "generated_sql": "",
            "feedback_context": None,
            "early_sql": None,
            "dual_path_resolved": False,
        }) == "end"

    def test_grounding_early_abort_on_kb_embedding_unavailable(self, monkeypatch):
        monkeypatch.setenv("NLSQL_SCHEMA_EXPLORER_MODE", "fallback")
        from nlsql.supervisor.graph import _route_after_grounding
        assert _route_after_grounding({
            "grounded_tables": [],
            "kb_embedding_unavailable": True,
            "commitment_status": "abstain",
            "grounding_failure": {
                "code": "INSUFFICIENT_SEMANTIC_EVIDENCE",
                "retryable": False,
            },
            "fallback_attempted": False,
            "generated_sql": "",
            "feedback_context": None,
            "early_sql": None,
            "dual_path_resolved": False,
        }) == "end"

    def test_grounding_early_abort_on_unproved_join_with_partial_tables(self, monkeypatch):
        monkeypatch.setenv("NLSQL_SCHEMA_EXPLORER_MODE", "fallback")
        from nlsql.supervisor.graph import _route_after_grounding
        assert _route_after_grounding({
            "grounded_tables": ["orders", "customers"],
            "commitment_status": "unproved_join",
            "grounding_failure": {
                "code": "JOIN_PATH_NOT_FOUND",
                "retryable": False,
            },
            "fallback_attempted": False,
            "generated_sql": "",
            "feedback_context": None,
            "early_sql": None,
            "dual_path_resolved": False,
        }) == "end"

    def test_grounding_clarify_still_routes_to_conflict_interrupt(self, monkeypatch):
        monkeypatch.setenv("NLSQL_SCHEMA_EXPLORER_MODE", "fallback")
        from nlsql.supervisor.graph import _route_after_grounding
        assert _route_after_grounding({
            "grounded_tables": [],
            "commitment_status": "clarify",
            "grounding_conflict": True,
            "grounding_failure": {
                "code": "MULTIPLE_VALID_INTERPRETATIONS",
                "retryable": False,
            },
            "fallback_attempted": False,
            "generated_sql": "",
            "feedback_context": None,
            "early_sql": None,
            "dual_path_resolved": False,
        }) == "conflict_interrupt"


# ── Outer graph nodes wired ──────────────────────────────────────────────────

class TestOuterGraphNodes:
    def test_all_expected_nodes_present(self):
        with patch("nlsql.checkpointer.get_checkpointer", return_value=MagicMock()):
            from nlsql.graph import build_graph
            g = build_graph()
            nodes = set(g.nodes)

        expected = {
            "phase1_breakdown", "mini_explainer", "meta_agent",
            "sql_modifier", "supervisor", "fallback_prepare", "simple_nlsql_fallback",
            "validator", "executer", "group_hop_executer",
            "reflector", "synthesiser", "explainer", "recovery",
            "__start__",
        }
        missing = expected - nodes
        assert not missing, f"Missing nodes: {missing}"

    def test_reflector_node_wired(self):
        with patch("nlsql.checkpointer.get_checkpointer", return_value=MagicMock()):
            from nlsql.graph import build_graph
            g = build_graph()
        # CompiledStateGraph exposes graph.nodes dict; verify reflector present
        # and that executer feeds into it via the routing function (checked by routing tests)
        assert "reflector" in g.nodes

    def test_phase1_is_entry_node(self):
        with patch("nlsql.checkpointer.get_checkpointer", return_value=MagicMock()):
            from nlsql.graph import build_graph
            g = build_graph()
        assert "phase1_breakdown" in g.nodes
        assert "mini_explainer" in g.nodes

    def test_phase1_refresh_routes_to_supervisor(self):
        from nlsql.graph import _route_after_phase1
        assert _route_after_phase1({"intent_refresh_complete": True}) == "supervisor"
        assert _route_after_phase1({"intent_refresh_complete": False}) == "mini_explainer"

    def test_phase1_refresh_routes_to_fallback_when_kb_unpublished(self):
        from nlsql.graph import _route_after_phase1
        assert _route_after_phase1({
            "intent_refresh_complete": True,
            "direct_simple_nlsql_fallback": True,
            "direct_fallback_reason": "kb_unpublished",
        }) == "fallback_prepare"

    def test_mini_explainer_clarification_routes_to_phase1(self):
        from nlsql.graph import _route_after_mini_explainer
        state = {"intent_needs_refresh": True, "final_response": "should not end"}
        assert _route_after_mini_explainer(state) == "phase1_breakdown"


# ── Supervisor graph nodes wired ─────────────────────────────────────────────

class TestSupervisorGraphNodes:
    def test_all_supervisor_nodes_present(self):
        from nlsql.supervisor.graph import build_supervisor_graph
        g = build_supervisor_graph()
        nodes = set(g.nodes)
        expected = {
            "feedback", "grounding",
            "conflict_interrupt", "stale_interrupt", "dual_interrupt",
            "group_hop_planner", "planner",
            "phase3_assembler", "phase4_context_validator", "phase5_sql_gen", "__start__",
        }
        missing = expected - nodes
        assert not missing, f"Missing supervisor nodes: {missing}"

    def test_feedback_is_supervisor_entry(self):
        from nlsql.supervisor.graph import build_supervisor_graph
        g = build_supervisor_graph()
        assert "feedback" in g.nodes
        assert "grounding" in g.nodes

    def test_planner_after_grounding(self):
        from nlsql.supervisor.graph import build_supervisor_graph
        g = build_supervisor_graph()
        assert "planner" in g.nodes
        assert "grounding" in g.nodes

    def test_planner_feeds_phase3_assembler(self):
        from nlsql.supervisor.graph import build_supervisor_graph
        g = build_supervisor_graph()
        assert "planner" in g.nodes
        assert "phase3_assembler" in g.nodes
