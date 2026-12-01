"""Rebuild shared Spice spicepod from all connection groups."""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from models import ConnectionGroup, ConnectionGroupMember

_log = logging.getLogger("services.connection_groups.spice_sync")


async def sync_runtime_spicepod(db: AsyncSession) -> Dict[str, Any]:
    """Merge every group's datasets into one spicepod.yaml and write it.

    Isolation between groups is enforced at SQL execute time (allowlist), not
    by separate Spice runtimes. No-ops when Spice is disabled or
    ``SPICE_SPICEPOD_DIR`` is unset.
    """
    try:
        from config import settings
        from services.spice_client import spice_enabled
    except Exception as exc:
        _log.warning("[spice_sync] import failed: %s", exc)
        return {"status": "skipped", "reason": "import_failed"}

    if not spice_enabled():
        return {"status": "skipped", "reason": "spice_disabled"}

    out_dir = (getattr(settings, "SPICE_SPICEPOD_DIR", None) or "").strip()
    if not out_dir:
        return {"status": "skipped", "reason": "no_spicepod_dir"}

    from services.connection_groups.chat_binding import (
        build_group_schema_card,
        list_member_connections,
    )
    from services.connection_groups.spicepod import (
        build_spicepod_document,
        write_spicepod_bundle,
    )

    result = await db.execute(
        select(ConnectionGroup).options(
            selectinload(ConnectionGroup.members).selectinload(
                ConnectionGroupMember.connection
            ),
            selectinload(ConnectionGroup.join_edges),
        )
    )
    groups: List[ConnectionGroup] = list(result.scalars().unique().all())

    datasets_by_name: Dict[str, Dict[str, Any]] = {}
    env_secrets: Dict[str, str] = {}
    catalog: List[Dict[str, Any]] = []
    group_ids: List[int] = []
    errors: List[str] = []

    for group in groups:
        connections = list_member_connections(group)
        if not connections:
            continue
        schema_card: Optional[Dict[str, Any]] = None
        try:
            schema_card = await build_group_schema_card(db, group)
        except Exception as exc:
            msg = f"group_id={group.id} schema_card failed: {exc}"
            _log.warning("[spice_sync] %s", msg)
            errors.append(msg)

        try:
            spicepod, secrets, cat = build_spicepod_document(
                group,
                connections,
                schema_card=schema_card,
            )
        except Exception as exc:
            msg = f"group_id={group.id} build failed: {exc}"
            _log.error("[spice_sync] %s", msg)
            errors.append(msg)
            continue

        for ds in spicepod.get("datasets") or []:
            name = str(ds.get("name") or "").strip()
            if name:
                datasets_by_name[name] = ds
        env_secrets.update(secrets)
        catalog.extend(cat)
        group_ids.append(int(group.id))

    merged = {
        "version": "v2",
        "kind": "Spicepod",
        "name": "proactive_groups",
        "secrets": [
            {
                "from": "env",
                "name": "env",
                "params": {"file_path": "./.env"},
            }
        ],
        "datasets": sorted(datasets_by_name.values(), key=lambda d: str(d.get("name") or "")),
    }

    try:
        path = write_spicepod_bundle(
            out_dir,
            merged,
            env_secrets,
            merge_dotenv=True,
        )
    except Exception as exc:
        _log.error("[spice_sync] write failed dir=%s: %s", out_dir, exc)
        return {
            "status": "error",
            "reason": "write_failed",
            "error": str(exc),
            "groups": group_ids,
            "errors": errors,
        }

    _log.info(
        "[spice_sync] wrote path=%s groups=%d datasets=%d",
        path,
        len(group_ids),
        len(datasets_by_name),
    )
    return {
        "status": "ok",
        "path": str(path),
        "groups": group_ids,
        "datasets": len(datasets_by_name),
        "dataset_names": sorted(datasets_by_name.keys()),
        "errors": errors,
        "note": (
            "Spice pods-watcher should load dataset changes. "
            "The compose Spice wrapper restarts when .spice_secrets_changed updates."
        ),
    }


async def sync_runtime_spicepod_safe(db: AsyncSession) -> Dict[str, Any]:
    """Best-effort sync — never raises into API handlers."""
    try:
        return await sync_runtime_spicepod(db)
    except Exception as exc:
        _log.exception("[spice_sync] unexpected failure: %s", exc)
        return {"status": "error", "reason": "unexpected", "error": str(exc)}
