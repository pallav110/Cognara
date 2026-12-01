"""Consolidated tests for nlsql → simple_nlsql outer fallback."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph
from nlsql.fallback.catalog_handoff import direct_fallback_catalog_state
from nlsql.fallback.fresh_reset import fresh_query_fallback_defaults
from nlsql.graph import _route_after_mini_explainer
from nlsql.fallback.prepare import fallback_prepare_node
from nlsql.fallback.question import build_fallback_explorer_question
from nlsql.fallback.state_handoff import (
    PRESERVE_KEYS,
    RESET_KEYS,
    FallbackNotReadyError,
    prepare_fallback_state,
    resolve_effective_tables,
    resolve_explorer_tables,
    validate_fallback_readiness,
)
from nlsql.fallback.trigger import should_trigger_simple_nlsql_fallback
from nlsql.graph import (
    NLSQL_GRAPH_RECURSION_LIMIT,
    _route_after_fallback_prepare,
    _route_after_supervisor,
    _route_after_validation,
)
from nlsql.schema_explorer_fallback import schema_explorer_mode
from nlsql.state import NLSQLState
from nlsql.tests.conftest import TEST_CONNECTION_ID, make_base_state
from simple_nlsql.fallback_subgraph import build_fallback_subgraph
from simple_nlsql.schema_explorer.adapters.hybrid import map_explorer_result_hybrid
from simple_nlsql.schema_explorer.contracts import (
    ClarificationAsk,
    ExplorerResult,
    ExplorerStats,
    ObservedColumn,
    ObservedTable,
    RelationshipCandidate,
)


def _ready_config():
    return {
        "configurable": {
            "thread_id": "test-fallback-thread",
            "connection": MagicMock(id=TEST_CONNECTION_ID),
            "user": MagicMock(id=1),
            "db": MagicMock(),
        }
    }


def _fallback_ready(**overrides):
    base = {
        "generated_sql": "",
        "fallback_attempted": False,
        "grounded_tables": [],
        "feedback_context": None,
        "early_sql": None,
        "dual_path_resolved": False,
        "commitment_status": "abstain",
    }
    base.update(overrides)
    return make_base_state(**base)


def _clarify_explorer_result() -> ExplorerResult:
    return ExplorerResult(
        outcome="clarify",
        snapshot_id="snap-test",
        stats=ExplorerStats(),
        clarification=ClarificationAsk(question="Which date field should I use?"),
    )


@pytest.fixture(autouse=True)
def fallback_mode(monkeypatch):
    monkeypatch.setenv("NLSQL_SCHEMA_EXPLORER_MODE", "fallback")


# --- fresh reset ---


def test_nlsql_graph_recursion_limit_is_25():
    assert NLSQL_GRAPH_RECURSION_LIMIT == 25


def test_fresh_query_resets_fallback_fields():
    prior = {
        "fallback_attempted": True,
        "fallback_source": "simple_nlsql",
        "explorer_question": "stale enriched question",
        "schema_explorer_result": {"outcome": "ready_for_sql"},
        "snapshot_id": "snap-old",
        "catalog_source": "metakb",
        "metakb_catalog_id": 9,
        "metakb_generation": 1,
        "metakb_snapshot_fingerprint": "abc123def4567890",
        "metakb_scope_fingerprint": "scope-old",
        "metakb_omissions": [{"reason": "restricted_values", "count": 2}],
        "fallback_trace": {"trigger": {"code": "TABLE_NOT_FOUND"}},
    }
    defaults = fresh_query_fallback_defaults(
        effective_tables=["orders", "customers"],
        db_type="mysql",
        sql_dialect="mysql",
    )
    merged = {**prior, **defaults}

    assert merged["fallback_attempted"] is False
    assert merged["fallback_source"] == ""
    assert merged["explorer_question"] == ""
    assert merged["schema_explorer_result"] == {}
    assert merged["snapshot_id"] == ""
    assert merged["catalog_source"] == ""
    assert merged["metakb_catalog_id"] is None
    assert merged["metakb_generation"] is None
    assert merged["metakb_snapshot_fingerprint"] is None
    assert merged["metakb_scope_fingerprint"] is None
    assert merged["metakb_omissions"] == []
    assert merged["fallback_trace"] == {}


def test_fresh_query_sets_rbac_and_dialect_fields():
    defaults = fresh_query_fallback_defaults(
        effective_tables=["orders"],
        db_type="postgres",
        sql_dialect="postgresql",
    )
    assert defaults["effective_tables"] == ["orders"]
    assert defaults["available_tables"] == ["orders"]
    assert defaults["db_type"] == "postgres"
    assert defaults["sql_dialect"] == "postgresql"


def test_fresh_query_splits_catalog_and_effective_tables():
    catalog = [f"table_{index}" for index in range(228)]
    defaults = fresh_query_fallback_defaults(
        effective_tables=["orders", "customers"],
        available_tables=catalog,
        db_type="mysql",
        sql_dialect="mysql",
    )
    assert defaults["effective_tables"] == ["orders", "customers"]
    assert defaults["available_tables"] == catalog
    assert len(defaults["available_tables"]) == 228


def test_fresh_query_copies_effective_tables_list():
    tables = ["a", "b"]
    defaults = fresh_query_fallback_defaults(
        effective_tables=tables,
        db_type="mysql",
        sql_dialect="mysql",
    )
    tables.append("mutated")
    assert defaults["effective_tables"] == ["a", "b"]
    assert defaults["available_tables"] == ["a", "b"]


# --- trigger gates ---


def test_no_trigger_for_spice_group_federation(monkeypatch):
    """Spice groups stay on governed/Spice path even when embeddings are down."""
    monkeypatch.setenv("NLSQL_SCHEMA_EXPLORER_MODE", "fallback")
    state = _fallback_ready(
        group_id=5,
        commitment_status="abstain",
        grounded_tables=[],
        kb_embedding_unavailable=True,
    )
    with patch("nlsql.fallback.trigger._spice_group_federation", return_value=True):
        assert should_trigger_simple_nlsql_fallback(state) is False


def test_trigger_on_context_decision_blocked():
    state = _fallback_ready(context_decision="blocked", commitment_status="")
    assert should_trigger_simple_nlsql_fallback(state) is True


def test_trigger_on_commitment_status_abstain():
    state = _fallback_ready(commitment_status="abstain")
    assert should_trigger_simple_nlsql_fallback(state) is True


def test_trigger_on_join_path_not_found():
    state = _fallback_ready(
        commitment_status="unproved_join",
        grounding_failure={"code": "JOIN_PATH_NOT_FOUND", "retryable": False},
    )
    assert should_trigger_simple_nlsql_fallback(state) is True


def test_no_trigger_when_commitment_status_clarify():
    state = _fallback_ready(
        context_decision="proceed",
        commitment_status="clarify",
    )
    assert should_trigger_simple_nlsql_fallback(state) is False


def test_trigger_when_commitment_clarify_on_blocked_state():
    state = _fallback_ready(
        context_decision="blocked",
        commitment_status="clarify",
    )
    assert should_trigger_simple_nlsql_fallback(state) is True


def test_trigger_on_join_planning_failed_after_reground():
    state = _fallback_ready(
        join_planning_failed=True,
        replan_count=1,
        grounded_tables=["orders", "customers"],
        commitment_status="unproved_join",
    )
    assert should_trigger_simple_nlsql_fallback(state) is True


def test_no_trigger_on_multiple_valid_interpretations():
    state = _fallback_ready(
        commitment_status="abstain",
        grounding_failure={
            "code": "MULTIPLE_VALID_INTERPRETATIONS",
            "retryable": False,
        },
    )
    assert should_trigger_simple_nlsql_fallback(state) is False


def test_no_trigger_on_unresolved_join_path():
    state = _fallback_ready(
        commitment_status="unproved_join",
        grounding_failure={"code": "UNRESOLVED_JOIN_PATH", "retryable": False},
    )
    assert should_trigger_simple_nlsql_fallback(state) is False


def test_no_trigger_when_fallback_already_attempted():
    state = _fallback_ready(fallback_attempted=True)
    assert should_trigger_simple_nlsql_fallback(state) is False


def test_no_trigger_when_feedback_context_set():
    state = _fallback_ready(feedback_context={"rule_id": "r1"})
    assert should_trigger_simple_nlsql_fallback(state) is False


def test_no_trigger_when_mode_off(monkeypatch):
    monkeypatch.setenv("NLSQL_SCHEMA_EXPLORER_MODE", "off")
    state = _fallback_ready(context_decision="blocked")
    assert should_trigger_simple_nlsql_fallback(state) is False


def test_no_trigger_when_generated_sql_present():
    state = _fallback_ready(generated_sql="SELECT 1")
    assert should_trigger_simple_nlsql_fallback(state) is False


def test_trigger_after_validation_exhausted_with_generated_sql(monkeypatch):
    monkeypatch.setenv("NLSQL_SCHEMA_EXPLORER_MODE", "fallback")
    state = _fallback_ready(
        generated_sql="SELECT p.product_id, 1 AS units_sold FROM products p",
        validation_passed=False,
        sql_retry_count=3,
        validation_errors=["MISSING_JOIN_FOR_METRIC"],
        grounded_tables=["products"],
        commitment_status="success",
    )
    assert should_trigger_simple_nlsql_fallback(state) is False
    assert should_trigger_simple_nlsql_fallback(state, after_validation=True) is True


def test_validation_exhausted_routes_to_fallback_prepare(monkeypatch):
    monkeypatch.setenv("NLSQL_SCHEMA_EXPLORER_MODE", "fallback")
    state = make_base_state(
        validation_passed=False,
        sql_retry_count=3,
        generated_sql="SELECT 1 AS units_sold FROM products",
        fallback_attempted=False,
        grounded_tables=["products"],
    )
    assert _route_after_validation(state) == "fallback_prepare"


def test_validation_exhausted_without_fallback_mode_routes_to_explainer(monkeypatch):
    monkeypatch.setenv("NLSQL_SCHEMA_EXPLORER_MODE", "off")
    state = make_base_state(
        validation_passed=False,
        sql_retry_count=3,
        generated_sql="SELECT 1",
    )
    assert _route_after_validation(state) == "explainer"


def test_trigger_on_schema_catalog_unavailable(monkeypatch):
    monkeypatch.setenv("NLSQL_SCHEMA_EXPLORER_MODE", "fallback")
    state = _fallback_ready(
        grounding_failure={
            "code": "SCHEMA_CATALOG_UNAVAILABLE",
            "retryable": True,
        },
    )
    assert should_trigger_simple_nlsql_fallback(state) is True


def test_trigger_on_kb_embedding_unavailable(monkeypatch):
    monkeypatch.setenv("NLSQL_SCHEMA_EXPLORER_MODE", "fallback")
    state = _fallback_ready(
        kb_embedding_unavailable=True,
        grounded_tables=[],
        grounding_failure={
            "code": "INSUFFICIENT_SEMANTIC_EVIDENCE",
            "retryable": False,
        },
    )
    assert should_trigger_simple_nlsql_fallback(state) is True


def test_no_trigger_on_kb_embedding_unavailable_when_grounded(monkeypatch):
    monkeypatch.setenv("NLSQL_SCHEMA_EXPLORER_MODE", "fallback")
    state = _fallback_ready(
        kb_embedding_unavailable=True,
        grounded_tables=["orders"],
        commitment_status="",
        grounding_failure={},
    )
    assert should_trigger_simple_nlsql_fallback(state) is False


def test_trigger_on_kb_down_with_grounded_tables_and_uncovered_metric(monkeypatch):
    monkeypatch.setenv("NLSQL_SCHEMA_EXPLORER_MODE", "fallback")
    state = _fallback_ready(
        kb_embedding_unavailable=True,
        grounded_tables=["products"],
        commitment_status="abstain",
        grounding_failure={
            "code": "INSUFFICIENT_SEMANTIC_EVIDENCE",
            "retryable": False,
        },
        requirement_slots=[
            {
                "slot_id": "entity:products",
                "slot_type": "entity",
                "value": "products",
                "normalized": "products",
                "hardness": "hard",
                "status": "covered",
                "covered_by": "products",
            },
            {
                "slot_id": "metric:units_sold",
                "slot_type": "metric",
                "value": "units sold",
                "normalized": "units_sold",
                "hardness": "hard",
                "status": "uncovered",
            },
            {
                "slot_id": "entity:sales",
                "slot_type": "entity",
                "value": "sales",
                "normalized": "sales",
                "hardness": "hard",
                "status": "uncovered",
            },
        ],
    )
    assert should_trigger_simple_nlsql_fallback(state) is True


def test_supervisor_early_abort_on_kb_down_with_partial_grounding(monkeypatch):
    monkeypatch.setenv("NLSQL_SCHEMA_EXPLORER_MODE", "fallback")
    from nlsql.supervisor.graph import _route_after_grounding

    assert _route_after_grounding(
        {
            "grounded_tables": ["products"],
            "kb_embedding_unavailable": True,
            "commitment_status": "abstain",
            "grounding_failure": {
                "code": "INSUFFICIENT_SEMANTIC_EVIDENCE",
                "retryable": False,
            },
            "requirement_slots": [
                {
                    "slot_id": "metric:units_sold",
                    "slot_type": "metric",
                    "value": "units sold",
                    "normalized": "units_sold",
                    "hardness": "hard",
                    "status": "uncovered",
                },
            ],
            "fallback_attempted": False,
            "generated_sql": "",
            "feedback_context": None,
            "early_sql": None,
            "dual_path_resolved": False,
        }
    ) == "end"


def test_no_trigger_on_retryable_empty_grounding_without_eligible_code():
    state = _fallback_ready(
        commitment_status="",
        grounding_failure={"code": "SOME_RETRYABLE", "retryable": True},
    )
    assert should_trigger_simple_nlsql_fallback(state) is False


# --- explorer question ---


def test_question_includes_clarification_pairs_and_metric():
    state = make_base_state(
        query="top sales",
        clarification_pairs=[{"question": "Which metric?", "answer": "gross revenue"}],
        structured_intent={
            "metric": "gross revenue",
            "filters": [{"field": "region", "operator": "=", "value": "EMEA"}],
            "time_range": "last quarter",
            "clarification": "Use gross revenue, not net",
        },
        session_goal="Track regional performance",
        planner_clarification_notes=["Exclude cancelled orders"],
    )

    question = build_fallback_explorer_question(state)

    assert "top sales" in question
    assert "Which metric?" in question
    assert "gross revenue" in question
    assert "Metric: gross revenue" in question
    assert "region" in question
    assert "last quarter" in question
    assert "Use gross revenue, not net" in question
    assert "Track regional performance" in question
    assert "Exclude cancelled orders" in question


def test_question_dedupes_repeated_clarification_text():
    state = make_base_state(
        query="revenue trend",
        structured_intent={"clarification": "Use gross revenue"},
        clarification_pairs=[{"question": "Metric?", "answer": "Use gross revenue"}],
    )

    question = build_fallback_explorer_question(state)
    assert question.count("Use gross revenue") == 1


def test_question_falls_back_to_query_when_empty():
    state = make_base_state(query="show orders", structured_intent={})
    state.pop("clarification_pairs", None)

    assert build_fallback_explorer_question(state) == "show orders"


def test_question_adds_assumption_note_for_generic_affirmation_on_choice_question():
    state = make_base_state(
        query="top revenue",
        clarification_pairs=[
            {
                "question": "Do you mean gross order revenue or net revenue?",
                "answer": "yep",
            }
        ],
    )

    question = build_fallback_explorer_question(state)

    assert "yep" in question
    assert "generic affirmation" in question
    assert "do not re-ask" in question.lower()


# --- state handoff ---


def test_preserve_and_reset_key_sets_are_disjoint():
    overlap = PRESERVE_KEYS & RESET_KEYS
    assert not overlap


@pytest.mark.asyncio
async def test_prepare_preserves_shared_context():
    state = make_base_state(
        query="top sales",
        structured_intent={"metric": "gross revenue", "filters": [], "time_range": "last month"},
        clarification_pairs=[{"question": "Which metric?", "answer": "gross revenue"}],
        session_goal="Understand revenue trends",
        grounding_failure={"code": "TABLE_NOT_FOUND", "message": "missing table"},
        final_response="Could not ground tables",
        assembled_context={"tables": ["orders"]},
        grounded_tables=["orders"],
        validation_errors=["stale error"],
        effective_tables=["orders", "customers"],
    )

    updates = await prepare_fallback_state(state, _ready_config())

    assert state["query"] == "top sales"
    assert state["structured_intent"]["metric"] == "gross revenue"
    assert state["clarification_pairs"][0]["answer"] == "gross revenue"
    assert updates["explorer_question"]
    assert "gross revenue" in updates["explorer_question"]


@pytest.mark.asyncio
async def test_prepare_clears_main_path_artifacts():
    state = make_base_state(
        final_response="blocked",
        generated_sql="SELECT 1",
        assembled_context={"x": 1},
        grounded_tables=["orders"],
        validation_errors=["bad join"],
        grounding_failure={"code": "JOIN_PATH_NOT_FOUND"},
        effective_tables=["orders"],
    )

    updates = await prepare_fallback_state(state, _ready_config())

    assert updates["final_response"] == ""
    assert updates["generated_sql"] == ""
    assert updates["assembled_context"] is None
    assert updates["grounded_tables"] == []
    assert updates["validation_errors"] == []
    assert updates["grounding_failure"] == {}


@pytest.mark.asyncio
async def test_prepare_copies_grounding_failure_into_fallback_trace():
    state = make_base_state(
        grounding_failure={"code": "TABLE_NOT_FOUND", "message": "missing"},
        commitment_status="abstain",
        context_decision="blocked",
        effective_tables=["orders"],
    )

    updates = await prepare_fallback_state(state, _ready_config())
    trace = updates["fallback_trace"]

    assert trace["trigger"]["grounding_failure_code"] == "TABLE_NOT_FOUND"
    assert trace["trigger"]["commitment_status"] == "abstain"
    assert trace["trigger"]["context_decision"] == "blocked"
    assert trace["trigger"]["abort_stage"] == "supervisor_end"
    assert trace["grounding_failure"]["code"] == "TABLE_NOT_FOUND"
    assert updates["fallback_attempted"] is True
    assert updates["fallback_source"] == "simple_nlsql"
    assert updates["skip_join_guardrail"] is False


@pytest.mark.asyncio
async def test_prepare_sets_abort_stage_grounding_for_early_grounding_failure():
    state = make_base_state(
        grounding_failure={
            "code": "INSUFFICIENT_SEMANTIC_EVIDENCE",
            "retryable": False,
        },
        commitment_status="abstain",
        grounded_tables=[],
        effective_tables=["orders"],
        context_decision=None,
    )

    updates = await prepare_fallback_state(state, _ready_config())
    assert updates["fallback_trace"]["trigger"]["abort_stage"] == "grounding"


@pytest.mark.asyncio
async def test_validate_rejects_empty_effective_tables():
    state = make_base_state(effective_tables=[], available_tables=[])

    with pytest.raises(FallbackNotReadyError) as exc_info:
        await validate_fallback_readiness(state, _ready_config())

    assert exc_info.value.code == "EMPTY_EFFECTIVE_TABLES"


@pytest.mark.asyncio
async def test_validate_rejects_missing_connection_config():
    state = make_base_state(effective_tables=["orders"])

    with pytest.raises(FallbackNotReadyError) as exc_info:
        await validate_fallback_readiness(state, {"configurable": {}})

    assert exc_info.value.code == "MISSING_CONNECTION_CONFIG"


@pytest.mark.asyncio
async def test_validate_rejects_pending_mini_explainer_clarification():
    state = make_base_state(
        effective_tables=["orders"],
        mini_explainer_pending_clarification={"question": "Which metric?"},
    )

    with pytest.raises(FallbackNotReadyError) as exc_info:
        await validate_fallback_readiness(state, _ready_config())

    assert exc_info.value.code == "PENDING_MINI_EXPLAINER_CLARIFICATION"


@pytest.mark.asyncio
async def test_validate_rejects_pending_mini_explainer_intent_clarification():
    state = make_base_state(
        effective_tables=["orders"],
        mini_explainer_pending_intent_clarification={"question": "What do you mean?"},
    )

    with pytest.raises(FallbackNotReadyError) as exc_info:
        await validate_fallback_readiness(state, _ready_config())

    assert exc_info.value.code == "PENDING_MINI_EXPLAINER_INTENT_CLARIFICATION"


@pytest.mark.asyncio
async def test_validate_rejects_missing_structured_intent():
    state = make_base_state(effective_tables=["orders"])
    state["structured_intent"] = None

    with pytest.raises(FallbackNotReadyError) as exc_info:
        await validate_fallback_readiness(state, _ready_config())

    assert exc_info.value.code == "MISSING_STRUCTURED_INTENT"


@pytest.mark.asyncio
async def test_resolve_effective_tables_fails_closed_without_rbac_scope():
    state = make_base_state(effective_tables=[], available_tables=[])
    config = {"configurable": {"connection": object()}}

    assert await resolve_effective_tables(state, config) == []


@pytest.mark.asyncio
async def test_resolve_effective_tables_prefers_effective_over_available():
    state = make_base_state(effective_tables=["orders"], available_tables=["customers"])
    assert await resolve_effective_tables(state, _ready_config()) == ["orders"]


def test_resolve_explorer_tables_prefers_available_tables():
    state = make_base_state(
        effective_tables=["orders", "customers"],
        available_tables=[f"table_{index}" for index in range(228)],
    )
    assert resolve_explorer_tables(state) == state["available_tables"]
    assert len(resolve_explorer_tables(state)) == 228


@pytest.mark.asyncio
async def test_prepare_sets_explorer_tables_from_available_catalog():
    catalog = [f"table_{index}" for index in range(228)]
    state = make_base_state(
        effective_tables=["orders", "customers"],
        available_tables=catalog,
        grounding_failure={"code": "INSUFFICIENT_SEMANTIC_EVIDENCE"},
    )

    updates = await prepare_fallback_state(state, _ready_config())

    assert updates["effective_tables"] == catalog
    assert len(updates["effective_tables"]) == 228


@pytest.mark.asyncio
async def test_prepare_metakb_uses_visible_catalog_not_selected_subset():
    visible = [
        "customers",
        "order_items",
        "orders",
        "product_category_name_translation",
        "products",
        "sellers",
    ]
    state = make_base_state(
        effective_tables=["customers", "order_items", "orders"],
        available_tables=visible,
        catalog_source="metakb",
        metakb_catalog_id=14,
        metakb_generation=2,
    )

    updates = await prepare_fallback_state(state, _ready_config())

    assert updates["effective_tables"] == visible
    assert "available_tables" not in updates


def test_direct_fallback_catalog_state_clears_router_unavailable_block():
    pins = {
        "catalog_source": "unavailable",
        "metakb_catalog_id": 104,
        "metakb_generation": 2,
        "schema_explorer_blocked": True,
        "schema_explorer_blocked_message": "blocked",
        "final_response": "Schema catalog is not available for this connection yet.",
    }
    sanitized = direct_fallback_catalog_state(pins, direct_fallback_reason="kb_unpublished")

    assert sanitized["catalog_source"] == ""
    assert sanitized["schema_explorer_blocked"] is False
    assert sanitized["schema_explorer_blocked_message"] == ""
    assert "final_response" not in sanitized
    assert sanitized["metakb_catalog_id"] == 104


def test_direct_fallback_catalog_state_clears_legacy_metakb_pins():
    pins = {
        "catalog_source": "metakb",
        "schema_explorer_blocked": True,
        "final_response": "blocked",
    }
    sanitized = direct_fallback_catalog_state(pins, direct_fallback_reason="kb_unpublished")
    assert sanitized["catalog_source"] == ""
    assert sanitized["schema_explorer_blocked"] is False


def test_kb_unpublished_direct_fallback_routes_past_mini_explainer():
    state = {
        "direct_simple_nlsql_fallback": True,
        "direct_fallback_reason": "kb_unpublished",
        "final_response": "",
        "intent_classification": {"is_data_query": True},
        "follow_up_type": "new",
    }
    assert _route_after_mini_explainer(state) == "fallback_prepare"


def test_kb_unpublished_with_router_block_message_still_routes_when_cleared():
    state = {
        "direct_simple_nlsql_fallback": True,
        "direct_fallback_reason": "kb_unpublished",
        "final_response": "",
    }
    assert _route_after_mini_explainer(state) == "fallback_prepare"


@pytest.mark.asyncio
async def test_prepare_restores_metakb_catalog_after_main_path_poison():
    state = make_base_state(
        effective_tables=["orders", "products"],
        available_tables=["orders", "products", "customers"],
        catalog_source="unavailable",
        direct_simple_nlsql_fallback=True,
        direct_fallback_reason="metakb_catalog",
        metakb_catalog_id=14,
        metakb_generation=2,
        metakb_snapshot_fingerprint="abc123def4567890",
        metakb_scope_fingerprint="scope-fp",
        snapshot_id="abc123def456",
    )

    updates = await prepare_fallback_state(state, _ready_config())

    assert updates["catalog_source"] == "metakb"
    assert updates["metakb_catalog_id"] == 14
    assert updates["snapshot_id"] == "abc123def456"
    assert updates["schema_explorer_blocked"] is False


@pytest.mark.asyncio
async def test_resolve_effective_tables_falls_back_to_available_tables():
    state = make_base_state(effective_tables=[], available_tables=["customers", "orders"])
    assert await resolve_effective_tables(state, _ready_config()) == ["customers", "orders"]


@pytest.mark.asyncio
async def test_resolve_effective_tables_rbac_fallback_from_config():
    state = make_base_state(effective_tables=[], available_tables=[])
    connection = MagicMock(id=TEST_CONNECTION_ID)
    user = MagicMock(id=1)
    config = {
        "configurable": {
            "connection": connection,
            "user": user,
            "db": MagicMock(),
        }
    }

    with patch("nlsql.agent_core.tools.get_langchain_db", return_value=object()), patch(
        "services.schema_cache.get_cached_table_names",
        new=AsyncMock(return_value=["orders", "customers"]),
    ), patch(
        "services.table_recommendation_service.ensure_effective_table_names",
        new=AsyncMock(return_value=["orders"]),
    ) as mock_ensure:
        resolved = await resolve_effective_tables(state, config)

    assert resolved == ["orders"]
    mock_ensure.assert_awaited_once()


# --- prepare node ---


@pytest.mark.asyncio
async def test_prepare_success_emits_fallback_started():
    state = make_base_state(
        effective_tables=["orders"],
        grounding_failure={"code": "TABLE_NOT_FOUND"},
    )

    with patch(
        "nlsql.fallback.prepare.adispatch_custom_event",
        new_callable=AsyncMock,
    ) as dispatch:
        updates = await fallback_prepare_node(state, _ready_config())

    assert updates["fallback_attempted"] is True
    assert updates["fallback_source"] == "simple_nlsql"
    assert updates.get("final_response", "") == ""
    assert not (updates.get("fallback_trace") or {}).get("aborted")
    dispatch.assert_awaited_once()
    assert dispatch.await_args.args[0] == "fallback_started"


@pytest.mark.asyncio
async def test_prepare_abort_on_pending_mini_explainer_clarification():
    state = make_base_state(
        effective_tables=["orders"],
        mini_explainer_pending_clarification={"question": "Which metric?"},
    )

    with patch(
        "nlsql.fallback.prepare.adispatch_custom_event",
        new_callable=AsyncMock,
    ) as dispatch:
        updates = await fallback_prepare_node(state, _ready_config())

    assert updates["fallback_trace"]["aborted"] is True
    assert updates["fallback_trace"]["reason"] == "PENDING_MINI_EXPLAINER_CLARIFICATION"
    assert updates["final_response"]
    dispatch.assert_not_awaited()


@pytest.mark.asyncio
async def test_prepare_abort_returns_final_response():
    state = make_base_state(effective_tables=[], available_tables=[])

    with patch(
        "nlsql.fallback.prepare.adispatch_custom_event",
        new_callable=AsyncMock,
    ) as dispatch:
        updates = await fallback_prepare_node(state, _ready_config())

    trace = updates["fallback_trace"]
    assert trace["aborted"] is True
    assert trace["reason"] == "EMPTY_EFFECTIVE_TABLES"
    assert updates["final_response"]
    assert updates["fallback_attempted"] is True
    dispatch.assert_not_awaited()


# --- schema explorer mode + hybrid adapter ---


def test_schema_explorer_mode_defaults_to_guarded_fallback(monkeypatch):
    monkeypatch.delenv("NLSQL_SCHEMA_EXPLORER_MODE", raising=False)
    assert schema_explorer_mode() == "fallback"


def test_schema_explorer_mode_reads_fallback(monkeypatch):
    monkeypatch.setenv("NLSQL_SCHEMA_EXPLORER_MODE", "fallback")
    assert schema_explorer_mode() == "fallback"


def test_hybrid_adapter_filters_untrusted_relationships():
    orders = ObservedTable(
        table="orders",
        create_ddl="CREATE TABLE orders (customer_id INT)",
        evidence_id="orders:ddl",
        columns=[ObservedColumn(name="customer_id", data_type="integer")],
    )
    customers = ObservedTable(
        table="customers",
        create_ddl="CREATE TABLE customers (id INT)",
        evidence_id="customers:ddl",
        primary_key=["id"],
        columns=[ObservedColumn(name="id", data_type="integer")],
    )
    validated = RelationshipCandidate(
        left_table="orders",
        left_column="customer_id",
        right_table="customers",
        right_column="id",
        authority="declared_fk",
        confidence="high",
        status="validated",
    )
    hypothesis = RelationshipCandidate(
        left_table="orders",
        left_column="customer_id",
        right_table="customers",
        right_column="id",
        authority="role_comment",
        confidence="high",
        status="validated",
    )
    result = ExplorerResult(
        outcome="ready_for_sql",
        snapshot_id="snapshot-1",
        observed_catalog={"orders": orders, "customers": customers},
        relationships=[validated, hypothesis],
    )

    mapped = map_explorer_result_hybrid(
        result,
        effective_tables=["orders", "customers"],
    )

    assert {candidate.table for candidate in mapped["candidates"]} == {
        "orders",
        "customers",
    }
    assert all("schema_explorer" in candidate.origins for candidate in mapped["candidates"])
    assert len(mapped["runtime_edges"]) == 1
    assert mapped["runtime_edges"][0]["authority"] == "declared_fk"


# --- graph routing ---


def test_supervisor_eligible_failure_routes_to_fallback_prepare():
    state = make_base_state(
        context_decision="blocked",
        final_response="I could not prove a safe join.",
        generated_sql="",
        grounded_tables=[],
        fallback_attempted=False,
        commitment_status="abstain",
    )
    assert _route_after_supervisor(state) == "fallback_prepare"


def test_supervisor_early_grounding_abort_routes_to_fallback_prepare():
    state = make_base_state(
        grounded_tables=[],
        generated_sql="",
        fallback_attempted=False,
        commitment_status="abstain",
        grounding_failure={
            "code": "INSUFFICIENT_SEMANTIC_EVIDENCE",
            "retryable": False,
        },
        context_decision=None,
        final_response="",
    )
    assert _route_after_supervisor(state) == "fallback_prepare"


def test_fallback_prepare_abort_routes_to_end():
    assert _route_after_fallback_prepare({
        "fallback_trace": {"aborted": True, "reason": "EMPTY_EFFECTIVE_TABLES"},
    }) == "end"


def test_fallback_prepare_success_routes_to_subgraph():
    assert _route_after_fallback_prepare({
        "fallback_trace": {"trigger": {"code": "TABLE_NOT_FOUND"}},
    }) == "simple_nlsql_fallback"


# --- integration ---


@pytest.mark.asyncio
async def test_supervisor_failure_routes_through_prepare_to_fallback_subgraph(monkeypatch):
    async def mock_supervisor(state, config=None) -> dict:
        return {
            "context_decision": "blocked",
            "final_response": "Could not prove join.",
            "generated_sql": "",
            "grounded_tables": [],
            "commitment_status": "abstain",
            "grounding_failure": {"code": "JOIN_PATH_NOT_FOUND"},
        }

    async def mock_fallback_subgraph(state, config=None) -> dict:
        return {
            "final_response": "Fallback answer",
            "generated_sql": "SELECT 1",
            "query_result": [{"value": 1}],
        }

    builder = StateGraph(NLSQLState)
    builder.add_node("supervisor", mock_supervisor)
    builder.add_node("fallback_prepare", fallback_prepare_node)
    builder.add_node("simple_nlsql_fallback", mock_fallback_subgraph)
    builder.add_edge(START, "supervisor")
    builder.add_conditional_edges(
        "supervisor",
        _route_after_supervisor,
        {
            "fallback_prepare": "fallback_prepare",
            "sql_n_best_generator": "simple_nlsql_fallback",
            "validator": "simple_nlsql_fallback",
            "reflector": "simple_nlsql_fallback",
            "end": END,
            "explainer": "simple_nlsql_fallback",
        },
    )
    builder.add_conditional_edges(
        "fallback_prepare",
        _route_after_fallback_prepare,
        {
            "simple_nlsql_fallback": "simple_nlsql_fallback",
            "end": END,
        },
    )
    builder.add_edge("simple_nlsql_fallback", END)
    graph = builder.compile(checkpointer=MemorySaver())

    initial_state = make_base_state(
        query="top sales by region",
        effective_tables=["orders", "customers"],
        available_tables=["orders", "customers"],
        fallback_attempted=False,
        structured_intent={"metric": "sales", "filters": [], "time_range": ""},
        clarification_pairs=[{"question": "Which metric?", "answer": "gross revenue"}],
    )

    config = _ready_config()
    result = await graph.ainvoke(initial_state, config)

    assert result.get("fallback_attempted") is True
    assert result.get("fallback_source") == "simple_nlsql"
    assert result.get("final_response") == "Fallback answer"
    assert result.get("generated_sql") == "SELECT 1"
    assert "gross revenue" in str(result.get("explorer_question") or "")


@pytest.mark.asyncio
async def test_grounding_early_abort_routes_through_prepare_to_fallback_subgraph():
    async def mock_supervisor(state, config=None) -> dict:
        return {
            "grounded_tables": [],
            "commitment_status": "abstain",
            "grounding_failure": {
                "code": "INSUFFICIENT_SEMANTIC_EVIDENCE",
                "retryable": False,
            },
            "generated_sql": "",
            "final_response": "",
            "context_decision": None,
        }

    async def mock_fallback_subgraph(state, config=None) -> dict:
        return {
            "final_response": "Fallback answer",
            "generated_sql": "SELECT 1",
            "query_result": [{"value": 1}],
        }

    builder = StateGraph(NLSQLState)
    builder.add_node("supervisor", mock_supervisor)
    builder.add_node("fallback_prepare", fallback_prepare_node)
    builder.add_node("simple_nlsql_fallback", mock_fallback_subgraph)
    builder.add_edge(START, "supervisor")
    builder.add_conditional_edges(
        "supervisor",
        _route_after_supervisor,
        {
            "fallback_prepare": "fallback_prepare",
            "sql_n_best_generator": "simple_nlsql_fallback",
            "validator": "simple_nlsql_fallback",
            "reflector": "simple_nlsql_fallback",
            "end": END,
            "explainer": "simple_nlsql_fallback",
        },
    )
    builder.add_conditional_edges(
        "fallback_prepare",
        _route_after_fallback_prepare,
        {
            "simple_nlsql_fallback": "simple_nlsql_fallback",
            "end": END,
        },
    )
    builder.add_edge("simple_nlsql_fallback", END)
    graph = builder.compile(checkpointer=MemorySaver())

    initial_state = make_base_state(
        query="top sales by region",
        effective_tables=["orders", "customers"],
        available_tables=["orders", "customers"],
        fallback_attempted=False,
        structured_intent={"metric": "sales", "filters": [], "time_range": ""},
    )

    result = await graph.ainvoke(initial_state, _ready_config())

    assert result.get("fallback_attempted") is True
    assert result.get("fallback_source") == "simple_nlsql"
    assert result.get("final_response") == "Fallback answer"
    trigger = (result.get("fallback_trace") or {}).get("trigger") or {}
    assert trigger.get("abort_stage") == "grounding"
    assert trigger.get("grounding_failure_code") == "INSUFFICIENT_SEMANTIC_EVIDENCE"
    assert trigger.get("commitment_status") == "abstain"


@pytest.mark.asyncio
async def test_fallback_subgraph_fails_closed_when_jev_snapshot_missing():
    from jev_nlsql.subgraph import SNAPSHOT_NOT_READY_MESSAGE, _fallback_subgraphs

    async def mock_explainer(state, config=None) -> dict:
        return {"final_response": state.get("final_response", "blocked")}

    with patch(
        "jev_nlsql.subgraph._load_snapshot_from_db",
        new=AsyncMock(return_value=None),
    ), patch(
        "jev_nlsql.subgraph.adispatch_custom_event",
        new_callable=AsyncMock,
    ), patch(
        "jev_nlsql.subgraph.explainer_node_wrapper",
        mock_explainer,
    ):
        _fallback_subgraphs.clear()
        fallback_sg = build_fallback_subgraph(state_schema=NLSQLState)
        builder = StateGraph(NLSQLState)
        builder.add_node("simple_nlsql_fallback", fallback_sg)
        builder.add_edge(START, "simple_nlsql_fallback")
        builder.add_edge("simple_nlsql_fallback", END)
        graph = builder.compile()

        result = await graph.ainvoke(
            make_base_state(
                query="top sales",
                effective_tables=["orders"],
                fallback_attempted=True,
            ),
            _ready_config(),
        )

    assert result.get("schema_explorer_blocked") is True
    assert result.get("final_response") == SNAPSHOT_NOT_READY_MESSAGE
