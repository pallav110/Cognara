"""Safety checks for LLM-generated MongoDB aggregation pipelines."""

from __future__ import annotations

import json
import re
from typing import Any

ALLOWED_STAGES = frozenset(
    {
        "$match",
        "$project",
        "$group",
        "$sort",
        "$limit",
        "$skip",
        "$count",
        "$unwind",
        "$addFields",
        "$set",
        "$replaceRoot",
        "$sortByCount",
        "$facet",
        "$lookup",
    }
)

BLOCKED_STAGES = frozenset(
    {
        "$out",
        "$merge",
        "$function",
        "$accumulator",
        "$collStats",
        "$indexStats",
        "$currentOp",
        "$listLocalSessions",
        "$listSessions",
        "$planCacheStats",
        "$changeStream",
    }
)

MAX_PIPELINE_STAGES = 14
MAX_LOOKUP_SUBPIPELINE_STAGES = 6
MAX_LIMIT_VALUE = 10_000
DEFAULT_LIMIT = 1_000


class MongoGuardrailError(ValueError):
    def __init__(self, message: str, *, code: str = "pipeline_rejected") -> None:
        super().__init__(message)
        self.code = code
        self.user_message = message


def _stage_keys(stage: Any) -> list[str]:
    if not isinstance(stage, dict) or not stage:
        raise MongoGuardrailError("Each pipeline stage must be a non-empty object.")
    return list(stage.keys())


def _validate_limit_body(body: Any) -> None:
    if not isinstance(body, int) or body < 1:
        raise MongoGuardrailError("$limit must be a positive integer.")
    if body > MAX_LIMIT_VALUE:
        raise MongoGuardrailError(f"$limit cannot exceed {MAX_LIMIT_VALUE} rows.")


def _validate_lookup_body(
    body: Any,
    *,
    allowed_collections: set[str] | None,
    stage_index: int,
) -> None:
    if not isinstance(body, dict):
        raise MongoGuardrailError(
            f"Stage {stage_index}: $lookup body must be an object with from/localField/foreignField/as."
        )
    from_coll = body.get("from")
    if not from_coll or not str(from_coll).strip():
        raise MongoGuardrailError(f"Stage {stage_index}: $lookup requires a non-empty from collection.")
    if allowed_collections:
        validate_collection_name(str(from_coll), allowed_collections=allowed_collections)
    subpipeline = body.get("pipeline")
    if subpipeline is not None:
        if not isinstance(subpipeline, list):
            raise MongoGuardrailError(f"Stage {stage_index}: $lookup pipeline must be an array.")
        if len(subpipeline) > MAX_LOOKUP_SUBPIPELINE_STAGES:
            raise MongoGuardrailError(
                f"Stage {stage_index}: $lookup sub-pipeline exceeds "
                f"{MAX_LOOKUP_SUBPIPELINE_STAGES} stages."
            )
        _normalize_stages(
            subpipeline,
            allowed_collections=allowed_collections,
            add_default_limit=False,
            path_prefix=f"Stage {stage_index} $lookup",
        )


def _normalize_stages(
    pipeline: list[Any],
    *,
    allowed_collections: set[str] | None,
    add_default_limit: bool,
    path_prefix: str = "Pipeline",
) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    has_limit = False

    for index, stage in enumerate(pipeline):
        keys = _stage_keys(stage)
        if len(keys) != 1:
            raise MongoGuardrailError(
                f"{path_prefix} stage {index + 1} must contain exactly one operator."
            )
        op = keys[0]
        if op in BLOCKED_STAGES:
            raise MongoGuardrailError(f"Stage {op} is not allowed for read-only analytics.")
        if op not in ALLOWED_STAGES:
            raise MongoGuardrailError(f"Stage {op} is not supported in this environment.")

        body = stage[op]
        if op == "$limit":
            has_limit = True
            _validate_limit_body(body)
        elif op == "$lookup":
            _validate_lookup_body(
                body,
                allowed_collections=allowed_collections,
                stage_index=index + 1,
            )

        normalized.append({op: body})

    if add_default_limit and not has_limit:
        normalized.append({"$limit": DEFAULT_LIMIT})

    return normalized


def validate_pipeline(
    pipeline: Any,
    *,
    allowed_collections: set[str] | None = None,
) -> list[dict[str, Any]]:
    if pipeline is None:
        raise MongoGuardrailError("Pipeline is required.")
    if isinstance(pipeline, str):
        try:
            pipeline = json.loads(pipeline)
        except json.JSONDecodeError as exc:
            raise MongoGuardrailError("Pipeline must be valid JSON.") from exc
    if not isinstance(pipeline, list) or not pipeline:
        raise MongoGuardrailError("Pipeline must be a non-empty JSON array of stages.")

    if len(pipeline) > MAX_PIPELINE_STAGES:
        raise MongoGuardrailError(
            f"Pipeline exceeds the maximum of {MAX_PIPELINE_STAGES} stages."
        )

    return _normalize_stages(
        pipeline,
        allowed_collections=allowed_collections,
        add_default_limit=True,
    )


