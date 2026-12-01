"""Branch executors: one knowledge source answers one (sub-)question.

Every executor is an async generator yielding ``("sse", frame)`` for live
pass-through (single-source turns), ``("progress", title)`` for multi-source
progress, and exactly one final ``("result", BranchResult)``.

The existing engines stay authoritative:
- database / group -> nlsql.router.stream_query (catalog-direct, KB readiness,
  Spice federation or keyed multi-hop, clarifications, persistence)
- documents        -> routers.connections._build_document_answer_payload
"""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Optional

from fastapi import HTTPException, Request

from models import User
from proactive_engine.config import get_engine_settings
from proactive_engine.sources import (
    INDEXING,
    KIND_DOCUMENT,
    KIND_GROUP,
    READY,
    KnowledgeSource,
)
from proactive_engine.tracing import log_stage

ANSWERED = "answered"
ABSTAINED = "abstained"
CLARIFICATION = "clarification"
PENDING = "pending"
FAILED = "error"


@dataclass
class EngineContext:
    request: Request
    user: User
    parent_session_id: int
    trace_id: str
    history: list[dict[str, Any]] = field(default_factory=list)
    detail_level: str = "standard"
    prior_answer: Optional[str] = None
    prior_chunk_ids: Optional[list[str]] = None


@dataclass
class BranchResult:
    source: KnowledgeSource
    question: str
    status: str
    text: str = ""
    citations: list[dict[str, Any]] = field(default_factory=list)
    analytical: Optional[dict[str, Any]] = None
    final_event: Optional[dict[str, Any]] = None
    interrupt: Optional[dict[str, Any]] = None
    error: Optional[str] = None
    latency_ms: float = 0.0
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def has_evidence(self) -> bool:
        return self.status == ANSWERED and bool(self.text or self.citations or self.analytical)


def _parse_frames(chunk: Any, buffer: str) -> tuple[list[dict[str, Any]], str]:
    text = chunk.decode("utf-8", "replace") if isinstance(chunk, (bytes, bytearray)) else str(chunk)
    buffer += text
    events: list[dict[str, Any]] = []
    while "\n\n" in buffer:
        frame, buffer = buffer.split("\n\n", 1)
        data_lines = [ln[5:].lstrip() for ln in frame.splitlines() if ln.startswith("data:")]
        if not data_lines:
            continue
        try:
            parsed = json.loads("\n".join(data_lines))
        except ValueError:
            continue
        if isinstance(parsed, dict):
            events.append(parsed)
    return events, buffer


def _rewrite_session(event: dict[str, Any], parent_session_id: int) -> dict[str, Any]:
    out = dict(event)
    if "session_id" in out:
        out["session_id"] = parent_session_id
    payload = out.get("payload")
    if isinstance(payload, dict) and "session_id" in payload:
        out["payload"] = {**payload, "session_id": parent_session_id}
    return out


def _analytical_from_final(final: dict[str, Any]) -> Optional[dict[str, Any]]:
    payload = final.get("payload") if isinstance(final.get("payload"), dict) else {}
    sql = str(payload.get("sql_query") or "").strip()
    rows = payload.get("query_result") or payload.get("data") or []
    if not sql and not rows:
        return None
    return {
        "sql": sql or None,
        "rows": rows if isinstance(rows, list) else [],
        "columns": payload.get("columns") or [],
        "column_labels": payload.get("column_labels") or {},
        "rows_count": payload.get("rows_count") or (len(rows) if isinstance(rows, list) else 0),
        "chart": {
            "plot_type": payload.get("plot_type"),
            "x_axis": payload.get("x_axis"),
            "y_axis": payload.get("y_axis"),
            "title": payload.get("chart_title"),
            "summary": payload.get("chart_summary"),
        },
        "response_type": final.get("response_type") or payload.get("response_type"),
    }


async def _spice_ready_for_group(source: KnowledgeSource) -> tuple[bool, str]:
    from services.spice_client import spice_enabled, spice_healthy_cached

    if not spice_enabled():
        return False, "spice_disabled"
    settings = get_engine_settings()
    if not await spice_healthy_cached(ttl_seconds=settings.spice_health_ttl_s):
        return False, "spice_unhealthy"
    return True, "spice_ok"


