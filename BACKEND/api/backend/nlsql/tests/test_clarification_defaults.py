"""Tests for nlsql.clarification_defaults."""
import pytest

from nlsql.clarification_defaults import (
    DEFAULT_RANKING_LIMIT,
    is_simple_aggregate_count_query,
    is_time_window_clarification,
    is_top_n_count_clarification,
    query_has_explicit_top_n,
    query_has_time_scope,
    should_suppress_defaultable_clarification,
)


class TestClarificationDefaults:
    def test_default_ranking_limit(self):
        assert DEFAULT_RANKING_LIMIT == 10

    def test_highest_sales_has_no_time_scope(self):
        assert query_has_time_scope("Which customers have the highest sales?") is False

    def test_top_10_is_explicit_n(self):
        assert query_has_explicit_top_n("List the top 10 customers") is True

    def test_suppresses_time_and_top_n_for_highest_sales(self):
        question = (
            "What time period should I use, and how many top customers would you like to see?"
        )
        query = "Which customers have the highest sales?"
        assert is_time_window_clarification(question)
        assert is_top_n_count_clarification(question)
        assert should_suppress_defaultable_clarification(question, query) is True

    def test_suppresses_time_period_only(self):
        question = "For what time period? (this month / this year / all time)"
        query = "total revenue by customer"
        assert should_suppress_defaultable_clarification(question, query) is True

    def test_keeps_gross_vs_net_question(self):
        question = "Do you mean gross revenue or net revenue after returns?"
        query = "Which customers have the highest sales?"
        assert should_suppress_defaultable_clarification(question, query) is False

    def test_does_not_suppress_when_user_specified_time(self):
        question = "For what time period?"
        query = "sales this month vs last month"
        assert query_has_time_scope(query) is True
        assert should_suppress_defaultable_clarification(question, query) is False

    def test_simple_aggregate_count_queries(self):
        assert is_simple_aggregate_count_query("what is the total number of jobs") is True
        assert is_simple_aggregate_count_query("how many open proposals do we have") is True
        assert is_simple_aggregate_count_query("hello there") is False
