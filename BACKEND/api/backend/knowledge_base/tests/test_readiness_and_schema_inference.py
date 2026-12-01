"""Tests for KB readiness contract + schema-only inference wiring."""
from __future__ import annotations

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from knowledge_base.governance.readiness_service import (
    ConnectionReadiness,
    answer_authority_for_query,
    build_readiness_stream_payload,
    build_readiness_user_message,
    catalog_direct_can_run,
    compute_connection_readiness,
    gate_nlsql_allowed,
    looks_analytical_query_heuristic,
    metakb_should_enable_explorer_fallback,
    should_bypass_readiness_via_catalog_direct,
)
from knowledge_base.governance.measure_columns import (
    entity_is_measure_like,
    stamp_measure_kind,
)


def test_gate_blocks_when_schema_not_ready():
    r = ConnectionReadiness(
        schema_ready=False,
        analytics_ready=True,
        join_ready=True,
        vector_ready=True,
        blocking_reasons=["NO_SCHEMA"],
    )
    allowed, reasons = gate_nlsql_allowed(r, needs_analytics=True)
    assert allowed is False
    assert "NO_SCHEMA" in reasons


def test_gate_allows_schema_grounded_analytical_proposal_without_metrics():
    r = ConnectionReadiness(
        schema_ready=True,
        analytics_ready=False,
        join_ready=True,
        vector_ready=True,
        blocking_reasons=["NO_METRICS"],
        details={"has_sop": False},
    )
    allowed, reasons = gate_nlsql_allowed(r, needs_analytics=True)
    assert allowed is True
    assert reasons == []


def test_gate_allows_non_analytical_when_schema_ready():
    r = ConnectionReadiness(
        schema_ready=True,
        analytics_ready=False,
        join_ready=True,
        vector_ready=True,
        blocking_reasons=["NO_METRICS"],
    )
    allowed, _ = gate_nlsql_allowed(r, needs_analytics=False)
    assert allowed is True


def test_physical_measure_candidate_keeps_analytical_answer_provisional():
    readiness = ConnectionReadiness(
        schema_ready=True,
        analytics_ready=True,
        join_ready=True,
        vector_ready=True,
        details={"current_metrics": 0, "current_measure_columns": 2},
    )

    assert answer_authority_for_query(readiness, needs_analytics=True) == "provisional_schema"
    readiness.details["current_metrics"] = 1
    assert answer_authority_for_query(readiness, needs_analytics=True) == "approved"


def test_readiness_message_includes_cta():
    r = ConnectionReadiness(
        blocking_reasons=["NO_METRICS", "AMBIGUOUS_JOINS"],
        ctas=["Upload an SOP or re-run KB so schema-inferred measures are promoted."],
    )
    msg = build_readiness_user_message(r)
    assert "incomplete" in msg.lower()
    assert "NO_METRICS" in msg


def test_entity_is_measure_like_uses_evidence_not_name():
    # No evidence stamp → not measure-like (no hardcoded name matching)
    ent = MagicMock()
    ent.entity_type = "column"
    ent.column_name = "payment_value"
    ent.evidence_json = {}
    assert entity_is_measure_like(ent) is False

    ent.evidence_json = stamp_measure_kind({}, kind="money", reason="llm")
    assert entity_is_measure_like(ent) is True


def test_analytical_heuristic_prefilter():
    assert looks_analytical_query_heuristic("total revenue by year") is True
    assert looks_analytical_query_heuristic("hi") is False


@pytest.mark.asyncio
async def test_readiness_uses_latest_completed_run_not_latest_attempt():
    """A failed rebuild must not hide a previously published/current KB."""
    statements = []

    class StopAfterRunSelection(Exception):
        pass

    class CapturingSession:
        async def execute(self, statement):
            statements.append(statement)
            raise StopAfterRunSelection()

    with pytest.raises(StopAfterRunSelection):
        await compute_connection_readiness(
            CapturingSession(),
            company_code="COMP",
            connection_id=7,
        )

    compiled = str(statements[0]).lower()
    assert "kb_pipeline_runs.workflow_state" in compiled
    assert "completed" in compiled