async def run_database_branch(
    ctx: EngineContext,
    source: KnowledgeSource,
    question: str,
    *,
    branch_session_id: int,
    resume_answer: Optional[str] = None,
    passthrough: bool,
) -> AsyncIterator[tuple[str, Any]]:
    from config.database import db_manager
    from nlsql.router import StreamRequest, stream_query
    from services.spice_client import reset_spice_request_override, set_spice_request_override

    t0 = time.perf_counter()
    spice_token = None
    federation = None
    if source.kind == KIND_GROUP:
        ok, reason = await _spice_ready_for_group(source)
        federation = "spice" if ok else "multi_hop"
        if not ok:
            spice_token = set_spice_request_override(False)
        log_stage("federation_mode", source=source.key, mode=federation, reason=reason)

    body = StreamRequest(
        query=question,
        connection_id=str(source.connection_id) if source.kind != KIND_GROUP else None,
        group_id=str(source.group_id) if source.kind == KIND_GROUP else None,
        session_id=str(branch_session_id),
        resume_answer=resume_answer,
    )
    final: Optional[dict[str, Any]] = None
    interrupt: Optional[dict[str, Any]] = None
    error: Optional[str] = None
    try:
        if db_manager.SessionLocal is None:
            await db_manager.initialize_connection()
        async with db_manager.SessionLocal() as bdb:
            try:
                response = await stream_query(body=body, request=ctx.request, current_user=ctx.user, db=bdb)
            except HTTPException as exc:
                error = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
                response = None
            if response is not None:
                buffer = ""
                async for chunk in response.body_iterator:
                    events, buffer = _parse_frames(chunk, buffer)
                    for event in events:
                        etype = event.get("type")
                        if etype == "final_answer":
                            final = event
                        elif etype == "interrupt_request":
                            interrupt = event
                        elif etype == "error":
                            error = str(event.get("message") or "query failed")
                        elif etype == "complete":
                            continue
                        elif passthrough:
                            yield "sse", _rewrite_session(event, ctx.parent_session_id)
                        elif etype == "thinking":
                            yield "progress", str(event.get("title") or event.get("message") or "")
    except Exception as exc:  # noqa: BLE001
        error = f"{type(exc).__name__}: {exc}"
    finally:
        if spice_token is not None:
            reset_spice_request_override(spice_token)

    latency_ms = round((time.perf_counter() - t0) * 1000, 1)
    meta = {"federation": federation} if federation else {}
    if interrupt is not None:
        result = BranchResult(
            source=source,
            question=question,
            status=CLARIFICATION,
            text=str(interrupt.get("question") or ""),
            interrupt=interrupt,
            latency_ms=latency_ms,
            meta=meta,
        )
    elif final is not None:
        content = str(final.get("content") or (final.get("payload") or {}).get("content") or "").strip()
        analytical = _analytical_from_final(final)
        result = BranchResult(
            source=source,
            question=question,
            status=ANSWERED if (content or analytical) else ABSTAINED,
            text=content,
            analytical=analytical,
            final_event=final,
            latency_ms=latency_ms,
            meta=meta,
        )
    else:
        result = BranchResult(
            source=source,
            question=question,
            status=FAILED,
            error=error or "no answer produced",
            latency_ms=latency_ms,
            meta=meta,
        )
    log_stage(
        "branch_done",
        source=source.key,
        kind=source.kind,
        status=result.status,
        latency_ms=latency_ms,
        rows=(result.analytical or {}).get("rows_count"),
        federation=federation,
        error=result.error,
    )
    yield "result", result


def _label_only_citation(source: KnowledgeSource, label: str) -> dict[str, Any]:
    """A citation with no stored geometry — never synthesises a page or bbox."""
    return {
        "source_key": source.key,
        "connection_id": source.connection_id,
        "filename": "",
        "citation": str(label),
        "page_start": None,
        "page_end": None,
        "heading": "",
        "quote": "",
        "chunk_id": None,
        "score": None,
        "table_cell_citations": [],
        "block_ids": [],
        "passages": [],
    }


