"""Tests for supervisor/grounding_node.py — fix #10 (real table name resolution)."""
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _stable_grounding_test_env(monkeypatch):
    async def direct_to_thread(function, *args, **kwargs):
        return function(*args, **kwargs)

    async def deterministic_transform(query, record_types):
        return {record_type: query for record_type in record_types}

    monkeypatch.setattr(
        "nlsql.supervisor.grounding_node.discover_fk_neighbors",
        lambda *_args, **_kwargs: [],
    )
    monkeypatch.setattr(
        "nlsql.supervisor.grounding_node.asyncio.to_thread",
        direct_to_thread,
    )
    monkeypatch.setattr(
        "nlsql.supervisor.grounding_node.transform_query_for_retrieval",
        deterministic_transform,
    )
    with patch(
        "nlsql.supervisor.grounding_node.advise_slot_coverage",
        new=AsyncMock(return_value=[]),
    ):
        yield


def _live_slice(tables, columns):
    return {
        "columns": {
            table: [
                {
                    "name": column,
                    "type": "DECIMAL(18,2)" if column == "revenue" else "VARCHAR(255)",
                    "nullable": True,
                }
                for column in columns
            ]
            for table in tables
        },
        "pks": {},
        "unique": {},
        "fks": [],
    }


async def _run_grounding(
    state_kw: dict,
    langchain_tables=None,
    qdrant_tables=None,
    glossary_hits=None,
    exact_column_rows=None,
    table_purposes=None,
    live_columns=None,
    live_tables=None,
):
    from nlsql.commitment.catalog_fallback import CatalogFallback
    from nlsql.supervisor.grounding_node import grounding_node

    mock_db = MagicMock()
    mock_db.get_usable_table_names.return_value = langchain_tables or ["orders", "customers", "products"]

    purpose = " ".join(state_kw.get("key_entities") or [])
    qdrant_result = [
        {
            "table": t,
            "business_purpose": (table_purposes or {}).get(t, f"Stores {purpose or t}"),
            "score": 0.9,
        }
        for t in (qdrant_tables or [])
    ]

    state = {
        "connection_id": "1",
        "company_code": "co",
        "query": state_kw.get("query", ""),
        "hints": state_kw.get("hints", {}),
        "feedback_examples": state_kw.get("feedback_examples", []),
        "feedback_decision": state_kw.get("feedback_decision", ""),
        "structured_intent": {
            "metric": state_kw.get("metric", "count"),
            "key_entities": state_kw.get("key_entities", []),
            "dimensions": state_kw.get("dimensions", []),
            "filters": state_kw.get("filters", []),
            "time_range": state_kw.get("time_range", ""),
        },
    }

    async def fake_get_tables(**kwargs):
        return qdrant_result

    mock_adapter = MagicMock()
    mock_adapter.embedding_unavailable = False
    mock_adapter.get_tables = AsyncMock(side_effect=fake_get_tables)
    mock_adapter.get_columns_by_exact_name = AsyncMock(
        return_value=exact_column_rows or []
    )
    mock_adapter.get_columns_by_query = AsyncMock(return_value=[])
    mock_adapter.get_mandatory_filters = AsyncMock(return_value=[])
    mock_adapter.get_metrics = AsyncMock(return_value=[])
    mock_adapter.get_columns = AsyncMock(side_effect=lambda **kwargs: [
        {
            "table": table,
            "column": "revenue",
            "role": "metric",
            "aggregation": "SUM",
        }
        for table in kwargs.get("tables") or []
    ])

    columns = live_columns if live_columns is not None else ["id", "revenue"]

    def fake_introspect(_db, tables):
        return _live_slice(
            live_tables if live_tables is not None else tables,
            columns,
        )

    with patch("nlsql.supervisor.grounding_node.get_langchain_db", return_value=mock_db), \
         patch("nlsql.supervisor.grounding_node.KBAdapter", return_value=mock_adapter), \
         patch("nlsql.supervisor.grounding_node.match_glossary_terms", new=AsyncMock(return_value=glossary_hits or [])), \
         patch("nlsql.supervisor.grounding_node.load_governed_graph", new=AsyncMock(return_value=None)), \
         patch(
             "nlsql.supervisor.grounding_node.load_published_catalog_fallback",
             new=AsyncMock(return_value=CatalogFallback(reason="test_disabled")),
         ), \
         patch("nlsql.supervisor.grounding_node.introspect_slice", side_effect=fake_introspect), \
         patch("nlsql.supervisor.grounding_node.adispatch_custom_event", new=AsyncMock()):
        return await grounding_node(state)


async def _run_two_table_grounding(*, with_live_fk: bool):
    from nlsql.supervisor.grounding_node import grounding_node

    mock_db = MagicMock()
    mock_db.get_usable_table_names.return_value = ["order_items", "customers"]
    table_rows = [
        {
            "table": "order_items",
            "business_purpose": "Sales line items",
            "foreign_keys": [{"ref_table": "customers"}],
            "score": 0.9,
        },
        {
            "table": "customers",
            "business_purpose": "Customer directory",
            "score": 0.8,
        },
    ]
    columns = {
        "order_items": [
            {"table": "order_items", "column": "id", "role": "identifier"},
            {
                "table": "order_items",
                "column": "revenue",
                "role": "metric",
                "aggregation": "SUM",
            },
            {"table": "order_items", "column": "customer_id", "role": "identifier"},
        ],
        "customers": [
            {"table": "customers", "column": "id", "role": "identifier"},
            {"table": "customers", "column": "full_name", "role": "dimension"},
        ],
    }

    async def get_columns(**kwargs):
        return [
            row
            for table in kwargs["tables"]
            for row in columns.get(table, [])
        ]

    live = _live_slice(
        ["order_items", "customers"],
        ["id", "revenue", "customer_id", "full_name"],
    )
    live["columns"] = {
        table: [
            {
                "name": row["column"],
                "type": "DECIMAL(18,2)" if row["column"] == "revenue" else "VARCHAR(255)",
                "nullable": True,
            }
            for row in rows
        ]
        for table, rows in columns.items()
    }
    if with_live_fk:
        live["fks"] = [{
            "constraint_name": "fk_items_customer",
            "left_table": "order_items",
            "left_columns": ["customer_id"],
            "right_table": "customers",
            "right_columns": ["id"],
        }]

    adapter = MagicMock(
        get_tables=AsyncMock(return_value=table_rows),
        get_columns_by_exact_name=AsyncMock(return_value=[]),
        get_columns_by_query=AsyncMock(return_value=[]),
        get_columns=AsyncMock(side_effect=get_columns),
    )
    state = {
        "query": "sales revenue by customer",
        "connection_id": "1",
        "company_code": "co",
        "structured_intent": {
            "metric": "revenue",
            "key_entities": ["sales"],
            "dimensions": ["full_name"],
            "filters": [],
            "time_range": "",
        },
    }
    with patch("nlsql.supervisor.grounding_node.get_langchain_db", return_value=mock_db), \
         patch("nlsql.supervisor.grounding_node.KBAdapter", return_value=adapter), \
         patch("nlsql.supervisor.grounding_node.match_glossary_terms", new=AsyncMock(return_value=[])), \
         patch("nlsql.supervisor.grounding_node.load_governed_graph", new=AsyncMock(return_value=None)), \
         patch("nlsql.supervisor.grounding_node.introspect_slice", return_value=live), \
         patch("nlsql.supervisor.grounding_node.adispatch_custom_event", new=AsyncMock()):
        return await grounding_node(state)


