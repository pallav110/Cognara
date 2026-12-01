"""Bridge Mongo schema_info.fields into KB Stage-1 columns shape.

Mongo metadata stores sampled leaf fields under ``fields`` (name + types).
Governed KB Stage 1 / SchemaCatalog expect SQL-shaped ``columns`` rows.
"""

from __future__ import annotations

from typing import Any


def _mongo_type_to_sqlish(types: list[Any] | None) -> str:
    normalized = [str(t or "").strip().lower() for t in (types or []) if str(t or "").strip()]
    if not normalized:
        return "VARCHAR(255)"
    primary = normalized[0]
    mapping = {
        "objectid": "VARCHAR(24)",
        "string": "VARCHAR(255)",
        "str": "VARCHAR(255)",
        "int": "BIGINT",
        "integer": "BIGINT",
        "long": "BIGINT",
        "double": "DOUBLE",
        "float": "DOUBLE",
        "decimal": "DECIMAL(18,4)",
        "number": "DOUBLE",
        "bool": "BOOLEAN",
        "boolean": "BOOLEAN",
        "date": "DATETIME",
        "datetime": "DATETIME",
        "timestamp": "DATETIME",
        "array": "JSON",
        "list": "JSON",
        "object": "JSON",
        "dict": "JSON",
        "null": "VARCHAR(255)",
    }
    return mapping.get(primary, "VARCHAR(255)")


def field_to_column(field: dict[str, Any], *, table_name: str = "") -> dict[str, Any] | None:
    """Convert one Mongo field dict into a Stage-1 column row."""
    if not isinstance(field, dict):
        return None
    name = str(field.get("name") or field.get("column_name") or "").strip()
    if not name:
        return None
    types = field.get("types")
    if not isinstance(types, list):
        types = [field.get("type") or field.get("data_type")] if (
            field.get("type") or field.get("data_type")
        ) else []
    data_type = str(field.get("type") or field.get("data_type") or "").strip() or _mongo_type_to_sqlish(types)
    is_pk = name == "_id" or bool(
        field.get("is_primary")
        or field.get("is_primary_key")
        or field.get("primary_key")
        or field.get("pk")
    )
    return {
        "name": name,
        "column_name": name,
        "type": data_type,
        "data_type": data_type,
        "nullable": bool(field.get("nullable", name != "_id")),
        "is_primary": is_pk,
        "is_primary_key": is_pk,
        "comment": field.get("comment") or (
            f"Mongo field types: {', '.join(str(t) for t in types)}" if types else None
        ),
        "table": table_name or None,
        "source": "mongodb_field_bridge",
    }


def bridge_schema_info_fields_to_columns(schema_info: dict[str, Any] | None) -> dict[str, Any]:
    """Return schema_info with ``columns`` populated from ``fields`` when needed."""
    info = dict(schema_info or {}) if isinstance(schema_info, dict) else {}
    columns = info.get("columns")
    if isinstance(columns, list) and columns:
        return info

    fields = info.get("fields") or []
    table_name = str(info.get("table_name") or "")
    bridged: list[dict[str, Any]] = []
    if isinstance(fields, list):
        for field in fields:
            col = field_to_column(field if isinstance(field, dict) else {}, table_name=table_name)
            if col:
                bridged.append(col)

    info["columns"] = bridged
    if "primary_key" not in info or not info.get("primary_key"):
        pks = [c["name"] for c in bridged if c.get("is_primary_key")]
        if pks:
            info["primary_key"] = pks
    if "foreign_keys" not in info:
        info["foreign_keys"] = []
    if "keys" not in info:
        info["keys"] = []
    return info


def bridge_table_entry_for_snapshot(
    table_name: str,
    schema_info: dict[str, Any] | None,
    *,
    description: str = "",
) -> dict[str, Any]:
    """Build one ``tables[name]`` snapshot entry for governed KB create-run."""
    bridged = bridge_schema_info_fields_to_columns(schema_info)
    cols = bridged.get("columns") if isinstance(bridged.get("columns"), list) else []
    primary_key = list(bridged.get("primary_key") or [])
    if not primary_key:
        for col in cols:
            if isinstance(col, dict) and (
                col.get("is_primary") or col.get("is_primary_key") or col.get("name") == "_id"
            ):
                name = col.get("name") or col.get("column_name")
                if name and name not in primary_key:
                    primary_key.append(name)
    return {
        "columns": cols,
        "comment": bridged.get("table_comment") or description or "",
        "primary_key": primary_key,
        "foreign_keys": list(bridged.get("foreign_keys") or []),
        "entity_type": "collection",
        "source_type": "mongodb",
    }


def ensure_snapshot_columns(snapshot: dict[str, Any] | None) -> dict[str, Any]:
    """Idempotently bridge every table in a Stage-1 snapshot (fields → columns)."""
    data = dict(snapshot or {}) if isinstance(snapshot, dict) else {}
    tables = data.get("tables")
    if not isinstance(tables, dict):
        return data
    dialect = str(data.get("dialect") or "").lower()
    out_tables: dict[str, Any] = {}
    for name, info in tables.items():
        if not isinstance(info, dict):
            out_tables[name] = info
            continue
        cols = info.get("columns")
        fields = info.get("fields")
        if isinstance(cols, list) and cols:
            out_tables[name] = info
            continue
        if dialect == "mongodb" or (isinstance(fields, list) and fields):
            merged = {**info, "table_name": name, "fields": fields or []}
            entry = bridge_table_entry_for_snapshot(name, merged, description=str(info.get("comment") or ""))
            out_tables[name] = {**info, **entry}
        else:
            out_tables[name] = info
    data["tables"] = out_tables
    if dialect == "mongodb" and "foreign_keys" not in data:
        data["foreign_keys"] = []
    return data
