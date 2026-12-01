"""
SSE streaming layer for the NL→SQL LangGraph agent.

Uses graph.astream_events(version="v2") instead of graph.astream() so that:
  1. Conversational "thinking" messages are emitted BEFORE and BETWEEN each node,
     giving users the same live-thought experience as Claude / ChatGPT.
  2. Final-answer tokens stream character-by-character as the synthesis LLM writes them.
  3. Clarification requests are surfaced as a first-class event so the frontend can
     show an interactive choice UI instead of silently failing.

Event types emitted on the SSE stream
──────────────────────────────────────
  thinking         – a short human-readable sentence describing the next action (pre-step)
                     {"type": "thinking", "node": str, "step": str, "message": str}

  reasoning_start  – opens a new reasoning block; frontend should create a new bubble
                     {"type": "reasoning_start", "node": str, "step": str}

  reasoning_token  – one word-chunk of a streamed reasoning message (post-step, dynamic)
                     append content chunks together to build the full reasoning text
                     {"type": "reasoning_token", "node": str, "step": str, "content": str}

  token            – one streaming chunk from the response-synthesizer LLM
                     {"type": "token", "content": str}

  node_complete    – a node finished; carries a lightweight summary
                     {"type": "node_complete", "node": str, ...summary fields...}

  clarification_request – planner determined the query is ambiguous; pipeline stops
                     {"type": "clarification_request", "question": str, "options": [str]}

  final_answer     – pipeline produced a result; AgentStep JSON matching ai_engine.py format
                     is_final=True, step_type="final_answer",
                     payload.response_type = "chart" | "answer"

  insights_start   – signals start of the structured insights block (only when results exist)
                     {"type": "insights_start"}

  insights_token   – one streaming chunk from the insights LLM (same pattern as token)
                     {"type": "insights_token", "content": str}

  insights_complete – full insights text delivered for non-streaming consumers; emitted
                     after all insights_token events, before complete
                     {"type": "insights_complete", "content": str}

  complete         – the pipeline finished successfully (always the last event, absent
                     when a clarification_request was emitted)
                     {"type": "complete"}
"""

import asyncio
import json
import logging
from typing import AsyncGenerator, Optional

from schemas import AgentStep
from services.llm_provider import get_llm, get_llm_lite
from services.chart_suggestions import (
    generate_chart_title,
    get_chart_suggestion,
    get_fallback_chart_suggestion,
    generate_filters_for_chart,
    generate_chart_summary_content,
    normalize_sql_expression_columns,
    humanize_column,
)
from utils.report_helpers import convert_decimals_for_json
from routers.insights import extract_data_sample
from nlsql.agent_core.prompts import INSIGHTS_SYSTEM_PROMPT
from services.session_memory import session_memory_service

_streaming_logger = logging.getLogger("nlsql.agent_core.streaming")


def _build_reasoning_summaries(state: Optional[dict], payload: dict | None = None) -> dict:
    state = state or {}
    payload = payload or {}
    structured_intent = state.get("structured_intent") or {}
    metric = structured_intent.get("metric") or structured_intent.get("intent_summary") or "the requested answer"
    tables = state.get("grounded_tables") or []
    chart_type = payload.get("plot_type")
    x_axis = payload.get("x_axis")
    y_axis = payload.get("y_axis")

    why_metric = f"I focused on {metric} because that matches the user's request." if metric else None
    why_tables = (
        f"I used {', '.join(tables[:4])} because those tables best matched the entities and filters in the request."
        if tables else None
    )
    why_chart = None
    if chart_type:
        axis_bits = ", ".join([bit for bit in (f"x={x_axis}" if x_axis else "", f"y={y_axis}" if y_axis else "") if bit])
        why_chart = f"I used a {chart_type} chart because it fit the shape of the result set{f' ({axis_bits})' if axis_bits else ''}."
    summary = None
    if metric or tables:
        summary = f"I answered the request by mapping it to {metric}"
        if tables:
            summary += f" and grounding it to {', '.join(tables[:3])}."
        else:
            summary += "."
    return {
        "why_this_metric": why_metric,
        "why_these_tables": why_tables,
        "why_this_chart": why_chart,
        "user_visible_reasoning_summary": summary,
    }


def _extract_metric_names(state: Optional[dict]) -> list[str]:
    state = state or {}
    names: list[str] = []
    for metric in state.get("kb_metrics", []) or []:
        if not isinstance(metric, dict):
            continue
        name = str(metric.get("metric_name") or "").strip()
        if name:
            names.append(name)
    return names

# ---------------------------------------------------------------------------
# Node registry — used to filter out internal LangChain/LangGraph housekeeping
# ---------------------------------------------------------------------------
NODE_NAMES = {
    # Learning intent gate
    "learning_classifier",
    "learning_responder",
    # Explicit agent stages
    "intent_analyzer",
    "planner",
    "table_grounder",
    "dynamic_executor",
    "reflector",
    "context_assembler",
    "sql_generator",
    "validator",
    "response_synthesizer",
    # COMPLEX collaborative planning path
    "clarification_agent",
    "plan_generator",
    "plan_approval_agent",
    # Session memory paths (Phase 3 + meta-question)
    "sql_modifier",
    "meta_responder",
    # Orchestrator-rewrite nodes
    "orchestrator_agent",
    "conversational_agent",
    # Legacy aliases — kept so older tests that still reference the old
    # node names keep passing without churn.
    "dynamic_planner",
    "self_evaluator",
}

# Pre-canned thinking messages shown when each node STARTS.
# Streaming nodes (intent_analyzer, planner, dynamic_executor, reflector,
# table_grounder, validator) use custom events instead of pre-canned text.
_NODE_THINKING: dict[str, str] = {
    "learning_classifier":   "Understanding your message...",
    "planner":               "Mapping out how I'll answer your question...",
    "orchestrator_agent":    "Investigating your question using the knowledge base...",
    "conversational_agent":  "Understanding your question...",
    "context_assembler":     "Pulling everything I found together...",
    "sql_generator":         "Writing the query to get your answer...",
    "response_synthesizer":  "Running your query and preparing the results...",
    # COMPLEX path
    "clarification_agent":   "Let me make sure I understand what you're looking for...",
    "plan_generator":        "Putting together a step-by-step plan for your question...",
    "plan_approval_agent":   "Your plan is ready for review...",
    # Legacy aliases
    "dynamic_planner":       "Thinking through your question and building a plan...",
    "self_evaluator":        "Double-checking the query before running it...",
}

_RETRY_THINKING = "Tweaking the query based on what I found..."

# ---------------------------------------------------------------------------
# Phase / icon metadata — consumed by the frontend accordion renderer.
# phase: which collapsible group this event belongs to.
# icon:  string key the frontend resolves to an icon component.
# ---------------------------------------------------------------------------

