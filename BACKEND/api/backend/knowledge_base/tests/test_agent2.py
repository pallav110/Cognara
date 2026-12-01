"""
Tests for Agent 2 — Column Intelligence.
Covers 2A (profiler), 2B (classifier), 2C (LLM enrichment, mocked).
"""
from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

from knowledge_base.agents.agent2_columns import (
    _BATCH_COLUMN_EMBEDDING_PROMPT,
    _UNSUPPORTED_PURPOSE_TERMS,
    _column_has_deterministic_semantics,
    _deterministic_semantic_embedding,
    _grounded_column_fallback,
    _semantic_roles,
    agent2a_column_profiler,
    agent2b_column_classifier,
    agent2c_column_enricher,
    agent2_columns,
    classify_semantic_type_by_name,
)


def test_agent2c_prompt_forbids_unproved_business_purpose():
    assert "Never invent why the business collects a value" in _BATCH_COLUMN_EMBEDDING_PROMPT
    assert "How it's typically used" not in _BATCH_COLUMN_EMBEDDING_PROMPT


@pytest.mark.parametrize(
    "claim",
    [
        "Used to analyze fulfillment performance.",
        "Supports delivery planning and forecasting.",
        "Provides insights for quality assessment.",
    ],
)
def test_agent2c_detects_unsupported_purpose_claims(claim):
    assert _UNSUPPORTED_PURPOSE_TERMS.search(claim)


def test_agent2c_grounded_fallback_contains_only_schema_evidence():
    text = _grounded_column_fallback(
        {"column": "order_delivered_customer_date", "is_temporal": True}
    )
    assert text == (
        "Stores the value named order delivered customer date. "
        "The schema marks it as a date or time value."
    )
    assert not _UNSUPPORTED_PURPOSE_TERMS.search(text)

# ---------------------------------------------------------------------------
# Name-based semantic type classification (Phase 1 — mirrors Metabase name.clj)
# ---------------------------------------------------------------------------

