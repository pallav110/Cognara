"""Catalog pin handling when the router enters direct simple-nlsql fallback."""

from __future__ import annotations

from typing import Any


def direct_fallback_catalog_state(
    catalog_pins: dict[str, Any] | None,
    *,
    direct_fallback_reason: str,
) -> dict[str, Any]:
    """Return catalog pin fields safe for the Jev fallback subgraph.

    Router-side ``resolve_catalog_context`` may mark the catalog unavailable when
    MetaKB snapshot loading fails and live fallback is disabled. That is correct for
    the governed main path, but direct ``kb_unpublished`` fallback must still reach
    ``simple_nlsql_fallback`` so ``load_snapshot`` can try MetaKB/Jev schema sources.
    """
    pins = dict(catalog_pins or {})
    if direct_fallback_reason != "kb_unpublished":
        return pins

    pins.pop("final_response", None)
    pins["schema_explorer_blocked"] = False
    pins["schema_explorer_blocked_message"] = ""

    if pins.get("catalog_source") in {"unavailable", "metakb", "jev_luna", "kb_chat"}:
        # Jev-Luna fallback loads schema from jev_schema_snapshot, not MetaKB pins.
        if pins.get("catalog_source") != "jev_luna":
            pins["catalog_source"] = ""

    return pins


__all__ = ["direct_fallback_catalog_state"]
