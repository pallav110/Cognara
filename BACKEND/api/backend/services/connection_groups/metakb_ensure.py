"""Stage 3 — ensure MetaKB metadata catalogs for group members."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from metakb.query.readiness import resolve_readiness
from metakb.storage.identity import is_metakb_supported_connection
from metakb.sync.manual import request_manual_metakb_sync
from models import Connection

logger = logging.getLogger(__name__)


@dataclass
class MemberMetakbStatus:
    connection_id: int
    supported: bool
    metadata_ready: bool
    enqueued: bool = False
    deduplicated: bool = False
    error: Optional[str] = None
    blocking_reasons: List[str] = field(default_factory=list)


@dataclass
class MetakbEnsureResult:
    all_ready: bool
    members: List[MemberMetakbStatus] = field(default_factory=list)
    message: Optional[str] = None


async def member_metakb_readiness(
    db: AsyncSession,
    connection: Connection,
) -> MemberMetakbStatus:
    company_code = str(getattr(connection, "company_code", "") or "").strip()
    if not is_metakb_supported_connection(connection):
        # Unsupported engines (e.g. some file sources): treat as ready-enough for chat
        # using legacy TableInfo path; do not block the group.
        return MemberMetakbStatus(
            connection_id=int(connection.id),
            supported=False,
            metadata_ready=True,
            blocking_reasons=["engine_unsupported_skipped"],
        )

    if not company_code:
        return MemberMetakbStatus(
            connection_id=int(connection.id),
            supported=True,
            metadata_ready=False,
            error="missing_company_code",
            blocking_reasons=["missing_company_code"],
        )

    readiness = await resolve_readiness(
        db,
        company_code=company_code,
        connection_id=int(connection.id),
    )
    return MemberMetakbStatus(
        connection_id=int(connection.id),
        supported=True,
        metadata_ready=bool(getattr(readiness, "metadata_ready", False)),
        blocking_reasons=list(getattr(readiness, "blocking_reasons", ()) or ()),
    )


async def ensure_group_metakb(
    db: AsyncSession,
    connections: Sequence[Connection],
) -> MetakbEnsureResult:
    """Ensure metadata catalogs exist; enqueue sync for members that are not ready."""
    statuses: List[MemberMetakbStatus] = []

    for connection in connections:
        # Document connectors have no warehouse catalog.
        if str(getattr(connection, "type", "") or "").lower() == "document":
            continue
        status = await member_metakb_readiness(db, connection)
        if status.metadata_ready:
            statuses.append(status)
            continue

        try:
            result = await request_manual_metakb_sync(db, connection=connection, mode="schema")
            status.enqueued = bool(result.enqueued or result.sync_pending or result.sync_active)
            status.deduplicated = bool(result.deduplicated)
        except Exception as exc:
            logger.warning(
                "metakb_ensure_failed connection_id=%s error=%s",
                connection.id,
                exc,
            )
            status.error = str(exc)
        statuses.append(status)

    all_ready = all(s.metadata_ready for s in statuses)
    return MetakbEnsureResult(
        all_ready=all_ready,
        members=statuses,
        message=(
            "MetaKB ready for all members"
            if all_ready
            else "MetaKB sync in progress for one or more members"
        ),
    )


def statuses_to_dict(result: MetakbEnsureResult) -> Dict[str, Any]:
    return {
        "all_ready": result.all_ready,
        "message": result.message,
        "members": [
            {
                "connection_id": m.connection_id,
                "supported": m.supported,
                "metadata_ready": m.metadata_ready,
                "enqueued": m.enqueued,
                "deduplicated": m.deduplicated,
                "error": m.error,
                "blocking_reasons": m.blocking_reasons,
            }
            for m in result.members
        ],
    }
