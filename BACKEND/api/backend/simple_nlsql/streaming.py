"""SSE streaming for POST /simple-nl-sql/stream."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, AsyncGenerator

from sqlalchemy.ext.asyncio import AsyncSession

from nlsql.agent_core.memory import log_chat_history_debug, persist_assistant_turn, persist_interrupt_turn
from nlsql.evidence_verifier import verify_claims
from nlsql.follow_ups import format_follow_ups_into_response, suggest_follow_ups
from nlsql.nodes.mini_explainer import is_social_reply
from nlsql.presentation import (
    chart_payload_for_persist,
    column_labels_for,
    ensure_table_chart_spec_for_sql_results,
    fallback_caption,
    filter_empty_metric_rows,
    highlight_values,
    resolve_response_type,
    result_columns,
)
from nlsql.sse_contract import (
    ThoughtStepClubber,
    build_complete_event,
    build_terminal_agent_step,
    node_complete_event,
    thinking_event,
)
from nlsql.agent_core.reasoning import reasoning_sse_events
from simple_nlsql.flow_log import FlowLogRun, start_flow_log
from simple_nlsql import settings as simple_nlsql_settings
from utils.report_helpers import convert_decimals_for_json
from core.maven_db_guard import (
    MavenDBAccessRestrictedError,
    format_maven_db_restricted_sse_event,
    resolve_maven_db_restriction,
)

_log = logging.getLogger("simple_nlsql.streaming")

_EXPLORER_EVENTS = {
    "schema_explorer_started",
    "schema_search_progress",
    "schema_relationship_check",
    "schema_explorer_completed",
    "schema_explorer_blocked",
    "schema_snapshot_loading",
    "schema_snapshot_exporting",
    "schema_snapshot_progress",
}

_START_EVENTS = {
    "phase1_start",
    "mini_explainer_start",
    "meta_agent_start",
    "validator_start",
    "executer_start",
    "synthesiser_start",
    "explainer_start",
    "sql_from_evidence_start",
    "reflection_start",
}

_COMPLETE_EVENTS = {
    "phase1_complete",
    "mini_explainer_complete",
    "meta_agent_complete",
    "validator_complete",
    "executer_complete",
    "synthesiser_complete",
    "explainer_complete",
    "sql_from_evidence_complete",
    "reflection_decision",
}


def _custom_event_node(name: str, *, complete: bool = False) -> str:
    if name == "reflection_decision":
        return "reflection"
    suffix = "_complete" if complete else "_start"
    if name.endswith(suffix):
        return name[: -len(suffix)]
    return name.replace(suffix, "")


def _sse(event_dict: dict) -> str:
    return f"data: {json.dumps(event_dict)}\n\n"


def _outer_reasoning_step(node: str) -> str:
    if node in {"phase1_breakdown", "mini_explainer"}:
        return "investigation"
    if node in {"sql_from_evidence", "validator", "executer", "reflector"}:
        return "sql_generation"
    if node in {"synthesiser", "explainer", "meta_agent"}:
        return "synthesis"
    if node == "explorer":
        return "trace"
    return "investigation"


async def stream_graph_events(
    graph,
    graph_input: Any,
    config: dict,
    user_id: int,
    connection_id: int,
    db_session_id: int,
    db: AsyncSession,
    *,
    flow_log: FlowLogRun | None = None,
) -> AsyncGenerator[str, None]:
    """Yield SSE strings from the simple NL-SQL LangGraph run."""
    langsmith_run_id: str | None = None
    flow_error: str | None = None
    outer_reasoning_keys: set[str] = set()
    # Club consecutive same-title nodes into one Thought Process step; re-open on re-entry.
    step_clubber = ThoughtStepClubber()

    try:
        async for event in graph.astream_events(graph_input, config=config, version="v2"):
            if flow_log is not None:
                flow_log.handle_langgraph_event(event)

            etype = event.get("event", "")
            name = event.get("name", "")
            data = event.get("data") or {}
            meta = event.get("metadata") or {}
            graph_node = str(meta.get("langgraph_node") or name or "")

            if simple_nlsql_settings.SIMPLE_NLSQL_STREAM_REASONING and etype == "on_chat_model_stream":
                chunk = data.get("chunk")
                if chunk is not None and graph_node:
                    emit_node = step_clubber.resolve_emit_node(graph_node)
                    step = _outer_reasoning_step(graph_node)
                    for reasoning_event in reasoning_sse_events(
                        chunk,
                        node=emit_node,
                        step=step,
                        tracker=outer_reasoning_keys,
                    ):
                        yield _sse(reasoning_event)
                continue

            if simple_nlsql_settings.SIMPLE_NLSQL_STREAM_REASONING and etype == "on_chat_model_end":
                if graph_node:
                    outer_reasoning_keys.discard(
                        f"{graph_node}:{_outer_reasoning_step(graph_node)}"
                    )
                continue

            if etype == "on_custom_event":
                payload = data if isinstance(data, dict) else {}

                if name in _EXPLORER_EVENTS:
                    yield _sse({"type": name, **payload})
                    continue

                if name in _START_EVENTS:
                    node = _custom_event_node(name)
                    for frame in step_clubber.on_start(
                        node,
                        str(payload.get("message") or f"{node}..."),
                    ):
                        yield frame
                    continue

                if name in _COMPLETE_EVENTS:
                    node = _custom_event_node(name, complete=True)
                    for frame in step_clubber.on_complete(node, payload):
                        yield frame
                    continue

                if name == "token":
                    yield _sse({"type": "token", "content": payload.get("content", "")})
                    continue

                if name == "reasoning_start":
                    raw_node = str(payload.get("node") or "")
                    yield _sse({
                        "type": "reasoning_start",
                        "node": step_clubber.resolve_emit_node(raw_node),
                        "step": payload.get("step", ""),
                    })
                    continue

                if name == "reasoning_token":
                    raw_node = str(payload.get("node") or "")
                    yield _sse({
                        "type": "reasoning_token",
                        "node": step_clubber.resolve_emit_node(raw_node),
                        "step": payload.get("step", ""),
                        "content": payload.get("content", ""),
                    })
                    continue

                if name in {"clarification_request"} or "interrupt" in name:
                    yield _sse({
                        "type": "clarification_request",
                        "question": payload.get("question", "Could you clarify your question?"),
                        "source": payload.get("source", ""),
                        "session_id": db_session_id,
                        **{k: v for k, v in payload.items() if k not in {"question", "source"}},
                    })

        for frame in step_clubber.flush():
            yield frame

    except asyncio.CancelledError:
        _log.info("[streaming] cancelled session_id=%s", db_session_id)
        flow_error = "cancelled"
        try:
            await db.rollback()
        except Exception:
            pass
        if flow_log is not None:
            flow_log.finish(error=flow_error)
        return
    except MavenDBAccessRestrictedError:
        if flow_log is not None:
            flow_log.finish(error="maven_db_access_restricted")
        yield format_maven_db_restricted_sse_event()
        return
    except Exception as exc:
        restricted = resolve_maven_db_restriction(exc)
        if restricted is not None:
            if flow_log is not None:
                flow_log.finish(error="maven_db_access_restricted")
            yield format_maven_db_restricted_sse_event()
            return
        flow_error = str(exc)
        _log.error("[streaming] graph error: %s", exc, exc_info=True)
        if flow_log is not None:
            flow_log.finish(error=flow_error)
        yield _sse({"type": "error", "message": str(exc)})
        return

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
            payload = interrupt_payload if isinstance(interrupt_payload, dict) else {"raw": str(interrupt_payload)}
            user_prompt = ""
            if isinstance(graph_input, dict):
                user_prompt = str(graph_input.get("query") or "").strip()
            if not user_prompt:
                user_prompt = str((getattr(snapshot, "values", None) or {}).get("query") or "").strip()
            await persist_interrupt_turn(
                session_id_int=db_session_id,
                interrupt_payload=payload,
                db=db,
                interrupt_type=payload.get("type", "clarification"),
                prompt=user_prompt or None,
            )
            yield _sse({
                "type": "interrupt_request",
                "question": payload.get("question", "Could you clarify?"),
                "interrupt_type": payload.get("type", "clarification"),
                "source": payload.get("source", ""),
                "session_id": db_session_id,
                "original_query": user_prompt or None,
                "payload": {
                    **payload,
                    "session_id": db_session_id,
                    **({"original_query": user_prompt} if user_prompt else {}),
                },
            })
            if flow_log is not None:
                interrupt_state = getattr(snapshot, "values", {}) or {}
                flow_log.finish(
                    interrupt=payload,
                    final_state=interrupt_state if isinstance(interrupt_state, dict) else None,
                )
            return
    except Exception as exc:
        _log.warning("[streaming] interrupt check failed: %s", exc)

    final_state: dict = {}
    try:
        snapshot = graph.get_state(config)
        final_state = getattr(snapshot, "values", {}) or {}
    except Exception as exc:
        _log.warning("[streaming] state fetch failed: %s", exc)

    query_result = final_state.get("query_result") or []
    chart_spec = final_state.get("chart_spec") or {}
    generated_sql = final_state.get("generated_sql", "")
    try:
        query_result_safe = convert_decimals_for_json(query_result)
    except Exception:
        query_result_safe = query_result
    if not isinstance(query_result_safe, list):
        query_result_safe = []

    # Keep unfiltered rows for claim checks — zero aggregates are real answers.
    evidence_rows = [row for row in query_result_safe if isinstance(row, dict)]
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
        col_count=len(query_result_safe[0]) if query_result_safe and isinstance(query_result_safe[0], dict) else 0,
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
        verified_summary, summary_verification = verify_claims(chart_summary, evidence_rows)
        if verified_summary != chart_summary or not claim_verification:
            claim_verification = summary_verification
        chart_spec = {**chart_spec, "summary": verified_summary}
        chart_summary = verified_summary
    if ran_sql and final_response and (evidence_rows or generated_sql):
        verified_response, delivery_verification = verify_claims(final_response, evidence_rows)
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
        final_response = highlight_values(final_response, evidence_rows if ran_sql else None)

    result_cols = result_columns(query_result_safe)
    chart_spec = ensure_table_chart_spec_for_sql_results(
        chart_spec,
        ran_sql=ran_sql,
        rows=query_result_safe,
    )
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
    final_response = format_follow_ups_into_response(final_response or "", follow_up_chips)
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
        "x_axis": chart_spec.get("x_axis") if chart_spec else None,
        "y_axis": chart_spec.get("y_axis") if chart_spec else None,
        "chart_title": chart_spec.get("title") if chart_spec else None,
        "chart_summary": chart_summary or None,
        "rows_count": len(query_result_safe) if isinstance(query_result_safe, list) else 0,
        "claim_verification": claim_verification,
        "follow_ups": [],
        "explorer_outcome": final_state.get("explorer_outcome"),
    }
    if is_learning:
        step_payload.update({
            "is_learning": True,
            "learning_type": learning_type,
            "extracted_rule": extracted_rule,
        })

    message_id: int | None = None
    try:
        log_chat_history_debug(
            db_session_id,
            "About to persist simple NL-SQL turn",
            {
                "original_query": final_state.get("query", ""),
                "session_id": db_session_id,
                "explorer_outcome": final_state.get("explorer_outcome"),
            },
        )
        turn_artifact_dict = {
            "user_query": final_state.get("query", ""),
            "structured_intent": final_state.get("structured_intent", {}),
            "grounded_tables": final_state.get("grounded_tables", []),
            "generated_sql": generated_sql,
            "chart_spec": chart_spec,
            "final_response_summary": final_response,
            "claim_verification": claim_verification,
            "follow_up_type": final_state.get("follow_up_type", "new"),
            "explorer_outcome": final_state.get("explorer_outcome"),
            "sql_pack": final_state.get("sql_pack"),
        }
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
            turn_artifact=turn_artifact_dict,
        )
    except Exception as exc:
        _log.warning("[streaming] persist failed: %s", exc)

    pipeline_summary = {
        "tables_used": list(final_state.get("grounded_tables") or []),
        "syntax_valid": bool(final_state.get("validation_passed")),
    }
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
    if flow_log is not None:
        flow_log.finish(
            final_state=final_state,
            generated_sql=generated_sql or "",
            final_response=final_response or "",
            explorer_outcome=str(final_state.get("explorer_outcome") or ""),
            rows_count=len(query_result_safe) if isinstance(query_result_safe, list) else 0,
        )
