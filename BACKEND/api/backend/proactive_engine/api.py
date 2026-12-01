"""HTTP surface for the Proactive Engine.

POST /chat/stream                 one endpoint for every chat turn (multipart)
POST /chat/sessions               create a session bound to one connection XOR one group
GET  /chat/sessions/{id}/sources  bound sources + readiness (group members expand here)
"""
from __future__ import annotations

import asyncio
import json
from contextlib import suppress
from typing import Any, AsyncIterator, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from config.database import get_db
from core.dependencies import get_current_user
from models import User
from proactive_engine import sse
from proactive_engine.config import get_engine_settings
from proactive_engine.engine import TurnRunner
from proactive_engine.executors import EngineContext
from proactive_engine.sources import bind_or_create_session, list_sources, load_bound_session
from proactive_engine.tracing import log_stage, new_trace_id, trace_scope
from proactive_engine.uploads import ingest_uploads

router = APIRouter(prefix="/chat", tags=["Proactive Engine"])

_HEARTBEAT_S = 10.0


async def _user_for_turn(db: AsyncSession, user_id: int) -> User:
    """Load User on the stream turn session.

    ``get_current_user`` is bound to the request-scoped ``get_db`` session, which
    closes as soon as we return ``StreamingResponse``. The ORM user is then
    expired/detached and attribute access raises DetachedInstanceError.
    """
    row = (await db.execute(select(User).where(User.id == int(user_id)))).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=401, detail="User not found")
    return row


def _optional_int(raw: Optional[str]) -> Optional[int]:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text or not text.lstrip("-").isdigit():
        return None
    value = int(text)
    return value if value > 0 else None


def _str_list(raw: Optional[str]) -> list[str]:
    if not raw:
        return []
    text = raw.strip()
    if text.startswith("["):
        try:
            return [str(v) for v in json.loads(text)]
        except ValueError:
            return []
    return [v.strip() for v in text.split(",") if v.strip()]


class SessionCreate(BaseModel):
    session_name: Optional[str] = None
    connection_id: Optional[int] = Field(default=None)
    group_id: Optional[int] = Field(default=None)


def _source_view(source: Any) -> dict[str, Any]:
    return {
        "id": source.row_id,
        "key": source.key,
        "kind": source.kind,
        "name": source.name,
        "engine": source.engine,
        "connection_id": source.connection_id,
        "group_id": source.group_id,
        "readiness": source.readiness,
        "pending_clarification": source.pending_interrupt,
        "profile": source.profile,
    }


