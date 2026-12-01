"""Driver-specific distinct-batch SQL and warehouse execution."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterator, Sequence

from sqlalchemy import text

from metakb.constants import DISTINCT_BATCH_SIZE, DISTINCT_LIMIT
from metakb.drivers.identifiers import quote_identifier
from metakb.field_values.decoding import decode_distinct_value
from metakb.storage.identity import normalize_engine


@dataclass(frozen=True, slots=True)
class DistinctBatchField:
    field_id: int
    name: str
    base_type: str


@dataclass(frozen=True, slots=True)
class DistinctBatchFieldResult:
    values: tuple[Any, ...]
    raw_count: int


def cast_to_text_expression(engine: str, column_name: str) -> str:
    column = quote_identifier(engine, column_name)
    normalized = normalize_engine(engine)
    if normalized == "postgresql":
        return f"CAST({column} AS text)"
    if normalized == "mysql":
        return f"CAST({column} AS CHAR)"
    raise ValueError(f"Unsupported engine for FieldValues distinct batch: {engine}")


def build_distinct_arm_sql(
    engine: str,
    *,
    schema_name: str,
    table_name: str,
    field: DistinctBatchField,
    arm_index: int,
    distinct_limit: int = DISTINCT_LIMIT,
) -> str:
    """Build one parenthesized UNION arm for a single field."""
    cast_expr = cast_to_text_expression(engine, field.name)
    schema_q = quote_identifier(engine, schema_name)
    table_q = quote_identifier(engine, table_name)
    limit = int(distinct_limit)
    idx = int(arm_index)
    return (
        "SELECT *\n"
        "FROM (\n"
        f"  SELECT\n"
        f"    {idx} AS field_idx,\n"
        f"    {cast_expr} AS value_out\n"
        f"  FROM {schema_q}.{table_q}\n"
        f"  GROUP BY {cast_expr}\n"
        f"  LIMIT {limit}\n"
        ") AS _arm"
    )


def build_distinct_batch_sql(
    engine: str,
    *,
    schema_name: str,
    table_name: str,
    fields: Sequence[DistinctBatchField],
    distinct_limit: int = DISTINCT_LIMIT,
) -> str:
    """Build a single-field query or a UNION ALL batch query."""
    if not fields:
        raise ValueError("At least one field is required for distinct batch SQL")

    arms = [
        build_distinct_arm_sql(
            engine,
            schema_name=schema_name,
            table_name=table_name,
            field=field,
            arm_index=index,
            distinct_limit=distinct_limit,
        )
        for index, field in enumerate(fields)
    ]
    if len(arms) == 1:
        return arms[0]
    return "\nUNION ALL\n".join(arms)


def chunk_distinct_batch_fields(
    fields: Sequence[DistinctBatchField],
    *,
    batch_size: int = DISTINCT_BATCH_SIZE,
) -> list[tuple[DistinctBatchField, ...]]:
    size = max(1, int(batch_size))
    ordered = tuple(fields)
    return [ordered[index : index + size] for index in range(0, len(ordered), size)]


def _row_mapping(row: Any) -> dict[str, Any]:
    if hasattr(row, "_mapping"):
        return dict(row._mapping)
    if isinstance(row, dict):
        return row
    return {
        "field_idx": row[0],
        "value_out": row[1],
    }


def _decode_arm_index(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        return int(value)
    text = str(value).strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        return None


def group_distinct_batch_rows(
    rows: Sequence[Any],
    fields: Sequence[DistinctBatchField],
) -> dict[int, DistinctBatchFieldResult]:
    """Group decoded warehouse rows by field ID."""
    by_index = {index: field for index, field in enumerate(fields)}
    results: dict[int, dict[str, Any]] = {
        int(field.field_id): {"values": [], "raw_count": 0}
        for field in fields
    }

    for row in rows:
        mapping = _row_mapping(row)
        arm_index = _decode_arm_index(mapping.get("field_idx"))
        if arm_index is None or arm_index not in by_index:
            continue

        field = by_index[arm_index]
        decoded = decode_distinct_value(field.base_type, mapping.get("value_out"))
        bucket = results[int(field.field_id)]
        bucket["values"].append(decoded)
        bucket["raw_count"] = int(bucket["raw_count"]) + 1

    return {
        field_id: DistinctBatchFieldResult(
            values=tuple(bucket["values"]),
            raw_count=int(bucket["raw_count"]),
        )
        for field_id, bucket in results.items()
    }


def run_distinct_batch(
    conn: Any,
    engine: str,
    *,
    schema_name: str,
    table_name: str,
    fields: Sequence[DistinctBatchField],
    distinct_limit: int = DISTINCT_LIMIT,
) -> dict[int, DistinctBatchFieldResult]:
    """Execute one distinct-batch query for fields from a single table."""
    if not fields:
        return {}

    sql = build_distinct_batch_sql(
        engine,
        schema_name=schema_name,
        table_name=table_name,
        fields=fields,
        distinct_limit=distinct_limit,
    )
    result = conn.execute(text(sql))
    rows = list(result)
    return group_distinct_batch_rows(rows, fields)


def iter_distinct_batch_results(
    conn: Any,
    engine: str,
    *,
    schema_name: str,
    table_name: str,
    fields: Sequence[DistinctBatchField],
    batch_size: int = DISTINCT_BATCH_SIZE,
    distinct_limit: int = DISTINCT_LIMIT,
) -> Iterator[dict[int, DistinctBatchFieldResult]]:
    """Execute distinct-batch queries in bounded field batches."""
    for batch in chunk_distinct_batch_fields(fields, batch_size=batch_size):
        yield run_distinct_batch(
            conn,
            engine,
            schema_name=schema_name,
            table_name=table_name,
            fields=batch,
            distinct_limit=distinct_limit,
        )
