import json
import logging
import re

from langchain_core.callbacks.manager import adispatch_custom_event
from nlsql.evidence_verifier import verify_claims
from nlsql.presentation import (
    REAL_CHART_TYPES,
    chart_axes_are_valid,
    resolve_chart_axes,
    resolve_response_type,
)
from nlsql.prompts_v2 import CHART_SELECTION_SYSTEM_PROMPT
from nlsql.state import NLSQLState
from services.llm_provider import get_llm_lite

_log = logging.getLogger("nlsql.post_graph.synthesiser")


async def synthesiser_node(state: NLSQLState) -> dict:
    rows = state.get("query_result") or []
    rows_count = state.get("rows_count") or 0
    query = state.get("query", "")
    intent = state.get("structured_intent") or {}

    await adispatch_custom_event("synthesiser_start", {"rows": rows_count})

    partial_sources = state.get("partial_sources") or []
    partial = bool(state.get("partial_result")) or bool(partial_sources)

    if rows_count == 0:
        if partial:
            note = _partial_result_note(partial_sources)
            return {
                "response_type": "answer",
                "chart_spec": {"summary": note, "partial_result": True},
                "final_response": note,
                "partial_result": True,
                "partial_sources": partial_sources,
            }
        return {"response_type": "answer", "chart_spec": None}

    if rows_count == 1 and rows and len(rows[0]) == 1:
        val = list(rows[0].values())[0]
        chart_spec = {"type": "scalar", "value": val}
        if partial:
            note = _partial_result_note(partial_sources)
            chart_spec["summary"] = note
            chart_spec["partial_result"] = True
        return {
            "response_type": "answer",
            "chart_spec": chart_spec,
            "partial_result": partial,
            "partial_sources": partial_sources,
        }

    columns = list(rows[0].keys()) if rows else []

    try:
        llm = get_llm_lite()
        prompt = (
            f"Query: {query}\nMetric: {intent.get('metric','')}\n"
            f"Columns: {columns}\nRows: {rows_count}\nSample: {rows[:3]}"
        )
        response = await llm.ainvoke([
            {"role": "system", "content": CHART_SELECTION_SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ])
        content = getattr(response, "content", "") or ""
        clean = re.sub(r"```[a-z]*", "", content).strip().strip("```")
        data = json.loads(clean)
        chart_spec = {
            "type": data.get("chart_type", None),
            "x_axis": data.get("x_axis", None),
            "y_axis": data.get("y_axis", None),
            "title": data.get("title", ""),
            "summary": data.get("summary", ""),
        }
        response_type = data.get("response_type", "table") or "table"
    except Exception as e:
        _log.warning("[synthesiser] chart selection failed: %s", e)
        chart_spec = {"type": "table", "title": query[:80]}
        response_type = "table"

    chart_spec = resolve_chart_axes(columns, rows, chart_spec)
    plot_type = str(chart_spec.get("type") or "").strip().lower()
    wanted_chart = (response_type or "").strip().lower() == "chart" or plot_type in REAL_CHART_TYPES
    if wanted_chart and chart_axes_are_valid(chart_spec, columns):
        response_type = "chart"
    elif (response_type or "").strip().lower() == "chart":
        response_type = "table"

    response_type = resolve_response_type(
        row_count=rows_count,
        col_count=len(columns),
        llm_type=response_type,
    )
    if response_type != "chart":
        chart_spec = {**chart_spec, "type": "table"}
        if not chart_axes_are_valid(chart_spec, columns):
            chart_spec["x_axis"] = None
            chart_spec["y_axis"] = None

    claim_verification = {}
    if chart_spec.get("summary"):
        chart_spec["summary"], claim_verification = verify_claims(
            chart_spec["summary"], rows
        )

    # A group query whose member failed returns only the surviving side. The
    # answer must say so, otherwise the reader takes a half-joined result for
    # the whole answer.
    if partial:
        note = _partial_result_note(partial_sources)
        summary = str(chart_spec.get("summary") or "").strip()
        chart_spec = {
            **chart_spec,
            "summary": f"{summary}\n\n{note}" if summary else note,
            "partial_result": True,
        }

    await adispatch_custom_event("synthesiser_complete", {"chart_type": chart_spec.get("type")})
    return {
        "response_type": response_type,
        "chart_spec": chart_spec,
        "claim_verification": claim_verification,
        "partial_result": partial,
        "partial_sources": partial_sources,
    }


def _partial_result_note(partial_sources: list) -> str:
    """A one-line note that some sources did not contribute."""
    count = len(partial_sources or [])
    if count <= 0:
        return "Some sources did not contribute to this answer."
    if count == 1:
        return (
            "This answer is incomplete: one source could not be read, so the "
            "result covers only the sources that responded."
        )
    return (
        f"This answer is incomplete: {count} sources could not be read, so the "
        "result covers only the sources that responded."
    )