def test_schema_count_baseline_is_generic_and_uses_unambiguous_physical_time():
    from knowledge_base.agents.schema_metric_inference import ensure_schema_count_metrics

    metrics = ensure_schema_count_metrics([
        {"table": "support_cases", "column": "opened_at", "datatype": "timestamp"},
        {"table": "support_cases", "column": "category", "datatype": "varchar"},
        {"table": "audit_entries", "column": "recorded", "datatype": "date"},
        {"table": "audit_entries", "column": "processed", "datatype": "datetime"},
    ])

    by_table = {metric["table"]: metric for metric in metrics}
    assert by_table["support_cases"]["formula_sql"] == "COUNT(*)"
    assert by_table["support_cases"]["aggregation"] == "COUNT"
    assert by_table["support_cases"]["inference_source"] == "schema_baseline_count"
    assert by_table["support_cases"]["time_field"] == "opened_at"
    # Multiple physical time fields are not silently assigned a business meaning.
    assert by_table["audit_entries"]["time_field"] == "unspecified"


def test_schema_count_baseline_does_not_duplicate_an_existing_table_metric():
    from knowledge_base.agents.schema_metric_inference import ensure_schema_count_metrics

    metrics = ensure_schema_count_metrics(
        [{"table": "events", "column": "occurred_at", "datatype": "timestamp"}],
        existing_metrics=[{"table": "events", "metric_name": "event_volume"}],
    )
    assert metrics == []


def test_schema_count_baseline_satisfies_the_governed_metric_contract():
    from knowledge_base.agents.schema_metric_inference import ensure_schema_count_metrics
    from knowledge_base.governance.metric_contract import validate_metric_contract

    metric = ensure_schema_count_metrics([
        {"table": "events", "column": "payload", "datatype": "json"},
    ])[0]
    assert metric["valid_dimensions"] == ["record"]
    assert validate_metric_contract(metric).complete is True


@pytest.mark.asyncio
async def test_classify_measure_columns_lite_uses_llm():
    from knowledge_base.governance.measure_columns import classify_measure_columns_lite

    mock_batch = MagicMock()
    item = MagicMock()
    item.table = "order_payments"
    item.column = "payment_value"
    item.kind = "money"
    item.reason = "payment amount"
    mock_batch.items = [item]

    mock_llm = MagicMock()
    mock_llm.ainvoke = AsyncMock(return_value=mock_batch)
    structured = MagicMock(return_value=mock_llm)

    with patch("knowledge_base.utils.llm_provider.get_llm_lite") as get_lite:
        get_lite.return_value.with_structured_output = structured
        out = await classify_measure_columns_lite([
            {"table": "order_payments", "column": "payment_value", "datatype": "decimal"},
        ])
    assert out[("order_payments", "payment_value")]["kind"] == "money"


@pytest.mark.asyncio
async def test_classify_measure_columns_keeps_physical_temporal_fields_without_llm():
    from knowledge_base.governance.measure_columns import classify_measure_columns_lite

    with patch("knowledge_base.utils.llm_provider.get_llm_lite", side_effect=RuntimeError("offline")):
        out = await classify_measure_columns_lite([
            {"table": "incidents", "column": "logged_at", "datatype": "timestamp"},
            {"table": "incidents", "column": "title", "datatype": "varchar"},
        ])
    assert out == {
        ("incidents", "logged_at"): {
            "kind": "temporal",
            "reason": "physical temporal data type",
        }
    }


@pytest.mark.asyncio
async def test_infer_schema_metrics_uses_full_llm():
    from knowledge_base.agents.schema_metric_inference import infer_schema_metrics

    mock_item = MagicMock()
    mock_item.table = "order_payments"
    mock_item.column = "payment_value"
    mock_item.metric_name = "total_payment_value"
    mock_item.description = "Sum of payments"
    mock_item.aggregation = "SUM"
    mock_item.formula = "SUM(order_payments.payment_value)"
    mock_item.null_handling = "COALESCE"
    mock_item.business_context = "spend"
    mock_item.synonyms = ["spend"]
    mock_item.base_entity = "payment"
    mock_item.entity_grain = "one payment row"
    mock_item.valid_dimensions = ["time"]
    mock_item.time_field = "unspecified"
    mock_item.time_basis = "event time"
    mock_item.currency = "BRL"
    mock_item.unit = "currency"
    mock_item.duplicate_handling = "count each row once"
    mock_item.definition_owner = "schema_inference"
    mock_item.confidence = 0.7

    mock_out = MagicMock()
    mock_out.items = [mock_item]
    mock_llm = MagicMock()
    mock_llm.ainvoke = AsyncMock(return_value=mock_out)

    with patch("knowledge_base.utils.llm_provider.get_llm") as get_full:
        get_full.return_value.with_structured_output = MagicMock(return_value=mock_llm)
        # isinstance check needs real pydantic model — patch _normalize path via real class
        from knowledge_base.agents import schema_metric_inference as mod

        real_item = mod._InferredMetricItem(
            metric_name="total_payment_value",
            description="Sum of payments",
            table="order_payments",
            column="payment_value",
            aggregation="SUM",
            formula="SUM(order_payments.payment_value)",
            null_handling="COALESCE",
            business_context="spend",
            synonyms=["spend"],
            base_entity="payment",
            entity_grain="one payment row",
            valid_dimensions=["time"],
            currency="BRL",
            unit="currency",
            confidence=0.7,
        )
        mock_out.items = [real_item]
        metrics = await infer_schema_metrics([
            {"table": "order_payments", "column": "payment_value", "datatype": "decimal"},
        ])
    assert len(metrics) == 1
    assert metrics[0]["metric_name"] == "total_payment_value"
    assert metrics[0]["inference_source"] == "schema_only_llm"


