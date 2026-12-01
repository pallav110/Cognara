"""Sample MongoDB documents and infer flat field paths (Metabase-style)."""

from __future__ import annotations

from typing import Any, Dict, Iterator, Set, Tuple

from metakb.constants import (
    MONGO_MAX_LEAF_FIELDS_PER_COLLECTION,
    MONGO_MAX_NESTING_DEPTH,
    MONGO_SAMPLE_DOCS_PER_SIDE,
    MONGO_SYSTEM_COLLECTION_PREFIXES,
)

FieldTypeMap = Dict[str, Set[str]]


def mongo_type_name(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, str):
        return "string"
    if isinstance(value, dict):
        return "object"
    if isinstance(value, list):
        return "array"
    return type(value).__name__.lower()


def flatten_mongo_fields(
    value: Any,
    prefix: str,
    acc: FieldTypeMap,
    *,
    depth: int = 0,
    max_depth: int = MONGO_MAX_NESTING_DEPTH,
) -> None:
    if depth > max_depth:
        return
    if prefix:
        acc.setdefault(prefix, set()).add(mongo_type_name(value))
    elif not isinstance(value, dict):
        acc.setdefault("_root", set()).add(mongo_type_name(value))

    if len(acc) > MONGO_MAX_LEAF_FIELDS_PER_COLLECTION:
        return

    if isinstance(value, dict):
        for key, nested_value in value.items():
            if not key or str(key).startswith("$"):
                continue
            next_prefix = f"{prefix}.{key}" if prefix else str(key)
            flatten_mongo_fields(
                nested_value,
                next_prefix,
                acc,
                depth=depth + 1,
                max_depth=max_depth,
            )
    elif isinstance(value, list):
        for nested_value in value[:5]:
            next_prefix = f"{prefix}[]" if prefix else "[]"
            flatten_mongo_fields(
                nested_value,
                next_prefix,
                acc,
                depth=depth + 1,
                max_depth=max_depth,
            )


def is_system_collection(name: str) -> bool:
    lowered = str(name or "").strip().lower()
    if not lowered:
        return True
    return any(lowered.startswith(prefix) for prefix in MONGO_SYSTEM_COLLECTION_PREFIXES)


def list_authorized_collection_names(db: Any) -> list[str]:
    """List collections the current Mongo user is allowed to see.

    Restricted roles often lack `listCollections` on the database. Mongo accepts
    `authorizedCollections=true` + `nameOnly=true` without that privilege.
    Atlas / atlasAdmin can do the opposite: reject that flag with Unauthorized
    while plain listCollections (what mongosh getCollectionNames uses) works.
    """
    try:
        names = db.list_collection_names(authorizedCollections=True)
    except TypeError:
        names = db.list_collection_names()
    except Exception:
        names = db.list_collection_names()
    return [str(name) for name in (names or []) if str(name)]


def sample_collection_field_map(
    collection: Any,
    *,
    per_side: int = MONGO_SAMPLE_DOCS_PER_SIDE,
) -> FieldTypeMap:
    field_map: FieldTypeMap = {}
    try:
        head = list(collection.find({}, limit=per_side))
    except Exception:
        head = []
    for doc in head:
        flatten_mongo_fields(doc, "", field_map)

    if len(field_map) >= MONGO_MAX_LEAF_FIELDS_PER_COLLECTION:
        return field_map

    try:
        total = collection.estimated_document_count()
    except Exception:
        total = 0

    if total > per_side:
        try:
            tail = list(collection.find({}, skip=max(0, int(total) - per_side), limit=per_side))
        except Exception:
            tail = []
        for doc in tail:
            flatten_mongo_fields(doc, "", field_map)
            if len(field_map) >= MONGO_MAX_LEAF_FIELDS_PER_COLLECTION:
                break

    return field_map


def iter_inferred_fields(
    field_map: FieldTypeMap,
    *,
    schema_name: str,
    table_name: str,
    max_fields: int,
) -> Iterator[Tuple[str, str, int]]:
    """Yield (field_name, database_type, position) sorted by name."""
    position = 0
    for field_name in sorted(field_map.keys()):
        if position >= max_fields:
            break
        types = field_map[field_name]
        database_type = sorted(types)[0] if types else "unknown"
        yield field_name, database_type, position
        position += 1
