"""Tests for Jev snapshot onboarding hooks."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from jev_nlsql.join_compiler import COMPILER_VERSION
from jev_nlsql.onboarding import (
    _snapshot_compile_is_required,
    maybe_compile_jev_schema_snapshot,
    resolve_connection_company_code,
    retry_failed_jev_schema_snapshot,
)
from jev_nlsql.tests.catalog_fixtures import declared_fk_catalog


def test_resolve_connection_company_code_prefers_connection_field():
    connection = SimpleNamespace(company_code="ACME", owner=None)
    assert resolve_connection_company_code(connection) == "ACME"


def test_resolve_connection_company_code_falls_back_to_owner():
    owner = SimpleNamespace(company_id="OWNERCO")
    connection = SimpleNamespace(company_code=None, owner=owner)
    assert resolve_connection_company_code(connection) == "OWNERCO"


def test_snapshot_compile_is_required_for_failed_status():
    assert _snapshot_compile_is_required(
        existing_status="failed",
        existing_fingerprint="abc",
        existing_compiler_version=COMPILER_VERSION,
        new_fingerprint="abc",
    )


def test_snapshot_compile_is_required_skips_ready_unchanged():
    fingerprint = "same-fingerprint"
    assert not _snapshot_compile_is_required(
        existing_status="ready",
        existing_fingerprint=fingerprint,
        existing_compiler_version=COMPILER_VERSION,
        new_fingerprint=fingerprint,
    )


@pytest.mark.asyncio
async def test_maybe_compile_skips_when_company_code_missing():
    db = AsyncMock()
    connection = SimpleNamespace(id=7, company_code=None, owner=None, type="mysql")

    result = await maybe_compile_jev_schema_snapshot(
        db,
        connection=connection,
        tables=[{"table_name": "orders", "schema_info": {"columns": []}}],
    )

    assert result["status"] == "skipped"
    assert result["reason"] == "missing_company_code"
    db.commit.assert_not_called()


@pytest.mark.asyncio
async def test_maybe_compile_upserts_ready_snapshot():
    db = AsyncMock()
    db.commit = AsyncMock()
    connection = SimpleNamespace(id=11, company_code="ACME", owner=None, type="mysql")
    tables = [
        {
            "table_name": "orders",
            "schema_info": {
                "columns": [
                    {
                        "name": "customer_id",
                        "type": "int",
                        "nullable": False,
                        "is_primary": False,
                    }
                ],
                "primary_key": [],
                "foreign_keys": [
                    {
                        "left_table": "orders",
                        "left_columns": ["customer_id"],
                        "right_table": "customers",
                        "right_columns": ["id"],
                    }
                ],
            },
        },
        {
            "table_name": "customers",
            "schema_info": {
                "columns": [
                    {
                        "name": "id",
                        "type": "int",
                        "nullable": False,
                        "is_primary": True,
                    }
                ],
                "primary_key": ["id"],
            },
        },
    ]

    with patch(
        "jev_nlsql.onboarding.get_snapshot_row",
        new=AsyncMock(return_value=None),
    ), patch(
        "jev_nlsql.onboarding.upsert_ready_snapshot",
        new=AsyncMock(
            return_value=SimpleNamespace(
                table_count=2,
                edge_count=1,
                unresolved_structural_count=0,
                catalog_fingerprint="fp123",
                compiler_version=COMPILER_VERSION,
            )
        ),
    ):
        result = await maybe_compile_jev_schema_snapshot(
            db,
            connection=connection,
            tables=tables,
        )

    assert result["status"] == "ready"
    assert result["edge_count"] == 1
    assert result["compiler_version"] == COMPILER_VERSION
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_maybe_compile_records_failure_without_discarding_ready_payload():
    db = AsyncMock()
    db.commit = AsyncMock()
    db.rollback = AsyncMock()
    connection = SimpleNamespace(id=3, company_code="ACME", owner=None, type="mysql")

    with patch(
        "jev_nlsql.onboarding.get_snapshot_row",
        new=AsyncMock(
            return_value=SimpleNamespace(
                status="ready",
                catalog_fingerprint="old",
                compiler_version=COMPILER_VERSION,
            )
        ),
    ), patch(
        "jev_nlsql.onboarding.build_catalog_snapshot",
        side_effect=RuntimeError("adapter exploded"),
    ), patch(
        "jev_nlsql.onboarding.record_compile_failure",
        new=AsyncMock(return_value=MagicMock()),
    ) as record_failure:
        result = await maybe_compile_jev_schema_snapshot(
            db,
            connection=connection,
            tables=[{"table_name": "orders", "schema_info": {"columns": []}}],
        )

    assert result["status"] == "failed"
    db.rollback.assert_awaited_once()
    record_failure.assert_awaited_once()
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_retry_failed_jev_schema_snapshot_only_when_status_failed():
    db = AsyncMock()
    connection = SimpleNamespace(id=9, company_code="ACME", owner=None, type="mysql")

    with patch(
        "jev_nlsql.onboarding.get_snapshot_row",
        new=AsyncMock(return_value=SimpleNamespace(status="ready")),
    ):
        result = await retry_failed_jev_schema_snapshot(
            db,
            connection=connection,
            user_id=42,
        )

    assert result["status"] == "skipped"
    assert result["reason"] == "not_failed"


def test_compile_with_stats_reports_unresolved_count():
    from jev_nlsql.join_compiler import JoinCompiler

    graph, unresolved = JoinCompiler(declared_fk_catalog(), enable_inclusion=False).compile_with_stats()
    assert graph.edges
    assert unresolved >= 0
