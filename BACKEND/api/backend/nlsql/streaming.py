"""SSE streaming layer for nlsql.

Wraps graph.astream_events(version="v2") and emits SSE-formatted events.

Event types emitted:
  thinking           — node starting, short message
  reasoning_token    — streamed LLM chain-of-thought token
  token              — final response tokens (explainer)
  node_complete      — node finished with summary
  clarification_request — adispatch_custom_event from any node asking clarification
  interrupt_request  — LangGraph interrupt() detected after stream ends
  final_answer       — full AgentStep JSON payload
  error              — pipeline error
  complete           — always last (absent when interrupted)
"""
import asyncio
import json
import logging
from typing import AsyncGenerator, Any

from sqlalchemy.ext.asyncio import AsyncSession

from nlsql.agent_core.memory import (
    persist_assistant_turn,
    persist_interrupt_turn,
    log_chat_history_debug,
    interrupt_question_text,
)
from nlsql.evidence_verifier import verify_claims
from nlsql.follow_ups import format_follow_ups_into_response, suggest_follow_ups
from nlsql.nodes.mini_explainer import is_social_reply
from nlsql.presentation import (
    REAL_CHART_TYPES,
    chart_axes_are_valid,
    chart_payload_for_persist,
    column_labels_for,
    ensure_table_chart_spec_for_sql_results,
    fallback_caption,
    filter_empty_metric_rows,
    highlight_values,
    humanize_column,
    resolve_chart_axes,
    resolve_response_type,
    result_columns,
)
from services.chart_suggestions import normalize_sql_expression_columns
from nlsql.sse_contract import (
    ThoughtStepClubber,
    build_complete_event,
    build_terminal_agent_step,
    lookup_node_meta,
    node_complete_event,
    phase_order_for,
    thinking_event,
)
from utils.report_helpers import convert_decimals_for_json
from core.maven_db_guard import (
    MavenDBAccessRestrictedError,
    format_maven_db_restricted_sse_event,
    resolve_maven_db_restriction,
)

_log = logging.getLogger("nlsql.streaming")

_REVIEW_PENDING_QUESTION = (
    "What rule should I use for this measure in your business?"
)


def _apply_answer_authority_label(response: str, *, authority: str, ran_sql: bool) -> str:
    """Add a natural follow-up when business meaning is still under review."""
    if authority != "provisional_schema" or not ran_sql or not response.strip():
        return response
    if _REVIEW_PENDING_QUESTION in response:
        return response
    return (
        f"{response}\n\n"
        "I worked this out from the available records and fields in your connected data. "
        "If your team uses a different meaning, exclusion, status, or date rule, reply with it "
        "and I’ll save that definition for admin review.\n\n"
        f"{_REVIEW_PENDING_QUESTION}"
    )


def _sse(event_dict: dict) -> str:
    return f"data: {json.dumps(event_dict)}\n\n"


def _parse_planner_note(note: str) -> dict | None:
    """Parse legacy planner clarification notes into question/answer pairs."""
    if not note:
        return None
    if "Questions asked:" not in note or "User answered:" not in note:
        return None
    try:
        q_part, a_part = note.split("User answered:", 1)
        question = q_part.split("Questions asked:", 1)[1].strip()
        answer = a_part.strip()
        if question and answer:
            return {"question": question, "answer": answer}
    except Exception:
        return None
    return None


# Nodes whose reasoning_token events we forward
_REASONING_NODES = {"phase1", "phase5"}

