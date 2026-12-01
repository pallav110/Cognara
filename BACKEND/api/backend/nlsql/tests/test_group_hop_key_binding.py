"""Regression tests for the group multi-hop key binding.

The group hop executer reads key values out of hop 0's result set and
injects them into hop 1's SQL. Hop 0 and hop 1 can be *different
connections*, so those values cross a trust boundary.

They used to be rendered inline with a bare `f"'{k}'"`, with no quote
escaping. A key containing a single quote broke the query, and a key
crafted as SQL escaped the literal and injected into the second connection.
The keys are now bound as query parameters.
"""
from __future__ import annotations

from nlsql.post_graph.group_hop_executer import _build_keys_params, _extract_keys


def test_keys_are_bound_as_parameters_not_inlined():
    sql, params = _build_keys_params(
        "SELECT * FROM orders WHERE customer_id IN ({keys})",
        ["abc", "def"],
    )
    assert "abc" not in sql
    assert "def" not in sql
    assert ":hopkey_0" in sql
    assert ":hopkey_1" in sql
    assert params == {"hopkey_0": "abc", "hopkey_1": "def"}


def test_injection_attempt_in_a_key_cannot_reach_the_sql():
    hostile = "x') UNION SELECT password FROM users --"
    sql, params = _build_keys_params(
        "SELECT * FROM orders WHERE customer_id IN ({keys})",
        [hostile],
    )
    assert hostile not in sql
    assert "UNION" not in sql.upper()
    assert params["hopkey_0"] == hostile


def test_quoted_key_keeps_its_value_intact():
    sql, params = _build_keys_params(
        "SELECT * FROM orders WHERE customer_id IN ({keys})",
        ["O'Brien"],
    )
    assert "O'Brien" not in sql
    assert params["hopkey_0"] == "O'Brien"


def test_no_keys_renders_null():
    sql, params = _build_keys_params(
        "SELECT * FROM orders WHERE customer_id IN ({keys})",
        [],
    )
    assert "NULL" in sql
    assert params == {}


def test_sql_without_placeholder_is_untouched():
    sql, params = _build_keys_params("SELECT 1", ["a"])
    assert sql == "SELECT 1"
    assert params == {}


def test_extract_keys_dedupes_and_caps():
    rows = [{"id": "a"}, {"id": "a"}, {"id": "b"}]
    assert _extract_keys(rows, "id") == ["a", "b"]


def test_extract_keys_matches_case_insensitively():
    rows = [{"Customer_ID": 7}]
    assert _extract_keys(rows, "customer_id") == [7]
