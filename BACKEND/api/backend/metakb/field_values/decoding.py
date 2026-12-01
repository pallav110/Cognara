"""Decode warehouse text values back to native JSON scalars (Metabase parity)."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any

from metakb.analyze.type_hierarchy import is_type_descendant


def decode_distinct_value(base_type: str, raw_value: Any) -> Any:
    """Coerce a warehouse text value to a native scalar using the field base type.

    Mirrors ``metabase.warehouse-schema.field-values.distinct-batch/decode-value``.
    Temporal types and UUID stay as strings because that matches Metabase JSON storage.
    """
    if raw_value is None:
        return None

    text = raw_value if isinstance(raw_value, str) else str(raw_value)

    normalized = str(base_type or "").strip()
    if not normalized:
        return text

    if is_type_descendant(normalized, "type/Boolean"):
        return text.strip().lower() in {"true", "t", "1"}

    if is_type_descendant(normalized, "type/Integer"):
        return _decode_integer(text)

    if is_type_descendant(normalized, "type/Decimal"):
        return _decode_decimal(text)

    if is_type_descendant(normalized, "type/Float"):
        return _decode_float(text)

    return text


def _decode_integer(text: str) -> int | str:
    stripped = text.strip()
    try:
        return int(stripped)
    except ValueError:
        try:
            return int(Decimal(stripped))
        except (InvalidOperation, ValueError):
            return text


def _decode_decimal(text: str) -> Decimal | str:
    stripped = text.strip()
    try:
        return Decimal(stripped)
    except InvalidOperation:
        return text


def _decode_float(text: str) -> float | str:
    stripped = text.strip()
    try:
        return float(stripped)
    except ValueError:
        return text
