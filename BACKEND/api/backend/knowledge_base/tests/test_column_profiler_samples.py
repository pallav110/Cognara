"""
Test Column Profiler Sample Extraction and Entity Staging Integration.

Demonstrates:
1. Column eligibility filtering (including PII, PK/FK, and datatype exclusions).
2. AST query generation & sample value extraction from DB engine.
3. Updating column dictionary flags (`is_categorical=True`, `categorical_values`).
4. Staging profile metadata (`profile_json`) and descriptions in governance staging service.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from knowledge_base.agents.categorical_profiler import (
    build_profile_sql,
    build_table_profile_sql,
    categorical_profiler_node,
    is_eligible_column,
    profile_categorical_table,
    validate_sample_shape,
)
from knowledge_base.governance.staging_service import upsert_entity_proposal


class TestColumnProfilerEligibility:
    """Tests for Layer 1 candidate filtering: is_eligible_column."""

    def test_eligible_columns_include_status_type_enum(self):
        """Categorical columns like status, type, priority, boolean flags should be eligible."""
        eligible_cols = [
            {"name": "order_status", "type": "varchar(30)"},
            {"name": "payment_method", "type": "enum('credit','debit','paypal')"},
            {"name": "user_role", "type": "char(10)"},
            {"name": "priority_level", "type": "smallint"},
            {"name": "is_active", "type": "boolean"},
        ]
        for col in eligible_cols:
            assert is_eligible_column(col) is True, f"Expected {col['name']} to be eligible"

    def test_ineligible_pii_columns_are_filtered(self):
        """PII columns (email, phone, ssn, password, credit card, etc.) must be filtered out."""
        pii_cols = [
            {"name": "user_email", "type": "varchar(255)"},
            {"name": "customer_phone_number", "type": "varchar(20)"},
            {"name": "employee_ssn", "type": "varchar(11)"},
            {"name": "account_password", "type": "varchar(64)"},
            {"name": "api_secret_token", "type": "varchar(128)"},
            {"name": "credit_card_number", "type": "varchar(16)"},
            {"name": "first_name", "type": "varchar(50)"},
            {"name": "billing_address", "type": "varchar(255)"},
        ]
        for col in pii_cols:
            assert is_eligible_column(col) is False, f"Expected PII column {col['name']} to be excluded"

    def test_ineligible_identifiers_and_pks_are_filtered(self):
        """Primary keys, foreign keys, and identifier columns should not be profiled as categorical."""
        id_cols = [
            {"name": "id", "type": "int", "is_primary": True},
            {"name": "customer_id", "type": "int", "is_foreign": True},
            {"name": "order_fk", "type": "int"},
            {"name": "product_key", "type": "varchar(50)"},
            {"name": "country_code", "type": "varchar(10)"},
        ]
        for col in id_cols:
            assert is_eligible_column(col) is False, f"Expected ID column {col['name']} to be excluded"

    def test_ineligible_datatypes_are_filtered(self):
        """Datatypes like text, blob, datetime, decimal, json must be excluded from profiling."""
        type_cols = [
            {"name": "notes", "type": "text"},
            {"name": "description", "type": "longtext"},
            {"name": "created_at", "type": "datetime"},
            {"name": "total_amount", "type": "decimal(10,2)"},
            {"name": "metadata_json", "type": "json"},
            {"name": "raw_blob", "type": "blob"},
        ]
        for col in type_cols:
            assert is_eligible_column(col) is False, f"Expected datatype column {col['name']} ({col['type']}) to be excluded"


class TestColumnProfilerExtraction:
    """Tests for SQL generation and sample extraction."""

    def test_ast_profile_sql_generation(self):
        """Verify dialect-aware SQL query generation for single and table-batched profiling."""
        sql_single = build_profile_sql("orders", "status", dialect="mysql", sample_limit=300)
        assert "orders" in sql_single
        assert "status" in sql_single

        sql_batch = build_table_profile_sql("orders", ["status", "payment_type"], dialect="postgres", sample_limit=300)
        assert "orders" in sql_batch
        assert "status" in sql_batch
        assert "payment_type" in sql_batch

    @pytest.mark.asyncio
    async def test_profile_categorical_table_sample_extraction(self):
        """Test extracting distinct sample values from a mock DB engine."""
        mock_db = MagicMock()
        mock_db.execute_query_async = AsyncMock(return_value=[
            {"status": "PENDING", "payment_method": "CREDIT_CARD"},
            {"status": "PROCESSING", "payment_method": "PAYPAL"},
            {"status": "COMPLETED", "payment_method": "CREDIT_CARD"},
            {"status": "CANCELLED", "payment_method": "DEBIT_CARD"},
            {"status": "COMPLETED", "payment_method": "PAYPAL"},
        ])

        profiles = await profile_categorical_table(
            mock_db, "orders", ["status", "payment_method"], dialect="mysql"
        )

        assert "status" in profiles
        assert profiles["status"] == ["CANCELLED", "COMPLETED", "PENDING", "PROCESSING"]
        assert "payment_method" in profiles
        assert profiles["payment_method"] == ["CREDIT_CARD", "DEBIT_CARD", "PAYPAL"]

    @pytest.mark.asyncio
    async def test_categorical_profiler_node_populates_state(self):
        """Test that categorical_profiler_node updates state['categorical_profiles'] and column dictionaries."""
        mock_db = MagicMock()
        mock_db.execute_query_async = AsyncMock(return_value=[
            {"status": "OPEN", "priority": "HIGH"},
            {"status": "CLOSED", "priority": "MEDIUM"},
            {"status": "OPEN", "priority": "LOW"},
            {"status": "PENDING", "priority": "HIGH"},
        ])

        state = {
            "tables": [
                {
                    "name": "tickets",
                    "columns": [
                        {"name": "ticket_id", "type": "int", "is_primary": True},
                        {"name": "status", "type": "varchar(20)"},
                        {"name": "priority", "type": "varchar(10)"},
                    ],
                }
            ],
            "db_engine": mock_db,
            "dialect": "mysql",
        }

        updated_state = await categorical_profiler_node(state)

        cat_profiles = updated_state.get("categorical_profiles", {})
        assert "tickets.status" in cat_profiles
        assert cat_profiles["tickets.status"] == ["CLOSED", "OPEN", "PENDING"]
        assert "tickets.priority" in cat_profiles
        assert cat_profiles["tickets.priority"] == ["HIGH", "LOW", "MEDIUM"]

        # Check column dict mutation
        cols = updated_state["tables"][0]["columns"]
        status_col = next(c for c in cols if c["name"] == "status")
        assert status_col.get("is_categorical") is True
        assert status_col.get("categorical_values") == ["CLOSED", "OPEN", "PENDING"]


class TestStagingWithProfileSamplesAndDescriptions:
    """Test staging profiled columns into KBKnowledgeEntity with profile_json and descriptions."""

    @pytest.mark.asyncio
    async def test_upsert_entity_proposal_with_profile_json(self):
        """Verify column entity proposal upsert persists extracted samples and descriptions."""
        mock_db = AsyncMock()
        mock_db.add = MagicMock()
        mock_res = MagicMock()
        mock_res.scalar_one_or_none.return_value = None
        mock_db.execute = AsyncMock(return_value=mock_res)

        # Setup async context manager for db.begin_nested()
        nested_cm = MagicMock()
        nested_cm.__aenter__ = AsyncMock(return_value=None)
        nested_cm.__aexit__ = AsyncMock(return_value=None)
        mock_db.begin_nested = MagicMock(return_value=nested_cm)

        profile_metadata = {
            "status": "profiled",
            "strategy": "bounded_distinct",
            "distinct_count": 3,
            "non_null_count": 450,
            "values": ["CLOSED", "OPEN", "PENDING"],
            "value_redaction": "none",
        }

        entity = await upsert_entity_proposal(
            mock_db,
            company_code="COMP_001",
            connection_id=10,
            run_id="run_test_profile",
            record_key="entity:column:tickets:status",
            entity_type="column",
            table_name="tickets",
            column_name="status",
            business_name="Ticket Status",
            source_description="Status column in support tickets table",
            ai_description="Categorical column representing ticket lifecycle state (samples: CLOSED, OPEN, PENDING).",
            data_type="varchar(20)",
            is_categorical=True,
            categorical_values=["CLOSED", "OPEN", "PENDING"],
            profile_json=profile_metadata,
            governance_state="pending_approval",
        )

        assert entity.record_key == "entity:column:tickets:status"
        assert entity.is_categorical == 1
        assert entity.categorical_values == ["CLOSED", "OPEN", "PENDING"]
        assert entity.ai_description == "Categorical column representing ticket lifecycle state (samples: CLOSED, OPEN, PENDING)."

        # Verify serialized profile_json contains extracted samples
        parsed_prof = json.loads(entity.profile_json)
        assert parsed_prof["status"] == "profiled"
        assert parsed_prof["values"] == ["CLOSED", "OPEN", "PENDING"]
        assert parsed_prof["distinct_count"] == 3