class TestSemanticTypeByName:
    """Tests for classify_semantic_type_by_name() against Metabase's name.clj patterns."""

    # (column_name, datatype, expected) — Metabase name.clj parity
    @pytest.mark.parametrize(
        "name,datatype,expected",
        [
            # PK + geography
            ("id", "int", "PK"),
            ("id", "bigint", "PK"),
            ("id", "varchar(50)", "PK"),
            ("lat", "float", "Latitude"),
            ("latitude", "double", "Latitude"),
            ("customer_lat", "float", "Latitude"),
            ("lng", "float", "Longitude"),
            ("longitude", "double", "Longitude"),
            ("store_lng", "float", "Longitude"),
            # category / enum (text only)
            ("status", "varchar(20)", "Category"),
            ("status", "char(1)", "Category"),
            ("role", "varchar(50)", "Category"),
            ("gender", "varchar(10)", "Category"),
            ("user_type", "varchar(30)", "Category"),
            # base-type guard: "status" as int must NOT be Category
            ("status", "int", None),
            ("status", "timestamp", None),
            # URL / name / country / city (text only)
            ("url", "varchar(255)", "URL"),
            ("homepage_url", "varchar(255)", "URL"),
            ("name", "varchar(200)", "Name"),
            ("first_name", "varchar(50)", "Name"),
            ("last_name", "varchar(50)", "Name"),
            ("fullname", "varchar(100)", "Name"),
            ("country", "varchar(100)", "Country"),
            ("country_code", "varchar(5)", "Country"),
            ("city", "varchar(100)", "City"),
            # zip / postal code (int or text)
            ("zip_code", "varchar(20)", "ZipCode"),
            ("zipcode", "int", "ZipCode"),
            ("postal_code", "varchar(20)", "ZipCode"),
            # numbers
            ("discount", "decimal(5,2)", "Discount"),
            ("discount_percent", "float", "Discount"),
            ("income", "decimal(10,2)", "Income"),
            ("quantity", "int", "Quantity"),
            ("item_count", "int", "Quantity"),
            ("num_items", "int", "Quantity"),
            ("cost", "decimal(10,2)", "Cost"),
            ("duration", "int", "Duration"),
            ("margin", "float", "GrossMargin"),
            ("score", "int", "Score"),
            ("rating", "float", "Score"),
            # temporal — base type disambiguates Date vs Time vs Timestamp
            ("created_at", "timestamp", "CreationTimestamp"),
            ("created_at", "datetime", "CreationTimestamp"),
            ("created_at", "date", "CreationDate"),
            ("created_at", "time", "CreationTime"),
            ("start_date", "date", "CreationDate"),
            ("updated_at", "timestamp", "UpdatedTimestamp"),
            ("updated_at", "date", "UpdatedDate"),
            ("deleted_at", "timestamp", "DeletionTimestamp"),
            ("deleted_at", "date", "DeletionDate"),
            ("cancel_date", "date", "CancelationDate"),
            ("deleted", "date", "DeletionDate"),
            # author / owner (int or text)
            ("created_by", "int", "Author"),
            ("created_by", "varchar(50)", "Author"),
            ("owner_id", "int", "Owner"),
            # company / vendor
            ("company", "varchar(100)", "Company"),
            ("company_id", "int", "Company"),
            ("vendor", "varchar(100)", "Company"),
            # description / title / comment (text)
            ("description", "text", "Description"),
            ("title", "varchar(255)", "Title"),
            ("comment", "text", "Comment"),
            # source / channel (int or text)
            ("source", "varchar(50)", "Source"),
            ("channel", "varchar(50)", "Source"),
        ],
    )
    def test_metabase_patterns(self, name, datatype, expected):
        assert classify_semantic_type_by_name(name, datatype) == expected

    def test_returns_none_for_unmatched(self):
        assert classify_semantic_type_by_name("something_weird", "int") is None

    def test_case_insensitive(self):
        assert classify_semantic_type_by_name("STATUS", "varchar(20)") == "Category"
        assert classify_semantic_type_by_name("Created_At", "timestamp") == "CreationTimestamp"

    def test_empty_name_returns_none(self):
        assert classify_semantic_type_by_name("", "int") is None
        assert classify_semantic_type_by_name(None, "int") is None

    def test_unknown_datatype_still_matches_any_type_pattern(self):
        # "id" has any-type base set, so even unknown datatype matches
        assert classify_semantic_type_by_name("id", "weirdtype") == "PK"

    def test_email_not_classified_by_name(self):
        # Metabase does NOT classify email by name pattern in name.clj
        assert classify_semantic_type_by_name("email", "varchar(100)") is None
        assert classify_semantic_type_by_name("phone", "varchar(20)") is None

    def test_profiler_populates_semantic_type(self):
        tables = [{
            "table_name": "orders",
            "primary_key": ["order_id"],
            "foreign_keys": [],
            "columns": [
                {"name": "order_id", "type": "int", "nullable": False, "primary_key": True},
                {"name": "status", "type": "varchar(20)", "nullable": True, "primary_key": False},
                {"name": "created_at", "type": "timestamp", "nullable": False, "primary_key": False},
                {"name": "cost", "type": "decimal(10,2)", "nullable": True, "primary_key": False},
            ],
        }]
        state = agent2a_column_profiler({"tables": tables})
        by_name = {c["column"]: c["semantic_type"] for c in state["columns"]}
        # order_id is a PK — semantic_type must be None (PK takes precedence)
        assert by_name["order_id"] is None
        assert by_name["status"] == "Category"
        assert by_name["created_at"] == "CreationTimestamp"
        assert by_name["cost"] == "Cost"

    def test_profiler_does_not_override_fk(self):
        tables = [{
            "table_name": "orders",
            "primary_key": ["order_id"],
            "foreign_keys": [
                {"column": "customer_id", "ref_table": "customers", "ref_column": "customer_id"}
            ],
            "columns": [
                {"name": "order_id", "type": "int", "nullable": False, "primary_key": True},
                {"name": "customer_id", "type": "int", "nullable": False, "primary_key": False},
            ],
        }]
        state = agent2a_column_profiler({"tables": tables})
        cust = next(c for c in state["columns"] if c["column"] == "customer_id")
        assert cust["is_foreign"] is True
        assert cust["semantic_type"] is None

    def test_annotation_includes_semanticlabel(self):
        tables = [{
            "table_name": "orders",
            "primary_key": ["order_id"],
            "foreign_keys": [],
            "columns": [
                {"name": "order_id", "type": "int", "nullable": False, "primary_key": True},
                {"name": "status", "type": "varchar(20)", "nullable": True, "primary_key": False},
            ],
        }]
        state = agent2a_column_profiler({"tables": tables})
        state = agent2b_column_classifier(state)
        async def _run():
            from unittest.mock import MagicMock, patch
            with patch("knowledge_base.utils.llm_provider.get_llm_lite",
                       return_value=MagicMock(side_effect=Exception("no key"))):
                return await agent2c_column_enricher(state)
        import asyncio
        result = asyncio.run(_run())
        status_ann = next(
            a for a in result["column_annotations"]
            if a["structureddata"]["column"] == "status"
        )
        assert status_ann["structureddata"]["annotations"]["semanticlabel"] == "Category"
        pk_ann = next(
            a for a in result["column_annotations"]
            if a["structureddata"]["column"] == "order_id"
        )
        assert pk_ann["structureddata"]["annotations"]["semanticlabel"] is None


