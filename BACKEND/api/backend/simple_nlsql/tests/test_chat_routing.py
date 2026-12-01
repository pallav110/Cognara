"""Chat path: full graph vs catalog-direct."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from knowledge_base.governance.readiness_service import ConnectionReadiness
from simple_nlsql.chat_routing import (
    metakb_catalog_direct_allowed,
    resolve_mongo_turn_route,
    should_use_full_nlsql_graph,
)


@pytest.mark.asyncio
async def test_full_graph_when_nlsql_ready_and_embeddings_ok() -> None:
    readiness = ConnectionReadiness(
        schema_ready=True,
        analytics_ready=True,
        join_ready=True,
        vector_ready=True,
        nlsql_ready=True,
    )
    with patch(
        "knowledge_base.governance.readiness_service.compute_connection_readiness",
        new_callable=AsyncMock,
        return_value=readiness,
    ), patch(
        "knowledge_base.governance.readiness_service.classify_query_needs_analytics_lite",
        new_callable=AsyncMock,
        return_value=True,
    ), patch(
        "simple_nlsql.chat_routing.kb_embeddings_available",
        new_callable=AsyncMock,
        return_value=True,
    ):
        use_full, meta = await should_use_full_nlsql_graph(
            MagicMock(),
            company_code="ACME",
            connection_id=1,
            query="total revenue",
        )
    assert use_full is True
    assert meta["nlsql_ready"] is True
    assert meta["embeddings_available"] is True


@pytest.mark.asyncio
async def test_jev_path_when_kb_not_ready() -> None:
    readiness = ConnectionReadiness(nlsql_ready=False, schema_ready=False)
    with patch(
        "knowledge_base.governance.readiness_service.compute_connection_readiness",
        new_callable=AsyncMock,
        return_value=readiness,
    ), patch(
        "knowledge_base.governance.readiness_service.classify_query_needs_analytics_lite",
        new_callable=AsyncMock,
        return_value=False,
    ):
        use_full, meta = await should_use_full_nlsql_graph(
            MagicMock(),
            company_code="ACME",
            connection_id=1,
            query="hello",
        )
    assert use_full is False
    assert meta["nlsql_ready"] is False
    assert not metakb_catalog_direct_allowed(
        catalog_snapshot=object(),
        catalog_pins={"catalog_source": "metakb"},
        nlsql_ready=meta["nlsql_ready"],
    )


@pytest.mark.asyncio
async def test_never_full_graph_for_mongo_even_when_kb_fully_ready() -> None:
    """A governed-KB-ready Mongo connection must not enter the SQL graph.

    The graph only emits SQL, so routing Mongo here produced MySQL CTEs that
    could not run against MongoDB. Readiness and the analytics gate are both
    green here, so this is exactly the combination that triggered the bug.
    """
    readiness = ConnectionReadiness(
        schema_ready=True,
        analytics_ready=True,
        join_ready=True,
        vector_ready=True,
        nlsql_ready=True,
    )
    for engine in ("mongodb", "mongo"):
        with patch(
            "knowledge_base.governance.readiness_service.compute_connection_readiness",
            new_callable=AsyncMock,
            return_value=readiness,
        ), patch(
            "knowledge_base.governance.readiness_service.classify_query_needs_analytics_lite",
            new_callable=AsyncMock,
            return_value=True,
        ), patch(
            "simple_nlsql.chat_routing.kb_embeddings_available",
            new_callable=AsyncMock,
            return_value=True,
        ):
            use_full, meta = await should_use_full_nlsql_graph(
                MagicMock(),
                company_code="ACME",
                connection_id=395,
                query="give me for months with most new accounts started",
                db_type=engine,
            )
        assert use_full is False, engine
        assert meta["skipped_non_sql_engine"] == engine


@pytest.mark.asyncio
async def test_mongo_jev_when_kb_not_ready() -> None:
    readiness = ConnectionReadiness(nlsql_ready=False, schema_ready=False)
    with patch(
        "knowledge_base.governance.readiness_service.compute_connection_readiness",
        new_callable=AsyncMock,
        return_value=readiness,
    ), patch(
        "knowledge_base.governance.readiness_service.classify_query_needs_analytics_lite",
        new_callable=AsyncMock,
        return_value=True,
    ):
        route, meta = await resolve_mongo_turn_route(
            MagicMock(),
            company_code="ACME",
            connection_id=395,
            query="count users",
            db_type="mongodb",
        )
    assert route == "mongo_jev"
    assert meta["nlsql_ready"] is False


@pytest.mark.asyncio
async def test_mongo_kb_when_kb_ready_and_gate_open() -> None:
    readiness = ConnectionReadiness(
        schema_ready=True,
        analytics_ready=True,
        join_ready=True,
        vector_ready=True,
        nlsql_ready=True,
    )
    with patch(
        "knowledge_base.governance.readiness_service.compute_connection_readiness",
        new_callable=AsyncMock,
        return_value=readiness,
    ), patch(
        "knowledge_base.governance.readiness_service.classify_query_needs_analytics_lite",
        new_callable=AsyncMock,
        return_value=True,
    ), patch(
        "knowledge_base.governance.readiness_service.gate_nlsql_allowed",
        return_value=(True, []),
    ):
        route, _meta = await resolve_mongo_turn_route(
            MagicMock(),
            company_code="ACME",
            connection_id=395,
            query="count users",
            db_type="mongodb",
        )
    assert route == "mongo_kb"


@pytest.mark.asyncio
async def test_full_graph_still_allowed_for_sql_engines() -> None:
    """The engine guard must not change SQL routing."""
    readiness = ConnectionReadiness(
        schema_ready=True,
        analytics_ready=True,
        join_ready=True,
        vector_ready=True,
        nlsql_ready=True,
    )
    for engine in ("mysql", "postgresql"):
        with patch(
            "knowledge_base.governance.readiness_service.compute_connection_readiness",
            new_callable=AsyncMock,
            return_value=readiness,
        ), patch(
            "knowledge_base.governance.readiness_service.classify_query_needs_analytics_lite",
            new_callable=AsyncMock,
            return_value=True,
        ), patch(
            "simple_nlsql.chat_routing.kb_embeddings_available",
            new_callable=AsyncMock,
            return_value=True,
        ):
            use_full, _meta = await should_use_full_nlsql_graph(
                MagicMock(),
                company_code="ACME",
                connection_id=391,
                query="total revenue",
                db_type=engine,
            )
        assert use_full is True, engine
