"""Unit tests for feedback connection summary helpers (no DB / LLM)."""
from unittest.mock import MagicMock

from services.feedback_summary_service import _rule_blob


def test_rule_blob_includes_id_question_and_rule():
    row = MagicMock()
    row.id = 42
    row.rule_text = "WHEN top products DO use products"
    row.original_query = "top 15 most sold products"
    blob = _rule_blob([row])
    assert "id=42" in blob
    assert "top 15 most sold products" in blob
    assert "WHEN top products DO use products" in blob


def test_rule_blob_skips_empty_rule_text():
    empty = MagicMock()
    empty.id = 1
    empty.rule_text = "  "
    empty.original_query = "q"
    good = MagicMock()
    good.id = 2
    good.rule_text = "WHEN x DO y"
    good.original_query = "q2"
    blob = _rule_blob([empty, good])
    assert "id=1" not in blob
    assert "id=2" in blob
