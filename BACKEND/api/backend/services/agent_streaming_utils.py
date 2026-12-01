"""
agent_streaming_utils.py
Shared helpers for AI agent streaming across main chat, dashboard, and report agents.

Provides:
  - wrap_event_generator_with_error_handling  — DUP-1: wraps an inner async generator,
    catching and yielding final error SSE events so the caller doesn't need try/except.
  - run_agent_with_retry              — DUP-3: attempt retry loop
  - check_tool_loop_guard             — DUP-4: per-tool and signature-level call guard
  - emit_llm_token_event              — DUP-5: thought token SSE string builder
  - extract_final_message_from_chain_end — DUP-6: on_chain_end final message extractor
"""

import asyncio
import json
import logging
import traceback
from typing import Any, AsyncGenerator, Callable, Dict, List, Literal, Optional

import httpx
import openai
from langgraph.errors import GraphRecursionError

from schemas import AgentStep
from core.maven_db_guard import (
    MavenDBAccessRestrictedError,
    format_maven_db_restricted_sse_event,
    resolve_maven_db_restriction,
)

# ---------------------------------------------------------------------------
# Sentinel type for loop guard verdicts (DUP-4)
# ---------------------------------------------------------------------------

LoopGuardVerdict = Literal["allow", "skip", "abort"]


# ---------------------------------------------------------------------------
# nlsql.agent_core-compatible SSE event helpers
# Used by ai_engine.py (legacy fallback) to emit the same event format as
# the nlsql.agent_core module so the frontend can use a single event handler.
# ---------------------------------------------------------------------------


def _nl_sse(data: dict) -> str:
    return f"data: {json.dumps(data)}\n\n"


def emit_thinking_event(
    node: str, message: str, title: str, phase: str, icon: str = "loader"
) -> str:
    return _nl_sse(
        {
            "type": "thinking",
            "node": node,
            "message": message,
            "title": title,
            "phase": phase,
            "icon": icon,
            "status": "running",
        }
    )


def emit_node_complete_event(
    node: str, summary: str, title: str, phase: str, icon: str = "check"
) -> str:
    return _nl_sse(
        {
            "type": "node_complete",
            "node": node,
            "summary": summary,
            "title": title,
            "phase": phase,
            "status": "done",
            "icon": icon,
        }
    )


def emit_grounding_start_event(search_query: str, attempt: int = 1) -> str:
    return _nl_sse(
        {"type": "grounding_start", "search_query": search_query, "attempt": attempt}
    )


def emit_grounding_complete_event(
    grounded_tables: list,
    kb_table_hits: int = 0,
    column_signal_hits: int = 0,
    attempt: int = 1,
) -> str:
    return _nl_sse(
        {
            "type": "grounding_complete",
            "grounded_tables": grounded_tables,
            "kb_table_hits": kb_table_hits,
            "column_signal_hits": column_signal_hits,
            "attempt": attempt,
            "title": "Tables identified",
            "phase": "investigation",
            "status": "done",
        }
    )


def emit_pipeline_complete_event(pipeline_summary: dict) -> str:
    return _nl_sse({"type": "complete", "pipeline_summary": pipeline_summary})


# ---------------------------------------------------------------------------
# DUP-1 — Outer event_generator error handler (async generator wrapper)
#
# Design note: The previous asynccontextmanager design was incompatible with
# async generators because you cannot `yield` from inside an `async with` block
# in a way that propagates to the outer generator.  This wrapper is an async
# *generator* itself, so callers just do:
#
#     async for event in wrap_event_generator_with_error_handling(inner(), ...):
#         yield event
#
# ---------------------------------------------------------------------------


