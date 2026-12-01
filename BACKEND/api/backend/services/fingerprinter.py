"""Column statistical fingerprinting (SEMANTIC_LAYER_IMPROVEMENT_PLAN Phase 2).

Loads pre-computed column fingerprints from the app-MySQL MetaKB catalog
(``metakb_fields.fingerprint_json``, optional ``metakb_field_values.values_json``).
Phase 2 never samples the user warehouse during KB Segment B1.

Mapped fingerprints feed Phase 4 rich-DDL formatting at query time: the SQL
generator sees ``range: 0.99-999.99, avg: 42.5`` or ``distinct: 6, values:
active, cancelled, draft`` for a column instead of guessing.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

MAX_SAMPLE_VALUES = 6
MAX_AVG_VALUE_LENGTH = 40
MAX_SINGLE_VALUE_LENGTH = 120

_NUMERIC_TYPE_KEYS = (
    "type/Number",
    "type/Integer",
    "type/Float",
    "type/BigInteger",
    "type/Decimal",
)
_TEXT_TYPE_KEYS = ("type/Text", "type/String")
_TEMPORAL_TYPE_KEYS = (
    "type/DateTime",
    "type/Date",
    "type/DateTimeWithLocalTZ",
    "type/Time",
)

_METAKB_FINGERPRINT_QUERY = text(
    """
    SELECT
        COALESCE(mt.schema_name, '') AS schema_name,
        mt.name AS table_name,
        mf.name AS column_name,
        mf.fingerprint_json AS fingerprint_json,
        mfv.values_json AS values_json
    FROM metakb_databases md
    INNER JOIN metakb_tables mt ON mt.database_id = md.id
    INNER JOIN metakb_fields mf ON mf.table_id = mt.id
    LEFT JOIN metakb_field_values mfv
        ON mfv.field_id = mf.id
    WHERE md.company_code = :company_code
      AND md.connection_id = :connection_id
      AND md.is_active = 1
      AND mt.active = 1
      AND mf.active = 1
      AND mf.fingerprint_json IS NOT NULL
      AND (
            mf.observed_generation IS NULL
         OR mf.observed_generation = md.completed_generation
      )
    """
)


def _round(value: Optional[float], ndigits: int = 4) -> Optional[float]:
    if value is None:
        return None
    try:
        return round(float(value), ndigits)
    except (TypeError, ValueError):
        return None


def _parse_json_blob(raw: Any) -> Any:
    if raw is None:
        return None
    if isinstance(raw, (dict, list)):
        return raw
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", errors="replace")
    if isinstance(raw, str):
        text_value = raw.strip()
        if not text_value:
            return None
        try:
            return json.loads(text_value)
        except json.JSONDecodeError:
            logger.warning("[fingerprint][metakb] invalid JSON blob: %.120s", text_value)
            return None
    return None


def _typed_section(fingerprint_json: Mapping[str, Any], keys: Sequence[str]) -> Dict[str, Any]:
    type_block = fingerprint_json.get("type")
    if not isinstance(type_block, dict):
        return {}
    for key in keys:
        section = type_block.get(key)
        if isinstance(section, dict):
            return section
    return {}


def _coerce_sample_values(raw: Any) -> List[str]:
    parsed = _parse_json_blob(raw)
    if parsed is None:
        return []
    if isinstance(parsed, list):
        values = [str(v).strip() for v in parsed if v is not None and str(v).strip()]
    elif isinstance(parsed, dict):
        bucket = parsed.get("values") or parsed.get("sample_values") or parsed.get("items")
        if not isinstance(bucket, list):
            return []
        values = [str(v).strip() for v in bucket if v is not None and str(v).strip()]
    else:
        return []
    if not values:
        return []
    if len(values) > MAX_SAMPLE_VALUES:
        return []
    max_len = max(len(v) for v in values)
    avg_len = sum(len(v) for v in values) / len(values)
    if max_len > MAX_SINGLE_VALUE_LENGTH or avg_len > MAX_AVG_VALUE_LENGTH:
        return []
    return values[:MAX_SAMPLE_VALUES]


def map_metakb_fingerprint_json(
    fingerprint_json: Any,
    *,
    sample_values: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Map MetaKB ``fingerprint_json`` into the internal Phase 2 fingerprint shape."""
    parsed = _parse_json_blob(fingerprint_json)
    if not isinstance(parsed, dict):
        return {}

    fingerprint: Dict[str, Any] = {}
    global_block = parsed.get("global")
    if isinstance(global_block, dict):
        distinct = global_block.get("distinct-count")
        if distinct is not None:
            try:
                fingerprint["distinct_count"] = int(distinct)
            except (TypeError, ValueError):
                pass
        nil_raw = global_block.get("nil%")
        if nil_raw is not None:
            try:
                nil_pct = float(nil_raw)
            except (TypeError, ValueError):
                nil_pct = None
            if nil_pct is not None:
                if nil_pct <= 1.0:
                    nil_pct *= 100.0
                rounded = _round(nil_pct, 2)
                if rounded is not None:
                    fingerprint["nil_percent"] = rounded

    numeric = _typed_section(parsed, _NUMERIC_TYPE_KEYS)
    if numeric:
        min_val = numeric.get("min")
        max_val = numeric.get("max")
        avg_val = numeric.get("avg")
        if min_val is not None and max_val is not None:
            fingerprint["numeric_range"] = [_round(min_val), _round(max_val)]
        if avg_val is not None:
            fingerprint["numeric_avg"] = _round(avg_val)

    temporal = _typed_section(parsed, _TEMPORAL_TYPE_KEYS)
    earliest = temporal.get("earliest")
    latest = temporal.get("latest")
    if earliest is not None and latest is not None:
        fingerprint["temporal_range"] = [str(earliest), str(latest)]

    text_block = _typed_section(parsed, _TEXT_TYPE_KEYS)
    if text_block:
        avg_len = text_block.get("average-length")
        if avg_len is not None:
            fingerprint["avg_length"] = _round(avg_len)
        percent_email = text_block.get("percent-email")
        if percent_email is not None:
            fingerprint["percent_email"] = _round(float(percent_email))
        percent_url = text_block.get("percent-url")
        if percent_url is not None:
            fingerprint["percent_url"] = _round(float(percent_url))

    samples = list(sample_values or [])
    if not samples:
        samples = _coerce_sample_values(parsed.get("sample_values"))
    if samples:
        fingerprint["sample_values"] = samples[:MAX_SAMPLE_VALUES]

    return fingerprint


