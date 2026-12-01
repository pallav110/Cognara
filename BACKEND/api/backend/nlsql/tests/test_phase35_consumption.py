"""Phase 3/5 consumption: entity_type + is_cruft surfacing and grounding exclusion.

Covered:
  - KBAdapter.get_tables maps structureddata.entitytype / iscruft into results
  - legacy underscore keys ("entity_type" / "is_cruft") still map
  - fetch_grounding_signals drops framework/internal (cruft) tables
  - _format_table_profiles renders entity type and flags cruft
"""
import pytest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

@pytest.mark.asyncio
async def test_get_tables_surfaces_entity_type_and_iscruft():
    """KBTableResult must carry agent1's entity type and cruft flag."""
    from nlsql.agent_core.kb_adapter import KBAdapter

    points = [
        SimpleNamespace(
            score=0.9,
            payload={
                "company_code": "CO",
                "type": "table",
                "status": "accepted",
                "confidence": 0.95,
                "structureddata": {
                    "tablename": "orders",
                    "tabletype": "fact",
                    "business_purpose": "Sales orders",
                    "primarykey": ["order_id"],
                    "pk_source": "ddl",
                    "foreignkeys": [],
                    "hasstatuscolumn": True,
                    "hastimecolumns": False,
                    "entitytype": "Transaction",
                    "iscruft": False,
                },
            },
        ),
        SimpleNamespace(
            score=0.7,
            payload={
                "company_code": "CO",
                "type": "table",
                "status": "accepted",
                "confidence": 0.9,
                "structureddata": {
                    "tablename": "django_migrations",
                    "tabletype": "unknown",
                    "business_purpose": "Django framework table",
                    "entitytype": "GenericTable",
                    "iscruft": True,
                },
            },
        ),
    ]

    class _FakeClient:
        def query_points(self, **kwargs):
            return SimpleNamespace(points=points)

    def _noop_sparse(_query):
        return [1], [1.0]

    def _boom(*args, **kwargs):
        raise RuntimeError("force dense-only fallback")

    with patch("nlsql.agent_core.kb_adapter.get_qdrant_client", return_value=_FakeClient()), \
         patch("nlsql.agent_core.kb_adapter.KBAdapter._embed", return_value=[[0.1] * 4]), \
         patch("nlsql.agent_core.kb_adapter._get_sparse_vector", side_effect=_noop_sparse), \
         patch("nlsql.agent_core.kb_adapter._hybrid_search", side_effect=_boom):
        results = await KBAdapter().get_tables("orders", "CO", 1)

    by_name = {r["table"]: r for r in results}

    ord = by_name["orders"]
    assert ord["entity_type"] == "Transaction"
    assert ord["is_cruft"] is False

    cruft = by_name["django_migrations"]
    assert cruft["entity_type"] == "GenericTable"
    assert cruft["is_cruft"] is True


@pytest.mark.asyncio
async def test_get_tables_falls_back_to_underscore_keys_and_defaults():
    """Legacy payloads with underscore keys and missing fields must map safely."""
    from nlsql.agent_core.kb_adapter import KBAdapter

    points = [
        SimpleNamespace(
            score=0.6,
            payload={
                "company_code": "CO",
                "type": "table",
                "status": "accepted",
                "confidence": 0.8,
                "structureddata": {
                    "table_name": "legacy_tbl",
                    "business_purpose": "Legacy record",
                    "entity_type": "Event",
                    "is_cruft": False,
                },
            },
        ),
        SimpleNamespace(
            score=0.5,
            payload={
                "company_code": "CO",
                "type": "table",
                "status": "accepted",
                "confidence": 0.8,
                "structureddata": {
                    "table_name": "no_semantics_tbl",
                    "business_purpose": "No phase 3/5 metadata",
                },
            },
        ),
    ]

    class _FakeClient:
        def query_points(self, **kwargs):
            return SimpleNamespace(points=points)

    def _boom(*args, **kwargs):
        raise RuntimeError("force dense-only fallback")

    with patch("nlsql.agent_core.kb_adapter.get_qdrant_client", return_value=_FakeClient()), \
         patch("nlsql.agent_core.kb_adapter.KBAdapter._embed", return_value=[[0.1] * 4]), \
         patch("nlsql.agent_core.kb_adapter._get_sparse_vector"), \
         patch("nlsql.agent_core.kb_adapter._hybrid_search", side_effect=_boom):
        results = await KBAdapter().get_tables("legacy", "CO", 1)

    by_name = {r["table"]: r for r in results}
    assert by_name["legacy_tbl"]["entity_type"] == "Event"
    assert by_name["legacy_tbl"]["is_cruft"] is False
    assert by_name["no_semantics_tbl"]["entity_type"] == ""
    assert by_name["no_semantics_tbl"]["is_cruft"] is False


