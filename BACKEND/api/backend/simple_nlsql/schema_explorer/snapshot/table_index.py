"""Build and load table_index.json from schema.txt CREATE TABLE blocks."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

CREATE_TABLE_RE = re.compile(
    r"CREATE\s+TABLE\s+(?:`([^`]+)`|\"([^\"]+)\"|([^\s(]+))",
    re.IGNORECASE,
)

def canonical_table_name(name: str) -> str:
    """Normalize schema-qualified or quoted identifiers to a bare table name."""
    text = (name or "").strip()
    if not text:
        return text
    if "." in text:
        segments = [
            part.strip().strip("`").strip('"')
            for part in text.split(".")
            if part.strip().strip("`").strip('"')
        ]
        if segments:
            return segments[-1]
    return text.strip("`").strip('"')


def resolve_table_index_key(
    table_index: dict[str, dict[str, Any]],
    name: str,
) -> str | None:
    """Return the index key for a bare or qualified table name."""
    canonical = canonical_table_name(name)
    if not canonical:
        return None
    if canonical in table_index:
        return canonical
    for key in table_index:
        if canonical_table_name(key) == canonical:
            return key
    return None


_LIFECYCLE_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("backup", ("_bkp_", "backup_", "_backup", "_old")),
    ("temp", ("tmp_", "_tmp_", "_temp", "temp_")),
    ("history", ("_history", "history_", "_hist", "_logs", "archive")),
    ("audit", ("audit_", "_audit")),
)


def classify_lifecycle(table_name: str) -> str:
    """Derive object lifecycle from table name patterns (ranking penalty in Phase 1)."""
    lowered = table_name.lower()
    for lifecycle, patterns in _LIFECYCLE_RULES:
        if any(pattern in lowered for pattern in patterns):
            return lifecycle
    if lowered.endswith("_log") or lowered.endswith("_logs"):
        return "history"
    if "copy" in lowered:
        return "backup"
    return "production"


def _extract_table_name(match: re.Match[str]) -> str:
    return next(group for group in match.groups() if group)


def _find_create_end_line(lines: list[str], start_idx: int) -> int:
    """Return 0-based index of the line that terminates the CREATE block."""
    depth = 0
    started = False
    for idx in range(start_idx, len(lines)):
        line = lines[idx]
        for char in line:
            if char == "(":
                depth += 1
                started = True
            elif char == ")":
                depth -= 1
        if started and depth <= 0 and ";" in line:
            return idx
    return start_idx


def build_table_index(schema_text: str) -> dict[str, dict[str, Any]]:
    """Scan CREATE TABLE headers and return name → {start_line, end_line, lifecycle}."""
    lines = schema_text.splitlines()
    index: dict[str, dict[str, Any]] = {}

    for line_no, line in enumerate(lines, start=1):
        match = CREATE_TABLE_RE.search(line)
        if not match:
            continue
        raw_name = _extract_table_name(match)
        table_name = canonical_table_name(raw_name)
        end_line = _find_create_end_line(lines, line_no - 1) + 1
        index[table_name] = {
            "start_line": line_no,
            "end_line": end_line,
            "lifecycle": classify_lifecycle(table_name),
        }

    return index


def write_table_index(index: dict[str, dict[str, Any]], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(index, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def load_table_index(path: Path) -> dict[str, dict[str, Any]]:
    return json.loads(path.read_text(encoding="utf-8"))