def _table_column_key(table: str, column: str) -> Tuple[str, str]:
    return str(table or "").casefold(), str(column or "").casefold()


async def _load_metakb_fingerprint_rows(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
) -> List[Dict[str, Any]]:
    try:
        result = await db.execute(
            _METAKB_FINGERPRINT_QUERY,
            {"company_code": company_code, "connection_id": connection_id},
        )
    except Exception as exc:  # noqa: BLE001 — catalog may be absent on older DBs
        logger.warning(
            "[fingerprint][metakb] catalog query failed company=%s connection_id=%s: %s",
            company_code,
            connection_id,
            exc,
        )
        return []

    rows: List[Dict[str, Any]] = []
    for row in result.mappings().all():
        rows.append(dict(row))
    logger.info(
        "[fingerprint][metakb] loaded %d catalog field rows company=%s connection_id=%s",
        len(rows),
        company_code,
        connection_id,
    )
    return rows


def _build_metakb_lookup(rows: Sequence[Mapping[str, Any]]) -> Dict[Tuple[str, str], Dict[str, Any]]:
    """Index MetaKB rows by (table, column); prefer blank-schema rows on collision."""
    lookup: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for row in rows:
        table = str(row.get("table_name") or "").strip()
        column = str(row.get("column_name") or "").strip()
        if not table or not column:
            continue
        key = _table_column_key(table, column)
        schema_name = str(row.get("schema_name") or "").strip()
        existing = lookup.get(key)
        if existing is None:
            lookup[key] = dict(row)
            continue
        if not str(existing.get("schema_name") or "").strip() and schema_name:
            continue
        if schema_name and not str(existing.get("schema_name") or "").strip():
            lookup[key] = dict(row)
    return lookup


async def compute_fingerprint(
    db: AsyncSession,
    table: str,
    column: str,
    *,
    company_code: str,
    connection_id: int,
    schema_name: str = "",
    datatype: str = "",
) -> Dict[str, Any]:
    """Load one column fingerprint from MetaKB for ``(table, column)``."""
    rows = await _load_metakb_fingerprint_rows(
        db,
        company_code=company_code,
        connection_id=connection_id,
    )
    lookup = _build_metakb_lookup(rows)
    row = lookup.get(_table_column_key(table, column))
    if not row:
        return {}
    samples = _coerce_sample_values(row.get("values_json"))
    return map_metakb_fingerprint_json(row.get("fingerprint_json"), sample_values=samples)


async def compute_column_fingerprints(
    db: AsyncSession,
    columns: Sequence[Dict[str, Any]],
    *,
    company_code: str,
    connection_id: int,
    stamp: bool = True,
) -> Dict[tuple[str, str], Dict[str, Any]]:
    """Load MetaKB fingerprints for column descriptors.

    Each descriptor must provide ``table`` and ``column``. Returns a dict keyed by
    ``(table.casefold(), column.casefold())``. When ``stamp`` is True and a
    descriptor carries a ``structureddata`` dict, the fingerprint is written to
    ``structureddata["fingerprint"]`` in place.
    """
    descriptors = [c for c in columns if c and isinstance(c, dict)]
    if not descriptors:
        return {}

    rows = await _load_metakb_fingerprint_rows(
        db,
        company_code=company_code,
        connection_id=connection_id,
    )
    if not rows:
        logger.warning(
            "[fingerprint][metakb] no catalog fingerprints company=%s connection_id=%s",
            company_code,
            connection_id,
        )
        return {}

    lookup = _build_metakb_lookup(rows)
    fingerprint_map: Dict[tuple[str, str], Dict[str, Any]] = {}
    matched = 0
    missing = 0

    for col in descriptors:
        table = str(col.get("table") or "").strip()
        column = str(col.get("column") or "").strip()
        if not table or not column:
            continue
        row = lookup.get(_table_column_key(table, column))
        if not row:
            missing += 1
            continue
        samples = _coerce_sample_values(row.get("values_json"))
        fp = map_metakb_fingerprint_json(row.get("fingerprint_json"), sample_values=samples)
        if not fp:
            missing += 1
            continue
        key = _table_column_key(table, column)
        fingerprint_map[key] = fp
        matched += 1
        if stamp:
            sd = col.get("structureddata")
            if isinstance(sd, dict):
                sd["fingerprint"] = fp

    logger.info(
        "[fingerprint][metakb] matched %d/%d requested columns "
        "(missing=%d) company=%s connection_id=%s",
        matched,
        len(descriptors),
        missing,
        company_code,
        connection_id,
    )
    return fingerprint_map
