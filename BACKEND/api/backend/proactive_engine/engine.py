"""Proactive Engine turn orchestration: route → (plan) → execute → compose → remember."""
from __future__ import annotations

import asyncio
import json
import time
from typing import Any, AsyncIterator, Optional

from sqlalchemy.ext.asyncio import AsyncSession

from models import ChatSession, User
from proactive_engine import memory as engine_memory
from proactive_engine import sse
from proactive_engine.composer import (
    compose_stream,
    evidence_label,
    not_available_text,
)
from proactive_engine.config import get_engine_settings
from proactive_engine.executors import (
    ANSWERED,
    CLARIFICATION,
    PENDING,
    BranchResult,
    EngineContext,
    run_branch,
)
from proactive_engine.planner import plan_subtasks
from proactive_engine.router import (
    ROUTE_CLARIFY,
    ROUTE_DIRECT,
    ROUTE_SINGLE,
    RoutePlan,
    plan_route,
    resolve_clarification_choice,
)
from proactive_engine.sources import (
    KIND_DOCUMENT,
    KnowledgeSource,
    ensure_branch_session,
    list_sources,
    set_pending_interrupt,
)
from proactive_engine.tracing import log_stage

TYPEWRITER_CHARS = 24

_INTERRUPT_CARD_KEYS = (
    "markdown",
    "plan_markdown",
    "options",
    "choices",
    "questions",
    "clarification_questions",
    "has_clarifications",
    "complexity",
    "steps_summary",
    "plan_changes_summary",
    "source",
    "original_query",
)


def interrupt_persist_payload(
    event: Optional[dict[str, Any]],
    *,
    question: str,
    itype: str,
) -> dict[str, Any]:
    """Flatten an SSE interrupt event so parent-session history keeps the card body.

    Live UI reads `payload.markdown` / `questions`. Persisting only `{type, question}`
    made refresh show the header with no questions.
    """
    event = event if isinstance(event, dict) else {}
    inner = event.get("payload") if isinstance(event.get("payload"), dict) else {}
    merged: dict[str, Any] = {**event, **inner}
    out: dict[str, Any] = {
        "type": str(merged.get("type") or event.get("interrupt_type") or itype or "clarification"),
        "question": str(merged.get("question") or event.get("question") or question or "").strip(),
    }
    for key in _INTERRUPT_CARD_KEYS:
        val = merged.get(key)
        if val in (None, "", [], {}):
            continue
        out[key] = val
    if not out["question"]:
        out["question"] = str(question or "").strip()
    return out


def _source_signature(sources: list[KnowledgeSource]) -> str:
    return ",".join(sorted(s.key for s in sources))[:255]


def _with_memory(question: str, hits: list[dict[str, Any]]) -> str:
    if not hits:
        return question
    notes = "; ".join(f"{h['answer']}" for h in hits[:2] if h.get("answer"))
    return f"{question}\n\n(Previously clarified by the user: {notes})" if notes else question


async def _typewrite(text: str, block_id: str) -> AsyncIterator[str]:
    for i in range(0, len(text), TYPEWRITER_CHARS):
        yield sse.token(text[i : i + TYPEWRITER_CHARS], block_id=block_id)
        await asyncio.sleep(0.01)


def _blocks_for(results: list[BranchResult], text: str) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = [{"block_id": "b_text", "block_type": sse.BLOCK_TEXT, "content": text}]
    for i, r in enumerate(results):
        # A branch that abstained on the *text* may still have a figure to
        # show. "Show me the architecture diagram" can fail to find a
        # matching passage and still have the diagram in hand, and dropping
        # the picture because the prose abstained is how the reader gets a
        # bare "there are none" from a document that has plenty.
        if r.status not in (ANSWERED, "abstained"):
            continue
        ref = sse.source_ref(r.source)
        if r.analytical:
            blocks.append(
                {
                    "block_id": f"b_analytical_{i}",
                    "block_type": sse.BLOCK_ANALYTICAL,
                    "label": evidence_label(i),
                    "source": ref,
                    "question": r.question,
                    **r.analytical,
                }
            )
        if r.citations:
            blocks.append(
                {
                    "block_id": f"b_citation_{i}",
                    "block_type": sse.BLOCK_CITATION,
                    "label": evidence_label(i),
                    "source": ref,
                    "question": r.question,
                    "citations": r.citations,
                }
            )
        # The figures that belong with this answer. A document answer that
        # talked about a diagram has to show the diagram -- the description
        # alone is what made "show me the diagram" feel like a dead end.
        figures = (r.meta or {}).get("figures") or []
        if figures:
            blocks.append(
                {
                    "block_id": f"b_figure_{i}",
                    "block_type": sse.BLOCK_FIGURE,
                    "label": evidence_label(i),
                    "source": ref,
                    "question": r.question,
                    "figures": figures,
                }
            )
    return blocks