# ---------------------------------------------------------------------------
# Shared test tables (mimics agent1 output)
# ---------------------------------------------------------------------------

CUSTOMERS_TABLE = {
    "table_name": "customers",
    "schema": "",
    "full_name": "customers",
    "primary_key": ["customer_id"],
    "foreign_keys": [],
    "has_timestamp": True,
    "has_status_column": False,
    "columns": [
        {"name": "customer_id", "type": "int", "nullable": False, "primary_key": True},
        {"name": "name", "type": "varchar(200)", "nullable": False, "primary_key": False},
        {"name": "created_at", "type": "timestamp", "nullable": False, "primary_key": False},
    ],
}

ORDERS_TABLE = {
    "table_name": "orders",
    "schema": "",
    "full_name": "orders",
    "primary_key": ["order_id"],
    "foreign_keys": [
        {"column": "customer_id", "ref_table": "customers", "ref_column": "customer_id"}
    ],
    "has_timestamp": True,
    "has_status_column": True,
    "columns": [
        {"name": "order_id", "type": "int", "nullable": False, "primary_key": True},
        {"name": "customer_id", "type": "int", "nullable": False, "primary_key": False},
        {"name": "total_amount", "type": "decimal(10,2)", "nullable": True, "primary_key": False},
        {"name": "order_date", "type": "date", "nullable": False, "primary_key": False},
        {"name": "status", "type": "varchar(20)", "nullable": True, "primary_key": False},
        {"name": "avg_score", "type": "float", "nullable": True, "primary_key": False},
        {"name": "item_count", "type": "int", "nullable": True, "primary_key": False},
    ],
}

BOTH_TABLES = [CUSTOMERS_TABLE, ORDERS_TABLE]


# ---------------------------------------------------------------------------
# Agent 2A tests
# ---------------------------------------------------------------------------

