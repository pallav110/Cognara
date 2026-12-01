"""FieldValues normalization, budgeting, hashing, and persistence planning."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Sequence

from metakb.constants import (
    DISTINCT_LIMIT,
    FIELD_VALUES_NOMINAL_ENTRY_LENGTH,
    FIELD_VALUES_TOTAL_LENGTH_LIMIT,
)
from metakb.field_values.decoding import decode_distinct_value


@dataclass(frozen=True, slots=True)
class LimitedFieldValues:
    values: tuple[Any, ...]
    has_more_values: bool


@dataclass(frozen=True, slots=True)
class FieldValuesPersistencePlan:
    values: tuple[Any, ...]
    values_json: str
    values_hash: str
    has_more_values: bool
    should_delete: bool
    should_skip: bool


def _value_display_length(value: Any) -> int:
    """Match Clojure ``(count (str value))`` semantics for budgeting.

    ``FIELD_VALUES_NOMINAL_ENTRY_LENGTH`` (Metabase fixture constant) is a planning
    estimate only; persisted budgets use the actual rendered string length.
    """
    _ = FIELD_VALUES_NOMINAL_ENTRY_LENGTH  # documented parity constant
    if value is None:
        return 0
    return len(str(value))


def _field_value_sort_key(value: Any) -> tuple[Any, ...]:
    if value is None:
        return (0, "")
    if isinstance(value, bool):
        return (1, value)
    if isinstance(value, int) and not isinstance(value, bool):
        return (2, value)
    if isinstance(value, float):
        return (3, value)
    if isinstance(value, Decimal):
        return (4, str(value))
    return (5, str(value))


def decode_distinct_values(base_type: str, raw_values: Sequence[Any]) -> list[Any]:
    return [decode_distinct_value(base_type, value) for value in raw_values]


def limit_field_values(
    values: Sequence[Any],
    *,
    total_max_length: int = FIELD_VALUES_TOTAL_LENGTH_LIMIT,
) -> LimitedFieldValues:
    """Dedup, sort, and apply the total character budget to scalar values.

    Mirrors ``metabase.warehouse-schema.models.field-values/limit-values``.
    Budget iteration follows warehouse order; the returned values are sorted.
    """
    seen: set[Any] = set()
    accepted: list[Any] = []
    str_length = 0
    char_cap_hit = False

    for value in values:
        if value in seen:
            continue

        next_length = str_length + _value_display_length(value)
        if next_length > int(total_max_length):
            char_cap_hit = True
            break

        seen.add(value)
        accepted.append(value)
        str_length = next_length

    sorted_values = tuple(sorted(accepted, key=_field_value_sort_key))
    return LimitedFieldValues(
        values=sorted_values,
        has_more_values=char_cap_hit,
    )


def compute_field_values_hash(values: Sequence[Any]) -> str:
    payload = json.dumps(
        list(values),
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def serialize_field_values(values: Sequence[Any]) -> str:
    return json.dumps(list(values), separators=(",", ":"), default=str)


def prepare_field_values_persistence(
    *,
    base_type: str,
    raw_values: Sequence[Any],
    existing_values_json: str | None = None,
    existing_values_hash: str | None = None,
    existing_has_more_values: bool | None = None,
    distinct_limit: int = DISTINCT_LIMIT,
) -> FieldValuesPersistencePlan:
    """Build a persistence plan from raw warehouse values.

    Returns ``should_delete`` when the capped value set is empty, and
    ``should_skip`` when the normalized payload matches the existing row.
    """
    decoded = decode_distinct_values(base_type, raw_values)
    row_cap_hit = len(decoded) >= int(distinct_limit)
    limited = limit_field_values(decoded)
    has_more_values = bool(row_cap_hit or limited.has_more_values)

    if not limited.values:
        return FieldValuesPersistencePlan(
            values=(),
            values_json="[]",
            values_hash=compute_field_values_hash(()),
            has_more_values=has_more_values,
            should_delete=True,
            should_skip=False,
        )

    values_json = serialize_field_values(limited.values)
    values_hash = compute_field_values_hash(limited.values)

    if existing_values_json is not None or existing_values_hash is not None:
        existing_has_more = bool(existing_has_more_values)
        unchanged_by_hash = (
            existing_values_hash is not None
            and existing_values_hash == values_hash
            and existing_has_more == has_more_values
        )
        unchanged_by_json = (
            existing_values_json is not None
            and existing_values_json == values_json
            and existing_has_more == has_more_values
        )
        if unchanged_by_hash or unchanged_by_json:
            return FieldValuesPersistencePlan(
                values=limited.values,
                values_json=values_json,
                values_hash=values_hash,
                has_more_values=has_more_values,
                should_delete=False,
                should_skip=True,
            )

    return FieldValuesPersistencePlan(
        values=limited.values,
        values_json=values_json,
        values_hash=values_hash,
        has_more_values=has_more_values,
        should_delete=False,
        should_skip=False,
    )
