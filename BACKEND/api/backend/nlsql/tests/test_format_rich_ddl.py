"""Tests for context_assembler.format_rich_ddl (SEMANTIC_LAYER_IMPROVEMENT_PLAN Phase 4).

Verifies that KB column descriptions, FK targets, and Phase 2 fingerprints are
rendered as per-column comments, and that unparseable DDL falls back to "".
"""
from __future__ import annotations

from nlsql.agent_core.nodes.context_assembler import format_rich_ddl

SCHEMA_DDL = """
CREATE TABLE customers (
    id INT NOT NULL,
    name VARCHAR(200) NOT NULL,
    email VARCHAR(255),
    created_at TIMESTAMP,
    PRIMARY KEY (id)
);

CREATE TABLE orders (
    order_id INT NOT NULL,
    customer_id INT NOT NULL,
    total DECIMAL(10,2),
    status VARCHAR(20),
    order_date DATE,
    PRIMARY KEY (order_id),
    FOREIGN KEY (customer_id) REFERENCES customers(id)
);
"""

CUSTOMER_PROFILE = {"table": "customers", "entity_type": "DimensionTable", "business_purpose": "Customer master"}
ORDER_PROFILE = {"table": "orders", "entity_type": "TransactionTable", "business_purpose": "Sales orders"}

COLUMNS = [
    {
        "table": "orders",
        "column": "total",
        "description": "Order line total before discount",
        "fingerprint": {
            "distinct_count": 1200,
            "numeric_range": [0.99, 999.99],
            "numeric_avg": 42.5,
            "nil_percent": 0.0,
        },
    },
    {
        "table": "orders",
        "column": "status",
        "description": "Order lifecycle state",
        "fingerprint": {
            "distinct_count": 6,
            "sample_values": ["cancelled", "completed", "draft", "pending", "processing", "shipped"],
        },
    },
    {
        "table": "orders",
        "column": "order_date",
        "fingerprint": {
            "temporal_range": ["2024-01-01T00:00:00", "2026-09-01T00:00:00"],
            "distinct_count": 500,
        },
    },
    {
        "table": "customers",
        "column": "email",
        "description": "Primary contact email",
    },
]

JOINS = [
    {
        "left_table": "orders",
        "left_column": "customer_id",
        "right_table": "customers",
        "right_column": "id",
        "origin": "ddl",
    },
]


def test_rich_ddl_renders_comments():
    out = format_rich_ddl(SCHEMA_DDL, [CUSTOMER_PROFILE, ORDER_PROFILE], COLUMNS, JOINS)

    assert "-- Table: customers (DimensionTable)" in out
    assert "-- Table: orders (TransactionTable)" in out

    # FK comment appears on both sides of the join
    assert "FK->customers.id" in out
    assert "FK->orders.customer_id" in out

    # Numeric fingerprint
    assert "range: 0.99-999.99, avg: 42.5" in out
    assert "distinct: 1200" in out

    # Low-cardinality sample values
    assert "cancelled, completed, draft, pending, processing, shipped" in out
    assert "distinct: 6" in out

    # Temporal range
    assert "range: 2024-01-01T00:00:00 to 2026-09-01T00:00:00" in out

    # Description comment
    assert "Order line total before discount" in out
    assert "Primary contact email" in out

    # Rebuilt DDL preserves column declarations and parenthetical block
    assert "CREATE TABLE `orders` (" in out
    assert "`order_id` INT" in out


def test_rich_ddl_skips_missing_kb_lookups():
    out = format_rich_ddl(SCHEMA_DDL, [], [], [])
    assert "-- Table: customers (GenericTable)" in out
    assert "-- Table: orders (GenericTable)" in out
    assert "range:" not in out


def test_rich_ddl_empty_on_unparseable_input():
    assert format_rich_ddl("", [], [], []) == ""
    assert format_rich_ddl("no create table here", [], [], []) == ""