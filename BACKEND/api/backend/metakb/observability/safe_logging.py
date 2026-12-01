"""Safe logging helpers for MetaKB sync phases."""

from __future__ import annotations

import re
from typing import Any

_UNCLASSIFIED_CATEGORY_KEY = "__unclassified__"

# Patterns that must never appear in published sync logs.
_FORBIDDEN_LOG_PATTERNS = (
    re.compile(r"password\s*[:=]\s*\S+", re.I),
    re.compile(r"api[_-]?key\s*[:=]\s*\S+", re.I),
    re.compile(r"secret\s*[:=]\s*\S+", re.I),
    re.compile(r"@[a-z0-9.-]+\.[a-z]{2,}", re.I),
    re.compile(r"postgresql://\S+", re.I),
    re.compile(r"mysql://\S+", re.I),
    re.compile(r"values_json", re.I),
)


def normalize_sensitivity_category_key(category: str | None) -> str:
    normalized = str(category or "").strip().upper()
    return normalized or _UNCLASSIFIED_CATEGORY_KEY


def safe_exception_summary(exc: BaseException | None) -> str:
    """Return a type-only summary safe for sync logs."""
    if exc is None:
        return "Exception"
    return type(exc).__name__


def format_field_reference(
    *,
    field_id: Any | None = None,
    table_id: Any | None = None,
) -> str:
    """Format a non-literal field reference for logs."""
    parts: list[str] = []
    if field_id is not None:
        parts.append(f"field_id={field_id}")
    if table_id is not None:
        parts.append(f"table_id={table_id}")
    return " ".join(parts) if parts else "field_ref=unknown"


def contains_forbidden_log_content(message: str) -> bool:
    """Return True when a log line appears to contain sensitive literals."""
    text = str(message or "")
    return any(pattern.search(text) for pattern in _FORBIDDEN_LOG_PATTERNS)