async def _run_mandatory_grounding(*, requires_join: bool):
    from nlsql.supervisor.grounding_node import grounding_node

    tables = ["proposals", "groups"] if requires_join else ["proposals"]
    mock_db = MagicMock()
    mock_db.get_usable_table_names.return_value = tables
    table_rows = [{
        "table": "proposals",
        "business_purpose": "Grant proposals",
        "foreign_keys": (
            [{"column": "group_fk", "ref_table": "groups", "ref_column": "group_id"}]
            if requires_join
            else []
        ),
        "score": 0.9,
    }]
    columns = {
        "proposals": [
            {"table": "proposals", "column": "proposal_id", "role": "identifier"},
            {"table": "proposals", "column": "parent_id", "role": "identifier"},
            {"table": "proposals", "column": "group_fk", "role": "identifier"},
        ],
        "groups": [
            {"table": "groups", "column": "group_id", "role": "identifier"},
            {"table": "groups", "column": "status", "role": "dimension"},
        ],
    }
    mandatory_filter = {
        "sql_fragment": (
            "groups.status = 'active'"
            if requires_join
            else "proposals.parent_id IS NULL"
        ),
        "description": "Required proposal scope",
        "primary_table": "proposals",
        "filter_table": "groups" if requires_join else "proposals",
        "requires_join": requires_join,
        "join_table": "groups" if requires_join else "",
        "join_condition": (
            "proposals.group_fk = groups.group_id"
            if requires_join
            else ""
        ),
    }

    async def get_columns(**kwargs):
        return [
            row
            for table in kwargs["tables"]
            for row in columns.get(table, [])
        ]

    adapter = MagicMock(
        get_tables=AsyncMock(return_value=table_rows),
        get_columns_by_exact_name=AsyncMock(return_value=[]),
        get_columns_by_query=AsyncMock(return_value=[]),
        get_columns=AsyncMock(side_effect=get_columns),
        get_mandatory_filters=AsyncMock(return_value=[mandatory_filter]),
    )
    live = _live_slice(tables, [])
    live["columns"] = {
        table: [
            {"name": row["column"], "type": "VARCHAR(255)", "nullable": True}
            for row in rows
        ]
        for table, rows in columns.items()
        if table in tables
    }
    if requires_join:
        live["fks"] = [{
            "constraint_name": "fk_proposal_group",
            "left_table": "proposals",
            "left_columns": ["group_fk"],
            "right_table": "groups",
            "right_columns": ["group_id"],
        }]

    state = {
        "query": "count grant proposals",
        "connection_id": "1",
        "company_code": "co",
        "structured_intent": {
            "metric": "count",
            "key_entities": ["proposals"],
            "dimensions": [],
            "filters": [],
            "time_range": "",
        },
    }
    with patch("nlsql.supervisor.grounding_node.get_langchain_db", return_value=mock_db), \
         patch("nlsql.supervisor.grounding_node.KBAdapter", return_value=adapter), \
         patch("nlsql.supervisor.grounding_node.transform_query_for_retrieval", new=AsyncMock(return_value={})), \
         patch("nlsql.supervisor.grounding_node.match_glossary_terms", new=AsyncMock(return_value=[])), \
         patch("nlsql.supervisor.grounding_node.load_governed_graph", new=AsyncMock(return_value=None)), \
         patch("nlsql.supervisor.grounding_node.introspect_slice", return_value=live), \
         patch("nlsql.supervisor.grounding_node.adispatch_custom_event", new=AsyncMock()):
        return await grounding_node(state)


async def _run_dual_grounding():
    from nlsql.supervisor.grounding_node import grounding_node

    mock_db = MagicMock()
    mock_db.get_usable_table_names.return_value = ["fact_a", "fact_b"]
    mock_db.dialect = "mysql"

    async def get_columns(**kwargs):
        return [
            {
                "table": table,
                "column": "revenue",
                "role": "metric",
                "aggregation": "SUM",
            }
            for table in kwargs.get("tables") or []
        ]

    adapter = MagicMock(
        get_tables=AsyncMock(return_value=[
            {"table": "fact_a", "score": 0.8},
            {"table": "fact_b", "score": 0.8},
        ]),
        get_columns_by_exact_name=AsyncMock(return_value=[]),
        get_columns_by_query=AsyncMock(return_value=[]),
        get_columns=AsyncMock(side_effect=get_columns),
    )
    live = {
        "columns": {
            "fact_a": [{"name": "revenue", "type": "decimal"}],
            "fact_b": [{"name": "revenue", "type": "decimal"}],
        },
        "pks": {"fact_a": [], "fact_b": []},
        "unique": {},
        "fks": [],
    }
    state = {
        "query": "total revenue",
        "connection_id": "1",
        "company_code": "co",
        "grounded_tables": ["fact_a", "fact_b"],
        "structured_intent": {
            "metric": "revenue",
            "key_entities": [],
            "dimensions": [],
            "filters": [],
            "time_range": "",
        },
    }
    with patch("nlsql.supervisor.grounding_node.get_langchain_db", return_value=mock_db), \
         patch("nlsql.supervisor.grounding_node.KBAdapter", return_value=adapter), \
         patch("nlsql.supervisor.grounding_node.transform_query_for_retrieval", new=AsyncMock(return_value={})), \
         patch("nlsql.supervisor.grounding_node.match_glossary_terms", new=AsyncMock(return_value=[])), \
         patch("nlsql.supervisor.grounding_node.load_governed_graph", new=AsyncMock(return_value=None)), \
         patch("nlsql.supervisor.grounding_node.introspect_slice", return_value=live), \
         patch("nlsql.supervisor.grounding_node.adispatch_custom_event", new=AsyncMock()):
        return await grounding_node(state)


