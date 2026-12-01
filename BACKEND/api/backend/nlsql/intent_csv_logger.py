"""Append structured intent rows to a single CSV object in S3.

S3-only: rows are written to one CSV object using a read-modify-write cycle
(download → append → re-upload). The upload runs in a background daemon thread
so it never adds latency to the request path, and it never raises.

Concurrency note: a single CSV object cannot be appended to in place, so each
write rewrites the whole object. An in-process lock serializes background
writers, but concurrent writers across separate processes (api / worker /
scheduler) can still race and drop rows. This is the accepted trade-off of the
single-file layout; switch to per-row objects if loss-free logging is required.
"""

from __future__ import annotations

import csv
import datetime as _dt
import io
import json
import logging
import os
import threading

_log = logging.getLogger("nlsql.intent_csv_logger")

# S3 object key for the single intent-log CSV. Override via env if needed.
_S3_KEY = os.environ.get("INTENT_LOGS_S3_KEY", "intent-logs/intent_logs.csv")

# Serializes the read-modify-write cycle within this process.
_s3_lock = threading.Lock()

FIELDNAMES = [
    "timestamp",
    "query",
    "query_shape",
    "metric",
    "dimensions",
    "filters",
    "time_range",
    "key_entities",
    "user_goal",
    "comparison_intent",
    "output_preference",
    "session_goal",
    "complexity",
    "follow_up_type",
    "clarification_source",
    "clarification",
]


def _row_to_csv(row: dict, *, include_header: bool) -> str:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=FIELDNAMES)
    if include_header:
        writer.writeheader()
    writer.writerow(row)
    return buf.getvalue()


def _write_row_to_s3(row: dict) -> None:
    """Read-modify-write the single CSV object in S3. Runs in a background thread."""
    try:
        from services.runtime_settings import get_s3_runtime_config
        from services.s3_storage import _get_s3_client

        cfg = get_s3_runtime_config()
        bucket = cfg.get("bucket_name")
        if not bucket:
            _log.warning("[intent_csv] S3 not configured (no AWS_BUCKET_NAME) — skipping row")
            return

        client = _get_s3_client()

        with _s3_lock:
            existing = ""
            try:
                obj = client.get_object(Bucket=bucket, Key=_S3_KEY)
                existing = obj["Body"].read().decode("utf-8")
            except client.exceptions.NoSuchKey:
                existing = ""
            except Exception as exc:
                # Some endpoints surface a missing key as a generic 404.
                if "NoSuchKey" in str(exc) or "404" in str(exc):
                    existing = ""
                else:
                    raise

            include_header = not existing.strip()
            if existing and not existing.endswith("\n"):
                existing += "\n"
            body = existing + _row_to_csv(row, include_header=include_header)

            client.put_object(
                Bucket=bucket,
                Key=_S3_KEY,
                Body=body.encode("utf-8"),
                ContentType="text/csv",
            )
        _log.info("[intent_csv] uploaded row to s3://%s/%s", bucket, _S3_KEY)
    except Exception as exc:
        _log.warning("[intent_csv] failed to write row to S3: %s", exc)


def read_intent_csv_bytes() -> bytes:
    """Return the full intent-log CSV object from S3 as bytes.

    Returns empty bytes if the object does not exist yet. Raises RuntimeError if
    S3 is not configured, and re-raises any other unexpected S3 error.
    """
    from services.runtime_settings import get_s3_runtime_config
    from services.s3_storage import _get_s3_client

    cfg = get_s3_runtime_config()
    bucket = cfg.get("bucket_name")
    if not bucket:
        raise RuntimeError("S3 not configured (missing AWS_BUCKET_NAME)")

    client = _get_s3_client()
    try:
        obj = client.get_object(Bucket=bucket, Key=_S3_KEY)
        return obj["Body"].read()
    except client.exceptions.NoSuchKey:
        return b""
    except Exception as exc:
        if "NoSuchKey" in str(exc) or "404" in str(exc):
            return b""
        raise


def append_intent_to_csv(
    query: str,
    structured_intent: dict | None,
    session_goal: str = "",
    follow_up_type: str = "",
    clarification_source: str = "",
    clarification: str = "",
) -> None:
    """Queue one phase1 intent row for upload to the S3 CSV.

    Non-blocking (fire-and-forget background thread); never raises.
    """
    try:
        si = structured_intent or {}
        row = {
            "timestamp": _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "query": query or "",
            "query_shape": si.get("query_shape", ""),
            "metric": si.get("metric", ""),
            "dimensions": json.dumps(si.get("dimensions", []), ensure_ascii=False),
            "filters": json.dumps(si.get("filters", []), ensure_ascii=False),
            "time_range": si.get("time_range", ""),
            "key_entities": json.dumps(si.get("key_entities", []), ensure_ascii=False),
            "user_goal": si.get("user_goal", ""),
            "comparison_intent": si.get("comparison_intent", ""),
            "output_preference": si.get("output_preference", ""),
            "session_goal": session_goal or "",
            "complexity": si.get("complexity", ""),
            "follow_up_type": follow_up_type or "",
            "clarification_source": clarification_source or si.get("last_clarification_source", ""),
            "clarification": clarification or si.get("clarification", ""),
        }
        threading.Thread(target=_write_row_to_s3, args=(row,), daemon=True).start()
    except Exception as exc:
        _log.warning("[intent_csv] failed to enqueue row: %s", exc)