# Custom event name prefixes mapped to event type
_START_EVENTS = {
    "phase1_start", "phase2_start", "phase3_start", "phase4_start", "phase5_start",
    "classifier_start", "mini_explainer_start", "meta_agent_start",
    "sql_modifier_start", "validator_start", "executer_start",
    "synthesiser_start", "explainer_start",
    # new nodes (arch fixes)
    "feedback_start",
    "grounding_start", "planner_start", "reflection_start",
    "fallback_started",
    "schema_explorer_started",
    "sql_from_evidence_start",
    # connection-group multi-hop
    "group_hop_plan_start",
    "group_hop_exec_start",
}
_COMPLETE_EVENTS = {
    "phase1_complete", "phase2_complete", "phase3_complete",
    "phase4_complete", "phase5_complete", "classifier_complete",
    "mini_explainer_complete",
    "sql_modifier_complete", "validator_complete", "executer_complete",
    "synthesiser_complete", "explainer_complete", "meta_agent_complete",
    # new nodes (arch fixes)
    "feedback_complete",
    "grounding_complete", "planner_complete", "reflection_decision",
    "schema_explorer_completed",
    "sql_from_evidence_complete",
}
_GROUP_HOP_PROGRESS_EVENTS = frozenset({
    "group_hop_exec_step",
    "group_hop_merge",
    "group_hop_plan_ready",
    "group_hop_plan_blocked",
})
_EXPLORER_PASSTHROUGH_EVENTS = frozenset({
    "schema_search_progress",
    "schema_relationship_check",
    "schema_explorer_blocked",
    "schema_snapshot_loading",
    "schema_snapshot_exporting",
    "schema_snapshot_progress",
})


def _custom_event_node(name: str, *, complete: bool = False) -> str:
    if name == "reflection_decision":
        return "reflection"
    if complete:
        suffix = "_complete"
        if name.endswith(suffix):
            return name[: -len(suffix)]
        return name.replace(suffix, "")
    if name.endswith("_started"):
        return name[: -len("_started")]
    suffix = "_start"
    if name.endswith(suffix):
        return name[: -len(suffix)]
    return name.replace(suffix, "")


def _extract_root_run_id(event: dict) -> str | None:
    """Root LangGraph/LangSmith run id = event with empty parent_ids."""
    rid = event.get("run_id")
    if not rid:
        return None
    parent_ids = event.get("parent_ids")
    if parent_ids:
        return None
    return str(rid)