class TestGrounding:
    async def test_key_entity_is_not_membership_without_covering_candidate(self):
        result = await _run_grounding({"key_entities": ["orders"]})
        assert result["grounded_tables"] == []
        assert result["commitment_status"] == "abstain"

    async def test_exact_entity_resolves_to_real_table(self):
        result = await _run_grounding(
            {"key_entities": ["orders"]},
            qdrant_tables=["orders"],
        )
        assert "orders" in result["grounded_tables"]
        assert result["commitment_status"] == "success"
        assert result["schema_commitments"][0]["table"] == "orders"
        assert any(
            slot["slot_id"] == "entity:orders"
            for slot in result["requirement_slots"]
        )

    async def test_late_delivery_date_comparison_does_not_abstain(self):
        result = await _run_grounding(
            {
                "query": "Which orders were delivered after the estimated delivery date?",
                "key_entities": [
                    "orders",
                    "delivery dates",
                    "estimated delivery date",
                ],
                "metric": "count of orders delivered after the estimated delivery date",
            },
            qdrant_tables=["orders"],
        )
        assert result["commitment_status"] == "success"
        assert result["grounded_tables"] == ["orders"]
        slot_ids = {slot["slot_id"] for slot in result["requirement_slots"]}
        assert "entity:orders" in slot_ids
        assert "entity:delivery_dates" not in slot_ids
        assert "entity:estimated_delivery_date" not in slot_ids

    async def test_monthly_trend_succeeds_without_kb_time_flags(self):
        result = await _run_grounding(
            {
                "query": "orders trend last 5 years by month",
                "key_entities": ["orders"],
                "metric": "count",
                "dimensions": ["month"],
                "time_range": "last 5 years",
            },
            qdrant_tables=["orders"],
        )
        assert result["commitment_status"] == "success"
        assert "orders" in result["grounded_tables"]

    async def test_entity_count_phrase_monthly_trend_grounds(self):
        result = await _run_grounding(
            {
                "query": "proposals count grouped by month last 5 years",
                "key_entities": ["proposals"],
                "metric": "proposals count",
                "dimensions": ["month"],
                "time_range": "last 5 years",
            },
            langchain_tables=["proposals"],
            qdrant_tables=["proposals"],
        )
        assert result["commitment_status"] == "success"
        assert "proposals" in result["grounded_tables"]

    async def test_total_open_proposals_today_grounds(self):
        result = await _run_grounding(
            {
                "query": "give me total open proposals for today",
                "key_entities": ["proposals"],
                "metric": "total open proposals",
                "filters": ["proposal_status = open"],
                "time_range": "today",
            },
            langchain_tables=["proposals"],
            qdrant_tables=["proposals"],
        )
        assert result["commitment_status"] == "success"
        assert "proposals" in result["grounded_tables"]

    async def test_case_insensitive_resolution(self):
        result = await _run_grounding(
            {"key_entities": ["Orders"]},
            qdrant_tables=["orders"],
        )
        # Should resolve to "orders" (the real DB table name)
        assert "orders" in result["grounded_tables"]

    async def test_unknown_entity_qdrant_fallback(self):
        # "revenue" not in DB but Qdrant says "orders" matches
        result = await _run_grounding(
            {"key_entities": ["revenue"], "metric": "total revenue"},
            qdrant_tables=["orders"],
        )
        assert "orders" in result["grounded_tables"]

    async def test_available_tables_cached(self):
        result = await _run_grounding({"key_entities": ["orders"]})
        assert "orders" in result["available_tables"]
        assert "customers" in result["available_tables"]

    async def test_no_entities_fallback_to_qdrant(self):
        result = await _run_grounding(
            {"key_entities": [], "metric": "total revenue"},
            qdrant_tables=["orders"],
        )
        # Qdrant discovers "orders" even with no entities
        assert "orders" in result["grounded_tables"]

    async def test_explicit_dimension_uses_exact_column_name_retrieval(self):
        result = await _run_grounding(
            {
                "query": "break down by vendor type",
                "metric": "",
                "key_entities": [],
                "dimensions": ["vendor_type"],
            },
            langchain_tables=["purchase_orders", "inventory_items_parent"],
            exact_column_rows=[
                {
                    "table": "purchase_orders",
                    "column": "vendor_type",
                    "role": "dimension",
                },
                {
                    "table": "inventory_items_parent",
                    "column": "vendor_type",
                    "role": "dimension",
                },
            ],
        )

        exact_candidates = {
            candidate["table"]: candidate
            for candidate in result["grounding_candidates"]
            if "schema_exact:vendor_type" in candidate["arm_hits"]
        }
        assert set(exact_candidates) == {
            "purchase_orders",
            "inventory_items_parent",
        }

    async def test_total_revenue_does_not_abstain_when_money_column_exists(self):
        result = await _run_grounding(
            {
                "query": "Give me total revenue.",
                "key_entities": ["revenue"],
                "metric": "total revenue",
            },
            qdrant_tables=["orders"],
        )
        assert result["commitment_status"] == "success"
        assert "orders" in result["grounded_tables"]
        assert any(
            slot["slot_id"] == "metric:revenue"
            for slot in result["requirement_slots"]
        )
        assert not any(
            slot["slot_id"] == "entity:revenue"
            for slot in result["requirement_slots"]
        )
        assert not any(
            slot["slot_id"] == "metric:count"
            for slot in result["requirement_slots"]
        )

    async def test_langchain_db_none_abstains_without_live_validation(self):
        # No DB connection — Qdrant/entity names cannot authorize membership.
        from nlsql.supervisor.grounding_node import grounding_node

        state = {
            "connection_id": "999",
            "company_code": "co",
            "structured_intent": {"metric": "x", "key_entities": ["orders"], "dimensions": [], "filters": [], "time_range": ""},
        }
        no_hint_adapter = MagicMock(
            get_tables=AsyncMock(return_value=[]),
            get_columns_by_exact_name=AsyncMock(return_value=[]),
            get_columns_by_query=AsyncMock(return_value=[]),
            get_columns=AsyncMock(return_value=[{
                "table": "orders",
                "column": "revenue",
                "role": "metric",
                "aggregation": "SUM",
            }]),
        )
        with patch("nlsql.supervisor.grounding_node.get_langchain_db", return_value=None), \
             patch("nlsql.supervisor.grounding_node.KBAdapter", return_value=no_hint_adapter), \
             patch("nlsql.supervisor.grounding_node.match_glossary_terms", new=AsyncMock(return_value=[])), \
             patch("nlsql.supervisor.grounding_node.adispatch_custom_event", new=AsyncMock()):
            result = await grounding_node(state)

        assert result["grounded_tables"] == []
        assert result["available_tables"] == []
        assert result["commitment_status"] == "abstain"

    async def test_solver_abstain_with_precommit_still_projects_tables(self):
        result = await _run_grounding(
            {
                "query": "count widgets",
                "key_entities": ["widgets"],
                "metric": "count",
                "hints": {"table_hints": ["products"]},
            },
            qdrant_tables=["products"],
            table_purposes={"products": "Product catalog"},
        )
        assert "products" in result["grounded_tables"]
        assert result.get("grounding_failure") is None
        assert result["commitment_status"] in {"success", "unproved_join"}
        assert any(
            slot["slot_id"] == "entity:widgets" and slot["status"] == "uncovered"
            for slot in result["requirement_slots"]
        )

    async def test_catalog_slot_mismatch_still_projects_tables(self):
        result = await _run_grounding(
            {
                "query": "total revenue from orders",
                "key_entities": ["orders"],
                "metric": "revenue",
            },
            qdrant_tables=["orders"],
            live_columns=["id"],
        )
        assert "orders" in result["grounded_tables"]
        assert result.get("grounding_failure") is None
        assert result["commitment_status"] in {"success", "unproved_join"}

    async def test_missing_catalog_table_is_dropped_remaining_kept(self):
        result = await _run_grounding(
            {
                "query": "count orders and customers",
                "key_entities": ["orders", "customers"],
                "metric": "count",
                "hints": {"table_hints": ["orders", "customers"]},
            },
            langchain_tables=["orders", "customers"],
            qdrant_tables=["orders", "customers"],
            live_tables=["orders"],
        )
        assert result["grounded_tables"] == ["orders"]
        assert result.get("grounding_failure") is None
        assert "customers" not in result["grounded_tables"]

    async def test_no_duplicate_tables(self):
        # Candidate tagging and Qdrant find "orders" — must not duplicate
        result = await _run_grounding(
            {"key_entities": ["orders"], "metric": "revenue"},
            qdrant_tables=["orders"],
        )
        assert result["grounded_tables"].count("orders") == 1

    async def test_literal_query_token_is_hard_precommit(self):
        result = await _run_grounding({
            "query": "count rows in orders",
            "key_entities": ["orders"],
            "metric": "count",
        })
        assert result["grounded_tables"] == ["orders"]
        assert result["schema_commitments"][0]["commit_reason"] == "hard_precommit"

    async def test_table_hint_is_hard_precommit(self):
        result = await _run_grounding({
            "key_entities": [],
            "metric": "revenue",
            "hints": {"table_hints": ["orders"]},
        })
        assert result["grounded_tables"] == ["orders"]
        assert result["schema_commitments"][0]["hard"] is True

    async def test_feedback_sql_table_stays_soft_beside_table_hint(self):
        result = await _run_grounding({
            "key_entities": [],
            "metric": "revenue",
            "hints": {"table_hints": ["orders"]},
            "feedback_decision": "match",
            "feedback_examples": [{
                "sql": "SELECT * FROM orders JOIN customers ON orders.customer_id = customers.id",
                "score": 0.95,
            }],
        })
        customer = next(
            candidate
            for candidate in result["grounding_candidates"]
            if candidate["table"] == "customers"
        )
        assert customer["origins"] == ["feedback_sql"]
        assert result["grounded_tables"] == ["orders"]

    async def test_unproved_join_drops_disconnected_extras(self):
        result = await _run_two_table_grounding(with_live_fk=False)
        assert result["commitment_status"] == "success"
        assert result["grounded_tables"] == ["order_items"]
        assert result["join_proofs"]["status"] == "not_needed"
        assert result["schema_catalog"] not in ({}, None)
        assert result.get("grounding_failure") is None

    async def test_live_fk_proves_two_table_commitment(self):
        result = await _run_two_table_grounding(with_live_fk=True)
        assert result["commitment_status"] == "success"
        assert set(result["grounded_tables"]) == {"order_items", "customers"}
        assert result["join_proofs"]["status"] == "success"
        assert result["join_proofs"]["proofs"][0]["join_sql"] == (
            "order_items.customer_id = customers.id"
        )

    async def test_mandatory_join_grows_commitments_before_planner(self):
        result = await _run_mandatory_grounding(requires_join=True)

        assert result["commitment_status"] == "success"
        assert set(result["grounded_tables"]) == {"proposals", "groups"}
        groups = next(
            commitment
            for commitment in result["schema_commitments"]
            if commitment["table"] == "groups"
        )
        assert groups["commit_reason"] == "mandatory_join"
        assert result["mandatory_filters"][0]["join_table"] == "groups"
        assert any(
            slot["source"] == "mandatory_filter"
            for slot in result["requirement_slots"]
        )

    async def test_same_table_mandatory_filter_does_not_add_table(self):
        result = await _run_mandatory_grounding(requires_join=False)

        assert result["commitment_status"] == "success"
        assert result["grounded_tables"] == ["proposals"]
        assert [item["table"] for item in result["schema_commitments"]] == [
            "proposals"
        ]
        assert result["mandatory_filters"][0]["requires_join"] is False

    async def test_equal_minimal_covers_commit_without_schema_interrupt(self):
        result = await _run_dual_grounding()
        assert result["commitment_status"] == "success"
        assert result["grounded_tables"]
        assert result["grounding_conflict"] is None
        assert result["commitment_choice"] is None
        assert result["grounding_dual_candidates"] is None
        assert set(result["grounded_tables"]).issubset({"fact_a", "fact_b"})


