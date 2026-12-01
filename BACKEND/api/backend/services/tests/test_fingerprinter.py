"""Tests for services/fingerprinter.py — MetaKB column fingerprint mapping.

Phase 2 no longer samples the user warehouse: fingerprints are read from the
MetaKB catalog (``metakb_fields.fingerprint_json`` plus
``metakb_field_values.values_json``) and mapped into the internal fingerprint
shape that the rich-DDL SQL generator consumes.

This module previously tested a removed sampling-based implementation whose
helpers (``_base_datatype``, ``_coerce_str``, ``_is_email``, ``_is_url``) and
``SAMPLE_LIMIT`` constant no longer exist. The file was rewritten to cover
the current mapping behaviour, including the guards that keep oversized or
over-long sample values out of the generated DDL.
"""
from __future__ import annotations

import json

import pytest

from services.fingerprinter import (
    MAX_AVG_VALUE_LENGTH,
    MAX_SAMPLE_VALUES,
    MAX_SINGLE_VALUE_LENGTH,
    _coerce_sample_values,
    _round,
    _table_column_key,
    map_metakb_fingerprint_json,
)


# --- helpers ----------------------------------------------------------------

class TestHelpers:
    def test_round(self):
        assert _round(3.14159265, 2) == 3.14
        assert _round("not-a-number") is None
        assert _round(None) is None

    def test_table_column_key_is_casefolded(self):
        assert _table_column_key("Orders", "Total") == _table_column_key("orders", "total")

    def test_coerce_sample_values_accepts_a_json_list(self):
        assert _coerce_sample_values(json.dumps(["a", "b"])) == ["a", "b"]

    def test_coerce_sample_values_accepts_a_bare_list(self):
        assert _coerce_sample_values(["a", "b"]) == ["a", "b"]

    def test_coerce_sample_values_rejects_too_many(self):
        raw = [f"v{i}" for i in range(MAX_SAMPLE_VALUES + 1)]
        assert _coerce_sample_values(raw) == []

    def test_coerce_sample_values_rejects_over_long_values(self):
        raw = ["x" * (MAX_SINGLE_VALUE_LENGTH + 1)]
        assert _coerce_sample_values(raw) == []

    def test_coerce_sample_values_rejects_over_long_average(self):
        raw = ["y" * (MAX_AVG_VALUE_LENGTH + 5) for _ in range(3)]
        assert _coerce_sample_values(raw) == []

    def test_coerce_sample_values_handles_none(self):
        assert _coerce_sample_values(None) == []


# --- mapping ----------------------------------------------------------------

class TestGlobalSection:
    def test_distinct_count(self):
        out = map_metakb_fingerprint_json({"global": {"distinct-count": 42}})
        assert out["distinct_count"] == 42

    def test_distinct_count_ignores_garbage(self):
        out = map_metakb_fingerprint_json({"global": {"distinct-count": "many"}})
        assert "distinct_count" not in out

    def test_nil_percent_scales_a_fraction(self):
        out = map_metakb_fingerprint_json({"global": {"nil%": 0.25}})
        assert out["nil_percent"] == 25.0

    def test_nil_percent_leaves_a_percentage_alone(self):
        out = map_metakb_fingerprint_json({"global": {"nil%": 25}})
        assert out["nil_percent"] == 25.0


class TestNumericSection:
    def test_range_and_average(self):
        out = map_metakb_fingerprint_json(
            {
                "type": {
                    "type/Number": {
                        "min": 1.5,
                        "max": 3.5,
                        "avg": 2.0,
                    }
                }
            }
        )
        assert out["numeric_range"] == [1.5, 3.5]
        assert out["numeric_avg"] == 2.0

    def test_incomplete_range_is_not_emitted(self):
        out = map_metakb_fingerprint_json(
            {"type": {"type/Number": {"min": 1.5}}}
        )
        assert "numeric_range" not in out


class TestTemporalSection:
    def test_temporal_range(self):
        out = map_metakb_fingerprint_json(
            {
                "type": {
                    "type/DateTime": {
                        "earliest": "2024-01-01",
                        "latest": "2024-12-31",
                    }
                }
            }
        )
        assert out["temporal_range"] == ["2024-01-01", "2024-12-31"]


class TestTextSection:
    def test_text_statistics(self):
        out = map_metakb_fingerprint_json(
            {
                "type": {
                    "type/Text": {
                        "average-length": 12.345,
                        "percent-email": 3.5,
                        "percent-url": 1.25,
                    }
                }
            }
        )
        assert out["avg_length"] == 12.345
        assert out["percent_email"] == 3.5
        assert out["percent_url"] == 1.25


class TestSampleValues:
    def test_explicit_sample_values_win(self):
        out = map_metakb_fingerprint_json(
            {"sample_values": ["ignored"]}, sample_values=["kept"]
        )
        assert out["sample_values"] == ["kept"]

    def test_sample_values_fall_back_to_the_payload(self):
        out = map_metakb_fingerprint_json({"sample_values": ["a", "b"]})
        assert out["sample_values"] == ["a", "b"]

    def test_oversized_embedded_samples_are_dropped(self):
        raw = [f"v{i}" for i in range(MAX_SAMPLE_VALUES + 1)]
        out = map_metakb_fingerprint_json({"sample_values": raw})
        assert "sample_values" not in out


class TestMalformedInput:
    def test_non_dict_payload_returns_empty(self):
        assert map_metakb_fingerprint_json("not-json") == {}
        assert map_metakb_fingerprint_json(None) == {}
        assert map_metakb_fingerprint_json([1, 2, 3]) == {}

    def test_json_string_payload_is_parsed(self):
        out = map_metakb_fingerprint_json(
            json.dumps({"global": {"distinct-count": 7}})
        )
        assert out["distinct_count"] == 7

    def test_unknown_type_section_is_ignored(self):
        out = map_metakb_fingerprint_json({"type": {"type/Weird": {"min": 1}}})
        assert out == {}