@pytest.mark.asyncio
async def test_fetch_grounding_signals_drops_cruft_tables():
    """Framework/internal (cruft) table hits must never enter the KB candidate set."""
    from nlsql.agent_core import grounding as ground_mod
    from nlsql.agent_core.grounding import fetch_grounding_signals

    state = {
        "query": "show django migration history",
        "connection_id": 1,
        "company_code": "CO",
        "effective_tables": ["orders", "django_migrations"],
        "user_id": None,
    }

    kb_tables = [
        {
            "table": "orders",
            "table_type": "fact",
            "business_purpose": "Sales orders",
            "entity_type": "Transaction",
            "is_cruft": False,
        },
        {
            "table": "django_migrations",
            "table_type": "unknown",
            "business_purpose": "Django framework table",
            "entity_type": "GenericTable",
            "is_cruft": True,
        },
    ]

    mock_adapter = MagicMock()
    mock_adapter.get_tables = AsyncMock(return_value=kb_tables)
    mock_adapter.get_columns_by_query = AsyncMock(return_value=[])
    mock_adapter.get_mandatory_filters = AsyncMock(return_value=[])
    mock_adapter.get_business_rules = AsyncMock(return_value=[])

    with patch.object(ground_mod, "KBAdapter", return_value=mock_adapter), \
         patch.object(
             ground_mod, "transform_query_for_retrieval",
             new=AsyncMock(return_value={"table": "t", "column": "c", "constraint": "k", "business_rule": "r"}),
         ), \
         patch.object(ground_mod, "_schema_column_signals", new=AsyncMock(return_value=[])):
        tables, cols, filters, rules, _tw = await fetch_grounding_signals(state, "django migration history")

    names = {t["table"] for t in tables}
    assert "django_migrations" not in names, "cruft table must be dropped from grounding"
    assert "orders" in names


def test_format_table_profiles_renders_entity_type_and_cruft():
    """Table profile lines include entity type and flag framework/internal tables."""
    from nlsql.agent_core.grounding import _format_table_profiles

    rows = [
        {
            "table": "orders",
            "table_type": "fact",
            "business_purpose": "Sales orders",
            "entity_type": "Transaction",
        },
        {
            "table": "django_migrations",
            "table_type": "unknown",
            "business_purpose": "Django framework table",
            "entity_type": "GenericTable",
            "is_cruft": True,
        },
    ]
    text = _format_table_profiles(rows)

    assert "orders" in text
    assert "[fact | Transaction]" in text
    assert "django_migrations" in text
    assert "FRAMEWORK/INTERNAL TABLE — do not use" in text


def test_filter_cruft_kb_rows_and_candidates():
    """Supervisor path must drop cruft at KB row and candidate layers."""
    from nlsql.commitment.types import SchemaCandidate
    from nlsql.semantic_layer_consumption import (
        filter_cruft_candidates,
        filter_cruft_kb_rows,
    )

    rows, dropped = filter_cruft_kb_rows([
        {"table": "orders", "is_cruft": False},
        {"table": "django_migrations", "iscruft": True},
    ])
    assert [r["table"] for r in rows] == ["orders"]
    assert dropped == ["django_migrations"]

    candidates, excluded = filter_cruft_candidates([
        SchemaCandidate(table="orders", is_cruft=False),
        SchemaCandidate(table="django_migrations", is_cruft=True),
    ])
    assert [c.table for c in candidates] == ["orders"]
    assert excluded == ["django_migrations"]


def test_apply_semantic_layer_enriches_supervisor_p2_grounded():
    """Phase 3 assembler helper must apply rich DDL and column metadata."""
    from nlsql.commitment.types import SchemaCandidate
    from nlsql.semantic_layer_consumption import apply_semantic_layer_to_p2_grounded

    ddl = """CREATE TABLE `orders` (
  `order_id` int(11),
  `status` varchar(20)
);"""
    p2 = {
        "tables": ["orders"],
        "schema": {"orders": ddl},
        "columns": {"orders": [{"name": "order_id"}, {"name": "status"}]},
        "join_paths": [],
    }
    candidates = [
        SchemaCandidate(
            table="orders",
            entity_type="TransactionTable",
            table_type="fact",
        ),
    ]
    kb_cols = [{
        "table": "orders",
        "column": "status",
        "description": "order lifecycle state",
        "semantic_label": "Status",
        "fingerprint": {
            "distinct_count": 6,
            "sample_values": ["pending", "shipped"],
        },
    }]

    enriched, consumption = apply_semantic_layer_to_p2_grounded(
        p2,
        candidates=candidates,
        kb_columns=kb_cols,
        kb_joins=[],
        cruft_excluded=["django_migrations"],
    )

    schema_text = str(enriched["schema"])
    assert consumption["phase_4_rich_ddl_applied"] is True
    assert consumption["phase_1_semantic_labels"] >= 1
    assert consumption["phase_2_fingerprinted_columns"] >= 1
    assert consumption["phase_3_entity_typed_tables"] == 1
    assert consumption["phase_5_cruft_excluded"] == ["django_migrations"]
    assert "-- Table: orders (TransactionTable)" in schema_text
    assert "distinct: 6" in schema_text
    assert enriched["columns"]["orders"][1]["semantic_label"] == "Status"
