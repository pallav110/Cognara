"""Unit tests for likelihood selection and dual-result interrupt."""
import pytest
from unittest.mock import AsyncMock, patch

from nlsql.supervisor.grounding_likelihood import select_tables_by_likelihood


class TestSelectTablesByLikelihood:
    def test_clear_winner_keeps_tight_set(self):
        rrf = {
            "fact_sales": 0.08,
            "dim_customer": 0.06,
            "fact_returns": 0.02,
            "archive_orders": 0.01,
            "misc_log": 0.005,
        }
        selected, dual, likes = select_tables_by_likelihood(
            rrf, hard_priors=[], hard_semantic=[],
            ambiguity_margin=0.08, mass_target=0.90, min_likelihood=0.03,
        )
        assert dual is None
        assert "fact_sales" in selected
        assert "misc_log" not in selected
        assert len(selected) <= 4
        assert abs(sum(likes.values()) - 1.0) < 1e-6

    def test_hard_priors_always_kept(self):
        rrf = {"noise_a": 0.05, "noise_b": 0.04, "orders": 0.01}
        selected, dual, _ = select_tables_by_likelihood(
            rrf, hard_priors=["orders"], hard_semantic=[],
        )
        assert dual is None
        assert selected[0] == "orders"

    def test_dual_when_top_two_close(self):
        rrf = {
            "fact_sales": 0.050,
            "fact_revenue": 0.048,
            "dim_date": 0.01,
        }
        selected, dual, likes = select_tables_by_likelihood(
            rrf,
            hard_priors=[],
            hard_semantic=[],
            ambiguity_margin=0.15,
            mass_target=0.95,
            min_likelihood=0.01,
            hard_boost=1.0,
        )
        assert dual is not None, f"expected dual, got selected={selected} likes={likes}"
        assert {dual["option_a"], dual["option_b"]} == {"fact_sales", "fact_revenue"}
        assert dual["shared_tables"] == []

    def test_hard_semantic_forces_include(self):
        rrf = {"orders": 0.02, "customers": 0.015, "noise": 0.01}
        selected, dual, _ = select_tables_by_likelihood(
            rrf, hard_priors=[], hard_semantic=["customers"],
            mass_target=0.5, min_likelihood=0.01,
        )
        assert "customers" in selected
        assert dual is None or "customers" in (dual.get("shared_tables") or [])

    def test_safety_max_respected(self):
        rrf = {f"t{i}": 0.1 - i * 0.001 for i in range(20)}
        selected, dual, _ = select_tables_by_likelihood(
            rrf, hard_priors=[], hard_semantic=[],
            mass_target=0.999, ambiguity_margin=0.0, min_likelihood=0.0,
            soft_relative_floor=0.0, safety_max=5,
        )
        assert dual is None
        assert len(selected) <= 5

    def test_complexity_ceiling_not_fill_target(self):
        rrf = {
            "fact_sales": 0.08,
            "dim_customer": 0.06,
            "noise1": 0.005,
            "noise2": 0.004,
            "noise3": 0.003,
        }
        selected, dual, _ = select_tables_by_likelihood(
            rrf, hard_priors=[], hard_semantic=[], complexity="simple",
        )
        assert dual is None
        assert len(selected) < 10
        assert "fact_sales" in selected
        assert "noise1" not in selected

    def test_hard_priors_never_truncated_by_ceiling(self):
        priors = [f"hint_{i}" for i in range(12)]
        selected, dual, _ = select_tables_by_likelihood(
            {p: 0.01 for p in priors},
            hard_priors=priors,
            hard_semantic=[],
            complexity="simple",
        )
        assert dual is None
        assert selected == priors

    def test_noise_tie_after_strong_prior_does_not_dual(self):
        rrf = {
            "orders": 0.09,
            "noise_a": 0.012,
            "noise_b": 0.011,
        }
        selected, dual, likes = select_tables_by_likelihood(
            rrf,
            hard_priors=["orders"],
            hard_semantic=[],
            ambiguity_margin=0.5,
            mass_target=0.99,
            min_likelihood=0.01,
        )
        assert dual is None, f"noise dual fired: {dual} likes={likes}"
        assert selected[0] == "orders"


