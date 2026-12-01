"""Server-side memory management for the nlsql.agent_core.

Two memory paths share this module:

── nlsql path (direct MySQL read) ──────────────────────────────────────
  Functions used by nlsql:
    ensure_session          — create or retrieve a ChatSession row
    persist_user_turn       — write user message to chat_messages
    persist_assistant_turn  — write assistant message + thought_process to chat_messages
    persist_interrupt_turn  — write the clarification/interrupt question as a chat bubble
    load_chat_history       — read all turns from MySQL and return formatted chat_history list
    log_chat_history_debug  — structured debug logging to memory_logs.txt
    log_memory_action       — generic memory event logging to memory_logs.txt

  NOT used by nlsql:
    load_context            — nlsql uses load_chat_history (direct DB) instead
    _get_or_build_summary   — LLM summarisation of older turns (nlsql.agent_core path only)
    _summarize_nl2sql       — LLM summarisation helper (nlsql.agent_core path only)

── nlsql.agent_core path (LLM summarisation + Redis summary cache) ────────────────
  Three tiers:
    1. Recent turns (last 10, verbatim) — loaded from chat_messages DB table
    2. Compacted history (LLM summary of turns 11+) — Redis-cached, NL→SQL-specific prompt
    3. Structured metadata (thought_process JSON on each ChatMessage) — feeds richer summaries
"""
import asyncio
import json
import logging
from typing import Any, Optional, Union

from fastapi import HTTPException
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from models import ChatMessage, ChatSession, Connection
from services.cache import redis_manager
from services.llm_provider import get_llm_lite

_log = logging.getLogger("nlsql.agent_core.memory")


def log_chat_history_debug(session_id: int, message: str, details: Optional[dict] = None) -> None:
    """Write structured clarification/history diagnostics to memory_logs.txt."""
    payload = {"message": f"[CHAT_HISTORY_DEBUG] {message}"}
    if details:
        payload.update(details)
    log_memory_action(
        action_type="CHAT_HISTORY_DEBUG",
        session_id=session_id,
        details=payload,
    )

def pair_clarifications(questions: Optional[list[dict]], answers: Optional[list[dict]]) -> list[dict]:
    """Pair clarification questions with answers by question_id.

    Returns a list of {"question": str, "answer": str} dicts for any pair where
    both sides resolve. Used by the streaming layer to capture business-level
    Q&A so future turns in the same session retain that context.
    """
    if not questions or not answers:
        return []
    answer_by_id = {
        str(a.get("question_id") or ""): str(a.get("answer") or "").strip()
        for a in answers
        if isinstance(a, dict)
    }
    paired: list[dict] = []
    for q in questions:
        if not isinstance(q, dict):
            continue
        qid = str(q.get("question_id") or "")
        qtext = str(q.get("question_text") or "").strip()
        ans = answer_by_id.get(qid, "").strip()
        if qtext and ans:
            paired.append({"question": qtext, "answer": ans})
    return paired


def _build_clarifications_block(clarifications: Optional[list[dict]]) -> str:
    """Render captured clarifications as a compact human-readable block, or ''."""
    if not clarifications:
        return ""
    lines = ["[Clarifications captured this turn]"]
    for c in clarifications:
        if not isinstance(c, dict):
            continue
        q = str(c.get("question") or "").strip()
        a = str(c.get("answer") or "").strip()
        if q and a:
            lines.append(f"- {q}: {a}")
    return "\n".join(lines) if len(lines) > 1 else ""


def _citation_block_payload(
    citations: Optional[list[dict]],
    table_cell_citations: Optional[list[str]],
) -> Optional[dict]:
    """Build the `engine.blocks` citation block for a persisted answer.

    The client reads a hydrated answer's citations from
    `thought_process.engine.blocks` where `block_type == "citation"`. A
    document answer that was persisted without this block lost its page,
    chunk id and stored geometry, so the citation list on a reloaded chat
    could only show a parsed label and the passage drawer had nothing to
    paint.

    Returns None when there is nothing to store.
    """
    structured = [c for c in (citations or []) if isinstance(c, dict)]
    cells = [c for c in (table_cell_citations or []) if c]
    if not structured and not cells:
        return None
    return {
        "block_id": "b_citation_0",
        "block_type": "citation",
        "citations": structured,
        "table_cell_citations": cells,
    }


def _build_persisted_content_fallback(
    content: str,
    sql_query: Optional[str],
    chart_data: Optional[str],
    clarifications: Optional[list[dict]],
    turn_artifact: Optional[dict],
) -> str:
    """Ensure successful metadata-rich turns can still be persisted without prose."""
    text = (content or "").strip()
    if text:
        return text

    artifact = turn_artifact or {}
    query = str(artifact.get("user_query") or "").strip()
    chart_spec = artifact.get("chart_spec") or {}
    response_type = "chart" if chart_data or chart_spec else "answer"

    if response_type == "chart":
        title = str(chart_spec.get("title") or "").strip()
        summary = str(chart_spec.get("summary") or "").strip()
        if summary:
            return summary
        if title and query:
            return f"Generated chart for: {query} ({title})"
        if query:
            return f"Generated chart for: {query}"
        return "Generated chart response."

    if sql_query:
        if query:
            return f"Generated SQL result for: {query}"
        return "Generated SQL result."

    if clarifications:
        if query:
            return f"Clarification resolved for: {query}"
        return "Clarification resolved."

    return text