class TestGlossaryGrounding:
    """Phase 5B — onboard_company glossary hints injected before hard-hint resolution."""

    async def test_schema_linked_hit_hard_resolves_table_and_columns(self):
        result = await _run_grounding(
            {"key_entities": []},
            glossary_hits=[{
                "term": "MRR",
                "definition": "Monthly recurring revenue",
                "schema_linked": True,
                "related_table": "orders",
                "related_columns": ["total_amount"],
            }],
        )
        assert "orders" in result["grounded_tables"]
        assert result["glossary_hits"][0]["term"] == "MRR"

    async def test_unlinked_hit_mentioned_table_hint_resolves_via_fuzzy_match(self):
        # Unlinked mentioned names remain soft candidates; coverage still decides.
        result = await _run_grounding(
            {"key_entities": [], "metric": "revenue"},
            glossary_hits=[{
                "term": "client",
                "definition": "A paying customer account",
                "schema_linked": False,
                "mentioned_table_hint": "customer",
                "mentioned_column_hints": [],
            }],
        )
        assert "customers" in result["grounded_tables"]

    async def test_glossary_hits_passed_through_on_no_hits(self):
        result = await _run_grounding({"key_entities": ["orders"]})
        assert result["glossary_hits"] == []

    async def test_glossary_lookup_failure_does_not_crash(self):
        from nlsql.supervisor.grounding_node import grounding_node

        mock_db = MagicMock()
        mock_db.get_usable_table_names.return_value = ["orders"]
        state = {
            "connection_id": "1",
            "company_code": "co",
            "hints": {"table_hints": ["orders"]},
            "structured_intent": {
                "metric": "revenue", "key_entities": [],
                "dimensions": [], "filters": [], "time_range": "",
            },
        }
        no_hint_adapter = MagicMock(
            get_tables=AsyncMock(return_value=[]),
            get_columns_by_exact_name=AsyncMock(return_value=[]),
            get_columns_by_query=AsyncMock(return_value=[]),
            get_columns=AsyncMock(return_value=[{
                "table": "orders",
                "column": "revenue",
                "role": "metric",
                "aggregation": "SUM",
            }]),
        )
        with patch("nlsql.supervisor.grounding_node.get_langchain_db", return_value=mock_db), \
             patch("nlsql.supervisor.grounding_node.KBAdapter", return_value=no_hint_adapter), \
             patch("nlsql.supervisor.grounding_node.match_glossary_terms", new=AsyncMock(side_effect=RuntimeError("qdrant down"))), \
             patch("nlsql.supervisor.grounding_node.load_governed_graph", new=AsyncMock(return_value=None)), \
             patch("nlsql.supervisor.grounding_node.introspect_slice", side_effect=lambda db, tables: _live_slice(tables, ["id", "revenue"])), \
             patch("nlsql.supervisor.grounding_node.adispatch_custom_event", new=AsyncMock()):
            result = await grounding_node(state)

        assert "orders" in result["grounded_tables"]


