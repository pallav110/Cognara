"""Tests for nlsql.grounding_routing."""
import pytest

from nlsql.grounding_routing import (
    build_reground_hints,
    grounding_inputs_changed,
    needs_regrounding,
    reground_state_updates,
)


class TestGroundingInputsChanged:
    def test_metric_change(self):
        previous = {"metric": "sales", "key_entities": ["products"]}
        refreshed = {"metric": "units sold", "key_entities": ["products"]}
        assert grounding_inputs_changed(previous, refreshed) is True

    def test_entity_change(self):
        previous = {"metric": "sales", "key_entities": ["products"]}
        refreshed = {"metric": "sales", "key_entities": ["products", "order_items"]}
        assert grounding_inputs_changed(previous, refreshed) is True

    def test_wording_only_unchanged(self):
        previous = {"metric": "sales", "key_entities": ["products"]}
        refreshed = {"metric": "sales", "key_entities": ["products"]}
        assert grounding_inputs_changed(previous, refreshed) is False


class TestNeedsRegrounding:
    def test_schema_gap_text(self):
        state = {"grounded_tables": ["products"]}
        assert needs_regrounding(
            state,
            gaps=["step 1: missing sales or order line item table schema"],
            gap_fill="",
        ) is True

    def test_kb_only_gap_does_not_reground(self):
        state = {"grounded_tables": ["orders"]}
        assert needs_regrounding(
            state,
            gaps=["missing KPI definition for net revenue"],
            gap_fill="fetch KPI metadata",
        ) is False

    def test_stale_metric_gap_does_not_reground(self):
        state = {
            "grounded_tables": ["orders"],
            "context_gaps": ["old metric was unresolved"],
        }
        assert needs_regrounding(state) is False


class TestRegroundStateUpdates:
    def test_builds_table_hints_from_entities_and_catalog(self):
        state = {
            "hints": {},
            "available_tables": ["products", "sales_order_items", "orders"],
            "gap_fill_instructions": (
                "include sales_order_items for units sold; "
                "missing amount_received column"
            ),
            "context_gaps": ["missing order line item table schema"],
            "structured_intent": {"key_entities": ["products", "sales_order_items"]},
            "planner_reviewed_plan_fingerprint": "abc123",
        }
        updates = reground_state_updates(state)
        assert updates["context_decision"] == "replan_grounding"
        assert updates["planner_reviewed_plan_fingerprint"] == ""
        hints = updates["hints"]["table_hints"]
        assert "sales_order_items" in hints
        assert "products" in hints
        assert "amount_received" not in hints

    def test_column_names_not_added_from_diagnostic_text(self):
        state = {
            "hints": {},
            "available_tables": ["orders", "payments"],
            "gap_fill_instructions": (
                "ground settled_amount and amount_received columns for revenue"
            ),
            "context_gaps": ["missing snh_id identifier column"],
            "structured_intent": {"key_entities": []},
        }
        hints = build_reground_hints(state)
        lowered = {h.casefold() for h in hints["table_hints"]}
        assert "amount_received" not in lowered
        assert "settled_amount" not in lowered
        assert "snh_id" not in lowered


class TestRouteAfterPlanner:
    def test_replan_grounding_routes_to_grounding(self):
        from nlsql.supervisor.graph import _route_after_planner
        assert _route_after_planner({"context_decision": "replan_grounding"}) == "grounding"

    def test_plan_approved_routes_to_phase3(self):
        from nlsql.supervisor.graph import _route_after_planner
        assert _route_after_planner({"plan_approved": True}) == "phase3_assembler"