_NL2SQL_SUMMARIZATION_PROMPT = """You are summarizing a data analysis conversation between a user and an NL-to-SQL agent.
Preserve exactly what matters for future SQL generation:
- Table names used (exact names: orders, customers, products, etc.)
- Metrics and measures explored (revenue, count, avg_order_value, churn_rate, etc.)
- Filters and conditions established (date ranges, status values, category filters, WHERE patterns)
- Any corrections the user gave ("no, I meant X", "exclude Y", "use SUM not COUNT")
- User's analytical goal (trend over time, comparison, breakdown by dimension, forecasting)
- Business terms introduced (fiscal_quarter, ARR, LTV, MoM, etc.)
- SQL queries that were generated (include brief synopsis if available)

Respond in concise bullet points, ≤200 words. Omit greetings, pleasantries, and error messages."""


def _chat_scope_ok(session: Optional[ChatSession]) -> bool:
    """True when the session can persist turns.

    Group chats are allowed while MetaKB is still compiling: the group is
    already chat-eligible (active or pending_metakb). MetaKB readiness is a
    source-catalog concern, not a broken conversation scope.
    """
    if session is None:
        return False
    status = str(getattr(session, "scope_status", "") or "").strip()
    if status == "ready":
        return True
    if getattr(session, "group_id", None) and status == "pending_metakb":
        return True
    return False


async def ensure_session(
    user_id: int,
    company_code: str,
    connection: Connection,
    session_id: Optional[Union[int, str]],
    db: AsyncSession,
    request_id: Optional[str] = None,
) -> ChatSession:
    """Return a strictly validated session or create one from server scope."""
    company = str(company_code or "").strip()
    database = str(getattr(connection, "database", "") or "").strip()
    schema = str(getattr(connection, "schema_name", "") or "").strip() or None
    connection_company = str(getattr(connection, "company_code", "") or company).strip()

    if not company or not database or connection_company != company:
        _log.warning(
            "session_company_mismatch request_id=%s user_id=%s company=%s expected_connection=%s received_connection=%s",
            request_id or "-", user_id, company, getattr(connection, "id", None), getattr(connection, "id", None),
        )
        raise HTTPException(status_code=409, detail="Conversation company scope does not match the connection")

    if session_id is not None:
        try:
            target_id = int(session_id)
        except (TypeError, ValueError):
            raise HTTPException(status_code=404, detail="Chat session not found")

        result = await db.execute(
            select(ChatSession).where(
                ChatSession.id == target_id,
                ChatSession.user_id == user_id,
            )
        )
        session = result.scalar_one_or_none()
        if session is None:
            raise HTTPException(status_code=404, detail="Chat session not found")

        event_details = (
            "request_id=%s session_id=%s user_id=%s company=%s expected_connection=%s received_connection=%s"
        )
        values = (request_id or "-", session.id, user_id, company, session.connection_id, connection.id)
        if getattr(session, "scope_status", "unresolved") != "ready":
            _log.warning("legacy_mixed_session_blocked " + event_details, *values)
            raise HTTPException(status_code=409, detail="Conversation source scope is unavailable")
        if session.connection_id != connection.id:
            _log.warning("session_connection_mismatch " + event_details, *values)
            raise HTTPException(status_code=409, detail="Conversation is bound to a different connection")
        if str(getattr(session, "company_code", "") or "") != company:
            _log.warning("session_company_mismatch " + event_details, *values)
            raise HTTPException(status_code=409, detail="Conversation company scope mismatch")
        if (
            str(getattr(session, "database_name", "") or "") != database
            or (str(getattr(session, "schema_name", "") or "").strip() or None) != schema
        ):
            _log.warning("session_schema_drift " + event_details, *values)
            raise HTTPException(status_code=409, detail="Conversation database or schema scope has changed")
        _log.info("session_scope_validated " + event_details, *values)
        return session

    try:
        new_session = ChatSession(
            user_id=user_id,
            connection_id=connection.id,
            company_code=company,
            database_name=database,
            schema_name=schema,
            scope_status="ready",
            session_name="NL-SQL Session",
            is_active=1,
        )
        db.add(new_session)
        await db.flush()
        await db.commit()
        _log.info(
            "session_scope_validated request_id=%s session_id=%s user_id=%s company=%s expected_connection=%s received_connection=%s",
            request_id or "-", new_session.id, user_id, company, connection.id, connection.id,
        )
        return new_session
    except Exception as exc:
        _log.warning("[memory] failed to create ChatSession: %s", exc)
        await db.rollback()
        raise


