"""Fallback subgraph entry point — delegates to the Jev + Luna pipeline."""

from __future__ import annotations

from jev_nlsql.subgraph import (
    build_fallback_subgraph,
    get_fallback_subgraph,
)

__all__ = [
    "build_fallback_subgraph",
    "get_fallback_subgraph",
]
