"""
Chart suggestion helpers (LLM + heuristics).
Extracted from main.py as part of refactoring.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import date, datetime
from typing import Any

logger = logging.getLogger(__name__)

_SQL_EXPR_RE = re.compile(
    r'\b(CASE|WHEN|CONCAT|CONCAT_WS|COALESCE|NULLIF|IF|IFNULL)\b',
    re.IGNORECASE,
)

_ACRONYMS = frozenset({
    "id", "sku", "url", "uri", "api", "ip", "kpi", "sql", "ui", "ux", "uuid",
    "ein", "ssn", "po", "vat", "gst", "hsn", "asin", "upc", "isbn", "css",
    "html", "json", "xml", "csv", "pdf", "ai", "ml", "qr",
})


def _is_sql_expression(col: str) -> bool:
    """Return True if col looks like a raw SQL expression rather than a clean column name."""
    return '\n' in col or '\t' in col or bool(_SQL_EXPR_RE.search(col))


def humanize_column(col: str) -> str:
    """Convert a snake_case (or SQL-expression) column key to a human display label.

    Examples:
        'product_id' -> 'Product ID'
        'vendor_sku' -> 'Vendor SKU'
        'total_units_sold' -> 'Total Units Sold'
    """
    if not col:
        return col
    base = _clean_column_label(col) if _is_sql_expression(col) else col
    parts = [p for p in base.replace("-", "_").split("_") if p]
    if not parts:
        return col
    return " ".join(p.upper() if p.lower() in _ACRONYMS else p.capitalize() for p in parts)


def _clean_column_label(col: str) -> str:
    """Return a short clean label for a column name or raw SQL expression.

    For SQL expressions (CASE WHEN, CONCAT, etc.) extracts the last backtick- or
    double-quote-delimited identifier. Falls back to the first non-keyword token,
    then to 'value'. Normal column names are returned unchanged.
    """
    if not _is_sql_expression(col):
        return col
    backtick_matches = re.findall(r'`(\w+)`', col)
    dquote_matches = re.findall(r'"(\w+)"', col)
    all_quoted = backtick_matches + dquote_matches
    if all_quoted:
        return all_quoted[-1]
    _SKIP = frozenset({
        'CASE', 'WHEN', 'THEN', 'ELSE', 'END', 'AND', 'OR', 'NOT', 'IN', 'IS', 'NULL',
        'AS', 'SELECT', 'FROM', 'WHERE', 'JOIN', 'ON', 'BY', 'GROUP', 'ORDER', 'HAVING', 'LIMIT',
    })
    for token in re.split(r'[\s\n\t()=<>!,\'`"]+', col):
        if token and token.isidentifier() and token.upper() not in _SKIP:
            return token.lower()
    return 'value'


def _value_looks_numeric(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return True
    if isinstance(value, str):
        text = value.strip().replace(",", "")
        if not text:
            return False
        try:
            float(text)
            return True
        except ValueError:
            return False
    return False


def _column_role_hint(column: str) -> str:
    lowered = (column or "").lower()
    if any(token in lowered for token in ("count", "total", "sum", "amount", "revenue", "qty", "quantity", "num")):
        return "measure"
    if any(token in lowered for token in ("name", "person", "user", "sender", "brand", "category", "month", "label", "title")):
        return "label"
    return "unknown"


def metric_display_axes_for_scalar_row(
    question: str,
    columns: list[str],
    sample_row: dict[str, Any] | None,
) -> tuple[str, str, str]:
    """
    Pick metric x_axis/y_axis for a single-row scalar widget.

    Dashboard metric cards (and PDF export) use **y_axis** as the primary displayed
    value, then fall back to the first numeric column in the row.
    """
    if len(columns) < 2:
        col = columns[0] if columns else "value"
        return col, col, _clean_column_label(col).replace("_", " ").title()

    row = sample_row or {}
    measures: list[str] = []
    labels: list[str] = []
    for col in columns:
        if _value_looks_numeric(row.get(col)):
            measures.append(col)
        else:
            labels.append(col)

    if len(measures) == 1 and len(labels) == 1:
        measure_col, label_col = measures[0], labels[0]
    else:
        measure_col, label_col = columns[1], columns[0]
        if _column_role_hint(columns[0]) == "measure" and _column_role_hint(columns[1]) != "measure":
            measure_col, label_col = columns[0], columns[1]

    q = (question or "").lower()
    show_label_as_hero = any(
        phrase in q
        for phrase in (
            "name of",
            "who ",
            "who is",
            "which person",
            "which month",
            "most chatted person",
            "chatted person",
            "by name",
        )
    ) or _column_role_hint(label_col) == "label" and any(
        token in q for token in ("person", "name", "who", "sender", "user")
    )

    if show_label_as_hero:
        title = _clean_column_label(label_col).replace("_", " ").title()
        return measure_col, label_col, title

    title = _clean_column_label(measure_col).replace("_", " ").title()
    return label_col, measure_col, title


def finish_metric_chart_payload(
    payload: dict[str, Any],
    *,
    sample_row: dict[str, Any] | None,
) -> dict[str, Any]:
    """Set top-level ``value`` for metric widgets (used by dashboard UI and PDF)."""
    if str(payload.get("type") or "") != "metric":
        return payload
    row = sample_row or {}
    if not isinstance(row, dict) or not row:
        data = payload.get("data")
        if isinstance(data, list) and data and isinstance(data[0], dict):
            row = data[0]
        else:
            return payload

    y_key = payload.get("y_axis") or payload.get("x_axis")
    if y_key and y_key in row:
        payload = dict(payload)
        payload["value"] = row.get(y_key)
    return payload


def beautify_scalar_chart_rows(
    data: list[dict[str, Any]],
    columns: list[str],
) -> list[dict[str, Any]]:
    """Humanize month/date dimension values for metric cards (e.g. ISO → 'December 2025')."""
    month_cols = [c for c in columns if "month" in c.lower() or c.lower() in {"period", "month_name"}]
    if not month_cols or not data:
        return data

    out: list[dict[str, Any]] = []
    for row in data:
        patched = dict(row)
        for col in month_cols:
            val = patched.get(col)
            if not isinstance(val, str) or "T" not in val:
                continue
            try:
                dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
                if isinstance(dt, datetime):
                    patched[col] = dt.strftime("%B %Y")
            except ValueError:
                try:
                    d = date.fromisoformat(val[:10])
                    patched[col] = d.strftime("%B %Y")
                except ValueError:
                    pass
        out.append(patched)
    return out


def normalize_sql_expression_columns(
    data: list[dict],
    columns: list[str],
) -> tuple[list[dict], list[str]]:
    """Rename SQL expression column keys to short clean labels in both data rows and columns list.

    This handles query results where the database returned a raw SQL expression
    (e.g. a CASE WHEN block without AS) as the column key. Renames keys in both
    the data dicts and the columns list so x_axis/y_axis stay consistent with data.

    Collision handling: if two expressions clean to the same label, the second gets
    a numeric suffix (_1, _2, ...). Returns original objects unchanged if no SQL
    expression columns are detected.
    """
    seen: dict[str, int] = {}
    col_map: dict[str, str] = {}
    for col in columns:
        if _is_sql_expression(col):
            base = _clean_column_label(col)
            if base not in seen:
                seen[base] = 0
                new_col = base
            else:
                seen[base] += 1
                new_col = f'{base}_{seen[base]}'
        else:
            seen.setdefault(col, 0)
            new_col = col
        col_map[col] = new_col
    if all(old == new for old, new in col_map.items()):
        return data, columns
    new_columns = [col_map[c] for c in columns]
    new_data = [{col_map.get(k, k): v for k, v in row.items()} for row in data]
    logger.debug(
        "normalize_sql_expression_columns: renamed %s",
        {o: n for o, n in col_map.items() if o != n},
    )
    return new_data, new_columns


def extract_clean_content(content: Any) -> str:
    """
    Robustly extracts string content from LLM response, handling both string and list formats.
    """
    if isinstance(content, str):
        return content.strip()
    
    if isinstance(content, list):
        # Concatenate all text blocks
        text_parts = []
        for block in content:
            if isinstance(block, dict):
                # Handle {"type": "text", "text": "..."} format
                if block.get("type") == "text" and "text" in block:
                    text_parts.append(block["text"])
                # Also handle direct {"text": "..."} format without type
                elif "text" in block:
                    text_parts.append(block["text"])
            elif isinstance(block, str):
                text_parts.append(block)
        
        return "".join(text_parts).strip()
    
    return str(content).strip()


async def generate_chart_title(llm: Any, question: str, sql_query: str, chart_type: str, columns: list[str]) -> str:
    """
    Generate a meaningful chart title using LLM based on question intent and data structure.
    Returns a descriptive title for the chart.
    """
    try:
        # Extract key metrics and dimensions from columns
        cols_str = ", ".join(columns[:8])  # Use first 8 columns
        
        # Build a more intelligent prompt that focuses on intent
        prompt = f"""You are a BI chart naming expert. Generate a PRECISE, SHORT chart title (2-5 words max).