@pytest.mark.asyncio
class TestDualInterrupt:
    async def test_phase1_stores_dual_path_results(self):
        from nlsql.supervisor.dual_interrupt import dual_interrupt_node

        fake_results = {
            "option_a": "fact_sales",
            "option_b": "fact_revenue",
            "shared_tables": ["dim_customer"],
            "scores": {"fact_sales": 0.34, "fact_revenue": 0.32},
            "paths": {
                "option_a": {"option": "fact_sales", "sql": "SELECT 1", "query_result": [{"n": 1}], "rows_count": 1, "error": None, "grounded_tables": ["fact_sales", "dim_customer"], "column_context": {}, "join_conditions": [], "assembled_context": ""},
                "option_b": {"option": "fact_revenue", "sql": "SELECT 2", "query_result": [{"n": 2}], "rows_count": 1, "error": None, "grounded_tables": ["fact_revenue", "dim_customer"], "column_context": {}, "join_conditions": [], "assembled_context": ""},
            },
        }
        state = {
            "grounding_dual_candidates": {
                "option_a": "fact_sales",
                "option_b": "fact_revenue",
                "shared_tables": ["dim_customer"],
                "scores": {"fact_sales": 0.34, "fact_revenue": 0.32},
            },
            "hints": {},
            "bypass_interrupts": False,
            "query": "revenue by customer",
        }
        with patch(
            "nlsql.supervisor.dual_interrupt.run_both_arms",
            new=AsyncMock(return_value=fake_results),
        ):
            out = await dual_interrupt_node(state)
        assert out["dual_path_results"] == fake_results
        assert out.get("dual_path_resolved") is not True

    async def test_phase2_pick_promotes_winner(self):
        from nlsql.supervisor.dual_interrupt import dual_interrupt_node

        results = {
            "option_a": "fact_sales",
            "option_b": "fact_revenue",
            "shared_tables": ["dim_customer"],
            "scores": {"fact_sales": 0.34, "fact_revenue": 0.32},
            "paths": {
                "option_a": {
                    "option": "fact_sales", "sql": "SELECT a", "query_result": [{"x": 1}],
                    "rows_count": 1, "error": None,
                    "grounded_tables": ["fact_sales", "dim_customer"],
                    "column_context": {"fact_sales": ["amt"]},
                    "join_conditions": [], "assembled_context": "ctx-a",
                },
                "option_b": {
                    "option": "fact_revenue", "sql": "SELECT b", "query_result": [{"x": 2}],
                    "rows_count": 1, "error": None,
                    "grounded_tables": ["fact_revenue", "dim_customer"],
                    "column_context": {}, "join_conditions": [], "assembled_context": "ctx-b",
                },
            },
        }
        state = {
            "grounding_dual_candidates": {"option_a": "fact_sales", "option_b": "fact_revenue"},
            "dual_path_results": results,
            "hints": {"table_hints": [], "exclude_tables": []},
            "query": "revenue",
            "company_code": "",
            "connection_id": "",
            "structured_intent": {},
            "session_goal": "",
        }
        with patch("nlsql.supervisor.dual_interrupt.interrupt", return_value="fact_sales"), \
             patch("nlsql.supervisor.dual_interrupt.adispatch_custom_event", new=AsyncMock()), \
             patch(
                 "nlsql.supervisor.dual_interrupt.refresh_intent_after_clarification",
                 new=AsyncMock(return_value={"structured_intent": {}, "session_goal": ""}),
             ):
            out = await dual_interrupt_node(state)

        assert out["dual_path_resolved"] is True
        assert out["generated_sql"] == "SELECT a"
        assert out["query_result"] == [{"x": 1}]
        assert "fact_sales" in out["hints"]["table_hints"]
        assert "fact_revenue" in out["hints"]["exclude_tables"]
        assert out["grounding_dual_candidates"] is None
        assert out["dual_feedback_proposal"]["status"] == "proposed"
        assert out["dual_feedback_proposal"]["sql"] == "SELECT a"

    async def test_bypass_auto_hints_option_a(self):
        from nlsql.supervisor.dual_interrupt import dual_interrupt_node

        state = {
            "grounding_dual_candidates": {
                "option_a": "fact_sales",
                "option_b": "fact_revenue",
                "shared_tables": [],
                "scores": {},
            },
            "hints": {},
            "bypass_interrupts": True,
        }
        out = await dual_interrupt_node(state)
        assert "fact_sales" in out["hints"]["table_hints"]
        assert "fact_revenue" in out["hints"]["exclude_tables"]
        assert out["grounding_dual_candidates"] is None
        assert out.get("dual_path_resolved") is False

    async def test_invalid_dual_choice_does_not_default_to_option_a(self):
        from nlsql.supervisor.dual_interrupt import dual_interrupt_node

        results = {
            "option_a": "fact_sales",
            "option_b": "fact_revenue",
            "shared_tables": [],
            "scores": {},
            "paths": {"option_a": {}, "option_b": {}},
        }
        state = {
            "grounding_dual_candidates": {
                "option_a": "fact_sales",
                "option_b": "fact_revenue",
            },
            "dual_path_results": results,
            "hints": {},
        }
        with patch("nlsql.supervisor.dual_interrupt.interrupt", return_value="something else"), \
             patch("nlsql.supervisor.dual_interrupt.adispatch_custom_event", new=AsyncMock()):
            out = await dual_interrupt_node(state)

        assert out["dual_path_resolved"] is False
        assert out["dual_path_results"] == results
        assert "generated_sql" not in out


@pytest.mark.asyncio
async def test_dual_arm_never_executes_failed_validation():
    from nlsql.supervisor.dual_path_runner import run_one_arm

    with patch(
        "nlsql.supervisor.grounding_node.grounding_node",
        new=AsyncMock(return_value={
            "grounded_tables": ["fact_sales"],
            "mandatory_filters": [{"sql_fragment": "tenant_id = 7"}],
        }),
    ), patch(
        "nlsql.supervisor.phase2_parallel.phase2_parallel_node",
        new=AsyncMock(return_value={"kb_agent_result": {}}),
    ), patch(
        "nlsql.supervisor.phase3_assembler.phase3_assembler_node",
        new=AsyncMock(return_value={"assembled_context": {}}),
    ), patch(
        "nlsql.supervisor.phase5_sql_gen.phase5_sql_gen_node",
        new=AsyncMock(return_value={"generated_sql": "SELECT * FROM forbidden"}),
    ), patch(
        "nlsql.post_graph.validator.validator_node",
        new=AsyncMock(return_value={
            "validation_passed": False,
            "validation_errors": ["unapproved table"],
        }),
    ), patch(
        "nlsql.post_graph.executer.executer_node",
        new=AsyncMock(),
    ) as execute:
        result = await run_one_arm({}, option="fact_sales", other="fact_revenue", shared=[])

    assert result["error"] == "unapproved table"
    execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_phase5_background_arm_suppresses_clarification_without_global_patch():
    from nlsql.supervisor.phase5_sql_gen import _request_clarification

    with patch(
        "nlsql.supervisor.phase5_sql_gen.request_clarification",
        new=AsyncMock(),
    ) as request:
        answer = await _request_clarification(
            {"bypass_interrupts": True},
            question="pick one",
            source="test",
            context={},
        )

    assert answer == "proceed"
    request.assert_not_awaited()
