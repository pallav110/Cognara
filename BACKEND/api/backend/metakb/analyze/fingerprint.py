"""Aggregate field fingerprint computation (Metabase parity)."""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timezone
from decimal import Decimal
from typing import Any, Callable, Iterable

import numpy as np
from scipy import stats

from metakb.analyze.hll import (
    create_hll_sketch,
    hll_distinct_count,
    update_hll_sketch,
)
from metakb.analyze.fingerprint_patterns import (
    is_blank_text,
    is_email,
    is_state,
    is_url,
    is_valid_serialized_json,
)
from metakb.constants import MAX_SAMPLE_ROWS

MODE_STATS_MAX_DISTINCT = 100

NUMBER_BASE_TYPES = frozenset(
    {
        "type/Number",
        "type/Integer",
        "type/BigInteger",
        "type/Float",
        "type/Decimal",
        "type/Boolean",
    }
)

TEMPORAL_BASE_TYPES = frozenset(
    {
        "type/DateTime",
        "type/Date",
        "type/Time",
        "type/DateTimeWithTZ",
        "type/DateTimeWithLocalTZ",
        "type/TimeWithTZ",
        "type/Temporal",
    }
)


def _resolved_type(base_type: str, effective_type: str | None) -> str:
    return str(effective_type or base_type or "").strip()


def _is_temporal_type(type_name: str) -> bool:
    if not type_name:
        return False
    if type_name in TEMPORAL_BASE_TYPES:
        return True
    return type_name.startswith("type/Date") or type_name.startswith("type/Time")


def fingerprint_type_key(field: Any) -> str | None:
    semantic_type = str(getattr(field, "semantic_type", None) or "").strip()
    if semantic_type == "type/PK" or int(getattr(field, "database_is_pk", 0) or 0) == 1:
        return None
    if semantic_type == "type/FK":
        return "global_only"

    resolved = _resolved_type(
        str(getattr(field, "base_type", "") or ""),
        getattr(field, "effective_type", None),
    )
    if _is_temporal_type(resolved):
        return "type/DateTime"
    if resolved in NUMBER_BASE_TYPES:
        return "type/Number"
    if resolved == "type/Text":
        return "type/Text"
    return "global_only"


def _safe_share(predicate: Callable[[Any], bool], values: Iterable[Any]) -> float | None:
    total = 0
    matched = 0
    for value in values:
        total += 1
        if predicate(value):
            matched += 1
    if total == 0:
        return None
    return matched / total


@dataclass
class _ModeStats:
    counts: dict[int, int] = field(default_factory=dict)
    total: int = 0

    def update(self, value: Any) -> None:
        self.total += 1
        if value is None:
            return
        key = hash(value)
        if key in self.counts:
            self.counts[key] += 1
        elif len(self.counts) < MODE_STATS_MAX_DISTINCT:
            self.counts[key] = 1

    def fractions(self) -> tuple[float | None, float | None]:
        if self.total <= 0:
            return None, None
        top_counts = sorted(self.counts.values(), reverse=True)
        mode_fraction = top_counts[0] / self.total if top_counts else None
        top_three = sum(top_counts[:3]) / self.total if top_counts else None
        return mode_fraction, top_three


@dataclass
class _GlobalAccumulator:
    total: int = 0
    nil_count: int = 0
    distinct: Any = field(default_factory=create_hll_sketch)

    def update(self, value: Any) -> None:
        self.total += 1
        if value is None:
            self.nil_count += 1
            return
        update_hll_sketch(self.distinct, value)

    def finish(self) -> dict[str, Any]:
        nil_percent = (self.nil_count / self.total) if self.total else None
        return {
            "distinct-count": hll_distinct_count(self.distinct),
            "nil%": nil_percent,
        }