async def wrap_event_generator_with_error_handling(
    inner_gen: AsyncGenerator[str, None],
    *,
    stream_name: str,
    step_counter_ref: List[int],  # mutable single-item list: [step_counter]
    db: Any,
    log_stream_cancellation_fn: Callable,
    log_agent_debug_fn: Callable,
    classify_streaming_error_fn: Callable,
    friendly_loop_limit_message_fn: Callable,
    final_assistant_answer_event_fn: Callable,
    current_user: Any,
    connection: Any,
    session_id: Any,
    question: str,
    is_proxy_connection: bool = False,
    tres_connection_failure_message_fn: Optional[Callable] = None,
    log_tres_stdout_fn: Optional[Callable] = None,
    context_label: str = "stream",  # e.g. "dashboard stream", "report stream"
    stream_context_ref: Optional[Dict[str, Any]] = None,
) -> AsyncGenerator[str, None]:
    """
    Async generator wrapper that forwards all events from ``inner_gen`` and
    catches exceptions uniformly — yielding a final SSE error event when needed.

    Usage::

        async def event_generator():
            # ... setup ...
            async for event in wrap_event_generator_with_error_handling(
                _my_inner_gen(), stream_name=..., ...
            ):
                yield event
    """
    try:
        async for event in inner_gen:
            yield event
    except asyncio.CancelledError:
        actual_connection = stream_context_ref.get("connection") if stream_context_ref else connection
        log_stream_cancellation_fn(
            stream_name=stream_name,
            current_user=current_user,
            connection=actual_connection,
            session_id=session_id,
            question=question,
        )
        try:
            await db.rollback()
        except Exception:
            pass
        return
    except (
        openai.APIConnectionError,
        openai.RateLimitError,
        openai.APITimeoutError,
        openai.BadRequestError,
        httpx.ConnectError,
        httpx.NetworkError,
        httpx.TimeoutException,
        ConnectionError,
    ) as stream_err:
        user_error = classify_streaming_error_fn(stream_err)
        log_agent_debug_fn(
            "AGENT STREAM ERROR (mid-stream)",
            {
                "error_type": type(stream_err).__name__,
                "error": str(stream_err),
            },
        )
        yield f"data: {final_assistant_answer_event_fn(step=step_counter_ref[0] + 1, content=user_error)}\n\n"
        try:
            await db.rollback()
        except Exception:
            pass
    except GraphRecursionError:
        error_message = friendly_loop_limit_message_fn()
        logging.error(f"GraphRecursionError in {context_label}:\n{traceback.format_exc()}")
        yield f"data: {final_assistant_answer_event_fn(step=step_counter_ref[0] + 1, content=error_message)}\n\n"
        try:
            await db.rollback()
        except Exception:
            pass
    except MavenDBAccessRestrictedError:
        yield format_maven_db_restricted_sse_event()
        try:
            await db.rollback()
        except Exception:
            pass
    except Exception as e:
        restricted = resolve_maven_db_restriction(e)
        if restricted is not None:
            yield format_maven_db_restricted_sse_event()
            try:
                await db.rollback()
            except Exception:
                pass
            return
        actual_is_proxy = stream_context_ref.get("is_proxy_connection") if stream_context_ref else is_proxy_connection
        actual_connection = stream_context_ref.get("connection") if stream_context_ref else connection
        
        if isinstance(e, GraphRecursionError):
            error_message = friendly_loop_limit_message_fn()
        elif actual_is_proxy and tres_connection_failure_message_fn:
            error_message = tres_connection_failure_message_fn(e)
            if log_tres_stdout_fn:
                log_tres_stdout_fn(
                    f"{context_label} returning generic proxy error",
                    {
                        "connection_id": getattr(actual_connection, "id", None),
                        "user_id": getattr(current_user, "id", None),
                        "error": str(e),
                    },
                )
        else:
            error_message = classify_streaming_error_fn(e)

        logging.error(f"ERROR in {context_label}: {error_message}\n{traceback.format_exc()}")
        yield f"data: {final_assistant_answer_event_fn(step=step_counter_ref[0] + 1, content=error_message)}\n\n"
        try:
            await db.rollback()
        except Exception:
            pass
    finally:
        try:
            await db.rollback()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# DUP-3 — Agent attempt retry loop