_NODE_PHASE: dict[str, str] = {
    "learning_classifier":  "analysis",
    "learning_responder":   "synthesis",
    "intent_analyzer":      "analysis",
    "planner":              "analysis",
    "orchestrator_agent":   "investigation",
    "conversational_agent": "analysis",
    "clarification_agent":  "analysis",
    "plan_generator":       "analysis",
    "plan_approval_agent":  "analysis",
    "table_grounder":       "investigation",
    "dynamic_executor":     "investigation",
    "reflector":            "context",
    "context_assembler":    "context",
    "sql_decomposer":       "context",
    "sql_generator":        "generation",
    "validator":            "validation",
    "response_synthesizer": "validation",
    # Legacy aliases
    "dynamic_planner":      "analysis",
    "self_evaluator":       "validation",
}

_NODE_ICON: dict[str, str] = {
    "intent_analyzer":      "brain",
    "planner":              "list-checks",
    "orchestrator_agent":   "search",
    "conversational_agent": "message-smile",
    "clarification_agent":  "message-question",
    "plan_generator":       "sitemap",
    "plan_approval_agent":  "clipboard-check",
    "table_grounder":       "database",
    "dynamic_executor":     "search",
    "reflector":            "refresh",
    "context_assembler":    "layers",
    "sql_decomposer":       "git-branch",
    "sql_generator":        "code",
    "validator":            "shield-check",
    "response_synthesizer": "chart-bar",
    "dynamic_planner":      "list-checks",
    "self_evaluator":       "shield-check",
}

