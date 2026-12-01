"""Type-specific fingerprint version migration rules (Metabase parity)."""

from __future__ import annotations

from typing import Any, Iterable, Mapping

from metakb.analyze.fingerprint import fingerprint_type_key
from metakb.analyze.type_hierarchy import expand_type_roots, is_type_descendant
from metakb.constants import LATEST_FINGERPRINT_VERSION

# metabase.sync.interface/*fingerprint-version->types-that-should-be-re-fingerprinted*
FINGERPRINT_VERSION_TYPES: dict[int, frozenset[str]] = {
    1: frozenset({"type/*"}),
    2: frozenset({"type/Number"}),
    3: frozenset({"type/DateTime"}),
    4: frozenset({"type/*"}),
    5: frozenset({"type/Text"}),
    6: frozenset({"type/Number", "type/Text", "type/DateTime"}),
}

_SKIP_FINGERPRINT_BASE_TYPES: frozenset[str] = frozenset(
    {
        "type/*",
        *expand_type_roots(
            {
                "type/Structured",
                "type/SerializedJSON",
                "type/JSON",
                "type/Dictionary",
                "type/Array",
                "type/Collection",
                "type/XML",
                "type/fingerprint-unsupported",
                "type/Large",
            }
        ),
    }
)

_SENSITIVE_VISIBILITY_TYPES = frozenset({"retired", "sensitive"})


def resolved_base_type(field: Any) -> str:
    return str(getattr(field, "base_type", None) or "").strip()


def is_fingerprint_supported_base_type(base_type: str) -> bool:
    normalized = str(base_type or "").strip()
    if not normalized or normalized in _SKIP_FINGERPRINT_BASE_TYPES:
        return False
    if is_type_descendant(normalized, "type/fingerprint-unsupported"):
        return False
    if is_type_descendant(normalized, "type/Large"):
        return False
    return True


def is_fingerprint_eligible_field(field: Any) -> bool:
    """Mirror Metabase fields-to-fingerprint base criteria."""
    if int(getattr(field, "active", 0) or 0) != 1:
        return False

    semantic_type = str(getattr(field, "semantic_type", None) or "").strip()
    if semantic_type == "type/PK":
        return False

    visibility = str(getattr(field, "visibility_type", "normal") or "normal").strip().lower()
    if visibility in _SENSITIVE_VISIBILITY_TYPES:
        return False

    base_type = resolved_base_type(field)
    return is_fingerprint_supported_base_type(base_type)


def fingerprint_version_clauses(
    version_types: Mapping[int, Iterable[str]] | None = None,
) -> list[tuple[int, frozenset[str]]]:
    """Return version clauses in descending version order with eclipsed types removed."""
    mapping = version_types or FINGERPRINT_VERSION_TYPES
    already_seen: set[str] = set()
    clauses: list[tuple[int, frozenset[str]]] = []
    for version in sorted(mapping.keys(), reverse=True):
        expanded = expand_type_roots(mapping[version])
        not_yet_seen = expanded - already_seen
        if not not_yet_seen:
            continue
        already_seen.update(not_yet_seen)
        clauses.append((version, frozenset(not_yet_seen)))
    return clauses


def field_matches_fingerprint_version_clause(
    field: Any,
    *,
    version_types: Mapping[int, Iterable[str]] | None = None,
) -> bool:
    """Return True when a field's stored version is behind a type-specific upgrade."""
    field_version = int(getattr(field, "fingerprint_version", 0) or 0)
    base_type = resolved_base_type(field)
    if not base_type:
        return False

    for version, types in fingerprint_version_clauses(version_types):
        if field_version < version and base_type in types:
            return True
    return False


def field_needs_fingerprint_update(
    field: Any,
    *,
    refingerprint: bool = False,
    version_types: Mapping[int, Iterable[str]] | None = None,
) -> bool:
    """Decide whether analyze should (re)compute a field fingerprint."""
    if not is_fingerprint_eligible_field(field):
        return False
    if fingerprint_type_key(field) is None:
        return False

    status = str(getattr(field, "fingerprint_status", None) or "").strip().lower()
    if status == "failed":
        return True

    if refingerprint:
        return True

    field_version = int(getattr(field, "fingerprint_version", 0) or 0)
    if field_version <= 0 or status != "complete":
        return True

    if field_version >= LATEST_FINGERPRINT_VERSION:
        return False

    return field_matches_fingerprint_version_clause(field, version_types=version_types)


def field_needs_opportunistic_refingerprint(field: Any) -> bool:
    """Return True for complete, current-version fields eligible for refresh."""
    if not is_fingerprint_eligible_field(field):
        return False
    if fingerprint_type_key(field) is None:
        return False
    version = int(getattr(field, "fingerprint_version", 0) or 0)
    status = str(getattr(field, "fingerprint_status", None) or "").strip().lower()
    return version >= LATEST_FINGERPRINT_VERSION and status == "complete"
