"""Dashboard/report Mongo assist helpers."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from routers.assist_sql_utils import (
    assist_catalog_direct_thinking_message,
    is_mongo_assist_payload,
    mongo_assist_unavailable_payload,
    parse_mongo_assist_pipeline,
    try_assist_catalog_sql,
)


def test_parse_mongo_assist_pipeline_accepts_json_array() -> None:
    stages = parse_mongo_assist_pipeline('[{"$match": {"is_deleted": false}}]')
    assert stages == [{"$match": {"is_deleted": False}}]


def test_mongo_assist_payload_detection() -> None:
    assert is_mongo_assist_payload({"sql_source": "mongo_jev"})
    assert is_mongo_assist_payload({"sql_source": "mongo_assist_error"})
    assert not is_mongo_assist_payload({"sql_source": "catalog_direct"})


def test_assist_thinking_message_for_mongo_jev() -> None:
    msg = assist_catalog_direct_thinking_message(
        {"sql_source": "mongo_jev"},
        surface="dashboard",
    )
    assert "MongoDB pipeline" in msg
    assert "snapshot" in msg


@pytest.mark.asyncio
async def test_try_assist_catalog_sql_mongo_returns_error_when_turn_none() -> None:
    conn = MagicMock()
    conn.type = "mongodb"
    conn.id = 42
    conn.company_code = "ALPHA"

    with patch(
        "simple_nlsql.settings.DASHBOARD_CATALOG_DIRECT_ENABLED",
        True,
    ), patch(
        "simple_nlsql.stream_session.run_assist_mongo_turn",
        new_callable=AsyncMock,
        return_value=None,
    ):
        result = await try_assist_catalog_sql(
            surface="dashboard",
            db=MagicMock(),
            connection=conn,
            company_code="ALPHA",
            query="who sent the most messages",
            prior_sql="",
            effective_tables=[],
            chat_history=[],
            user_name="tester",
            user_tz="UTC",
            user_localtime=None,
        )

    assert result is not None
    assert result["sql_source"] == "mongo_assist_error"
    assert "Mongo analytics could not complete" in result["final_response"]


@pytest.mark.asyncio
async def test_try_assist_catalog_sql_mongo_passes_through_turn_payload() -> None:
    conn = MagicMock()
    conn.type = "mongodb"
    conn.id = 7

    turn_payload = {
        "final_response": "Done",
        "generated_sql": '[{"$limit": 5}]',
        "query_result": [{"n": 1}],
        "validation_passed": True,
        "validation_errors": [],
        "sql_source": "mongo_kb",
    }

    with patch(
        "simple_nlsql.settings.REPORT_CATALOG_DIRECT_ENABLED",
        True,
    ), patch(
        "simple_nlsql.stream_session.run_assist_mongo_turn",
        new_callable=AsyncMock,
        return_value=turn_payload,
    ):
        result = await try_assist_catalog_sql(
            surface="report",
            db=MagicMock(),
            connection=conn,
            company_code="BETA",
            query="top senders",
            prior_sql="",
            effective_tables=["messages"],
            chat_history=None,
            user_name="",
            user_tz=None,
            user_localtime=None,
        )

    assert result == turn_payload


def test_mongo_assist_unavailable_payload_shape() -> None:
    payload = mongo_assist_unavailable_payload("oops", reason="test_reason")
    assert payload["validation_errors"] == ["test_reason"]
    assert payload["sql_source"] == "mongo_assist_error"
