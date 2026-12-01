"""Infer semantic types from column names (Metabase parity)."""

from __future__ import annotations

import re
from typing import Any

from metakb.analyze.classifiers._type_checks import (
    base_type_matches,
    is_relation_semantic_type,
    is_user_owned_semantic_type,
)

_FLOAT_TYPES = frozenset({"type/Float"})
_INT_TYPES = frozenset({"type/Integer"})
_INT_OR_TEXT_TYPES = frozenset({"type/Integer", "type/Text"})
_TEXT_TYPES = frozenset({"type/Text"})
_TIMESTAMP_TYPES = frozenset({"type/DateTime"})
_TIME_TYPES = frozenset({"type/Time"})
_DATE_TYPES = frozenset({"type/Date"})
_NUMBER_TYPES = frozenset({"type/Number"})
_ANY_TYPES = frozenset({"type/*"})

# Tuples of (pattern, valid base types, semantic type). Order matters.
_NAME_PATTERNS: tuple[tuple[re.Pattern[str], frozenset[str], str], ...] = (
    (re.compile(r"^id$"), _ANY_TYPES, "type/PK"),
    (re.compile(r"^lon$"), _FLOAT_TYPES, "type/Longitude"),
    (re.compile(r"^.*_lon$"), _FLOAT_TYPES, "type/Longitude"),
    (re.compile(r"^.*_lng$"), _FLOAT_TYPES, "type/Longitude"),
    (re.compile(r"^.*_long$"), _FLOAT_TYPES, "type/Longitude"),
    (re.compile(r"^.*_longitude$"), _FLOAT_TYPES, "type/Longitude"),
    (re.compile(r"^lng$"), _FLOAT_TYPES, "type/Longitude"),
    (re.compile(r"^long$"), _FLOAT_TYPES, "type/Longitude"),
    (re.compile(r"^longitude$"), _FLOAT_TYPES, "type/Longitude"),
    (re.compile(r"^lat$"), _FLOAT_TYPES, "type/Latitude"),
    (re.compile(r"^.*_lat$"), _FLOAT_TYPES, "type/Latitude"),
    (re.compile(r"^latitude$"), _FLOAT_TYPES, "type/Latitude"),
    (re.compile(r"^.*_latitude$"), _FLOAT_TYPES, "type/Latitude"),
    (re.compile(r"^.*_type$"), _TEXT_TYPES, "type/Category"),
    (re.compile(r"^.*_url$"), _TEXT_TYPES, "type/URL"),
    (re.compile(r"^city$"), _TEXT_TYPES, "type/City"),
    (re.compile(r"^country"), _TEXT_TYPES, "type/Country"),
    (re.compile(r"_country$"), _TEXT_TYPES, "type/Country"),
    (re.compile(r"^currency$"), _TEXT_TYPES, "type/Category"),
    (re.compile(r"^first(?:_?)name$"), _TEXT_TYPES, "type/Name"),
    (re.compile(r"^full(?:_?)name$"), _TEXT_TYPES, "type/Name"),
    (re.compile(r"^gender$"), _TEXT_TYPES, "type/Category"),
    (re.compile(r"^last(?:_?)name$"), _TEXT_TYPES, "type/Name"),
    (re.compile(r"^name$"), _TEXT_TYPES, "type/Name"),
    (re.compile(r"^postal(?:_?)code$"), _INT_OR_TEXT_TYPES, "type/ZipCode"),
    (re.compile(r"^role$"), _TEXT_TYPES, "type/Category"),
    (re.compile(r"^sex$"), _TEXT_TYPES, "type/Category"),
    (re.compile(r"^status$"), _TEXT_TYPES, "type/Category"),
    (re.compile(r"^type$"), _TEXT_TYPES, "type/Category"),
    (re.compile(r"^url$"), _TEXT_TYPES, "type/URL"),
    (re.compile(r"^zip(?:_?)code$"), _INT_OR_TEXT_TYPES, "type/ZipCode"),
    (re.compile(r"discount"), _NUMBER_TYPES, "type/Discount"),
    (re.compile(r"income"), _NUMBER_TYPES, "type/Income"),
    (re.compile(r"quantity"), _INT_TYPES, "type/Quantity"),
    (re.compile(r"count$"), _INT_TYPES, "type/Quantity"),
    (re.compile(r"number"), _INT_TYPES, "type/Quantity"),
    (re.compile(r"^num_"), _INT_TYPES, "type/Quantity"),
    (re.compile(r"join"), _DATE_TYPES, "type/JoinDate"),
    (re.compile(r"join"), _TIME_TYPES, "type/JoinTime"),
    (re.compile(r"join"), _TIMESTAMP_TYPES, "type/JoinTimestamp"),
    (re.compile(r"create"), _DATE_TYPES, "type/CreationDate"),
    (re.compile(r"create"), _TIME_TYPES, "type/CreationTime"),
    (re.compile(r"create"), _TIMESTAMP_TYPES, "type/CreationTimestamp"),
    (re.compile(r"start"), _DATE_TYPES, "type/CreationDate"),
    (re.compile(r"start"), _TIME_TYPES, "type/CreationTime"),
    (re.compile(r"start"), _TIMESTAMP_TYPES, "type/CreationTimestamp"),
    (re.compile(r"cancel"), _DATE_TYPES, "type/CancelationDate"),
    (re.compile(r"cancel"), _TIME_TYPES, "type/CancelationTime"),
    (re.compile(r"cancel"), _TIMESTAMP_TYPES, "type/CancelationTimestamp"),
    (re.compile(r"delet(?:e|i)"), _DATE_TYPES, "type/DeletionDate"),
    (re.compile(r"delet(?:e|i)"), _TIME_TYPES, "type/DeletionTime"),
    (re.compile(r"delet(?:e|i)"), _TIMESTAMP_TYPES, "type/DeletionTimestamp"),
    (re.compile(r"update"), _DATE_TYPES, "type/UpdatedDate"),
    (re.compile(r"update"), _TIME_TYPES, "type/UpdatedTime"),
    (re.compile(r"update"), _TIMESTAMP_TYPES, "type/UpdatedTimestamp"),
    (re.compile(r"source"), _INT_OR_TEXT_TYPES, "type/Source"),
    (re.compile(r"channel"), _INT_OR_TEXT_TYPES, "type/Source"),
    (re.compile(r"share"), _FLOAT_TYPES, "type/Share"),
    (re.compile(r"percent"), _FLOAT_TYPES, "type/Share"),
    (re.compile(r"rate$"), _FLOAT_TYPES, "type/Share"),
    (re.compile(r"margin"), _NUMBER_TYPES, "type/GrossMargin"),
    (re.compile(r"cost"), _NUMBER_TYPES, "type/Cost"),
    (re.compile(r"duration"), _NUMBER_TYPES, "type/Duration"),
    (re.compile(r"author"), _INT_OR_TEXT_TYPES, "type/Author"),
    (re.compile(r"creator"), _INT_OR_TEXT_TYPES, "type/Author"),
    (re.compile(r"created(?:_?)by"), _INT_OR_TEXT_TYPES, "type/Author"),
    (re.compile(r"owner"), _INT_OR_TEXT_TYPES, "type/Owner"),
    (re.compile(r"company"), _INT_OR_TEXT_TYPES, "type/Company"),
    (re.compile(r"vendor"), _INT_OR_TEXT_TYPES, "type/Company"),
    (re.compile(r"subscription"), _INT_OR_TEXT_TYPES, "type/Subscription"),
    (re.compile(r"score"), _NUMBER_TYPES, "type/Score"),
    (re.compile(r"rating"), _NUMBER_TYPES, "type/Score"),
    (re.compile(r"stars"), _NUMBER_TYPES, "type/Score"),
    (re.compile(r"description"), _TEXT_TYPES, "type/Description"),
    (re.compile(r"title"), _TEXT_TYPES, "type/Title"),
    (re.compile(r"comment"), _TEXT_TYPES, "type/Comment"),
    (re.compile(r"birthda(?:te|y)"), _DATE_TYPES, "type/Birthdate"),
    (re.compile(r"birthda(?:te|y)"), _TIMESTAMP_TYPES, "type/Birthdate"),
    (re.compile(r"(?:te|y)(?:_?)of(?:_?)birth"), _DATE_TYPES, "type/Birthdate"),
    (re.compile(r"(?:te|y)(?:_?)of(?:_?)birth"), _TIMESTAMP_TYPES, "type/Birthdate"),
)


def semantic_type_for_name_and_base_type(field_name: str, base_type: str) -> str | None:
    """Return a semantic type when the field name and base type match a known pattern."""
    field_name = str(field_name or "").strip().lower()
    base_type = str(base_type or "").strip()
    if not field_name or not base_type:
        return None
    for pattern, valid_base_types, semantic_type in _NAME_PATTERNS:
        if base_type_matches(base_type, valid_base_types) and pattern.search(field_name):
            return semantic_type
    return None


def infer_semantic_type_by_name(field: Any) -> str | None:
    """Infer semantic type from field name and base type."""
    if is_user_owned_semantic_type(field):
        return None
    semantic_type = str(getattr(field, "semantic_type", None) or "").strip() or None
    if is_relation_semantic_type(semantic_type):
        return None
    name = str(getattr(field, "name", "") or "").strip()
    if not name:
        return None
    return semantic_type_for_name_and_base_type(name, str(getattr(field, "base_type", "") or ""))


def infer_semantic_type_by_name_classifier(
    field: Any,
    _fingerprint: dict[str, Any] | None,
) -> str | None:
    """Classifier entrypoint: return semantic type to set, or None."""
    return infer_semantic_type_by_name(field)
