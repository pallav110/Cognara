"""Dialect-aware identifier quoting for warehouse SQL."""

from __future__ import annotations

import re


def quote_identifier(engine: str, identifier: str) -> str:
    name = str(identifier or "")
    normalized = engine.strip().lower()
    if normalized == "postgresql":
        return _quote_postgres_identifier(name)
    if normalized == "mysql":
        return _quote_mysql_identifier(name)
    raise ValueError(f"Unsupported engine for identifier quoting: {engine}")


def _quote_postgres_identifier(identifier: str) -> str:
    escaped = identifier.replace('"', '""')
    return f'"{escaped}"'


def _quote_mysql_identifier(identifier: str) -> str:
    escaped = identifier.replace("`", "``")
    return f"`{escaped}`"


def normalize_schema_name(schema_name: str | None) -> str:
    return str(schema_name or "").strip()


def normalize_table_identity(schema_name: str | None, table_name: str) -> tuple[str, str]:
    return normalize_schema_name(schema_name), str(table_name or "").strip()


def normalize_field_identity(
    schema_name: str | None,
    table_name: str,
    field_name: str,
) -> tuple[str, str, str]:
    schema, table = normalize_table_identity(schema_name, table_name)
    return schema, table, str(field_name or "").strip()


_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*$")


def is_simple_identifier(name: str) -> bool:
    return bool(_IDENT_RE.match(str(name or "")))
