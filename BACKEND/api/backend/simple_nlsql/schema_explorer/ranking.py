"""Search hit scoring per schema-explorer-standalone-design §7.1."""

from __future__ import annotations

import re
from typing import Optional

from simple_nlsql.schema_explorer.contracts import SearchField, SearchHit

_LIFECYCLE_PENALTY = -2
_PENALIZED_LIFECYCLES = frozenset({"backup", "temp", "history"})
_HOMONYM_TABLE_PENALTY = -5

_SATELLITE_SUFFIXES = frozenset({
    "items", "item", "lines", "line", "details", "detail", "entries", "entry",
    "images", "image", "map", "maps", "plans", "plan", "view", "views",
    "bkp", "backup", "tmp", "temp", "old", "copy", "archive",
})
_SATELLITE_COLUMN_PENALTY = -3
_BUDGET_TABLE_MARKERS = frozenset({"budget", "plan", "forecast", "quota", "target"})
_PROFIT_GREP_TOKENS = frozenset({"profit", "gross", "margin"})
_SHIPPING_GREP_TOKENS = frozenset({"shipping", "handling"})

_REGEX_METACHAR = re.compile(r"[.^$*+?{}[\]|\\()]")


def _normalize_token(text: str) -> str:
    return text.lower().strip().strip("`")


def _plural_variants(token: str) -> set[str]:
    t = _normalize_token(token)
    out = {t, t.rstrip("s"), t + "s"}
    if t.endswith("ies") and len(t) > 3:
        out.add(t[:-3] + "y")
    return {x for x in out if x}


def _is_plain_literal(raw_pattern: str) -> bool:
    stripped = (raw_pattern or "").strip()
    if not stripped:
        return False
    return _REGEX_METACHAR.search(stripped) is None


def is_satellite_table(table_name: str) -> bool:
    bare = _normalize_token(table_name)
    parts = bare.split("_")
    return bool(parts) and parts[-1] in _SATELLITE_SUFFIXES


def is_budget_named_table(table_name: str) -> bool:
    lowered = _normalize_token(table_name)
    return any(marker in lowered for marker in _BUDGET_TABLE_MARKERS)


def is_production_header_table(table_name: str) -> bool:
    return not is_satellite_table(table_name) and not is_budget_named_table(table_name)


def _abbreviation_column_aliases(raw_pattern: str) -> set[str]:
    if not _is_plain_literal(raw_pattern):
        return set()
    token = _normalize_token(raw_pattern)
    aliases: set[str] = set()
    if token in _PROFIT_GREP_TOKENS:
        aliases.update({"gp", "gpm"})
    if token in _SHIPPING_GREP_TOKENS:
        aliases.add("snh")
    return aliases


def _column_matches_abbreviation(column: str, raw_pattern: str) -> bool:
    aliases = _abbreviation_column_aliases(raw_pattern)
    if not aliases:
        return False
    col_lower = column.lower()
    for alias in aliases:
        if col_lower == alias or col_lower.endswith(f"_{alias}"):
            return True
        if alias in col_lower and alias != col_lower:
            # e.g. actual_gp contains gp
            if col_lower.endswith(alias) or f"_{alias}" in col_lower:
                return True
    return False


def _grep_matches_column_or_line(
    *,
    column: str | None,
    line: str,
    pattern: re.Pattern[str],
    raw_pattern: str | None,
) -> bool:
    if pattern.search(line):
        return True
    if column and pattern.search(column):
        return True
    if column and raw_pattern and _column_matches_abbreviation(column, raw_pattern):
        return True
    return False


def _is_line_level_question(question: str) -> bool:
    from simple_nlsql.schema_explorer.completeness import _is_line_level_question as _line_level

    return _line_level(question)


def table_name_pattern_bonus(table: str, raw_pattern: str) -> tuple[int, str | None]:
    """Exact / plural match to the grep token vs satellite child."""
    if not _is_plain_literal(raw_pattern):
        return 0, None

    token = _normalize_token(raw_pattern)
    bare = _normalize_token(table)
    variants = _plural_variants(token)

    if bare in variants:
        return 4, "exact_table_match"

    parts = bare.split("_")
    if not parts:
        return 0, None

    last = parts[-1]
    if last in variants and last not in _SATELLITE_SUFFIXES:
        return 3, "table_stem_match"

    if last in _SATELLITE_SUFFIXES and any(part in variants for part in parts[:-1]):
        return -3, "satellite_suffix_penalty"

    return 0, None


