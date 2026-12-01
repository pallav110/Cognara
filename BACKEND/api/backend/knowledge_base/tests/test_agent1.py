"""
Tests for Agent 1 — Table Extraction, Classification, and Enrichment.
Covers 1A (parser) and 1B (classifier) deterministically.
1C (LLM enrichment) is tested with a mock to avoid real API calls.
"""
from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

from knowledge_base.agents.agent1_tables import (
    CRUFT_TABLE_PATTERNS,
    ENTITY_TYPE_PATTERNS,
    agent1a_table_parser,
    agent1b_table_classifier,
    agent1c_table_enricher,
    agent1_tables,
    infer_entity_type,
    is_cruft_table,
    parse_ddl,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

BASIC_DDL = """
CREATE TABLE users (
    id INT NOT NULL AUTO_INCREMENT,
    username VARCHAR(100) NOT NULL,
    email VARCHAR(255),
    created_at DATETIME NOT NULL,
    status VARCHAR(20),
    PRIMARY KEY (id)
);
"""

MULTI_TABLE_DDL = """
CREATE TABLE customers (
    customer_id INT NOT NULL,
    name VARCHAR(200) NOT NULL,
    created_at TIMESTAMP,
    PRIMARY KEY (customer_id)
);

CREATE TABLE orders (
    order_id INT NOT NULL,
    customer_id INT NOT NULL,
    total DECIMAL(10,2),
    order_date DATE,
    status VARCHAR(20),
    PRIMARY KEY (order_id),
    FOREIGN KEY (customer_id) REFERENCES customers(customer_id)
);
"""

NO_FK_DDL = """
CREATE TABLE products (
    product_id INT NOT NULL,
    product_name VARCHAR(255) NOT NULL,
    category_code VARCHAR(50),
    price DECIMAL(10,2),
    PRIMARY KEY (product_id)
);
"""

BRIDGE_DDL = """
CREATE TABLE order_product_mapping (
    order_id INT NOT NULL,
    product_id INT NOT NULL,
    quantity INT,
    FOREIGN KEY (order_id) REFERENCES orders(order_id),
    FOREIGN KEY (product_id) REFERENCES products(product_id)
);
"""

LOG_DDL = """
CREATE TABLE audit_log (
    log_id INT NOT NULL AUTO_INCREMENT,
    user_id INT,
    action VARCHAR(100),
    created_at TIMESTAMP NOT NULL,
    PRIMARY KEY (log_id)
);
"""

SCHEMA_QUALIFIED_DDL = """
CREATE TABLE sales.invoice (
    invoice_id INT NOT NULL,
    customer_id INT NOT NULL,
    invoice_date DATE,
    total DECIMAL(12,2),
    PRIMARY KEY (invoice_id),
    FOREIGN KEY (customer_id) REFERENCES sales.customers(customer_id)
);
"""

# LangChain get_table_info() format — no trailing semicolons, ENGINE= suffix,
# and /* N rows */ comment blocks. This is the format coming from the Redis
# schema cache, which caused parse_ddl to return [] before the regex fix.
LANGCHAIN_FORMAT_DDL = """
CREATE TABLE users (
\tid BIGINT(20) NOT NULL DEFAULT 0,
\tusername VARCHAR(100) NOT NULL,
\tcreated_at DATETIME
)ENGINE=InnoDB COLLATE utf8mb4_general_ci DEFAULT CHARSET=utf8mb4

/*
3 rows from users table:
id\tusername\tcreated_at
1\talice\t2024-01-01
*/

CREATE TABLE orders (
\torder_id INT NOT NULL,
\tuser_id BIGINT(20) NOT NULL,
\ttotal DECIMAL(10,2),
\tPRIMARY KEY (order_id),
\tFOREIGN KEY (user_id) REFERENCES users(id)
)ENGINE=InnoDB DEFAULT CHARSET=utf8mb4

/*
3 rows from orders table:
order_id\tuser_id\ttotal
100\t1\t99.99
*/
"""


# ---------------------------------------------------------------------------
# Agent 1A tests
# ---------------------------------------------------------------------------

class TestAgent1AParser:

    def test_basic_ddl_parses_one_table(self):
        state = agent1a_table_parser({"ddl": BASIC_DDL})
        assert "error" not in state or state.get("tables")
        assert len(state["tables"]) == 1
        t = state["tables"][0]
        assert t["table_name"] == "users"
        assert t["schema"] == ""
        assert t["full_name"] == "users"

    def test_basic_ddl_columns_extracted(self):
        state = agent1a_table_parser({"ddl": BASIC_DDL})
        t = state["tables"][0]
        col_names = [c["name"] for c in t["columns"]]
        assert "id" in col_names
        assert "username" in col_names
        assert "email" in col_names

    def test_basic_ddl_primary_key(self):
        state = agent1a_table_parser({"ddl": BASIC_DDL})
        t = state["tables"][0]
        assert "id" in t["primary_key"]

    def test_parse_ddl_extracts_table_and_column_comments(self):
        ddl = """
        CREATE TABLE users (
            id INT COMMENT 'primary key',
            name VARCHAR(100) COMMENT 'display name'
        ) COMMENT='user accounts';
        """
        tables = parse_ddl(ddl)
        assert len(tables) == 1
        assert tables[0]["comment"] == "user accounts"
        comments = {c["name"]: c.get("comment") for c in tables[0]["columns"]}
        assert comments["id"] == "primary key"
        assert comments["name"] == "display name"

    def test_basic_ddl_has_timestamp(self):
        state = agent1a_table_parser({"ddl": BASIC_DDL})
        assert state["tables"][0]["has_timestamp"] is True

    def test_basic_ddl_has_status_column(self):
        state = agent1a_table_parser({"ddl": BASIC_DDL})
        assert state["tables"][0]["has_status_column"] is True

    def test_multi_table_ddl(self):
        state = agent1a_table_parser({"ddl": MULTI_TABLE_DDL})
        assert len(state["tables"]) == 2
        names = {t["table_name"] for t in state["tables"]}
        assert names == {"customers", "orders"}

    def test_foreign_key_extracted(self):
        state = agent1a_table_parser({"ddl": MULTI_TABLE_DDL})
        orders = next(t for t in state["tables"] if t["table_name"] == "orders")
        assert len(orders["foreign_keys"]) == 1
        fk = orders["foreign_keys"][0]
        # Contract shape: singular keys
        assert fk["column"] == "customer_id"
        assert fk["ref_table"] == "customers"
        assert fk["ref_column"] == "customer_id"

    def test_no_fk_ddl(self):
        state = agent1a_table_parser({"ddl": NO_FK_DDL})
        t = state["tables"][0]
        assert t["foreign_keys"] == []
        assert t["has_timestamp"] is False

    def test_schema_qualified_table(self):
        state = agent1a_table_parser({"ddl": SCHEMA_QUALIFIED_DDL})
        t = state["tables"][0]
        assert t["table_name"] == "invoice"
        assert t["schema"] == "sales"
        assert t["full_name"] == "sales.invoice"

    def test_empty_ddl_sets_error(self):
        state = agent1a_table_parser({"ddl": ""})
        assert "error" in state
        assert state["tables"] == []

    def test_no_ddl_key_sets_error(self):
        state = agent1a_table_parser({})
        assert "error" in state

    def test_unparseable_ddl_sets_error(self):
        state = agent1a_table_parser({"ddl": "SELECT * FROM foo;"})
        assert state["tables"] == []
        assert "error" in state

    def test_langchain_format_ddl_parses_tables(self):
        """DDL from LangChain get_table_info() has no trailing semicolons — must parse correctly."""
        state = agent1a_table_parser({"ddl": LANGCHAIN_FORMAT_DDL})
        assert state.get("tables"), f"Expected tables, got error: {state.get('error')}"
        assert len(state["tables"]) == 2
        names = {t["table_name"] for t in state["tables"]}
        assert names == {"users", "orders"}

    def test_langchain_format_foreign_key_extracted(self):
        state = agent1a_table_parser({"ddl": LANGCHAIN_FORMAT_DDL})
        orders = next(t for t in state["tables"] if t["table_name"] == "orders")
        assert len(orders["foreign_keys"]) == 1
        fk = orders["foreign_keys"][0]
        assert fk["column"] == "user_id"
        assert fk["ref_table"] == "users"


# ---------------------------------------------------------------------------
# Agent 1B tests
# ---------------------------------------------------------------------------

class TestAgent1BClassifier:

    def _run(self, ddl: str) -> list:
        state = agent1a_table_parser({"ddl": ddl})
        state = agent1b_table_classifier(state)
        return state["tables"]

    def test_orders_is_transactional(self):
        tables = self._run(MULTI_TABLE_DDL)
        orders = next(t for t in tables if t["table_name"] == "orders")
        assert orders["table_type"] == "transactional"

    def test_bridge_table_classified(self):
        ddl = MULTI_TABLE_DDL + NO_FK_DDL + BRIDGE_DDL
        tables = self._run(ddl)
        bridge = next(t for t in tables if t["table_name"] == "order_product_mapping")
        assert bridge["table_type"] == "bridge"

    def test_log_event_classified(self):
        tables = self._run(LOG_DDL)
        assert tables[0]["table_type"] == "log_event"

    def test_no_fk_product_classified(self):
        tables = self._run(NO_FK_DDL)
        # products has no FK, no timestamp — should be dimensional or reference
        assert tables[0]["table_type"] in ("dimensional", "reference", "transactional")

    def test_all_tables_have_type(self):
        state = agent1a_table_parser({"ddl": MULTI_TABLE_DDL})
        state = agent1b_table_classifier(state)
        for t in state["tables"]:
            assert "table_type" in t
            assert t["table_type"] in (
                "transactional", "dimensional", "reference", "bridge", "log_event"
            )

    def test_empty_tables_no_crash(self):
        state = agent1b_table_classifier({"tables": []})
        assert state["tables"] == []


# ---------------------------------------------------------------------------
# Entity Type Inference tests (mirrors Metabase analyze/classifiers/name.clj)
# ---------------------------------------------------------------------------

class TestEntityType:

    def test_pattern_count_includes_plan_phase3_extensions(self):
        # Metabase parity (16) + SEMANTIC_LAYER_IMPROVEMENT_PLAN Phase 3 (6).
        assert len(ENTITY_TYPE_PATTERNS) == 22

    def test_transaction_types(self):
        for name in ("orders", "order", "order_items", "purchase_order",
                     "transactions", "transaction", "sales", "sale",
                     "sales_order_header", "invoice_orders"):
            assert infer_entity_type(name) == "TransactionTable", name

    def test_product_types(self):
        for name in ("products", "product", "product_catalog", "kit_products",
                     "items", "item", "sku", "sku_master"):
            assert infer_entity_type(name) == "ProductTable", name

    def test_user_types(self):
        for name in ("users", "user", "user_profiles", "accounts", "account",
                     "people", "persons", "employees", "employee", "guest_users"):
            assert infer_entity_type(name) == "UserTable", name

    def test_event_types(self):
        for name in ("events", "event", "checkin", "checkins", "logs", "log",
                     "event_log", "audit_log"):
            assert infer_entity_type(name) == "EventTable", name

    def test_subscription_types(self):
        for name in ("subscriptions", "subscription"):
            assert infer_entity_type(name) == "SubscriptionTable", name
        # "user_subscriptions" starts with "user", which precedes "subscription"
        # in Metabase's pattern list — first match wins, so it's a UserTable.
        assert infer_entity_type("user_subscriptions") == "UserTable"

    def test_company_types(self):
        for name in ("companies", "company", "vendor", "vendors", "vendor_master",
                     "suppliers", "supplier"):
            assert infer_entity_type(name) == "CompanyTable", name

    def test_payment_types(self):
        for name in ("payments", "payment", "invoices", "invoice", "billing", "billing_runs"):
            assert infer_entity_type(name) == "PaymentTable", name

    def test_generic_fallback(self):
        for name in ("customers", "inventory", "ledger", "forecast",
                     "inventory_ledger_entry", "", None):
            assert infer_entity_type(name) == "GenericTable", name

    def test_case_insensitive(self):
        assert infer_entity_type("USERS") == "UserTable"
        assert infer_entity_type("Orders") == "TransactionTable"

    def test_first_match_wins(self):
        # "user_log" matches ^user (UserTable) before ^log (EventTable).
        assert infer_entity_type("user_log") == "UserTable"
        # "company_users" matches ^user, which precedes ^company in Metabase's
        # pattern list — first match wins, so it's a UserTable.
        assert infer_entity_type("company_users") == "UserTable"

    def test_prefix_vs_suffix(self):
        # token must be a prefix OR a suffix — mid-word matches do NOT count.
        assert infer_entity_type("users_extra") == "UserTable"   # prefix
        assert infer_entity_type("guest_users") == "UserTable"   # suffix
        assert infer_entity_type("user_extra") == "UserTable"    # prefix
        assert infer_entity_type("customer_file_users") == "UserTable"  # suffix
        assert infer_entity_type("order_management_table") == "TransactionTable"  # prefix
        assert infer_entity_type("sales_records_table") == "TransactionTable"     # prefix

    def test_entity_type_wired_into_1b(self):
        state = agent1b_table_classifier({"tables": [
            {"table_name": "orders", "columns": [], "foreign_keys": [],
             "has_timestamp": False, "has_status_column": False},
            {"table_name": "products", "columns": [], "foreign_keys": [],
             "has_timestamp": False, "has_status_column": False},
            {"table_name": "unrelated_table", "columns": [], "foreign_keys": [],
             "has_timestamp": False, "has_status_column": False},
        ]})
        types = {t["table_name"]: t["entity_type"] for t in state["tables"]}
        assert types["orders"] == "TransactionTable"
        assert types["products"] == "ProductTable"
        assert types["unrelated_table"] == "GenericTable"

    @pytest.mark.asyncio
    async def test_entity_type_in_1c_record(self):
        state = agent1a_table_parser({"ddl": MULTI_TABLE_DDL})
        state = agent1b_table_classifier(state)
        state = await agent1c_table_enricher(state)
        assert len(state["table_annotations"]) == 2
        by_name = {ann["structureddata"]["tablename"]: ann for ann in state["table_annotations"]}
        assert by_name["customers"]["structureddata"]["entitytype"] == "GenericTable"
        assert by_name["orders"]["structureddata"]["entitytype"] == "TransactionTable"


# ---------------------------------------------------------------------------
# Cruft / framework table detection tests (mirrors Metabase tables.clj)
# ---------------------------------------------------------------------------

class TestCruftTables:

    def test_pattern_count_includes_plan_phase5_extensions(self):
        # Metabase crufty-table-patterns (40) + SEMANTIC_LAYER_IMPROVEMENT_PLAN Phase 5 (7).
        assert len(CRUFT_TABLE_PATTERNS) == 47

    def test_django_framework_tables_are_cruft(self):
        for name in ("auth_group", "auth_group_permissions", "auth_permission",
                     "django_admin_log", "django_content_type", "django_migrations",
                     "django_session", "django_site", "south_migrationhistory",
                     "user_groups", "user_user_permissions"):
            assert is_cruft_table(name) is True, name

    def test_rails_and_active_record_tables_are_cruft(self):
        assert is_cruft_table("schema_migrations") is True
        assert is_cruft_table("ar_internal_metadata") is True

    def test_plan_phase5_migration_tables_are_cruft(self):
        for name in (
            "auth_user",
            "migrations",
            "password_resets",
            "alembic_version",
            "flyway_schema_history",
            "knex_migrations",
            "schema_version",
        ):
            assert is_cruft_table(name) is True, name

    def test_liquibase_lobos_and_mssql_are_cruft(self):
        for name in ("databasechangelog", "databasechangeloglock", "lobos_migrations"):
            assert is_cruft_table(name) is True, name
        # MSSQL sync helper prefix
        assert is_cruft_table("syncobj_0x17C8FE") is True

    def test_postgis_nginx_spatial_are_cruft(self):
        for name in ("spatial_ref_sys", "nginx_access_log"):
            assert is_cruft_table(name) is True, name

    def test_drupal_generic_suffixes(self):
        assert is_cruft_table("node_cache") is True          # .*_cache$
        assert is_cruft_table("node_revision") is True        # .*_revision$
        assert is_cruft_table("cache_page") is True           # ^cache.*
        assert is_cruft_table("watchdog") is True

    def test_case_insensitive(self):
        assert is_cruft_table("SCHEMA_MIGRATIONS") is True
        assert is_cruft_table("Django_Session") is True

    def test_business_tables_are_not_cruft(self):
        for name in ("orders", "products", "users", "accounts", "invoice",
                     "customers", "inventory", "vendor_master", "sales_orders",
                     "audit_log", "password", "contact", ""):
            assert is_cruft_table(name) is False, name

    def test_cruft_anchored_exact(self):
        # "django_*" pattern requires the full exact table name.
        assert is_cruft_table("django_sessions") is False
        assert is_cruft_table("auth_groups") is False

    def test_cruft_wired_into_1b(self):
        state = agent1b_table_classifier({"tables": [
            {"table_name": "orders", "columns": [], "foreign_keys": [],
             "has_timestamp": False, "has_status_column": False},
            {"table_name": "schema_migrations", "columns": [], "foreign_keys": [],
             "has_timestamp": False, "has_status_column": False},
        ]})
        by_name = {t["table_name"]: t for t in state["tables"]}
        assert by_name["orders"]["is_cruft"] is False
        assert by_name["schema_migrations"]["is_cruft"] is True

    @pytest.mark.asyncio
    async def test_cruft_in_1c_record(self):
        ddl = """
        CREATE TABLE schema_migrations (
            version VARCHAR(255) NOT NULL,
            executed_at DATETIME,
            PRIMARY KEY (version)
        );

        CREATE TABLE orders (
            order_id INT NOT NULL,
            total DECIMAL(10,2),
            PRIMARY KEY (order_id)
        );
        """
        state = agent1a_table_parser({"ddl": ddl})
        state = agent1b_table_classifier(state)
        state = await agent1c_table_enricher(state)
        assert len(state["table_annotations"]) == 2
        by_name = {ann["structureddata"]["tablename"]: ann for ann in state["table_annotations"]}
        assert by_name["schema_migrations"]["structureddata"]["iscruft"] is True
        assert by_name["schema_migrations"]["llm_enriched"] is False
        assert by_name["orders"]["structureddata"]["iscruft"] is False
        assert by_name["orders"]["llm_enriched"] is True


# ---------------------------------------------------------------------------
# Agent 1C tests (mocked LLM)
# ---------------------------------------------------------------------------

class TestAgent1CEnricher:

    def _mock_structured_llm(self, descriptions: dict):
        from knowledge_base.models.agent_outputs import TableDescriptions

        mock_llm = MagicMock()
        structured = MagicMock()

        async def _ainvoke(_prompt):
            return TableDescriptions(descriptions=descriptions)

        structured.ainvoke = _ainvoke
        mock_llm.with_structured_output.return_value = structured
        return mock_llm

    @pytest.mark.asyncio
    async def test_annotations_added(self):
        state = agent1a_table_parser({"ddl": BASIC_DDL})
        state = agent1b_table_classifier(state)
        mock_llm = self._mock_structured_llm(
            {"users": "User accounts table for authentication and profile data."}
        )
        with patch("knowledge_base.utils.llm_provider.get_llm_lite", return_value=mock_llm):
            state = await agent1c_table_enricher(state)

        assert "table_annotations" in state
        assert len(state["table_annotations"]) == 1
        ann = state["table_annotations"][0]
        assert ann["type"] == "table"  # universal KB record type
        assert ann["sourceagent"] == "agent1"
        assert "structureddata" in ann
        assert ann["structureddata"]["tablename"] == "users"
        assert ann["structureddata"]["row_grain"] == {
            "kind": "primary_key",
            "key_columns": ["id"],
            "source": "ddl",
            "confidence": 1.0,
        }
        assert "User accounts" in ann["structureddata"]["business_purpose"]

    @pytest.mark.asyncio
    async def test_llm_failure_produces_fallback(self):
        state = agent1a_table_parser({"ddl": BASIC_DDL})
        state = agent1b_table_classifier(state)
        state = await agent1c_table_enricher(state)

        assert "table_annotations" in state
        assert len(state["table_annotations"]) == 1
        ann = state["table_annotations"][0]
        assert "embeddingtext" in ann
        assert ann["embeddingtext"]

    @pytest.mark.asyncio
    async def test_multi_table_annotations(self):
        state = agent1a_table_parser({"ddl": MULTI_TABLE_DDL})
        state = agent1b_table_classifier(state)
        state = await agent1c_table_enricher(state)

        assert len(state["table_annotations"]) == 2
        for ann in state["table_annotations"]:
            assert "embeddingtext" in ann
            assert ann["embeddingtext"]
            assert ann["type"] == "table"

    @pytest.mark.asyncio
    async def test_llm_import_failure_skips_gracefully(self):
        state = agent1a_table_parser({"ddl": BASIC_DDL})
        state = agent1b_table_classifier(state)
        result = await agent1c_table_enricher(state)

        assert "table_annotations" in result
        assert len(result["table_annotations"]) == 1


# ---------------------------------------------------------------------------
# Full orchestrator test
# ---------------------------------------------------------------------------

class TestAgent1Orchestrator:

    @pytest.mark.asyncio
    async def test_full_pipeline_no_llm(self):
        """Run 1A + 1B + 1C (all deterministic, no LLM needed)."""
        state = {"ddl": MULTI_TABLE_DDL}
        result = await agent1_tables(state)

        assert len(result["tables"]) == 2
        assert all("table_type" in t for t in result["tables"])
        assert "table_annotations" in result
        assert len(result["table_annotations"]) == 2

    @pytest.mark.asyncio
    async def test_empty_ddl_halts_early(self):
        state = await agent1_tables({"ddl": ""})
        assert "error" in state
        assert state.get("tables") == []


# ---------------------------------------------------------------------------
# Helpers to inject mock without import-level patching complexity
# ---------------------------------------------------------------------------

def _run_1c_with_mock(state: dict, mock_llm) -> dict:
    """Run agent1c_table_enricher with a pre-built mock LLM injected."""
    import knowledge_base.agents.agent1_tables as mod
    original = None
    try:
        original = mod.get_llm_lite
    except AttributeError:
        pass

    # Patch at module level for the duration of the call
    with patch("knowledge_base.utils.llm_provider.get_llm_lite", return_value=mock_llm):
        return agent1c_table_enricher(state)


def _run_agent1_with_mock(state: dict, mock_llm) -> dict:
    with patch("knowledge_base.utils.llm_provider.get_llm_lite", return_value=mock_llm):
        return agent1_tables(state)
