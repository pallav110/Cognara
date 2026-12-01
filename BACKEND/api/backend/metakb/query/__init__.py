"""MetaKB published catalog read boundary."""

from metakb.query.readiness import resolve_readiness
from metakb.query.snapshot import load_snapshot
from metakb.query.types import (
    CatalogField,
    CatalogHead,
    CatalogReadiness,
    CatalogRelationship,
    CatalogTable,
    PublishedCatalogSnapshot,
)

__all__ = [
    "CatalogField",
    "CatalogHead",
    "CatalogReadiness",
    "CatalogRelationship",
    "CatalogTable",
    "PublishedCatalogSnapshot",
    "load_snapshot",
    "resolve_readiness",
    "resolve_snapshot",
]


async def resolve_snapshot(
    db,
    *,
    company_code: str,
    connection_id: int,
    effective_tables: list[str] | tuple[str, ...] | None = None,
) -> tuple[CatalogReadiness, PublishedCatalogSnapshot | None]:
    """Resolve readiness and, when metadata is ready, load a pinned snapshot."""
    readiness = await resolve_readiness(
        db,
        company_code=company_code,
        connection_id=connection_id,
    )
    scope = tuple(effective_tables or ())
    snapshot = await load_snapshot(db, readiness, scope)
    return readiness, snapshot
