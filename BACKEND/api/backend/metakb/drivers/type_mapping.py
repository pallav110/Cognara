"""Warehouse database-type to MetaKB base_type mapping."""

from __future__ import annotations

import re

from metakb.storage.identity import normalize_engine

_FALLBACK = "type/*"

_POSTGRES_EXACT = {
    "bigint": "type/BigInteger",
    "bigserial": "type/BigInteger",
    "boolean": "type/Boolean",
    "bool": "type/Boolean",
    "bytea": "type/*",
    "character varying": "type/Text",
    "varchar": "type/Text",
    "character": "type/Text",
    "char": "type/Text",
    "date": "type/Date",
    "double precision": "type/Float",
    "float8": "type/Float",
    "integer": "type/Integer",
    "int4": "type/Integer",
    "json": "type/JSON",
    "jsonb": "type/JSON",
    "numeric": "type/Decimal",
    "decimal": "type/Decimal",
    "real": "type/Float",
    "float4": "type/Float",
    "smallint": "type/Integer",
    "int2": "type/Integer",
    "text": "type/Text",
    "time without time zone": "type/Time",
    "time with time zone": "type/TimeWithTZ",
    "timestamp without time zone": "type/DateTime",
    "timestamp with time zone": "type/DateTimeWithTZ",
    "uuid": "type/UUID",
}

_MYSQL_EXACT = {
    "bigint": "type/BigInteger",
    "bit": "type/Boolean",
    "blob": "type/*",
    "char": "type/Text",
    "date": "type/Date",
    "datetime": "type/DateTime",
    "decimal": "type/Decimal",
    "double": "type/Float",
    "enum": "type/Text",
    "float": "type/Float",
    "int": "type/Integer",
    "integer": "type/Integer",
    "json": "type/JSON",
    "longblob": "type/*",
    "longtext": "type/Text",
    "mediumblob": "type/*",
    "mediumint": "type/Integer",
    "mediumtext": "type/Text",
    "set": "type/*",
    "smallint": "type/Integer",
    "text": "type/Text",
    "time": "type/Time",
    "timestamp": "type/DateTimeWithLocalTZ",
    "tinyblob": "type/*",
    "tinyint": "type/Integer",
    "tinytext": "type/Text",
    "varbinary": "type/*",
    "varchar": "type/Text",
    "year": "type/Integer",
}

_POSTGRES_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"^timestamp", re.I), "type/DateTime"),
    (re.compile(r"^time", re.I), "type/Time"),
    (re.compile(r"^numeric", re.I), "type/Decimal"),
    (re.compile(r"^character varying", re.I), "type/Text"),
    (re.compile(r"^varchar", re.I), "type/Text"),
    (re.compile(r"^int", re.I), "type/Integer"),
]

_MONGO_EXACT = {
    "array": "type/*",
    "bool": "type/Boolean",
    "boolean": "type/Boolean",
    "date": "type/DateTime",
    "datetime": "type/DateTime",
    "double": "type/Float",
    "float": "type/Float",
    "int": "type/Integer",
    "integer": "type/Integer",
    "long": "type/BigInteger",
    "null": "type/*",
    "object": "type/JSON",
    "objectid": "type/Text",
    "string": "type/Text",
    "timestamp": "type/DateTime",
}

_MYSQL_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"^tinyint\(1\)$", re.I), "type/Boolean"),
    (re.compile(r"^varchar", re.I), "type/Text"),
    (re.compile(r"^char", re.I), "type/Text"),
    (re.compile(r"^int", re.I), "type/Integer"),
]


def _normalize_database_type(database_type: str) -> str:
    text = str(database_type or "").strip().lower()
    text = re.sub(r"\s+unsigned$", "", text)
    return text


def map_database_type_to_base_type(engine: str, database_type: str) -> str:
    normalized_engine = normalize_engine(engine)
    normalized_type = _normalize_database_type(database_type)
    if not normalized_type:
        return _FALLBACK

    if normalized_engine == "mongodb":
        if normalized_type in _MONGO_EXACT:
            return _MONGO_EXACT[normalized_type]
        return _FALLBACK

    exact_map = _POSTGRES_EXACT if normalized_engine == "postgresql" else _MYSQL_EXACT
    if normalized_type in exact_map:
        return exact_map[normalized_type]

    patterns = _POSTGRES_PATTERNS if normalized_engine == "postgresql" else _MYSQL_PATTERNS
    for pattern, base_type in patterns:
        if pattern.search(normalized_type):
            return base_type
    return _FALLBACK


def base_types_compatible(previous: str | None, current: str) -> bool:
    if not previous:
        return True
    return str(previous).strip() == str(current).strip()


def resolve_effective_type(
    base_type: str,
    *,
    coercion_strategy: str | None = None,
    existing_effective_type: str | None = None,
    type_changed: bool = False,
) -> str:
    """Return the warehouse effective type for a catalog field.

    Metabase invariant (GHY-3388): without ``coercion_strategy``, ``effective_type``
    must equal ``base_type``. Coercion-aware divergence is preserved only when a
    strategy is set and the base type did not change during reconciliation.
    """
    base = str(base_type or "").strip() or _FALLBACK
    coercion = str(coercion_strategy or "").strip() or None
    if type_changed or not coercion:
        return base
    existing = str(existing_effective_type or "").strip()
    return existing or base
