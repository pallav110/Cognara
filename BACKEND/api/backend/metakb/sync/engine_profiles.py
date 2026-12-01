"""Per-engine MetaKB sync behavior."""

from __future__ import annotations

from typing import Any

from metakb.storage.identity import normalize_engine


def sync_engine(catalog: Any | None, connection: Any | None) -> str:
    if catalog is not None:
        engine = normalize_engine(getattr(catalog, "engine", None))
        if engine:
            return engine
    if connection is not None:
        return normalize_engine(getattr(connection, "type", None))
    return ""


def metadata_only_catalog_publish(engine: str) -> bool:
    """When True, skip analyze/sensitivity/field_values after metadata and publish generation."""
    return normalize_engine(engine) == "mongodb"
