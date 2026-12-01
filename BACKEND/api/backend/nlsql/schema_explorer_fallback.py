"""Schema explorer mode helper for governed NL-SQL (inline hybrid removed — outer fallback)."""

from __future__ import annotations

import os

_VALID_MODES = frozenset({"off", "shadow", "fallback"})


def schema_explorer_mode() -> str:
    # The explorer is a guarded outer fallback, not an unrestricted agent
    # search.  It is one-shot per user turn and its own SQL/reflection budgets
    # are bounded, so make it available by default when governed retrieval
    # cannot ground an otherwise safe question.  Operators can still set
    # NLSQL_SCHEMA_EXPLORER_MODE=shadow or off explicitly.
    mode = os.getenv("NLSQL_SCHEMA_EXPLORER_MODE", "fallback").strip().lower()
    return mode if mode in _VALID_MODES else "off"


__all__ = ["schema_explorer_mode"]