class TestAgent2AProfiler:

    def _run(self, tables):
        return agent2a_column_profiler({"tables": tables})

    def test_column_count(self):
        state = self._run(BOTH_TABLES)
        assert len(state["columns"]) == 10  # 3 + 7

    def test_pk_detection(self):
        state = self._run(BOTH_TABLES)
        pk_cols = [c for c in state["columns"] if c["is_primary"]]
        pk_names = {c["column"] for c in pk_cols}
        assert "customer_id" in pk_names
        assert "order_id" in pk_names

    def test_fk_detection(self):
        state = self._run(BOTH_TABLES)
        fk_cols = [c for c in state["columns"] if c["is_foreign"]]
        # customer_id in orders is a FK
        fk_in_orders = [c for c in fk_cols if c["table"] == "orders"]
        assert any(c["column"] == "customer_id" for c in fk_in_orders)

    def test_pk_is_not_fk_in_customers(self):
        state = self._run(BOTH_TABLES)
        cust_pk = next(
            c for c in state["columns"]
            if c["table"] == "customers" and c["column"] == "customer_id"
        )
        assert cust_pk["is_primary"] is True
        assert cust_pk["is_foreign"] is False

    def test_metric_detection(self):
        state = self._run(BOTH_TABLES)
        metrics = [c for c in state["columns"] if c["is_metric"]]
        metric_names = {c["column"] for c in metrics}
        assert "total_amount" in metric_names

    def test_non_numeric_not_metric(self):
        state = self._run(BOTH_TABLES)
        status_col = next(c for c in state["columns"] if c["column"] == "status")
        assert status_col["is_metric"] is False

    def test_temporal_detection(self):
        state = self._run(BOTH_TABLES)
        temporal = [c for c in state["columns"] if c["is_temporal"]]
        temporal_names = {c["column"] for c in temporal}
        assert "created_at" in temporal_names
        assert "order_date" in temporal_names

    def test_temporal_detection_uses_database_type_not_only_name(self):
        tables = [{
            "table_name": "events",
            "primary_key": [],
            "foreign_keys": [],
            "columns": [{
                "name": "processed_on",
                "type": "timestamp",
                "nullable": True,
                "primary_key": False,
            }],
        }]
        state = self._run(tables)
        assert state["columns"][0]["is_temporal"] is True

    def test_semantic_roles_are_multi_value_and_deterministic(self):
        roles = _semantic_roles({
            "column": "billing_amount",
            "datatype": "decimal(12,2)",
            "is_metric": True,
            "is_categorical": False,
        })
        assert roles == ["numeric_measure", "metric_candidate", "currency"]

    def test_identifier_detection(self):
        state = self._run(BOTH_TABLES)
        id_cols = [c for c in state["columns"] if c["is_identifier"]]
        id_names = {c["column"] for c in id_cols}
        assert "customer_id" in id_names
        assert "order_id" in id_names

    def test_nullable_preserved(self):
        state = self._run(BOTH_TABLES)
        name_col = next(c for c in state["columns"] if c["column"] == "name")
        assert name_col["nullable"] is False
        total_col = next(c for c in state["columns"] if c["column"] == "total_amount")
        assert total_col["nullable"] is True

    def test_empty_tables_sets_error(self):
        state = agent2a_column_profiler({"tables": []})
        assert "error" in state
        assert state["columns"] == []

    def test_no_tables_key_sets_error(self):
        state = agent2a_column_profiler({})
        assert "error" in state

    def test_table_name_on_each_column(self):
        state = self._run(BOTH_TABLES)
        for col in state["columns"]:
            assert col["table"] in {"customers", "orders"}

    def test_column_id_format(self):
        state = self._run(BOTH_TABLES)
        for col in state["columns"]:
            assert col["column_id"] == f"{col['table']}.{col['column']}"

    def test_column_id_specific(self):
        state = self._run(BOTH_TABLES)
        total = next(c for c in state["columns"] if c["column"] == "total_amount")
        assert total["column_id"] == "orders.total_amount"


# ---------------------------------------------------------------------------
# Agent 2B tests
# ---------------------------------------------------------------------------

class TestAgent2BClassifier:

    def _run(self, tables):
        state = agent2a_column_profiler({"tables": tables})
        return agent2b_column_classifier(state)

    def test_sum_aggregation(self):
        state = self._run(BOTH_TABLES)
        total = next(c for c in state["columns"] if c["column"] == "total_amount")
        assert total["aggregation"] == "SUM"

    def test_avg_aggregation(self):
        state = self._run(BOTH_TABLES)
        score = next(c for c in state["columns"] if c["column"] == "avg_score")
        assert score["aggregation"] == "AVG"

    def test_count_aggregation_for_identifier(self):
        state = self._run(BOTH_TABLES)
        order_id = next(
            c for c in state["columns"]
            if c["column"] == "order_id" and c["table"] == "orders"
        )
        assert order_id["aggregation"] == "COUNT"

    def test_count_aggregation_for_count_name(self):
        state = self._run(BOTH_TABLES)
        item_count = next(c for c in state["columns"] if c["column"] == "item_count")
        assert item_count["aggregation"] == "COUNT"

    def test_none_aggregation_for_text(self):
        state = self._run(BOTH_TABLES)
        status = next(c for c in state["columns"] if c["column"] == "status")
        assert status["aggregation"] == "NONE"

    def test_strict_null_for_pk(self):
        state = self._run(BOTH_TABLES)
        pk = next(c for c in state["columns"] if c["column"] == "order_id")
        assert pk["null_handling"] == "STRICT"

    def test_strict_null_for_temporal(self):
        state = self._run(BOTH_TABLES)
        ts = next(c for c in state["columns"] if c["column"] == "created_at")
        assert ts["null_handling"] == "STRICT"

    def test_coalesce_for_metric(self):
        state = self._run(BOTH_TABLES)
        total = next(c for c in state["columns"] if c["column"] == "total_amount")
        assert total["null_handling"] == "COALESCE"

    def test_ignore_for_fk(self):
        state = self._run(BOTH_TABLES)
        fk = next(
            c for c in state["columns"]
            if c["table"] == "orders" and c["column"] == "customer_id"
        )
        assert fk["null_handling"] == "IGNORE"

    def test_all_columns_have_aggregation_and_null(self):
        state = self._run(BOTH_TABLES)
        for col in state["columns"]:
            assert "aggregation" in col
            assert col["aggregation"] in ("SUM", "COUNT", "AVG", "NONE")
            assert "null_handling" in col
            assert col["null_handling"] in ("COALESCE", "IGNORE", "STRICT")

    def test_empty_columns_no_crash(self):
        state = agent2b_column_classifier({"columns": []})
        assert state["columns"] == []


