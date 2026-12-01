"""Build planner context from a published MetaKB catalog snapshot."""

from __future__ import annotations

import logging
from typing import Any

from metakb.query.types import PublishedCatalogSnapshot

_log = logging.getLogger("simple_nlsql.mongo.catalog_context")


def catalog_collection_names(snapshot: PublishedCatalogSnapshot | None) -> set[str]:
    if snapshot is None:
        return set()
    names: set[str] = set()
    for table in snapshot.tables:
        name = str(table.name or "").strip()
        if name:
            names.add(name)
    return names


def format_catalog_for_prompt(
    snapshot: PublishedCatalogSnapshot | None,
    *,
    max_collections: int = 40,
    max_fields_per_collection: int = 60,
) -> str:
    if snapshot is None or not snapshot.tables:
        return "No published catalog tables are available."

    lines: list[str] = []
    for table in snapshot.tables[:max_collections]:
        fields = table.fields[:max_fields_per_collection]
        field_bits = [
            f"{field.name} ({field.base_type or field.database_type or 'unknown'})"
            for field in fields
        ]
        lines.append(f"Collection: {table.name}")
        if field_bits:
            lines.append("  Fields: " + ", ".join(field_bits))
        else:
            lines.append("  Fields: (none indexed)")
    if len(snapshot.tables) > max_collections:
        lines.append(f"... and {len(snapshot.tables) - max_collections} more collections")
    return "\n".join(lines)


def effective_tables_from_snapshot(
    snapshot: PublishedCatalogSnapshot | None,
    effective_tables: list[str],
) -> list[str]:
    if effective_tables:
        return effective_tables
    if snapshot is None:
        return []
    return [str(table.name) for table in snapshot.tables if str(table.name or "").strip()]


# ── Jev-Luna schema snapshot (fallback when governed KB is not ready) ─────────


def jev_collection_names(catalog: Any) -> set[str]:
    """Collection names from a ``jev_nlsql.types.CatalogSnapshot``."""
    tables = getattr(catalog, "tables", None)
    if not isinstance(tables, dict):
        return set()
    names: set[str] = set()
    for key, table in tables.items():
        name = str(getattr(table, "name", None) or key or "").strip()
        if name:
            names.add(name)
    return names


def format_jev_schema_for_mongo_prompt(
    catalog: Any,
    *,
    max_collections: int = 40,
    max_fields_per_collection: int = 60,
) -> str:
    """Planner catalog text from Jev-Luna compiled schema (not MetaKB)."""
    tables = getattr(catalog, "tables", None)
    if not isinstance(tables, dict) or not tables:
        return "No Jev-Luna schema collections are available yet."

    lines: list[str] = []
    for table_name in sorted(tables.keys())[:max_collections]:
        table = tables[table_name]
        columns = getattr(table, "columns", None) or {}
        field_bits: list[str] = []
        for col_name in sorted(columns.keys())[:max_fields_per_collection]:
            column = columns[col_name]
            type_family = getattr(column, "type_family", None) or "unknown"
            field_bits.append(f"{col_name} ({type_family})")
        display_name = str(getattr(table, "name", None) or table_name).strip()
        lines.append(f"Collection: {display_name}")
        if field_bits:
            lines.append("  Fields: " + ", ".join(field_bits))
        else:
            lines.append("  Fields: (none indexed)")
    if len(tables) > max_collections:
        lines.append(f"... and {len(tables) - max_collections} more collections")
    return "\n".join(lines)


def jev_catalog_field_count(catalog: Any) -> int:
    tables = getattr(catalog, "tables", None)
    if not isinstance(tables, dict):
        return 0
    total = 0
    for table in tables.values():
        columns = getattr(table, "columns", None) or {}
        if isinstance(columns, dict):
            total += len(columns)
    return total


def jev_catalog_lacks_field_detail(catalog: Any) -> bool:
    """True when JEV snapshot only has collection names (legacy mongo compile bug)."""
    tables = getattr(catalog, "tables", None)
    if not isinstance(tables, dict) or not tables:
        return True
    return jev_catalog_field_count(catalog) == 0


async def resolve_mongo_jev_planner_catalog(
    db: Any,
    *,
    connection: Any,
    company_code: str,
    jev_catalog: Any,
) -> tuple[Any, str]:
    """
    Planner catalog for ``mongo_jev``: use JEV snapshot fields when present.

    When the persisted JEV row was compiled before mongo ``fields`` mapping, rebuild
    from ``TableInfo`` at query time, then fall back to published MetaKB structure.
    """
    catalog = jev_catalog
    conn_id = int(getattr(connection, "id", 0) or 0)
    user_id = int(getattr(connection, "user_id", 0) or 0)

    if jev_catalog_lacks_field_detail(catalog) and db is not None and user_id and conn_id:
        try:
            from jev_nlsql.catalog_adapter import build_catalog_snapshot, connection_dialect
            from services.connection_metadata_service import _load_persisted_connection_table_metadata

            rows = await _load_persisted_connection_table_metadata(
                db,
                user_id=user_id,
                connection_id=conn_id,
            )
            if rows:
                rebuilt = build_catalog_snapshot(
                    rows,
                    dialect=connection_dialect(getattr(connection, "type", None)),
                )
                if not jev_catalog_lacks_field_detail(rebuilt):
                    catalog = rebuilt
                    _log.info(
                        "mongo jev planner catalog rebuilt from TableInfo connection=%s fields=%d",
                        conn_id,
                        jev_catalog_field_count(catalog),
                    )
        except Exception as exc:
            _log.warning(
                "mongo jev TableInfo catalog rebuild failed connection=%s: %s",
                conn_id,
                exc,
            )

    text = format_jev_schema_for_mongo_prompt(catalog)
    if not jev_catalog_lacks_field_detail(catalog):
        return catalog, text

    if db is not None and company_code and conn_id:
        try:
            from metakb.query import resolve_snapshot

            _readiness, snapshot = await resolve_snapshot(
                db,
                company_code=str(company_code),
                connection_id=conn_id,
                effective_tables=[],
            )
            if snapshot is not None and snapshot.tables:
                meta_text = format_catalog_for_prompt(snapshot)
                if "(none indexed)" not in meta_text:
                    _log.info(
                        "mongo jev planner using MetaKB structure fields connection=%s",
                        conn_id,
                    )
                    return catalog, meta_text
        except Exception as exc:
            _log.warning(
                "mongo jev MetaKB structure fallback failed connection=%s: %s",
                conn_id,
                exc,
            )

    return catalog, text