def _answer_kind(blocks: list[dict[str, Any]]) -> str:
    # A figure is an attachment to the answer, not a kind of answer. It rides
    # along with the text and the citations, so it must not turn a plain
    # citation answer into a "mixed" one.
    kinds = {
        b["block_type"]
        for b in blocks
        if b["block_type"] not in (sse.BLOCK_TEXT, sse.BLOCK_FIGURE)
    }
    if not kinds:
        return sse.KIND_TEXT
    if kinds == {sse.BLOCK_ANALYTICAL}:
        return sse.KIND_ANALYTICAL
    if kinds == {sse.BLOCK_CITATION}:
        return sse.KIND_CITATION
    return sse.KIND_MIXED


def _follow_ups_from_results(results: list[BranchResult]) -> list[dict[str, str]]:
    """The next questions a branch suggests, gathered across every branch.

    A document branch produces them (the questions a reader would naturally
    ask next about that document). They are collected here because the
    payload is built once, after all branches have run, and the chat reads
    the chips from that one payload.
    """
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for result in results or []:
        if result.status != ANSWERED:
            continue
        for item in (result.meta or {}).get("follow_ups") or []:
            if not isinstance(item, dict):
                continue
            query = str(item.get("query") or item.get("label") or "").strip()
            if not query:
                continue
            key = query.lower()
            if key in seen:
                continue
            seen.add(key)
            label = str(item.get("label") or query).strip()
            out.append({"label": label, "query": query, "kind": str(item.get("kind") or "document")})
            if len(out) >= 4:
                return out
    return out


def _compat_payload(
    blocks: list[dict[str, Any]],
    text: str,
    follow_ups: Optional[list[dict[str, str]]] = None,
) -> dict[str, Any]:
    """Legacy AgentStep payload so the current chat UI renders the first table/chart."""
    payload: dict[str, Any] = {
        "response": text,
        "content": text,
        "follow_ups": follow_ups or [],
    }
    analytical = next((b for b in blocks if b["block_type"] == sse.BLOCK_ANALYTICAL), None)
    if analytical:
        chart = analytical.get("chart") or {}
        payload.update(
            {
                "sql_query": analytical.get("sql") or "",
                "query_result": analytical.get("rows") or [],
                "columns": analytical.get("columns") or [],
                "column_labels": analytical.get("column_labels") or {},
                "rows_count": analytical.get("rows_count") or 0,
                "plot_type": chart.get("plot_type"),
                "x_axis": chart.get("x_axis"),
                "y_axis": chart.get("y_axis"),
                "chart_title": chart.get("title"),
                "chart_summary": chart.get("summary"),
            }
        )
    citations = [c for b in blocks if b["block_type"] == sse.BLOCK_CITATION for c in b.get("citations", [])]
    if citations:
        payload["citations"] = citations
    # The pictures that belong with this answer. The legacy payload is what the
    # chat's final-answer handler reads, so the figures have to be in here for
    # the client to ever see them.
    figures = [f for b in blocks if b["block_type"] == sse.BLOCK_FIGURE for f in b.get("figures", [])]
    if figures:
        payload["figures"] = figures
    return payload


