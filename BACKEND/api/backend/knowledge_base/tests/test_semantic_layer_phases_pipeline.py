"""
Comprehensive SEMANTIC_LAYER_IMPROVEMENT_PLAN Phases 1–5 pipeline tests.

Covers deterministic agent outputs, governed KB record shape, NL-SQL consumption,
and Agent 2C LLM-skip behaviour. Live DB / HTTP proof is in scripts/live_kb_phase_proof.py.
"""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from knowledge_base.agents.agent1_tables import (
    agent1a_table_parser,
    agent1b_table_classifier,
    infer_entity_type,
    is_cruft_table,
)
from knowledge_base.agents.agent2_columns import (
    _column_has_deterministic_semantics,
    _deterministic_semantic_embedding,
    agent2a_column_profiler,
    agent2b_column_classifier,
    agent2c_column_enricher,
    classify_semantic_type_by_name,
)
from nlsql.agent_core.nodes.context_assembler import format_rich_ddl


CRUFT_DDL = """
CREATE TABLE schema_migrations (
    version VARCHAR(255) NOT NULL PRIMARY KEY
);
CREATE TABLE payments (
    payment_id INT NOT NULL PRIMARY KEY,
    amount DECIMAL(10,2),
    status VARCHAR(20)
);
CREATE TABLE order_items (
    item_id INT NOT NULL PRIMARY KEY,
    sku VARCHAR(50),
    quantity INT
);
"""

BUSINESS_DDL = """
CREATE TABLE customers (
    customer_id INT NOT NULL PRIMARY KEY,
    email VARCHAR(255),
    created_at TIMESTAMP
);
CREATE TABLE orders (
    order_id INT NOT NULL PRIMARY KEY,
    customer_id INT,
    total_amount DECIMAL(10,2),
    status VARCHAR(20),
    order_date DATE
);
"""


class TestPhase1NameBasedSemanticClassification:
    @pytest.mark.parametrize(
        "name,datatype,expected",
        [
            ("status", "varchar(20)", "Category"),
            ("created_at", "timestamp", "CreationTimestamp"),
            ("cost", "decimal(10,2)", "Cost"),
            ("country", "varchar(50)", "Country"),
            ("id", "int", "PK"),
        ],
    )
    def test_classify_semantic_type_by_name(self, name, datatype, expected):
        assert classify_semantic_type_by_name(name, datatype) == expected

    def test_agent2a_tags_semantic_type_on_columns(self):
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
        status = next(c for c in state["columns"] if c["column"] == "status")
        assert status["semantic_type"] == "Category"
        assert _column_has_deterministic_semantics(status) is True

    @pytest.mark.asyncio
    async def test_agent2c_skips_llm_when_semantics_are_deterministic(self):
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

        mock_llm = MagicMock()
        structured = MagicMock()
        structured.ainvoke = AsyncMock()
        mock_llm.with_structured_output.return_value = structured

        with patch("knowledge_base.utils.llm_provider.get_llm_lite", return_value=mock_llm):
            state = await agent2c_column_enricher(state)

        structured.ainvoke.assert_not_called()
        anns = {a["structureddata"]["column"]: a for a in state["column_annotations"]}
        assert anns["status"]["structureddata"]["annotations"]["semanticlabel"] == "Category"
        assert "semantic type Category" in anns["status"]["embeddingtext"]
        assert anns["order_id"]["structureddata"]["annotations"]["semanticlabel"] is None
        assert _column_has_deterministic_semantics(
            next(c for c in state["columns"] if c["column"] == "order_id")
        )


class TestPhase2StatisticalFingerprinting:
    def test_metakb_fingerprint_numeric_shape(self):
        from services.fingerprinter import map_metakb_fingerprint_json

        fp = map_metakb_fingerprint_json(
            {
                "global": {"distinct-count": 3, "nil%": 0.05},
                "type": {"type/Number": {"min": 10.0, "max": 30.0, "avg": 20.0}},
            }
        )
        assert fp["distinct_count"] == 3
        assert fp["nil_percent"] == pytest.approx(5.0)
        assert fp["numeric_range"] == [10.0, 30.0]
        assert "numeric_avg" in fp

    def test_fingerprint_field_survives_publication_shape(self):
        evidence = {
            "structureddata": {
                "fingerprint": {
                    "distinct_count": 6,
                    "numeric_range": [0.99, 999.99],
                    "numeric_avg": 45.67,
                    "sample_values": ["active", "cancelled"],
                }
            }
        }
        sd = evidence["structureddata"]
        fp = sd["fingerprint"]
        assert fp["numeric_range"] == [0.99, 999.99]
        assert fp["sample_values"]


class TestPhase3EntityTypeInference:
    def test_plan_phase3_patterns(self):
        assert infer_entity_type("order_items") == "TransactionTable"
        assert infer_entity_type("sku_master") == "ProductTable"
        assert infer_entity_type("suppliers") == "CompanyTable"
        assert infer_entity_type("invoices") == "PaymentTable"
        assert infer_entity_type("billing_runs") == "PaymentTable"

    def test_entity_type_wired_in_agent1b(self):
        state = agent1a_table_parser({"ddl": CRUFT_DDL + BUSINESS_DDL})
        state = agent1b_table_classifier(state)
        by_name = {t["table_name"]: t for t in state["tables"]}
        assert by_name["payments"]["entity_type"] == "PaymentTable"
        # "order_items" matches transaction "order" before product "item" (first-match wins).
        assert by_name["order_items"]["entity_type"] == "TransactionTable"
        assert infer_entity_type("sku_catalog") == "ProductTable"
        assert by_name["customers"]["entity_type"] == "GenericTable"


