"""Tests for olist golden stream run scoring parser."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "evaluations"))

# The olist golden-stream harness was removed from `evaluations/` while this
# test module stayed behind. A missing module raised ImportError at *collection*
# time, which aborted the whole pytest run -- every other test in the suite
# never executed. Skip cleanly instead, so the suite collects again and this
# test comes back to life if the harness is restored.
parse_stream_run = pytest.importorskip(
    "score_olist_stream_run", reason="olist golden-stream harness not present in evaluations/"
).parse_stream_run
_olist_golden = pytest.importorskip(
    "run_olist_golden_stream", reason="olist golden-stream harness not present in evaluations/"
)
grounding_resolution_payload = _olist_golden.grounding_resolution_payload
metric_resolution_payload = _olist_golden.metric_resolution_payload
pick_commitment_option = _olist_golden.pick_commitment_option
resume_payload = _olist_golden.resume_payload
sql_facts = _olist_golden.sql_facts


FIXTURE = """\
Olist golden stream run
questions: 2 (Q1–Q2)
================================================================================
Q1: nested subquery
status: complete
generated_sql:
SELECT *
FROM (
  SELECT order_id
  FROM orders
) nested
golden_sql:
SELECT *
FROM (
  SELECT order_id
  FROM orders
) nested
================================================================================
Q2: with clarifications
status: complete
clarifications:
  - type=commitment_choice question=Which revenue?
generated_sql:
WITH cte AS (
  SELECT 1 AS x
)
SELECT x FROM cte
golden_sql:
WITH cte AS (
  SELECT 1 AS x
)
SELECT x FROM cte
================================================================================
"""


def test_nested_sql_lines_are_preserved(tmp_path: Path):
    path = tmp_path / "run.txt"
    path.write_text(FIXTURE, encoding="utf-8")
    rows = parse_stream_run(str(path))
    assert len(rows) == 2
    assert "FROM (" in rows[0]["generated_sql"]
    assert "  SELECT order_id" in rows[0]["generated_sql"]
    assert "WITH cte AS (" in rows[1]["generated_sql"]
    assert "  SELECT 1 AS x" in rows[1]["generated_sql"]
    assert "type=commitment_choice" not in rows[1]["generated_sql"]


def test_resume_payload_selects_structured_commitment_option():
    options = [
        {
            "option_id": "metric:revenue::order_items.price",
            "slot_id": "metric:revenue",
            "table": "order_items",
            "column": "price",
        },
        {
            "option_id": "metric:revenue::order_payments.payment_value",
            "slot_id": "metric:revenue",
            "table": "order_payments",
            "column": "payment_value",
        },
    ]
    facts = {
        "tables": ["order_items", "orders"],
        "sums": ["order_items.price"],
        "avgs": [],
        "counts": [],
    }
    payload = resume_payload(
        {
            "interrupt_type": "commitment_choice",
            "payload": {"type": "commitment_choice", "options": options},
        },
        facts,
    )
    assert payload == {"option_id": "metric:revenue::order_items.price"}
    assert pick_commitment_option(options, facts) == payload


def test_grounding_resolution_payload_uses_golden_tables():
    facts = {
        "tables": ["products", "order_items", "orders", "order_reviews"],
        "sums": [],
        "avgs": [],
        "counts": [],
    }
    payload = grounding_resolution_payload("JOIN_PATH_NOT_FOUND", facts)
    assert payload["type"] == "grounding_resolution"
    assert "orders" in payload["required_tables"]
    resume = resume_payload(
        {
            "interrupt_type": "grounding_empty",
            "payload": {
                "type": "grounding_empty",
                "failure_code": "JOIN_PATH_NOT_FOUND",
            },
            "failure_code": "JOIN_PATH_NOT_FOUND",
        },
        facts,
    )
    assert resume == payload


def test_sql_facts_qualify_aliases():
    facts = sql_facts(
        "SELECT oi.seller_id, SUM(oi.price), AVG(r.review_score) "
        "FROM order_items oi JOIN order_reviews r ON oi.order_id=r.order_id"
    )
    assert "order_items.price" in facts["sums"]
    assert "order_reviews.review_score" in facts["avgs"]
    assert "order_items" in facts["tables"]


def test_pick_commitment_option_prefers_token_overlap_over_reviews():
    options = [
        {"option_id": "metric:wait::customer_reviews", "table": "customer_reviews", "column": ""},
        {"option_id": "metric:wait::order_items", "table": "order_items", "column": ""},
        {"option_id": "metric:wait::order_reviews", "table": "order_reviews", "column": ""},
    ]
    facts = {"tables": ["orders"], "sums": [], "avgs": []}
    assert pick_commitment_option(options, facts) == {"option_id": "metric:wait::order_items"}


def test_ambiguous_metric_resume_uses_structured_bindings():
    facts = sql_facts(
        "SELECT SUM(oi.price), AVG(r.review_score) "
        "FROM order_items oi JOIN order_reviews r ON oi.order_id=r.order_id"
    )
    payload = metric_resolution_payload(facts)
    assert payload["type"] == "metric_resolution"
    tables = {item["table"] for item in payload["bindings"]}
    assert "order_items" in tables
    assert "order_reviews" in tables
    resume = resume_payload(
        {
            "interrupt_type": "grounding_empty",
            "payload": {
                "type": "grounding_empty",
                "failure_code": "AMBIGUOUS_METRIC",
            },
            "failure_code": "AMBIGUOUS_METRIC",
        },
        facts,
    )
    assert resume == payload
