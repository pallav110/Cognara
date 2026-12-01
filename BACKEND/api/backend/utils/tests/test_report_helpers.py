"""Regression tests for the JSON-serialisation helper used on query results.

`convert_decimals_for_json` is applied to every row returned by a database
query before it reaches the API. Its final fallback was
`if hasattr(obj, "__str__"): return str(obj)`, which fires for *every* Python
object -- including `int`, `bool` and `None`.

The effect was that every count, id and flag in a query result arrived at the
client as text ("5", "True", "None"). The frontend then sorted and
aggregated those columns as strings, so a numeric column sorted
lexicographically and a count rendered with the wrong type.
"""
from __future__ import annotations

from decimal import Decimal

from utils.report_helpers import convert_decimals_for_json


class TestNumbersStayNumbers:
    def test_int_is_not_stringified(self):
        assert convert_decimals_for_json(5) == 5
        assert isinstance(convert_decimals_for_json(5), int)

    def test_zero_is_preserved(self):
        assert convert_decimals_for_json(0) == 0

    def test_negative_int_is_preserved(self):
        assert convert_decimals_for_json(-7) == -7

    def test_bool_is_not_stringified(self):
        assert convert_decimals_for_json(True) is True
        assert convert_decimals_for_json(False) is False

    def test_none_is_not_the_string_none(self):
        assert convert_decimals_for_json(None) is None

    def test_float_is_rounded_to_two_places(self):
        assert convert_decimals_for_json(3.14159) == 3.14

    def test_decimal_is_rounded_to_two_places(self):
        assert convert_decimals_for_json(Decimal("2.567")) == 2.57


class TestStrings:
    def test_string_is_unchanged(self):
        assert convert_decimals_for_json("abc") == "abc"

    def test_empty_string_is_unchanged(self):
        assert convert_decimals_for_json("") == ""


class TestContainers:
    def test_list_of_ints_stays_numeric(self):
        assert convert_decimals_for_json([1, 2, 3]) == [1, 2, 3]
        assert all(isinstance(v, int) for v in convert_decimals_for_json([1, 2, 3]))

    def test_dict_values_keep_their_types(self):
        out = convert_decimals_for_json({"count": 3, "name": "x", "ok": True})
        assert out == {"count": 3, "name": "x", "ok": True}
        assert isinstance(out["count"], int)

    def test_nested_containers(self):
        out = convert_decimals_for_json({"rows": [{"n": 1}, {"n": 2}]})
        assert out == {"rows": [{"n": 1}, {"n": 2}]}

    def test_tuple_becomes_a_list(self):
        assert convert_decimals_for_json((1, "a")) == [1, "a"]


class TestRealisticRow:
    def test_a_query_row_keeps_its_types(self):
        row = {
            "order_id": 1042,
            "total": 99.5,
            "quantity": Decimal("3.456"),
            "customer_name": "Ada",
            "is_returned": False,
            "note": None,
        }
        out = convert_decimals_for_json(row)
        assert out["order_id"] == 1042
        assert out["total"] == 99.5
        assert out["quantity"] == 3.46
        assert out["customer_name"] == "Ada"
        assert out["is_returned"] is False
        assert out["note"] is None