def _pipeline_matches_field(pipeline: list[dict[str, Any]], field: str) -> bool:
    needle = field.strip()
    if not needle:
        return False
    for stage in pipeline:
        if not isinstance(stage, dict):
            continue
        match_body = stage.get("$match")
        if not isinstance(match_body, dict):
            continue
        if needle in match_body:
            return True
        for key in match_body:
            if key == needle or key.endswith(f".{needle}"):
                return True
    return False


def catalog_text_lists_field(catalog_text: str, field: str) -> bool:
    text = str(catalog_text or "")
    if not text.strip():
        return False
    return bool(re.search(rf"(?:^|\s|,){re.escape(field)}(?:\s|,|$)", text))


def ensure_active_documents_match(
    pipeline: list[dict[str, Any]],
    *,
    catalog_text: str = "",
) -> list[dict[str, Any]]:
    """Prepend ``is_deleted`` filter when the catalog exposes that field."""
    if not catalog_text_lists_field(catalog_text, "is_deleted"):
        return list(pipeline)
    if _pipeline_matches_field(pipeline, "is_deleted"):
        return list(pipeline)
    guarded = list(pipeline)
    guarded.insert(0, {"$match": {"is_deleted": {"$ne": True}}})
    return guarded


def validate_collection_name(collection: str, *, allowed_collections: set[str]) -> str:
    name = str(collection or "").strip()
    if not name:
        raise MongoGuardrailError("A target collection is required.")
    if not allowed_collections:
        return name
    if name in allowed_collections:
        return name
    by_lower = {c.lower(): c for c in allowed_collections}
    canonical = by_lower.get(name.lower())
    if canonical:
        return canonical
    raise MongoGuardrailError(
        f"Collection '{name}' is not in the published catalog for this connection."
    )


# MongoDB $dateTrunc / $dateAdd reject some legacy IANA aliases (e.g. Asia/Calcutta).
_MONGO_TZ_ALIASES: dict[str, str] = {
    "asia/calcutta": "Asia/Kolkata",
    "Asia/Calcutta": "Asia/Kolkata",
    "us/eastern": "America/New_York",
    "US/Eastern": "America/New_York",
    "us/pacific": "America/Los_Angeles",
    "US/Pacific": "America/Los_Angeles",
}


def normalize_mongo_timezone(tz: str | None) -> str | None:
    """Return a Mongo-safe IANA timezone id, or None to omit timezone in pipelines."""
    raw = str(tz or "").strip()
    if not raw:
        return None
    if raw in _MONGO_TZ_ALIASES:
        return _MONGO_TZ_ALIASES[raw]
    lowered = raw.lower()
    for key, value in _MONGO_TZ_ALIASES.items():
        if key.lower() == lowered:
            return value
    try:
        from zoneinfo import ZoneInfo

        ZoneInfo(raw)
        return raw
    except Exception:
        return "UTC"


def _maybe_fix_tz_string(value: str) -> str:
    stripped = value.strip()
    if not stripped:
        return value
    lowered = stripped.lower()
    if lowered in {k.lower() for k in _MONGO_TZ_ALIASES}:
        return normalize_mongo_timezone(stripped) or stripped
    if lowered == "asia/calcutta":
        return "Asia/Kolkata"
    return value


def normalize_pipeline_timezones(pipeline: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rewrite timezone fields in aggregation stages to Mongo-accepted identifiers."""

    def walk(value: Any) -> Any:
        if isinstance(value, str):
            return _maybe_fix_tz_string(value)
        if isinstance(value, dict):
            out: dict[str, Any] = {}
            for key, item in value.items():
                if key == "timezone" and isinstance(item, str):
                    normalized = normalize_mongo_timezone(item)
                    out[key] = normalized or _maybe_fix_tz_string(item)
                    continue
                out[key] = walk(item)
            return out
        if isinstance(value, list):
            return [walk(item) for item in value]
        return value

    return walk(pipeline)


def is_mongo_timezone_error(exc: BaseException) -> bool:
    text = str(exc).lower()
    return "time zone" in text or "timezone" in text and "unrecognized" in text


_MONGO_DATE_COERCION_MARKERS = (
    "must be coercible to date",
    "requires 'date' to be a date",
    "requires a date type",
)


def is_mongo_date_coercion_error(exc: BaseException) -> bool:
    """True when MongoDB rejected a pipeline because a date field is not a BSON date."""
    text = str(exc).lower()
    return any(marker in text for marker in _MONGO_DATE_COERCION_MARKERS)
