"""Unit tests for agent-record → KBKnowledgeRule / final-review field mapping."""

from knowledge_base.governance.rule_field_mapping import (
    build_rule_proposed_fields,
    extract_rule_column_fields,
    extract_text_fields_from_evidence,
    kind_specific_proposed_fields,
    rule_key_scope,
)
from knowledge_base.governance.utils import generate_rule_key


def test_flow_state_maps_description_table_and_stages():
    record = {
        "embeddingtext": "process flow: Product catalog enrichment workflow — enriches SKUs",
        "structureddata": {
            "flow_name": "Product catalog enrichment workflow",
            "description": "Enriches product catalog SKUs with vendor attributes",
            "business_context": "Keeps storefront catalog complete before publish",
            "stages": [{"order": 1, "name": "Ingest", "description": "Load raw SKUs", "is_terminal": False}],
            "terminal_states": ["PUBLISHED"],
            "primary_table": "products",
            "status_column": "products.status",
            "has_schema_binding": True,
        },
    }

    fields = extract_rule_column_fields(record, rule_type="flow_state", fallback_name="unnamed_flow")
    assert fields["rule_name"] == "Product catalog enrichment workflow"
    assert fields["description"] == "Enriches product catalog SKUs with vendor attributes"
    assert fields["business_context"] == "Keeps storefront catalog complete before publish"
    assert fields["target_table"] == "products"
    assert fields["target_column"] == "products.status"
    assert fields["formula_sql"] is None
    assert fields["aggregation"] is None
    assert fields["null_handling"] is None

    extras = kind_specific_proposed_fields("flow_state", record)
    assert extras["stages"][0]["name"] == "Ingest"
    assert extras["terminal_states"] == ["PUBLISHED"]
    assert extras["primary_table"] == "products"

    proposed = build_rule_proposed_fields(
        rule_type="flow_state",
        rule_name="Product catalog enrichment workflow",
        description=None,
        target_table=None,
        target_column=None,
        formula_sql=None,
        aggregation=None,
        null_handling="COALESCE",
        business_context=None,
        dependency_keys=[],
        evidence=record,
    )
    assert proposed["description"].startswith("Enriches product catalog")
    assert proposed["target_table"] == "products"
    assert proposed["null_handling"] is None
    assert proposed["stages"][0]["name"] == "Ingest"


def test_metric_keeps_formula_aggregation_and_null_handling():
    record = {
        "structureddata": {
            "metric_name": "Total Revenue",
            "description": "Sum of order amounts",
            "table": "orders",
            "column": "amount",
            "aggregation": "SUM",
            "formula": "SUM(orders.amount)",
            "null_handling": "COALESCE",
            "business_context": "Top-line sales",
        }
    }
    fields = extract_rule_column_fields(record, rule_type="metric", fallback_name="unnamed_metric")
    assert fields["rule_name"] == "Total Revenue"
    assert fields["description"] == "Sum of order amounts"
    assert fields["target_table"] == "orders"
    assert fields["target_column"] == "amount"
    assert fields["formula_sql"] == "SUM(orders.amount)"
    assert fields["aggregation"] == "SUM"
    assert fields["null_handling"] == "COALESCE"
    assert fields["business_context"] == "Top-line sales"


def test_constraint_uses_sql_fragment_and_description_as_name():
    record = {
        "structureddata": {
            "table": "orders",
            "column": "status",
            "operator": "IN",
            "values": ["open", "paid"],
            "sql_fragment": "orders.status IN ('open', 'paid')",
            "description": "Only open or paid orders are in scope",
        }
    }
    fields = extract_rule_column_fields(record, rule_type="constraint", fallback_name="unnamed_constraint")
    assert fields["rule_name"] == "Only open or paid orders are in scope"
    assert fields["formula_sql"] == "orders.status IN ('open', 'paid')"
    assert fields["target_table"] == "orders"
    assert fields["target_column"] == "status"
    assert fields["null_handling"] is None


def test_derived_logic_maps_logic_id_and_sql_case_when():
    record = {
        "structureddata": {
            "logic_id": "order_age_bucket",
            "description": "Bucket orders by age",
            "business_rationale": "Aging reports",
            "sql_case_when": "CASE WHEN DATEDIFF(NOW(), orders.created_at) > 30 THEN 'old' ELSE 'new' END",
            "output_column": "orders.age_bucket",
            "affected_columns": ["orders.created_at"],
        }
    }
    fields = extract_rule_column_fields(record, rule_type="derived_logic", fallback_name="unnamed_constraint")
    assert fields["rule_name"] == "order_age_bucket"
    assert fields["formula_sql"].startswith("CASE WHEN")
    assert fields["target_table"] == "orders"
    assert fields["target_column"] == "age_bucket"
    assert fields["business_context"] == "Aging reports"


