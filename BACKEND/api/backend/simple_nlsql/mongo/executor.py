"""Execute guarded MongoDB aggregation pipelines."""

from __future__ import annotations

import asyncio
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from bson import ObjectId
from pymongo import MongoClient

from simple_nlsql.mongo.tracing import traceable


def _json_safe(value: Any) -> Any:
    if isinstance(value, ObjectId):
        return str(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_json_safe(item) for item in value]
    return value


def _execute_sync(
    client: MongoClient,
    database_name: str,
    collection_name: str,
    pipeline: list[dict[str, Any]],
    *,
    max_time_ms: int,
) -> tuple[list[str], list[dict[str, Any]]]:
    db = client[database_name]
    collection = db[collection_name]
    cursor = collection.aggregate(pipeline, maxTimeMS=max_time_ms, allowDiskUse=False)
    rows = [_json_safe(doc) for doc in cursor]
    if not rows:
        return [], []
    columns: list[str] = []
    seen: set[str] = set()
    for row in rows:
        if isinstance(row, dict):
            for key in row.keys():
                text = str(key)
                if text not in seen:
                    seen.add(text)
                    columns.append(text)
    return columns, rows


@traceable(name="mongo_execute", run_type="tool")
async def run_aggregation(
    pool_client: MongoClient,
    *,
    database_name: str,
    collection_name: str,
    pipeline: list[dict[str, Any]],
    max_time_ms: int = 30_000,
) -> tuple[list[str], list[dict[str, Any]]]:
    return await asyncio.to_thread(
        _execute_sync,
        pool_client,
        database_name,
        collection_name,
        pipeline,
        max_time_ms=max_time_ms,
    )


async def execute_mongo_pipeline(
    pool_client: MongoClient,
    *,
    database_name: str,
    collection_name: str,
    pipeline: list[dict[str, Any]],
    allowed_collections: set[str] | None = None,
    max_time_ms: int = 30_000,
) -> tuple[str, list[dict[str, Any]], list[str], list[dict[str, Any]]]:
    """Guard, normalize and run one pipeline the way chat/dashboard/report do.

    Shared by the catalog-direct Mongo turn and the admin playground run mode so
    both apply identical guardrails, timezone normalization and timezone retry.

    Returns ``(collection, pipeline, columns, rows)``.
    """
    from simple_nlsql.mongo.guardrails import (
        is_mongo_timezone_error,
        normalize_pipeline_timezones,
        validate_collection_name,
        validate_pipeline,
    )

    collection = validate_collection_name(collection_name, allowed_collections=allowed_collections)
    guarded = normalize_pipeline_timezones(validate_pipeline(pipeline, allowed_collections=allowed_collections))

    try:
        columns, rows = await run_aggregation(
            pool_client,
            database_name=database_name,
            collection_name=collection,
            pipeline=guarded,
            max_time_ms=max_time_ms,
        )
    except Exception as exc:
        if not is_mongo_timezone_error(exc):
            raise
        # Legacy "Asia/Calcutta" style offsets are rejected by newer mongos.
        guarded = normalize_pipeline_timezones(guarded)
        columns, rows = await run_aggregation(
            pool_client,
            database_name=database_name,
            collection_name=collection,
            pipeline=guarded,
            max_time_ms=max_time_ms,
        )
    return collection, guarded, columns, rows
