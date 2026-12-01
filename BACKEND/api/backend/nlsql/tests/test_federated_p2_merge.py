"""Spice dual-home extras must survive phase3 p2 build into SQL gen."""
from nlsql.supervisor.phase3_assembler import _merge_federated_extras_into_p2
from nlsql.supervisor.phase5_sql_gen import (
    _bound_slot_prompt,
    _engine_noise_prompt,
    _required_joins_prompt,
)


def test_merge_federated_extras_keeps_c359_and_join():
    p2 = {
        "tables": ["orders", "customers"],
        "columns": {
            "orders": [{"name": "order_id"}, {"name": "customer_id"}],
            "customers": [{"name": "customer_id"}, {"name": "customer_name"}],
        },
        "join_paths": [
            {
                "join_type": "INNER JOIN",
                "from_table": "orders",
                "to_table": "customers",
                "condition": "orders.customer_id = customers.customer_id",
            }
        ],
    }
    merged, tables = _merge_federated_extras_into_p2(
        p2,
        grounded_tables=["orders", "customers", "c359_customers"],
        column_context={
            "orders": ["order_id", "customer_id"],
            "customers": ["customer_id", "customer_name"],
            "c359_customers": ["_id", "customer_id", "loyalty_tier"],
        },
        join_conditions=[
            {
                "from_table": "customers",
                "from_col": "customer_id",
                "to_table": "c359_customers",
                "to_col": "customer_id",
            }
        ],
    )
    assert "c359_customers" in tables
    assert any(c["name"] == "loyalty_tier" for c in merged["columns"]["c359_customers"])
    assert any(
        {j["from_table"], j["to_table"]} == {"customers", "c359_customers"}
        for j in merged["join_paths"]
    )


def test_bound_slot_prompt_mandates_loyalty_column():
    text = _bound_slot_prompt([
        {
            "slot_type": "dimension",
            "value": "loyalty tier",
            "covered_by": "c359_customers",
            "covered_column": "loyalty_tier",
        },
        {
            "slot_type": "entity",
            "value": "MySQL",
            "normalized": "mysql",
            "covered_by": None,
        },
    ])
    assert "c359_customers.loyalty_tier" in text
    assert "customer_segment" in text  # warn against lookalike
    assert "MySQL" not in text


def test_engine_noise_prompt_blocks_source_filter():
    text = _engine_noise_prompt([
        {"value": "MySQL", "normalized": "mysql"},
    ])
    assert "source='MySQL'" in text or "source=" in text


def test_required_joins_prompt_lists_dual_home_edge():
    text = _required_joins_prompt(
        {
            "join_conditions": [
                {
                    "from_table": "customers",
                    "from_col": "customer_id",
                    "to_table": "c359_customers",
                    "to_col": "customer_id",
                }
            ]
        },
        {},
    )
    assert "c359_customers" in text
    assert "customer_id" in text