class TurnRunner:
    def __init__(
        self,
        *,
        db: AsyncSession,
        ctx: EngineContext,
        session: ChatSession,
        question: str,
        forced_source_keys: Optional[list[str]] = None,
        user_display_message: Optional[str] = None,
    ):
        self.db = db
        self.ctx = ctx
        self.session = session
        self.question = question.strip()
        self.forced_source_keys = forced_source_keys
        self.user_display_message = (user_display_message or "").strip() or None
        self.settings = get_engine_settings()
        self.company = str(getattr(ctx.user, "company_id", "") or "")
        self.t0 = time.perf_counter()

    # ── persistence ──────────────────────────────────────────────────────
    async def _persist_user(self, text: str) -> None:
        from nlsql.agent_core.memory import persist_user_turn

        await persist_user_turn(self.session, text, None, self.db)

    async def _persist_assistant(
        self,
        text: str,
        *,
        blocks: list[dict[str, Any]],
        plan: Optional[RoutePlan],
        answer_kind: str,
        results: Optional[list[BranchResult]] = None,
        follow_ups: Optional[list[dict[str, str]]] = None,
    ) -> Optional[int]:
        from nlsql.agent_core.memory import persist_assistant_turn

        analytical = next((b for b in blocks if b["block_type"] == sse.BLOCK_ANALYTICAL), None)
        chart = (analytical or {}).get("chart") or None
        detail_level = str(getattr(self.ctx, "detail_level", None) or "standard")
        doc_meta = {}
        for result in results or []:
            if not isinstance(getattr(result, "meta", None), dict):
                continue
            if result.meta.get("document_detail_level"):
                doc_meta["document_detail_level"] = result.meta.get("document_detail_level")
            if result.meta.get("abstained") is True:
                doc_meta["abstained"] = True
            if result.meta.get("chunk_ids"):
                doc_meta["chunk_ids"] = result.meta.get("chunk_ids")
        if detail_level == "elaborate":
            doc_meta["document_detail_level"] = "elaborate"
            doc_meta["document_elaborated"] = True
        # The next questions the reader could ask. Persisted so a reloaded
        # chat keeps the chips -- the client reads them back out of
        # `thought_process.follow_ups`.
        if follow_ups:
            doc_meta["follow_ups"] = follow_ups
        artifact = {
            "user_query": self.question,
            "answer_kind": answer_kind,
            "engine": {
                "trace_id": self.ctx.trace_id,
                "answer_kind": answer_kind,
                "route": plan.debug() if plan else None,
                "blocks": [
                    {k: v for k, v in b.items() if k not in {"rows", "content"}} for b in blocks
                ],
            },
            **doc_meta,
        }
        return await persist_assistant_turn(
            session_id_int=self.session.id,
            content=text or "",
            sql_query=(analytical or {}).get("sql") or None,
            chart_data=json.dumps(chart) if chart and any(chart.values()) else None,
            db=self.db,
            turn_artifact=artifact,
            prompt=self.question,
        )

    async def _persist_interrupt(
        self,
        question: str,
        itype: str,
        event: Optional[dict[str, Any]] = None,
    ) -> None:
        from nlsql.agent_core.memory import persist_interrupt_turn

        await persist_interrupt_turn(
            session_id_int=self.session.id,
            interrupt_payload=interrupt_persist_payload(event, question=question, itype=itype),
            db=self.db,
            interrupt_type=itype,
            prompt=self.question,
        )

    # ── terminal emitters ───────────────────────────────────────────────
    async def _finish(
        self,
        text: str,
        *,
        results: list[BranchResult],
        plan: Optional[RoutePlan],
        kind_override: Optional[str] = None,
        stream_text: bool = True,
        response_type: str = "answer",
    ) -> AsyncIterator[str]:
        from nlsql.sse_contract import build_terminal_agent_step

        if stream_text and text:
            async for frame in _typewrite(text, "b_text"):
                yield frame
        blocks = _blocks_for(results, text)
        for block in blocks[1:]:
            yield sse.answer_block(block)
        answer_kind = kind_override or _answer_kind(blocks)
        follow_ups = _follow_ups_from_results(results)
        message_id = await self._persist_assistant(
            text,
            blocks=blocks,
            plan=plan,
            answer_kind=answer_kind,
            results=results,
            follow_ups=follow_ups,
        )
        event = build_terminal_agent_step(
            content=text,
            response_type=response_type,
            payload=_compat_payload(blocks, text, follow_ups),
            session_id=self.session.id,
            message_id=message_id,
        )
        event.update(
            {
                "answer_kind": answer_kind,
                "blocks": blocks,
                "sources": [sse.source_ref(r.source) for r in results],
                "trace_id": self.ctx.trace_id,
            }
        )
        detail_level = str(getattr(self.ctx, "detail_level", None) or "standard")
        if detail_level == "elaborate":
            event["document_detail_level"] = "elaborate"
            payload = event.get("payload") if isinstance(event.get("payload"), dict) else None
            if payload is not None:
                payload["document_detail_level"] = "elaborate"
                payload["documentAnswer"] = True
        if answer_kind == sse.KIND_NOT_AVAILABLE:
            event["abstained"] = True
            payload = event.get("payload") if isinstance(event.get("payload"), dict) else None
            if payload is not None:
                payload["abstained"] = True
        yield sse.sse(event)
        yield sse.complete(session_id=self.session.id, message_id=message_id, trace_id=self.ctx.trace_id)
        log_stage(
            "turn_done",
            session_id=self.session.id,
            answer_kind=answer_kind,
            route=plan.route if plan else None,
            branches=len(results),
            total_ms=round((time.perf_counter() - self.t0) * 1000, 1),
        )

    async def _ask(self, question: str, *, options: list[str], itype: str, source_key: Optional[str]) -> AsyncIterator[str]:
        await self._persist_interrupt(
            question,
            itype,
            {
                "type": itype,
                "question": question,
                "options": options,
                "source": source_key or "",
                "original_query": self.question,
                "payload": {
                    "type": itype,
                    "question": question,
                    "options": options,
                    "original_query": self.question,
                },
            },
        )
        yield sse.sse(
            {
                "type": "interrupt_request",
                "interrupt_type": itype,
                "question": question,
                "options": options,
                "source": source_key or "",
                "session_id": self.session.id,
                "original_query": self.question,
                "trace_id": self.ctx.trace_id,
                "payload": {
                    "type": itype,
                    "question": question,
                    "options": options,
                    "session_id": self.session.id,
                    "original_query": self.question,
                },
            }
        )
        log_stage(
            "turn_done",
            session_id=self.session.id,
            answer_kind=sse.KIND_CLARIFICATION,
            source=source_key,
            total_ms=round((time.perf_counter() - self.t0) * 1000, 1),
        )

    # ── main ─────────────────────────────────────────────────────────────
    async def run(self) -> AsyncIterator[str]:
        log_stage("turn_start", session_id=self.session.id, user_id=self.ctx.user.id, question=self.question[:200])

        sources = await list_sources(self.db, user=self.ctx.user, session=self.session)
        from nlsql.agent_core.memory import load_chat_history

        self.ctx.history = await load_chat_history(self.session.id, self.db)
        signature = _source_signature(sources)

        # Resume a pending clarification (engine-level or a branch interrupt).
        pending = await engine_memory.pop_pending_clarification(self.session.id)
        branch_waiting = next((s for s in sources if s.pending_interrupt), None)
        # Elaborate turns retrieve with the original query but show "Elaborate" in history.
        await self._persist_user(self.user_display_message or self.question)

        if (pending and pending.get("kind") == "branch") or (not pending and branch_waiting):
            key = (pending or {}).get("source_key") or (branch_waiting.key if branch_waiting else None)
            target = next((s for s in sources if s.key == key), None)
            if target is not None:
                log_stage("resume_branch", source=target.key)
                await set_pending_interrupt(self.db, session=self.session, source=target, pending=False)
                if pending:
                    await engine_memory.remember(
                        self.db,
                        company_code=self.company,
                        user_id=self.ctx.user.id,
                        question=str(pending.get("question") or ""),
                        clarification_question=pending.get("clarification"),
                        answer=self.question,
                        source_signature=signature,
                    )
                plan = RoutePlan(route=ROUTE_SINGLE, targets=[target], reason="resume_branch_clarification")
                async for frame in self._run_single(plan, target, resume_answer=self.question, memory_hits=[]):
                    yield frame
                return

        forced = self.forced_source_keys
        routing_question = self.question
        if pending and pending.get("kind") == "engine":
            original = str(pending.get("question") or "")
            choice = resolve_clarification_choice(self.question, sources)
            await engine_memory.remember(
                self.db,
                company_code=self.company,
                user_id=self.ctx.user.id,
                question=original,
                clarification_question=pending.get("clarification"),
                answer=self.question,
                source_signature=signature,
            )
            if choice:
                forced = choice
                routing_question = original
            elif original:
                routing_question = f"{original} ({self.question})"
            log_stage("resume_engine_clarification", forced=forced, question=routing_question[:160])

        memory_hits = await engine_memory.recall(
            self.db,
            company_code=self.company,
            user_id=self.ctx.user.id,
            question=routing_question,
            source_signature=signature,
        )
        plan = await plan_route(
            question=routing_question,
            sources=sources,
            history=self.ctx.history,
            memory_hits=memory_hits,
            clarifications_used=1 if pending else 0,
            forced_source_keys=forced,
        )
        log_stage("route", **plan.debug())
        if self.settings.expose_route_debug:
            yield sse.route_decision({**plan.debug(), "trace_id": self.ctx.trace_id})
        self.question = routing_question

        if plan.route == ROUTE_DIRECT:
            async for frame in self._finish(plan.direct_reply or "", results=[], plan=plan):
                yield frame
            return
        if plan.route == ROUTE_CLARIFY:
            await engine_memory.set_pending_clarification(
                self.session.id,
                {"kind": "engine", "question": routing_question, "clarification": plan.clarification},
            )
            async for frame in self._ask(
                plan.clarification or "Could you clarify?",
                options=plan.clarification_options,
                itype="engine_clarification",
                source_key=None,
            ):
                yield frame
            return
        if plan.route == ROUTE_SINGLE:
            async for frame in self._run_single(plan, plan.targets[0], memory_hits=memory_hits):
                yield frame
            return
        async for frame in self._run_multi(plan, memory_hits=memory_hits):
            yield frame

    async def _branch_session_for(self, source: KnowledgeSource) -> Optional[int]:
        if source.kind == KIND_DOCUMENT:
            return None
        return await ensure_branch_session(self.db, user=self.ctx.user, session=self.session, source=source)

    async def _run_single(
        self,
        plan: RoutePlan,
        source: KnowledgeSource,
        *,
        memory_hits: list[dict[str, Any]],
        resume_answer: Optional[str] = None,
    ) -> AsyncIterator[str]:
        branch_sid = await self._branch_session_for(source)
        question = self.question if resume_answer else _with_memory(self.question, memory_hits)
        result: Optional[BranchResult] = None
        async for kind, item in run_branch(
            self.ctx,
            source,
            question,
            branch_session_id=branch_sid,
            resume_answer=resume_answer,
            passthrough=True,
        ):
            if kind == "sse":
                yield sse.sse(item)
            elif kind == "sse_thinking":
                phase = item[2] if len(item) > 2 else "investigation"
                yield sse.thinking(item[0], item[1], phase=phase)
            elif kind == "result":
                result = item
        if result is None:
            async for frame in self._finish(not_available_text([], question=self.question), results=[], plan=plan, kind_override=sse.KIND_NOT_AVAILABLE):
                yield frame
            return

        if result.status == CLARIFICATION:
            await set_pending_interrupt(self.db, session=self.session, source=source, pending=True)
            await engine_memory.set_pending_clarification(
                self.session.id,
                {
                    "kind": "branch",
                    "source_key": source.key,
                    "question": self.question,
                    "clarification": result.text,
                },
            )
            event = dict(result.interrupt or {})
            event.update({"session_id": self.session.id, "trace_id": self.ctx.trace_id, "source": source.key})
            if isinstance(event.get("payload"), dict):
                event["payload"] = {**event["payload"], "session_id": self.session.id}
            await self._persist_interrupt(
                result.text,
                str(event.get("interrupt_type") or "clarification"),
                event,
            )
            yield sse.sse(event)
            log_stage("turn_done", session_id=self.session.id, answer_kind=sse.KIND_CLARIFICATION, source=source.key)
            return

        if result.status == ANSWERED:
            text = result.text
            note = str(result.meta.get("pending_note") or "")
            if note:
                text = f"{text}\n\n_{note}_"
            # DB branches already streamed their own tokens; documents are typewritten here.
            async for frame in self._finish(
                text,
                results=[result],
                plan=plan,
                stream_text=source.kind == KIND_DOCUMENT,
                response_type=str((result.final_event or {}).get("response_type") or "answer"),
            ):
                yield frame
            return

        if result.status == PENDING:
            async for frame in self._finish(result.text, results=[result], plan=plan, kind_override=sse.KIND_TEXT):
                yield frame
            return
        async for frame in self._finish(not_available_text([result], question=self.question), results=[result], plan=plan, kind_override=sse.KIND_NOT_AVAILABLE):
            yield frame

    async def _run_multi(self, plan: RoutePlan, *, memory_hits: list[dict[str, Any]]) -> AsyncIterator[str]:
        history_hint = "\n".join(f"{m.get('role')}: {str(m.get('content') or '')[:200]}" for m in self.ctx.history[-4:])
        tasks = await plan_subtasks(self.question, plan.targets, decompose=plan.decompose, history_hint=history_hint)
        log_stage("plan", steps=[f"{t.source.key}: {t.question[:100]}" for t in tasks])
        branch_sids = {}
        for task in tasks:
            if task.source.key not in branch_sids:
                branch_sids[task.source.key] = await self._branch_session_for(task.source)

        progress: asyncio.Queue = asyncio.Queue()
        names = ", ".join(dict.fromkeys(t.source.name for t in tasks))
        yield sse.thinking("engine_parallel", f"Checking {names}", phase="investigation", icon="git-branch")

        async def _drive(task_index: int) -> BranchResult:
            task = tasks[task_index]
            result: Optional[BranchResult] = None
            async for kind, item in run_branch(
                self.ctx,
                task.source,
                _with_memory(task.question, memory_hits),
                branch_session_id=branch_sids.get(task.source.key),
                passthrough=False,
            ):
                if kind == "progress" and item:
                    await progress.put(f"{task.source.name}: {item}")
                elif kind == "result":
                    result = item
            return result or BranchResult(source=task.source, question=task.question, status="error", error="no result")

        runners = [asyncio.create_task(_drive(i)) for i in range(len(tasks))]
        deadline = time.monotonic() + self.settings.branch_timeout_s
        pending_tasks = set(runners)
        last_title = ""
        while pending_tasks and time.monotonic() < deadline:
            done, pending_tasks = await asyncio.wait(pending_tasks, timeout=0.5)
            while not progress.empty():
                title = progress.get_nowait()
                if title != last_title:
                    last_title = title
                    yield sse.thinking("engine_branch", title, phase="investigation")
        for t in pending_tasks:
            t.cancel()
        results: list[BranchResult] = []
        for i, runner in enumerate(runners):
            if runner.done() and not runner.cancelled() and runner.exception() is None:
                results.append(runner.result())
            else:
                results.append(
                    BranchResult(source=tasks[i].source, question=tasks[i].question, status="error", error="timed out")
                )
        yield sse.node_complete("engine_parallel", f"Checked {len(results)} source(s)")

        answered = [r for r in results if r.has_evidence]
        clarifying = next((r for r in results if r.status == CLARIFICATION), None)
        if not answered:
            if clarifying is not None:
                async for frame in self._ask_branch(clarifying):
                    yield frame
                return
            pending_docs = [r for r in results if r.status == PENDING]
            text = (
                pending_docs[0].text
                if pending_docs and len(pending_docs) == len(results)
                else not_available_text(results, question=self.question)
            )
            async for frame in self._finish(text, results=results, plan=plan, kind_override=sse.KIND_NOT_AVAILABLE):
                yield frame
            return

        if clarifying is not None:
            await set_pending_interrupt(self.db, session=self.session, source=clarifying.source, pending=True)
            await engine_memory.set_pending_clarification(
                self.session.id,
                {
                    "kind": "branch",
                    "source_key": clarifying.source.key,
                    "question": clarifying.question,
                    "clarification": clarifying.text,
                },
            )

        if len(answered) == 1 and clarifying is None:
            only = answered[0]
            text = only.text
            pending_notes = [r.text for r in results if r is not only and r.status == PENDING and r.text]
            misses = [
                r.source.name
                for r in results
                if r is not only and r.status not in {PENDING, CLARIFICATION}
            ]
            if pending_notes:
                text = f"{text}\n\n" + "\n\n".join(pending_notes)
            if misses:
                text += f"\n\n_Not found in: {', '.join(misses)}._"
            async for frame in self._finish(text, results=results, plan=plan):
                yield frame
            return

        yield sse.thinking("engine_compose", "Combining the answers", phase="synthesis", icon="sparkles")
        parts: list[str] = []
        t_compose = time.perf_counter()
        async for chunk in compose_stream(self.question, results, user=self.ctx.user, memory_hits=memory_hits):
            parts.append(chunk)
            yield sse.token(chunk, block_id="b_text")
        log_stage("compose", branches=len(answered), latency_ms=round((time.perf_counter() - t_compose) * 1000, 1))
        async for frame in self._finish("".join(parts).strip(), results=results, plan=plan, stream_text=False):
            yield frame

    async def _ask_branch(self, result: BranchResult) -> AsyncIterator[str]:
        await set_pending_interrupt(self.db, session=self.session, source=result.source, pending=True)
        await engine_memory.set_pending_clarification(
            self.session.id,
            {
                "kind": "branch",
                "source_key": result.source.key,
                "question": result.question,
                "clarification": result.text,
            },
        )
        options = list(((result.interrupt or {}).get("payload") or {}).get("options") or [])
        async for frame in self._ask(
            result.text, options=options, itype="clarification", source_key=result.source.key
        ):
            yield frame
