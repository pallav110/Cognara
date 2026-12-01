"""Regression tests for the evaluation gate's import chain.

`run_evaluation_gate.sh` and `run_join_patterns_evaluation_gate.sh` invoke
`score_nlsql_evaluation.py` and `join_patterns_e2e_eval.py`. Both of those
imported `joins_eval` and `score_nlsql_evaluation` -- modules that had been
deleted, so the scripts failed at import time and the evaluation gate was
unrunnable. Nobody noticed, because the gate is only invoked by hand.

This test asserts the chain imports and that the scoring primitives behave.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

EVAL_DIR = Path(__file__).resolve().parent
BACKEND = EVAL_DIR.parent

sys.path.insert(0, str(EVAL_DIR))


@pytest.fixture(scope="module")
def joins_eval():
    import joins_eval as module

    return module


@pytest.fixture(scope="module")
def score_nlsql():
    import score_nlsql_evaluation as module

    return module


def test_the_gate_modules_import():
    import joins_eval  # noqa: F401
    import score_join_evaluation  # noqa: F401
    import score_nlsql_evaluation  # noqa: F401


def test_the_join_eval_entry_point_imports():
    import join_patterns_e2e_eval  # noqa: F401


def test_a_join_is_extracted(joins_eval):
    sql = "SELECT c.name FROM customers c JOIN orders o ON c.id = o.customer_id"
    edges = joins_eval.extract_joins_from_sql(sql)
    assert len(edges) == 1
    edge = next(iter(edges))
    assert ("customers", "id") in edge
    assert ("orders", "customer_id") in edge


def test_a_join_is_direction_agnostic(joins_eval):
    a = joins_eval.extract_joins_from_sql(
        "SELECT 1 FROM customers c JOIN orders o ON c.id = o.customer_id"
    )
    b = joins_eval.extract_joins_from_sql(
        "SELECT 1 FROM customers c JOIN orders o ON o.customer_id = c.id"
    )
    assert a == b


def test_a_single_table_predicate_is_not_a_join(joins_eval):
    sql = "SELECT 1 FROM orders WHERE status = 'new'"
    assert joins_eval.extract_joins_from_sql(sql) == set()


def test_an_empty_query_has_no_joins(joins_eval):
    assert joins_eval.extract_joins_from_sql("") == set()


def test_compute_metrics_scores_a_perfect_match(joins_eval):
    sql = "SELECT 1 FROM customers c JOIN orders o ON c.id = o.customer_id"
    row = {
        "correct_sql": sql,
        "grounded_joins": joins_eval.extract_joins_from_sql(sql),
    }
    metrics = joins_eval.compute_metrics(row)
    assert metrics["precision"] == 1.0
    assert metrics["recall"] == 1.0
    assert metrics["f1"] == 1.0
    assert not metrics["false_positives"]
    assert not metrics["false_negatives"]


def test_compute_metrics_penalises_a_wrong_join(joins_eval):
    row = {
        "correct_sql": "SELECT 1 FROM customers c JOIN orders o ON c.id = o.customer_id",
        "grounded_joins": joins_eval.extract_joins_from_sql(
            "SELECT 1 FROM customers c JOIN invoices i ON c.id = i.customer_id"
        ),
    }
    metrics = joins_eval.compute_metrics(row)
    assert metrics["precision"] == 0.0
    assert metrics["recall"] == 0.0
    assert metrics["false_positives"]
    assert metrics["false_negatives"]


def test_score_records_reports_the_expected_metric_keys(score_nlsql):
    records = [
        {
            "query": "q",
            "correct_sql": "SELECT 1 FROM orders",
            "generated_sql": "SELECT 1 FROM orders",
            "grounded_tables": ["orders"],
            "status": "completed",
        },
        {
            "query": "q2",
            "correct_sql": "SELECT 1 FROM invoices",
            "generated_sql": "",
            "grounded_tables": [],
            "status": "failed",
            "error": "boom",
        },
    ]
    report = score_nlsql.score_records(records, "mysql")
    metrics = report["metrics"]
    for key in ("completion_rate", "grounding_recall", "sql_f1"):
        assert key in metrics, f"the gate reads metrics[{key!r}]"
    assert metrics["completion_rate"] == 0.5
    assert metrics["grounding_recall"] == 0.5


def test_the_scorer_cli_matches_the_gate_script(tmp_path):
    """`run_evaluation_gate.sh` calls it with --output and --dialect."""
    records = tmp_path / "records.jsonl"
    records.write_text(
        json.dumps(
            {
                "query": "q",
                "correct_sql": "SELECT 1 FROM orders",
                "generated_sql": "SELECT 1 FROM orders",
                "grounded_tables": ["orders"],
                "status": "completed",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    out = tmp_path / "report.json"
    proc = subprocess.run(
        [
            sys.executable,
            str(EVAL_DIR / "score_nlsql_evaluation.py"),
            str(records),
            "--output",
            str(out),
            "--dialect",
            "mysql",
        ],
        capture_output=True,
        text=True,
        cwd=str(BACKEND),
    )
    assert proc.returncode == 0, proc.stderr
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["metrics"]["completion_rate"] == 1.0