_TOOL_ICON: dict[str, str] = {
    "kb_table_search":           "database",
    "kb_schema_fetch":           "table",
    "kb_column_fetch":           "table-cells",
    "kb_join_discovery":         "git-merge",
    "kb_metric_lookup":          "chart-bar",
    "kb_constraint_lookup":      "shield",
    "kb_derived_logic_lookup":   "calculator",
    "kb_business_rule_lookup":   "book",
    "kb_mandatory_filter_lookup":"lock",
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _sse(data: dict) -> str:
    return f"data: {json.dumps(data)}\n\n"


def _safe_str(v, max_len: int = 500) -> str:
    s = str(v)
    return s if len(s) <= max_len else s[:max_len] + "…"


# ---------------------------------------------------------------------------
# Insights generation helper (mirrors ai_engine._generate_chart_summary_content)
# ---------------------------------------------------------------------------

async def _stream_summary_insights(
    query: str,
    query_result: list,
) -> AsyncGenerator[str, None]:
    """Stream a structured insights block for the query result.

    Uses the same pattern as ai_engine._generate_chart_summary_content:
      1. extract_data_sample builds a dense pandas-backed statistics block
      2. get_llm_lite generates ## Key Findings / ## Trends & Patterns / ## Notable Observations
      3. Yields SSE events: insights_start → insights_token (N) → insights_complete

    Fails silently — if insights generation errors, nothing is yielded and the
    main response is unaffected.
    """
    if not query_result:
        return

    try:
        data_summary = extract_data_sample(query_result, limit=15)
        insights_prompt = (
            f"User question: {query}\n\n"
            f"{data_summary}\n\n"
            "Generate structured insights using the pre-calculated statistics above."
        )
        messages = [
            {"role": "system", "content": INSIGHTS_SYSTEM_PROMPT},
            {"role": "user", "content": insights_prompt},
        ]

        yield _sse({"type": "insights_start"})

        full_chunks: list[str] = []
        async for chunk in get_llm_lite().astream(messages):
            content = getattr(chunk, "content", "") or ""
            if content:
                full_chunks.append(content)
                yield _sse({"type": "insights_token", "content": content})

        yield _sse({"type": "insights_complete", "content": "".join(full_chunks)})

    except Exception as exc:
        _streaming_logger.warning(f"[insights] Generation failed: {exc}")


# ---------------------------------------------------------------------------
# Chart pipeline — mirrors ai_engine.py post-SQL execution flow
# ---------------------------------------------------------------------------

async def _build_final_answer_event(
    *,
    question: str,
    generated_sql: str,
    query_result: list,
    final_response: str,
    step: int,
    db=None,
    session_id: Optional[str] = None,
    db_session_id: Optional[int] = None,
    extra_payload: dict | None = None,
    clarifications: Optional[list[dict]] = None,
    state: Optional[dict] = None,
    user_id: Optional[int] = None,
    connection_id: Optional[int] = None,
) -> str:
    """Run the chart pipeline and return a serialised AgentStep SSE payload.

    `clarifications` is the paired list of business-level Q&A captured from a
    COMPLEX-path resume. It's threaded through to persist_assistant_turn so the
    next turn in the same session inherits the resolved context.
    """
    if not query_result:
        payload = {
            "response_type": "answer",
            "content": final_response,
            "sql_query": generated_sql or None,
            "session_id": db_session_id,
        }
        if db and db_session_id:
            try:
                from nlsql.agent_core.memory import persist_assistant_turn
                explanation_fields = _build_reasoning_summaries(state)
                
                # Prepare TurnArtifact data for MySQL persistence
                turn_artifact_data = None
                if state:
                    try:
                        turn_artifact_data = {
                            "user_query": question,
                            "structured_intent": state.get("structured_intent", {}),
                            "grounded_tables": state.get("grounded_tables", []),
                            "kb_used": {
                                "metrics": _extract_metric_names(state),
                                "joins": state.get("kb_joins", []),
                                "mandatory_filters": state.get("mandatory_filters", [])
                            },
                            "generated_sql": generated_sql,
                            "sql_dialect": state.get("sql_dialect"),
                            "sql_skeleton": session_memory_service.extract_sql_skeleton(generated_sql) if generated_sql else None,
                            "chart_spec": {
                                "plot_type": payload.get("plot_type"),
                                "x": payload.get("x_axis"),
                                "y": payload.get("y_axis"),
                                "title": payload.get("title")
                            } if payload.get("response_type") == "chart" else None,
                            "final_response_summary": final_response[:200] if final_response else "",
                            **explanation_fields,
                            "clarifications": clarifications or [],
                            "outcome": "failed" if state.get("error_message") else ("clarified" if clarifications else "success"),
                            "follow_up_type": state.get("follow_up_type", "new")
                        }
                    except Exception as exc:
                        _streaming_logger.warning("[final_answer] failed to build turn_artifact_data: %s", exc)
                
                await persist_assistant_turn(
                    db_session_id, final_response, generated_sql, None, db,
                    clarifications=clarifications,
                    turn_artifact=turn_artifact_data,
                )
            except Exception as exc:
                _streaming_logger.warning("[final_answer] persist (answer) failed: %s", exc)
    else:
        columns = list(query_result[0].keys())
        cleaned_data = convert_decimals_for_json(query_result)

        # Normalize any SQL expression column keys (CASE WHEN, CONCAT, etc.) to clean
        # short labels so x_axis/y_axis and data row keys are consistent.
        cleaned_data, columns = normalize_sql_expression_columns(cleaned_data, columns)

        # Kick off independent LLM calls concurrently: chart suggestion + filters.
        suggestion_task = asyncio.create_task(
            get_chart_suggestion(get_llm(), question, columns, row_count=len(cleaned_data))
        )
        filters_task = asyncio.create_task(
            generate_filters_for_chart(columns, cleaned_data, generated_sql)
        )

        chart_suggestion, err = await suggestion_task
        if err or not chart_suggestion:
            chart_suggestion = get_fallback_chart_suggestion(columns)

        chart_type = chart_suggestion.get("plot_type", "chart")
        x_axis = chart_suggestion.get("x_axis")
        y_axis = chart_suggestion.get("y_axis")
        chart_title = chart_suggestion.get("title") or await generate_chart_title(
            get_llm(), question, generated_sql, chart_type, columns
        )

        # Summary depends on title+type; filters are still running in background.
        content, available_filters = await asyncio.gather(
            generate_chart_summary_content(
                question=question,
                sql_query=generated_sql,
                chart_type=chart_type,
                chart_title=chart_title,
                columns=columns,
                cleaned_data=cleaned_data,
                fallback_content=final_response or f"I've generated a {chart_type} chart: {chart_title}.",
            ),
            filters_task,
        )

        if db and db_session_id:
            try:
                from nlsql.agent_core.memory import persist_assistant_turn
                explanation_fields = _build_reasoning_summaries(
                    state,
                    {"plot_type": chart_type, "x_axis": x_axis, "y_axis": y_axis},
                )
                
                # Prepare TurnArtifact data for MySQL persistence
                turn_artifact_data = None
                if state:
                    try:
                        turn_artifact_data = {
                            "user_query": question,
                            "structured_intent": state.get("structured_intent", {}),
                            "grounded_tables": state.get("grounded_tables", []),
                            "kb_used": {
                                "metrics": _extract_metric_names(state),
                                "joins": state.get("kb_joins", []),
                                "mandatory_filters": state.get("mandatory_filters", [])
                            },
                            "generated_sql": generated_sql,
                            "sql_dialect": state.get("sql_dialect"),
                            "sql_skeleton": session_memory_service.extract_sql_skeleton(generated_sql) if generated_sql else None,
                            "chart_spec": {
                                "plot_type": chart_type,
                                "x": x_axis,
                                "y": y_axis,
                                "title": chart_title
                            },
                            "final_response_summary": content[:200] if content else "",
                            **explanation_fields,
                            "clarifications": clarifications or [],
                            "outcome": "failed" if state.get("error_message") else ("clarified" if clarifications else "success"),
                            "follow_up_type": state.get("follow_up_type", "new")
                        }
                    except Exception as exc:
                        _streaming_logger.warning("[final_answer] failed to build turn_artifact_data for chart: %s", exc)
                
                await persist_assistant_turn(
                    db_session_id,
                    content,
                    generated_sql,
                    json.dumps(cleaned_data, default=str),
                    db,
                    clarifications=clarifications,
                    turn_artifact=turn_artifact_data,
                )
            except Exception as exc:
                _streaming_logger.warning("[final_answer] persist (chart) failed: %s", exc)

        from nlsql.presentation import resolve_response_type as _resolve_response_type

        llm_hint = "table" if chart_type in (None, "table", "scalar") else "chart"
        resolved_type = _resolve_response_type(
            row_count=len(cleaned_data),
            col_count=len(columns),
            llm_type=llm_hint,
        )
        payload = {
            "response_type": resolved_type,
            "session_id": db_session_id,
            "content": content,
            "plot_type": chart_type,
            "x_axis": x_axis,
            "y_axis": y_axis,
            "x_axis_label": humanize_column(x_axis) if x_axis else None,
            "y_axis_label": humanize_column(y_axis) if y_axis else None,
            "title": chart_title,
            "sql_query": generated_sql,
            "data": cleaned_data,
            "column_labels": {c: humanize_column(c) for c in columns},
            "available_filters": available_filters,
        }

    if extra_payload:
        payload.update(extra_payload)

    event_json = AgentStep(
        step=step,
        message="Complete",
        is_final=True,
        step_type="final_answer",
        phase="synthesis",
        status="done",
        payload=payload,
        response_type=payload.get("response_type"),
        content=payload.get("content"),
    ).model_dump_json()
    
    # Capture TurnArtifact for session memory (after response is ready)
    # Use str(db_session_id) for Redis key consistency with router's get_digest call
    _memory_session_id = str(db_session_id) if db_session_id else session_id
    # Fallback: pull user_id / connection_id from accumulated state when the
    # caller passed None (happens when input_state lost these keys).
    if user_id is None and state:
        user_id = state.get("user_id")
    if connection_id is None and state:
        connection_id = state.get("connection_id")
    _streaming_logger.info(
        "[final_answer] session memory capture: state=%s user_id=%s conn_id=%s mem_session=%s",
        bool(state), user_id, connection_id, _memory_session_id,
    )
    if state and user_id and connection_id and _memory_session_id:
        try:
            from nlsql.agent_core.schemas import TurnArtifact, KBUsed, ChartSpec, Clarification
            from datetime import datetime
            
            # Build TurnArtifact from state
            turn_index = 1  # Will be incremented by session_memory service
            if state.get("session_digest") and state["session_digest"].recent_turns:
                turn_index = state["session_digest"].recent_turns[0].turn_index + 1
            
            # Extract structured intent
            structured_intent = state.get("structured_intent", {})
            
            # Extract KB used data
            kb_metrics = state.get("kb_metrics", [])
            kb_joins = state.get("kb_joins", [])
            kb_mandatory_filters = state.get("mandatory_filters", [])
            
            kb_used = KBUsed(
                metrics=[m.get("metric_name", "") for m in kb_metrics if m.get("metric_name")],
                joins=kb_joins,
                mandatory_filters=kb_mandatory_filters
            )
            
            # Extract chart spec if available
            chart_spec = None
            if payload.get("response_type") == "chart":
                chart_spec = ChartSpec(
                    plot_type=payload.get("plot_type"),
                    x=payload.get("x_axis"),
                    y=payload.get("y_axis"),
                    title=payload.get("title")
                )
            
            # Extract clarifications
            clarifications_list = []
            if clarifications:
                clarifications_list = [Clarification(**c) for c in clarifications]
            
            # Determine outcome and follow-up type
            ic = state.get("intent_classification") or {}
            outcome = "success"
            if ic.get("is_meta_question", False):
                outcome = "meta"
            elif state.get("error_message"):
                outcome = "failed"
            elif clarifications:
                outcome = "clarified"
            
            follow_up_type = state.get("follow_up_type", "new")
            if follow_up_type not in ["new", "refine", "extend", "repeat"]:
                follow_up_type = "new"
            
            # Extract SQL skeleton
            sql_skeleton = None
            if generated_sql:
                sql_skeleton = session_memory_service.extract_sql_skeleton(generated_sql)
            
            # Build TurnArtifact
            artifact = TurnArtifact(
                turn_index=turn_index,
                timestamp=datetime.utcnow(),
                user_query=question,
                structured_intent=structured_intent,
                grounded_tables=state.get("grounded_tables", []),
                kb_used=kb_used,
                generated_sql=generated_sql,
                sql_dialect=state.get("sql_dialect"),
                sql_skeleton=sql_skeleton,
                chart_spec=chart_spec,
                final_response_summary=final_response[:200] if final_response else "",
                **_build_reasoning_summaries(state, payload),
                clarifications=clarifications_list,
                outcome=outcome,
                follow_up_type=follow_up_type
            )
            
            # Persist to Redis before returning so an immediate follow-up meta
            # question can see the turn without waiting for a background task.
            await session_memory_service.append_turn(
                artifact, user_id, connection_id, _memory_session_id
            )
            
            # Trigger compaction if needed (fire-and-forget)
            asyncio.create_task(session_memory_service.compact_if_needed(
                user_id, connection_id, _memory_session_id
            ))
            
        except Exception as exc:
            _streaming_logger.warning("[final_answer] session memory capture failed: %s", exc, exc_info=True)
    else:
        _streaming_logger.warning(
            "[final_answer] session memory capture SKIPPED: state=%s user_id=%s conn_id=%s mem_session=%s",
            bool(state), user_id, connection_id, _memory_session_id,
        )
    
    return f"data: {event_json}\n\n"


async def _build_direct_answer_event(
    *,
    question: str,
    final_response: str,
    step: int,
    db=None,
    session_id: Optional[str] = None,
    db_session_id: Optional[int] = None,
    state: Optional[dict] = None,
    user_id: Optional[int] = None,
    connection_id: Optional[int] = None,
) -> str:
    payload = {
        "response_type": "answer",
        "content": final_response,
        "session_id": db_session_id,
        "response_mode": (state or {}).get("response_mode", "meta"),
        "meta_route": (state or {}).get("meta_route", ""),
    }
    event_json = AgentStep(
        step=step,
        message="Complete",
        is_final=True,
        step_type="direct_answer",
        phase="synthesis",
        status="done",
        payload=payload,
        response_type="answer",
        content=final_response,
    ).model_dump_json()

    if db and db_session_id:
        try:
            from nlsql.agent_core.memory import persist_assistant_turn
            turn_artifact = {
                "user_query": question,
                "structured_intent": {},
                "grounded_tables": [],
                "kb_used": {"metrics": [], "joins": [], "mandatory_filters": []},
                "generated_sql": None,
                "sql_dialect": None,
                "sql_skeleton": None,
                "chart_spec": None,
                "final_response_summary": final_response[:200] if final_response else "",
                "outcome": "meta",
                "follow_up_type": "new",
                "why_this_metric": None,
                "why_these_tables": None,
                "why_this_chart": None,
                "user_visible_reasoning_summary": None,
                "response_mode": (state or {}).get("response_mode", "meta"),
                "meta_route": (state or {}).get("meta_route", ""),
                "response_style": (state or {}).get("response_style", "normal"),
                "user_tone": (state or {}).get("user_tone", "professional"),
            }
            await persist_assistant_turn(
                db_session_id,
                final_response,
                sql_query=None,
                chart_data=None,
                db=db,
                turn_artifact=turn_artifact,
            )
        except Exception as exc:
            _streaming_logger.warning("[direct_answer] persist failed: %s", exc)

    return f"data: {event_json}\n\n"


# ---------------------------------------------------------------------------
# Main streaming coroutine
# ---------------------------------------------------------------------------

async def _log_agent_event(
    db,
    *,
    run_id: int,
    event_type: str,
    message: str = "",
    payload: dict = None,
) -> None:
    """Append an AgentEvent row for a NL-SQL run. Fails silently."""
    if not db or not run_id:
        return
    try:
        import json as _json
        from models import AgentEvent
        event = AgentEvent(
            run_id=run_id,
            company_code="",  # populated via run FK lookup; left empty here for speed
            actor_type="system",
            event_type=event_type,
            message=message,
            payload_json=_json.dumps(payload or {}),
        )
        db.add(event)
        await db.commit()
    except Exception as exc:
        _streaming_logger.debug("[streaming] AgentEvent log failed: %s", exc)


async def _finalize_agent_run(
    db,
    *,
    run_id: int,
    status: str,
    output: dict = None,
    error: dict = None,
) -> None:
    """Update AgentRun status/output at stream end. Fails silently."""
    if not db or not run_id:
        return
    try:
        import json as _json
        from datetime import datetime, timezone
        from sqlalchemy import select
        from models import AgentRun
        result = await db.execute(select(AgentRun).where(AgentRun.id == run_id))
        run = result.scalar_one_or_none()
        if run:
            run.status = status
            run.current_stage = "complete" if status == "completed" else "failed"
            run.completed_at = datetime.now(timezone.utc)
            if output:
                run.output_json = _json.dumps(output)
            if error:
                run.error_json = _json.dumps(error)
            await db.commit()
    except Exception as exc:
        _streaming_logger.debug("[streaming] AgentRun finalize failed: %s", exc)


async def stream_agent_events(
    graph,
    input_state,
    config,
    *,
    db=None,
    session_id: Optional[str] = None,
    db_session_id: Optional[int] = None,
    nl_sql_run_id: Optional[int] = None,
) -> AsyncGenerator[str, None]:
    """Yield SSE-formatted events for the full agent lifecycle.

    Replaces the previous graph.astream() approach with graph.astream_events()
    so we get fine-grained visibility into what is happening inside each node.
    """
    sql_only = bool(input_state.get("sql_only", False) if isinstance(input_state, dict) else False)
    clarification_sent = False
    # Track sql_generator invocations so we can show the right thinking message
    sql_gen_call_count = 0
    # Step counter for AgentStep events (mirrors ai_engine.py pattern)
    step_counter = 0
    # Capture generated SQL from sql_generator for use in chart pipeline
    _last_sql: str = ""
    # Capture final answer data from response_synthesizer for deferred emit
    _final_answer_event: Optional[str] = None
    _final_query_result: list = []
    _graph_state = None
    # Captured Q&A from a COMPLEX-path resume — persisted onto the assistant
    # turn so the next turn in the same session inherits the resolved context.
    _captured_clarifications: list[dict] = []

    question = input_state.get("query", "") if isinstance(input_state, dict) else ""
    response_mode = input_state.get("response_mode", "data") if isinstance(input_state, dict) else "data"
    conversational_mode = response_mode != "data"

    # Extract identifiers from input_state for session memory capture.
    # These are needed by _build_final_answer_event BEFORE _graph_state is populated
    # (which only happens after the streaming loop ends via aget_state).
    _input_user_id = input_state.get("user_id") if isinstance(input_state, dict) else None
    _input_connection_id = input_state.get("connection_id") if isinstance(input_state, dict) else None
    _input_db_session_id = db_session_id
    _streaming_logger.info(
        "[stream_agent_events] INIT input_state_type=%s user_id=%s conn_id=%s db_session=%s keys=%s",
        type(input_state).__name__, _input_user_id, _input_connection_id, db_session_id,
        list(input_state.keys()) if isinstance(input_state, dict) else "N/A",
    )
    # Accumulated state: starts as a copy of input_state, updated with node outputs
    # so _build_final_answer_event can access structured_intent, grounded_tables, etc.
    _accumulated_state: dict = dict(input_state) if isinstance(input_state, dict) else {}

    # Lifecycle tracking — records per-node start time and captured input so
    # we can compute duration and persist it when on_chain_end fires.
    #
    # Key design: LangGraph v2 emits multiple on_chain_start/end pairs per
    # node execution (outer wrapper + inner sub-chains + state-update layer).
    # All share the same langgraph_node metadata but have DIFFERENT run_ids.
    # We track only the FIRST run_id seen for each node name — that is the
    # top-level node invocation.  The matching on_chain_end (same run_id)
    # fires last and carries the complete output dict.
    from datetime import datetime as _dt, timezone as _tz
    from services.request_lifecycle_logger import (
        get_lifecycle as _get_lifecycle,
        LifecycleEvent as _LifecycleEvent,
        NODE_CAPTURE as _NODE_CAPTURE,
    )
    # node_name → most-recently-tracked run_id for on_chain_end matching
    _lifecycle_node_run: dict = {}
    # run_id → start_time
    _node_start_times: dict = {}
    # run_id → captured input dict
    _node_start_inputs: dict = {}

    async for event in graph.astream_events(input_state, config, version="v2"):
        etype = event.get("event", "")
        meta  = event.get("metadata", {})
        node  = meta.get("langgraph_node", "")

        # ── 0. Intent analyzer custom events ─────────────────────────────────

        if etype == "on_custom_event" and event.get("name") == "intent_reasoning_start":
            if not sql_only and not conversational_mode:
                yield _sse({"type": "reasoning_start", "node": "intent_analyzer", "step": "intent"})
            continue

        if etype == "on_custom_event" and event.get("name") == "intent_reasoning_token":
            if not sql_only and not conversational_mode:
                data = event.get("data") or {}
                yield _sse({
                    "type": "intent_reasoning_token",
                    "content": data.get("content", ""),
                })
            continue

        # ── 1. Planner custom events (legacy planner_reasoning_* still accepted) ─

        if etype == "on_custom_event" and event.get("name") == "planner_reasoning_start":
            if not sql_only:
                yield _sse({"type": "reasoning_start", "node": "planner", "step": "planning"})
            continue

        if etype == "on_custom_event" and event.get("name") == "planner_reasoning_token":
            if not sql_only:
                data = event.get("data") or {}
                yield _sse({"type": "planner_reasoning_token", "content": data.get("content", "")})
            continue

        if etype == "on_custom_event" and event.get("name") == "plan_ready":
            data = event.get("data") or {}
            yield _sse({
                "type": "plan_ready",
                "steps": data.get("steps", []),
                "total_steps": data.get("total_steps", 0),
                "complexity": data.get("complexity", ""),
            })
            continue

        # ── 1c. Orchestrator agent events ──────────────────────────────────────

        if etype == "on_custom_event" and event.get("name") == "orchestrator_reasoning_start":
            if not sql_only:
                yield _sse({"type": "reasoning_start", "node": "orchestrator_agent", "step": "investigation"})
            continue

        if etype == "on_custom_event" and event.get("name") == "orchestrator_reasoning_token":
            if not sql_only:
                data = event.get("data") or {}
                yield _sse({"type": "reasoning_token", "node": "orchestrator_agent", "step": "investigation", "content": data.get("content", "")})
            continue

        if etype == "on_custom_event" and event.get("name") == "orchestrator_step_start":
            if not sql_only:
                data = event.get("data") or {}
                yield _sse({
                    "type": "step_start",
                    "step_id": data.get("step_id", ""),
                    "tool_name": data.get("tool_name", ""),
                    "description": data.get("description", ""),
                })
            continue

        if etype == "on_custom_event" and event.get("name") == "orchestrator_step_complete":
            if not sql_only:
                data = event.get("data") or {}
                yield _sse({
                    "type": "step_complete",
                    "step_id": data.get("step_id", ""),
                    "tool_name": data.get("tool_name", ""),
                    "result": data.get("result", ""),
                    "tables_found": data.get("tables_found", 0),
                    "columns_found": data.get("columns_found", 0),
                })
            continue

        # ── 1d. Conversational agent events ───────────────────────────────────

        if etype == "on_custom_event" and event.get("name") == "conversational_reasoning_start":
            if not sql_only:
                yield _sse({"type": "reasoning_start", "node": "conversational_agent", "step": "understanding"})
            continue

        if etype == "on_custom_event" and event.get("name") == "conversational_reasoning_token":
            if not sql_only:
                data = event.get("data") or {}
                yield _sse({"type": "reasoning_token", "node": "conversational_agent", "step": "understanding", "content": data.get("content", "")})
            continue

        if etype == "on_custom_event" and event.get("name") == "clarification_request":
            data = event.get("data") or {}
            yield _sse({
                "type":     "clarification_request",
                "question": data.get("question", "Could you clarify your request?"),
                "options":  data.get("options", []),
            })
            clarification_sent = True
            continue

        # ── 1b. COMPLEX path collaborative planning events ────────────────────

        if etype == "on_custom_event" and event.get("name") == "complexity_classified":
            if not conversational_mode:
                data = event.get("data") or {}
                yield _sse({
                    "type":      "complexity_classified",
                    "is_complex": data.get("is_complex", False),
                    "reasoning": data.get("reasoning", ""),
                })
            continue

        if etype == "on_custom_event" and event.get("name") == "clarification_agent_start":
            if not sql_only:
                yield _sse({
                    "type":    "thinking",
                    "node":    "clarification_agent",
                    "message": "Checking your schema to build the right questions...",
                    "title":   "Checking your schema to build the right questions...",
                    "phase":   "analysis",
                    "icon":    "message-question",
                    "status":  "running",
                })
            continue

        if etype == "on_custom_event" and event.get("name") == "clarification_questions_ready":
            data = event.get("data") or {}
            yield _sse({
                "type":      "clarification_questions",
                "questions": data.get("questions", []),
            })
            continue

        if etype == "on_custom_event" and event.get("name") == "plan_generation_start":
            data = event.get("data") or {}
            rev = data.get("revision_count", 0)
            yield _sse({
                "type":    "thinking",
                "node":    "plan_generator",
                "message": f"Building execution plan (draft {rev + 1})...",
            })
            continue

        if etype == "on_custom_event" and event.get("name") == "plan_generation_error":
            data = event.get("data") or {}
            yield _sse({
                "type":    "plan_generation_error",
                "message": data.get("message", "Plan generation failed."),
            })
            continue

        if etype == "on_custom_event" and event.get("name") == "plan_generation_complete":
            data = event.get("data") or {}
            step_count = data.get("step_count", 0)
            yield _sse({
                "type":    "thinking",
                "node":    "plan_generator",
                "message": f"Plan ready — {step_count} step{'s' if step_count != 1 else ''} mapped out.",
                "title":   f"Plan ready — {step_count} step{'s' if step_count != 1 else ''} mapped out.",
                "phase":   "analysis",
                "icon":    "clipboard-check",
                "status":  "done",
            })
            continue

        if etype == "on_custom_event" and event.get("name") == "plan_ready_for_approval":
            data = event.get("data") or {}
            yield _sse({
                "type":                 "plan_ready_for_approval",
                "plan_markdown":        data.get("plan_markdown", ""),
                "steps_summary":        data.get("steps_summary", []),
                "plan_changes_summary": data.get("plan_changes_summary", []),
                "revision_count":       data.get("revision_count", 0),
                "max_revisions":        data.get("max_revisions", 3),
            })
            continue

        if etype == "on_custom_event" and event.get("name") == "plan_max_revisions_reached":
            data = event.get("data") or {}
            yield _sse({
                "type":          "plan_max_revisions_reached",
                "message":       data.get("message", ""),
                "plan_markdown": data.get("plan_markdown", ""),
            })
            continue

        # ── 2. Dynamic executor step events ──────────────────────────────────

        if etype == "on_custom_event" and event.get("name") == "step_start":
            data = event.get("data") or {}
            step_counter += 1
            tool_name = data.get("tool_name", "")
            label = data.get("plan_step_label") or data.get("description", "")
            yield _sse({
                "type":            "step_start",
                "step_id":         data.get("step_id", 0),
                "tool_name":       tool_name,
                "description":     data.get("description", ""),
                "plan_step_label": label,
                # Display metadata for accordion rendering
                "title":           label,
                "phase":           "investigation",
                "icon":            _TOOL_ICON.get(tool_name, "search"),
                "status":          "running",
            })
            continue

        if etype == "on_custom_event" and event.get("name") == "step_reasoning_start":
            if not sql_only:
                data = event.get("data") or {}
                yield _sse({"type": "reasoning_start", "node": "dynamic_executor", "step": str(data.get("step_id", ""))})
            continue

        if etype == "on_custom_event" and event.get("name") == "step_reasoning_token":
            if not sql_only:
                data = event.get("data") or {}
                yield _sse({
                    "type":    "step_reasoning_token",
                    "step_id": data.get("step_id", 0),
                    "content": data.get("content", ""),
                })
            continue

        if etype == "on_custom_event" and event.get("name") == "step_complete":
            data = event.get("data") or {}
            result_summary = data.get("result_summary", "")
            # First sentence of result_summary is the most concise accordion label
            title = result_summary.split(".")[0].strip() if result_summary else ""
            yield _sse({
                "type":           "step_complete",
                "step_id":        data.get("step_id", 0),
                "tool_name":      data.get("tool_name", ""),
                "result_summary": result_summary,
                "title":          title,
                "status":         "done",
            })
            continue

        # ── 2a. Table grounder custom events ─────────────────────────────────

        if etype == "on_custom_event" and event.get("name") == "grounding_start":
            data = event.get("data") or {}
            yield _sse({
                "type":         "grounding_start",
                "search_query": data.get("search_query", ""),
                "attempt":      data.get("attempt", 1),
            })
            continue

        if etype == "on_custom_event" and event.get("name") == "grounding_complete":
            data = event.get("data") or {}
            tables = data.get("grounded_tables", [])
            table_str = ", ".join(tables[:4]) + ("..." if len(tables) > 4 else "")
            title = f"Using: {table_str}" if tables else "No matching tables found"
            yield _sse({
                "type":               "grounding_complete",
                "grounded_tables":    tables,
                "kb_table_hits":      data.get("kb_table_hits", 0),
                "column_signal_hits": data.get("column_signal_hits", 0),
                "attempt":            data.get("attempt", 1),
                "title":              title,
                "phase":              "investigation",
                "status":             "done",
            })
            continue

        # ── 2b. Validator custom events ──────────────────────────────────────

        if etype == "on_custom_event" and event.get("name") == "validation_start":
            data = event.get("data") or {}
            yield _sse({
                "type":    "validation_start",
                "attempt": data.get("attempt", 1),
            })
            continue

        if etype == "on_custom_event" and event.get("name") == "validation_decision":
            data = event.get("data") or {}
            verdict = data.get("verdict", "pass")
            issues = data.get("critical_issues", [])
            if verdict == "pass":
                v_title = "Query verified — all checks passed"
                v_status = "done"
            elif verdict == "retry":
                v_title = f"Adjusting: {issues[0]}" if issues else "Tweaking the query..."
                v_status = "warning"
            else:
                v_title = f"Could not generate: {issues[0]}" if issues else "Unable to complete"
                v_status = "error"
            yield _sse({
                "type":            "validation_decision",
                "verdict":         verdict,
                "reason":          data.get("reason", ""),
                "critical_issues": issues,
                "title":           v_title,
                "status":          v_status,
                "phase":           "validation",
            })
            continue

        # ── 3. Context assembler + sql_decomposer custom events ──────────────────

        if etype == "on_custom_event" and event.get("name") == "context_assembler_start":
            if not sql_only:
                data = event.get("data") or {}
                msg = data.get("message", "Pulling everything I found together...")
                yield _sse({
                    "type":    "thinking",
                    "node":    "context_assembler",
                    "message": msg,
                    "title":   msg,
                    "phase":   "context",
                    "icon":    "layers",
                    "status":  "running",
                })
            continue

        if etype == "on_custom_event" and event.get("name") == "sql_decomposer_start":
            if not sql_only:
                data = event.get("data") or {}
                msg = data.get("message", "Breaking down the query into smaller, manageable steps...")
                yield _sse({
                    "type":    "thinking",
                    "node":    "sql_decomposer",
                    "message": msg,
                    "title":   data.get("title", msg),
                    "phase":   data.get("phase", "context"),
                    "icon":    data.get("icon", "git-branch"),
                    "status":  data.get("status", "running"),
                })
            continue

        # ── 4. Reflector events ───────────────────────────────────────────────

        if etype == "on_custom_event" and event.get("name") == "reflection_start":
            data = event.get("data") or {}
            yield _sse({"type": "reflection_start", "iteration": data.get("iteration", 1)})
            continue

        if etype == "on_custom_event" and event.get("name") == "reflection_decision":
            data = event.get("data") or {}
            yield _sse({
                "type":        "reflection_decision",
                "action":      data.get("action", "proceed"),
                "gaps":        data.get("gaps", ""),
                "added_steps": data.get("added_steps", []),
            })
            continue

        # ── 5. Reasoning block events (from reasoning.py) ─────────────────────

        if etype == "on_custom_event" and event.get("name") == "reasoning_start":
            if not sql_only:
                data = event.get("data") or {}
                yield _sse({
                    "type": "reasoning_start",
                    "node": data.get("node", ""),
                    "step": data.get("step", ""),
                })
            continue

        if etype == "on_custom_event" and event.get("name") == "reasoning_token":
            if not sql_only:
                data = event.get("data") or {}
                yield _sse({
                    "type":    "reasoning_token",
                    "node":    data.get("node", ""),
                    "step":    data.get("step", ""),
                    "content": data.get("content", ""),
                })
            continue

        # From here we only care about events belonging to our own nodes
        if node not in NODE_NAMES:
            continue

        # ── 6. Node starts → emit thinking message ────────────────────────────
        if etype == "on_chain_start":
            if node in _NODE_THINKING:
                step_counter += 1
            if node == "sql_generator":
                sql_gen_call_count += 1
                if not sql_only:
                    msg = _RETRY_THINKING if sql_gen_call_count > 1 else _NODE_THINKING["sql_generator"]
                    yield _sse({
                        "type":    "thinking",
                        "node":    node,
                        "message": msg,
                        "title":   msg,
                        "phase":   _NODE_PHASE.get(node, "generation"),
                        "icon":    _NODE_ICON.get(node, "code"),
                        "status":  "running",
                    })
            elif node in _NODE_THINKING:
                if not sql_only and not conversational_mode:
                    msg = _NODE_THINKING[node]
                    yield _sse({
                        "type":    "thinking",
                        "node":    node,
                        "message": msg,
                        "title":   msg,
                        "phase":   _NODE_PHASE.get(node, "analysis"),
                        "icon":    _NODE_ICON.get(node, "sparkles"),
                        "status":  "running",
                    })
            # dynamic_executor, reflector: thinking comes from custom events

            # Lifecycle: record start for the FIRST run_id seen for this node.
            # All subsequent on_chain_start events for the same langgraph_node
            # (sub-chains, wrappers, state-update layers) have different run_ids
            # and are skipped.
            _lc_run_id = event.get("run_id", "")
            if _lc_run_id and node not in _lifecycle_node_run:
                _lifecycle_node_run[node] = _lc_run_id
                _node_start_times[_lc_run_id] = _dt.now(_tz.utc)
                _in_keys = _NODE_CAPTURE.get(node, {}).get("input", [])
                if _in_keys:
                    _raw_in = (event.get("data") or {}).get("input") or {}
                    if isinstance(_raw_in, dict):
                        _node_start_inputs[_lc_run_id] = {
                            k: _raw_in.get(k)
                            for k in _in_keys
                            if _raw_in.get(k) is not None
                        }

        # ── 7. Streaming tokens from response-synthesizer LLM ─────────────────
        elif etype == "on_chat_model_stream" and node == "response_synthesizer":
            chunk = (event.get("data") or {}).get("chunk")
            if chunk is not None:
                content = getattr(chunk, "content", "") or ""
                if content:
                    yield _sse({"type": "token", "content": content})

        # ── 8. Node finished ───────────────────────────────────────────────────
        elif etype == "on_chain_end":
            output = (event.get("data") or {}).get("output") or {}

            # Accumulate node outputs for session memory capture.
            # Nodes may return plain dicts or Command objects (which wrap updates).
            _acc_source = None
            if isinstance(output, dict) and node in NODE_NAMES:
                _acc_source = output
            elif node in NODE_NAMES and hasattr(output, "update") and isinstance(getattr(output, "update", None), dict):
                _acc_source = output.update
            if _acc_source:
                for key in ("structured_intent", "intent_classification",
                            "grounded_tables", "follow_up_type", "generated_sql",
                            "kb_metrics", "kb_joins", "mandatory_filters",
                            "sql_dialect", "error_message", "final_response",
                            "query_result", "sql_executed"):
                    if key in _acc_source and _acc_source[key] is not None:
                        _accumulated_state[key] = _acc_source[key]

            if node in ("intent_analyzer", "dynamic_planner"):
                intent = output.get("structured_intent", {}) if isinstance(output, dict) else {}
                raw_summary = intent.get("intent_summary", "") if isinstance(intent, dict) else ""
                display_title = f"Got it — {raw_summary}" if raw_summary else "Query understood"
                yield _sse({
                    "type":       "node_complete",
                    "node":       node,
                    "summary":    raw_summary or "Query understood",
                    "complexity": intent.get("complexity", "") if isinstance(intent, dict) else "",
                    "title":      display_title,
                    "phase":      "analysis",
                    "status":     "done",
                    "icon":       "brain",
                })

            elif node == "sql_generator":
                sql = output.get("generated_sql", "") if isinstance(output, dict) else ""
                if sql:
                    _last_sql = sql
                cte_count = sql.upper().count(" AS (") if sql else 0
                sql_title = f"Query written ({cte_count} parts)" if cte_count > 1 else "Query written"
                yield _sse({
                    "type":        "node_complete",
                    "node":        "sql_generator",
                    "sql_preview": _safe_str(sql, 200) if sql else "",
                    "title":       sql_title,
                    "phase":       "generation",
                    "status":      "done",
                    "icon":        "code",
                })

            elif node == "clarification_agent":
                if isinstance(output, dict):
                    from nlsql.agent_core.memory import pair_clarifications
                    paired = pair_clarifications(
                        output.get("clarification_questions"),
                        output.get("clarification_answers"),
                    )
                    if paired:
                        _captured_clarifications = paired

            elif node == "learning_responder":
                lr_response = output.get("final_response", "") if isinstance(output, dict) else ""
                lr_learning_type = (output.get("learning_type", "") if isinstance(output, dict) else "") or ""
                _final_answer_event = await _build_final_answer_event(
                    question=question,
                    generated_sql="",
                    query_result=[],
                    final_response=lr_response,
                    step=step_counter,
                    db=db,
                    session_id=session_id,
                    db_session_id=db_session_id,
                    state=_accumulated_state,
                    user_id=_input_user_id,
                    connection_id=_input_connection_id,
                    extra_payload={"is_learning": True, "learning_type": lr_learning_type},
                )
                yield _final_answer_event

            elif node == "conversational_agent":
                conversational_response = output.get("final_response", "") if isinstance(output, dict) else ""
                _streaming_logger.info("[streaming] Processing conversational_agent response: %s", conversational_response)
                _final_answer_event = await _build_direct_answer_event(
                    question=question,
                    final_response=conversational_response,
                    step=step_counter,
                    db=db,
                    session_id=session_id,
                    db_session_id=db_session_id,
                    state=_accumulated_state,
                    user_id=_input_user_id,
                    connection_id=_input_connection_id,
                )
                yield _final_answer_event

            elif node == "meta_responder":
                meta_response = output.get("final_response", "") if isinstance(output, dict) else ""
                _final_answer_event = await _build_direct_answer_event(
                    question=question,
                    final_response=meta_response,
                    step=step_counter,
                    db=db,
                    session_id=session_id,
                    db_session_id=db_session_id,
                    state=_accumulated_state,
                    user_id=_input_user_id,
                    connection_id=_input_connection_id,
                )
                yield _final_answer_event

            elif node == "response_synthesizer":
                query_result: list = []
                final_response: str = ""
                if isinstance(output, dict):
                    query_result   = output.get("query_result") or []
                    final_response = output.get("final_response", "")

                _streaming_logger.info("[streaming] Processing final_response: %s", final_response)
                _final_query_result = query_result

                _final_answer_event = await _build_final_answer_event(
                    question=question,
                    generated_sql=_last_sql,
                    query_result=query_result,
                    final_response=final_response,
                    step=step_counter,
                    db=db,
                    session_id=session_id,
                    db_session_id=db_session_id,
                    clarifications=_captured_clarifications or None,
                    state=_accumulated_state,
                    user_id=_input_user_id,
                    connection_id=_input_connection_id,
                )

                # Log SQL + result count into AgentRun events
                await _log_agent_event(
                    db,
                    run_id=nl_sql_run_id or 0,
                    event_type="response_synthesized",
                    message="SQL executed and response generated",
                    payload={
                        "sql": _last_sql[:1000] if _last_sql else "",
                        "row_count": len(query_result),
                        "response_preview": (final_response or "")[:300],
                    },
                )

                yield _final_answer_event

                async for insights_event in _stream_summary_insights(question, query_result):
                    yield insights_event

            else:
                yield _sse({"type": "node_complete", "node": node})

            # Lifecycle: emit one event per node execution.
            # LangGraph v2 emits multiple on_chain_start/end pairs per node (outer
            # wrapper + internal sub-chains). Sub-chains always complete in < 1ms;
            # real node executions always take >= 2ms. We use this duration threshold
            # to deduplicate. Retries (e.g. sql_generator after validation failure)
            # have substantial durations and are captured correctly.
            _lc_run_id = event.get("run_id", "")
            if _lc_run_id and _lifecycle_node_run.get(node) == _lc_run_id:
                _lc = _get_lifecycle()
                _node_end = _dt.now(_tz.utc)
                _node_start = _node_start_times.pop(_lc_run_id, None)
                _node_input = _node_start_inputs.pop(_lc_run_id, None)
                _node_dur_ms = (
                    (_node_end - _node_start).total_seconds() * 1000
                    if _node_start else 0
                )
                if _lc and _node_dur_ms >= 2:
                    _out_keys = _NODE_CAPTURE.get(node, {}).get("output", [])
                    if hasattr(output, "update") and isinstance(getattr(output, "update", None), dict):
                        _out_dict = output.update
                    elif isinstance(output, dict):
                        _out_dict = output
                    else:
                        _out_dict = {}
                    _out_data = {k: _out_dict[k] for k in _out_keys if k in _out_dict and _out_dict[k] is not None}
                    _lc.add_event(_LifecycleEvent(
                        event_type="agent_node",
                        stage_name=node,
                        start_time=_node_start or _node_end,
                        end_time=_node_end,
                        input_data=_node_input or None,
                        output_data=_out_data or None,
                        status="success",
                    ))
                # Always clear so the next invocation (retry) is tracked fresh
                _lifecycle_node_run.pop(node, None)

    # ── Post-loop: detect interrupt() pause ──────────────────────────────
    # When a node calls interrupt(), astream_events() terminates naturally
    # without emitting "complete". We inspect the checkpoint to surface the
    # interrupt payload to the client so it knows to pause and wait for user input.
    try:
        graph_state = await graph.aget_state(config)
        _graph_state = graph_state
        if graph_state and graph_state.next:
            interrupt_payload = None
            for task in (graph_state.tasks or []):
                for intr in (task.interrupts or []):
                    interrupt_payload = intr.value
                    break
                if interrupt_payload:
                    break
            if interrupt_payload:
                from nlsql.agent_core.memory import interrupt_question_text
                _streaming_logger.info(
                    "[streaming] interrupt_request: type=%s plan_markdown_len=%d",
                    interrupt_payload.get("type", "unknown"),
                    len(interrupt_payload.get("plan_markdown") or ""),
                )
                if db and db_session_id:
                    try:
                        from nlsql.agent_core.memory import persist_interrupt_turn
                        await persist_interrupt_turn(
                            session_id_int=db_session_id,
                            interrupt_payload=interrupt_payload if isinstance(interrupt_payload, dict) else {},
                            db=db,
                            interrupt_type=(interrupt_payload or {}).get("type", "unknown"),
                            prompt=(question or None),
                        )
                    except Exception as persist_exc:
                        _streaming_logger.warning(
                            "[streaming] interrupt persist failed: %s", persist_exc
                        )
                _interrupt_payload = interrupt_payload if isinstance(interrupt_payload, dict) else {}
                if question and isinstance(_interrupt_payload, dict):
                    _interrupt_payload = {**_interrupt_payload, "original_query": question}
                yield _sse({
                    "type":           "interrupt_request",
                    "question":       interrupt_question_text(
                        _interrupt_payload,
                        _interrupt_payload.get("question", "Could you clarify?"),
                    ),
                    "interrupt_type": interrupt_payload.get("type", "unknown"),
                    "payload":        _interrupt_payload,
                    "original_query": question or None,
                    "next_node":      list(graph_state.next),
                    "db_session_id":  db_session_id,
                })
                return  # no "complete" when interrupted
    except Exception as exc:
        _streaming_logger.warning("[streaming] interrupt detection failed: %s", exc)

    # ── Pipeline done ─────────────────────────────────────────────────────
    if not clarification_sent:
        pipeline_summary: dict = {}
        try:
            if _graph_state and hasattr(_graph_state, "values") and isinstance(_graph_state.values, dict):
                sv = _graph_state.values
                pipeline_summary = {
                    "tables_used": sv.get("grounded_tables") or [],
                    "grounded_tables": sv.get("grounded_tables") or [],
                    "grounding_attempts": sv.get("grounding_attempts") or 0,
                    "kb_tables": sv.get("kb_tables") or [],
                    "kb_columns": sv.get("kb_columns") or [],
                    "kb_joins": sv.get("kb_joins") or [],
                    "kb_metrics": sv.get("kb_metrics") or [],
                    "kb_constraints": sv.get("kb_constraints") or [],
                    "kb_derived_logic": sv.get("kb_derived_logic") or [],
                    "column_map": sv.get("column_map") or {},
                    "reflection_count": sv.get("reflection_count") or 0,
                    "replan_count": sv.get("replan_count") or 0,
                }
        except Exception:
            pass

        # Finalize AgentRun as completed
        await _finalize_agent_run(
            db,
            run_id=nl_sql_run_id or 0,
            status="completed",
            output={
                "grounded_tables": pipeline_summary.get("grounded_tables", []),
                "sql": _last_sql[:2000] if _last_sql else "",
                "row_count": len(_final_query_result),
                "reflection_count": pipeline_summary.get("reflection_count", 0),
            },
        )

        yield _sse({"type": "complete", "pipeline_summary": pipeline_summary})
