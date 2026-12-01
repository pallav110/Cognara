"""Structure catalog resolution for simple_nlsql router and snapshot_pin (Jev Luna + governed KB)."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from metakb.query import resolve_snapshot
from metakb.query.snapshot import compute_scope_fingerprint
from metakb.query.types import CatalogOmission, CatalogReadiness, PublishedCatalogSnapshot

from simple_nlsql.settings import SIMPLE_NLSQL_LIVE_FALLBACK

if TYPE_CHECKING:
    from simple_nlsql.schema_explorer.contracts import ExplorerRequest

_log = logging.getLogger("simple_nlsql.catalog_resolve")

SCHEMA_UNAVAILABLE_MESSAGE = (
    "Schema catalog is not available for this connection yet. "
    "Please run structure sync to compile the Jev Luna snapshot, "
    "or publish the governed knowledge base for this connection."
)

# Pin mismatches that mean "state still has another connection's MetaKB pins"
# (common after group chat re-pins connection_id to the grounded member).
_STALE_CONNECTION_PIN_MARKERS = (
    "snapshot id mismatch",
    "catalog id mismatch",
    "generation mismatch",
)


def catalog_unavailable_message(connection_type: str | None = None) -> str:
    """User-facing gate copy when structure catalog is not ready."""
    engine = str(connection_type or "").strip().lower()
    if engine in {"mongodb", "mongo"}:
        return (
            "Collection catalog is not available for this MongoDB connection yet. "
            "Please run structure sync to compile the Jev Luna snapshot, "
            "or ask an admin to refresh connection metadata."
        )
    return SCHEMA_UNAVAILABLE_MESSAGE


def _stub_catalog_readiness(
    *,
    company_code: str,
    connection_id: int,
) -> CatalogReadiness:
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
        blocking_reasons=("structure_catalog_not_ready",),
    )


async def _load_jev_structure_snapshot(
    db,
    *,
    company_code: str,
    connection_id: int,
):
    from jev_nlsql.store import load_ready_snapshot

    return await load_ready_snapshot(
        db,
        company_code=company_code,
        connection_id=connection_id,
    )


async def _governed_kb_ready(
    db,
    *,
    company_code: str,
    connection_id: int,
) -> bool:
    try:
        from knowledge_base.governance.readiness_service import compute_connection_readiness

        readiness = await compute_connection_readiness(
            db,
            company_code=company_code,
            connection_id=connection_id,
        )
        return bool(readiness.nlsql_ready)
    except Exception as exc:
        _log.debug(
            "[catalog] governed KB readiness check failed connection_id=%s: %s",
            connection_id,
            exc,
        )
        return False


def build_jev_luna_state_fields(
    *,
    catalog_fingerprint: str,
    compiler_version: str,
    scope_fingerprint: str,
    table_count: int = 0,
) -> dict[str, Any]:
    snapshot_id = str(catalog_fingerprint or "")[:12]
    return {
        "catalog_source": "jev_luna",
        "jev_catalog_fingerprint": catalog_fingerprint,
        "jev_compiler_version": compiler_version,
        "metakb_scope_fingerprint": scope_fingerprint,
        "metakb_omissions": [],
        "snapshot_id": snapshot_id,
        "schema_explorer_blocked": False,
        "schema_explorer_blocked_message": "",
    }


def build_kb_chat_state_fields(*, scope_fingerprint: str) -> dict[str, Any]:
    """Governed KB is published; main path does not require MetaKB structure pins."""
    return {
        "catalog_source": "kb_chat",
        "metakb_scope_fingerprint": scope_fingerprint,
        "metakb_omissions": [],
        "snapshot_id": "",
        "schema_explorer_blocked": False,
        "schema_explorer_blocked_message": "",
    }


def omissions_to_dicts(
    omissions: tuple[CatalogOmission, ...] | list[CatalogOmission] | None,
) -> list[dict[str, Any]]:
    if not omissions:
        return []
    return [item.to_dict() for item in omissions]


def build_catalog_state_fields(
    *,
    readiness: CatalogReadiness,
    catalog: PublishedCatalogSnapshot | None,
    scope_fingerprint: str,
    live_fallback_enabled: bool = SIMPLE_NLSQL_LIVE_FALLBACK,
    blocked_message: str | None = None,
) -> dict[str, Any]:
    """Build catalog pin fields for graph state from readiness + optional snapshot."""
    if catalog is not None:
        return {
            "catalog_source": "metakb",
            "metakb_catalog_id": catalog.head.catalog_id,
            "metakb_generation": catalog.head.completed_generation,
            "metakb_snapshot_fingerprint": catalog.snapshot_fingerprint,
            "metakb_scope_fingerprint": catalog.scope_fingerprint,
            "metakb_omissions": omissions_to_dicts(catalog.omissions),
            "snapshot_id": catalog.snapshot_fingerprint[:12],
        }

    base_pins = {
        "metakb_catalog_id": readiness.catalog_id,
        "metakb_generation": readiness.completed_generation or None,
        "metakb_snapshot_fingerprint": None,
        "metakb_scope_fingerprint": scope_fingerprint,
        "metakb_omissions": [],
    }

    if live_fallback_enabled:
        return {
            **base_pins,
            "catalog_source": "live_fallback",
            "snapshot_id": "",
        }

    unavailable = blocked_message or SCHEMA_UNAVAILABLE_MESSAGE
    return {
        **base_pins,
        "catalog_source": "unavailable",
        "snapshot_id": "",
        "schema_explorer_blocked": True,
        "schema_explorer_blocked_message": unavailable,
        "final_response": unavailable,
        "response_mode": "data",
    }


def pins_from_resolved_context(
    *,
    readiness: CatalogReadiness | None,
    catalog: PublishedCatalogSnapshot | None,
    effective_tables: list[str],
    live_fallback_enabled: bool | None = None,
    blocked_message: str | None = None,
) -> dict[str, Any]:
    """Build graph pin fields from router-resolved readiness + optional snapshot."""
    if readiness is None:
        return {}
    scope_fingerprint = (
        catalog.scope_fingerprint
        if catalog is not None
        else compute_scope_fingerprint(effective_tables)
    )
    enabled = (
        live_fallback_enabled
        if live_fallback_enabled is not None
        else SIMPLE_NLSQL_LIVE_FALLBACK
    )
    return build_catalog_state_fields(
        readiness=readiness,
        catalog=catalog,
        scope_fingerprint=scope_fingerprint,
        live_fallback_enabled=enabled,
        blocked_message=blocked_message,
    )


def validate_pinned_catalog(
    catalog: PublishedCatalogSnapshot,
    request: "ExplorerRequest",
) -> PublishedCatalogSnapshot:
    """Ensure a router-pinned snapshot matches the explorer request pins."""
    expected_snapshot = str(request.snapshot_id or "")
    actual_snapshot = catalog.snapshot_fingerprint[:12]
    if expected_snapshot and expected_snapshot != actual_snapshot:
        raise ValueError(
            f"MetaKB snapshot id mismatch: request={expected_snapshot!r} catalog={actual_snapshot!r}"
        )

    expected_catalog_id = request.metakb_catalog_id
    if expected_catalog_id is not None and catalog.head.catalog_id != expected_catalog_id:
        raise ValueError(
            "MetaKB catalog id mismatch: "
            f"request={expected_catalog_id!r} catalog={catalog.head.catalog_id!r}"
        )

    expected_generation = request.metakb_generation
    if (
        expected_generation is not None
        and catalog.head.completed_generation != expected_generation
    ):
        raise ValueError(
            "MetaKB generation mismatch: "
            f"request={expected_generation!r} catalog={catalog.head.completed_generation!r}"
        )

    return catalog


def _is_stale_connection_pin_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(marker in msg for marker in _STALE_CONNECTION_PIN_MARKERS)


async def _load_pinned_catalog_from_db(
    db,
    request: "ExplorerRequest",
) -> PublishedCatalogSnapshot:
    """Load and validate a generation-pinned catalog for an explorer request.

    When group chat re-pins ``connection_id`` to a grounded member, state may still
    carry the group-anchor MetaKB pins. Catalog loaded for ``request.connection_id``
    is authoritative in that case — accept it instead of crashing.
    """
    _readiness, catalog = await resolve_snapshot(
        db,
        company_code=request.company_code,
        connection_id=request.connection_id,
        effective_tables=request.effective_tables,
    )
    if catalog is None:
        raise ValueError("MetaKB catalog is not ready for this connection")
    try:
        return validate_pinned_catalog(catalog, request)
    except ValueError as exc:
        if _is_stale_connection_pin_error(exc):
            _log.warning(
                "[catalog] MetaKB pins stale for connection_id=%s (%s); "
                "using catalog snapshot=%s",
                request.connection_id,
                exc,
                catalog.snapshot_fingerprint[:12],
            )
            return catalog
        raise


async def resolve_pinned_catalog_for_explorer(
    request: "ExplorerRequest",
    *,
    config: Any | None = None,
) -> PublishedCatalogSnapshot | None:
    """Resolve MetaKB catalog for explorer nodes (config-first, db_manager fallback).

    LangGraph nested subgraphs may not propagate router ``configurable`` keys such as
    ``db`` and ``catalog_snapshot``. When pins in state indicate ``catalog_source=metakb``
    but config is empty, open a platform DB session and load the pinned snapshot here.
    """
    if request.catalog_source != "metakb":
        return None

    configurable = ((config or {}).get("configurable") or {}) if isinstance(config, dict) else {}
    pinned = configurable.get("catalog_snapshot")
    if pinned is not None:
        try:
            return validate_pinned_catalog(pinned, request)
        except ValueError as exc:
            # Router config still holds the group-anchor snapshot after connection re-pin.
            _log.warning(
                "[catalog] config catalog_snapshot stale (%s); reloading for connection_id=%s",
                exc,
                request.connection_id,
            )

    db = configurable.get("db")
    if db is not None:
        return await _load_pinned_catalog_from_db(db, request)

    from config.database import db_manager

    if db_manager.SessionLocal is None:
        await db_manager.initialize_connection()
    async with db_manager.SessionLocal() as db_session:
        return await _load_pinned_catalog_from_db(db_session, request)


async def resolve_catalog_context(
    db,
    *,
    company_code: str,
    connection_id: int,
    effective_tables: list[str],
    live_fallback_enabled: bool | None = None,
    blocked_message: str | None = None,
) -> tuple[CatalogReadiness, PublishedCatalogSnapshot | None, dict[str, Any]]:
    """Resolve structure catalog pins (Jev Luna / governed KB), not MetaKB sync status."""
    scope_fingerprint = compute_scope_fingerprint(effective_tables)
    enabled = (
        live_fallback_enabled
        if live_fallback_enabled is not None
        else SIMPLE_NLSQL_LIVE_FALLBACK
    )
    unavailable_msg = blocked_message or SCHEMA_UNAVAILABLE_MESSAGE

    jev = await _load_jev_structure_snapshot(
        db,
        company_code=company_code,
        connection_id=connection_id,
    )
    governed_kb_ready = await _governed_kb_ready(
        db,
        company_code=company_code,
        connection_id=connection_id,
    )

    if jev is not None:
        pins = build_jev_luna_state_fields(
            catalog_fingerprint=jev.catalog_fingerprint,
            compiler_version=jev.compiler_version,
            scope_fingerprint=scope_fingerprint,
            table_count=jev.table_count,
        )
        readiness = _stub_catalog_readiness(
            company_code=company_code,
            connection_id=connection_id,
        )
        return readiness, None, pins

    if governed_kb_ready:
        pins = build_kb_chat_state_fields(scope_fingerprint=scope_fingerprint)
        readiness = _stub_catalog_readiness(
            company_code=company_code,
            connection_id=connection_id,
        )
        return readiness, None, pins

    readiness = _stub_catalog_readiness(
        company_code=company_code,
        connection_id=connection_id,
    )
    pins = build_catalog_state_fields(
        readiness=readiness,
        catalog=None,
        scope_fingerprint=scope_fingerprint,
        live_fallback_enabled=enabled,
        blocked_message=unavailable_msg,
    )
    return readiness, None, pins