async def stream_graph_events(
    graph,
    graph_input: Any,
    config: dict,
    user_id: int,
    connection_id: int,
    db_session_id: int,
    db: AsyncSession,
) -> AsyncGenerator[str, None]:
    """Yield SSE strings from the LangGraph run."""

    # Cheap UUID stamp only — no LangSmith HTTP on the stream path.
    langsmith_run_id: str | None = None
    # Club consecutive same-title nodes into one Thought Process step; re-open on re-entry.
    step_clubber = ThoughtStepClubber()
    progress_seq = 0

    def _sse_progress(event_dict: dict) -> str:
        nonlocal progress_seq
        typ = event_dict.get("type")
        if typ in ("thinking", "node_complete", "reasoning_token", "thought_segment_start"):
            progress_seq += 1
            event_dict["seq"] = progress_seq
        phase = event_dict.get("phase")
        if phase:
            event_dict.setdefault("phase_order", phase_order_for(str(phase)))
        return _sse(event_dict)

    try:
        async for event in graph.astream_events(graph_input, config=config, version="v2"):
            if langsmith_run_id is None:
                langsmith_run_id = _extract_root_run_id(event)

            etype = event.get("event", "")
            name = event.get("name", "")
            data = event.get("data") or {}

            # ── Custom events from adispatch_custom_event ──────────────────
            if etype == "on_custom_event":
                payload = data if isinstance(data, dict) else {}

                if name in _START_EVENTS:
                    node = _custom_event_node(name)
                    # Long start messages are for logs only; step headers come from _NODE_META.
                    start_hint = str(payload.get("message") or "")
                    if node.startswith("group_hop"):
                        start_hint = start_hint or f"{node}..."
                    for frame in step_clubber.on_start(node, start_hint):
                        yield _sse_progress(json.loads(frame.removeprefix("data: ").strip()))

                elif name == "thought_segment_start":
                    yield _sse_progress({
                        "type": "thought_segment_start",
                        **payload,
                    })

                elif name == "reasoning_token":
                    raw_node = str(payload.get("node") or "")
                    emit_node = step_clubber.resolve_emit_node(raw_node)
                    _title, phase, _icon = lookup_node_meta(emit_node)
                    event = {
                        "type": "reasoning_token",
                        "node": emit_node,
                        "phase": phase,
                        "content": payload.get("content", ""),
                    }
                    step = payload.get("step")
                    if step:
                        event["step"] = step
                    yield _sse_progress(event)

                elif name == "token":
                    yield _sse({"type": "token", "content": payload.get("content", "")})

                elif name in _COMPLETE_EVENTS:
                    node = _custom_event_node(name, complete=True)
                    for frame in step_clubber.on_complete(node, payload):
                        yield _sse_progress(json.loads(frame.removeprefix("data: ").strip()))

                elif name in _GROUP_HOP_PROGRESS_EVENTS:
                    msg = str(payload.get("message") or name)
                    for frame in step_clubber.on_start("group_hop", msg):
                        yield _sse_progress(json.loads(frame.removeprefix("data: ").strip()))

                elif name in _EXPLORER_PASSTHROUGH_EVENTS:
                    yield _sse({"type": name, **payload})

                elif name == "clarification_request" or "ambiguous" in name or "interrupt" in name:
                    yield _sse({
                        "type":      "clarification_request",
                        "question":  payload.get("question", "Could you clarify your question?"),
                        "source":    payload.get("source", ""),
                        "session_id": db_session_id,
                        # Forward all extra fields (options for stale_hint, markdown for
                        # plan_preview, stale_name, etc.) so frontend can render rich UI.
                        **{k: v for k, v in payload.items()
                           if k not in ("question", "source")},
                    })

        for frame in step_clubber.flush():
            yield _sse_progress(json.loads(frame.removeprefix("data: ").strip()))

    except asyncio.CancelledError:
        _log.info(
            "[streaming] graph stream cancelled thread_id=%s session_id=%s",
            config.get("configurable", {}).get("thread_id", ""),
            db_session_id,
        )
        try:
            await db.rollback()
        except Exception:
            pass
        return
    except MavenDBAccessRestrictedError:
        _log.info("[streaming] Maven DB access restricted during graph execution")
        yield format_maven_db_restricted_sse_event()
        return
    except Exception as e:
        restricted = resolve_maven_db_restriction(e)
        if restricted is not None:
            _log.info("[streaming] Maven DB access restricted (wrapped) during graph execution")
            yield format_maven_db_restricted_sse_event()
            return
        _log.error("[streaming] graph error: %s", e, exc_info=True)
        yield _sse({"type": "error", "message": str(e)})
        return

    # ── Post-loop: check for interrupt() ───────────────────────────────────
    try:
        snapshot = graph.get_state(config)
        interrupt_payload = None
        for task in (getattr(snapshot, "tasks", None) or []):
            for intr in (getattr(task, "interrupts", None) or []):
                interrupt_payload = getattr(intr, "value", None) or intr
                break
            if interrupt_payload:
                break

        if interrupt_payload:
            p = interrupt_payload if isinstance(interrupt_payload, dict) else {"raw": str(interrupt_payload)}
            # Original user question — needed so FE can resume after messages refetch.
            user_prompt = ""
            if isinstance(graph_input, dict):
                user_prompt = str(graph_input.get("query") or "").strip()
            if not user_prompt:
                user_prompt = str((getattr(snapshot, "values", None) or {}).get("query") or "").strip()
            log_chat_history_debug(
                db_session_id,
                "Early return detected",
                {
                    "location": "nlsql.streaming.stream_graph_events",
                    "reason": "graph interrupted before final persistence",
                    "query": user_prompt or config.get("configurable", {}).get("thread_id", ""),
                    "interrupt_type": p.get("type", "clarification"),
                    "clarification_question": p.get("question", ""),
                    "conversation_id": config.get("configurable", {}).get("thread_id", ""),
                },
            )
            await persist_interrupt_turn(
                session_id_int=db_session_id,
                interrupt_payload=p,
                db=db,
                interrupt_type=p.get("type", "clarification"),
                prompt=user_prompt or None,
            )
            yield _sse({
                "type": "interrupt_request",
                "question": interrupt_question_text(p, p.get("question", "Could you clarify?")),
                "interrupt_type": p.get("type", "clarification"),
                "source": p.get("source", ""),
                "session_id": db_session_id,
                "original_query": user_prompt or None,
                "payload": {
                    **p,
                    "session_id": db_session_id,
                    **({"original_query": user_prompt} if user_prompt else {}),
                },
            })
            return  # no "complete" event when interrupted
    except Exception as e:
        _log.warning("[streaming] interrupt check failed: %s", e)

    # ── Final answer assembly ──────────────────────────────────────────────
    final_state = {}
    try:
        snapshot = graph.get_state(config)
        final_state = getattr(snapshot, "values", {}) or {}
    except Exception as e:
        _log.warning("[streaming] state fetch failed: %s", e)

    query_result = final_state.get("query_result") or []
    chart_spec = final_state.get("chart_spec") or {}
    generated_sql = final_state.get("generated_sql", "")
    try:
        query_result_safe = convert_decimals_for_json(query_result)
    except Exception:
        query_result_safe = query_result
    if not isinstance(query_result_safe, list):
        query_result_safe = []
    if query_result_safe and isinstance(query_result_safe[0], dict):
        expr_cols = list(query_result_safe[0].keys())
        query_result_safe, expr_cols = normalize_sql_expression_columns(
            query_result_safe, expr_cols
        )
    # Keep unfiltered rows for claim checks — zero aggregates are real answers.
    evidence_rows = [row for row in query_result_safe if isinstance(row, dict)]
    if isinstance(chart_spec, dict) and evidence_rows:
        resolved_cols = result_columns(query_result_safe)
        chart_spec = resolve_chart_axes(resolved_cols, query_result_safe, chart_spec)
        plot_type = str(chart_spec.get("type") or "").strip().lower()
        if plot_type in REAL_CHART_TYPES and not chart_axes_are_valid(chart_spec, resolved_cols):
            chart_spec = {**chart_spec, "type": "table", "x_axis": None, "y_axis": None}
    # Hide None/0 metric rows from charts & tables (and drop empty visuals entirely).
    measure_col = None
    if isinstance(chart_spec, dict):
        y_axis = chart_spec.get("y_axis")
        if isinstance(y_axis, str) and y_axis.strip():
            measure_col = y_axis.strip()
    query_result_safe = filter_empty_metric_rows(
        query_result_safe,
        measure_column=measure_col,
    )
    response_type = resolve_response_type(
        row_count=len(query_result_safe),
        col_count=(
            len(query_result_safe[0])
            if query_result_safe and isinstance(query_result_safe[0], dict)
            else 0
        ),
        llm_type=final_state.get("response_type", "answer"),
    )
    if not query_result_safe:
        chart_spec = {}
        if (final_state.get("response_type") or "").strip().lower() in {"chart", "table"}:
            response_type = "answer"
    final_response = final_state.get("final_response", "")
    ic = final_state.get("intent_classification") or {}
    is_learning = bool(ic.get("is_learning")) or ic.get("intent") == "learning"
    learning_type = (final_state.get("learning_type") or "none").strip() or "none"
    extracted_rule = (final_state.get("extracted_rule") or "").strip()

    claim_verification = final_state.get("claim_verification") or {}
    ran_sql = bool((generated_sql or "").strip())
    is_chat_reply = (
        is_social_reply(str(final_state.get("query") or ""))
        or final_state.get("response_mode") == "meta"
        or (
            (final_state.get("intent_classification") or {}).get("is_conversational")
            and not (final_state.get("intent_classification") or {}).get("is_data_query")
        )
    )
    # Never attach leftover SQL rows / claim badges to thanks / chat replies.
    if is_chat_reply or not ran_sql:
        query_result_safe = []
        evidence_rows = []
        chart_spec = {}
        claim_verification = {}
        generated_sql = ""
        ran_sql = False
        if is_chat_reply:
            response_type = "answer"
    chart_summary = chart_spec.get("summary") if chart_spec else ""
    if ran_sql and chart_summary and (evidence_rows or generated_sql):
        verified_summary, summary_verification = verify_claims(
            chart_summary, evidence_rows
        )
        if verified_summary != chart_summary or not claim_verification:
            claim_verification = summary_verification
        chart_spec = {**chart_spec, "summary": verified_summary}
        chart_summary = verified_summary
    if ran_sql and final_response and (evidence_rows or generated_sql):
        verified_response, delivery_verification = verify_claims(
            final_response, evidence_rows
        )
        if verified_response != final_response or not claim_verification:
            claim_verification = delivery_verification
        final_response = verified_response
    if ran_sql and not (final_response or "").strip() and query_result_safe:
        final_response = fallback_caption(
            query=str(final_state.get("query") or ""),
            row_count=len(query_result_safe),
            col_count=len(query_result_safe[0]) if query_result_safe else 0,
            rows=query_result_safe,
            response_type=response_type,
        )
    if final_response:
        final_response = highlight_values(
            final_response, evidence_rows if ran_sql else None
        )
    answer_authority = str(final_state.get("answer_authority") or "approved")
    final_response = _apply_answer_authority_label(
        final_response,
        authority=answer_authority,
        ran_sql=ran_sql,
    )
    pending_open_question = final_state.get("pending_open_question") or None
    if answer_authority == "provisional_schema" and ran_sql and final_response:
        pending_open_question = {
            "question": _REVIEW_PENDING_QUESTION,
            "raw": _REVIEW_PENDING_QUESTION,
            "source_query": str(final_state.get("query") or ""),
            "learning_type": "business_rule",
        }

    result_cols = result_columns(query_result_safe)
    if isinstance(chart_spec, dict) and result_cols:
        chart_spec = resolve_chart_axes(result_cols, query_result_safe, chart_spec)
        plot_type = str(chart_spec.get("type") or "").strip().lower()
        if plot_type in REAL_CHART_TYPES and not chart_axes_are_valid(chart_spec, result_cols):
            chart_spec = {**chart_spec, "type": "table", "x_axis": None, "y_axis": None}
    chart_spec = ensure_table_chart_spec_for_sql_results(
        chart_spec,
        ran_sql=ran_sql,
        rows=query_result_safe,
    )
    x_axis = chart_spec.get("x_axis") if chart_spec else None
    y_axis = chart_spec.get("y_axis") if chart_spec else None
    follow_up_chips = await suggest_follow_ups(
        query=str(final_state.get("query") or ""),
        row_count=len(query_result_safe) if isinstance(query_result_safe, list) else 0,
        has_sql=ran_sql,
        is_error=bool(final_state.get("execution_error")),
        is_chat=is_chat_reply,
        sql=generated_sql or "",
        columns=result_cols,
        db=db,
        company_code=str(final_state.get("company_code") or ""),
        connection_id=connection_id,
        chart_title=(chart_spec.get("title") if chart_spec else None),
        answer_caption=str(final_response or ""),
    )
    # GPT-style: weave suggestions into the answer text (not a separate chip payload).
    final_response = format_follow_ups_into_response(final_response or "", follow_up_chips)
    # Only keep claim_verification when numbers were actually checked/matched.
    if (claim_verification or {}).get("status") not in {"verified", "repaired"}:
        claim_verification = {}
    step_payload = {
        "response": final_response,
        "content": final_response,
        "response_type": response_type,
        "sql_query": generated_sql,
        "query_result": query_result_safe,
        "columns": result_cols,
        "column_labels": column_labels_for(query_result_safe),
        "plot_type": chart_spec.get("type") if chart_spec else None,
        "x_axis": x_axis,
        "y_axis": y_axis,
        "x_axis_label": humanize_column(x_axis) if x_axis else None,
        "y_axis_label": humanize_column(y_axis) if y_axis else None,
        "chart_title": chart_spec.get("title") if chart_spec else None,
        "chart_summary": chart_summary or None,
        "rows_count": len(query_result_safe) if isinstance(query_result_safe, list) else 0,
        "claim_verification": claim_verification,
        "answer_authority": answer_authority,
        "follow_ups": [],
    }
    if is_learning:
        step_payload.update({
            "is_learning": True,
            "learning_type": learning_type,
            "extracted_rule": extracted_rule,
        })
    if final_state.get("fallback_attempted"):
        step_payload["fallback_source"] = str(final_state.get("fallback_source") or "")
        fallback_trace = final_state.get("fallback_trace") or {}
        if fallback_trace:
            step_payload["fallback_trace"] = fallback_trace
    if langsmith_run_id:
        step_payload["langsmith_run_id"] = langsmith_run_id

    message_id: int | None = None

    # Persist assistant turn to MySQL + sync to Redis cache
    try:
        planner_notes = list(final_state.get("planner_clarification_notes") or [])
        structured_clarification = (final_state.get("structured_intent") or {}).get("clarification")
        clarification_pairs = list(final_state.get("clarification_pairs") or [])
        if not clarification_pairs:
            for note in planner_notes:
                parsed = _parse_planner_note(str(note))
                if parsed:
                    clarification_pairs.append(parsed)
        if not clarification_pairs and structured_clarification:
            clarification_pairs.append({
                "question": "Clarification",
                "answer": structured_clarification,
            })
        clarification_history = []
        if planner_notes:
            clarification_history.extend(planner_notes)
        if structured_clarification:
            clarification_history.append(structured_clarification)
        log_chat_history_debug(
            db_session_id,
            "About to generate SQL",
            {
                "original_query": final_state.get("query", ""),
                "clarification_history": clarification_history,
                "session_id": db_session_id,
                "conversation_id": config.get("configurable", {}).get("thread_id", ""),
                "state_id": id(final_state),
                "context_id": id(db),
            },
        )
        turn_artifact_dict = {
            "user_query": final_state.get("query", ""),
            "structured_intent": final_state.get("structured_intent", {}),
            "grounded_tables": final_state.get("grounded_tables", []),
            "kb_used": final_state.get("kb_used", {}),
            "generated_sql": generated_sql,
            "chart_spec": chart_spec,
            "final_response_summary": final_response,
            "claim_verification": claim_verification,
            "follow_up_type": final_state.get("follow_up_type", "new"),
            # Store pending_open_question so it survives the DB round-trip.
            # The router reads it from chat_history on the next fresh query.
            "pending_open_question": pending_open_question,
        }
        if langsmith_run_id:
            turn_artifact_dict["langsmith_run_id"] = langsmith_run_id
        if is_learning:
            turn_artifact_dict.update({
                "is_learning": True,
                "learning_type": learning_type,
                "extracted_rule": extracted_rule,
            })
        persist_chart = chart_payload_for_persist(
            chart_spec,
            ran_sql=ran_sql,
            rows=query_result_safe,
            columns=result_cols,
            column_labels=column_labels_for(query_result_safe),
            sql_query=generated_sql or None,
        )
        message_id = await persist_assistant_turn(
            session_id_int=db_session_id,
            content=final_response or "",
            sql_query=generated_sql or None,
            chart_data=json.dumps(persist_chart) if persist_chart else None,
            db=db,
            clarifications=clarification_pairs or None,
            turn_artifact=turn_artifact_dict,
        )
        _log.debug(
            "[streaming] turn persisted session=%s message_id=%s langsmith_run_id=%s has_sql=%s",
            db_session_id,
            message_id,
            langsmith_run_id,
            bool(generated_sql),
        )
    except Exception as e:
        _log.warning("[streaming] persist/sync failed: %s", e)

    semantic_layer = (
        final_state.get("semantic_layer_consumption")
        or (final_state.get("assembled_context") or {}).get("semantic_layer_consumption")
        or {}
    )
    pipeline_summary = {
        "tables_used": list(final_state.get("grounded_tables") or []),
        "syntax_valid": bool(final_state.get("validation_passed")),
    }
    if semantic_layer:
        step_payload["semantic_layer_consumption"] = semantic_layer
        pipeline_summary["semantic_layer"] = semantic_layer
    yield _sse(build_terminal_agent_step(
        content=final_response or "",
        response_type=response_type,
        payload=step_payload,
        session_id=db_session_id,
        message_id=message_id,
        pipeline_summary=pipeline_summary,
        is_learning=is_learning,
        langsmith_run_id=langsmith_run_id,
    ))
    yield _sse(build_complete_event(
        session_id=db_session_id,
        message_id=message_id,
        pipeline_summary=pipeline_summary,
        langsmith_run_id=langsmith_run_id,
    ))
