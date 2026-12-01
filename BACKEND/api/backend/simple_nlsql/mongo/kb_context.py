"""Optional KB snippet retrieval for Mongo chat (fail-open).

Never raises into the stream path. Embedding / Qdrant outages return empty
context so MetaKB catalog + planner still answer.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from config.settings import MONGO_KB_CONTEXT_ENABLED, MONGO_KB_CONTEXT_MAX_CHARS

_log = logging.getLogger("simple_nlsql.mongo.kb_context")


@dataclass
class MongoKbContext:
    text: str = ""
    degraded: bool = False
    reason: str = ""
    metric_names: list[str] = field(default_factory=list)
    rule_count: int = 0


def mongo_kb_context_enabled() -> bool:
    return bool(MONGO_KB_CONTEXT_ENABLED)


def _clip(text: str, max_chars: int) -> str:
    cleaned = str(text or "").strip()
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[: max(0, max_chars - 1)].rstrip() + "…"


def _format_metrics(metrics: list[Any]) -> list[str]:
    lines: list[str] = []
    for item in metrics or []:
        name = getattr(item, "metric_name", None) or (item.get("metric_name") if isinstance(item, dict) else "")
        agg = getattr(item, "aggregation", None) or (item.get("aggregation") if isinstance(item, dict) else "")
        table = getattr(item, "table", None) or (item.get("table") if isinstance(item, dict) else "")
        desc = getattr(item, "description", None) or (item.get("description") if isinstance(item, dict) else "")
        if not name and not desc:
            continue
        parts = [p for p in (str(name or "").strip(), str(agg or "").strip(), str(table or "").strip()) if p]
        head = " / ".join(parts) if parts else "metric"
        if desc:
            lines.append(f"- {head}: {desc}")
        else:
            lines.append(f"- {head}")
    return lines


def _format_rules(rules: list[Any]) -> list[str]:
    lines: list[str] = []
    for item in rules or []:
        text = (
            getattr(item, "rule_text", None)
            or getattr(item, "description", None)
            or getattr(item, "embedding_text", None)
            or (item.get("rule_text") if isinstance(item, dict) else None)
            or (item.get("description") if isinstance(item, dict) else None)
            or (item.get("embeddingtext") if isinstance(item, dict) else None)
            or ""
        )
        text = str(text or "").strip()
        if text:
            lines.append(f"- {text}")
    return lines


async def fetch_mongo_kb_context(
    *,
    question: str,
    company_code: str,
    connection_id: int,
    collection_names: list[str] | None = None,
) -> MongoKbContext:
    """Retrieve short metrics/rules for the Mongo planner prompt."""
    if not mongo_kb_context_enabled():
        return MongoKbContext(reason="disabled")
    if not company_code or not connection_id:
        return MongoKbContext(reason="missing_scope")

    try:
        # The KB lives behind `nlsql.agent_core.kb_adapter`, which this package
        # must not import directly (see simple_nlsql/tests/test_import_boundary.py).
        # `services.kb_context_service` is the sanctioned seam: it owns that
        # import and is fail-open.
        from services.kb_context_service import (
            fetch_business_rules_with_status,
            fetch_metrics_with_status,
        )

        tables = [str(t).strip() for t in (collection_names or []) if str(t).strip()]
        # Broaden slightly so metrics tagged to any catalog collection can match.
        search_tables = tables or ["*"]

        metrics, metrics_status = await fetch_metrics_with_status(
            query=question,
            company_code=company_code,
            connection_id=connection_id,
            tables=search_tables,
            top_k=8,
        )
        if metrics_status == "embedding_unavailable":
            return MongoKbContext(degraded=True, reason="embedding_unavailable")
        if metrics_status == "error":
            return MongoKbContext(degraded=True, reason="metrics_error")

        rules, rules_status = await fetch_business_rules_with_status(
            query=question,
            company_code=company_code,
            connection_id=connection_id,
            top_k=6,
        )
        if rules_status == "embedding_unavailable":
            return MongoKbContext(degraded=True, reason="embedding_unavailable")

        if not metrics and not rules and rules_status == "error":
            return MongoKbContext(degraded=True, reason="rules_error")

        metric_lines = _format_metrics(metrics)
        rule_lines = _format_rules(rules)
        sections: list[str] = []
        if metric_lines:
            sections.append("Known metrics:\n" + "\n".join(metric_lines))
        if rule_lines:
            sections.append("Business rules:\n" + "\n".join(rule_lines))
        text = _clip("\n\n".join(sections), MONGO_KB_CONTEXT_MAX_CHARS)
        return MongoKbContext(
            text=text,
            degraded=False,
            metric_names=[
                getattr(m, "metric_name", "") or (m.get("metric_name") if isinstance(m, dict) else "")
                for m in (metrics or [])
            ],
            rule_count=len(rule_lines),
        )
    except Exception as exc:
        _log.warning("mongo kb context failed (fail-open): %s", exc, exc_info=True)
        return MongoKbContext(degraded=True, reason=f"error:{type(exc).__name__}")
