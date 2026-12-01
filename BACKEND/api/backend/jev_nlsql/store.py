"""Persist and load compiled Jev schema snapshots."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from config.settings import CACHE_TTL_TABLE_SCHEMA
from jev_nlsql.join_compiler import COMPILER_VERSION, build_adjacency
from jev_nlsql.types import CatalogSnapshot, Column, ForeignKey, JoinEdge, JoinGraph, Table
from models import JevSchemaSnapshot
from simple_nlsql.schema_explorer.snapshot.table_index import canonical_table_name
from services.cache import get_from_cache, redis_manager, set_in_cache

CACHE_PREFIX_JEV_SNAPSHOT = "jev:snapshot:"


@dataclass(frozen=True)
class LoadedJevSnapshot:
    company_code: str
    connection_id: int
    dialect: str
    compiler_version: str
    catalog_fingerprint: str
    status: str
    inclusion_enabled: bool
    table_count: int
    edge_count: int
    unresolved_structural_count: int
    catalog: CatalogSnapshot
    graph: JoinGraph
    built_at: datetime | None
    error: str | None = None


def catalog_to_dict(catalog: CatalogSnapshot) -> dict[str, Any]:
    tables: dict[str, Any] = {}
    for table_name, table in sorted(catalog.tables.items()):
        columns: dict[str, Any] = {}
        for column_name, column in sorted(table.columns.items()):
            columns[column_name] = {
                "name": column.name,
                "type_family": column.type_family,
                "nullable": column.nullable,
                "comment": column.comment,
                "enum_values": list(column.enum_values),
                "is_pk": column.is_pk,
                "is_indexed": column.is_indexed,
                "ordinal": column.ordinal,
            }
        tables[table_name] = {
            "name": table.name,
            "comment": table.comment,
            "primary_key": list(table.primary_key),
            "columns": columns,
        }

    declared_foreign_keys = [
        {
            "left_table": fk.left_table,
            "left_columns": list(fk.left_columns),
            "right_table": fk.right_table,
            "right_columns": list(fk.right_columns),
            "constraint_name": fk.constraint_name,
        }
        for fk in catalog.declared_foreign_keys
    ]

    return {
        "dialect": catalog.dialect,
        "tables": tables,
        "declared_foreign_keys": declared_foreign_keys,
    }


def catalog_from_dict(payload: dict[str, Any]) -> CatalogSnapshot:
    tables: dict[str, Table] = {}
    for table_name, raw_table in sorted((payload.get("tables") or {}).items()):
        if not isinstance(raw_table, dict):
            continue
        columns: dict[str, Column] = {}
        for column_name, raw_column in sorted((raw_table.get("columns") or {}).items()):
            if not isinstance(raw_column, dict):
                continue
            enum_values = raw_column.get("enum_values") or []
            columns[column_name] = Column(
                name=str(raw_column.get("name") or column_name),
                type_family=raw_column.get("type_family") or "other",
                nullable=bool(raw_column.get("nullable", True)),
                comment=str(raw_column.get("comment") or ""),
                enum_values=tuple(str(value) for value in enum_values),
                is_pk=bool(raw_column.get("is_pk")),
                is_indexed=bool(raw_column.get("is_indexed")),
                ordinal=int(raw_column.get("ordinal") or 0),
            )
        tables[table_name] = Table(
            name=str(raw_table.get("name") or table_name),
            comment=str(raw_table.get("comment") or ""),
            columns=columns,
            primary_key=tuple(str(name) for name in (raw_table.get("primary_key") or [])),
        )

    declared_foreign_keys: list[ForeignKey] = []
    for raw_fk in payload.get("declared_foreign_keys") or []:
        if not isinstance(raw_fk, dict):
            continue
        declared_foreign_keys.append(
            ForeignKey(
                left_table=str(raw_fk.get("left_table") or ""),
                left_columns=tuple(str(name) for name in (raw_fk.get("left_columns") or [])),
                right_table=str(raw_fk.get("right_table") or ""),
                right_columns=tuple(str(name) for name in (raw_fk.get("right_columns") or [])),
                constraint_name=str(raw_fk.get("constraint_name") or ""),
            )
        )

    return CatalogSnapshot(
        tables=tables,
        declared_foreign_keys=declared_foreign_keys,
        dialect=str(payload.get("dialect") or "mysql"),
    )


def edges_to_dict(edges: Iterable[JoinEdge]) -> list[dict[str, Any]]:
    return [
        {
            "left_table": edge.left_table,
            "left_columns": list(edge.left_columns),
            "right_table": edge.right_table,
            "right_columns": list(edge.right_columns),
            "evidence": edge.evidence,
            "inclusion": edge.inclusion,
            "comment": edge.comment,
        }
        for edge in edges
    ]


def edges_from_dict(payload: Iterable[dict[str, Any]]) -> list[JoinEdge]:
    edges: list[JoinEdge] = []
    for raw_edge in payload:
        if not isinstance(raw_edge, dict):
            continue
        evidence = raw_edge.get("evidence") or "name"
        if evidence not in {"declared", "name", "inclusion"}:
            continue
        edges.append(
            JoinEdge(
                left_table=str(raw_edge.get("left_table") or ""),
                left_columns=tuple(str(name) for name in (raw_edge.get("left_columns") or [])),
                right_table=str(raw_edge.get("right_table") or ""),
                right_columns=tuple(str(name) for name in (raw_edge.get("right_columns") or [])),
                evidence=evidence,
                inclusion=raw_edge.get("inclusion"),
                comment=raw_edge.get("comment"),
            )
        )
    return edges


def compute_catalog_fingerprint(catalog: CatalogSnapshot) -> str:
    payload = json.dumps(catalog_to_dict(catalog), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def snapshot_needs_recompile(
    *,
    existing_fingerprint: str | None,
    existing_compiler_version: str | None,
    new_fingerprint: str,
    new_compiler_version: str = COMPILER_VERSION,
) -> bool:
    if not existing_fingerprint or not existing_compiler_version:
        return True
    if existing_compiler_version != new_compiler_version:
        return True
    return existing_fingerprint != new_fingerprint


def build_join_graph(edges: list[JoinEdge]) -> JoinGraph:
    return JoinGraph(edges=list(edges), adj=build_adjacency(edges))


def _allowed_table_keys(effective_tables: Iterable[str]) -> set[str]:
    return {
        canonical_table_name(str(name)).lower()
        for name in effective_tables
        if canonical_table_name(str(name))
    }


def _table_in_scope(table_name: str, allowed: set[str]) -> bool:
    return canonical_table_name(table_name).lower() in allowed


def filter_for_effective_tables(
    catalog: CatalogSnapshot,
    edges: list[JoinEdge],
    effective_tables: Iterable[str],
) -> tuple[CatalogSnapshot, JoinGraph]:
    allowed = _allowed_table_keys(effective_tables)
    filtered_tables = {
        name: table
        for name, table in catalog.tables.items()
        if _table_in_scope(name, allowed)
    }
    filtered_edges = [
        edge
        for edge in edges
        if _table_in_scope(edge.left_table, allowed) and _table_in_scope(edge.right_table, allowed)
    ]
    filtered_catalog = CatalogSnapshot(
        tables=filtered_tables,
        declared_foreign_keys=[
            fk
            for fk in catalog.declared_foreign_keys
            if _table_in_scope(fk.left_table, allowed) and _table_in_scope(fk.right_table, allowed)
        ],
        dialect=catalog.dialect,
    )
    return filtered_catalog, build_join_graph(filtered_edges)


def _snapshot_cache_key(
    *,
    company_code: str,
    connection_id: int,
    catalog_fingerprint: str,
) -> str:
    return f"{CACHE_PREFIX_JEV_SNAPSHOT}{company_code}:{connection_id}:{catalog_fingerprint}"


def _row_to_loaded_snapshot(row: JevSchemaSnapshot) -> LoadedJevSnapshot:
    catalog = catalog_from_dict(json.loads(row.catalog_json or "{}"))
    edges = edges_from_dict(json.loads(row.edges_json or "[]"))
    return LoadedJevSnapshot(
        company_code=row.company_code,
        connection_id=row.connection_id,
        dialect=row.dialect,
        compiler_version=row.compiler_version,
        catalog_fingerprint=row.catalog_fingerprint,
        status=row.status,
        inclusion_enabled=bool(row.inclusion_enabled),
        table_count=row.table_count,
        edge_count=row.edge_count,
        unresolved_structural_count=row.unresolved_structural_count,
        catalog=catalog,
        graph=build_join_graph(edges),
        built_at=row.built_at,
        error=row.error,
    )


async def _load_snapshot_from_cache(
    *,
    company_code: str,
    connection_id: int,
    catalog_fingerprint: str,
) -> LoadedJevSnapshot | None:
    cached = await get_from_cache(
        _snapshot_cache_key(
            company_code=company_code,
            connection_id=connection_id,
            catalog_fingerprint=catalog_fingerprint,
        )
    )
    if not cached:
        return None

    catalog = catalog_from_dict(cached.get("catalog") or {})
    edges = edges_from_dict(cached.get("edges") or [])
    return LoadedJevSnapshot(
        company_code=company_code,
        connection_id=connection_id,
        dialect=str(cached.get("dialect") or catalog.dialect),
        compiler_version=str(cached.get("compiler_version") or COMPILER_VERSION),
        catalog_fingerprint=catalog_fingerprint,
        status=str(cached.get("status") or "ready"),
        inclusion_enabled=bool(cached.get("inclusion_enabled")),
        table_count=int(cached.get("table_count") or len(catalog.tables)),
        edge_count=int(cached.get("edge_count") or len(edges)),
        unresolved_structural_count=int(cached.get("unresolved_structural_count") or 0),
        catalog=catalog,
        graph=build_join_graph(edges),
        built_at=None,
        error=cached.get("error"),
    )


async def _cache_loaded_snapshot(snapshot: LoadedJevSnapshot) -> None:
    if not redis_manager.redis_client:
        return
    await set_in_cache(
        _snapshot_cache_key(
            company_code=snapshot.company_code,
            connection_id=snapshot.connection_id,
            catalog_fingerprint=snapshot.catalog_fingerprint,
        ),
        {
            "dialect": snapshot.dialect,
            "compiler_version": snapshot.compiler_version,
            "status": snapshot.status,
            "inclusion_enabled": snapshot.inclusion_enabled,
            "table_count": snapshot.table_count,
            "edge_count": snapshot.edge_count,
            "unresolved_structural_count": snapshot.unresolved_structural_count,
            "catalog": catalog_to_dict(snapshot.catalog),
            "edges": edges_to_dict(snapshot.graph.edges),
            "error": snapshot.error,
        },
        ttl=int(CACHE_TTL_TABLE_SCHEMA or 3600),
    )


async def get_snapshot_row(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
) -> JevSchemaSnapshot | None:
    result = await db.execute(
        select(JevSchemaSnapshot).where(
            JevSchemaSnapshot.company_code == company_code,
            JevSchemaSnapshot.connection_id == connection_id,
        )
    )
    return result.scalar_one_or_none()


async def load_ready_snapshot(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
) -> LoadedJevSnapshot | None:
    row = await get_snapshot_row(db, company_code=company_code, connection_id=connection_id)
    if row is None or row.status != "ready":
        return None

    cached = await _load_snapshot_from_cache(
        company_code=company_code,
        connection_id=connection_id,
        catalog_fingerprint=row.catalog_fingerprint,
    )
    if cached is not None:
        return cached

    loaded = _row_to_loaded_snapshot(row)
    await _cache_loaded_snapshot(loaded)
    return loaded


async def upsert_ready_snapshot(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    catalog: CatalogSnapshot,
    edges: list[JoinEdge],
    inclusion_enabled: bool = False,
    unresolved_structural_count: int = 0,
    compiler_version: str = COMPILER_VERSION,
) -> LoadedJevSnapshot:
    catalog_fingerprint = compute_catalog_fingerprint(catalog)
    catalog_json = json.dumps(catalog_to_dict(catalog), sort_keys=True, separators=(",", ":"))
    edges_json = json.dumps(edges_to_dict(edges), sort_keys=True, separators=(",", ":"))
    built_at = datetime.now(timezone.utc).replace(tzinfo=None)

    row = await get_snapshot_row(
        db,
        company_code=company_code,
        connection_id=connection_id,
    )
    if row is None:
        row = JevSchemaSnapshot(
            company_code=company_code,
            connection_id=connection_id,
        )
        db.add(row)

    row.dialect = catalog.dialect
    row.compiler_version = compiler_version
    row.catalog_fingerprint = catalog_fingerprint
    row.status = "ready"
    row.inclusion_enabled = 1 if inclusion_enabled else 0
    row.table_count = len(catalog.tables)
    row.edge_count = len(edges)
    row.unresolved_structural_count = unresolved_structural_count
    row.catalog_json = catalog_json
    row.edges_json = edges_json
    row.error = None
    row.built_at = built_at

    await db.flush()

    loaded = _row_to_loaded_snapshot(row)
    await _cache_loaded_snapshot(loaded)
    return loaded


async def record_compile_failure(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    error: str,
    dialect: str,
    catalog_fingerprint: str | None = None,
    compiler_version: str = COMPILER_VERSION,
) -> JevSchemaSnapshot:
    """Record a failed compile without discarding an existing ready snapshot payload."""
    row = await get_snapshot_row(
        db,
        company_code=company_code,
        connection_id=connection_id,
    )
    built_at = datetime.now(timezone.utc).replace(tzinfo=None)

    if row is None:
        row = JevSchemaSnapshot(
            company_code=company_code,
            connection_id=connection_id,
            dialect=dialect,
            compiler_version=compiler_version,
            catalog_fingerprint=catalog_fingerprint or "",
            status="failed",
            inclusion_enabled=0,
            table_count=0,
            edge_count=0,
            unresolved_structural_count=0,
            catalog_json=json.dumps(
                catalog_to_dict(CatalogSnapshot(tables={}, dialect=dialect)),
                sort_keys=True,
                separators=(",", ":"),
            ),
            edges_json="[]",
            error=error,
            built_at=built_at,
        )
        db.add(row)
        await db.flush()
        return row

    if row.status == "ready":
        row.error = error
        row.built_at = built_at
        await db.flush()
        return row

    row.dialect = dialect
    row.compiler_version = compiler_version
    if catalog_fingerprint:
        row.catalog_fingerprint = catalog_fingerprint
    row.status = "failed"
    row.error = error
    row.built_at = built_at
    await db.flush()
    return row