async def load_context(
    session_id_int: int,
    db: AsyncSession,
    max_recent: int = 10,
) -> tuple[list[dict], str]:
    """Load recent messages and a compacted summary of older turns.

    Returns:
        (recent_messages, conversation_summary)
        recent_messages: last `max_recent` turns as list[{"role", "content"}]
        conversation_summary: LLM summary of turns older than `max_recent`, or ""
    """
    try:
        result = await db.execute(
            select(ChatMessage)
            .join(ChatSession, ChatSession.id == ChatMessage.session_id)
            .where(
                ChatMessage.session_id == session_id_int,
                ChatMessage.connection_id == ChatSession.connection_id,
                ChatSession.scope_status == "ready",
            )
            .order_by(ChatMessage.created_at.asc(), ChatMessage.id.asc())
        )
        rows = result.scalars().all()
    except Exception as exc:
        _log.warning("[memory] failed to load messages for session=%s: %s", session_id_int, exc)
        return [], ""

    all_msgs: list[dict] = []
    for row in rows:
        content = str(getattr(row, "content", "") or "").strip()
        if not content:
            continue
        role = "user" if getattr(row, "message_type", "user") == "user" else "assistant"
        entry: dict = {"role": role, "content": content}
        # Attach SQL metadata from thought_process for richer summarization.
        # Also surface any captured clarifications so future turns inherit the
        # resolved business context (time period, scope, metric definition).
        tp_raw = getattr(row, "thought_process", None)
        if tp_raw:
            try:
                tp = json.loads(tp_raw)
                sql = tp.get("sql", "")
                if sql:
                    entry["_sql"] = sql
                clars = tp.get("clarifications") or []
                if clars and role == "assistant":
                    block = _build_clarifications_block(clars)
                    if block:
                        entry["content"] = block + "\n\n" + entry["content"]
            except (json.JSONDecodeError, TypeError):
                pass
        all_msgs.append(entry)

    if not all_msgs:
        return [], ""

    recent = all_msgs[-max_recent:]
    older = all_msgs[:-max_recent] if len(all_msgs) > max_recent else []

    summary = ""
    if older:
        summary = await _get_or_build_summary(session_id_int, len(all_msgs), older)

    # Strip internal _sql keys before returning (they were only for summarization input)
    clean_recent = [{"role": m["role"], "content": m["content"]} for m in recent]
    return clean_recent, summary


async def _get_or_build_summary(
    session_id_int: int,
    total_count: int,
    older_msgs: list[dict],
) -> str:
    """Return Redis-cached summary or generate a new one."""
    cache_key = f"nl2sql_ctx:{session_id_int}:{total_count}"

    # Try cache first
    if redis_manager.redis_client:
        try:
            cached = await asyncio.wait_for(
                redis_manager.redis_client.get(cache_key), timeout=2.0
            )
            if cached:
                if isinstance(cached, bytes):
                    cached = cached.decode("utf-8")
                data = json.loads(cached)
                _log.debug("[memory] summary cache HIT %s", cache_key)
                return data.get("summary", "")
        except Exception as exc:
            _log.debug("[memory] cache read failed for %s: %s", cache_key, exc)

    summary = await _summarize_nl2sql(older_msgs)

    if redis_manager.redis_client and summary:
        try:
            await asyncio.wait_for(
                redis_manager.redis_client.setex(
                    cache_key, 86400, json.dumps({"summary": summary})
                ),
                timeout=1.0,
            )
            _log.debug("[memory] summary cached %s", cache_key)
        except Exception as exc:
            _log.debug("[memory] cache write failed for %s: %s", cache_key, exc)

    return summary


async def _summarize_nl2sql(messages: list[dict]) -> str:
    """Use get_llm_lite() to produce an NL→SQL-specific conversation summary."""
    if not messages:
        return ""

    lines = []
    for msg in messages:
        role = msg["role"]
        content = msg["content"]
        sql = msg.get("_sql", "")
        if sql and role == "assistant":
            lines.append(f"{role}: {content}\n  [SQL used: {sql[:300]}]")
        else:
            lines.append(f"{role}: {content}")

    conversation_text = "\n".join(lines)
    user_prompt = f"Summarize this NL-to-SQL conversation:\n\n{conversation_text}"

    try:
        llm = get_llm_lite()
        response = await llm.ainvoke([
            {"role": "system", "content": _NL2SQL_SUMMARIZATION_PROMPT},
            {"role": "user", "content": user_prompt},
        ])
        if response and hasattr(response, "content"):
            return response.content.strip()
    except Exception as exc:
        _log.warning("[memory] summarization failed: %s", exc)

    # Graceful fallback: plain truncated history
    fallback_lines = []
    for msg in messages[-5:]:
        fallback_lines.append(f"- {msg['role']}: {msg['content'][:150]}")
    return "Prior context (abbreviated):\n" + "\n".join(fallback_lines)


def is_duplicate_user_turn(last_message: Any, query: str) -> bool:
    """True when the latest row is already this user text (no bot in between).

    Interrupt resume writes the reply from the chat UI, then `/chat/stream`
    persist_user_turn writes it again — two "ok" bubbles.
    """
    if last_message is None:
        return False
    mtype = str(getattr(last_message, "message_type", "") or "").strip().lower()
    if mtype not in {"user", "human"}:
        return False
    return str(getattr(last_message, "content", "") or "").strip() == str(query or "").strip()


