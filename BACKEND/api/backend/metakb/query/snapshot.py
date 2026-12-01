"""Assemble published MetaKB catalogs into consumer snapshots."""

from __future__ import annotations

import hashlib
import json
from typing import Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from metakb.query.readiness import resolve_readiness
from metakb.query.repository import load_published_catalog
from metakb.query.types import (
    CatalogOmission,
    CatalogReadiness,
    PublishedCatalogSnapshot,
)


def compute_scope_fingerprint(effective_tables: Sequence[str]) -> str:
    normalized = sorted({str(name).strip().lower() for name in effective_tables if str(name).strip()})
    payload = json.dumps(normalized, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def compute_snapshot_fingerprint(
    *,
    catalog_id: int,
    completed_generation: int,
    visibility_fingerprint: str,
) -> str:
    payload = json.dumps(
        {
            "catalog_id": catalog_id,
            "completed_generation": completed_generation,
            "visibility_fingerprint": visibility_fingerprint,
        },
        separators=(",", ":"),
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _build_omissions(counters: dict[str, int]) -> tuple[CatalogOmission, ...]:
    omissions: list[CatalogOmission] = []
    for reason, count in counters.items():
        if count > 0:
            omissions.append(CatalogOmission(reason=reason, count=count))
    return tuple(omissions)


async def load_snapshot(
    db: AsyncSession,
    readiness: CatalogReadiness,
    effective_tables: Sequence[str],
) -> PublishedCatalogSnapshot | None:
    """Load a generation-pinned catalog snapshot when metadata is ready."""
    if not readiness.metadata_ready or readiness.catalog_id is None:
        return None

    loaded = await load_published_catalog(
        db,
        company_code=readiness.company_code,
        connection_id=readiness.connection_id,
        effective_tables=effective_tables,
        include_field_values=readiness.field_values_ready,
        include_fingerprints=readiness.analysis_ready,
    )
    if loaded is None:
        return None

    head, tables, relationships, counters = loaded
    normalized_scope = tuple(
        sorted({str(name).strip() for name in effective_tables if str(name).strip()})
    )
    return PublishedCatalogSnapshot(
        readiness=readiness,
        head=head,
        effective_tables=normalized_scope,
        tables=tables,
        relationships=relationships,
        snapshot_fingerprint=compute_snapshot_fingerprint(
            catalog_id=head.catalog_id,
            completed_generation=head.completed_generation,
            visibility_fingerprint=head.visibility_fingerprint,
        ),
        scope_fingerprint=compute_scope_fingerprint(normalized_scope),
        omissions=_build_omissions(counters),
    )