class TestValueGrounding:
    """CHESS-style entity/value grounding — filter literal correction via kb_values."""

    async def _run_with_filter(self, filter_hints, batch_return, flag=True, columns=None):
        from nlsql.supervisor.grounding_node import grounding_node

        mock_db = MagicMock()
        mock_db.get_usable_table_names.return_value = ["orders", "customers"]

        mock_adapter = MagicMock()
        mock_adapter.embedding_unavailable = False
        mock_adapter.get_tables = AsyncMock(return_value=[])
        mock_adapter.get_columns_by_exact_name = AsyncMock(return_value=[])
        mock_adapter.get_columns_by_query = AsyncMock(return_value=[])
        mock_adapter.get_metrics = AsyncMock(return_value=[])
        mock_adapter.get_mandatory_filters = AsyncMock(return_value=[])
        column_names = list(columns or ["city", "id"])
        if "revenue" not in column_names:
            column_names.append("revenue")
        mock_adapter.get_columns = AsyncMock(
            return_value=[
                {
                    "table": "orders",
                    "column": column,
                    "role": "metric" if column == "revenue" else "regular",
                    "aggregation": "SUM" if column == "revenue" else "NONE",
                }
                for column in column_names
            ]
        )
        mock_adapter.get_similar_values_batch = AsyncMock(return_value=batch_return)

        state = {
            "connection_id": "1",
            "company_code": "co",
            # Value grounding reads filters from structured_intent (phase1's own extracted
            # intent), not hints.filter_hints (feedback_node's — a prior query's WHERE-clause
            # shape). Table hints stay in "hints" since table/column resolution still merges both.
            "hints": {"table_hints": ["orders"]},
            "structured_intent": {
                "metric": "revenue", "key_entities": [],
                "dimensions": [], "filters": filter_hints, "time_range": "",
            },
        }
        with patch("nlsql.supervisor.grounding_node.get_langchain_db", return_value=mock_db), \
             patch("nlsql.supervisor.grounding_node.KBAdapter", return_value=mock_adapter), \
             patch("nlsql.supervisor.grounding_node.match_glossary_terms", new=AsyncMock(return_value=[])), \
             patch("nlsql.supervisor.grounding_node.load_governed_graph", new=AsyncMock(return_value=None)), \
             patch("nlsql.supervisor.grounding_node.introspect_slice", side_effect=lambda db, tables: _live_slice(tables, column_names)), \
             patch("nlsql.supervisor.grounding_node.adispatch_custom_event", new=AsyncMock()), \
             patch("nlsql.supervisor.grounding_node.ENABLE_VALUE_GROUNDING", flag):
            result = await grounding_node(state)
        return result, mock_adapter

    async def test_value_mismatch_corrected(self):
        # Question says "Bengaluru", DB actually stores "Bangalore". Second candidate
        # is far enough below top score that it isn't ambiguous.
        result, _ = await self._run_with_filter(
            ["city = Bengaluru"],
            batch_return=[[
                {"table": "orders", "column": "city", "value": "Bangalore", "score": 0.82},
                {"table": "orders", "column": "city", "value": "Mumbai", "score": 0.20},
            ]],
        )
        assert result["resolved_values"] == [{
            "table": "orders", "column": "city",
            "question_value": "Bengaluru", "db_value": "Bangalore", "score": 0.82,
        }]
        assert result["ambiguous_values"] == []

    async def test_exact_value_match_no_correction(self):
        # kb_values confirms the question's literal is already correct — no correction needed.
        result, _ = await self._run_with_filter(
            ["city = Bangalore"],
            batch_return=[[{"table": "orders", "column": "city", "value": "Bangalore", "score": 1.0}]],
        )
        assert result["resolved_values"] == []

    async def test_low_confidence_match_ignored(self):
        # Closest stored value scores below the floor — treated as noise, not a real correction.
        result, _ = await self._run_with_filter(
            ["city = Bengaluru"],
            batch_return=[[{"table": "orders", "column": "city", "value": "Mumbai", "score": 0.1}]],
        )
        assert result["resolved_values"] == []

    async def test_no_filter_hints_no_lookup(self):
        result, mock_adapter = await self._run_with_filter([], batch_return=[])
        assert result["resolved_values"] == []
        assert result["glossary_hits"] == []
        mock_adapter.get_similar_values_batch.assert_not_awaited()

    async def test_flag_off_skips_lookup_entirely(self):
        # ENABLE_VALUE_GROUNDING defaults False — value grounding must not run at all,
        # even with a filter hint that would otherwise trigger a correction.
        result, mock_adapter = await self._run_with_filter(
            ["city = Bengaluru"],
            batch_return=[[{"table": "orders", "column": "city", "value": "Bangalore", "score": 0.82}]],
            flag=False,
        )
        assert result["resolved_values"] == []
        mock_adapter.get_similar_values_batch.assert_not_awaited()

    async def test_ambiguous_candidates_not_auto_corrected(self):
        # Top-2 candidates are close in score and distinct — must not silently pick one.
        result, _ = await self._run_with_filter(
            ["city = Apple"],
            batch_return=[[
                {"table": "orders", "column": "city", "value": "Apple Inc", "score": 0.80},
                {"table": "orders", "column": "city", "value": "Apple Juice", "score": 0.78},
            ]],
        )
        assert result["resolved_values"] == []
        assert result["ambiguous_values"] == [{
            "table": "orders", "column": "city", "question_value": "Apple",
            "candidates": [
                {"value": "Apple Inc", "score": 0.8},
                {"value": "Apple Juice", "score": 0.78},
            ],
        }]

    async def test_edit_distance_floor_rejects_lexically_unrelated_swap(self):
        # High embedding score but near-zero lexical overlap — reject as unrelated noise
        # even though it cleared the score floor (e.g. antonym-style embedding proximity).
        result, _ = await self._run_with_filter(
            ["city = zzzzz"],
            batch_return=[[{"table": "orders", "column": "city", "value": "qqqqq", "score": 0.90}]],
        )
        assert result["resolved_values"] == []

    async def test_in_list_filter_resolves_each_value(self):
        # IN (...) filters resolve every literal independently.
        result, mock_adapter = await self._run_with_filter(
            ["city IN ('Bengaluru', 'Bombay')"],
            batch_return=[
                [{"table": "orders", "column": "city", "value": "Bangalore", "score": 0.82}],
                [{"table": "orders", "column": "city", "value": "Mumbai", "score": 0.80}],
            ],
        )
        assert {(c["question_value"], c["db_value"]) for c in result["resolved_values"]} == {
            ("Bengaluru", "Bangalore"), ("Bombay", "Mumbai"),
        }
        # One batched call for both IN-list values, not one call per value.
        mock_adapter.get_similar_values_batch.assert_awaited_once()
        called_items = mock_adapter.get_similar_values_batch.call_args.args[0]
        assert [i["value_hint"] for i in called_items] == ["Bengaluru", "Bombay"]

    async def test_guessed_column_name_resolves_via_substring_fallback(self):
        # Phase 1 intent extraction runs before schema grounding — it guesses column
        # names (e.g. "proposal_status") rather than knowing the real one ("status").
        # An exact-match-only lookup would drop this filter entirely.
        result, mock_adapter = await self._run_with_filter(
            ["proposal_status = on"],
            batch_return=[[{"table": "orders", "column": "status", "value": "open", "score": 0.85}]],
            columns=["status", "id"],
        )
        called_items = mock_adapter.get_similar_values_batch.call_args.args[0]
        assert called_items == [{"table": "orders", "column": "status", "value_hint": "on"}]
        assert result["resolved_values"] == [{
            "table": "orders", "column": "status",
            "question_value": "on", "db_value": "open", "score": 0.85,
        }]

    async def test_guessed_column_name_resolves_via_token_overlap_fallback(self):
        # Phase 1 guessed "payment_method"; real column is "payment_type" — no
        # substring containment either way, but they share the token "payment".
        result, mock_adapter = await self._run_with_filter(
            ["payment_method = cc"],
            batch_return=[[{"table": "orders", "column": "payment_type", "value": "credit_card", "score": 0.83}]],
            columns=["payment_type", "id"],
        )
        called_items = mock_adapter.get_similar_values_batch.call_args.args[0]
        assert called_items == [{"table": "orders", "column": "payment_type", "value_hint": "cc"}]
        assert result["resolved_values"] == [{
            "table": "orders", "column": "payment_type",
            "question_value": "cc", "db_value": "credit_card", "score": 0.83,
        }]

    async def test_prefers_sampled_candidate_over_first_name_match(self):
        # Phase 1 guessed "payment_installments" — a real, exact-match column, but
        # numeric/never-sampled. "payment_type" is a weaker (token-overlap) name
        # match yet the one that actually has kb_values data. Must not settle for
        # the first/exact candidate if it has nothing sampled — try the next one.
        mock_adapter_return = {
            ("orders", "payment_installments"): [],
            ("orders", "payment_type"): [{"table": "orders", "column": "payment_type", "value": "credit_card", "score": 0.83}],
        }

        async def fake_batch(items, **kwargs):
            return [mock_adapter_return.get((it["table"], it["column"]), []) for it in items]

        from nlsql.supervisor.grounding_node import grounding_node
        state = {
            "connection_id": "1",
            "company_code": "co",
            "hints": {"table_hints": ["orders"]},
            "structured_intent": {
                "metric": "revenue", "key_entities": [],
                "dimensions": [], "filters": ["payment_installments = cc"], "time_range": "",
            },
        }
        mock_db = MagicMock()
        mock_db.get_usable_table_names.return_value = ["orders", "customers"]
        mock_adapter2 = MagicMock()
        mock_adapter2.embedding_unavailable = False
        mock_adapter2.get_tables = AsyncMock(return_value=[])
        mock_adapter2.get_columns_by_exact_name = AsyncMock(return_value=[])
        mock_adapter2.get_columns_by_query = AsyncMock(return_value=[])
        mock_adapter2.get_metrics = AsyncMock(return_value=[])
        mock_adapter2.get_mandatory_filters = AsyncMock(return_value=[])
        mock_adapter2.get_columns = AsyncMock(
            return_value=[
                {
                    "table": "orders",
                    "column": column,
                    "role": "metric" if column == "revenue" else "regular",
                    "aggregation": "SUM" if column == "revenue" else "NONE",
                }
                for column in ["payment_installments", "payment_type", "id", "revenue"]
            ]
        )
        mock_adapter2.get_similar_values_batch = AsyncMock(side_effect=fake_batch)
        with patch("nlsql.supervisor.grounding_node.get_langchain_db", return_value=mock_db), \
             patch("nlsql.supervisor.grounding_node.KBAdapter", return_value=mock_adapter2), \
             patch("nlsql.supervisor.grounding_node.match_glossary_terms", new=AsyncMock(return_value=[])), \
             patch("nlsql.supervisor.grounding_node.load_governed_graph", new=AsyncMock(return_value=None)), \
             patch("nlsql.supervisor.grounding_node.introspect_slice", side_effect=lambda db, tables: _live_slice(tables, ["payment_installments", "payment_type", "id", "revenue"])), \
             patch("nlsql.supervisor.grounding_node.adispatch_custom_event", new=AsyncMock()), \
             patch("nlsql.supervisor.grounding_node.ENABLE_VALUE_GROUNDING", True):
            result = await grounding_node(state)

        assert result["resolved_values"] == [{
            "table": "orders", "column": "payment_type",
            "question_value": "cc", "db_value": "credit_card", "score": 0.83,
        }]

    async def test_unresolvable_guessed_column_name_produces_no_lookup(self):
        # Guessed name shares no real substring with any grounded column — correctly
        # dropped rather than matched to something unrelated.
        result, mock_adapter = await self._run_with_filter(
            ["totally_unrelated_field = X"],
            batch_return=[],
            columns=["status", "id"],
        )
        assert result["resolved_values"] == []
        assert "orders" in result["grounded_tables"]
        assert result["commitment_status"] == "success"
        mock_adapter.get_similar_values_batch.assert_not_awaited()

    async def test_short_column_name_does_not_fuzzy_match_trivially(self):
        # "id" is a real column but too short to be a safe substring-fallback anchor —
        # a guessed name containing "id" (e.g. "proposal_id_status") must not match it.
        result, mock_adapter = await self._run_with_filter(
            ["proposal_id_status = on"],
            batch_return=[],
            columns=["id", "name"],
        )
        assert result["resolved_values"] == []
        assert "orders" in result["grounded_tables"]
        assert result["commitment_status"] == "success"
        mock_adapter.get_similar_values_batch.assert_not_awaited()


