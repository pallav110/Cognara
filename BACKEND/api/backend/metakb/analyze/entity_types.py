"""Table entity-type rules for analyze."""

from __future__ import annotations

_NON_ANALYZABLE_ENTITY_TYPES = frozenset(
    {
        "VIEW",
        "MATERIALIZED VIEW",
        "SYSTEM VIEW",
    }
)


def is_analyzable_entity_type(entity_type: str | None) -> bool:
    """Return False for views and other non-data relations we skip during analyze."""
    if not entity_type:
        return True
    return entity_type.strip().upper() not in _NON_ANALYZABLE_ENTITY_TYPES