**User's Intent:**
{question}

**Data Being Visualized:**
Chart Type: {chart_type}
Columns Available: {cols_str}

**CRITICAL RULES:**
1. Extract the MAIN BUSINESS QUESTION from the user's intent
2. Identify KEY METRICS (what's being measured): revenue, count, total, average, etc.
3. Identify KEY DIMENSIONS (what's being grouped by): organization, region, category, product, etc.
4. Create title as: METRIC + "by" + DIMENSION (or just METRIC if no dimension)
5. Use actual column names when relevant
6. NEVER use vague titles like "Data Overview" or "Summary Report"
7. NEVER include words like "Chart", "Report", "Analysis"
8. Use title case

**Examples for similar queries:**
- User: "show me top 20 organizations by revenue" → Title: "Top Organizations by Revenue"
- User: "total sales by month" → Title: "Monthly Sales Total"
- User: "count of active users" → Title: "Active Users Count"
- User: "average order value by category" → Title: "Average Order Value by Category"

Generate ONLY the title, no quotes, no explanation."""

        response = await llm.ainvoke([
            {"role": "user", "content": prompt}
        ])
        
        title = extract_clean_content(response.content).strip()
        
        # Clean up any quotes
        title = title.strip('"\'')
        
        # Validate and enforce constraints
        words = title.split()
        if len(words) > 6:
            # Truncate to 6 words if LLM generated too long
            title = " ".join(words[:6])
        
        # If still empty, use smart fallback
        if not title or len(title.strip()) == 0:
            title = _generate_smart_fallback_title(question, columns, chart_type)
        
        return title

    except Exception as e:
        logger.warning(f"Error generating chart title: {e}")
        return _generate_smart_fallback_title(question, columns, chart_type)


def _generate_smart_fallback_title(question: str, columns: list[str], chart_type: str) -> str:
    """Generate title when LLM fails - uses keyword extraction."""
    question_lower = question.lower()
    
    # Extract metric keywords
    metric_keywords = {
        "total": "Total", "count": "Count", "sum": "Sum", "average": "Average",
        "min": "Minimum", "max": "Maximum", "revenue": "Revenue", "sales": "Sales",
        "profit": "Profit", "cost": "Cost", "amount": "Amount", "number": "Number",
        "users": "Users", "customers": "Customers", "orders": "Orders"
    }
    
    # Extract dimension keywords
    dimension_keywords = {
        "by": "by", "per": "per", "across": "across", "organization": "Organization",
        "region": "Region", "category": "Category", "product": "Product",
        "month": "Month", "year": "Year", "quarter": "Quarter", "date": "Date",
        "department": "Department", "team": "Team", "user": "User"
    }
    
    # Find first matching metric
    metric = "Data"
    for keyword, label in metric_keywords.items():
        if keyword in question_lower:
            metric = label
            break
    
    # Find first matching dimension
    dimension = None
    for keyword, label in dimension_keywords.items():
        if keyword in question_lower and keyword != "by":
            dimension = label
            break
    
    # Use first column name if available
    if not dimension and columns:
        col_name = columns[0].replace("_", " ").title()
        dimension = col_name
    
    # Build fallback title
    if dimension and dimension != "by":
        return f"{metric} by {dimension}"
    else:
        return metric
        return title if title else "Data Visualization"


async def get_chart_suggestion(
    llm: Any,
    question: str,
    columns: list[str],
    row_count: int = 1,
    sample_row: dict[str, Any] | None = None,
) -> tuple[dict | None, str | None]:
    """
    Makes a final LLM call to get a chart suggestion, with improved heuristics for time-series data.
    Returns (chart_dict, error_message).
    """
    # --- HIGHEST PRIORITY: Explicit table/list intent from user ---
    # Check this BEFORE any other heuristics so the user's explicit request always wins.
    table_intent_keywords = [
        'tabular', 'table', 'tabulate', 'list',
        'breakdown', 'raw data', 'spreadsheet', 'grid', 'rows'
    ]
    if any(kw in question.lower() for kw in table_intent_keywords):
        x_col = columns[0]
        y_col = columns[-1] if len(columns) > 1 else columns[0]
        logger.debug("Heuristic detected explicit table intent in question, suggesting TABLE chart.")
        return {
            "plot_type": "table",
            "x_axis": x_col,
            "y_axis": y_col,
            "title": str(question[0:50]).title()
        }, None

    time_keywords_question = ['trend', 'over time', 'monthly', 'daily', 'yearly', 'growth', 'history', 'by date']
    time_keywords_columns = ['date', 'month', 'year', 'timestamp', 'period', 'created_at', 'updated_at']

    if len(columns) == 1:
        # If there is more than 1 row, it's a list/table, NOT a single number metric
        if row_count > 1:
            logger.debug(f"Heuristic detected single column with {row_count} rows, suggesting TABLE chart.")
            return {
                "plot_type": "table",
                "x_axis": columns[0],
                "y_axis": columns[0],
                "title": f"List of {_clean_column_label(columns[0]).replace('_', ' ').title()}"
            }, None

        logger.debug("Heuristic detected single column scalar, suggesting METRIC chart.")
        return {
            "plot_type": "metric",
            "x_axis": columns[0],  # For metric, both axes can be the same
            "y_axis": columns[0],
            "title": f"{_clean_column_label(columns[0]).replace('_', ' ').title()}"
        }, None

    # NEW: Handle single-row results with 2 columns (e.g., "Top Brand: Nashira, Revenue: 1000")
    # This is typically a single metric with a label, should display as METRIC not BAR
    if row_count == 1 and len(columns) == 2:
        logger.debug("Heuristic detected single row with 2 columns, suggesting METRIC chart.")
        x_axis, y_axis, title = metric_display_axes_for_scalar_row(
            question, columns, sample_row,
        )
        return {
            "plot_type": "metric",
            "x_axis": x_axis,
            "y_axis": y_axis,
            "title": title,
        }, None

    is_time_series_query = any(keyword in question.lower() for keyword in time_keywords_question)

    time_col = None
    for col in columns:
        if any(keyword in col.lower() for keyword in time_keywords_columns):
            time_col = col
            break

    if time_col and is_time_series_query:
        # Find a suitable numeric column for the y-axis (the first non-time column)
        numeric_col = next((col for col in columns if col != time_col), None)
        if numeric_col:
            logger.debug("Heuristic detected time-series, suggesting LINE chart.")
            return {
                "plot_type": "line",
                "x_axis": time_col,
                "y_axis": numeric_col,
                "title": f"Trend of {_clean_column_label(numeric_col).replace('_', ' ').title()} Over Time"
            }, None


    prompt = f"""
    You are an expert data visualization AI. Given the user's question and the resulting data columns, your task is to suggest the best possible chart.
    Your response MUST be a single, valid JSON object with four keys: "plot_type", "x_axis", "y_axis", and "title".

    USER'S QUESTION: "{question}"
    DATA COLUMNS: {columns}

    **CRITICAL INSTRUCTIONS:**
    1.  **`plot_type`**: Must be one of: "bar", "line", "pie", "table", "metric".
    2.  **`x_axis` & `y_axis`**: Must be chosen from the provided DATA COLUMNS.
    3.  **`title`**: A concise, 3-6 word descriptive title for the chart.
    4.  **AXIS SELECTION PRIORITY**:
        - **Y-AXIS (NUMERIC)**: Look for numeric columns like: count, total, sum, amount, revenue, sales, profit, users, orders, invoice_count, quantity, etc.
        - **X-AXIS (CATEGORY)**: Look for text/name columns like: organization_name, category, region, product_name, customer_name, department, etc.
        - If question contains "top N", the first column in data is likely the category, second is the metric.
    5.  **CHART SELECTION LOGIC**:
        - Use **"bar"** for comparing quantities across categories (e.g., "top 20 organizations by revenue", "sales by region", "count by category"). X-axis = category, Y-axis = numeric metric.
        - Use **"line"** for time-series (e.g., trends over time). X-axis = date/time, Y-axis = metric.
        - Use **"pie"** for parts of a whole (e.g., "distribution by category", "percentage breakdown").
        - Use **"metric"** ONLY for single aggregated values (e.g., "total sales is 5000").
        - Use **"table"** for lists with multiple columns to display as rows.
    6.  **OUTPUT FORMAT**: Your final output must be ONLY the JSON object. Do not include any other text, explanations, or markdown formatting like ```json.

    Example responses:
    - "top 20 organizations by invoice count" with columns ["organization_name", "invoice_count"] → {{"plot_type": "bar", "x_axis": "organization_name", "y_axis": "invoice_count", "title": "Top 20 Organizations by Invoice Count"}}
    - "sales by month" with columns ["month", "sales"] → {{"plot_type": "bar", "x_axis": "month", "y_axis": "sales", "title": "Monthly Sales"}}
    - "revenue trend" with columns ["order_date", "revenue"] → {{"plot_type": "line", "x_axis": "order_date", "y_axis": "revenue", "title": "Revenue Trend Over Time"}}
    """
    try:
        response = await llm.ainvoke(prompt)
        content = extract_clean_content(response.content)

        # Use regex to robustly find a JSON object within the response string
        json_match = re.search(r'\{.*\}', content, re.DOTALL)
        if not json_match:
            return None, "LLM response did not contain a valid JSON object."

        chart_json = json.loads(json_match.group(0))

        # Validate the response from the LLM
        required_keys = ["plot_type", "x_axis", "y_axis", "title"]
        if not all(k in chart_json for k in required_keys):
            return None, f"LLM returned incomplete chart data. Missing keys. Got: {chart_json}"

        valid_plot_types = ["bar", "line", "pie", "table", "metric"]
        if chart_json["plot_type"] not in valid_plot_types:
            return None, f"Invalid plot_type: {chart_json['plot_type']}. Must be one of: {valid_plot_types}"

        if chart_json["x_axis"] not in columns or chart_json["y_axis"] not in columns:
            return None, f"LLM suggested axes not found in available columns. Axes: {chart_json['x_axis']}, {chart_json['y_axis']}. Available: {columns}"

        if chart_json.get("plot_type") == "metric" and row_count == 1 and len(columns) == 2:
            x_axis, y_axis, title = metric_display_axes_for_scalar_row(
                question, columns, sample_row,
            )
            chart_json["x_axis"] = x_axis
            chart_json["y_axis"] = y_axis
            if not chart_json.get("title"):
                chart_json["title"] = title

        return chart_json, None

    except json.JSONDecodeError as e:
        return None, f"Failed to parse JSON response from LLM: {e}. Raw response: {content}"
    except Exception as e:
        return None, f"An unexpected error occurred while generating chart suggestion: {e}"


async def generate_filters_for_chart(
    columns: list[str],
    cleaned_data: list[dict],
    sql_query: str,
) -> list[dict]:
    """Return filter chip definitions for a chart result set.

    Ported from ai_engine.py — returns at most 4 filter groups.
    """
    from services.llm_provider import get_llm_lite

    if not cleaned_data or not columns:
        return []
    if len(cleaned_data) <= 1 and len(columns) <= 1:
        return []

    prompt = f"""You are a BI assistant. Given chart columns and sample data, identify columns suitable for UI filter chips.

Columns: {json.dumps(columns)}
Sample data (first 20 rows): {json.dumps(cleaned_data[:20], default=str)}

Return ONLY a JSON array (no markdown). Each element:
{{
  "field": "<exact column name>",
  "label": "<human label, e.g. Month, Category, Region>",
  "type": "category" | "month" | "date_range" | "numeric_range",
  "values": ["val1", "val2", ...]
}}

Rules:
- Skip ID columns, free-text, or columns with > 50 distinct values.
- For date/timestamp columns extract distinct month abbreviations (Jan, Feb, ...).
- Return at most 4 filter groups.
- If nothing is filterable return []."""
    try:
        resp = await get_llm_lite().ainvoke([
            {"role": "system", "content": "You output only valid JSON arrays. No markdown, no explanation."},
            {"role": "user", "content": prompt},
        ])
        raw = (resp.content or "").strip().replace("```json", "").replace("```", "").strip()
        filters = json.loads(raw)
        if isinstance(filters, list):
            filtered = []
            for f in filters[:4]:
                if isinstance(f, dict) and "values" in f:
                    if f.get("type") in ("date_range", "numeric_range") or len(f["values"]) > 1:
                        filtered.append(f)
                else:
                    filtered.append(f)
            return filtered
    except Exception as exc:
        logger.warning("generate_filters_for_chart failed: %s", exc)
    return []


async def generate_chart_summary_content(
    *,
    question: str,
    sql_query: str,
    chart_type: str,
    chart_title: str,
    columns: list[str],
    cleaned_data: list[dict],
    fallback_content: str = "",
) -> str:
    """Generate a short markdown summary for a chart result set.

    Ported from ai_engine._generate_chart_summary_content.
    """
    from routers.insights import extract_data_sample
    from services.llm_provider import get_llm_lite

    if not cleaned_data:
        return fallback_content

    data_summary = extract_data_sample(cleaned_data, limit=15)
    summary_prompt = (
        f"Chart: {chart_title} ({chart_type})\n"
        f"User question: {question}\n\n"
        f"{data_summary}\n\n"
        "Generate structured insights using the pre-calculated statistics above."
    )
    try:
        resp = await get_llm_lite().ainvoke([
            {
                "role": "system",
                "content": (
                    "You are a friendly data analyst who gives structured, insightful summaries in a warm, engaging tone.\n\n"
                    "STRICT OUTPUT RULES:\n"
                    "1. Format: Strict Markdown only.\n"
                    "2. Structure: Use EXACTLY these headers:\n"
                    "   ## Key Findings\n"
                    "   ## Trends & Patterns\n"
                    "   ## Notable Observations\n"
                    "3. Under each header: use bullet points (- item). Bold (**value**) all key numbers and top names.\n"
                    "4. Write each bullet in a conversational, ChatGPT-like tone — friendly, clear, engaging. NOT dry or robotic.\n"
                    "5. NO introductions, filler sentences, or conclusions outside the headers.\n"
                    "6. NO mention of SQL, tables, columns, databases, or queries.\n"
                    "7. Never say 'the data shows', 'based on the analysis', or similar phrases — just state the insight directly.\n"
                    "8. Target 150–250 words total. Use real numbers from the statistics provided."
                ),
            },
            {"role": "user", "content": summary_prompt},
        ])
        if resp and resp.content:
            return resp.content.strip()
    except Exception as exc:
        logger.warning("generate_chart_summary_content failed: %s", exc)
    return fallback_content


def get_fallback_chart_suggestion(columns: list[str]) -> dict:
    """
    Provides a fallback chart suggestion when the LLM fails, now with better logic.
    """
    if not columns:
        return {"plot_type": "table", "x_axis": "N/A", "y_axis": "N/A"}

    if len(columns) == 1:
        return {"plot_type": "metric", "x_axis": columns[0], "y_axis": columns[0]}

    time_keywords = ['date', 'month', 'year', 'timestamp', 'period', 'created_at']
    time_col = next((col for col in columns if any(kw in col.lower() for kw in time_keywords)), None)

    if time_col:
        value_col = next((col for col in columns if col != time_col), columns[0])
        logger.debug("Fallback detected time-series column, suggesting LINE chart.")
        return {"plot_type": "line", "x_axis": time_col, "y_axis": value_col}

    logger.debug("Fallback suggesting generic BAR chart.")
    return {"plot_type": "bar", "x_axis": columns[0], "y_axis": columns[-1]}
