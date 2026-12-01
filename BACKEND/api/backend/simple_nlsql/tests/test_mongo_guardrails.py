"""Mongo aggregation guardrail tests."""

from __future__ import annotations

import pytest

from simple_nlsql.mongo.guardrails import (
    MongoGuardrailError,
    is_mongo_date_coercion_error,
    normalize_mongo_timezone,
    normalize_pipeline_timezones,
    validate_collection_name,
    validate_pipeline,
)
from simple_nlsql.mongo.stream import _build_mongo_turn_summary


def test_validate_pipeline_adds_limit() -> None:
    pipeline = validate_pipeline([{"$match": {"status": "active"}}])
    assert pipeline[-1] == {"$limit": 1000}


def test_blocks_out_stage() -> None:
    with pytest.raises(MongoGuardrailError):
        validate_pipeline([{"$out": "other"}])


def test_validate_collection_in_catalog() -> None:
    assert validate_collection_name("orders", allowed_collections={"orders", "users"}) == "orders"
    with pytest.raises(MongoGuardrailError):
        validate_collection_name("secret", allowed_collections={"orders"})


def test_lookup_allowed_when_from_in_catalog() -> None:
    pipeline = validate_pipeline(
        [
            {
                "$lookup": {
                    "from": "users",
                    "localField": "user_id",
                    "foreignField": "_id",
                    "as": "user_doc",
                }
            },
            {"$unwind": "$user_doc"},
            {"$group": {"_id": "$user_doc.country", "orders": {"$sum": 1}}},
        ],
        allowed_collections={"orders", "users"},
    )
    assert pipeline[0]["$lookup"]["from"] == "users"
    assert pipeline[-1] == {"$limit": 1000}


def test_lookup_rejects_unknown_from_collection() -> None:
    with pytest.raises(MongoGuardrailError):
        validate_pipeline(
            [{"$lookup": {"from": "secrets", "localField": "x", "foreignField": "y", "as": "z"}}],
            allowed_collections={"orders"},
        )


def test_calcutta_maps_to_kolkata() -> None:
    assert normalize_mongo_timezone("Asia/Calcutta") == "Asia/Kolkata"


def test_string_literal_calcutta_anywhere() -> None:
    pipeline = [{"$match": {"tz": "Asia/Calcutta"}}]
    fixed = normalize_pipeline_timezones(pipeline)
    assert fixed[0]["$match"]["tz"] == "Asia/Kolkata"


def test_pipeline_timezone_rewritten() -> None:
    pipeline = [
        {
            "$group": {
                "_id": {
                    "$dateTrunc": {
                        "date": "$created_at",
                        "unit": "day",
                        "timezone": "Asia/Calcutta",
                    }
                },
                "n": {"$sum": 1},
            }
        }
    ]
    fixed = normalize_pipeline_timezones(pipeline)
    tz = fixed[0]["$group"]["_id"]["$dateTrunc"]["timezone"]
    assert tz == "Asia/Kolkata"


def test_date_coercion_error_detected_for_datetrunc_on_string_field() -> None:
    exc = RuntimeError(
        "PlanExecutor error during aggregation :: caused by :: "
        "$dateTrunc parameter 'date' must be coercible to date"
    )
    assert is_mongo_date_coercion_error(exc) is True


def test_date_coercion_error_detected_for_datetrunc_requires_date_variant() -> None:
    exc = RuntimeError(
        "PlanExecutor error during aggregation :: caused by :: "
        "$dateTrunc requires 'date' to be a date, but got string"
    )
    assert is_mongo_date_coercion_error(exc) is True


def test_unrelated_execution_error_is_not_a_coercion_error() -> None:
    assert is_mongo_date_coercion_error(RuntimeError("cursor killed")) is False
    assert is_mongo_date_coercion_error(RuntimeError("no such collection")) is False


def test_mongo_turn_summary_with_rows_includes_columns() -> None:
    text = _build_mongo_turn_summary(
        explanation="Daily counts",
        collection="messages",
        rows=[{"day": 1, "n": 5}],
        columns=["day", "n"],
    )
    assert "Daily counts" in text
    assert "day" in text


def test_mongo_turn_summary_empty_explains_no_match() -> None:
    text = _build_mongo_turn_summary(
        explanation="Counts per day",
        collection="task_chat_messages",
        rows=[],
        columns=[],
    )
    assert "no rows" in text.lower() or "no documents" in text.lower()
    assert "string" in text.lower() or "Date" in text
