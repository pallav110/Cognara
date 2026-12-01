"""Inbound search tokens derived from a read hub's PK and table name."""

from __future__ import annotations

_PK_SUFFIXES = ("_id", "_pk", "_key", "_uuid")
_MAX_INBOUND_TOKENS = 4


def _pk_stem(column: str) -> str | None:
    lowered = column.lower()
    if lowered == "id":
        return None
    for suffix in _PK_SUFFIXES:
        if lowered.endswith(suffix) and len(column) > len(suffix):
            return column[: -len(suffix)].rstrip("_").lower()
    return lowered


def _singularize(segment: str) -> str:
    lowered = segment.lower().strip("_")
    if lowered.endswith("ies") and len(lowered) > 3:
        return lowered[:-3] + "y"
    if lowered.endswith("s") and len(lowered) > 3:
        return lowered[:-1]
    return lowered


def _append_unique(tokens: list[str], seen: set[str], value: str) -> None:
    if not value or value.lower() == "id":
        return
    if value not in seen:
        seen.add(value)
        tokens.append(value)


def inbound_search_tokens(table_name: str, primary_key: list[str]) -> list[str]:
    """Tokens to grep child tables that reference this hub (PK stem + table segment)."""
    tokens: list[str] = []
    seen: set[str] = set()

    for pk_col in primary_key:
        if len(tokens) >= _MAX_INBOUND_TOKENS:
            break
        stem = _pk_stem(pk_col)
        if stem is None:
            continue
        _append_unique(tokens, seen, f"{stem}_fk")
        if len(tokens) >= _MAX_INBOUND_TOKENS:
            break
        _append_unique(tokens, seen, f"{stem}_id")
        if len(tokens) >= _MAX_INBOUND_TOKENS:
            break
        _append_unique(tokens, seen, stem)

    bare = table_name.lower().strip("`")
    segments = [segment for segment in bare.split("_") if segment]
    if segments and len(tokens) < _MAX_INBOUND_TOKENS:
        last = segments[-1]
        singular = _singularize(last)
        _append_unique(tokens, seen, f"{singular}_fk")
        if len(tokens) < _MAX_INBOUND_TOKENS:
            _append_unique(tokens, seen, last)

    return tokens[:_MAX_INBOUND_TOKENS]
