"""Tests for phase5_sql_gen._enforce_resolved_values — deterministic backstop for
value-grounding corrections that the LLM ignored in generated SQL."""
from nlsql.supervisor.phase5_sql_gen import _enforce_resolved_values


def _correction(question_value, db_value, score=0.82):
    return {
        "table": "orders", "column": "city",
        "question_value": question_value, "db_value": db_value, "score": score,
    }


def test_rewrites_question_value_literal_to_db_value():
    sql = "SELECT * FROM orders WHERE city = 'Bengaluru'"
    out = _enforce_resolved_values(sql, [_correction("Bengaluru", "Bangalore")])
    assert out == "SELECT * FROM orders WHERE city = 'Bangalore'"


def test_case_insensitive_and_double_quotes():
    sql = 'SELECT * FROM orders WHERE city = "bengaluru"'
    out = _enforce_resolved_values(sql, [_correction("Bengaluru", "Bangalore")])
    assert out == "SELECT * FROM orders WHERE city = 'Bangalore'"


def test_leaves_sql_unchanged_when_value_already_correct():
    sql = "SELECT * FROM orders WHERE city = 'Bangalore'"
    out = _enforce_resolved_values(sql, [_correction("Bangalore", "Bangalore")])
    assert out == sql


def test_leaves_sql_unchanged_when_literal_absent():
    sql = "SELECT * FROM orders WHERE status = 'shipped'"
    out = _enforce_resolved_values(sql, [_correction("Bengaluru", "Bangalore")])
    assert out == sql


def test_no_corrections_returns_sql_unchanged():
    sql = "SELECT * FROM orders"
    assert _enforce_resolved_values(sql, []) == sql


def test_empty_sql_returns_empty():
    assert _enforce_resolved_values("", [_correction("Bengaluru", "Bangalore")]) == ""


def test_multiple_corrections_applied():
    sql = "SELECT * FROM orders WHERE city = 'Bengaluru' AND payment_type = 'credit'"
    out = _enforce_resolved_values(sql, [
        _correction("Bengaluru", "Bangalore"),
        {"table": "orders", "column": "payment_type", "question_value": "credit", "db_value": "credit_card", "score": 0.9},
    ])
    assert out == "SELECT * FROM orders WHERE city = 'Bangalore' AND payment_type = 'credit_card'"