def test_bypass_when_pipeline_soft_blockers_and_catalog_snapshot():
    snap = object()
    assert should_bypass_readiness_via_catalog_direct(
        allowed=False,
        direct_simple_nlsql_fallback=False,
        block_reasons=["NOT_PUBLISHED", "NO_SCHEMA", "NO_METRICS"],
        catalog_snapshot=snap,
        db_type="mysql",
        catalog_pins={"catalog_source": "metakb"},
        connection_error=None,
        connection_obj=MagicMock(),
        run_sql="",
        is_resume=False,
        is_skip=False,
        use_full_nlsql_graph=False,
    )


def test_no_bypass_when_allowed():
    assert not should_bypass_readiness_via_catalog_direct(
        allowed=True,
        direct_simple_nlsql_fallback=False,
        block_reasons=["NOT_PUBLISHED"],
        catalog_snapshot=object(),
        db_type="mysql",
        catalog_pins={"catalog_source": "metakb"},
        connection_error=None,
        connection_obj=MagicMock(),
        run_sql="",
        is_resume=False,
        is_skip=False,
        use_full_nlsql_graph=False,
    )


def test_metakb_skip_explorer_when_catalog_can_run(monkeypatch):
    monkeypatch.setattr(
        "simple_nlsql.sql.routing.SQL_CATALOG_DIRECT_ENABLED",
        True,
        raising=False,
    )
    snap = object()
    kwargs = {
        "db_type": "mysql",
        "catalog_pins": {"catalog_source": "metakb"},
        "connection_error": None,
        "connection_obj": MagicMock(),
        "run_sql": "",
        "is_resume": False,
        "is_skip": False,
        "use_full_nlsql_graph": False,
    }
    assert catalog_direct_can_run(catalog_snapshot=snap, **kwargs)
    assert not metakb_should_enable_explorer_fallback(
        catalog_source="metakb",
        use_full_nlsql_graph=False,
        catalog_snapshot=snap,
        catalog_kwargs=kwargs,
    )


def test_metakb_enable_explorer_when_no_catalog_snapshot():
    kwargs = {
        "db_type": "mysql",
        "catalog_pins": {"catalog_source": "metakb"},
        "connection_error": None,
        "connection_obj": MagicMock(),
        "run_sql": "",
        "is_resume": False,
        "is_skip": False,
        "use_full_nlsql_graph": False,
    }
    assert metakb_should_enable_explorer_fallback(
        catalog_source="metakb",
        use_full_nlsql_graph=False,
        catalog_snapshot=None,
        catalog_kwargs=kwargs,
    )


def test_readiness_payload_includes_kb_navigation():
    readiness = ConnectionReadiness(
        blocking_reasons=["NOT_PUBLISHED"],
        details={"run_id": "run-abc"},
        ctas=["Complete final review and publish the knowledge-base run."],
    )
    payload = build_readiness_stream_payload(
        readiness,
        msg="blocked",
        block_reasons=["NOT_PUBLISHED"],
        connection_id=193,
        company_code="ALPHA",
    )
    assert payload["kb_navigation"]["kb_run_id"] == "run-abc"
    assert payload["kb_navigation"]["review_api_path"] == "/kb/runs/run-abc/review"
    assert payload["kb_navigation"]["connection_id"] == 193
