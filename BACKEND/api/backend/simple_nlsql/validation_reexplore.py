"""Map validator errors to unread explorer tables for targeted re-read."""

from __future__ import annotations

import re

from simple_nlsql.schema_explorer.contracts import ExplorerResult
from simple_nlsql.schema_explorer.table_names import bare_name, table_in_collection
from simple_nlsql.state import SimpleNLSQLState

_TABLE_TOKEN_RE = re.compile(r"\b([a-z][a-z0-9_]*)\b")


def _validation_error_text(state: SimpleNLSQLState) -> str:
    if state.get("validation_passed", True):
        return ""
    parts = [
        str(err).strip()
        for err in (state.get("validation_errors") or [])
        if str(err).strip()
    ]
    return " ".join(parts).lower()


def _read_tables(state: SimpleNLSQLState) -> set[str]:
    payload = state.get("schema_explorer_result") or {}
    if not payload:
        return set()
    result = ExplorerResult.model_validate(payload)
    return set(result.observed_catalog.keys())


def _unread_tables(state: SimpleNLSQLState) -> list[str]:
    payload = state.get("schema_explorer_result") or {}
    if not payload:
        return []
    result = ExplorerResult.model_validate(payload)
    return [name for name in (result.unread_candidates or []) if name.strip()]


def _unread_effective_tables(state: SimpleNLSQLState) -> list[str]:
    """Authorized tables not yet present in the explorer read catalog."""
    effective = [
        str(table).strip()
        for table in (state.get("effective_tables") or state.get("available_tables") or [])
        if str(table).strip()
    ]
    if not effective:
        return []
    read_tables = _read_tables(state)
    unread: list[str] = []
    for table in effective:
        if table_in_collection(table, read_tables):
            continue
        unread.append(table)
    return unread


def _table_mentioned_in_errors(table: str, errors: str) -> bool:
    lowered = table.lower()
    bare = bare_name(table)
    if lowered in errors or bare in errors:
        return True
    spaced = bare.replace("_", " ")
    if spaced in errors:
        return True
    parts = [part for part in bare.split("_") if part]
    for token in _TABLE_TOKEN_RE.findall(errors):
        if token == lowered or token == bare:
            return True
        if token in parts:
            return True
        singular = token.rstrip("s")
        if singular and singular in parts:
            return True
        if len(token) >= 4 and (bare.startswith(token) or token.startswith(bare)):
            return True
    return False


def validation_reexplore_target(state: SimpleNLSQLState) -> str | None:
    """Return one unread table the validator said the SQL should have used."""
    errors = _validation_error_text(state)
    if not errors:
        return None
    unread = _unread_tables(state)
    if not unread:
        unread = _unread_effective_tables(state)
    if not unread:
        return None
    for table in unread:
        if _table_mentioned_in_errors(table, errors):
            return table
    return None
