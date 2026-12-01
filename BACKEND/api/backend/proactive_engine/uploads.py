"""Turn files uploaded with a chat message into jobs on a bound document connector.

Files go to S3 and are queued on ``doc_intel_ingest`` immediately; the chat
turn does not wait for parsing. The router sees the source as ``indexing``
until the first file completes.

Uploads never create a new connection. They land on the session's document
connector, or on a document member of the bound group.
"""
from __future__ import annotations

from pathlib import Path
from typing import Optional

from fastapi import HTTPException, UploadFile
from sqlalchemy.ext.asyncio import AsyncSession

from models import ChatSession, Connection, User
from proactive_engine.tracing import log_stage

# One list, shared with the citation formatter and the upload router.
# A local copy here had drifted from both: this path refused `.pptx`,
# `.txt` and `.md` while the rest of the pipeline could cite them.
from document_intelligence.file_types import DOCUMENT_UPLOAD_EXTENSIONS

_DOCUMENT_MAX_BYTES = int(100 * 1024 * 1024)


async def _validate(upload: UploadFile) -> None:
    ext = Path(upload.filename or "").suffix.lower()
    if ext not in DOCUMENT_UPLOAD_EXTENSIONS:
        supported = ", ".join(sorted(DOCUMENT_UPLOAD_EXTENSIONS))
        raise HTTPException(
            status_code=400,
            detail=f"{upload.filename}: unsupported file type. Supported: {supported}.",
        )
    data = await upload.read()
    if len(data) > _DOCUMENT_MAX_BYTES:
        raise HTTPException(status_code=400, detail=f"{upload.filename}: max supported size is 100MB.")
    await upload.seek(0)


_WRITE_CONNECTION_PERMISSIONS = frozenset({"edit", "delete"})


async def _writable_document(db: AsyncSession, *, user: User, connection: Connection) -> bool:
    from utils.permissions import calculate_connection_permission

    permission = await calculate_connection_permission(user, connection, db)
    return permission in _WRITE_CONNECTION_PERMISSIONS


async def _bound_document_connection(
    db: AsyncSession, *, session: ChatSession, explicit_connection_id: Optional[int], user: User
) -> Optional[Connection]:
    from utils.permissions import get_accessible_connection_or_raise

    visible: list[Connection] = []
    if getattr(session, "group_id", None):
        from services.connection_groups.chat_binding import (
            list_accessible_document_members,
            load_group_with_members,
        )

        group = await load_group_with_members(db, int(session.group_id), user_id=user.id)
        visible = await list_accessible_document_members(db, group, current_user=user)
    elif getattr(session, "connection_id", None):
        connection = await get_accessible_connection_or_raise(
            db, connection_id=int(session.connection_id), current_user=user
        )
        if str(connection.type or "").lower() == "document":
            visible = [connection]

    writable = [conn for conn in visible if await _writable_document(db, user=user, connection=conn)]

    if explicit_connection_id:
        match = next((c for c in visible if int(c.id) == int(explicit_connection_id)), None)
        if match is None:
            raise HTTPException(
                status_code=400,
                detail="document_connection_id must be a document connector bound to this chat.",
            )
        if match not in writable:
            raise HTTPException(
                status_code=403,
                detail="You need edit access to this document connection to change it.",
            )
        return match
    if visible and not writable:
        raise HTTPException(
            status_code=403,
            detail="You need edit access to a document connection in this chat to upload files.",
        )
    return writable[0] if writable else None


async def ingest_uploads(
    db: AsyncSession,
    *,
    user: User,
    session: ChatSession,
    files: list[UploadFile],
    document_connection_id: Optional[int] = None,
) -> tuple[Optional[int], list[dict]]:
    """Upload + enqueue every file; returns (document connection id, queued jobs)."""
    if not files:
        return None, []
    from document_intelligence import ingest as doc_ingest
    from services.s3_storage import upload_company_document_to_s3_with_key

    company_code = str(getattr(user, "company_id", "") or "")
    if not company_code:
        raise HTTPException(status_code=400, detail="User company_id is required for document uploads.")
    for upload in files:
        await _validate(upload)

    connection = await _bound_document_connection(
        db, session=session, explicit_connection_id=document_connection_id, user=user
    )
    if connection is None:
        raise HTTPException(
            status_code=400,
            detail="This chat has no document connector. Add files on a document connection, or include one in the group.",
        )

    queued: list[dict] = []
    for upload in files:
        _url, key = await upload_company_document_to_s3_with_key(company_code, "doc_intel", upload)
        result = await doc_ingest.enqueue_ingest_for_connection(
            db,
            connection=connection,
            company_code=company_code,
            user_id=user.id,
            file_locator=key,
            filename=upload.filename,
        )
        queued.append({"filename": upload.filename, "job_id": result.get("job_id"), "status": result.get("status")})
    log_stage("uploads_queued", connection_id=connection.id, session_id=session.id, files=len(queued))
    return connection.id, queued
