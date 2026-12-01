"""Shared qualified/bare table name helpers for explorer + validator."""

from __future__ import annotations

from metakb.query.types import bare_table_name


def normalize_table_name(name: str) -> str:
    return str(name or "").strip("`\"").lower()


def bare_name(name: str) -> str:
    return normalize_table_name(bare_table_name(name))


def table_names_equivalent(left: str, right: str) -> bool:
    """True when identifiers refer to the same table (schema-qualified or bare)."""
    left_norm = normalize_table_name(left)
    right_norm = normalize_table_name(right)
    if not left_norm or not right_norm:
        return False
    if left_norm == right_norm:
        return True
    return bare_name(left_norm) == bare_name(right_norm)


def table_in_collection(table: str, names: set[str] | frozenset[str]) -> bool:
    if not table or not names:
        return False
    lowered = {normalize_table_name(name) for name in names}
    target = normalize_table_name(table)
    if target in lowered:
        return True
    target_bare = bare_name(target)
    return any(bare_name(name) == target_bare for name in names)


def read_table_names(observed_catalog: dict) -> tuple[set[str], set[str]]:
    """Return (qualified_keys, bare_names) for tables already read."""
    qualified = {normalize_table_name(name) for name in observed_catalog}
    bare = {bare_name(name) for name in observed_catalog}
    return qualified, bare