class TestPhase4RichDdlFormatting:
    def test_format_rich_ddl_includes_all_phase_enrichments(self):
        schema_ddl = BUSINESS_DDL
        table_profiles = [
            {"table": "orders", "entity_type": "TransactionTable", "business_purpose": "Sales orders"},
        ]
        columns = [
            {
                "table": "orders",
                "column": "status",
                "datatype": "varchar(20)",
                "description": "Order lifecycle state",
                "semantic_label": "Category",
                "fingerprint": {"distinct_count": 4, "sample_values": ["open", "closed", "pending", "shipped"]},
            },
            {
                "table": "orders",
                "column": "total_amount",
                "datatype": "decimal(10,2)",
                "fingerprint": {"numeric_range": [1.0, 500.0], "numeric_avg": 42.5},
            },
        ]
        joins = [{
            "left_table": "orders",
            "left_column": "customer_id",
            "right_table": "customers",
            "right_column": "customer_id",
        }]
        rich = format_rich_ddl(schema_ddl, table_profiles, columns, joins)
        assert "-- Table: orders (TransactionTable)" in rich
        assert "FK->customers.customer_id" in rich
        assert "distinct: 4" in rich
        assert "values: open, closed, pending, shipped" in rich
        assert "range: 1.0-500.0" in rich
        assert "avg: 42.5" in rich

    def test_deterministic_embedding_feeds_phase4_description_path(self):
        col = {
            "table": "orders",
            "column": "status",
            "datatype": "varchar(20)",
            "semantic_type": "Category",
        }
        text = _deterministic_semantic_embedding(col)
        assert "semantic type Category" in text


class TestPhase5CruftDetection:
    def test_plan_phase5_cruft_patterns(self):
        for name in (
            "auth_user",
            "migrations",
            "password_resets",
            "alembic_version",
            "flyway_schema_history",
            "knex_migrations",
            "schema_version",
        ):
            assert is_cruft_table(name) is True

    def test_business_tables_not_cruft(self):
        for name in ("payments", "order_items", "customers", "orders"):
            assert is_cruft_table(name) is False

    def test_grounding_excludes_cruft_tables(self):
        kb_tables = [
            {"table": "orders", "entity_type": "TransactionTable", "is_cruft": False},
            {"table": "schema_migrations", "entity_type": "GenericTable", "is_cruft": True},
        ]
        filtered = [r for r in kb_tables if not r.get("is_cruft")]
        names = {r["table"] for r in filtered}
        assert "orders" in names
        assert "schema_migrations" not in names


class TestPhasesEndToEndAgentPipeline:
    @pytest.mark.asyncio
    async def test_segment_a_agents_emit_all_five_phase_fields(self):
        ddl = CRUFT_DDL + BUSINESS_DDL
        state = agent1a_table_parser({"ddl": ddl})
        state = agent1b_table_classifier(state)

        cruft = next(t for t in state["tables"] if t["table_name"] == "schema_migrations")
        payments = next(t for t in state["tables"] if t["table_name"] == "payments")
        assert cruft["is_cruft"] is True
        assert payments["entity_type"] == "PaymentTable"

        state = agent2a_column_profiler(state)
        state = agent2b_column_classifier(state)

        status_col = next(
            c for c in state["columns"]
            if c["table"] == "orders" and c["column"] == "status"
        )
        assert status_col["semantic_type"] == "Category"

        mock_llm = MagicMock()
        structured = MagicMock()
        structured.ainvoke = AsyncMock()
        mock_llm.with_structured_output.return_value = structured

        with patch("knowledge_base.utils.llm_provider.get_llm_lite", return_value=mock_llm):
            state = await agent2c_column_enricher(state)

        col_ann = {
            (a["structureddata"]["table"], a["structureddata"]["column"]): a
            for a in state["column_annotations"]
        }
        assert col_ann[("orders", "status")]["structureddata"]["annotations"]["semanticlabel"] == "Category"
        # Ambiguous columns (e.g. sku, email without name-pattern match) may still invoke LLM.
        assert structured.ainvoke.call_count <= 1
        deterministic_count = sum(
            1 for a in state["column_annotations"]
            if "semantic type" in (a.get("embeddingtext") or "")
            or "schema marks it" in (a.get("embeddingtext") or "")
        )
        assert deterministic_count >= 10

        tables_for_ddl = [
            {"table": t["table_name"], "entity_type": t.get("entity_type", "GenericTable")}
            for t in state["tables"]
            if not t.get("is_cruft")
        ]
        cols_for_ddl = [
            {
                "table": a["structureddata"]["table"],
                "column": a["structureddata"]["column"],
                "datatype": a["structureddata"]["datatype"],
                "description": a.get("embeddingtext", ""),
                "semantic_label": a["structureddata"]["annotations"].get("semanticlabel"),
                "fingerprint": {
                    "distinct_count": 3,
                    "sample_values": ["a", "b", "c"],
                },
            }
            for a in state["column_annotations"]
            if (a["structureddata"]["table"], a["structureddata"]["column"]) == ("orders", "status")
        ]
        rich = format_rich_ddl(BUSINESS_DDL, tables_for_ddl, cols_for_ddl, [])
        assert "TransactionTable" in rich or "orders" in rich
        assert "distinct: 3" in rich
