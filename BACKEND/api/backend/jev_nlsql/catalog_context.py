"""Map Jev catalog snapshots into validator column_context."""

from __future__ import annotations

from jev_nlsql.types import CatalogSnapshot


def build_column_context_from_catalog(catalog: CatalogSnapshot | None) -> dict[str, list[str]]:
    """Build table→columns map for SQL guardrails and plan-check grounding."""
    if catalog is None:
        return {}
    ctx: dict[str, list[str]] = {}
    for table_name, table in sorted(catalog.tables.items()):
        cols = sorted(
            str(name).strip()
            for name in table.columns
            if str(name or "").strip()
        )
        if cols:
            ctx[str(table_name).strip()] = cols
    return ctx


__all__ = ["build_column_context_from_catalog"]
