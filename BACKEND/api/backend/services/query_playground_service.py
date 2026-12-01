from __future__ import annotations

import json
import re
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Any, Dict, List, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models import AdminQueryTrainingExample


_TOKEN_RE = re.compile(r"[a-z0-9_]+")
_STOPWORDS = {
    "the",
    "and",
    "for",
    "with",
    "from",
    "that",
    "this",
    "show",
    "give",
    "list",
    "what",
    "which",
    "where",
    "when",
    "into",
    "your",
    "their",
    "then",
    "than",
    "have",
    "has",
    "had",
    "about",
    "query",
    "data",
}
_MAX_SNAPSHOT_ROWS = 20
_MAX_KB_ENTRIES = 10
_MAX_ASSOCIATED_OUTPUT_ITEMS = 10


@dataclass
class QueryPlaygroundTrainingContext:
    question: str
    sql_query: str
    label: Optional[str]
    approval_notes: Optional[str]
    approved_at: Any
    context_kb: List[str]
    database_kb: List[str]
    context_kb_files: List[Dict[str, Any]]
    database_kb_files: List[Dict[str, Any]]
    associated_outputs: Optional[Any]
    response_type: Optional[str]
    response_content: Optional[str]


def _normalize_kb_entries(entries: Any) -> List[str]:
    if not entries:
        return []
    if isinstance(entries, str):
        entries = [entries]
    if not isinstance(entries, list):
        return []

    normalized: List[str] = []
    for entry in entries:
        text = str(entry or "").strip()
        if text:
            normalized.append(text)
    return normalized


def _snapshot_kb_entries(entries: Any) -> Dict[str, Any] | None:
    normalized = _normalize_kb_entries(entries)
    if not normalized:
        return None
    return {
        "items": normalized[:_MAX_KB_ENTRIES],
        "count": len(normalized),
        "truncated": len(normalized) > _MAX_KB_ENTRIES,
    }


def _snapshot_associated_outputs(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, list):
        return {
            "items": value[:_MAX_ASSOCIATED_OUTPUT_ITEMS],
            "count": len(value),
            "truncated": len(value) > _MAX_ASSOCIATED_OUTPUT_ITEMS,
        }
    if isinstance(value, dict):
        return value
    return {"value": value}


def _extract_kb_entries_from_snapshot(value: Any) -> List[str]:
    if isinstance(value, dict) and isinstance(value.get("items"), list):
        return _normalize_kb_entries(value.get("items"))
    return _normalize_kb_entries(value)


def _normalize_kb_file_entries(entries: Any) -> List[Dict[str, Any]]:
    if not isinstance(entries, list):
        return []

    normalized: List[Dict[str, Any]] = []
    for item in entries:
        if not isinstance(item, dict):
            continue
        file_name = str(item.get("file_name") or item.get("filename") or "").strip()
        if not file_name:
            continue
        normalized.append(
            {
                "file_name": file_name,
                "kb_type": str(item.get("kb_type") or "").strip() or None,
                "content_type": str(item.get("content_type") or "").strip() or None,
                "file_size_bytes": int(item.get("file_size_bytes") or 0),
                "entry_count": int(item.get("entry_count") or len(_normalize_kb_entries(item.get("entries")))),
                "entries": _normalize_kb_entries(item.get("entries"))[:5],
                "text_preview": str(item.get("text_preview") or "").strip()[:500] or None,
            }
        )
    return normalized