def _citation_from_hit(source: KnowledgeSource, hit: dict[str, Any]) -> dict[str, Any]:
    """Build a citation entry from a retrieval hit, carrying stored geometry."""
    return {
        "source_key": source.key,
        "connection_id": source.connection_id,
        "filename": hit.get("filename") or "",
        "citation": hit.get("citation") or "",
        "page_start": hit.get("page_start"),
        "page_end": hit.get("page_end"),
        "heading": hit.get("heading_text") or "",
        "quote": (hit.get("text_preview") or "")[:400],
        "chunk_id": hit.get("chunk_id"),
        "score": hit.get("score"),
        "table_cell_citations": hit.get("table_cell_citations") or [],
        # Stored geometry (bbox + per-block spans) for exact highlighting.
        # Empty when the parser recorded no boxes — never synthesised here.
        "block_ids": hit.get("block_ids") or [],
        "passages": hit.get("passages") or [],
    }


def _citations_from_payload(payload: dict[str, Any], source: KnowledgeSource) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    hits = payload.get("hits") or []
    hit_by_cite: dict[str, dict[str, Any]] = {}
    for hit in hits:
        if not isinstance(hit, dict):
            continue
        cite = str(hit.get("citation") or "").strip()
        if cite and cite not in hit_by_cite:
            hit_by_cite[cite] = hit

    # Scope to the answer's Sources list (evidence-hit subset, Sources order)
    # rather than every retrieval hit in rank order, so the chip numbers the
    # UI shows line up with the Sources bullets each one points at. Geometry
    # is carried through from the matched hit; a Sources label with no matching
    # hit degrades to a label-only entry (no invented page/bbox).
    for label in payload.get("citations") or []:
        hit = hit_by_cite.get(str(label))
        if hit:
            out.append(_citation_from_hit(source, hit))
        else:
            out.append(_label_only_citation(source, str(label)))

    if not out:
        for hit in hits:
            if isinstance(hit, dict):
                out.append(_citation_from_hit(source, hit))

    return out


def _page_label(hit: dict[str, Any]) -> str:
    """Human page range for a hit, e.g. "p.419-420"."""
    start = hit.get("page_start")
    end = hit.get("page_end")
    try:
        start_i = int(start) if start is not None else None
    except (TypeError, ValueError):
        start_i = None
    try:
        end_i = int(end) if end is not None else None
    except (TypeError, ValueError):
        end_i = None
    if start_i is None and end_i is None:
        return ""
    if start_i is None:
        return f"p.{end_i}"
    if end_i is None or end_i == start_i:
        return f"p.{start_i}"
    return f"p.{start_i}-{end_i}"


def _trace_lines(payload: dict[str, Any], source: KnowledgeSource, question: str) -> list[str]:
    """Plain-language narration of what the document branch actually did.

    This is what makes the thought process legible instead of a black box:
    which query was issued, which documents were searched, which chunks came
    back, and which of them were kept as evidence.
    """
    lines: list[str] = []
    meta = payload.get("answer_meta") or {}
    rewritten = str(meta.get("rewritten_query") or "").strip()
    intent = str(meta.get("intent") or "").strip()

    lines.append(f'Question: "{question.strip()}"')
    if intent and intent != "document":
        lines.append(f"Detected intent: {intent}")
    if rewritten:
        lines.append(f"Rewrote the search query to: \"{rewritten}\"")

    docs = payload.get("documents") or []
    names = [str(d.get("filename") or "") for d in docs if isinstance(d, dict) and d.get("filename")]
    if names:
        lines.append(f"Searching {len(names)} indexed document(s): {', '.join(names)}")

    hits = [h for h in (payload.get("hits") or []) if isinstance(h, dict)]
    if hits:
        mode = str(payload.get("effective_mode") or payload.get("requested_mode") or "").strip()
        top_score = payload.get("top_score")
        head = f"Retrieved {len(hits)} candidate passages"
        if mode:
            head += f" using {mode} search"
        if top_score is not None:
            try:
                head += f" (best score {float(top_score):.3f})"
            except (TypeError, ValueError):
                pass
        lines.append(head + ".")
        for i, hit in enumerate(hits[:8], start=1):
            bits: list[str] = [f"  #{i}"]
            page = _page_label(hit)
            if page:
                bits.append(page)
            heading = str(hit.get("heading_text") or "").strip()
            if heading:
                bits.append(f'"{heading}"')
            score = hit.get("score")
            if score is not None:
                try:
                    bits.append(f"score {float(score):.3f}")
                except (TypeError, ValueError):
                    pass
            filename = str(hit.get("filename") or "").strip()
            if filename:
                bits.append(f"from {filename}")
            lines.append(" ".join(bits) + ".")

    chunk_ids = payload.get("chunk_ids") or []
    if chunk_ids:
        lines.append(f"Keeping {len(chunk_ids)} passage(s) as evidence for the answer.")
    if payload.get("abstained"):
        lines.append("The available passages do not support a confident answer — abstaining.")
    else:
        generator = str(payload.get("generator") or "").strip()
        if generator:
            lines.append(f"Composing the answer with the {generator} generator.")
    return lines


