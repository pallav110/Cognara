"""Knowledge sources for a chat bound to one connection or one group.

Profiles are deterministic and DB-only (no connection pools, no LLM) so the
router can decide quickly: document filenames + semantic profile, MetaKB table
names for databases, member engines for connection groups.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Optional

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models import (
    ChatSession,
    Connection,
    DocIntelIngestJob,
    EngineMemory,
    MetaKBDatabase,
    MetaKBTable,
    User,
)
from proactive_engine.tracing import log_stage

_log = logging.getLogger("proactive.engine.sources")

KIND_DATABASE = "connection"
KIND_GROUP = "group"
KIND_DOCUMENT = "document"

READY = "ready"
INDEXING = "indexing"
UNAVAILABLE = "unavailable"

_MAX_PROFILE_TABLES = 80


@dataclass
class KnowledgeSource:
    row_id: int
    kind: str
    name: str
    engine: str
    connection_id: Optional[int] = None
    group_id: Optional[int] = None
    branch_session_id: Optional[int] = None
    pending_interrupt: bool = False
    readiness: str = READY
    profile: dict[str, Any] = field(default_factory=dict)

    @property
    def key(self) -> str:
        if self.kind == KIND_GROUP:
            return f"group:{self.group_id}"
        prefix = "doc" if self.kind == KIND_DOCUMENT else "db"
        return f"{prefix}:{self.connection_id}"

    def summary_for_router(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "kind": "documents" if self.kind == KIND_DOCUMENT else (
                "multi_database" if self.kind == KIND_GROUP else "database"
            ),
            "name": self.name,
            "engine": self.engine,
            "readiness": self.readiness,
            **self.profile,
        }


def _company(user: User) -> str:
    return str(getattr(user, "company_id", "") or "")


async def load_bound_session(db: AsyncSession, *, user: User, session_id: int) -> ChatSession:
    session = (
        await db.execute(
            select(ChatSession).where(ChatSession.id == int(session_id), ChatSession.user_id == user.id)
        )
    ).scalar_one_or_none()
    if session is None:
        raise HTTPException(status_code=404, detail="Chat session not found")
    if str(session.company_code or "") != _company(user):
        raise HTTPException(status_code=409, detail="Conversation company scope mismatch")
    if getattr(session, "parent_session_id", None):
        raise HTTPException(status_code=409, detail="This conversation is an internal branch, not a chat.")
    if not getattr(session, "connection_id", None) and not getattr(session, "group_id", None):
        raise HTTPException(
            status_code=409,
            detail="This conversation is not bound to a connection or group.",
        )
    return session


async def bind_or_create_session(
    db: AsyncSession,
    *,
    user: User,
    session_id: Optional[int] = None,
    connection_id: Optional[int] = None,
    group_id: Optional[int] = None,
    name: Optional[str] = None,
) -> ChatSession:
    """Same bind as /chat-sessions and /new-nl-sql/stream: one connection XOR one group."""
    has_connection = connection_id is not None
    has_group = group_id is not None
    if has_connection and has_group:
        raise HTTPException(status_code=400, detail="Provide exactly one of connection_id or group_id")

    if session_id is not None:
        session = await load_bound_session(db, user=user, session_id=int(session_id))
        if has_connection and int(session.connection_id or 0) != int(connection_id):
            raise HTTPException(status_code=409, detail="Conversation is bound to a different connection")
        if has_group and int(session.group_id or 0) != int(group_id):
            raise HTTPException(status_code=409, detail="Conversation is bound to a different group")
        return session

    if has_connection == has_group:
        raise HTTPException(status_code=400, detail="A connection_id or group_id is required")

    company = _company(user)
    if has_group:
        from services.connection_groups.chat_binding import ensure_group_session, load_group_with_members

        group = await load_group_with_members(db, int(group_id), user_id=user.id)
        session = await ensure_group_session(
            user_id=user.id, company_code=company, group=group, session_id=None, db=db
        )
        if name:
            session.session_name = name[:255]
        await db.commit()
        await db.refresh(session)
        log_stage("session_created", session_id=session.id, user_id=user.id, group_id=group.id)
        return session

    from utils.permissions import get_accessible_connection_or_raise

    connection = await get_accessible_connection_or_raise(
        db, connection_id=int(connection_id), current_user=user
    )
    if connection.company_code and connection.company_code != company:
        raise HTTPException(status_code=409, detail="Connection company scope mismatch")
    session = ChatSession(
        user_id=user.id,
        session_name=(name or connection.connection_name or "New chat")[:255],
        connection_id=connection.id,
        group_id=None,
        company_code=company,
        database_name=connection.database,
        schema_name=connection.schema_name,
        scope_status="ready",
        is_active=1,
    )
    db.add(session)
    await db.commit()
    await db.refresh(session)
    log_stage("session_created", session_id=session.id, user_id=user.id, connection_id=connection.id)
    return session


# Kept as aliases so older engine call sites / tests keep compiling during the cutover.
load_unified_session = load_bound_session


async def create_unified_session(
    db: AsyncSession,
    *,
    user: User,
    name: Optional[str] = None,
    connection_id: Optional[int] = None,
    group_id: Optional[int] = None,
) -> ChatSession:
    return await bind_or_create_session(
        db, user=user, connection_id=connection_id, group_id=group_id, name=name
    )


def _binding_slot(session: ChatSession) -> tuple[str, Optional[int], Optional[int]]:
    """A unified chat is bound to one connection XOR one group, same as /chat-sessions."""
    if getattr(session, "group_id", None):
        return KIND_GROUP, None, int(session.group_id)
    if getattr(session, "connection_id", None):
        return KIND_DATABASE, int(session.connection_id), None
    raise HTTPException(
        status_code=409,
        detail="This conversation is not bound to a connection or group.",
    )


def _memory_key(session: ChatSession, source: KnowledgeSource) -> str:
    return f"branch:{session.id}:{source.key}"


async def _load_branch_state(db: AsyncSession, session: ChatSession, source: KnowledgeSource) -> None:
    row = (
        await db.execute(
            select(EngineMemory).where(
                EngineMemory.company_code == (session.company_code or ""),
                EngineMemory.source_signature == _memory_key(session, source),
            )
        )
    ).scalar_one_or_none()
    if row is None:
        return
    if row.hits:
        source.branch_session_id = int(row.hits)
    source.pending_interrupt = (row.answer_text or "") == "1"


async def _save_branch_state(db: AsyncSession, session: ChatSession, source: KnowledgeSource) -> None:
    key = _memory_key(session, source)
    row = (
        await db.execute(
            select(EngineMemory).where(
                EngineMemory.company_code == (session.company_code or ""),
                EngineMemory.source_signature == key,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        row = EngineMemory(
            company_code=session.company_code or "",
            user_id=session.user_id,
            source_signature=key,
            question_text=source.key,
            question_terms="",
            answer_text="1" if source.pending_interrupt else "0",
            hits=int(source.branch_session_id or 0),
        )
        db.add(row)
    else:
        row.hits = int(source.branch_session_id or 0)
        row.answer_text = "1" if source.pending_interrupt else "0"
    await db.commit()


async def _document_profile(db: AsyncSession, connection: Connection) -> tuple[str, dict[str, Any]]:
    jobs = (
        await db.execute(
            select(DocIntelIngestJob)
            .where(DocIntelIngestJob.connection_id == connection.id)
            .order_by(DocIntelIngestJob.created_at.asc())
        )
    ).scalars().all()
    completed = [j for j in jobs if j.status == "completed"]
    pending = [j for j in jobs if j.status in {"queued", "processing"}]
    from document_intelligence.query_service import canonical_index_dir

    documents = []
    indexed = 0
    for job in jobs:
        prof = job.semantic_profile_json if isinstance(job.semantic_profile_json, dict) else {}
        index_ready = False
        if job.status == "completed":
            index_dir = canonical_index_dir(job)
            index_ready = index_dir.is_dir() and (index_dir / "chunks.json").exists()
            if index_ready:
                indexed += 1
        documents.append(
            {
                "filename": job.filename,
                "status": job.status,
                "pages": job.pages_count,
                "summary": prof.get("summary"),
                "topics": (prof.get("topics") or prof.get("headings") or [])[:12],
                "entities": (prof.get("entities") or [])[:12],
                "enrichment": job.enrich_status,
                "index_ready": index_ready,
            }
        )
    if indexed:
        readiness = READY
    elif pending or completed:
        # SQL says completed, but this host has no BM25 artifacts yet (or ingest still running).
        readiness = INDEXING
    else:
        readiness = UNAVAILABLE
    return readiness, {
        "documents": documents,
        "completed_documents": len(completed),
        "indexed_documents": indexed,
        "indexing_documents": len(pending) + max(0, len(completed) - indexed),
    }


async def _database_profile(db: AsyncSession, connection: Connection) -> tuple[str, dict[str, Any]]:
    meta_db = (
        await db.execute(
            select(MetaKBDatabase).where(
                MetaKBDatabase.connection_id == connection.id,
                MetaKBDatabase.is_active == 1,
            )
        )
    ).scalars().first()
    tables: list[str] = []
    if meta_db is not None:
        rows = (
            await db.execute(
                select(MetaKBTable.name, MetaKBTable.display_name, MetaKBTable.description)
                .where(MetaKBTable.database_id == meta_db.id, MetaKBTable.active == 1)
                .order_by(MetaKBTable.database_position.asc())
                .limit(_MAX_PROFILE_TABLES)
            )
        ).all()
        for name, display, desc in rows:
            label = display or name
            tables.append(f"{label}: {desc[:80]}" if desc else str(label))
    # Uncatalogued DBs still answer: the NL-SQL path handles MetaKB/KB readiness itself.
    readiness = UNAVAILABLE if getattr(connection, "is_deleted", 0) else READY
    return readiness, {
        "database": connection.database,
        "tables": tables,
        "catalog": "metakb" if tables else "pending",
    }


async def _source_from_connection(
    db: AsyncSession, *, user: User, connection: Connection
) -> KnowledgeSource:
    if str(connection.type or "").lower() == "document":
        readiness, profile = await _document_profile(db, connection)
        return KnowledgeSource(
            row_id=connection.id,
            kind=KIND_DOCUMENT,
            name=connection.connection_name or connection.database or f"document {connection.id}",
            engine="document",
            connection_id=connection.id,
            readiness=readiness,
            profile=profile,
        )
    readiness, profile = await _database_profile(db, connection)
    return KnowledgeSource(
        row_id=connection.id,
        kind=KIND_DATABASE,
        name=connection.connection_name or connection.database or f"source {connection.id}",
        engine=str(connection.type or "mysql").lower(),
        connection_id=connection.id,
        readiness=readiness,
        profile=profile,
    )


async def list_sources(db: AsyncSession, *, user: User, session: ChatSession) -> list[KnowledgeSource]:
    """Sources come from the bound connection or group, never from a per-session list."""
    from utils.permissions import get_accessible_connection_or_raise

    kind, connection_id, group_id = _binding_slot(session)
    out: list[KnowledgeSource] = []
    if kind == KIND_GROUP:
        from services.connection_groups.chat_binding import (
            list_accessible_document_members,
            list_accessible_member_connections,
            load_group_with_members,
        )

        group = await load_group_with_members(db, int(group_id), user_id=user.id)
        # Membership is not a grant: a member whose access has been revoked
        # must not become a queryable source.
        data = await list_accessible_member_connections(db, group, current_user=user)
        docs = await list_accessible_document_members(db, group, current_user=user)
        if len(data) >= 2:
            out.append(
                KnowledgeSource(
                    row_id=group.id,
                    kind=KIND_GROUP,
                    name=group.name,
                    engine="group",
                    group_id=group.id,
                    readiness=READY if group.status in ("active", "pending_metakb") else UNAVAILABLE,
                    profile={
                        "members": [
                            {"name": c.connection_name, "engine": str(c.type or "").lower()} for c in data
                        ],
                        "group_status": group.status,
                    },
                )
            )
        else:
            for connection in data:
                out.append(await _source_from_connection(db, user=user, connection=connection))
        for connection in docs:
            out.append(await _source_from_connection(db, user=user, connection=connection))
    else:
        connection = await get_accessible_connection_or_raise(
            db, connection_id=int(connection_id), current_user=user
        )
        out.append(await _source_from_connection(db, user=user, connection=connection))
    for source in out:
        await _load_branch_state(db, session, source)
    return out


async def ensure_branch_session(
    db: AsyncSession, *, user: User, session: ChatSession, source: KnowledgeSource
) -> int:
    """Hidden standard session the NL-SQL graph uses for this source (history + checkpoints)."""
    if source.branch_session_id:
        return int(source.branch_session_id)
    company = _company(user)
    if source.kind == KIND_GROUP:
        from services.connection_groups.chat_binding import ensure_group_session, load_group_with_members

        group = await load_group_with_members(db, int(source.group_id), user_id=user.id)
        branch = await ensure_group_session(
            user_id=user.id, company_code=company, group=group, session_id=None, db=db
        )
    else:
        from nlsql.agent_core.memory import ensure_session
        from utils.permissions import get_accessible_connection_or_raise

        connection = await get_accessible_connection_or_raise(
            db, connection_id=int(source.connection_id), current_user=user
        )
        branch = await ensure_session(
            user_id=user.id, company_code=company, connection=connection, session_id=None, db=db
        )
    branch.parent_session_id = session.id
    branch.is_active = 0
    branch.session_name = f"[branch {session.id}] {source.name}"[:255]
    source.branch_session_id = branch.id
    await _save_branch_state(db, session, source)
    log_stage("branch_session_created", session_id=session.id, source=source.key, branch_session_id=branch.id)
    return int(branch.id)


async def set_pending_interrupt(
    db: AsyncSession, *, session: ChatSession, source: KnowledgeSource, pending: bool
) -> None:
    source.pending_interrupt = pending
    await _save_branch_state(db, session, source)
