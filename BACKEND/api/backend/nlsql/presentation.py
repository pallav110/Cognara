"""Deterministic answer presentation helpers.

The UI draws tables/charts from `query_result`. These helpers decide the layout
and provide a caption fallback so the model never has to emit Markdown tables.
"""
from __future__ import annotations

import re
from typing import Any, Optional

_MD_TABLE_ROW = re.compile(r"^\s*\|.*\|\s*$")
_MD_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-{3,}")
_BOLD_SPAN = re.compile(r"\*\*.+?\*\*")
_PROSE_NUMBER = re.compile(
    r"(?<!\*)(?<![A-Za-z0-9])"
    r"(?:[$€£]\s*)?"
    r"(?:\d{1,3}(?:,\d{3})+|\d+)"
    r"(?:\.\d+)?"
    r"%?"
    r"(?![A-Za-z0-9*])"
)
# Private-Use placeholders for already-bold spans. Must NOT use digits — an
# index of 0 became "\x000\x00", which highlight then wrapped as **0** and left
# raw NUL bytes (shown as diamond/? glyphs in the UI).
_HOLD_BASE = 0xE000


def column_count(rows: list | None) -> int:
    if not rows or not isinstance(rows[0], dict):
        return 0
    return len(rows[0])


def result_columns(rows: list | None) -> list[str]:
    if not rows or not isinstance(rows[0], dict):
        return []
    return list(rows[0].keys())


def humanize_column(name: str) -> str:
    text = re.sub(r"[_\-]+", " ", str(name or "")).strip()
    return text.title() if text else str(name)


def column_labels_for(rows: list | None) -> dict[str, str]:
    return {col: humanize_column(col) for col in result_columns(rows)}


def resolve_response_type(
    *,
    row_count: int,
    col_count: int,
    llm_type: Optional[str] = None,
) -> str:
    """Pick answer | table | chart from row shape, with LLM type as a hint.

    - 0 rows, or a single scalar cell → answer
    - LLM said chart and there are 2+ rows → chart
    - everything else with data → table
    """
    hint = (llm_type or "").strip().lower()
    if row_count <= 0:
        return "answer"
    if row_count == 1 and col_count <= 1:
        return "answer"
    if hint == "chart" and row_count >= 2 and col_count >= 2:
        return "chart"
    return "table"


def fallback_caption(
    *,
    query: str,
    row_count: int,
    col_count: int,
    rows: list | None = None,
    response_type: str = "answer",
) -> str:
    """Deterministic caption when the explainer LLM is empty or fails."""
    if row_count <= 0:
        return (
            "I didn't find any rows for that. "
            "Try a wider date range or a different filter — happy to look again."
        )
    if row_count == 1 and col_count == 1 and rows:
        key, value = next(iter(rows[0].items()))
        return f"Here's the result: {humanize_column(key)} is **{value}**."
    if response_type == "chart":
        return (
            f"Here's a chart for that — **{row_count}** data points. "
            "The table underneath has the exact numbers if you want to scan them."
        )
    return (
        f"Here's what I found — **{row_count}** rows. "
        "The table below has the details."
    )


def highlight_values(text: str, rows: list | None = None) -> str:
    """Wrap numbers and result values in **bold** so the UI can highlight them."""
    if not text:
        return ""
    held: list[str] = []

    def _hold(match: re.Match[str]) -> str:
        held.append(match.group(0))
        return chr(_HOLD_BASE + len(held) - 1)

    work = _BOLD_SPAN.sub(_hold, text)
    seen: set[str] = set()
    values: list[str] = []
    for row in (rows or [])[:30]:
        if not isinstance(row, dict):
            continue
        for raw in row.values():
            if raw is None or isinstance(raw, bool):
                continue
            value = str(raw).strip()
            key = value.lower()
            if not value or key in seen or len(value) > 60:
                continue
            seen.add(key)
            values.append(value)
    values.sort(key=len, reverse=True)
    for value in values:
        work = re.sub(
            rf"(?<!\*)(?<![A-Za-z0-9]){re.escape(value)}(?![A-Za-z0-9*])",
            lambda match: f"**{match.group(0)}**",
            work,
            count=4,
        )
    work = _PROSE_NUMBER.sub(lambda match: f"**{match.group(0)}**", work)
    for index, original in enumerate(held):
        work = work.replace(chr(_HOLD_BASE + index), original)
    return work