def _pending_documents_text(source: KnowledgeSource) -> str:
    pending = [
        d
        for d in (source.profile.get("documents") or [])
        if d.get("status") in {"queued", "processing"} or d.get("index_ready") is False
    ]
    names = ", ".join(d.get("filename") or "document" for d in pending) or "your document"
    return (
        f"{names} is still being processed in the background. "
        "I'll be able to answer from it as soon as indexing finishes — usually within a minute or two."
    )


async def run_document_branch(
    ctx: EngineContext,
    source: KnowledgeSource,
    question: str,
    *,
    passthrough: bool,
) -> AsyncIterator[tuple[str, Any]]:
    from config.database import db_manager
    from document_intelligence import ingest as doc_ingest
    from routers.connections import _build_document_answer_payload, _detach_document_jobs
    from schemas import DocumentConnectionAnswerRequest

    t0 = time.perf_counter()
    if source.readiness != READY:
        status_text = _pending_documents_text(source) if source.readiness == INDEXING else (
            f"{source.name} has no searchable documents on this host yet."
        )
        result = BranchResult(source=source, question=question, status=PENDING, text=status_text)
        log_stage("branch_done", source=source.key, kind=KIND_DOCUMENT, status=PENDING)
        yield "result", result
        return

    if passthrough:
        yield "sse_thinking", ("doc_understand", "Understanding the question")
    else:
        yield "progress", f"Searching {source.name}"
    company = str(getattr(ctx.user, "company_id", "") or "")
    detail_level = str(getattr(ctx, "detail_level", None) or "standard").strip().lower()
    if detail_level not in {"concise", "standard", "elaborate"}:
        detail_level = "standard"
    prior_answer = (getattr(ctx, "prior_answer", None) or "").strip() or None
    prior_chunk_ids = getattr(ctx, "prior_chunk_ids", None)
    if not isinstance(prior_chunk_ids, list):
        prior_chunk_ids = None
    if detail_level != "elaborate":
        prior_answer = None
        prior_chunk_ids = None
    answer_body = DocumentConnectionAnswerRequest(
        query=question,
        detail_level=detail_level,  # type: ignore[arg-type]
        prior_answer=prior_answer,
        prior_chunk_ids=prior_chunk_ids,
    )
    try:
        async with db_manager.SessionLocal() as ddb:
            jobs = await doc_ingest.get_jobs_for_connection(ddb, int(source.connection_id), company)
            completed = _detach_document_jobs([j for j in jobs if j.status == doc_ingest.STATUS_COMPLETED])

        loop = asyncio.get_running_loop()
        progress_queue: asyncio.Queue[str] = asyncio.Queue()

        def _on_progress(msg: str) -> None:
            loop.call_soon_threadsafe(progress_queue.put_nowait, msg)

        worker_task = asyncio.create_task(
            asyncio.to_thread(
                _build_document_answer_payload,
                query=question,
                body=answer_body,
                completed_jobs=completed,
                session_messages=ctx.history,
                connection_id=int(source.connection_id),
                progress_hook=_on_progress,
            )
        )

        # ── Gemini-style thinking: emit natural narrative steps instead of raw debug traces
        started_nodes: set[str] = set()

        def _emit_step(node: str, phase: str, title: str, content: str):
            """Emit reasoning_start + reasoning_token for a natural-language step."""
            if node not in started_nodes:
                started_nodes.add(node)
                yield "sse_thinking", (node, title)
                yield "sse", {
                    "type": "reasoning_start",
                    "node": node,
                    "step": node,
                    "phase": phase,
                    "status": "running",
                    "title": title,
                }
            yield "sse", {
                "type": "reasoning_token",
                "node": node,
                "step": node,
                "content": content,
                "phase": phase,
            }

        def _complete_step(node: str, phase: str, summary: str):
            """Emit node_complete for a finished step."""
            yield "sse", {
                "type": "node_complete",
                "node": node,
                "summary": summary,
                "phase": phase,
            }

        # Step 1: Understanding the question (always emitted)
        if passthrough:
            for _gen_item in _emit_step(
                "doc_understand", "analysis", "Understanding your question",
                f'Analyzing what you\'re asking about: "{question[:120]}{"..." if len(question) > 120 else ""}"',
            ):
                yield _gen_item

        # Step 2: Live progress from the worker — transform raw messages into natural language
        while not worker_task.done():
            try:
                msg = await asyncio.wait_for(progress_queue.get(), timeout=0.1)
            except asyncio.TimeoutError:
                continue

            msg_lower = msg.lower()
            if "interpreted" in msg_lower or "intent" in msg_lower:
                if passthrough:
                    for _gen_item in _emit_step(
                        "doc_understand", "analysis", "Understanding your question",
                        "Identifying the key concepts and intent behind your query.",
                    ):
                        yield _gen_item
            elif "composing" in msg_lower or "synthesis" in msg_lower:
                if passthrough:
                    for _gen_item in _emit_step(
                        "doc_compose", "synthesis", "Writing the answer",
                        "Composing a clear, structured response from the selected passages.",
                    ):
                        yield _gen_item
            elif "search" in msg_lower or "retriev" in msg_lower or "bm25" in msg_lower:
                if passthrough:
                    for _gen_item in _emit_step(
                        "doc_research", "investigation", "Searching the document",
                        "Scanning relevant sections of the indexed document for supporting evidence.",
                    ):
                        yield _gen_item
            elif "rerank" in msg_lower:
                if passthrough:
                    for _gen_item in _emit_step(
                        "doc_research", "investigation", "Searching the document",
                        "Ranking the retrieved passages by relevance to your specific question.",
                    ):
                        yield _gen_item
            elif "evidence" in msg_lower:
                if passthrough:
                    for _gen_item in _emit_step(
                        "doc_research", "investigation", "Searching the document",
                        "Evaluating which passages contain the most reliable evidence.",
                    ):
                        yield _gen_item

        # Drain any remaining queue messages
        while not progress_queue.empty():
            msg = progress_queue.get_nowait()
            msg_lower = msg.lower()
            if "search" in msg_lower or "retriev" in msg_lower:
                if passthrough:
                    for _gen_item in _emit_step(
                        "doc_research", "investigation", "Searching the document",
                        "Scanning relevant sections of the indexed document for supporting evidence.",
                    ):
                        yield _gen_item

        payload = await worker_task

        if passthrough and payload:
            # Step 3: Describe what was found — natural narrative, not raw scores
            hits = [h for h in (payload.get("hits") or []) if isinstance(h, dict)]
            docs = payload.get("documents") or []
            doc_names = [str(d.get("filename") or "") for d in docs if isinstance(d, dict) and d.get("filename")]

            if hits:
                for _gen_item in _emit_step(
                    "doc_research", "investigation", "Searching the document",
                    f"Found {len(hits)} relevant passage{'s' if len(hits) != 1 else ''} across {len(doc_names)} document{'s' if len(doc_names) != 1 else ''}"
                    + (f" ({', '.join(doc_names[:3])})" if doc_names else "")
                    + ".",
                ):
                    yield _gen_item
                # Summarize the top evidence headings
                for i, hit in enumerate(hits[:5]):
                    heading = str(hit.get("heading_text") or "").strip()
                    page = _page_label(hit)
                    if heading or page:
                        parts = []
                        if heading:
                            parts.append(f'"{heading}"')
                        if page:
                            parts.append(f"on {page}")
                        for _gen_item in _emit_step(
                            "doc_research", "investigation", "Searching the document",
                            f"Reviewing {'  '.join(parts)}.",
                        ):
                            yield _gen_item
                for _gen_item in _complete_step(
                    "doc_research", "investigation",
                    f"Selected {len(hits)} relevant passages as evidence",
                ):
                    yield _gen_item
            elif doc_names:
                for _gen_item in _emit_step(
                    "doc_research", "investigation", "Searching the document",
                    f"Searched {', '.join(doc_names[:3])} but the query needs a different angle.",
                ):
                    yield _gen_item

            # Step 4: Synthesis
            if payload.get("abstained"):
                for _gen_item in _emit_step(
                    "doc_compose", "synthesis", "Writing the answer",
                    "The available passages don't fully cover this question — providing the best guidance possible from what's available.",
                ):
                    yield _gen_item
            else:
                for _gen_item in _emit_step(
                    "doc_compose", "synthesis", "Writing the answer",
                    "Bringing together the evidence into a coherent response.",
                ):
                    yield _gen_item
            for _gen_item in _complete_step(
                "doc_compose", "synthesis",
                "Answer composed",
            ):
                yield _gen_item
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
        missing = exc.status_code in {400, 409} and "index" in str(detail).lower()
        if missing or exc.status_code == 409:
            text = _pending_documents_text(source)
            result = BranchResult(source=source, question=question, status=PENDING, text=text, error=str(detail)[:200])
            log_stage("branch_done", source=source.key, kind=KIND_DOCUMENT, status=PENDING, error=str(detail)[:200])
        else:
            result = BranchResult(source=source, question=question, status=FAILED, error=detail)
            log_stage("branch_done", source=source.key, kind=KIND_DOCUMENT, status=FAILED, error=detail)
        yield "result", result
        return
    except Exception as exc:  # noqa: BLE001
        from document_intelligence.multi_query import JobsNotReadyError
        from document_intelligence.query_service import JobIndexMissingError, JobNotReadyError

        if isinstance(exc, (JobsNotReadyError, JobIndexMissingError, JobNotReadyError)):
            text = _pending_documents_text(source)
            result = BranchResult(
                source=source, question=question, status=PENDING, text=text, error=f"{type(exc).__name__}"
            )
            log_stage("branch_done", source=source.key, kind=KIND_DOCUMENT, status=PENDING, error=type(exc).__name__)
        else:
            result = BranchResult(source=source, question=question, status=FAILED, error=f"{type(exc).__name__}: {exc}")
            log_stage("branch_done", source=source.key, kind=KIND_DOCUMENT, status=FAILED, error=result.error)
        yield "result", result
        return

    content = str(payload.get("content") or payload.get("answer") or "").strip()
    abstained = bool(payload.get("abstained")) or not content
    pending_note = ""
    if int(source.profile.get("indexing_documents") or 0) > 0:
        pending_note = _pending_documents_text(source)
    result = BranchResult(
        source=source,
        question=question,
        status=ABSTAINED if abstained else ANSWERED,
        text=content,
        citations=[] if abstained else _citations_from_payload(payload, source),
        latency_ms=round((time.perf_counter() - t0) * 1000, 1),
        meta={
            "top_score": payload.get("top_score"),
            "generator": payload.get("generator"),
            "answer_meta": payload.get("answer_meta") or {},
            "pending_note": pending_note,
            "document_detail_level": detail_level,
            "abstained": abstained,
            "chunk_ids": payload.get("chunk_ids") or [],
            # The figures that belong with this answer. They have to travel with
            # the branch result, because the engine builds the answer blocks
            # from it and the chat renders the picture next to the text.
            "figures": payload.get("figures") or [],
            # The next questions the reader could ask about this document.
            # Without them a document answer is prose with nothing to click.
            "follow_ups": payload.get("follow_ups") or [],
        },
    )
    log_stage(
        "branch_done",
        source=source.key,
        kind=KIND_DOCUMENT,
        status=result.status,
        latency_ms=result.latency_ms,
        citations=len(result.citations),
        top_score=payload.get("top_score"),
    )
    yield "result", result


def run_branch(
    ctx: EngineContext,
    source: KnowledgeSource,
    question: str,
    *,
    branch_session_id: Optional[int],
    resume_answer: Optional[str] = None,
    passthrough: bool,
) -> AsyncIterator[tuple[str, Any]]:
    if source.kind == KIND_DOCUMENT:
        return run_document_branch(ctx, source, question, passthrough=passthrough)
    return run_database_branch(
        ctx,
        source,
        question,
        branch_session_id=int(branch_session_id or 0),
        resume_answer=resume_answer,
        passthrough=passthrough,
    )