# ---------------------------------------------------------------------------


async def run_agent_with_retry(
    *,
    attempt_fn: Callable[..., AsyncGenerator],  # async generator factory
    messages: List[Dict[str, Any]],
    max_attempts: int = 2,
    workflow_name: str,
    step_counter_ref: List[int],  # mutable single-item list [step_counter]
    retry_message: str = "Retrying analysis...",
    is_done_fn: Callable[[], bool],
    is_retryable_exception_fn: Callable[[Exception], bool],
    internal_retry_instruction_fn: Callable[[str], str],
    db: Any,
    log_agent_debug_fn: Callable,
    last_modifying_tool_output_ref: Optional[List[Any]] = None,  # [value]
) -> AsyncGenerator[str, None]:
    """
    Shared retry loop for all three agents (main chat, dashboard, report).

    Yields SSE strings. The caller's `attempt_fn` is an async generator factory
    with signature `attempt_fn(attempt_messages, attempt_number=N)`.
    is_done_fn() is called after each attempt to check if we have a usable result.
    """
    for attempt_index in range(max_attempts):
        attempt_messages = list(messages)
        if attempt_index > 0:
            attempt_messages.append({
                "role": "system",
                "content": internal_retry_instruction_fn(workflow_name),
            })
            log_agent_debug_fn(
                f"{workflow_name} INTERNAL RETRY ATTEMPT",
                {
                    "attempt": attempt_index + 1,
                    "workflow": workflow_name,
                },
            )
            yield f"data: {AgentStep(step=step_counter_ref[0] + 1, message=retry_message).model_dump_json()}\n\n"

        try:
            async for event in attempt_fn(attempt_messages, attempt_number=attempt_index + 1):
                yield event
        except asyncio.CancelledError:
            try:
                await db.rollback()
            except Exception:
                pass
            return
        except Exception as attempt_error:
            try:
                await db.rollback()
            except Exception:
                pass
            has_partial_result = (
                last_modifying_tool_output_ref is not None
                and last_modifying_tool_output_ref[0] is not None
            )
            if (
                attempt_index < max_attempts - 1
                and not has_partial_result
                and is_retryable_exception_fn(attempt_error)
            ):
                log_agent_debug_fn(
                    f"{workflow_name} ATTEMPT FAILED - RETRYING",
                    {
                        "attempt": attempt_index + 1,
                        "error_type": type(attempt_error).__name__,
                        "error": str(attempt_error),
                    },
                )
                continue
            raise

        if is_done_fn():
            break
        if attempt_index < max_attempts - 1:
            try:
                await db.rollback()
            except Exception:
                pass
            log_agent_debug_fn(
                f"{workflow_name} ATTEMPT ENDED WITHOUT USABLE FINAL ANSWER - RETRYING",
                {"attempt": attempt_index + 1},
            )
            continue
        break


# ---------------------------------------------------------------------------
# DUP-4 — Tool loop guard
# ---------------------------------------------------------------------------