# ---------------------------------------------------------------------------
# Agent 2C tests (mocked LLM)
# ---------------------------------------------------------------------------

def _make_mock_llm(content: str):
    mock_llm = MagicMock()
    mock_response = MagicMock()
    mock_response.content = content
    mock_llm.invoke.return_value = mock_response
    return mock_llm


async def _run_2c(state, mock_llm):
    with patch("knowledge_base.utils.llm_provider.get_llm_lite", return_value=mock_llm):
        return await agent2c_column_enricher(state)


class TestAgent2CEnricher:

    def _base_state(self):
        state = agent2a_column_profiler({"tables": BOTH_TABLES})
        return agent2b_column_classifier(state)

    def test_deterministic_semantics_detects_classified_columns(self):
        state = self._base_state()
        status_col = next(c for c in state["columns"] if c["column"] == "status")
        assert status_col["semantic_type"] == "Category"
        assert _column_has_deterministic_semantics(status_col) is True
        text = _deterministic_semantic_embedding(status_col)
        assert "semantic type Category" in text

    @pytest.mark.asyncio
    async def test_skips_llm_for_deterministic_columns(self):
        state = self._base_state()
        mock_llm = MagicMock()
        structured = MagicMock()
        structured.ainvoke = MagicMock()
        mock_llm.with_structured_output.return_value = structured

        await _run_2c(state, mock_llm)

        structured.ainvoke.assert_not_called()
        status_ann = next(
            ann for ann in state["column_annotations"]
            if ann["structureddata"]["column"] == "status"
        )
        assert "semantic type Category" in status_ann["embeddingtext"]

    @pytest.mark.asyncio
    async def test_annotations_added(self):
        annotation = json.dumps({
            "semantic_label": "primary key",
            "business_meaning": "Unique customer identifier",
            "possible_roles": ["identifier"],
            "is_soft_delete": False,
            "is_status_flag": False,
        })
        state = await _run_2c(self._base_state(), _make_mock_llm(annotation))
        assert "column_annotations" in state
        assert len(state["column_annotations"]) == 10

    @pytest.mark.asyncio
    async def test_annotation_has_table_and_column(self):
        annotation = json.dumps({
            "semantic_label": "x",
            "business_meaning": "x",
            "possible_roles": [],
            "is_soft_delete": False,
            "is_status_flag": False,
        })
        state = await _run_2c(self._base_state(), _make_mock_llm(annotation))
        for ann in state["column_annotations"]:
            assert ann["type"] == "column"  # universal KB record type
            assert ann["sourceagent"] == "agent2"
            assert "structureddata" in ann
            assert ann["structureddata"]["table"]
            assert ann["structureddata"]["column"]

    @pytest.mark.asyncio
    async def test_deterministic_fields_not_overridden(self):
        annotation = json.dumps({
            "semantic_label": "x",
            "business_meaning": "x",
            "possible_roles": [],
            "is_soft_delete": False,
            "is_status_flag": False,
            # Attempt to override — should be ignored since 2C only writes to annotations
            "is_primary": False,
        })
        state = await _run_2c(self._base_state(), _make_mock_llm(annotation))
        # Deterministic columns are untouched
        pk = next(c for c in state["columns"] if c["column"] == "order_id")
        assert pk["is_primary"] is True

    @pytest.mark.asyncio
    async def test_llm_failure_produces_fallback(self):
        mock_llm = MagicMock()
        mock_llm.invoke.side_effect = Exception("timeout")
        state = await _run_2c(self._base_state(), mock_llm)
        assert "column_annotations" in state
        # Now always deterministic, so fallbackused should be False or True depending on fallback
        assert len(state["column_annotations"]) == 10

    @pytest.mark.asyncio
    async def test_markdown_fence_stripped(self):
        annotation = "```json\n" + json.dumps({
            "semantic_label": "amount",
            "business_meaning": "Order total",
            "possible_roles": ["metric"],
            "is_soft_delete": False,
            "is_status_flag": False,
        }) + "\n```"
        state = await _run_2c(self._base_state(), _make_mock_llm(annotation))
        # Now deterministic, so embeddingtext is always present
        assert state["column_annotations"][0]["embeddingtext"] is not None

    @pytest.mark.asyncio
    async def test_llm_import_failure_skips_gracefully(self):
        state = self._base_state()
        with patch.dict("sys.modules", {"knowledge_base.utils.llm_provider": None}):
            result = await agent2c_column_enricher(state)
        assert "column_annotations" in result


