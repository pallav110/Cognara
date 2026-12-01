import json
from types import SimpleNamespace

from knowledge_base.graph.diagram_payload import build_database_diagram_payload


def _current(**values):
    defaults = {
        "approval_status": "approved",
        "governance_state": "approved",
        "is_current": 1,
        "version": 2,
        "approved_by": 7,
        "approved_at": None,
        "updated_at": None,
    }
    defaults.update(values)
    return SimpleNamespace(**defaults)


def test_diagram_payload_combines_schema_governance_and_business_knowledge():
    graph = {
        "graph_version": "g_run_abc123",
        "graph_checksum": "abc123",
        "tables": {
            "orders": {
                "table_name": "orders",
                "table_type": "transactional",
                "columns": [
                    {"name": "id", "type": "BIGINT", "nullable": False},
                    {"name": "customer_id", "type": "BIGINT", "nullable": False},
                    {"name": "status", "type": "VARCHAR(30)", "nullable": False},
                ],
                "primary_key": ["id"],
                "foreign_keys": [
                    {"column": "customer_id", "ref_table": "customers", "ref_column": "id"}
                ],
            },
            "customers": {
                "table_name": "customers",
                "table_type": "dimensional",
                "columns": [{"name": "id", "type": "BIGINT", "nullable": False}],
                "primary_key": ["id"],
            },
        },
        "joins": [
            {
                "join_id": "join-orders-customers",
                "left_table": "orders",
                "left_column": "customer_id",
                "right_table": "customers",
                "right_column": "id",
                "edge_type": "fk",
                "join_type": "INNER",
                "confidence": 0.99,
                "origin": "ddl",
            }
        ],
    }
    entities = [
        _current(
            record_key="entity:table:orders",
            entity_type="table",
            table_name="orders",
            column_name=None,
            business_name="Sales Orders",
            approved_description="One row represents one customer order.",
            ai_description=None,
            source_description=None,
            evidence_json=json.dumps({
                "semantic_attributes": {
                    "row_grain": {"kind": "primary_key", "key_columns": ["id"]},
                    "primarykey": ["id"],
                    "pk_source": "ddl",
                }
            }),
        ),
        _current(
            record_key="entity:column:orders:status",
            entity_type="column",
            table_name="orders",
            column_name="status",
            business_name="Order Status",
            approved_description="Current lifecycle state of the order.",
            ai_description=None,
            source_description=None,
            data_type="VARCHAR(30)",
            is_primary_key=0,
            pk_source="none",
            is_sensitive=1,
            is_categorical=1,
            categorical_values='["pending", "complete"]',
            evidence_json=json.dumps({
                "semantic_attributes": {
                    "role": "status",
                    "semantic_roles": ["status"],
                    "nullable": False,
                }
            }),
        ),
    ]
    relationships = [
        _current(
            record_key="rel:orders:customer_id:customers:id",
            left_table="orders",
            left_column="customer_id",
            right_table="customers",
            right_column="id",
            relationship_type="MANY_TO_ONE",
            join_sql="orders.customer_id = customers.id",
            join_type="INNER",
            confidence_score=0.99,
            reason="explicit_foreign_key_constraint",
            is_recommended=1,
            relationship_semantics_json='{"cardinality":"MANY_TO_ONE"}',
        )
    ]
    rules = [
        _current(
            record_key="rule:metric:order_count",
            rule_type="metric",
            rule_name="Order Count",
            description="Number of placed orders.",
            target_table="orders",
            target_column="id",
            formula_sql="COUNT(orders.id)",
            aggregation="COUNT",
            business_context="Sales operations",
        )
    ]

    payload = build_database_diagram_payload(
        graph=graph,
        entities=entities,
        relationships=relationships,
        rules=rules,
        source={
            "company_code": "P2OL",
            "connection_id": 263,
            "database_name": "commerce",
            "schema_name": "public",
        },
    )

    assert payload["contract_version"] == "1.0"
    assert payload["summary"] == {
        "table_count": 2,
        "column_count": 4,
        "relationship_count": 1,
        "primary_key_column_count": 2,
        "foreign_key_column_count": 1,
        "join_key_column_count": 2,
        "isolated_table_count": 0,
        "sensitive_column_count": 1,
        "knowledge_item_count": 1,
    }

    orders = next(table for table in payload["tables"] if table["name"] == "orders")
    assert orders["qualified_name"] == "public.orders"
    assert orders["business_name"] == "Sales Orders"
    assert orders["description"] == "One row represents one customer order."
    assert orders["row_grain"]["key_columns"] == ["id"]
    assert orders["primary_key"] == ["id"]
    assert orders["knowledge_ids"] == ["rule:metric:order_count"]

    customer_id = next(column for column in orders["columns"] if column["name"] == "customer_id")
    assert customer_id["is_foreign_key"] is True
    assert customer_id["is_join_key"] is True
    assert customer_id["foreign_key_references"][0]["table_name"] == "customers"
    assert customer_id["foreign_key_references"][0]["relationship_id"] == (
        "rel:orders:customer_id:customers:id"
    )

    status = next(column for column in orders["columns"] if column["name"] == "status")
    assert status["business_name"] == "Order Status"
    assert status["description"] == "Current lifecycle state of the order."
    assert status["role"] == "status"
    assert status["nullable"] is False
    assert status["categorical_values"] == []
    assert status["values_redacted"] is True

    relationship = payload["relationships"][0]
    assert relationship["source"]["column_id"] == "column:orders:customer_id"
    assert relationship["target"]["column_id"] == "column:customers:id"
    assert relationship["constraint_kind"] == "foreign_key"
    assert relationship["cardinality"] == "MANY_TO_ONE"
    assert relationship["confidence"] == 0.99


def test_diagram_payload_supports_legacy_kb_records_without_governed_rows():
    graph = {
        "tables": {"events": {"table_name": "events", "columns": []}},
        "joins": [],
    }
    records = [
        {
            "id": "a1-001",
            "type": "table",
            "confidence": 0.91,
            "structureddata": {
                "tablename": "events",
                "primarykey": ["event_id"],
                "tabletype": "log_event",
                "business_purpose": "Records user activity in the product.",
                "columns": [{"name": "event_id", "type": "UUID", "is_primary_key": True}],
            },
        },
        {
            "id": "a2-001",
            "type": "column",
            "confidence": 0.9,
            "structureddata": {
                "table": "events",
                "column": "event_id",
                "datatype": "UUID",
                "role": "identifier",
                "nullable": False,
                "is_primary": True,
            },
            "embeddingtext": "Stable identifier for an activity event.",
        },
    ]

    payload = build_database_diagram_payload(graph=graph, kb_records=records)

    events = payload["tables"][0]
    assert events["description"] == "Records user activity in the product."
    assert events["table_type"] == "log_event"
    assert events["primary_key"] == ["event_id"]
    assert events["columns"][0]["data_type"] == "UUID"
    assert events["columns"][0]["description"] == "Stable identifier for an activity event."
    assert payload["summary"]["isolated_table_count"] == 1