def check_tool_loop_guard(
    *,
    tool_name: str,
    tool_input: Any,
    tool_start_counts: Dict[str, int],
    tool_signature_counts: Optional[Dict[str, int]],
    total_tool_starts: int,
    max_tool_starts: int,
    max_calls_per_tool: int,
    agent_label: str = "AGENT",
    log_agent_debug_fn: Callable,
    attempt_number: int = 1,
) -> LoopGuardVerdict:
    """
    Returns one of:
      "allow"  — proceed normally
      "skip"   — repeated call, safe to continue without processing this event
      "abort"  — loop detected, should raise/break

    Also updates tool_start_counts and tool_signature_counts in place.
    """
    # Signature-level dedup (upgrade for dashboard/report from count-only)
    if tool_signature_counts is not None:
        try:
            normalized_input = json.dumps(tool_input, sort_keys=True, default=str)
        except Exception:
            normalized_input = str(tool_input)
        tool_signature = f"{tool_name}::{normalized_input}"
        tool_signature_counts[tool_signature] = tool_signature_counts.get(tool_signature, 0) + 1

        if tool_signature_counts[tool_signature] > 1:
            log_agent_debug_fn(
                f"{agent_label} LOOP GUARD TRIGGERED (DUPLICATE TOOL SIGNATURE)",
                {
                    "tool_name": tool_name,
                    "tool_input": normalized_input,
                    "signature_count": tool_signature_counts[tool_signature],
                    "total_tool_calls": total_tool_starts,
                    "attempt": attempt_number,
                },
            )
            return "abort"

    # Count-level limits
    if total_tool_starts > max_tool_starts or tool_start_counts[tool_name] > max_calls_per_tool:
        log_agent_debug_fn(
            f"{agent_label} LOOP GUARD TRIGGERED (TOOL LIMIT)",
            {
                "tool_name": tool_name,
                "tool_count": tool_start_counts[tool_name],
                "total_tool_calls": total_tool_starts,
                "attempt": attempt_number,
            },
        )
        return "abort"

    # Repeated but within limits — log and skip
    if tool_start_counts[tool_name] > 1:
        log_agent_debug_fn(
            f"{agent_label} REPEATED TOOL CALL",
            {
                "tool_name": tool_name,
                "call_count": tool_start_counts[tool_name],
                "total_tool_calls": total_tool_starts,
                "attempt": attempt_number,
            },
        )
        return "skip"

    return "allow"


# ---------------------------------------------------------------------------
# DUP-5 — LLM token event builder (on_chat_model_stream)
# ---------------------------------------------------------------------------


def emit_llm_token_event(
    chunk: Any,
    current_phase: str,
    step_counter: int,
) -> Optional[str]:
    """
    Given an on_chat_model_stream chunk, returns a thought_token SSE data string
    or None if the chunk should be skipped (tool call chunk or empty content).
    """
    if not chunk:
        return None
    content = chunk.content if isinstance(chunk.content, str) else ""
    is_tool_call_chunk = bool(
        getattr(chunk, "additional_kwargs", {}).get("tool_calls")
    )
    # Also check tool_call_chunks for on_llm_stream compat
    tool_call_chunks = getattr(chunk, "tool_call_chunks", None)
    if tool_call_chunks:
        is_tool_call_chunk = True
    if not content or is_tool_call_chunk:
        return None
    return _nl_sse({"type": "token", "content": content})


# ---------------------------------------------------------------------------
# DUP-6 — on_chain_end final message extractor
# ---------------------------------------------------------------------------


def extract_final_message_from_chain_end(
    event: Dict[str, Any],
    last_modifying_tool_output: Any,
    derive_fn: Callable[[Any], Optional[str]],
) -> Optional[str]:
    """
    Extracts the final assistant message from an on_chain_end event.
    Returns None if the event should be skipped (tool message, pending tool calls, empty content).
    If a JSON blob matches a successful tool output, runs derive_fn to produce a friendly message.
    """
    final_output = event.get("data", {}).get("output", {})
    if not isinstance(final_output, dict) or "messages" not in final_output:
        return None

    final_message_obj = final_output["messages"][-1]

    msg_type = getattr(final_message_obj, "type", "")
    if msg_type == "tool":
        return None

    pending_tool_calls = getattr(final_message_obj, "tool_calls", None)
    if pending_tool_calls:
        return None

    raw_content = final_message_obj.content
    candidate = ""

    if isinstance(raw_content, str):
        candidate = raw_content
    elif isinstance(raw_content, list) and len(raw_content) > 0:
        for block in raw_content:
            if isinstance(block, dict) and block.get("type") == "text":
                candidate = block.get("text", "")
                break

    if not candidate:
        return None

    stripped = candidate.strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        derived = derive_fn(stripped)
        if derived:
            return derived

    return candidate
