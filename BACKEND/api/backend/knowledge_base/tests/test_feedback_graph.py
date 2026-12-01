"""Focused tests for feedback-derived governed join updates."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from services.feedback_graph import _columns_from_table_info, parse_joins_from_sql


def test_parse_joins_from_sql_resolves_aliases_and_deduplicates():
    joins = parse_joins_from_sql(
        """
        SELECT o.id
        FROM orders o
        JOIN customers c ON o.customer_id = c.id
        JOIN customers c2 ON c2.id = o.customer_id
        """
    )

    assert joins == [{
        "left_table": "orders",
        "left_column": "customer_id",
        "right_table": "customers",
        "right_column": "id",
    }]


def test_parse_joins_from_sql_ignores_literal_predicates():
    joins = parse_joins_from_sql(
        "SELECT * FROM orders o JOIN customers c "
        "ON o.customer_id = c.id AND c.status = 'active'"
    )

    assert len(joins) == 1
    assert joins[0]["right_column"] == "id"


def test_columns_from_table_info_is_case_insensitive_and_preserves_names():
    rows = [
        SimpleNamespace(
            table_name="SalesOrders",
            schema_info='{"columns": [{"name": "CustomerID"}, {"column": "Amount"}]}',
        )
    ]

    catalog = _columns_from_table_info(rows)

    assert catalog["salesorders"] == {
        "customerid": "CustomerID",
        "amount": "Amount",
    }


@pytest.mark.asyncio
async def test_background_handler_routes_deactivation():
    from services.background_job_handlers import run_feedback_graph_update_job

    with patch(
        "services.background_job_handlers.ensure_background_task_runtime",
        new=AsyncMock(),
    ), patch(
        "services.feedback_graph.deactivate_feedback_graph",
        new=AsyncMock(return_value={"status": "deactivated"}),
    ) as deactivate, patch(
        "services.feedback_graph.apply_feedback_to_graph",
        new=AsyncMock(),
    ) as apply:
        result = await run_feedback_graph_update_job(
            feedback_id=12,
            company_code="tenant-a",
            connection_id=7,
            operation="deactivate",
        )

    assert result == {"status": "deactivated"}
    deactivate.assert_awaited_once()
    apply.assert_not_awaited()