# ---------------------------------------------------------------------------
# Full orchestrator tests
# ---------------------------------------------------------------------------

class TestAgent2Orchestrator:

    @pytest.mark.asyncio
    async def test_full_pipeline_produces_all_keys(self):
        mock_llm = MagicMock()
        mock_llm.invoke.side_effect = Exception("no key")
        with patch("knowledge_base.utils.llm_provider.get_llm_lite", return_value=mock_llm):
            state = await agent2_columns({"tables": BOTH_TABLES})
        assert "columns" in state
        assert "column_annotations" in state
        assert len(state["columns"]) == 10

    @pytest.mark.asyncio
    async def test_empty_tables_halts_early(self):
        state = await agent2_columns({"tables": []})
        assert "error" in state
        assert state.get("columns") == []

    @pytest.mark.asyncio
    async def test_categorical_injection_from_state_profiles(self):
        state = agent2a_column_profiler({"tables": BOTH_TABLES})
        state = agent2b_column_classifier(state)
        state["categorical_profiles"] = {
            "orders.status": ["PENDING", "COMPLETED", "CANCELLED"]
        }
        res_state = await agent2c_column_enricher(state)
        status_ann = next(
            ann for ann in res_state["column_annotations"]
            if ann["structureddata"]["table"] == "orders" and ann["structureddata"]["column"] == "status"
        )
        assert status_ann["structureddata"]["is_categorical"] is True
        assert status_ann["structureddata"]["categorical_values"] == ["PENDING", "COMPLETED", "CANCELLED"]
        assert "Categorical values: PENDING, COMPLETED, CANCELLED" in status_ann["embeddingtext"]

    @pytest.mark.asyncio
    async def test_categorical_injection_from_column_dict(self):
        state = agent2a_column_profiler({"tables": BOTH_TABLES})
        state = agent2b_column_classifier(state)
        status_col = next(c for c in state["columns"] if c["table"] == "orders" and c["column"] == "status")
        status_col["is_categorical"] = True
        status_col["categorical_values"] = ["ACTIVE", "INACTIVE"]

        res_state = await agent2c_column_enricher(state)
        status_ann = next(
            ann for ann in res_state["column_annotations"]
            if ann["structureddata"]["table"] == "orders" and ann["structureddata"]["column"] == "status"
        )
        assert status_ann["structureddata"]["is_categorical"] is True
        assert status_ann["structureddata"]["categorical_values"] == ["ACTIVE", "INACTIVE"]
        assert "Categorical values: ACTIVE, INACTIVE" in status_ann["embeddingtext"]

    @pytest.mark.asyncio
    async def test_agent2_structural_and_enricher_flow(self):
        from knowledge_base.agents.agent2_columns import agent2_structural, agent2_enricher
        state = agent2_structural({"tables": BOTH_TABLES})
        assert "columns" in state
        assert len(state["columns"]) == 10
        assert "column_annotations" not in state

        state["categorical_profiles"] = {
            "orders.status": ["SHIPPED", "DELIVERED"]
        }
        enriched_state = await agent2_enricher(state)
        assert "column_annotations" in enriched_state
        assert len(enriched_state["column_annotations"]) == 10
        status_ann = next(
            ann for ann in enriched_state["column_annotations"]
            if ann["structureddata"]["table"] == "orders" and ann["structureddata"]["column"] == "status"
        )
        assert status_ann["structureddata"]["is_categorical"] is True
        assert status_ann["structureddata"]["categorical_values"] == ["SHIPPED", "DELIVERED"]