def strip_markdown_tables(text: str) -> str:
    """Drop Markdown table rows so captions stay prose when the UI draws the grid."""
    if not text:
        return ""
    kept: list[str] = []
    skipping = False
    for line in text.splitlines():
        if _MD_TABLE_ROW.match(line) or _MD_TABLE_SEP.match(line):
            skipping = True
            continue
        if skipping and not line.strip():
            continue
        skipping = False
        kept.append(line)
    return "\n".join(kept).strip()


REAL_CHART_TYPES = frozenset({"bar", "line", "pie", "area", "scatter", "donut"})
_TIME_KEYWORDS = (
    "date", "month", "year", "timestamp", "period",
    "created_at", "updated_at", "week", "day",
)


def chart_axes_are_valid(chart_spec: dict[str, Any] | None, columns: list[str]) -> bool:
    if not chart_spec:
        return False
    x_axis = chart_spec.get("x_axis")
    y_axis = chart_spec.get("y_axis")
    return bool(x_axis) and bool(y_axis) and x_axis in columns and y_axis in columns


def _normalize_axis_token(value: Any) -> str:
    return re.sub(r"[\s_\-]+", "", str(value or "").strip().lower())


def _fuzzy_match_column(candidate: Any, columns: list[str]) -> str | None:
    if candidate is None or not columns:
        return None
    raw = str(candidate).strip()
    if not raw:
        return None
    if raw in columns:
        return raw
    needle = _normalize_axis_token(raw)
    if not needle:
        return None
    for col in columns:
        if _normalize_axis_token(col) == needle:
            return col
    partial = [
        col
        for col in columns
        if needle in _normalize_axis_token(col) or _normalize_axis_token(col) in needle
    ]
    if len(partial) == 1:
        return partial[0]
    return None


def _is_numeric_value(value: Any) -> bool:
    if isinstance(value, bool) or value is None:
        return False
    if isinstance(value, (int, float)):
        return True
    if isinstance(value, str) and value.strip():
        try:
            float(value.replace(",", "").replace("$", "").replace("%", ""))
            return True
        except (TypeError, ValueError):
            return False
    return False


def _is_numeric_column(col: str, rows: list) -> bool:
    for row in rows[:20]:
        if not isinstance(row, dict):
            continue
        value = row.get(col)
        if value is None:
            continue
        return _is_numeric_value(value)
    return False


def _infer_chart_axes(columns: list[str], rows: list) -> tuple[str | None, str | None]:
    if len(columns) < 2:
        return None, None
    numeric_cols = [col for col in columns if _is_numeric_column(col, rows)]
    non_numeric = [col for col in columns if col not in numeric_cols]
    time_col = next(
        (col for col in columns if any(kw in col.lower() for kw in _TIME_KEYWORDS)),
        None,
    )
    x_axis = time_col or (non_numeric[0] if non_numeric else columns[0])
    y_axis = next((col for col in numeric_cols if col != x_axis), None)
    if y_axis is None:
        y_axis = next((col for col in columns if col != x_axis), None)
    if x_axis and y_axis and x_axis != y_axis:
        return x_axis, y_axis
    return None, None


def resolve_chart_axes(
    columns: list[str],
    rows: list | None,
    spec: dict[str, Any] | None,
) -> dict[str, Any]:
    """Bind x_axis/y_axis to real result-column keys.

    Uses the spec when it already matches, fuzzy-matches near-miss labels
    (``Month`` → ``month``, ``Job Name`` → ``job_name``), then infers a
    category/time X and numeric Y. Returns ``None`` axes when the result
    cannot be plotted (fewer than two usable columns).
    """
    chart_spec = dict(spec or {})
    cols = [col for col in (columns or []) if isinstance(col, str)]
    source_rows = [row for row in (rows or []) if isinstance(row, dict)]

    x_axis = _fuzzy_match_column(chart_spec.get("x_axis"), cols)
    y_axis = _fuzzy_match_column(chart_spec.get("y_axis"), cols)
    if not x_axis or not y_axis or x_axis == y_axis:
        inferred_x, inferred_y = _infer_chart_axes(cols, source_rows)
        if not x_axis:
            x_axis = inferred_x
        if not y_axis or y_axis == x_axis:
            y_axis = inferred_y if inferred_y != x_axis else None
        if (not x_axis or not y_axis or x_axis == y_axis) and inferred_x and inferred_y:
            x_axis, y_axis = inferred_x, inferred_y

    if x_axis in cols and y_axis in cols and x_axis != y_axis:
        chart_spec["x_axis"] = x_axis
        chart_spec["y_axis"] = y_axis
    else:
        chart_spec["x_axis"] = None
        chart_spec["y_axis"] = None
    return chart_spec


