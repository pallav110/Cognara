"""Compile and persist Jev join graphs during connection metadata onboarding."""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from jev_nlsql.catalog_adapter import build_catalog_snapshot, connection_dialect
from jev_nlsql.join_compiler import COMPILER_VERSION, JoinCompiler
from jev_nlsql.store import (
    compute_catalog_fingerprint,
    get_snapshot_row,
    record_compile_failure,
    snapshot_needs_recompile,
    upsert_ready_snapshot,
)
from models import Connection

logger = logging.getLogger(__name__)


def resolve_connection_company_code(connection: Connection) -> str | None:
    company_code = getattr(connection, "company_code", None)
    if company_code:
        return str(company_code)

    owner = getattr(connection, "owner", None)
    owner_company = getattr(owner, "company_id", None) if owner is not None else None
    if owner_company:
        return str(owner_company)
    return None


def _snapshot_compile_is_required(
    *,
    existing_status: str | None,
    existing_fingerprint: str | None,
    existing_compiler_version: str | None,
    new_fingerprint: str,
) -> bool:
    if existing_status == "failed":
        return True
    return snapshot_needs_recompile(
        existing_fingerprint=existing_fingerprint,
        existing_compiler_version=existing_compiler_version,
        new_fingerprint=new_fingerprint,
        new_compiler_version=COMPILER_VERSION,
    )


async def maybe_compile_jev_schema_snapshot(
    db: AsyncSession,
    *,
    connection: Connection,
    tables: list[dict[str, Any]],
) -> dict[str, Any]:
    """Compile and upsert a Jev snapshot when catalog metadata changes."""
    company_code = resolve_connection_company_code(connection)
    connection_id = connection.id
    dialect = connection_dialect(connection.type)

    if not company_code:
        logger.warning(
            "Skipping Jev snapshot compile for connection_id=%s: missing company_code",
            connection_id,
        )
        return {
            "status": "skipped",
            "reason": "missing_company_code",
            "connection_id": connection_id,
        }

    if not tables:
        await record_compile_failure(
            db,
            company_code=company_code,
            connection_id=connection_id,
            error="connection metadata contains no tables",
            dialect=dialect,
        )
        await db.commit()
        return {
            "status": "failed",
            "reason": "empty_catalog",
            "connection_id": connection_id,
        }

    existing = await get_snapshot_row(
        db,
        company_code=company_code,
        connection_id=connection_id,
    )

    try:
        catalog = build_catalog_snapshot(tables, dialect=dialect)
        catalog_fingerprint = compute_catalog_fingerprint(catalog)

        if existing is not None and not _snapshot_compile_is_required(
            existing_status=existing.status,
            existing_fingerprint=existing.catalog_fingerprint,
            existing_compiler_version=existing.compiler_version,
            new_fingerprint=catalog_fingerprint,
        ):
            return {
                "status": "skipped",
                "reason": "unchanged",
                "connection_id": connection_id,
                "catalog_fingerprint": catalog_fingerprint,
                "compiler_version": COMPILER_VERSION,
            }

        compiler = JoinCompiler(catalog, enable_inclusion=False)
        graph, unresolved_structural_count = compiler.compile_with_stats()
        loaded = await upsert_ready_snapshot(
            db,
            company_code=company_code,
            connection_id=connection_id,
            catalog=catalog,
            edges=graph.edges,
            inclusion_enabled=False,
            unresolved_structural_count=unresolved_structural_count,
            compiler_version=COMPILER_VERSION,
        )
        await db.commit()
        logger.info(
            "Compiled Jev schema snapshot connection_id=%s company_code=%s "
            "tables=%s edges=%s unresolved=%s fingerprint=%s",
            connection_id,
            company_code,
            loaded.table_count,
            loaded.edge_count,
            loaded.unresolved_structural_count,
            loaded.catalog_fingerprint,
        )
        return {
            "status": "ready",
            "connection_id": connection_id,
            "catalog_fingerprint": loaded.catalog_fingerprint,
            "compiler_version": loaded.compiler_version,
            "table_count": loaded.table_count,
            "edge_count": loaded.edge_count,
            "unresolved_structural_count": loaded.unresolved_structural_count,
        }
    except Exception as exc:
        await db.rollback()
        catalog_fingerprint_value = locals().get("catalog_fingerprint")
        await record_compile_failure(
            db,
            company_code=company_code,
            connection_id=connection_id,
            error=str(exc),
            dialect=dialect,
            catalog_fingerprint=catalog_fingerprint_value,
        )
        await db.commit()
        logger.exception(
            "Jev snapshot compile failed connection_id=%s company_code=%s",
            connection_id,
            company_code,
        )
        return {
            "status": "failed",
            "connection_id": connection_id,
            "error": str(exc),
            "catalog_fingerprint": catalog_fingerprint_value,
        }


async def retry_failed_jev_schema_snapshot(
    db: AsyncSession,
    *,
    connection: Connection,
    user_id: int,
) -> dict[str, Any]:
    """Retry compile for a failed snapshot using persisted connection metadata."""
    from services.connection_metadata_service import _load_persisted_connection_table_metadata

    company_code = resolve_connection_company_code(connection)
    if not company_code:
        return {
            "status": "skipped",
            "reason": "missing_company_code",
            "connection_id": connection.id,
        }

    existing = await get_snapshot_row(
        db,
        company_code=company_code,
        connection_id=connection.id,
    )
    if existing is None or existing.status != "failed":
        return {
            "status": "skipped",
            "reason": "not_failed",
            "connection_id": connection.id,
        }

    tables = await _load_persisted_connection_table_metadata(
        db,
        user_id=user_id,
        connection_id=connection.id,
    )
    return await maybe_compile_jev_schema_snapshot(
        db,
        connection=connection,
        tables=tables,
    )
