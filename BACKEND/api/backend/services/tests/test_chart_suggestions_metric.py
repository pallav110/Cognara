"""Metric axis heuristics for dashboard scalar widgets."""

from services.chart_suggestions import (
    beautify_scalar_chart_rows,
    finish_metric_chart_payload,
    metric_display_axes_for_scalar_row,
)


def test_person_top_sender_uses_name_as_hero_axis() -> None:
    row = {"messageCount": "37696", "person": "Aishwarya Seth"}
    x, y, _title = metric_display_axes_for_scalar_row(
        "Add a chart for most chatted person of all time",
        ["messageCount", "person"],
        row,
    )
    assert x == "messageCount"
    assert y == "person"


def test_month_with_most_conversations_uses_count_as_hero() -> None:
    row = {"conversationCount": "41839", "month": "2025-12-31T18:30:00"}
    x, y, _title = metric_display_axes_for_scalar_row(
        "month with the most conversations",
        ["conversationCount", "month"],
        row,
    )
    assert x == "month"
    assert y == "conversationCount"


def test_name_of_month_question_prefers_month_label() -> None:
    row = {"conversationCount": "40745", "month": "2025-12-31T18:30:00"}
    x, y, _title = metric_display_axes_for_scalar_row(
        "name of the month?",
        ["conversationCount", "month"],
        row,
    )
    assert x == "conversationCount"
    assert y == "month"


def test_finish_metric_chart_payload_sets_value_from_y_axis() -> None:
    payload = finish_metric_chart_payload(
        {
            "type": "metric",
            "x_axis": "messageCount",
            "y_axis": "person",
            "data": [{"person": "Vartika Joshi", "messageCount": "41001"}],
        },
        sample_row={"person": "Vartika Joshi", "messageCount": "41001"},
    )
    assert payload["value"] == "Vartika Joshi"


def test_beautify_month_iso_to_month_name() -> None:
    rows = beautify_scalar_chart_rows(
        [{"conversationCount": 1, "month": "2025-12-31T18:30:00"}],
        ["conversationCount", "month"],
    )
    assert rows[0]["month"] == "December 2025"