class TestCatalogRefresh:
    """Catalog refresh is live-column context only, never a coverage gate."""

    def _catalog(self):
        from nlsql.commitment.types import (
            CatalogColumn,
            CatalogIdentity,
            CatalogTable,
            QuerySchemaCatalog,
        )

        return QuerySchemaCatalog(
            identity=CatalogIdentity(
                company_code="co",
                connection_id=1,
            ),
            committed_tables=["oim_jobs"],
            tables={
                "oim_jobs": CatalogTable(
                    name="oim_jobs",
                    columns={
                        "job_id": CatalogColumn(
                            table="oim_jobs",
                            name="job_id",
                            type_family="integer",
                            is_primary_key=True,
                        ),
                        "job_status": CatalogColumn(
                            table="oim_jobs",
                            name="job_status",
                            type_family="string",
                            data_type="enum('pending','shipped','invoiced')",
                        ),
                    },
                    primary_key=["job_id"],
                ),
            },
        )

    async def test_refreshes_live_columns_without_retagging_coverage(self):
        from nlsql.commitment.types import (
            ColumnHit,
            SchemaCandidate,
            SchemaCommitment,
        )
        from nlsql.supervisor.grounding_node import (
            _refresh_committed_candidate_columns,
        )
        candidate = SchemaCandidate(
            table="oim_jobs",
            business_purpose="Table oim_jobs [dimensional]",
            column_hits=[
                ColumnHit(column="job_id", is_primary=True),
                ColumnHit(column="job_status"),
            ],
            slots_coverable=[
                "entity:jobs",
                "metric:count",
                "filter:job_status",
                "entity:invoicing",
            ],
            cover_evidence={
                "entity:jobs": ["table_name"],
                "metric:count": ["count_star"],
                "filter:job_status": ["lhs_column"],
                "entity:invoicing": ["lite_llm"],
            },
            status="committed",
        )
        commitment = SchemaCommitment(
            table="oim_jobs",
            covers_slots=[
                "entity:jobs",
                "metric:count",
                "filter:job_status",
                "entity:invoicing",
            ],
            evidence=["table_name", "count_star", "lhs_column", "lite_llm"],
            commit_reason="coverage",
        )

        _refresh_committed_candidate_columns(
            self._catalog(),
            [candidate],
            [commitment],
        )
        assert [hit.column for hit in candidate.column_hits] == [
            "job_id",
            "job_status",
        ]
        assert "entity:invoicing" in candidate.slots_coverable
        assert "lite_llm" in candidate.cover_evidence["entity:invoicing"]

    def _jobs_candidate(self, **overrides):
        from nlsql.commitment.types import ColumnHit, SchemaCandidate

        payload = dict(
            table="oim_jobs",
            business_purpose="Table oim_jobs [dimensional]",
            column_hits=[
                ColumnHit(column="job_id", is_primary=True),
                ColumnHit(column="job_status"),
            ],
            slots_coverable=[
                "entity:jobs",
                "metric:count",
                "filter:job_status",
                "entity:invoicing",
            ],
            cover_evidence={
                "entity:jobs": ["table_name"],
                "metric:count": ["count_star"],
                "filter:job_status": ["lhs_column"],
                "entity:invoicing": ["lite_llm"],
            },
            status="committed",
        )
        payload.update(overrides)
        return SchemaCandidate(**payload)

    def _jobs_commitment(self, table="oim_jobs"):
        from nlsql.commitment.types import SchemaCommitment

        return SchemaCommitment(
            table=table,
            covers_slots=[
                "entity:jobs",
                "metric:count",
                "filter:job_status",
                "entity:invoicing",
            ],
            evidence=["table_name", "count_star", "lhs_column", "lite_llm"],
            commit_reason="coverage",
        )

    async def test_refresh_uses_equivalent_qualified_table_names(self):
        from nlsql.supervisor.grounding_node import (
            _refresh_committed_candidate_columns,
        )

        candidate = self._jobs_candidate(table="public.oim_jobs")
        _refresh_committed_candidate_columns(
            self._catalog(),
            [candidate],
            [self._jobs_commitment("mavenerp.oim_jobs")],
        )
        assert [hit.column for hit in candidate.column_hits] == [
            "job_id",
            "job_status",
        ]