def test_business_rule_maps_rule_id_affected_tables_and_sql_hint():
    record = {
        "structureddata": {
            "rule_id": "active_order_status",
            "description": "Orders must have a known status",
            "sql_hint": "orders.status IS NOT NULL",
            "business_impact": "Prevents orphaned fulfillment",
            "affected_tables": ["orders"],
            "affected_columns": ["orders.status"],
        }
    }
    fields = extract_rule_column_fields(record, rule_type="business_rule", fallback_name="unnamed_rule")
    assert fields["rule_name"] == "active_order_status"
    assert fields["description"] == "Orders must have a known status"
    assert fields["target_table"] == "orders"
    assert fields["target_column"] == "status"
    assert fields["formula_sql"] == "orders.status IS NOT NULL"
    assert fields["business_context"] == "Prevents orphaned fulfillment"


def test_role_semantics_maps_table_column_and_description():
    record = {
        "structureddata": {
            "role_name": "Customer Role",
            "description": "Identifies the buying party",
            "table": "customers",
            "column": "id",
            "match_type": "exact",
        }
    }
    fields = extract_rule_column_fields(record, rule_type="role_semantics", fallback_name="unnamed_role")
    assert fields["rule_name"] == "Customer Role"
    assert fields["description"] == "Identifies the buying party"
    assert fields["target_table"] == "customers"
    assert fields["target_column"] == "id"


def test_kpi_maps_table_context_and_formula():
    record = {
        "structureddata": {
            "kpi_name": "Monthly Target",
            "description": "Revenue vs monthly goal",
            "formula": "SUM(orders.amount)",
            "table_context": "orders",
            "dependencies": ["orders.amount"],
        }
    }
    fields = extract_rule_column_fields(record, rule_type="kpi_target", fallback_name="unnamed_kpi")
    assert fields["rule_name"] == "Monthly Target"
    assert fields["description"] == "Revenue vs monthly goal"
    assert fields["target_table"] == "orders"
    assert fields["target_column"] == "amount"
    assert fields["formula_sql"] == "SUM(orders.amount)"
    assert fields["null_handling"] is None


def test_glossary_maps_definition_from_normalized_json():
    evidence = {
        "claim_id": "clm_1",
        "claim_text": "GMV is gross merchandise value",
        "normalized_json": {
            "term": "GMV",
            "definition": "Gross merchandise value of completed orders",
            "scope": "commerce",
            "synonyms": ["gross sales"],
        },
    }
    desc, ctx = extract_text_fields_from_evidence(evidence)
    assert desc == "Gross merchandise value of completed orders"
    assert ctx == "commerce"
    extras = kind_specific_proposed_fields("glossary", evidence)
    assert extras["term"] == "GMV"
    assert extras["synonyms"] == ["gross sales"]


def test_kpi_unknown_table_context_is_ignored():
    fields = extract_rule_column_fields(
        {"structureddata": {"kpi_name": "X", "table_context": "unknown"}},
        rule_type="kpi_target",
        fallback_name="unnamed_kpi",
    )
    assert fields["target_table"] is None


def _role_key(table: str, column: str, name: str = "reviewer") -> str:
    mapped = extract_rule_column_fields(
        {"structureddata": {"role_name": name, "table": table, "column": column, "description": name}},
        rule_type="role_semantics",
        fallback_name="unnamed_role",
    )
    t_table, t_col = rule_key_scope(mapped)
    return generate_rule_key("role_semantics", mapped["rule_name"], target_table=t_table, target_column=t_col)


def _flow_key(table: str, status_column: str | None, name: str = "Order lifecycle") -> str:
    mapped = extract_rule_column_fields(
        {
            "structureddata": {
                "flow_name": name,
                "primary_table": table,
                "status_column": status_column,
                "description": name,
            }
        },
        rule_type="flow_state",
        fallback_name="unnamed_flow",
    )
    t_table, t_col = rule_key_scope(mapped)
    return generate_rule_key("flow_state", mapped["rule_name"], target_table=t_table, target_column=t_col)


def test_same_named_roles_on_different_tables_get_distinct_keys():
    k1 = _role_key("customer_reviews", "customer_id")
    k2 = _role_key("order_reviews", "review_id")
    assert k1 != k2
    assert k1.endswith(":customer_reviews:customer_id")
    assert k2.endswith(":order_reviews:review_id")
    assert k1 != generate_rule_key("role_semantics", "reviewer")


def test_same_named_flows_on_different_tables_get_distinct_keys():
    k1 = _flow_key("orders", "orders.order_status")
    k2 = _flow_key("order_payments", None)
    assert k1 != k2
    assert ":orders:order_status" in k1
    assert k2.endswith(":order_payments:-")
    assert k1 != generate_rule_key("flow_state", "Order lifecycle")