async def persist_user_turn(
    session_id_int: Union[int, ChatSession],
    query: str,
    connection_id: Optional[int] = None,
    db: Optional[AsyncSession] = None,
) -> None:
    """Save a user query under the parent session's authoritative connection."""
    if db is None:
        db = connection_id  # type: ignore[assignment]
    if db is None:
        raise TypeError("db must be an AsyncSession")
    try:
        if isinstance(session_id_int, ChatSession):
            session = session_id_int
        else:
            session = (
                await db.execute(select(ChatSession).where(ChatSession.id == session_id_int))
            ).scalar_one_or_none()
        if not _chat_scope_ok(session):
            raise HTTPException(status_code=409, detail="Conversation source scope is unavailable")
        session_id = session.id
        log_chat_history_debug(
            session_id,
            "Received user query",
            {
                "query": query,
                "session_id": session_id,
                "connection_id": session.connection_id,
                "context_id": id(db),
            },
        )
        message_filters = [ChatMessage.session_id == session_id]
        if getattr(session, "group_id", None) is None:
            message_filters.append(ChatMessage.connection_id == session.connection_id)
        last = (
            await db.execute(
                select(ChatMessage)
                .where(*message_filters)
                .order_by(desc(ChatMessage.id))
                .limit(1)
            )
        ).scalars().first()
        if is_duplicate_user_turn(last, query):
            _log.debug("[memory] skip duplicate user persist session=%s", session_id)
            return
        db.add(ChatMessage(
            session_id=session_id,
            message_type="user",
            content=query,
            connection_id=session.connection_id,
        ))
        await db.commit()
        _log.debug("[memory] persisted user turn for session=%s", session_id)
    except Exception as exc:
        _log.warning("[memory] failed to persist user turn: %s", exc)
        await db.rollback()
        raise


async def persist_assistant_turn(
    session_id_int: int,
    content: str,
    sql_query: Optional[str],
    chart_data: Optional[str],
    db: AsyncSession,
    clarifications: Optional[list[dict]] = None,
    turn_artifact: Optional[dict] = None,
    prompt: Optional[str] = None,
    citations: Optional[list[dict]] = None,
    table_cell_citations: Optional[list[str]] = None,
) -> Optional[int]:
    """Save the agent's final response to chat_messages after the graph completes.

    `clarifications` is an optional list of paired {"question", "answer"} dicts
    from a COMPLEX-path resume; when present they are stored alongside the SQL
    in `thought_process` so `load_context` can inline them on subsequent turns.

    `turn_artifact` is an optional dict containing the full TurnArtifact data
    for session memory reconstruction. Stored alongside existing data.

    `citations` are the structured document citations (page, chunk id and the
    stored passage geometry). They are stored in `thought_process` under the
    same `engine.blocks` shape the client already reads for a live answer, so
    a reloaded chat keeps its evidence instead of falling back to parsing the
    label and showing "no extracted passage".

    Returns the new chat_messages.id when persisted, else None.
    """
    artifact = turn_artifact or {}
    persisted_content = _build_persisted_content_fallback(
        content=content,
        sql_query=sql_query,
        chart_data=chart_data,
        clarifications=clarifications,
        turn_artifact=turn_artifact,
    )
    if not persisted_content:
        log_chat_history_debug(
            session_id_int,
            "Early return detected",
            {
                "location": "nlsql.agent_core.memory.persist_assistant_turn",
                "reason": "empty assistant content",
                "query": artifact.get("user_query", ""),
                "sql_present": bool(sql_query),
                "tables": artifact.get("grounded_tables", []),
                "metrics": ((artifact.get("structured_intent") or {}).get("metric") or artifact.get("metric") or ""),
            },
        )
        return None
    try:
        session = (
            await db.execute(
                select(ChatSession).where(ChatSession.id == session_id_int)
            )
        ).scalar_one_or_none()
        if not _chat_scope_ok(session):
            raise HTTPException(status_code=409, detail="Conversation source scope is unavailable")
        tp_payload: dict = {}
        if sql_query:
            tp_payload["sql"] = sql_query
        if clarifications:
            tp_payload["clarifications"] = clarifications
        if turn_artifact:
            # Store TurnArtifact data for session memory reconstruction
            tp_payload.update(turn_artifact)
        citation_block = _citation_block_payload(citations, table_cell_citations)
        if citation_block is not None:
            tp_payload["engine"] = {"blocks": [citation_block]}
        thought_process = json.dumps(tp_payload) if tp_payload else None
        log_chat_history_debug(
            session_id_int,
            "Persisting chat history",
            {
                "query": artifact.get("user_query", ""),
                "sql_present": bool(sql_query),
                "tables": artifact.get("grounded_tables", []),
                "metrics": ((artifact.get("structured_intent") or {}).get("metric") or artifact.get("metric") or ""),
                "clarifications_present": bool(clarifications),
                "context_id": id(db),
            },
        )
        user_prompt = (prompt or (artifact.get("user_query") if artifact else None) or "").strip()
        row = ChatMessage(
            session_id=session_id_int,
            message_type="assistant",
            content=persisted_content,
            chart_data=chart_data,
            thought_process=thought_process,
            connection_id=session.connection_id,
            prompt=user_prompt[:1000] if user_prompt else None,
        )
        db.add(row)
        await db.commit()
        await db.refresh(row)
        log_chat_history_debug(
            session_id_int,
            "Chat history persisted successfully",
            {
                "chat_history_id": getattr(row, "id", None),
                "query": artifact.get("user_query", ""),
            },
        )
        _log.debug(
            "[memory] persisted assistant turn for session=%s (clarifications=%d, artifact=%s)",
            session_id_int,
            len(clarifications or []),
            "yes" if turn_artifact else "no",
        )
        return int(row.id) if getattr(row, "id", None) is not None else None
    except Exception as exc:
        _log.warning("[memory] failed to persist assistant turn: %s", exc)
        await db.rollback()
        return None


