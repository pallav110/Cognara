"""Trusted relational fallback for query-time live schema introspection."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from sqlalchemy import select

from config.database import db_manager
from knowledge_base.governance.constants import WorkflowState
from knowledge_base.governance.schema_catalog import SchemaCatalog
from nlsql.commitment.identity import catalog_ident, match_ident


@dataclass(frozen=True)
class CatalogFallback:
    source: str = "none"
    schema_fingerprint: str = ""
    graph_version: str = ""
    run_id: str = ""
    live_slice: dict[str, Any] = field(
        default_factory=lambda: {"columns": {}, "pks": {}, "unique": {}, "fks": []}
    )
    reason: str = ""

    @property
    def usable(self) -> bool:
        return bool(self.live_slice.get("columns"))


async def load_published_catalog_fallback(
    *,
    company_code: str,
    connection_id: int,
    tables: Sequence[str],
    available_tables: Sequence[str],
    expected_schema_fingerprint: str = "",
) -> CatalogFallback:
    """Load the latest completed KB snapshot for the same tenant/connection.

    The snapshot is accepted only for tables still exposed by the current
    connection's usable-table list. When the caller knows the current schema
    fingerprint, it must match exactly.
    """
    if not company_code or not connection_id or not tables:
        return CatalogFallback(reason="missing_scope")

    available_matches: list[str] = []
    for table in tables:
        matched = match_ident(table, available_tables)
        if matched is None:
            return CatalogFallback(reason=f"table_not_currently_available:{table}")
        available_matches.append(matched)

    if db_manager.SessionLocal is None:
        await db_manager.initialize_connection()

    from models import KBPipelineRun

    async with db_manager.SessionLocal() as db:
        result = await db.execute(
            select(KBPipelineRun)
            .where(
                KBPipelineRun.company_code == company_code,
                KBPipelineRun.connection_id == connection_id,
                KBPipelineRun.workflow_state == WorkflowState.COMPLETED.value,
            )
            .order_by(
                KBPipelineRun.completed_at.desc(),
                KBPipelineRun.created_at.desc(),
                KBPipelineRun.id.desc(),
            )
            .limit(1)
        )
        run = result.scalar_one_or_none()

    if run is None:
        return CatalogFallback(reason="no_completed_published_snapshot")
    fingerprint = str(run.schema_fingerprint or "")
    if not fingerprint:
        return CatalogFallback(reason="published_snapshot_missing_fingerprint")
    if expected_schema_fingerprint and fingerprint != expected_schema_fingerprint:
        return CatalogFallback(
            schema_fingerprint=fingerprint,
            run_id=str(run.run_id or ""),
            reason="published_snapshot_fingerprint_mismatch",
        )

    catalog = SchemaCatalog.from_snapshot(run.schema_snapshot_json)
    slice_ = catalog_to_live_slice(catalog, available_matches)
    missing = [table for table in tables if catalog_ident(table) not in {
        catalog_ident(name) for name in slice_["columns"]
    }]
    if missing:
        return CatalogFallback(
            schema_fingerprint=fingerprint,
            graph_version=str(run.graph_version or ""),
            run_id=str(run.run_id or ""),
            reason=f"published_snapshot_missing_tables:{','.join(missing)}",
        )

    return CatalogFallback(
        source="published_snapshot",
        schema_fingerprint=fingerprint,
        graph_version=str(run.graph_version or ""),
        run_id=str(run.run_id or ""),
        live_slice=slice_,
        reason="live_catalog_unavailable",
    )


def catalog_to_live_slice(
    catalog: SchemaCatalog,
    tables: Sequence[str],
) -> dict[str, Any]:
    """Project a governed snapshot catalog into the live-slice shape."""
    columns: dict[str, list[dict[str, Any]]] = {}
    pks: dict[str, list[str]] = {}
    unique: dict[str, list[list[str]]] = {}
    selected = {catalog_ident(table) for table in tables}

    for requested in tables:
        table = catalog.get_table(requested)
        if table is None or not table.columns:
            continue
        columns[table.name] = [
            {
                "name": column.name,
                "type": column.data_type,
                "nullable": column.nullable,
                "is_primary_key": column.is_primary_key,
                "is_unique": column.is_unique,
                "comment": column.comment,
                "object_type": "BASE TABLE",
                "table_comment": table.comment,
            }
            for column in table.columns.values()
        ]
        primary_key = [
            column.name for column in table.columns.values() if column.is_primary_key
        ]
        if primary_key:
            pks[table.name] = primary_key
        unique_columns = [
            [column.name]
            for column in table.columns.values()
            if column.is_unique and not column.is_primary_key
        ]
        if unique_columns:
            unique[table.name] = unique_columns

    fks = [
        fk.model_dump()
        for fk in catalog.foreign_keys
        if catalog_ident(fk.left_table) in selected
        and catalog_ident(fk.right_table) in selected
    ]
    return {"columns": columns, "pks": pks, "unique": unique, "fks": fks}


def merge_catalog_slices(
    live: Mapping[str, Any],
    fallback: Mapping[str, Any],
) -> dict[str, Any]:
    """Fill only missing live tables; live metadata always remains authoritative."""
    merged = {
        "columns": dict(live.get("columns") or {}),
        "pks": dict(live.get("pks") or {}),
        "unique": dict(live.get("unique") or {}),
        "fks": list(live.get("fks") or []),
    }
    present = {catalog_ident(name) for name in merged["columns"]}
    for table_name, rows in (fallback.get("columns") or {}).items():
        if catalog_ident(table_name) not in present:
            merged["columns"][table_name] = rows
            if table_name in (fallback.get("pks") or {}):
                merged["pks"][table_name] = fallback["pks"][table_name]
            if table_name in (fallback.get("unique") or {}):
                merged["unique"][table_name] = fallback["unique"][table_name]
    known_fks = {
        (
            catalog_ident(item.get("left_table")),
            tuple(item.get("left_columns") or []),
            catalog_ident(item.get("right_table")),
            tuple(item.get("right_columns") or []),
        )
        for item in merged["fks"]
        if isinstance(item, Mapping)
    }
    for item in fallback.get("fks") or []:
        if not isinstance(item, Mapping):
            continue
        key = (
            catalog_ident(item.get("left_table")),
            tuple(item.get("left_columns") or []),
            catalog_ident(item.get("right_table")),
            tuple(item.get("right_columns") or []),
        )
        if key not in known_fks:
            merged["fks"].append(dict(item))
            known_fks.add(key)
    return merged


__all__ = [
    "CatalogFallback",
    "catalog_to_live_slice",
    "load_published_catalog_fallback",
    "merge_catalog_slices",
]
