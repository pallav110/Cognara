"""Catalog readiness resolution for MetaKB consumers."""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from metakb.constants import MetaKBInitialSyncStatus
from metakb.query.types import CatalogReadiness
from metakb.sensitivity.policy import sensitivity_enforcement_enabled
from metakb.storage.catalog_repository import get_catalog_by_connection
from models import MetaKBField, MetaKBTable


async def _count_unknown_sensitivity_fields(
    db: AsyncSession,
    *,
    catalog_id: int,
    completed_generation: int,
) -> int:
    result = await db.execute(
        select(func.count())
        .select_from(MetaKBField)
        .join(MetaKBTable, MetaKBTable.id == MetaKBField.table_id)
        .where(
            MetaKBTable.database_id == catalog_id,
            MetaKBTable.active == 1,
            MetaKBTable.observed_generation == completed_generation,
            MetaKBField.active == 1,
            MetaKBField.observed_generation == completed_generation,
            MetaKBField.sensitivity_status == "unknown",
        )
    )
    return int(result.scalar_one() or 0)


def _build_readiness(
    *,
    company_code: str,
    connection_id: int,
    catalog,
    unknown_sensitivity_fields: int = 0,
) -> CatalogReadiness:
    if catalog is None:
        return CatalogReadiness(
            company_code=company_code,
            connection_id=connection_id,
            catalog_id=None,
            catalog_active=False,
            initial_sync_status=None,
            current_generation=0,
            completed_generation=0,
            metadata_ready=False,
            analysis_ready=False,
            sensitivity_ready=False,
            field_values_ready=False,
            blocking_reasons=("catalog_missing",),
        )

    catalog_active = int(getattr(catalog, "is_active", 0) or 0) == 1
    initial_sync_status = str(getattr(catalog, "initial_sync_status", "") or "")
    current_generation = int(getattr(catalog, "current_generation", 0) or 0)
    completed_generation = int(getattr(catalog, "completed_generation", 0) or 0)
    last_analyze_at = getattr(catalog, "last_analyze_at", None)
    last_field_values_sync_at = getattr(catalog, "last_field_values_sync_at", None)

    blocking_reasons: list[str] = []
    if not catalog_active:
        blocking_reasons.append("catalog_inactive")
    if initial_sync_status != MetaKBInitialSyncStatus.COMPLETE.value:
        blocking_reasons.append("initial_sync_incomplete")
    if completed_generation < 1:
        blocking_reasons.append("no_published_generation")

    metadata_ready = catalog_active and not blocking_reasons
    analysis_ready = metadata_ready and last_analyze_at is not None
    sensitivity_ready = metadata_ready and unknown_sensitivity_fields == 0
    sensitivity_enforcement_active = sensitivity_enforcement_enabled()
    field_values_ready = (
        metadata_ready
        and sensitivity_ready
        and sensitivity_enforcement_active
        and last_field_values_sync_at is not None
    )

    if metadata_ready and not analysis_ready:
        blocking_reasons.append("analysis_incomplete")
    if metadata_ready and analysis_ready and not sensitivity_ready:
        blocking_reasons.append("sensitivity_incomplete")
    if metadata_ready and sensitivity_ready and not sensitivity_enforcement_active:
        blocking_reasons.append("sensitivity_enforcement_disabled")
    elif metadata_ready and sensitivity_ready and sensitivity_enforcement_active and not last_field_values_sync_at:
        blocking_reasons.append("field_values_incomplete")

    return CatalogReadiness(
        company_code=company_code,
        connection_id=connection_id,
        catalog_id=int(catalog.id),
        catalog_active=catalog_active,
        initial_sync_status=initial_sync_status or None,
        current_generation=current_generation,
        completed_generation=completed_generation,
        metadata_ready=metadata_ready,
        analysis_ready=analysis_ready,
        sensitivity_ready=sensitivity_ready,
        field_values_ready=field_values_ready,
        blocking_reasons=tuple(blocking_reasons),
    )


async def resolve_readiness(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
) -> CatalogReadiness:
    """Resolve capability predicates for a tenant-scoped connection catalog."""
    catalog = await get_catalog_by_connection(
        db,
        company_code=company_code,
        connection_id=connection_id,
    )
    if catalog is None:
        return _build_readiness(
            company_code=company_code,
            connection_id=connection_id,
            catalog=None,
        )

    unknown_sensitivity_fields = 0
    completed_generation = int(getattr(catalog, "completed_generation", 0) or 0)
    if (
        int(getattr(catalog, "is_active", 0) or 0) == 1
        and str(getattr(catalog, "initial_sync_status", "") or "")
        == MetaKBInitialSyncStatus.COMPLETE.value
        and completed_generation >= 1
    ):
        unknown_sensitivity_fields = await _count_unknown_sensitivity_fields(
            db,
            catalog_id=int(catalog.id),
            completed_generation=completed_generation,
        )

    return _build_readiness(
        company_code=company_code,
        connection_id=connection_id,
        catalog=catalog,
        unknown_sensitivity_fields=unknown_sensitivity_fields,
    )