async def find_latest_assistant_for_prompt(
    session_id: int,
    prompt: str,
    db: AsyncSession,
) -> Optional[int]:
    """Most recent assistant row whose prompt matches the user query."""
    needle = (prompt or "").strip()[:1000]
    if not needle:
        return None
    row = (
        await db.execute(
            select(ChatMessage)
            .where(
                ChatMessage.session_id == session_id,
                ChatMessage.message_type == "assistant",
                ChatMessage.prompt == needle,
            )
            .order_by(ChatMessage.created_at.desc(), ChatMessage.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    return int(row.id) if row and getattr(row, "id", None) is not None else None


async def update_assistant_turn(
    message_id: int,
    content: str,
    db: AsyncSession,
    *,
    prompt: Optional[str] = None,
    document_meta: Optional[dict[str, Any]] = None,
    citations: Optional[list[dict]] = None,
    table_cell_citations: Optional[list[str]] = None,
) -> Optional[int]:
    """Replace an existing assistant bubble (e.g. document Elaborate in place)."""
    persisted_content = (content or "").strip()
    if not persisted_content:
        return None
    try:
        row = (
            await db.execute(select(ChatMessage).where(ChatMessage.id == message_id))
        ).scalar_one_or_none()
        if row is None or row.message_type != "assistant":
            return None
        row.content = persisted_content
        if prompt is not None:
            row.prompt = (prompt or "").strip()[:1000] or None
        citation_block = _citation_block_payload(citations, table_cell_citations)
        if document_meta or citation_block is not None:
            tp_payload: dict[str, Any] = {}
            if row.thought_process:
                try:
                    parsed = json.loads(row.thought_process)
                    if isinstance(parsed, dict):
                        tp_payload = parsed
                except (TypeError, ValueError):
                    tp_payload = {}
            if document_meta:
                tp_payload.update(document_meta)
            if citation_block is not None:
                engine = tp_payload.get("engine")
                if not isinstance(engine, dict):
                    engine = {}
                blocks = engine.get("blocks")
                if not isinstance(blocks, list):
                    blocks = []
                # Replace the citation block rather than appending a second
                # one: the client reads the first block with this type, and a
                # duplicate would show the stale citations.
                blocks = [
                    b
                    for b in blocks
                    if not (isinstance(b, dict) and b.get("block_type") == "citation")
                ]
                blocks.append(citation_block)
                engine["blocks"] = blocks
                tp_payload["engine"] = engine
            row.thought_process = json.dumps(tp_payload)
        await db.commit()
        await db.refresh(row)
        return int(row.id)
    except Exception as exc:
        _log.warning("[memory] failed to update assistant turn id=%s: %s", message_id, exc)
        await db.rollback()
        return None


_PLACEHOLDER_QUESTIONS = {"", "none", "null", "n/a", "na", "-"}


def interrupt_question_text(payload: Any, fallback: str = "") -> str:
    """Best question text from an interrupt payload.

    Prefer structured question lists (planner / phase4) over a generic
    `question` field so the chat bubble stores what the user actually saw.
    """
    if not isinstance(payload, dict):
        return str(fallback or "").strip()

    itype = str(payload.get("type") or "").strip()
    # Match the chat UI copy for plan cards so BE+FE rows dedupe cleanly.
    if itype in ("plan_preview", "plan_approval"):
        return "Here's my query plan — please review it before I proceed."

    texts: list[str] = []
    for key in ("questions", "clarification_questions"):
        items = payload.get(key)
        if not isinstance(items, list):
            continue
        for item in items:
            if isinstance(item, str):
                raw = item.strip()
            elif isinstance(item, dict):
                raw = str(item.get("question_text") or item.get("question") or "").strip()
            else:
                raw = ""
            if raw and raw.lower() not in _PLACEHOLDER_QUESTIONS:
                texts.append(raw)

    unique: list[str] = []
    seen: set[str] = set()
    for text in texts:
        key = text.lower()
        if key in seen:
            continue
        seen.add(key)
        unique.append(text)
    if unique:
        if len(unique) == 1:
            return unique[0]
        return "\n".join(f"{index}. {question}" for index, question in enumerate(unique, 1))

    question = str(payload.get("question") or "").strip()
    if question and question.lower() not in _PLACEHOLDER_QUESTIONS:
        return question
    return str(fallback or "").strip()


def interrupt_payload_richness(payload: Any) -> int:
    """How much of the interrupt card a planner_payload can reconstruct."""
    if not isinstance(payload, dict):
        return 0
    md = len(str(payload.get("markdown") or payload.get("plan_markdown") or "").strip())
    questions = payload.get("questions")
    if not isinstance(questions, list) or not questions:
        questions = payload.get("clarification_questions")
    q_count = len(questions) if isinstance(questions, list) else 0
    options = payload.get("options")
    if not isinstance(options, list) or not options:
        options = payload.get("choices")
    o_count = len(options) if isinstance(options, list) else 0
    extras = sum(
        1
        for key in ("steps_summary", "complexity", "original_query")
        if payload.get(key) not in (None, "", [], {})
    )
    return md + q_count * 80 + o_count * 10 + extras


async def persist_interrupt_turn(
    session_id_int: int,
    interrupt_payload: Optional[dict],
    db: AsyncSession,
    interrupt_type: Optional[str] = None,
    prompt: Optional[str] = None,
) -> None:
    """Persist the clarification question as its own chat_messages row.

    Interrupt() pauses the graph before persist_assistant_turn, so without this
    the question only lives in the frontend overlay and vanishes after resume.

    `prompt` is the original user question — required so the frontend can resume
    (approve / answer) after a messages refetch without sending query=null.
    """
    if not session_id_int:
        return
    payload = interrupt_payload if isinstance(interrupt_payload, dict) else {}
    itype = str(interrupt_type or payload.get("type") or "clarification").strip() or "clarification"
    content = interrupt_question_text(payload, "I need a bit more information to continue.")
    if not content:
        return
    prompt_text = str(prompt or "").strip()
    if prompt_text:
        prompt_text = prompt_text[:1000]
    else:
        prompt_text = None

    try:
        session = (
            await db.execute(
                select(ChatSession).where(ChatSession.id == session_id_int)
            )
        ).scalar_one_or_none()
        if not _chat_scope_ok(session):
            raise HTTPException(status_code=409, detail="Conversation source scope is unavailable")
        message_filters = [ChatMessage.session_id == session_id_int]
        if getattr(session, "group_id", None) is None:
            message_filters.append(ChatMessage.connection_id == session.connection_id)
        recent = (
            await db.execute(
                select(ChatMessage)
                .where(*message_filters)
                .order_by(desc(ChatMessage.id))
                .limit(8)
            )
        ).scalars().all()
        for row in recent:
            if (
                str(getattr(row, "interrupt_type", "") or "").strip() == itype
                and str(getattr(row, "content", "") or "").strip() == content
            ):
                existing = _decode_json_column(getattr(row, "planner_payload", None))
                richer = interrupt_payload_richness(payload) > interrupt_payload_richness(existing)
                need_prompt = bool(prompt_text and not str(getattr(row, "prompt", "") or "").strip())
                if richer:
                    try:
                        row.planner_payload = json.dumps(payload, default=str)
                    except Exception:
                        richer = False
                if need_prompt:
                    row.prompt = prompt_text
                if richer or need_prompt:
                    await db.commit()
                    _log.debug(
                        "[memory] upgraded interrupt persist session=%s type=%s",
                        session_id_int,
                        itype,
                    )
                    return
                _log.debug(
                    "[memory] skip duplicate interrupt persist session=%s type=%s",
                    session_id_int,
                    itype,
                )
                return

        try:
            payload_text = json.dumps(payload, default=str) if payload else None
        except Exception:
            payload_text = None

        log_chat_history_debug(
            session_id_int,
            "Persisting interrupt question",
            {
                "interrupt_type": itype,
                "clarification_question": content,
                "session_id": session_id_int,
                "prompt": (prompt_text or "")[:120],
            },
        )
        db.add(ChatMessage(
            session_id=session_id_int,
            # Match the chat UI writer (`message_type: "bot"`) so reload shows the bubble.
            message_type="bot",
            content=content,
            interrupt_type=itype,
            planner_payload=payload_text,
            prompt=prompt_text,
            connection_id=session.connection_id,
        ))
        await db.commit()
        _log.debug(
            "[memory] persisted interrupt turn session=%s type=%s prompt=%r",
            session_id_int,
            itype,
            (prompt_text or "")[:80],
        )
    except Exception as exc:
        _log.warning("[memory] failed to persist interrupt turn: %s", exc)
        await db.rollback()


async def load_chat_history(session_id: int, db: AsyncSession) -> list[dict]:
    """Load formatted chat_history directly from MySQL chat_messages.

    Returns a list of {"role", "content"} dicts suitable for graph node consumption.
    Assistant turns include a "_sql" key when SQL was generated (used by sql_modifier).
    Content is decorated with [SQL]:, [Tables]:, [Metrics]:, [Clarifications]: tags
    (used by meta_agent for structured extraction).

    This is the sole chat-history reader for nlsql. No Redis involved.
    """
    trail = await _reconstruct_trail_from_db(session_id, db)
    messages = _format_trail_as_chat_history(trail)
    log_memory_action(
        action_type="LOAD_CHAT_HISTORY",
        session_id=session_id,
        details={
            "turns": len(trail),
            "messages": len(messages),
        },
    )
    return messages


def _format_trail_as_chat_history(trail: list[dict]) -> list[dict]:
    """Convert trail dicts into [{role, content, _sql}] messages for graph nodes.

    Each assistant message is decorated with compact metadata tags:
      [SQL]: <query>
      [Tables]: <table, table, ...>
      [Metrics]: <metric, ...>
      [Clarifications]: Q: ... -> A: ...

    A "_sql" key is also set on assistant dicts for direct programmatic access
    (used by sql_modifier_node to find prior SQL without parsing content text).
    A "pending_open_question" key is set when the turn ended with an open question
    from explainer_node (used by the router to carry it forward to the classifier).
    """
    messages: list[dict] = []
    for turn in trail:
        user_query = turn.get("user_query", "").strip()
        if user_query:
            messages.append({"role": "user", "content": user_query})
        
        # Build structured assistant message
        lines = []
        sql = (turn.get("generated_sql") or "").strip()
        if sql:
            lines.append(f"[SQL]: {sql}")
        
        tables = turn.get("grounded_tables") or []
        if tables:
            lines.append(f"[Tables]: {', '.join(tables)}")
            
        metrics = turn.get("metrics") or []
        if metrics:
            metrics_str = ", ".join(metrics) if isinstance(metrics, list) else str(metrics)
            lines.append(f"[Metrics]: {metrics_str}")
            
        clarifications = turn.get("clarifications") or []
        if clarifications:
            cl_lines = []
            for cl in clarifications:
                q = cl.get("question") or cl.get("question_text") or ""
                a = cl.get("answer") or ""
                if q and a:
                    cl_lines.append(f"Q: {q} -> A: {a}")
            if cl_lines:
                lines.append(f"[Clarifications]: {'; '.join(cl_lines)}")
                
        agent_response = (turn.get("agent_response") or "").strip()
        if lines:
            assistant_content = "\n".join(lines) + "\n\n" + agent_response
        else:
            assistant_content = agent_response
            
        entry = {
            "role": "assistant",
            "content": assistant_content,
        }
        if sql:
            entry["_sql"] = sql
        # Carry pending_open_question so the router can read it on the next turn.
        poq = turn.get("pending_open_question")
        if isinstance(poq, dict) and poq.get("question"):
            entry["pending_open_question"] = poq
            
        messages.append(entry)
        
    return messages



_ASSISTANT_ROLES = {"assistant", "bot", "ai", "agent"}


def _normalize_message_role(role: Any) -> str:
    """Map every writer's label onto "user"/"assistant".

    The graph persists assistant turns as "assistant" while the chat UI posts its
    own rows as "bot"; both describe the same side of the conversation.
    """
    normalized = str(role or "user").strip().lower()
    return "assistant" if normalized in _ASSISTANT_ROLES else normalized


def _empty_turn(user_query: str) -> dict:
    return {
        "user_query": user_query,
        "generated_sql": "",
        "grounded_tables": [],
        "metrics": [],
        "clarifications": [],
        "agent_response": "",
    }


def _merge_clarifications(existing: list, incoming: list) -> list:
    """Union of two clarification lists, keyed on question text, order preserved."""
    merged: list = []
    seen: set[str] = set()
    for pair in list(existing) + list(incoming):
        if not isinstance(pair, dict):
            continue
        question = str(pair.get("question") or pair.get("question_text") or "").strip()
        if not question or question in seen:
            continue
        seen.add(question)
        merged.append(pair)
    return merged


def _clarification_question_text(row: Any, content: str) -> str:
    """The question an interrupt row asked.

    `content` is often generic bubble copy ("I need a bit more information…"), so
    prefer the real question carried in `planner_payload`.
    """
    payload = _decode_json_column(getattr(row, "planner_payload", None))
    return interrupt_question_text(payload, content)


def _decode_json_column(raw: Any) -> Any:
    if raw is None or isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw)
    except Exception:
        return None


async def _reconstruct_trail_from_db(session_id_int: int, db: AsyncSession) -> list[dict]:
    """Reconstruct a compact message trail from DB ChatMessage records."""
    try:
        result = await db.execute(
            select(ChatMessage)
            .join(ChatSession, ChatSession.id == ChatMessage.session_id)
            .where(
                ChatMessage.session_id == session_id_int,
                ChatMessage.connection_id == ChatSession.connection_id,
                ChatSession.scope_status == "ready",
            )
            .order_by(ChatMessage.created_at.asc(), ChatMessage.id.asc())
        )
        rows = result.scalars().all()
    except Exception as exc:
        _log.warning("[memory] DB query for trail reconstruction failed: %s", exc)
        return []

    trail: list[dict] = []
    current_turn: dict = {}
    # A clarification row asks a question and pauses the graph; the next user row is
    # its answer, not a new query. Holding the question here keeps both inside the
    # turn they belong to instead of splitting one turn into three.
    pending_clarification_question: str = ""
    for row in rows:
        role = _normalize_message_role(getattr(row, "message_type", "user"))
        content = str(getattr(row, "content", "") or "").strip()
        interrupt_type = str(getattr(row, "interrupt_type", "") or "").strip()
        if role == "user":
            if pending_clarification_question and current_turn:
                current_turn.setdefault("clarifications", []).append({
                    "question": pending_clarification_question,
                    "answer": content,
                })
                pending_clarification_question = ""
                continue
            if current_turn:
                # Flush prior turn if unfinished
                trail.append(current_turn)
            current_turn = _empty_turn(content)
        elif role == "assistant":
            if not current_turn:
                current_turn = _empty_turn("")
            if interrupt_type:
                # The question the agent asked — remember it, but leave the turn open
                # so the eventual answer lands on the same turn.
                pending_clarification_question = _clarification_question_text(row, content)
                continue
            current_turn["agent_response"] = content
            tp_raw = getattr(row, "thought_process", None)
            if tp_raw:
                try:
                    tp = json.loads(tp_raw)
                    sql = tp.get("sql") or tp.get("generated_sql") or ""
                    current_turn["generated_sql"] = sql
                    current_turn["grounded_tables"] = tp.get("grounded_tables") or []
                    si = tp.get("structured_intent") or {}
                    metric = si.get("metric") or tp.get("metric") or ""
                    current_turn["metrics"] = [metric] if isinstance(metric, str) and metric else metric
                    # Merge, don't replace — clarification rows recorded above are the
                    # only source when the graph never reached persist_assistant_turn.
                    current_turn["clarifications"] = _merge_clarifications(
                        current_turn.get("clarifications") or [],
                        tp.get("clarifications") or [],
                    )
                    # Carry pending_open_question through the DB round-trip
                    poq = tp.get("pending_open_question")
                    if isinstance(poq, dict) and poq.get("question"):
                        current_turn["pending_open_question"] = poq
                    
                    # If the assistant turn artifact has the original user_query, preserve it
                    user_q = tp.get("user_query")
                    if user_q:
                        current_turn["user_query"] = user_q
                except Exception as exc:
                    _log.debug("[memory] error parsing thought_process during trail rebuild: %s", exc)
            trail.append(current_turn)
            current_turn = {}
            pending_clarification_question = ""

    if pending_clarification_question and current_turn:
        current_turn.setdefault("clarifications", []).append({
            "question": pending_clarification_question,
            "answer": "",
        })
    if current_turn:
        trail.append(current_turn)
        
    # Filter out empty intermediate turns (e.g. clarification responses or plan approvals)
    # but keep the last turn in the trail if it is unfinished (represents active query).
    filtered_trail: list[dict] = []
    for i, turn in enumerate(trail):
        if (
            turn.get("agent_response")
            or turn.get("generated_sql")
            # A turn that only got as far as a clarification still carries what the
            # agent asked and what the user answered — dropping it loses that context.
            or turn.get("clarifications")
            or (i == len(trail) - 1)
        ):
            filtered_trail.append(turn)
        else:
            log_chat_history_debug(
                session_id_int,
                "Early return detected",
                {
                    "location": "nlsql.agent_core.memory._reconstruct_trail_from_db",
                    "reason": "dropping unfinished non-final turn during trail reconstruction",
                    "query": turn.get("user_query", ""),
                    "sql_present": bool(turn.get("generated_sql")),
                    "tables": turn.get("grounded_tables", []),
                    "metrics": turn.get("metrics", []),
                },
            )
            
    return filtered_trail


def log_memory_action(action_type: str, session_id: int, details: dict) -> None:
    """Append a clean, neat entry to backend/memory_logs.txt showing memory activity."""
    try:
        import os
        from datetime import datetime
        from pathlib import Path
        
        # Use relative path that works cross-platform
        backend_dir = Path(__file__).resolve().parent.parent
        log_path = backend_dir / "memory_logs.txt"
        
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        divider = "=" * 80
        
        # Format details nicely
        formatted_details = []
        for k, v in details.items():
            if isinstance(v, list):
                items_str = []
                for item in v:
                    if isinstance(item, dict):
                        trunc_item = {}
                        for ik, iv in item.items():
                            iv_str = str(iv)
                            if len(iv_str) > 150:
                                trunc_item[ik] = iv_str[:150] + " ... [TRUNCATED]"
                            else:
                                trunc_item[ik] = iv
                        items_str.append(str(trunc_item))
                    else:
                        items_str.append(str(item))
                formatted_details.append(f"  {k}: [\n    " + ",\n    ".join(items_str) + "\n  ]")
            elif isinstance(v, dict):
                trunc_dict = {}
                for dk, dv in v.items():
                    dv_str = str(dv)
                    if len(dv_str) > 150:
                        trunc_dict[dk] = dv_str[:150] + " ... [TRUNCATED]"
                    else:
                        trunc_dict[dk] = dv
                formatted_details.append(f"  {k}: {trunc_dict}")
            else:
                v_str = str(v)
                if len(v_str) > 200:
                    v_str = v_str[:200] + " ... [TRUNCATED]"
                formatted_details.append(f"  {k}: {v_str}")
                
        details_str = "\n".join(formatted_details)
        
        log_entry = (
            f"\n{divider}\n"
            f"TIMESTAMP: {timestamp}\n"
            f"SESSION ID: {session_id}\n"
            f"ACTION: {action_type}\n"
            f"DETAILS:\n{details_str}\n"
            f"{divider}\n"
        )
        
        with open(log_path, "a") as f:
            f.write(log_entry)
    except Exception as e:
        import logging
        logging.getLogger("nlsql.agent_core.memory").warning("[memory_logs] Failed to write to memory_logs.txt: %s", e)
