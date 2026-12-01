"""Mongo chat LangSmith run id stamping."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from simple_nlsql.mongo.tracing import get_langsmith_run_id


def test_get_langsmith_run_id_returns_none_when_no_run_tree():
    with patch("langsmith.run_helpers.get_current_run_tree", return_value=None):
        assert get_langsmith_run_id() is None


def test_get_langsmith_run_id_returns_string_id():
    tree = MagicMock()
    tree.id = "run-mongo-abc"
    with patch("langsmith.run_helpers.get_current_run_tree", return_value=tree):
        assert get_langsmith_run_id() == "run-mongo-abc"