def is_empty_metric(value: Any) -> bool:
    """True for None / null-ish strings / numeric zero — hide these from charts & tables."""
    if value is None:
        return True
    if isinstance(value, bool):
        return False
    if isinstance(value, str):
        text = value.strip().lower()
        if text in {"", "none", "null", "nan", "n/a", "na", "-"}:
            return True
        try:
            return float(text.replace(",", "").replace("$", "").replace("%", "")) == 0.0
        except (TypeError, ValueError):
            return False
    try:
        return float(value) == 0.0
    except (TypeError, ValueError):
        return False


def _measure_columns(row: dict[str, Any], preferred: str | None = None) -> list[str]:
    if preferred and preferred in row:
        return [preferred]
    keys: list[str] = []
    for key, value in row.items():
        if value is None:
            keys.append(key)
            continue
        if isinstance(value, bool):
            continue
        if isinstance(value, (int, float)):
            keys.append(key)
            continue
        if isinstance(value, str):
            text = value.strip().lower()
            if text in {"", "none", "null", "nan", "n/a", "na", "-"}:
                keys.append(key)
                continue
            try:
                float(text.replace(",", "").replace("$", "").replace("%", ""))
                keys.append(key)
            except (TypeError, ValueError):
                continue
    return keys


def filter_empty_metric_rows(
    rows: list | None,
    *,
    measure_column: str | None = None,
) -> list[dict[str, Any]]:
    """Drop rows whose measure values are None/0 so charts/tables stay useful.

    A single aggregate row of zero (e.g. ``COUNT(*) = 0``) is a real answer and
    must be kept — otherwise claim verification drops the zero sentence.
    """
    if not isinstance(rows, list):
        return []
    source = [row for row in rows if isinstance(row, dict)]
    kept: list[dict[str, Any]] = []
    for row in source:
        measures = _measure_columns(row, measure_column)
        if not measures:
            # Pure label rows — keep (no metric to judge).
            kept.append(row)
            continue
        if any(not is_empty_metric(row.get(col)) for col in measures):
            kept.append(row)
    # Sole scalar/aggregate zero is valid evidence (COUNT/SUM = 0).
    if not kept and len(source) == 1:
        return source
    # Multi-row rankings where every measure is 0 are still a valid answer (show the grid).
    if not kept and len(source) > 1:
        return source
    return kept


def ensure_table_chart_spec_for_sql_results(
    chart_spec: dict | None,
    *,
    ran_sql: bool,
    rows: list | None,
) -> dict:
    """When SQL returned rows but chart_spec is empty, default to a table for UI + persist."""
    spec = dict(chart_spec or {})
    if not ran_sql or not rows:
        return spec
    if not str(spec.get("type") or "").strip():
        spec["type"] = "table"
        spec.setdefault("x_axis", None)
        spec.setdefault("y_axis", None)
    return spec


def chart_payload_for_persist(
    chart_spec: dict | None,
    *,
    ran_sql: bool,
    rows: list | None,
    columns: list | None,
    column_labels: dict | None,
    sql_query: str | None,
) -> dict | None:
    """JSON stored on chat_messages.chart_data so history reload can render the grid."""
    spec = ensure_table_chart_spec_for_sql_results(chart_spec, ran_sql=ran_sql, rows=rows)
    if not ran_sql or not rows:
        return spec or None
    payload: dict[str, Any] = {
        **spec,
        "type": spec.get("type") or "table",
        "data": rows,
        "columns": list(columns or []),
        "column_labels": dict(column_labels or {}),
    }
    if sql_query:
        payload["sql_query"] = sql_query
    return payload