def merge_training_payload_snapshot(
    payload: Optional[Dict[str, Any]],
    *,
    context_kb: Optional[List[str]] = None,
    database_kb: Optional[List[str]] = None,
    context_kb_files: Optional[List[Dict[str, Any]]] = None,
    database_kb_files: Optional[List[Dict[str, Any]]] = None,
    associated_outputs: Optional[Any] = None,
    pipeline_summary: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    merged = dict(payload or {})
    normalized_context_kb = _normalize_kb_entries(context_kb)
    normalized_database_kb = _normalize_kb_entries(database_kb)
    normalized_context_kb_files = _normalize_kb_file_entries(context_kb_files)
    normalized_database_kb_files = _normalize_kb_file_entries(database_kb_files)

    if normalized_context_kb:
        merged["context_kb"] = normalized_context_kb
    if normalized_database_kb:
        merged["database_kb"] = normalized_database_kb
    if normalized_context_kb_files:
        merged["context_kb_files"] = normalized_context_kb_files
    if normalized_database_kb_files:
        merged["database_kb_files"] = normalized_database_kb_files
    if associated_outputs is not None:
        merged["associated_outputs"] = associated_outputs
    if isinstance(pipeline_summary, dict) and pipeline_summary:
        merged["pipeline_summary"] = pipeline_summary

    return merged or None


def extract_training_snapshot_context(
    payload: Optional[Dict[str, Any]],
) -> tuple[List[str], List[str], List[Dict[str, Any]], List[Dict[str, Any]], Optional[Any]]:
    parsed_payload = payload or {}
    context_kb = _extract_kb_entries_from_snapshot(parsed_payload.get("context_kb"))
    database_kb = _extract_kb_entries_from_snapshot(parsed_payload.get("database_kb"))
    context_kb_files = _normalize_kb_file_entries(parsed_payload.get("context_kb_files"))
    database_kb_files = _normalize_kb_file_entries(parsed_payload.get("database_kb_files"))
    associated_outputs = parsed_payload.get("associated_outputs")
    return context_kb, database_kb, context_kb_files, database_kb_files, associated_outputs


def format_playground_kb_context(
    *,
    context_kb: List[str],
    database_kb: List[str],
    context_kb_files: Optional[List[Dict[str, Any]]] = None,
    database_kb_files: Optional[List[Dict[str, Any]]] = None,
    associated_outputs: Optional[Any] = None,
) -> str:
    lines: List[str] = []

    if context_kb:
        lines.append("PLAYGROUND CONTEXT KB (user-supplied business/testing context):")
        lines.extend(f"- {item}" for item in context_kb)

    if database_kb:
        lines.append("PLAYGROUND DATABASE KB (user-supplied schema/database hints):")
        lines.extend(f"- {item}" for item in database_kb)

    if context_kb_files:
        lines.append("PLAYGROUND CONTEXT KB FILES:")
        lines.extend(
            f"- {item.get('file_name')}: {' | '.join(_normalize_kb_entries(item.get('entries'))[:3])}"
            for item in context_kb_files
            if item.get("file_name")
        )

    if database_kb_files:
        lines.append("PLAYGROUND DATABASE KB FILES:")
        lines.extend(
            f"- {item.get('file_name')}: {' | '.join(_normalize_kb_entries(item.get('entries'))[:3])}"
            for item in database_kb_files
            if item.get("file_name")
        )

    if associated_outputs:
        serialized = json.dumps(associated_outputs, default=str)
        lines.append("PLAYGROUND ASSOCIATED OUTPUTS / EXPECTED RESULT HINTS:")
        lines.append(serialized[:1200])

    if not lines:
        return ""

    return (
        "PLAYGROUND TEST CONTEXT (supplemental admin-provided knowledge for this test run; "
        "use it as helpful context, but still validate against the actual schema and live data):\n"
        + "\n".join(lines)
    )


def build_training_payload_snapshot(payload: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not isinstance(payload, dict):
        return None

    snapshot: Dict[str, Any] = {}
    for key in (
        "response_type",
        "content",
        "plot_type",
        "x_axis",
        "y_axis",
        "title",
        "sql_query",
        "available_filters",
    ):
        if key in payload:
            snapshot[key] = payload[key]

    # Store pipeline_summary with heavy nested objects stripped — full data goes to Qdrant
    raw_ps = payload.get("pipeline_summary")
    if isinstance(raw_ps, dict) and raw_ps:
        def _extract_names(items: Any, *keys: str) -> List[str]:
            if not isinstance(items, list):
                return []
            result = []
            for item in items:
                if isinstance(item, dict):
                    for key in keys:
                        val = item.get(key)
                        if val and isinstance(val, str):
                            result.append(val)
                            break
                elif isinstance(item, str) and item:
                    result.append(item)
            return result
        snapshot["pipeline_summary"] = {
            "tables_used": raw_ps.get("tables_used") or [],
            "grounded_tables": raw_ps.get("grounded_tables") or [],
            "grounding_attempts": raw_ps.get("grounding_attempts") or 0,
            "reflection_count": raw_ps.get("reflection_count") or 0,
            "replan_count": raw_ps.get("replan_count") or 0,
            "kb_table_names": _extract_names(raw_ps.get("kb_tables") or [], "tablename", "table", "name"),
            "kb_metric_names": _extract_names(raw_ps.get("kb_metrics") or [], "metric_name", "name"),
            "kb_join_count": len(raw_ps.get("kb_joins") or []),
            "kb_constraint_count": len(raw_ps.get("kb_constraints") or []),
        }

    context_kb = _snapshot_kb_entries(payload.get("context_kb"))
    if context_kb is not None:
        snapshot["context_kb"] = context_kb

    database_kb = _snapshot_kb_entries(payload.get("database_kb"))
    if database_kb is not None:
        snapshot["database_kb"] = database_kb

    context_kb_files = _normalize_kb_file_entries(payload.get("context_kb_files"))
    if context_kb_files:
        snapshot["context_kb_files"] = context_kb_files

    database_kb_files = _normalize_kb_file_entries(payload.get("database_kb_files"))
    if database_kb_files:
        snapshot["database_kb_files"] = database_kb_files

    associated_outputs = _snapshot_associated_outputs(payload.get("associated_outputs"))
    if associated_outputs is not None:
        snapshot["associated_outputs"] = associated_outputs

    data = payload.get("data")
    if isinstance(data, list):
        snapshot["data"] = data[:_MAX_SNAPSHOT_ROWS]
        snapshot["data_row_count"] = len(data)
        snapshot["data_truncated"] = len(data) > _MAX_SNAPSHOT_ROWS

    return snapshot or None


def serialize_training_payload_snapshot(payload: Optional[Dict[str, Any]]) -> Optional[str]:
    snapshot = build_training_payload_snapshot(payload)
    if snapshot is None:
        return None
    return json.dumps(snapshot, default=str)


def deserialize_training_payload_snapshot(raw_value: Optional[str]) -> Optional[Dict[str, Any]]:
    if not raw_value:
        return None
    try:
        parsed = json.loads(raw_value)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _tokenize(text: Optional[str]) -> set[str]:
    if not text:
        return set()
    return {
        token
        for token in _TOKEN_RE.findall(str(text).lower())
        if len(token) > 2 and token not in _STOPWORDS
    }


def _score_training_example(query: str, example: AdminQueryTrainingExample) -> float:
    query_tokens = _tokenize(query)
    example_text = " ".join(
        value
        for value in (
            getattr(example, "label", None),
            getattr(example, "question", None),
            getattr(example, "approval_notes", None),
        )
        if value
    )
    example_tokens = _tokenize(example_text)

    overlap_score = 0.0
    if query_tokens and example_tokens:
        overlap_score = len(query_tokens.intersection(example_tokens)) / max(len(query_tokens), 1)

    similarity_score = SequenceMatcher(
        None,
        (query or "").lower(),
        (getattr(example, "question", "") or "").lower(),
    ).ratio()

    recency_bonus = 0.0
    if getattr(example, "approved_at", None):
        recency_bonus = 0.05

    return (0.65 * overlap_score) + (0.30 * similarity_score) + recency_bonus


async def get_relevant_admin_query_examples(
    *,
    db: AsyncSession,
    company_id: str,
    connection_id: int,
    query: str,
    limit: int = 3,
) -> List[QueryPlaygroundTrainingContext]:
    if not company_id or not connection_id or not (query or "").strip():
        return []

    result = await db.execute(
        select(AdminQueryTrainingExample).where(
            AdminQueryTrainingExample.company_id == company_id,
            AdminQueryTrainingExample.connection_id == connection_id,
            AdminQueryTrainingExample.is_active == 1,
        )
    )
    examples = list(result.scalars().all())
    if not examples:
        return []

    ranked = sorted(
        (
            (example, _score_training_example(query, example))
            for example in examples
        ),
        key=lambda item: (item[1], getattr(item[0], "approved_at", None) or getattr(item[0], "created_at", None)),
        reverse=True,
    )

    selected_examples: List[QueryPlaygroundTrainingContext] = []
    for example, score in ranked:
        if score <= 0.08:
            continue
        selected_examples.append(
            QueryPlaygroundTrainingContext(
                question=example.question,
                sql_query=example.sql_query,
                label=getattr(example, "label", None),
                approval_notes=getattr(example, "approval_notes", None),
                approved_at=getattr(example, "approved_at", None),
                context_kb=extract_training_snapshot_context(
                    deserialize_training_payload_snapshot(getattr(example, "response_payload", None))
                )[0],
                database_kb=extract_training_snapshot_context(
                    deserialize_training_payload_snapshot(getattr(example, "response_payload", None))
                )[1],
                context_kb_files=extract_training_snapshot_context(
                    deserialize_training_payload_snapshot(getattr(example, "response_payload", None))
                )[2],
                database_kb_files=extract_training_snapshot_context(
                    deserialize_training_payload_snapshot(getattr(example, "response_payload", None))
                )[3],
                associated_outputs=extract_training_snapshot_context(
                    deserialize_training_payload_snapshot(getattr(example, "response_payload", None))
                )[4],
                response_type=getattr(example, "response_type", None),
                response_content=getattr(example, "response_content", None),
            )
        )
        if len(selected_examples) >= limit:
            break

    return selected_examples


def _summarize_associated_outputs(value: Optional[Any]) -> Optional[str]:
    if not value:
        return None
    serialized = json.dumps(value, default=str)
    return serialized[:400]


def format_admin_query_examples_context(
    examples: List[QueryPlaygroundTrainingContext],
) -> str:
    if not examples:
        return ""

    lines = [
        "APPROVED ADMIN TRAINING EXAMPLES (trusted patterns from admins for similar business questions; reuse the SQL structure only when it matches the user's intent and current schema):"
    ]
    for index, example in enumerate(examples, start=1):
        lines.append(f"{index}. Question: {example.question}")
        if example.label:
            lines.append(f"   Label: {example.label}")
        lines.append(f"   Approved SQL: {example.sql_query}")
        if example.context_kb:
            lines.append(f"   Saved Context KB: {' | '.join(example.context_kb[:4])}")
        if example.database_kb:
            lines.append(f"   Saved Database KB: {' | '.join(example.database_kb[:4])}")
        if example.context_kb_files:
            lines.append(
                "   Context KB Files: "
                + " | ".join(item.get("file_name", "") for item in example.context_kb_files[:3] if item.get("file_name"))
            )
        if example.database_kb_files:
            lines.append(
                "   Database KB Files: "
                + " | ".join(item.get("file_name", "") for item in example.database_kb_files[:3] if item.get("file_name"))
            )
        if example.response_content:
            lines.append(f"   Reviewed Output Summary: {example.response_content[:240]}")
        associated_output_summary = _summarize_associated_outputs(example.associated_outputs)
        if associated_output_summary:
            lines.append(f"   Associated Outputs: {associated_output_summary}")
        if example.approval_notes:
            lines.append(f"   Reviewer Notes: {example.approval_notes}")
    return "\n".join(lines)