def score_search_hit(
    *,
    table: str,
    column: Optional[str],
    field: SearchField,
    line: str,
    lifecycle: str,
    pattern: re.Pattern[str],
    raw_pattern: str | None = None,
    question: str = "",
) -> tuple[int, list[str]]:
    """Return (score, reasons) using the fixed ranking table from the design doc."""
    score = 0
    reasons: list[str] = []

    if lifecycle in _PENALIZED_LIFECYCLES:
        score += _LIFECYCLE_PENALTY
        reasons.append("backup_penalty")

    upper = line.upper()
    if field == "table" or "CREATE TABLE" in upper:
        score += 2
        reasons.append("create_header")

    if _grep_matches_column_or_line(
        column=column,
        line=line,
        pattern=pattern,
        raw_pattern=raw_pattern,
    ):
        if column and (
            pattern.search(column)
            or (raw_pattern and _column_matches_abbreviation(column, raw_pattern))
        ):
            score += 2
            if raw_pattern and _column_matches_abbreviation(column, raw_pattern) and not pattern.search(
                column or "",
            ):
                reasons.append("abbreviation_column_match")
            else:
                reasons.append("column_name_match")

    if column and (
        column.endswith("_fk") or column.endswith("_id") or column.endswith("_key")
    ):
        score += 1
        reasons.append("fk_suffix")

    if field == "comment":
        score += 1
        reasons.append("comment_match")

    if field == "enum":
        score += 1
        reasons.append("enum_match")

    if field == "constraint" or "FOREIGN KEY" in upper or "REFERENCES" in upper:
        score += 1
        reasons.append("declared_fk")

    if raw_pattern:
        bonus, reason = table_name_pattern_bonus(table, raw_pattern)
        if bonus:
            score += bonus
        if reason:
            reasons.append(reason)

    if (
        column
        and raw_pattern
        and not _is_line_level_question(question)
        and is_satellite_table(table)
    ):
        score += _SATELLITE_COLUMN_PENALTY
        reasons.append("satellite_column_penalty")

    return score, reasons


def _table_name_equals_token(table: str, token: str) -> bool:
    bare = _normalize_token(table)
    return bare in _plural_variants(token)


def _column_matches_token(column: str | None, token: str) -> bool:
    if not column:
        return False
    col_lower = column.lower()
    variants = _plural_variants(token)
    if col_lower in variants:
        return True
    if any(variant in col_lower for variant in variants):
        return True
    return _column_matches_abbreviation(column, token)


def _hit_identity(hit: SearchHit) -> tuple[str, str, str, int]:
    return (hit.table, hit.column or "", hit.field, hit.line_number)


def pin_priority_header_hits(
    hits: list[SearchHit],
    raw_pattern: str,
    question: str,
    *,
    structured_intent: dict | None = None,
) -> list[SearchHit]:
    """Keep subject- or abbreviation-matching production headers before the hit cap."""
    if not hits or not question or not _is_plain_literal(raw_pattern):
        return hits

    from simple_nlsql.schema_explorer.completeness import (
        _table_matches_entity_token,
        subject_nouns,
    )

    nouns = subject_nouns(question, structured_intent)
    pinned: list[SearchHit] = []
    pinned_keys: set[tuple[str, str, str, int]] = set()

    for hit in hits:
        if not _is_table_level_hit(field=hit.field, column=hit.column, line=hit.snippet):
            continue
        if not is_production_header_table(hit.table):
            continue

        subject_match = any(_table_matches_entity_token(hit.table, noun) for noun in nouns)
        abbrev_match = any(
            other.table == hit.table
            and other.column
            and _column_matches_abbreviation(other.column, raw_pattern)
            for other in hits
        )
        if not subject_match and not abbrev_match:
            continue

        key = _hit_identity(hit)
        if key in pinned_keys:
            continue
        pinned_keys.add(key)
        pinned.append(hit)

    if not pinned:
        return hits

    rest = [hit for hit in hits if _hit_identity(hit) not in pinned_keys]
    return pinned + rest


def _is_table_level_hit(*, field: SearchField | str, column: str | None, line: str) -> bool:
    if field == "table" or column is None:
        upper = line.upper()
        if field == "table" or "CREATE TABLE" in upper:
            return True
    return False


def apply_homonym_table_penalty(
    hits: list[SearchHit],
    raw_pattern: str,
    question: str,
    *,
    structured_intent: dict | None = None,
) -> None:
    """Demote homonym tables when a subject entity has a matching column hit."""
    from simple_nlsql.schema_explorer.completeness import (
        _table_matches_entity_token,
        subject_nouns,
    )

    if not question or not _is_plain_literal(raw_pattern):
        return

    token = _normalize_token(raw_pattern)
    nouns = subject_nouns(question, structured_intent)
    if not nouns:
        return

    for hit in hits:
        if not _is_table_level_hit(field=hit.field, column=hit.column, line=hit.snippet):
            continue
        if not _table_name_equals_token(hit.table, token):
            continue

        entity_tables_with_column: set[str] = set()
        for other in hits:
            if other.table == hit.table:
                continue
            if not other.column:
                continue
            if not _column_matches_token(other.column, token):
                continue
            if any(_table_matches_entity_token(other.table, noun) for noun in nouns):
                entity_tables_with_column.add(other.table)

        if not entity_tables_with_column:
            continue

        if any(_table_matches_entity_token(hit.table, noun) for noun in nouns):
            competing_entities = {
                table
                for table in entity_tables_with_column
                if any(_table_matches_entity_token(table, noun) for noun in nouns)
            }
            if not competing_entities:
                continue

        hit.score += _HOMONYM_TABLE_PENALTY
        hit.reasons.append("homonym_table_penalty")