class _GovernedGraph:
    def __init__(self, records):
        self.graph = self
        self._records = records

    def edges(self, keys=True, data=True):
        return self._records


async def test_bootstrap_join_index_uses_available_hub_tables():
    from nlsql.commitment.candidates import build_candidates
    from nlsql.commitment.join_catalog import plan_join_bridge_tables
    from nlsql.supervisor.grounding_node import _BootstrapJoinIndex

    candidates = build_candidates([
        {"table": "order_items", "rrf_score": 0.9, "column_hits": [{"column": "order_id"}]},
        {"table": "order_reviews", "rrf_score": 0.8, "column_hits": [{"column": "order_id"}]},
    ])
    index = _BootstrapJoinIndex(
        candidates,
        live_fks=[
            {"left_table": "order_items", "right_table": "orders"},
            {"left_table": "order_reviews", "right_table": "orders"},
        ],
        available_tables=["order_items", "order_reviews", "orders"],
    )
    assert "orders" in index.neighbors("order_items")
    expanded = plan_join_bridge_tables(
        ["order_items", "order_reviews"],
        index,
        allowed_tables=["order_items", "order_reviews", "orders"],
    )
    assert "orders" in expanded


async def test_bootstrap_join_index_ranks_name_only_governed_edges():
    from nlsql.commitment.candidates import build_candidates
    from nlsql.supervisor.grounding_node import _BootstrapJoinIndex

    candidates = build_candidates([
        {"table": "customer_reviews", "rrf_score": 0.9, "column_hits": [{"column": "review_text", "datatype": "TEXT"}]},
        {"table": "order_reviews", "rrf_score": 0.8, "column_hits": [{"column": "review_id"}]},
    ])
    governed = _GovernedGraph([(
        "customer_reviews",
        "order_reviews",
        "",
        {"left_table": "customer_reviews", "right_table": "order_reviews"},
    )])
    index = _BootstrapJoinIndex(
        candidates,
        governed,
        available_tables=["customer_reviews", "order_reviews"],
    )
    assert index.connected(["customer_reviews", "order_reviews"]) is True


async def test_exclusive_join_resume_drops_disconnected_leftovers():
    from nlsql.commitment.candidates import build_candidates
    from nlsql.commitment.types import SchemaCommitment
    from nlsql.supervisor.grounding_node import (
        _BootstrapJoinIndex,
        _expand_committed_join_bridges,
    )

    candidates = build_candidates([
        {"table": "sellers", "rrf_score": 1.0},
        {"table": "order_items", "rrf_score": 0.9, "column_hits": [{"column": "order_id"}]},
        {"table": "order_reviews", "rrf_score": 0.8, "column_hits": [{"column": "order_id"}]},
        {"table": "customer_reviews", "rrf_score": 0.7},
    ])
    index = _BootstrapJoinIndex(
        candidates,
        live_fks=[
            {"left_table": "order_items", "right_table": "orders"},
            {"left_table": "order_reviews", "right_table": "orders"},
        ],
        available_tables=["sellers", "order_items", "order_reviews", "orders", "customer_reviews"],
    )
    commitments = [
        SchemaCommitment(table="sellers", commit_reason="coverage"),
        SchemaCommitment(table="customer_reviews", commit_reason="coverage"),
    ]
    expanded = _expand_committed_join_bridges(
        committed_tables=["sellers", "customer_reviews"],
        commitments=commitments,
        promotion_trace=[],
        candidates=candidates,
        join_index=index,
        available=["sellers", "order_items", "order_reviews", "orders", "customer_reviews"],
        table_hints=[],
        grounding_resolution={
            "required_tables": ["order_items", "order_reviews"],
            "exclusive": True,
        },
    )
    names = {item.table for item in commitments}
    assert "sellers" not in names
    assert "customer_reviews" not in names
    assert "order_items" in expanded
    assert "order_reviews" in expanded
    assert "orders" in expanded


async def test_tag_and_solve_does_not_fetch_fk_neighbor_columns():
    from nlsql.commitment.candidates import build_candidates
    from nlsql.commitment.types import RequirementSlot
    from nlsql.supervisor.grounding_node import _BootstrapJoinIndex, _tag_and_solve

    candidates = build_candidates(
        [
            {"table": "proposal_stats", "rrf_score": 0.9, "origins": ["retrieval"]},
        ],
        extra_tables=[
            {"table": f"noise_{i}", "origins": ["fk_neighbor"]}
            for i in range(40)
        ],
    )
    adapter = MagicMock()
    fetched_tables: list[list[str]] = []

    async def get_columns(**kwargs):
        tables = list(kwargs.get("tables") or [])
        fetched_tables.append(tables)
        return [
            {
                "table": "proposal_stats",
                "column": "project_gross_profit",
                "role": "metric",
                "aggregation": "SUM",
            }
        ]

    adapter.get_columns = AsyncMock(side_effect=get_columns)
    slots = [
        RequirementSlot(
            slot_type="metric",
            value="gross profit",
            normalized="gross profit",
            hardness="hard",
        ),
    ]
    index = _BootstrapJoinIndex(candidates, available_tables=[c.table for c in candidates])
    await _tag_and_solve(
        slots=slots,
        candidates=candidates,
        hard_precommits=[],
        join_index=index,
        adapter=adapter,
        company_code="co",
        connection_id=1,
    )
    assert fetched_tables == [["proposal_stats"]]


async def test_join_bridge_skips_unrelated_schema_hub():
    from nlsql.commitment.candidates import build_candidates
    from nlsql.commitment.types import SchemaCommitment
    from nlsql.supervisor.grounding_node import (
        _BootstrapJoinIndex,
        _expand_committed_join_bridges,
    )

    candidates = build_candidates([
        {"table": "proposals", "rrf_score": 1.0, "origins": ["retrieval"]},
        {"table": "proposal_stats", "rrf_score": 0.9, "origins": ["retrieval"]},
    ])
    available = [
        "proposals", "proposal_stats", "groups", "customers",
        "embroidary_price_matrix", "addresses", "meetings",
    ]
    index = _BootstrapJoinIndex(
        candidates,
        live_fks=[
            {"left_table": "proposals", "right_table": "groups"},
            {"left_table": "proposal_stats", "right_table": "customers"},
            {"left_table": "groups", "right_table": "embroidary_price_matrix"},
            {"left_table": "customers", "right_table": "embroidary_price_matrix"},
        ],
        available_tables=available,
    )
    commitments = [
        SchemaCommitment(table="proposals", commit_reason="coverage"),
        SchemaCommitment(table="proposal_stats", commit_reason="coverage"),
    ]
    expanded = _expand_committed_join_bridges(
        committed_tables=["proposals", "proposal_stats"],
        commitments=commitments,
        promotion_trace=[],
        candidates=candidates,
        join_index=index,
        available=available,
        table_hints=[],
        grounding_resolution={},
    )
    assert "embroidary_price_matrix" not in expanded
    assert "embroidary_price_matrix" not in {item.table for item in commitments}
    assert "groups" in expanded
    assert "proposals" in expanded
    assert "proposal_stats" not in expanded
    assert "customers" not in expanded


