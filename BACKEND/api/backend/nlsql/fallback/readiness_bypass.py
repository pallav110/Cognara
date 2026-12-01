"""When governed KB is absent, allow Jev-Luna simple-nlsql fallback."""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from knowledge_base.governance.readiness_service import ConnectionReadiness
from nlsql.schema_explorer_fallback import schema_explorer_mode


def should_direct_simple_nlsql_for_metakb(
    catalog_pins: Mapping[str, Any] | None,
    *,
    company_code: str,
    connection_id: int | str,
) -> bool:
    """Legacy MetaKB rollout gate — no longer used by nlsql direct fallback."""
    return False


def should_direct_simple_nlsql_fallback(
    readiness: ConnectionReadiness,
    *,
    block_reasons: Sequence[str],
    catalog_pins: Mapping[str, Any] | None = None,
    company_code: str = "",
    connection_id: int | str = 0,
    spice_group_federation: bool = False,
) -> bool:
    """Return True when governed KB is not ready and Jev-Luna fallback should run.

    Schema for the fallback comes from ``jev_schema_snapshot``, not MetaKB.
    Spice-backed connection groups stay on the governed/Spice path.
    """
    if spice_group_federation:
        return False

    if schema_explorer_mode() != "fallback":
        return False
    if block_reasons:
        return True
    return not bool(readiness.schema_ready)


__all__ = [
    "should_direct_simple_nlsql_fallback",
    "should_direct_simple_nlsql_for_metakb",
]