@router.post("/sessions")
async def create_session(
    body: SessionCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    session = await bind_or_create_session(
        db,
        user=current_user,
        connection_id=body.connection_id,
        group_id=body.group_id,
        name=body.session_name,
    )
    sources = await list_sources(db, user=current_user, session=session)
    return {
        "id": session.id,
        "session_name": session.session_name,
        "connection_id": session.connection_id,
        "group_id": session.group_id,
        "sources": [_source_view(s) for s in sources],
    }


@router.get("/sessions/{session_id}/sources")
async def get_sources(
    session_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    session = await load_bound_session(db, user=current_user, session_id=session_id)
    sources = await list_sources(db, user=current_user, session=session)
    return {
        "session_id": session.id,
        "connection_id": session.connection_id,
        "group_id": session.group_id,
        "sources": [_source_view(s) for s in sources],
    }


async def _with_heartbeat(producer: AsyncIterator[str]) -> AsyncIterator[str]:
    """Run the whole turn in one task (stable contextvars) and heartbeat the client."""
    queue: asyncio.Queue = asyncio.Queue()
    done = object()

    async def _pump() -> None:
        try:
            async for frame in producer:
                await queue.put(frame)
        finally:
            await queue.put(done)

    task = asyncio.create_task(_pump())
    yield ": stream-open\n\n"
    try:
        while True:
            try:
                item = await asyncio.wait_for(queue.get(), timeout=_HEARTBEAT_S)
            except asyncio.TimeoutError:
                yield ": keep-alive\n\n"
                continue
            if item is done:
                break
            yield item
        await task
    finally:
        if not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await task


def _parse_prior_chunk_ids(raw: Optional[str]) -> Optional[list[str]]:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = [part.strip() for part in text.split(",")]
    if not isinstance(parsed, list):
        return None
    out = [str(item).strip() for item in parsed if str(item).strip()]
    return out or None


def _normalize_detail_level(raw: Optional[str]) -> str:
    level = str(raw or "standard").strip().lower()
    if level in {"concise", "standard", "elaborate"}:
        return level
    return "standard"


@router.post("/stream")
async def chat_stream(
    request: Request,
    message: str = Form(""),
    session_id: Optional[int] = Form(None),
    session_name: Optional[str] = Form(None),
    connection_id: Optional[str] = Form(None),
    group_id: Optional[str] = Form(None),
    document_connection_id: Optional[int] = Form(None),
    source_keys: Optional[str] = Form(None),
    detail_level: Optional[str] = Form(None),
    prior_answer: Optional[str] = Form(None),
    prior_chunk_ids: Optional[str] = Form(None),
    user_message: Optional[str] = Form(None),
    files: Optional[list[UploadFile]] = File(None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Single chat entrypoint. Bind is connection_id XOR group_id, same as /new-nl-sql/stream."""
    settings = get_engine_settings()
    if not settings.enabled:
        raise HTTPException(status_code=503, detail="Proactive Engine is disabled (PROACTIVE_ENGINE_ENABLED=0)")
    files = [f for f in (files or []) if getattr(f, "filename", None)]
    if len(files) > settings.upload_max_files:
        raise HTTPException(status_code=400, detail=f"At most {settings.upload_max_files} files per message")
    text = (message or "").strip()
    if not text and not files:
        raise HTTPException(status_code=400, detail="message cannot be empty")

    resolved_detail_level = _normalize_detail_level(detail_level)
    resolved_prior_answer = (prior_answer or "").strip() or None
    resolved_prior_chunk_ids = _parse_prior_chunk_ids(prior_chunk_ids)
    resolved_user_message = (user_message or "").strip() or None
    if resolved_detail_level != "elaborate":
        resolved_prior_answer = None
        resolved_prior_chunk_ids = None

    trace_id = str(request.headers.get("x-request-id") or "") or new_trace_id()
    with trace_scope(trace_id):
        session = await bind_or_create_session(
            db,
            user=current_user,
            session_id=session_id,
            connection_id=_optional_int(connection_id),
            group_id=_optional_int(group_id),
            name=session_name or (text[:80] if text else (files[0].filename if files else None)),
        )
        doc_connection_id, queued = await ingest_uploads(
            db,
            user=current_user,
            session=session,
            files=files,
            document_connection_id=document_connection_id,
        )
        log_stage("request", session_id=session.id, uploads=len(queued), has_message=bool(text))

    session_pk = session.id
    # Read while request ``db`` is still open (objects expire when that session closes).
    turn_user_id = int(current_user.id)
    forced = _str_list(source_keys) or None

    async def turn() -> AsyncIterator[str]:
        from config.database import db_manager

        with trace_scope(trace_id):
            yield sse.sse({"type": "session", "session_id": session_pk, "trace_id": trace_id})
            if queued:
                yield sse.sse({"type": "upload_queued", "document_connection_id": doc_connection_id, "files": queued})
            if not text:
                yield sse.complete(session_id=session_pk, message_id=None, trace_id=trace_id)
                return
            try:
                async with db_manager.SessionLocal() as turn_db:
                    turn_user = await _user_for_turn(turn_db, turn_user_id)
                    turn_session = await load_bound_session(turn_db, user=turn_user, session_id=session_pk)
                    ctx = EngineContext(
                        request=request,
                        user=turn_user,
                        parent_session_id=session_pk,
                        trace_id=trace_id,
                        detail_level=resolved_detail_level,
                        prior_answer=resolved_prior_answer,
                        prior_chunk_ids=resolved_prior_chunk_ids,
                    )
                    runner = TurnRunner(
                        db=turn_db,
                        ctx=ctx,
                        session=turn_session,
                        question=text,
                        forced_source_keys=forced,
                        user_display_message=resolved_user_message,
                    )
                    async for frame in runner.run():
                        yield frame
            except HTTPException as exc:
                detail = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
                log_stage("turn_error", status=exc.status_code, error=detail)
                yield sse.error(detail, trace_id=trace_id)
            except Exception as exc:  # noqa: BLE001
                log_stage("turn_error", error=f"{type(exc).__name__}: {exc}")
                yield sse.error("Something went wrong while answering. Please try again.", trace_id=trace_id)

    return StreamingResponse(
        _with_heartbeat(turn()),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
            "X-Trace-Id": trace_id,
        },
    )
