"""Metabase hierarchical base-type relationships for fingerprint versioning."""

from __future__ import annotations

from functools import lru_cache
from typing import Iterable

# Multi-parent edges ported from metabase.types.core (subset used by analyze).
_TYPE_PARENTS: dict[str, tuple[str, ...]] = {
    "type/Number": ("type/*",),
    "type/Integer": ("type/Number",),
    "type/BigInteger": ("type/Integer",),
    "type/Float": ("type/Number",),
    "type/Decimal": ("type/Float",),
    "type/Boolean": ("type/*",),
    "type/Share": ("type/Float",),
    "type/Percentage": ("type/Decimal",),
    "type/Currency": ("type/Decimal",),
    "type/Income": ("type/Currency",),
    "type/Discount": ("type/Currency",),
    "type/Price": ("type/Currency",),
    "type/GrossMargin": ("type/Currency",),
    "type/Cost": ("type/Currency",),
    "type/Coordinate": ("type/Float",),
    "type/Latitude": ("type/Coordinate",),
    "type/Longitude": ("type/Coordinate",),
    "type/Score": ("type/Number",),
    "type/Duration": ("type/Number",),
    "type/Text": ("type/*",),
    "type/UUID": ("type/Text",),
    "type/URL": ("type/Text",),
    "type/ImageURL": ("type/URL",),
    "type/AvatarURL": ("type/ImageURL",),
    "type/Email": ("type/Text",),
    "type/City": ("type/Text",),
    "type/State": ("type/Text",),
    "type/Country": ("type/Text",),
    "type/User": ("type/*",),
    "type/Author": ("type/User",),
    "type/Name": ("type/Text",),
    "type/Title": ("type/Text",),
    "type/Description": ("type/Text",),
    "type/Comment": ("type/Text",),
    "type/MySQLEnum": ("type/Text",),
    "type/OracleCLOB": ("type/Text",),
    "type/Temporal": ("type/*",),
    "type/HasDate": ("type/Temporal",),
    "type/HasTime": ("type/Temporal",),
    "type/Date": ("type/HasDate",),
    "type/Time": ("type/HasTime",),
    "type/TimeWithTZ": ("type/Time",),
    "type/TimeWithLocalTZ": ("type/TimeWithTZ",),
    "type/DateTime": ("type/HasDate", "type/HasTime"),
    "type/DateTimeWithTZ": ("type/DateTime",),
    "type/DateTimeWithLocalTZ": ("type/DateTimeWithTZ",),
    "type/Instant": ("type/DateTimeWithLocalTZ",),
    "type/CreationTimestamp": ("type/DateTime",),
    "type/UpdatedTimestamp": ("type/DateTime",),
    "type/Birthdate": ("type/Date",),
    "type/Interval": ("type/Temporal",),
    "type/Collection": ("type/*",),
    "type/Structured": ("type/*",),
    "type/Dictionary": ("type/Collection",),
    "type/Array": ("type/Collection",),
    "type/JSON": ("type/Structured", "type/Collection"),
    "type/XML": ("type/Structured", "type/Collection"),
    "type/SerializedJSON": ("type/Structured",),
    "type/Large": ("type/*",),
    "type/field-values-unsupported": ("type/*",),
    "type/fingerprint-unsupported": ("type/*",),
    "type/TextLike": ("type/*",),
    "type/MongoBinData": ("type/TextLike", "type/fingerprint-unsupported"),
    "type/IPAddress": ("type/TextLike",),
}

_KNOWN_TYPES: frozenset[str] = frozenset(_TYPE_PARENTS) | frozenset(
    {
        "type/*",
        "type/Number",
        "type/Text",
        "type/DateTime",
        "type/Float",
        "type/Decimal",
        "type/URL",
        "type/ImageURL",
        "type/AvatarURL",
        "type/City",
        "type/Coordinate",
        "type/JSON",
        "type/Structured",
    }
)


def is_type_descendant(child: str, ancestor: str) -> bool:
    """Return True when ``child`` derives from ``ancestor`` in the Metabase type hierarchy."""
    child = str(child or "").strip()
    ancestor = str(ancestor or "").strip()
    if not child or not ancestor:
        return False
    if child == ancestor:
        return True
    for parent in _TYPE_PARENTS.get(child, ()):
        if is_type_descendant(parent, ancestor):
            return True
    return False


@lru_cache(maxsize=None)
def expand_types_with_descendants(root_types: tuple[str, ...]) -> frozenset[str]:
    """Expand each root type to include itself and all descendant types."""
    expanded: set[str] = set()
    for root in root_types:
        root = str(root or "").strip()
        if not root:
            continue
        expanded.add(root)
        for candidate in _KNOWN_TYPES:
            if is_type_descendant(candidate, root):
                expanded.add(candidate)
    return frozenset(expanded)


def expand_type_roots(roots: Iterable[str]) -> set[str]:
    return set(expand_types_with_descendants(tuple(sorted(roots))))
