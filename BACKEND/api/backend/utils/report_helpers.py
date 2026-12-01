"""
Shared report helper utilities.
"""
from __future__ import annotations

import json
import math
from datetime import datetime, date
from typing import Any, Dict, List, Optional

from models import Report, ReportWidget
from schemas import ReportResponse, ReportWidgetResponse


def convert_decimals_for_json(obj: Any) -> Any:
    """Make a value JSON-serialisable, keeping numbers as numbers.

    Decimal and float are rounded to 2 decimal places. Integers, booleans
    and ``None`` are passed through unchanged -- stringifying them turned
    every count and id in a query result into text, which then sorted and
    aggregated as text on the client.
    """
    from decimal import Decimal

    try:
        if isinstance(obj, bool) or obj is None:
            return obj
        if isinstance(obj, int):
            return obj
        if isinstance(obj, (Decimal, float)):
            return round(float(obj), 2)
        if isinstance(obj, dict):
            return {key: convert_decimals_for_json(value) for key, value in obj.items()}
        if isinstance(obj, list):
            return [convert_decimals_for_json(item) for item in obj]
        if isinstance(obj, tuple):
            return [convert_decimals_for_json(item) for item in obj]
        if isinstance(obj, (datetime, date)):
            return obj.isoformat()
        if isinstance(obj, str):
            return obj
        if hasattr(obj, "__dict__"):
            return convert_decimals_for_json(obj.__dict__)
        if hasattr(obj, "isoformat"):
            return obj.isoformat()
        if hasattr(obj, "__str__"):
            return str(obj)
        return obj
    except Exception as e:
        print(f"Warning: Failed to convert object {type(obj)}: {e}")
        try:
            return str(obj)
        except Exception:
            return f"<unserializable_object_{type(obj).__name__}>"


def format_dates_in_data(data: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Iterates through a list of dictionaries and formats datetime/date objects
    into a more readable string: 'Mon, 08 Oct 2025, 08:30 PM'.
    """
    if not data:
        return []

    formatted_data = []
    for row in data:
        new_row = {}
        for key, value in row.items():
            if isinstance(value, (datetime, date)):
                # Example: Wed, 08 Oct 2025, 07:57 PM
                new_row[key] = value.strftime("%a, %d %b %Y, %I:%M %p")
            else:
                new_row[key] = value
        formatted_data.append(new_row)

    return formatted_data


def convert_report_to_response(
    report: Report,
    page: Optional[int] = None,
    limit: Optional[int] = None
) -> ReportResponse:
    """Convert a Report ORM object to a Pydantic response model with eager widget data."""
    widget_responses: List[ReportWidgetResponse] = []
    for widget in report.widgets:
        chart_data = None
        if widget.chart and widget.chart.chart_data:
            try:
                chart_data = json.loads(widget.chart.chart_data)
                if (
                    page is not None
                    and limit is not None
                    and "data" in chart_data
                    and isinstance(chart_data["data"], list)
                ):
                    full_data = chart_data["data"]
                    total_items = len(full_data)

                    start = (page - 1) * limit
                    end = start + limit

                    chart_data["data"] = full_data[start:end]
                    chart_data["pagination"] = {
                        "page": page,
                        "limit": limit,
                        "total_items": total_items,
                        "total_pages": math.ceil(total_items / limit) if limit > 0 else 1
                    }
            except (json.JSONDecodeError, TypeError):
                chart_data = {"error": "Could not decode chart data."}

        widget_responses.append(ReportWidgetResponse(
            id=widget.id,
            report_id=widget.report_id,
            chart_id=widget.chart_id,
            widget_type=widget.widget_type,
            title=widget.title,
            position=widget.position,
            widget_config=json.loads(widget.widget_config) if widget.widget_config else None,
            chart_data=chart_data
        ))

    return ReportResponse(
        id=report.id,
        user_id=report.user_id,
        name=report.name,
        description=report.description,
        is_default=bool(report.is_default),
        created_at=report.created_at,
        updated_at=report.updated_at,
        widgets=widget_responses
    )
