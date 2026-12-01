import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from routers.kb_creator import kb_get_graph


def _result(rows):
    result = MagicMock()
    result.scalars.return_value.all.return_value = rows
    return result


@pytest.mark.asyncio
async def test_kb_graph_adds_diagram_without_changing_existing_graph_keys():
    graph = {
        "schema_version": 2,
        "graph_version": "g_run_123",
        "nodes": [{"table": "orders"}],
        "edges": [],
        "tables": {
            "orders": {
                "table_name": "orders",
                "columns": [{"name": "id", "type": "BIGINT", "nullable": False}],
                "primary_key": ["id"],
            }
        },
        "joins": [],
    }
    artifact = SimpleNamespace(
        graph_data=json.dumps(graph),
        graph_version="g_run_123",
        graph_checksum="checksum-123",
        pipeline_status="success",
        updated_at=None,
    )
    connection = SimpleNamespace(
        connection_name="Commerce DB",
        database="commerce",
        type="postgresql",
        schema_name="public",
    )
    db = AsyncMock()
    db.execute.side_effect = [_result([]), _result([]), _result([])]

    with (
        patch(
            "routers.kb_creator._require_connection_access",
            new_callable=AsyncMock,
            return_value=connection,
        ),
        patch(
            "knowledge_base.storage.artifact_store.load_kb_artifact",
            new_callable=AsyncMock,
            return_value=artifact,
        ),
        patch(
            "knowledge_base.storage.artifact_store.load_kb_records_db",
            new_callable=AsyncMock,
            return_value=[],
        ),
    ):
        response = await kb_get_graph(
            company_code="P2OL",
            connection_id=263,
            include_diagram=True,
            current_user=MagicMock(company_id="P2OL"),
            db=db,
        )

    assert response["schema_version"] == graph["schema_version"]
    assert response["nodes"] == graph["nodes"]
    assert response["tables"] == graph["tables"]
    assert response["diagram"]["source"] == {
        "company_code": "P2OL",
        "connection_id": 263,
        "connection_name": "Commerce DB",
        "database_name": "commerce",
        "database_type": "postgresql",
        "schema_name": "public",
        "graph_version": "g_run_123",
        "graph_checksum": "checksum-123",
        "pipeline_status": "success",
        "updated_at": None,
        "generated_at": None,
    }
    assert response["diagram"]["summary"]["table_count"] == 1
    assert response["diagram"]["tables"][0]["qualified_name"] == "public.orders"
    assert response["diagram"]["tables"][0]["primary_key"] == ["id"]
    assert db.execute.await_count == 3


@pytest.mark.asyncio
async def test_kb_graph_can_return_exact_legacy_payload_without_diagram_queries():
    graph = {"tables": {"orders": {}}, "joins": []}
    artifact = SimpleNamespace(graph_data=json.dumps(graph))
    db = AsyncMock()

    with (
        patch(
            "routers.kb_creator._require_connection_access",
            new_callable=AsyncMock,
            return_value=SimpleNamespace(),
        ),
        patch(
            "knowledge_base.storage.artifact_store.load_kb_artifact",
            new_callable=AsyncMock,
            return_value=artifact,
        ),
    ):
        response = await kb_get_graph(
            company_code="P2OL",
            connection_id=263,
            include_diagram=False,
            current_user=MagicMock(company_id="P2OL"),
            db=db,
        )

    assert response == graph
    db.execute.assert_not_awaited()
