"""Dialect-specific warehouse sampling SQL for analyze fingerprinting."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from typing import Any

from sqlalchemy import text

from metakb.constants import MAX_SAMPLE_ROWS, TEXT_TRUNCATION_LENGTH
from metakb.drivers.base import SampleField
from metakb.drivers.identifiers import quote_identifier
from metakb.storage.identity import normalize_engine

TEXT_BASE_TYPE = "type/Text"


def resolved_value_type(base_type: str, effective_type: str | None = None) -> str:
    return str(effective_type or base_type or "").strip()


def should_truncate_text_field(base_type: str, effective_type: str | None = None) -> bool:
    """Match Metabase: truncate only exact :type/Text, not derived text types."""
    return resolved_value_type(base_type, effective_type) == TEXT_BASE_TYPE


def sample_field_from_catalog_field(field: Any) -> SampleField:
    return SampleField(
        name=str(getattr(field, "name", "") or ""),
        base_type=str(getattr(field, "base_type", "") or ""),
        effective_type=getattr(field, "effective_type", None),
    )


def build_table_sample_sql(
    engine: str,
    *,
    schema_name: str,
    table_name: str,
    fields: Sequence[SampleField],
    max_rows: int = MAX_SAMPLE_ROWS,
    text_truncation_length: int = TEXT_TRUNCATION_LENGTH,
) -> str:
    normalized = normalize_engine(engine)
    if normalized == "postgresql":
        return _build_postgres_table_sample_sql(
            schema_name=schema_name,
            table_name=table_name,
            fields=fields,
            max_rows=max_rows,
            text_truncation_length=text_truncation_length,
        )
    if normalized == "mysql":
        return _build_mysql_table_sample_sql(
            schema_name=schema_name,
            table_name=table_name,
            fields=fields,
            max_rows=max_rows,
            text_truncation_length=text_truncation_length,
        )
    raise ValueError(f"Unsupported engine for table sampling: {engine}")


def _select_expression(
    engine: str,
    field: SampleField,
    *,
    text_truncation_length: int,
) -> str:
    column = quote_identifier(engine, field.name)
    if should_truncate_text_field(field.base_type, field.effective_type):
        limit = int(text_truncation_length)
        if normalize_engine(engine) == "postgresql":
            return f"LEFT({column}::text, {limit}) AS {column}"
        return f"LEFT({column}, {limit}) AS {column}"
    return column


def _build_postgres_table_sample_sql(
    *,
    schema_name: str,
    table_name: str,
    fields: Sequence[SampleField],
    max_rows: int,
    text_truncation_length: int,
) -> str:
    engine = "postgresql"
    schema_q = quote_identifier(engine, schema_name)
    table_q = quote_identifier(engine, table_name)
    select_parts = [
        _select_expression(
            engine,
            field,
            text_truncation_length=text_truncation_length,
        )
        for field in fields
    ]
    columns_sql = ",\n    ".join(select_parts)
    return (
        f"SELECT\n    {columns_sql}\n"
        f"FROM {schema_q}.{table_q}\n"
        f"LIMIT {int(max_rows)}"
    )


def _build_mysql_table_sample_sql(
    *,
    schema_name: str,
    table_name: str,
    fields: Sequence[SampleField],
    max_rows: int,
    text_truncation_length: int,
) -> str:
    engine = "mysql"
    schema_q = quote_identifier(engine, schema_name)
    table_q = quote_identifier(engine, table_name)
    select_parts = [
        _select_expression(
            engine,
            field,
            text_truncation_length=text_truncation_length,
        )
        for field in fields
    ]
    columns_sql = ",\n    ".join(select_parts)
    return (
        f"SELECT\n    {columns_sql}\n"
        f"FROM {schema_q}.{table_q}\n"
        f"LIMIT {int(max_rows)}"
    )


def _row_to_sample_dict(row: Any, field_names: Sequence[str]) -> dict[str, Any]:
    if hasattr(row, "_mapping"):
        mapping = row._mapping
        return {name: mapping[name] for name in field_names}
    if isinstance(row, dict):
        return {name: row[name] for name in field_names}
    return {name: row[index] for index, name in enumerate(field_names)}


def iter_table_sample_rows(
    engine: str,
    conn: Any,
    *,
    schema_name: str,
    table_name: str,
    fields: Sequence[SampleField],
    max_rows: int = MAX_SAMPLE_ROWS,
    text_truncation_length: int = TEXT_TRUNCATION_LENGTH,
) -> Iterator[dict[str, Any]]:
    if not fields:
        return iter(())

    field_names = [field.name for field in fields]
    sql = build_table_sample_sql(
        engine,
        schema_name=schema_name,
        table_name=table_name,
        fields=fields,
        max_rows=max_rows,
        text_truncation_length=text_truncation_length,
    )
    result = conn.execution_options(stream_results=True).execute(text(sql))
    emitted = 0
    for row in result:
        if emitted >= max_rows:
            break
        yield _row_to_sample_dict(row, field_names)
        emitted += 1