def _coerce_number(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return float(int(value))
    if isinstance(value, (int, float, Decimal)):
        number = float(value)
        if not math.isfinite(number):
            return number
        return number
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            if "." in text or "e" in text.lower():
                number = float(text)
            else:
                number = float(int(text))
        except ValueError:
            return None
        return number if math.isfinite(number) else number
    return None


def _coerce_temporal(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, date):
        return datetime.combine(value, time.min, tzinfo=timezone.utc)
    if isinstance(value, (int, float, Decimal)):
        timestamp = float(value)
        if timestamp > 1e12:
            timestamp /= 1000.0
        return datetime.fromtimestamp(timestamp, tz=timezone.utc)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if re.fullmatch(r"\d{4}", text):
            return datetime(int(text), 1, 1, tzinfo=timezone.utc)
        normalized = text.replace("Z", "+00:00")
        try:
            parsed = datetime.fromisoformat(normalized)
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    return None


def _format_temporal(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    utc_value = value.astimezone(timezone.utc)
    if utc_value.hour == 0 and utc_value.minute == 0 and utc_value.second == 0:
        return utc_value.strftime("%Y-%m-%d")
    text = utc_value.strftime("%Y-%m-%dT%H:%M:%S")
    if utc_value.microsecond:
        text = f"{text}.{utc_value.microsecond}".rstrip("0").rstrip(".")
    return f"{text}Z"


def _number_fingerprint(values: list[Any]) -> dict[str, Any]:
    numbers: list[float] = []
    zeros = 0
    mode_stats = _ModeStats()
    for raw in values:
        number = _coerce_number(raw)
        if number is None:
            continue
        if not math.isfinite(number):
            mode_stats.update(number)
            continue
        numbers.append(number)
        if number == 0.0:
            zeros += 1
        mode_stats.update(number)

    result: dict[str, Any] = {}
    if numbers:
        array = np.asarray(numbers, dtype=float)
        result["min"] = float(np.min(array))
        result["max"] = float(np.max(array))
        result["avg"] = float(np.mean(array))
        result["sd"] = float(np.std(array, ddof=1)) if len(numbers) > 1 else 0.0
        result["q1"] = float(np.percentile(array, 25))
        result["q3"] = float(np.percentile(array, 75))
        if len(numbers) > 2:
            result["skewness"] = float(stats.skew(array, bias=False))
            result["excess-kurtosis"] = float(stats.kurtosis(array, fisher=True, bias=False))
        else:
            result["skewness"] = 0.0
            result["excess-kurtosis"] = 0.0
    mode_fraction, top_three = mode_stats.fractions()
    if mode_fraction is not None:
        result["mode-fraction"] = mode_fraction
    if top_three is not None:
        result["top-3-fraction"] = top_three
    if values:
        result["zero-fraction"] = zeros / len(values)
    return result


def _text_fingerprint(values: list[Any]) -> dict[str, Any]:
    text_values = [str(value) if value is not None else None for value in values]
    lengths = [len(value) for value in text_values if value is not None]
    mode_stats = _ModeStats()
    for value in text_values:
        mode_stats.update(value)

    result: dict[str, Any] = {
        "percent-json": _safe_share(is_valid_serialized_json, text_values),
        "percent-url": _safe_share(is_url, text_values),
        "percent-email": _safe_share(is_email, text_values),
        "percent-state": _safe_share(is_state, text_values),
        "percent-blank": _safe_share(is_blank_text, text_values),
        "average-length": (sum(lengths) / len(lengths)) if lengths else None,
    }
    mode_fraction, top_three = mode_stats.fractions()
    if mode_fraction is not None:
        result["mode-fraction"] = mode_fraction
    if top_three is not None:
        result["top-3-fraction"] = top_three
    return {key: value for key, value in result.items() if value is not None}


def _temporal_fingerprint(values: list[Any]) -> dict[str, Any]:
    parsed: list[datetime | None] = [_coerce_temporal(value) for value in values]
    non_null = [value for value in parsed if value is not None]
    mode_stats = _ModeStats()
    for value in parsed:
        mode_stats.update(value)

    result: dict[str, Any] = {}
    if non_null:
        earliest = min(non_null)
        latest = max(non_null)
        result["earliest"] = _format_temporal(earliest)
        result["latest"] = _format_temporal(latest)
    else:
        result["earliest"] = None
        result["latest"] = None
    mode_fraction, top_three = mode_stats.fractions()
    if mode_fraction is not None:
        result["mode-fraction"] = mode_fraction
    if top_three is not None:
        result["top-3-fraction"] = top_three
    return result


@dataclass
class _TextAccumulator:
    total: int = 0
    length_sum: int = 0
    length_count: int = 0
    json_count: int = 0
    url_count: int = 0
    email_count: int = 0
    state_count: int = 0
    blank_count: int = 0
    mode_stats: _ModeStats = field(default_factory=_ModeStats)

    def update(self, raw: Any) -> None:
        self.total += 1
        text = str(raw) if raw is not None else None
        self.mode_stats.update(text)
        if text is None:
            return
        self.length_sum += len(text)
        self.length_count += 1
        if is_valid_serialized_json(text):
            self.json_count += 1
        if is_url(text):
            self.url_count += 1
        if is_email(text):
            self.email_count += 1
        if is_state(text):
            self.state_count += 1
        if is_blank_text(text):
            self.blank_count += 1

    def finish(self) -> dict[str, Any]:
        if self.total <= 0:
            return {}
        result: dict[str, Any] = {
            "percent-json": self.json_count / self.total,
            "percent-url": self.url_count / self.total,
            "percent-email": self.email_count / self.total,
            "percent-state": self.state_count / self.total,
            "percent-blank": self.blank_count / self.total,
            "average-length": (
                self.length_sum / self.length_count if self.length_count else None
            ),
        }
        mode_fraction, top_three = self.mode_stats.fractions()
        if mode_fraction is not None:
            result["mode-fraction"] = mode_fraction
        if top_three is not None:
            result["top-3-fraction"] = top_three
        return {key: value for key, value in result.items() if value is not None}


@dataclass
class _NumberAccumulator:
    total_rows: int = 0
    zeros: int = 0
    mode_stats: _ModeStats = field(default_factory=_ModeStats)
    finite_numbers: list[float] = field(default_factory=list)

    def update(self, raw: Any) -> None:
        self.total_rows += 1
        number = _coerce_number(raw)
        if number is None:
            return
        if not math.isfinite(number):
            self.mode_stats.update(number)
            return
        if len(self.finite_numbers) < MAX_SAMPLE_ROWS:
            self.finite_numbers.append(number)
        if number == 0.0:
            self.zeros += 1
        self.mode_stats.update(number)

    def finish(self) -> dict[str, Any]:
        numbers = self.finite_numbers
        result: dict[str, Any] = {}
        if numbers:
            array = np.asarray(numbers, dtype=float)
            result["min"] = float(np.min(array))
            result["max"] = float(np.max(array))
            result["avg"] = float(np.mean(array))
            result["sd"] = float(np.std(array, ddof=1)) if len(numbers) > 1 else 0.0
            result["q1"] = float(np.percentile(array, 25))
            result["q3"] = float(np.percentile(array, 75))
            if len(numbers) > 2:
                result["skewness"] = float(stats.skew(array, bias=False))
                result["excess-kurtosis"] = float(stats.kurtosis(array, fisher=True, bias=False))
            else:
                result["skewness"] = 0.0
                result["excess-kurtosis"] = 0.0
        mode_fraction, top_three = self.mode_stats.fractions()
        if mode_fraction is not None:
            result["mode-fraction"] = mode_fraction
        if top_three is not None:
            result["top-3-fraction"] = top_three
        if self.total_rows:
            result["zero-fraction"] = self.zeros / self.total_rows
        return result


@dataclass
class _TemporalAccumulator:
    earliest: datetime | None = None
    latest: datetime | None = None
    mode_stats: _ModeStats = field(default_factory=_ModeStats)

    def update(self, raw: Any) -> None:
        parsed = _coerce_temporal(raw)
        self.mode_stats.update(parsed)
        if parsed is None:
            return
        if self.earliest is None or parsed < self.earliest:
            self.earliest = parsed
        if self.latest is None or parsed > self.latest:
            self.latest = parsed

    def finish(self) -> dict[str, Any]:
        result: dict[str, Any] = {}
        if self.earliest is not None and self.latest is not None:
            result["earliest"] = _format_temporal(self.earliest)
            result["latest"] = _format_temporal(self.latest)
        else:
            result["earliest"] = None
            result["latest"] = None
        mode_fraction, top_three = self.mode_stats.fractions()
        if mode_fraction is not None:
            result["mode-fraction"] = mode_fraction
        if top_three is not None:
            result["top-3-fraction"] = top_three
        return result


@dataclass
class _FieldFingerprintAccumulator:
    type_key: str | None
    global_stats: _GlobalAccumulator = field(default_factory=_GlobalAccumulator)
    text_stats: _TextAccumulator | None = None
    number_stats: _NumberAccumulator | None = None
    temporal_stats: _TemporalAccumulator | None = None

    @classmethod
    def for_field(cls, field: Any) -> _FieldFingerprintAccumulator | None:
        type_key = fingerprint_type_key(field)
        if type_key is None:
            return None
        accumulator = cls(type_key=type_key)
        if type_key == "type/Text":
            accumulator.text_stats = _TextAccumulator()
        elif type_key == "type/Number":
            accumulator.number_stats = _NumberAccumulator()
        elif type_key == "type/DateTime":
            accumulator.temporal_stats = _TemporalAccumulator()
        return accumulator

    def update(self, raw: Any) -> None:
        self.global_stats.update(raw)
        if self.text_stats is not None:
            self.text_stats.update(raw)
        elif self.number_stats is not None:
            self.number_stats.update(raw)
        elif self.temporal_stats is not None:
            self.temporal_stats.update(raw)

    def finish(self) -> dict[str, Any]:
        fingerprint: dict[str, Any] = {"global": self.global_stats.finish()}
        if self.type_key == "global_only":
            return fingerprint
        type_block: dict[str, Any] | None = None
        if self.text_stats is not None:
            type_block = self.text_stats.finish()
        elif self.number_stats is not None:
            type_block = self.number_stats.finish()
        elif self.temporal_stats is not None:
            type_block = self.temporal_stats.finish()
        if type_block is not None:
            fingerprint["type"] = {self.type_key: type_block}
        return fingerprint


def compute_field_fingerprint(field: Any, values: Iterable[Any]) -> dict[str, Any] | None:
    """Compute aggregate fingerprint JSON for one field over sampled values."""
    type_key = fingerprint_type_key(field)
    if type_key is None:
        return None

    observed = list(values)
    global_stats = _GlobalAccumulator()
    for value in observed:
        global_stats.update(value)

    fingerprint: dict[str, Any] = {"global": global_stats.finish()}
    if type_key == "global_only":
        return fingerprint

    type_block: dict[str, Any]
    if type_key == "type/Number":
        type_block = _number_fingerprint(observed)
    elif type_key == "type/Text":
        type_block = _text_fingerprint(observed)
    elif type_key == "type/DateTime":
        type_block = _temporal_fingerprint(observed)
    else:
        return fingerprint

    fingerprint["type"] = {type_key: type_block}
    return fingerprint


def fingerprint_to_json(fingerprint: dict[str, Any] | None) -> str | None:
    if fingerprint is None:
        return None
    return json.dumps(fingerprint, sort_keys=True, separators=(",", ":"))


@dataclass
class BatchFingerprinter:
    """Incrementally fingerprint a batch of fields over streamed sample rows."""

    fields: list[Any]

    def __post_init__(self) -> None:
        self._accumulators_by_id: dict[int, _FieldFingerprintAccumulator | None] = {
            int(field.id): _FieldFingerprintAccumulator.for_field(field)
            for field in self.fields
        }

    def update_row(self, row: dict[str, Any]) -> None:
        for field in self.fields:
            accumulator = self._accumulators_by_id.get(int(field.id))
            if accumulator is None:
                continue
            accumulator.update(row.get(str(field.name)))

    def finish(self) -> dict[int, dict[str, Any] | None]:
        results: dict[int, dict[str, Any] | None] = {}
        for field in self.fields:
            field_id = int(field.id)
            accumulator = self._accumulators_by_id.get(field_id)
            if accumulator is None:
                results[field_id] = None
                continue
            try:
                results[field_id] = accumulator.finish()
            except Exception:
                results[field_id] = None
        return results
