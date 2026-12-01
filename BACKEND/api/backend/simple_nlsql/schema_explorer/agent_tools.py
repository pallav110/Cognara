"""LangChain tool wrappers for schema explorer (Phase 3)."""

from __future__ import annotations

import json

from langchain.tools import ToolRuntime, tool

from simple_nlsql.schema_explorer.contracts import (
    DecisionRecord,
    ReadResponse,
    SearchResponse,
)
from simple_nlsql.schema_explorer.grounded_evidence import validate_emit_grounded_evidence
from simple_nlsql.schema_explorer.state import ExplorerContext
from simple_nlsql.schema_explorer.tools import read_schema as _read_schema
from simple_nlsql.schema_explorer.tools import search_schema as _search_schema


def _get_context(runtime: ToolRuntime) -> ExplorerContext:
    ctx = runtime.context
    if not isinstance(ctx, ExplorerContext):
        raise TypeError("Explorer tools require ExplorerContext in runtime.context")
    return ctx


@tool
def search_schema(pattern: str, runtime: ToolRuntime) -> str:
    """Search the pinned catalog snapshot for tables, columns, comments, and types.

    Args:
        pattern: Regex or literal substring to search for.
    """
    explorer_ctx = _get_context(runtime)
    response = _search_schema(
        pattern,
        explorer_ctx.tool_context,
        question=explorer_ctx.question,
        structured_intent=explorer_ctx.structured_intent,
    )
    return response.to_tool_content()


@tool
def read_schema(table: str, runtime: ToolRuntime) -> str:
    """Read typed schema details for one authorized table.

    Returns columns, primary key, declared relationships, and safe value hints.

    Args:
        table: Exact table name from search results or the table index.
    """
    explorer_ctx = _get_context(runtime)
    response = _read_schema(table, explorer_ctx.tool_context)
    return response.to_tool_content()


@tool
def ask_clarification(question: str, runtime: ToolRuntime) -> str:
    """Ask the user a single clarifying question when the query is fundamentally ambiguous.

    Args:
        question: The precise clarifying question to present to the user.
    """
    explorer_ctx = _get_context(runtime)
    explorer_ctx.merge_state.clarification_question = question.strip()
    return json.dumps({"ok": True, "clarification": question.strip()})


@tool
def record_decision(
    highest_gap: str,
    thinking_summary: str,
    runtime: ToolRuntime,
    rejected_paths: list[str] | None = None,
    open_questions: list[str] | None = None,
    hypotheses: list[str] | None = None,
) -> str:
    """Record deliberation: highest gap, rejected paths, and hypotheses before tool calls.

    Args:
        highest_gap: Single highest-priority information gap for this turn.
        thinking_summary: Short summary of reasoning for this turn.
        rejected_paths: Competing hubs or tables explicitly rejected.
        open_questions: Unresolved questions still blocking SQL.
        hypotheses: Short join or table-role claims (untrusted until evidenced).
    """
    record = DecisionRecord(
        highest_gap=highest_gap,
        thinking_summary=thinking_summary,
        rejected_paths=list(rejected_paths or []),
        open_questions=list(open_questions or []),
        hypotheses=list(hypotheses or []),
    )
    return json.dumps({"ok": True, "decision": record.model_dump()})


@tool
def emit_grounded_evidence(
    fact_table: str,
    metric_column: str,
    aggregation_function: str,
    join_path: list[str],
    evidence_reasoning: str,
    runtime: ToolRuntime,
    dimension_columns: list[str] | None = None,
    filters_observed: list[str] | None = None,
) -> str:
    """Emit verified schema evidence when trace & gap reasoning is complete.

    Call only after read_schema on all tables in fact_table, metric_column, and join_path.
    filters_observed should cite filter rules seen in column comments or enum values.

    Args:
        fact_table: Read table holding the metric at the intended row grain.
        metric_column: Column to aggregate (empty for COUNT(*)).
        aggregation_function: SUM, COUNT, AVG, MIN, MAX, or NONE.
        join_path: Join conditions, e.g. ["hdr.doc_n = lin.doc_n"].
        evidence_reasoning: Trace & gap summary from read CREATE blocks.
        dimension_columns: Optional dimension columns from read DDL.
        filters_observed: Optional filters noted from comments/enums on read columns.
    """
    explorer_ctx = _get_context(runtime)
    evidence, error = validate_emit_grounded_evidence(
        explorer_ctx.merge_state,
        fact_table=fact_table,
        metric_column=metric_column,
        aggregation_function=aggregation_function,
        join_path=list(join_path or []),
        dimension_columns=list(dimension_columns or []),
        filters_observed=list(filters_observed or []),
        evidence_reasoning=evidence_reasoning,
    )
    if error:
        return json.dumps({"ok": False, "error_code": "invalid_grounded_evidence", "message": error})
    explorer_ctx.merge_state.grounded_evidence = evidence
    return json.dumps({"ok": True, "grounded_evidence": evidence.model_dump()})


def parse_tool_response(tool_name: str, content: str) -> SearchResponse | ReadResponse | dict:
    """Deserialize a ToolMessage payload back to a typed response."""
    payload = json.loads(content)
    if tool_name == "search_schema":
        return SearchResponse.model_validate(payload)
    if tool_name == "read_schema":
        return ReadResponse.model_validate(payload)
    if tool_name == "record_decision":
        return payload
    if tool_name == "emit_grounded_evidence":
        return payload
    if tool_name == "ask_clarification":
        return payload
    raise ValueError(f"Unknown explorer tool: {tool_name}")
