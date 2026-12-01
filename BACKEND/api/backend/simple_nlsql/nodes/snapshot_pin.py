"""Load or export a schema snapshot and set snapshot_id."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from langchain_core.callbacks.manager import adispatch_custom_event
from langchain_core.runnables import RunnableConfig

from nlsql.fallback.state_handoff import resolve_explorer_tables
from simple_nlsql.catalog_pins import (
    STALE_MAIN_PATH_CATALOG_SOURCES,
    jev_pins_from_state,
    metakb_pins_from_state,
    should_restore_jev_catalog_source,
    should_restore_metakb_catalog_source,
)
from simple_nlsql.catalog_resolve import (
    SCHEMA_UNAVAILABLE_MESSAGE,
    pins_from_resolved_context,
    resolve_catalog_context,
)
from simple_nlsql.schema_explorer.snapshot.export_live import export_live_snapshot
from simple_nlsql.schema_explorer.snapshot.store import (
    SchemaSnapshot,
    SnapshotMeta,
    load_snapshot,
    snapshot_dir_for,
)
from simple_nlsql.schema_explorer.snapshot.table_index import canonical_table_name
from simple_nlsql.state import SimpleNLSQLState

logger = logging.getLogger(__name__)


def _snapshot_covers_effective_tables(snapshot: SchemaSnapshot, effective_tables: list[str]) -> bool:
    index_keys = {
        canonical_table_name(name)
        for name in snapshot.table_index
        if canonical_table_name(name)
    }
    allowed = {
        canonical_table_name(name)
        for name in effective_tables
        if canonical_table_name(name)
    }
    if not allowed:
        return True
    if not index_keys:
        return False
    return allowed <= index_keys


def _pin_fields_from_state(state: SimpleNLSQLState) -> dict[str, Any]:
    return {
        "catalog_source": state.get("catalog_source"),
        "metakb_catalog_id": state.get("metakb_catalog_id"),
        "metakb_generation": state.get("metakb_generation"),
        "metakb_snapshot_fingerprint": state.get("metakb_snapshot_fingerprint"),
        "metakb_scope_fingerprint": state.get("metakb_scope_fingerprint"),
        "metakb_omissions": list(state.get("metakb_omissions") or []),
        "snapshot_id": state.get("snapshot_id"),
    }


def _live_cache_matches_pins(meta: SnapshotMeta, pins: dict[str, Any]) -> bool:
    expected_scope = pins.get("metakb_scope_fingerprint")
    if expected_scope and meta.pin_scope_fingerprint != expected_scope:
        return False

    expected_catalog_id = pins.get("metakb_catalog_id")
    if expected_catalog_id is not None and meta.pin_catalog_id != expected_catalog_id:
        return False

    expected_generation = pins.get("metakb_generation")
    if expected_generation is not None and meta.pin_generation != expected_generation:
        return False

    expected_snapshot_fp = pins.get("metakb_snapshot_fingerprint")
    if expected_snapshot_fp and meta.pin_snapshot_fingerprint != expected_snapshot_fp:
        return False

    return True


def _write_pin_metadata_kwargs(pins: dict[str, Any]) -> dict[str, Any]:
    return {
        "catalog_source": "live_fallback",
        "pin_catalog_id": pins.get("metakb_catalog_id"),
        "pin_generation": pins.get("metakb_generation"),
        "pin_snapshot_fingerprint": pins.get("metakb_snapshot_fingerprint"),
        "pin_scope_fingerprint": pins.get("metakb_scope_fingerprint"),
    }


async def _export_snapshot(
    *,
    connection,
    effective_tables: list[str],
    snapshot_dir: Path,
    db,
    user,
    table_count: int,
    pin_kwargs: dict[str, Any],
) -> SchemaSnapshot:
    await adispatch_custom_event(
        "schema_snapshot_exporting",
        {
            "table_count": table_count,
            "cache": "miss",
            "catalog_source": "live_fallback",
        },
    )

    async def _progress(done: int, total: int) -> None:
        await adispatch_custom_event(
            "schema_snapshot_progress",
            {"done": done, "total": total},
        )

    return await export_live_snapshot(
        connection,
        effective_tables,
        snapshot_dir,
        db=db,
        user=user,
        on_progress=_progress,
        **pin_kwargs,
    )


async def _resolve_pins(
    state: SimpleNLSQLState,
    config: RunnableConfig,
    *,
    company_code: str,
    connection_id: str,
    effective_tables: list[str],
) -> dict[str, Any]:
    existing = _pin_fields_from_state(state)
    existing_source = str(existing.get("catalog_source") or "")
    if existing_source in {"metakb", "jev_luna", "kb_chat"}:
        return existing
    if existing_source == "live_fallback":
        return existing
    if should_restore_jev_catalog_source(state):
        restored = jev_pins_from_state(state)
        if restored is not None:
            return restored
    if should_restore_metakb_catalog_source(state):
        restored = metakb_pins_from_state(state)
        if restored is not None:
            return restored
    if existing_source == "unavailable":
        return existing
    if existing_source and existing_source not in STALE_MAIN_PATH_CATALOG_SOURCES:
        return existing

    configurable = (config or {}).get("configurable") or {}
    readiness = configurable.get("catalog_readiness")
    catalog_snapshot = configurable.get("catalog_snapshot")
    if readiness is not None:
        return pins_from_resolved_context(
            readiness=readiness,
            catalog=catalog_snapshot,
            effective_tables=effective_tables,
        )

    db = configurable.get("db")
    try:
        connection_id_int = int(connection_id)
    except (TypeError, ValueError):
        raise ValueError("snapshot_pin requires numeric connection_id") from None

    if db is not None:
        _readiness, _catalog, pins = await resolve_catalog_context(
            db,
            company_code=company_code,
            connection_id=connection_id_int,
            effective_tables=effective_tables,
        )
        return pins

    from config.database import db_manager

    if db_manager.SessionLocal is None:
        await db_manager.initialize_connection()
    async with db_manager.SessionLocal() as db_session:
        _readiness, _catalog, pins = await resolve_catalog_context(
            db_session,
            company_code=company_code,
            connection_id=connection_id_int,
            effective_tables=effective_tables,
        )
    return pins


async def _pin_jev_luna_catalog(
    *,
    pins: dict[str, Any],
    effective_tables: list[str],
) -> dict[str, Any]:
    from simple_nlsql.settings import SIMPLE_NLSQL_JOIN_POLICY

    snapshot_id = str(pins.get("snapshot_id") or "")
    await adispatch_custom_event(
        "schema_snapshot_loading",
        {
            "snapshot_id": snapshot_id,
            "table_count": len(effective_tables),
            "cache": "jev_luna",
            "catalog_source": "jev_luna",
            "jev_catalog_fingerprint": pins.get("jev_catalog_fingerprint"),
        },
    )
    logger.info(
        "[snapshot_pin] pinned Jev Luna fingerprint=%s tables=%d",
        pins.get("jev_catalog_fingerprint"),
        len(effective_tables),
    )
    await adispatch_custom_event(
        "schema_explorer_started",
        {
            "snapshot_id": snapshot_id,
            "table_count": len(effective_tables),
            "effective_tables": len(effective_tables),
            "catalog_source": "jev_luna",
        },
    )
    return {
        **pins,
        "join_execution_policy": SIMPLE_NLSQL_JOIN_POLICY,
        "skip_join_guardrail": False,
    }


async def _pin_metakb_catalog(
    *,
    pins: dict[str, Any],
    effective_tables: list[str],
) -> dict[str, Any]:
    from simple_nlsql.settings import SIMPLE_NLSQL_JOIN_POLICY

    snapshot_id = str(pins.get("snapshot_id") or "")
    await adispatch_custom_event(
        "schema_snapshot_loading",
        {
            "snapshot_id": snapshot_id,
            "table_count": len(effective_tables),
            "cache": "metakb",
            "catalog_source": "metakb",
            "catalog_id": pins.get("metakb_catalog_id"),
            "completed_generation": pins.get("metakb_generation"),
        },
    )
    logger.info(
        "[snapshot_pin] pinned MetaKB catalog_id=%s generation=%s tables=%d",
        pins.get("metakb_catalog_id"),
        pins.get("metakb_generation"),
        len(effective_tables),
    )
    await adispatch_custom_event(
        "schema_explorer_started",
        {
            "snapshot_id": snapshot_id,
            "table_count": len(effective_tables),
            "effective_tables": len(effective_tables),
            "catalog_source": "metakb",
        },
    )
    return {
        **pins,
        "join_execution_policy": SIMPLE_NLSQL_JOIN_POLICY,
        "skip_join_guardrail": False,
    }


async def _pin_unavailable_catalog() -> dict[str, Any]:
    from simple_nlsql.settings import SIMPLE_NLSQL_JOIN_POLICY

    await adispatch_custom_event(
        "schema_explorer_blocked",
        {
            "outcome": "schema_unavailable",
            "reason": "catalog_unavailable",
            "catalog_source": "unavailable",
        },
    )
    return {
        "catalog_source": "unavailable",
        "schema_explorer_blocked": True,
        "schema_explorer_blocked_message": SCHEMA_UNAVAILABLE_MESSAGE,
        "final_response": SCHEMA_UNAVAILABLE_MESSAGE,
        "response_mode": "data",
        "join_execution_policy": SIMPLE_NLSQL_JOIN_POLICY,
        "skip_join_guardrail": False,
    }


async def _pin_live_fallback_catalog(
    state: SimpleNLSQLState,
    config: RunnableConfig,
    *,
    company_code: str,
    connection_id: str,
    effective_tables: list[str],
    pins: dict[str, Any],
) -> dict[str, Any]:
    from simple_nlsql.settings import SIMPLE_NLSQL_JOIN_POLICY

    snapshot_dir = snapshot_dir_for(company_code, connection_id)
    schema_path = snapshot_dir / "schema.txt"
    configurable = (config or {}).get("configurable") or {}
    connection = configurable.get("connection")
    db = configurable.get("db")
    user = configurable.get("user")
    pin_kwargs = _write_pin_metadata_kwargs(pins)

    if schema_path.is_file():
        snapshot = load_snapshot(snapshot_dir)
        stale_scope = not _snapshot_covers_effective_tables(snapshot, effective_tables)
        stale_pins = not _live_cache_matches_pins(snapshot.meta, pins)
        if stale_scope or stale_pins:
            reason = "rbac_scope" if stale_scope else "catalog_pins"
            logger.warning(
                "[snapshot_pin] stale live snapshot (%s); re-exporting dir=%s tables=%d",
                reason,
                snapshot_dir,
                len(effective_tables),
            )
            if connection is None:
                raise ValueError(
                    "snapshot_pin stale rebuild requires connection in graph config"
                )
            snapshot = await _export_snapshot(
                connection=connection,
                effective_tables=effective_tables,
                snapshot_dir=snapshot_dir,
                db=db,
                user=user,
                table_count=len(effective_tables),
                pin_kwargs=pin_kwargs,
            )
            logger.info(
                "[snapshot_pin] rebuilt stale live snapshot_id=%s tables=%d dir=%s",
                snapshot.meta.snapshot_id,
                snapshot.meta.table_count,
                snapshot_dir,
            )
        else:
            await adispatch_custom_event(
                "schema_snapshot_loading",
                {
                    "snapshot_id": snapshot.meta.snapshot_id,
                    "table_count": snapshot.meta.table_count,
                    "cache": "hit",
                    "catalog_source": "live_fallback",
                },
            )
            logger.info(
                "[snapshot_pin] loaded existing live snapshot_id=%s tables=%d dir=%s",
                snapshot.meta.snapshot_id,
                snapshot.meta.table_count,
                snapshot_dir,
            )
    else:
        if connection is None:
            raise ValueError("snapshot_pin export on miss requires connection in graph config")
        snapshot = await _export_snapshot(
            connection=connection,
            effective_tables=effective_tables,
            snapshot_dir=snapshot_dir,
            db=db,
            user=user,
            table_count=len(effective_tables),
            pin_kwargs=pin_kwargs,
        )
        logger.info(
            "[snapshot_pin] exported live snapshot_id=%s tables=%d dir=%s",
            snapshot.meta.snapshot_id,
            snapshot.meta.table_count,
            snapshot_dir,
        )

    await adispatch_custom_event(
        "schema_explorer_started",
        {
            "snapshot_id": snapshot.meta.snapshot_id,
            "table_count": snapshot.meta.table_count,
            "effective_tables": len(effective_tables),
            "catalog_source": "live_fallback",
        },
    )

    return {
        **pins,
        "snapshot_id": snapshot.meta.snapshot_id,
        "catalog_source": "live_fallback",
        "join_execution_policy": SIMPLE_NLSQL_JOIN_POLICY,
        "skip_join_guardrail": False,
        "db_type": snapshot.meta.dialect,
        "sql_dialect": snapshot.meta.dialect,
    }


async def snapshot_pin_node(
    state: SimpleNLSQLState,
    config: RunnableConfig,
) -> dict:
    company_code = str(state.get("company_code") or "")
    connection_id = state.get("connection_id") or ""
    effective_tables = resolve_explorer_tables(state)
    if not effective_tables:
        effective_tables = list(state.get("effective_tables") or [])
    if not company_code or not connection_id:
        raise ValueError("snapshot_pin requires company_code and connection_id")
    if not effective_tables:
        raise ValueError("snapshot_pin requires non-empty effective_tables (RBAC)")

    pins = await _resolve_pins(
        state,
        config,
        company_code=company_code,
        connection_id=str(connection_id),
        effective_tables=effective_tables,
    )
    catalog_source = str(pins.get("catalog_source") or "")

    if catalog_source == "metakb":
        return await _pin_metakb_catalog(pins=pins, effective_tables=effective_tables)

    if catalog_source == "jev_luna":
        return await _pin_jev_luna_catalog(pins=pins, effective_tables=effective_tables)

    if catalog_source == "kb_chat":
        from simple_nlsql.settings import SIMPLE_NLSQL_JOIN_POLICY

        return {
            **pins,
            "join_execution_policy": SIMPLE_NLSQL_JOIN_POLICY,
            "skip_join_guardrail": False,
        }

    if catalog_source == "unavailable":
        return await _pin_unavailable_catalog()

    if catalog_source == "live_fallback":
        return await _pin_live_fallback_catalog(
            state,
            config,
            company_code=company_code,
            connection_id=str(connection_id),
            effective_tables=effective_tables,
            pins=pins,
        )

    raise ValueError(f"snapshot_pin received unsupported catalog_source={catalog_source!r}")