async def test_tag_and_solve_prefetches_top_table_columns():
    from nlsql.commitment.candidates import build_candidates
    from nlsql.commitment.slots import build_requirement_slots
    from nlsql.supervisor.grounding_node import _BootstrapJoinIndex, _tag_and_solve

    slots = build_requirement_slots({
        "metric": "count",
        "key_entities": ["jobs"],
        "time_range": "this month",
    }).slots
    candidates = build_candidates([
        {
            "table": "oim_jobs",
            "rrf_score": 0.9,
            "business_purpose": "Stores field service jobs",
            "column_hits": [],
        },
        {
            "table": "job_notes",
            "rrf_score": 0.4,
            "business_purpose": "Notes on jobs",
            "column_hits": [],
        },
    ])
    adapter = MagicMock()

    async def get_columns(**kwargs):
        rows = []
        for table in kwargs.get("tables") or []:
            if table.lower() == "oim_jobs":
                rows.extend([
                    {"table": "oim_jobs", "column": "job_id", "role": "identifier"},
                    {
                        "table": "oim_jobs",
                        "column": "job_date",
                        "role": "temporal",
                        "datatype": "date",
                    },
                ])
        return rows

    adapter.get_columns = AsyncMock(side_effect=get_columns)
    result, _rows = await _tag_and_solve(
        slots=slots,
        candidates=candidates,
        hard_precommits=[],
        join_index=_BootstrapJoinIndex(candidates),
        adapter=adapter,
        company_code="co",
        connection_id="1",
    )
    first_tables = [t.lower() for t in adapter.get_columns.await_args_list[0].kwargs["tables"]]
    assert "oim_jobs" in first_tables
    assert "job_notes" in first_tables
    jobs = next(c for c in candidates if c.table == "oim_jobs")
    assert any(hit.column == "job_date" for hit in jobs.column_hits)
    assert result.commitment_status == "success"


async def test_products_and_sales_fact_without_fks_keeps_subject():
    from nlsql.supervisor.grounding_node import grounding_node

    mock_db = MagicMock()
    mock_db.get_usable_table_names.return_value = ["products", "oim_job_items"]
    table_rows = [
        {"table": "products", "business_purpose": "Product catalog", "score": 0.9},
        {"table": "oim_job_items", "business_purpose": "Sold line items", "score": 0.8},
    ]
    columns = {
        "products": [
            {"table": "products", "column": "sku", "role": "identifier", "datatype": "VARCHAR(64)"},
            {"table": "products", "column": "product_id", "role": "identifier"},
        ],
        "oim_job_items": [
            {"table": "oim_job_items", "column": "item_code", "role": "identifier", "datatype": "VARCHAR(64)"},
            {
                "table": "oim_job_items",
                "column": "quantity",
                "role": "metric",
                "aggregation": "SUM",
            },
        ],
    }

    async def get_columns(**kwargs):
        return [
            row
            for table in kwargs["tables"]
            for row in columns.get(table, [])
        ]

    live = _live_slice(["products", "oim_job_items"], ["sku", "product_id", "item_code", "quantity"])
    live["columns"] = {
        table: [
            {"name": row["column"], "type": "VARCHAR(64)", "nullable": True}
            for row in rows
        ]
        for table, rows in columns.items()
    }
    adapter = MagicMock(
        get_tables=AsyncMock(return_value=table_rows),
        get_columns_by_exact_name=AsyncMock(return_value=[]),
        get_columns_by_query=AsyncMock(return_value=[]),
        get_columns=AsyncMock(side_effect=get_columns),
        get_mandatory_filters=AsyncMock(return_value=[]),
        get_metrics=AsyncMock(return_value=[]),
    )
    adapter.embedding_unavailable = False
    state = {
        "query": "What are the top 5 most sold products?",
        "connection_id": "1",
        "company_code": "co",
        "structured_intent": {
            "metric": "units sold",
            "key_entities": ["products"],
            "dimensions": [],
            "filters": [],
            "time_range": "",
        },
    }
    with patch("nlsql.supervisor.grounding_node.get_langchain_db", return_value=mock_db), \
         patch("nlsql.supervisor.grounding_node.KBAdapter", return_value=adapter), \
         patch("nlsql.supervisor.grounding_node.match_glossary_terms", new=AsyncMock(return_value=[])), \
         patch("nlsql.supervisor.grounding_node.load_governed_graph", new=AsyncMock(return_value=None)), \
         patch("nlsql.supervisor.grounding_node.introspect_slice", return_value=live), \
         patch("nlsql.supervisor.grounding_node.adispatch_custom_event", new=AsyncMock()):
        result = await grounding_node(state)

    assert result["grounded_tables"] == ["products"]
    assert result["grounded_tables"] != []
    assert result["commitment_status"] == "success"
    assert result.get("grounding_failure") is None


async def test_introspection_timeout_keeps_coverage_when_kb_columns_exist():
    import asyncio
    from nlsql.commitment.catalog_fallback import CatalogFallback
    from nlsql.supervisor.grounding_node import grounding_node

    mock_db = MagicMock()
    mock_db.get_usable_table_names.return_value = ["products", "oim_job_items"]
    table_rows = [
        {"table": "products", "business_purpose": "Product catalog", "score": 0.9},
        {"table": "oim_job_items", "business_purpose": "Sold line items", "score": 0.8},
    ]

    async def get_columns(**kwargs):
        rows = []
        for table in kwargs.get("tables") or []:
            if table == "products":
                rows.append({"table": "products", "column": "sku", "datatype": "VARCHAR(64)"})
            if table == "oim_job_items":
                rows.append({
                    "table": "oim_job_items",
                    "column": "quantity",
                    "role": "metric",
                    "aggregation": "SUM",
                })
        return rows

    adapter = MagicMock(
        get_tables=AsyncMock(return_value=table_rows),
        get_columns_by_exact_name=AsyncMock(return_value=[]),
        get_columns_by_query=AsyncMock(return_value=[]),
        get_columns=AsyncMock(side_effect=get_columns),
        get_mandatory_filters=AsyncMock(return_value=[]),
        get_metrics=AsyncMock(return_value=[]),
    )
    adapter.embedding_unavailable = False
    state = {
        "query": "top 5 most sold products",
        "connection_id": "1",
        "company_code": "co",
        "structured_intent": {
            "metric": "units sold",
            "key_entities": ["products"],
            "dimensions": [],
            "filters": [],
            "time_range": "",
        },
    }

    def raise_timeout(*_args, **_kwargs):
        raise asyncio.TimeoutError()

    with patch("nlsql.supervisor.grounding_node.get_langchain_db", return_value=mock_db), \
         patch("nlsql.supervisor.grounding_node.KBAdapter", return_value=adapter), \
         patch("nlsql.supervisor.grounding_node.match_glossary_terms", new=AsyncMock(return_value=[])), \
         patch("nlsql.supervisor.grounding_node.load_governed_graph", new=AsyncMock(return_value=None)), \
         patch("nlsql.supervisor.grounding_node.introspect_slice", side_effect=raise_timeout), \
         patch(
             "nlsql.supervisor.grounding_node.load_published_catalog_fallback",
             new=AsyncMock(return_value=CatalogFallback(reason="no_completed_published_snapshot")),
         ), \
         patch("nlsql.supervisor.grounding_node.adispatch_custom_event", new=AsyncMock()):
        result = await grounding_node(state)

    assert result["grounded_tables"]
    assert "products" in result["grounded_tables"]
    assert result["schema_catalog"] in (None, {})
    assert result["commitment_status"] in {"success", "unproved_join"}
    assert result.get("grounding_failure") is None
