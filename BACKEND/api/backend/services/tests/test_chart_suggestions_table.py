"""Chart payload shaping helpers in services/chart_suggestions.py.

This module previously tested `format_nested_table_cell`,
`prepare_table_chart_rows` and `finish_table_chart_payload` -- helpers for
nested Mongo/assist result tables. Those functions were removed when the
Mongo table-chart path was reworked, and nothing in production code
referenced them any more, so the test module could no longer even import.

It now covers the helpers that replaced that behaviour: the scalar-row
humanizer that turns ISO month values into display labels, the metric
payload finaliser, and column-label humanisation.
"""
from __future__ import annotations

import pytest

from services.chart_suggestions import (
    beautify_scalar_chart_rows,
    extract_clean_content,
    finish_metric_chart_payload,
    humanize_column,
)


class TestBeautifyScalarChartRows:
    def test_iso_month_becomes_a_display_label(self):
        rows = beautify_scalar_chart_rows(
            [{"month": "2020-07-31T18:30:00", "total": 3}],
            ["month", "total"],
        )
        assert rows[0]["month"] == "July 2020"
        assert rows[0]["total"] == 3

    def test_zulu_suffix_is_handled(self):
        rows = beautify_scalar_chart_rows(
            [{"month": "2020-07-31T18:30:00Z"}],
            ["month"],
        )
        assert rows[0]["month"] == "July 2020"

    def test_a_date_only_value_is_left_alone(self):
        # Only values containing "T" are treated as ISO datetimes; a bare
        # date has no time part to reformat and is passed through.
        rows = beautify_scalar_chart_rows(
            [{"period": "2020-07-31"}],
            ["period"],
        )
        assert rows[0]["period"] == "2020-07-31"

    def test_a_non_month_column_is_left_alone(self):
        rows = beautify_scalar_chart_rows(
            [{"created_at": "2020-07-31T18:30:00"}],
            ["created_at"],
        )
        assert rows[0]["created_at"] == "2020-07-31T18:30:00"

    def test_a_non_iso_value_is_left_alone(self):
        rows = beautify_scalar_chart_rows(
            [{"month": "not-a-date"}],
            ["month"],
        )
        assert rows[0]["month"] == "not-a-date"

    def test_empty_input_returns_empty(self):
        assert beautify_scalar_chart_rows([], ["month"]) == []


class TestFinishMetricChartPayload:
    def test_value_is_taken_from_the_sample_row(self):
        payload = finish_metric_chart_payload(
            {"type": "metric", "y_axis": "total"},
            sample_row={"total": 42},
        )
        assert payload["value"] == 42

    def test_value_falls_back_to_the_first_data_row(self):
        payload = finish_metric_chart_payload(
            {"type": "metric", "y_axis": "total", "data": [{"total": 7}]},
            sample_row=None,
        )
        assert payload["value"] == 7

    def test_a_non_metric_payload_is_untouched(self):
        payload = {"type": "bar", "y_axis": "total"}
        out = finish_metric_chart_payload(payload, sample_row={"total": 1})
        assert "value" not in out

    def test_a_metric_payload_with_no_data_gets_no_value(self):
        out = finish_metric_chart_payload(
            {"type": "metric", "y_axis": "total"}, sample_row=None
        )
        assert "value" not in out


class TestHumanizeColumn:
    @pytest.mark.parametrize(
        "column,expected",
        [
            ("product_id", "Product ID"),
            ("total_units_sold", "Total Units Sold"),
            ("region", "Region"),
        ],
    )
    def test_snake_case_is_humanised(self, column, expected):
        assert humanize_column(column) == expected

    def test_empty_column_is_returned_unchanged(self):
        assert humanize_column("") == ""


class TestExtractCleanContent:
    def test_plain_string(self):
        assert extract_clean_content("  hello  ") == "hello"

    def test_list_of_text_blocks(self):
        assert extract_clean_content([{"type": "text", "text": "a"}, {"text": "b"}]) == "ab"

    def test_none_becomes_the_string_none(self):
        # `extract_clean_content` is a lenient extractor for LLM responses:
        # anything that is not a string or list is stringified.
        assert extract_clean_content(None) == "None"
