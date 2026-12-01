"""Schema-only metric inference via full LLM (no SOP required).

When SOP is empty, Agent 5 is skipped. This path uses ``get_llm()`` to propose
bound measure definitions from the live column catalog so analytics_ready can
become true without document metrics.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Sequence

from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)


class _InferredMetricItem(BaseModel):
    metric_name: str = ""
    description: str = ""
    table: str = ""
    column: str = ""
    aggregation: str = "SUM"
    formula: str = ""
    null_handling: str = "COALESCE"
    business_context: str = ""
    synonyms: List[str] = Field(default_factory=list)
    base_entity: str = ""
    entity_grain: str = ""
    valid_dimensions: List[str] = Field(default_factory=list)
    time_field: str = "unspecified"
    time_basis: str = "event time"
    currency: str = "unspecified"
    unit: str = "currency_or_quantity"
    duplicate_handling: str = "count each row once"
    definition_owner: str = "schema_inference"
    inference_source: str = "schema_only_llm"
    confidence: float = 0.55


class _InferredMetricOutput(BaseModel):
    items: List[_InferredMetricItem] = Field(default_factory=list)


_INFER_SYSTEM = """You invent governed analytics metrics from a database schema alone.
There is no SOP. Propose only metrics that bind to real table.column names from the list.
Prefer monetary and quantity measures (SUM/AVG). Skip pure identifier columns.
For each metric fill business definition fields completely:
metric_name, description, table, column, aggregation, formula, null_handling,
business_context, synonyms, base_entity, entity_grain, valid_dimensions,
time_field (best date column on that table or "unspecified"), time_basis,
currency, unit, duplicate_handling, definition_owner="schema_inference".
formula must be a SQL-ish expression using table.column.
Return [] only when no plausible measure columns exist."""


def _column_value(column: Dict[str, Any], *keys: str) -> str:
    """Read a non-empty schema field without depending on one snapshot dialect."""
    for key in keys:
        value = column.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


def _temporal_columns(columns: Sequence[Dict[str, Any]]) -> List[str]:
    """Return temporal columns using physical types, not table-specific names.

    A row count is safe for every table.  A time filter is only safe to attach
    automatically when the table exposes exactly one physical temporal column;
    multiple temporal columns require later semantic resolution.
    """
    temporal: List[str] = []
    for column in columns:
        dtype = _column_value(column, "datatype", "data_type", "type").lower()
        name = _column_value(column, "column", "column_name", "name")
        if name and any(token in dtype for token in ("date", "time", "timestamp")):
            temporal.append(name)
    return temporal


def _metric_table(metric: Dict[str, Any]) -> str:
    """Read a metric's bound table from agent or normalized record shapes."""
    nested = metric.get("structureddata") if isinstance(metric.get("structureddata"), dict) else {}
    return _column_value(
        metric,
        "table",
        "target_table",
    ) or _column_value(nested, "table", "target_table")


def ensure_schema_count_metrics(
    columns: Sequence[Dict[str, Any]],
    *,
    existing_metrics: Sequence[Dict[str, Any]] = (),
) -> List[Dict[str, Any]]:
    """Create conservative baseline row-count metrics for uncovered tables.

    This is intentionally schema- and dialect-agnostic: ``COUNT(*)`` is a
    read-only aggregate and does not assume an ID convention, a product
    vocabulary, or an LLM response.  It gives every table a safe analytical
    starting point while preserving ``unspecified`` when schema evidence cannot
    identify one unambiguous event-time field.
    """
    by_table: Dict[str, List[Dict[str, Any]]] = {}
    display_names: Dict[str, str] = {}
    for column in columns or []:
        if not isinstance(column, dict):
            continue
        table = _column_value(column, "table", "table_name")
        name = _column_value(column, "column", "column_name", "name")
        if not table or not name:
            continue
        key = table.lower()
        by_table.setdefault(key, []).append(column)
        display_names.setdefault(key, table)

    covered_tables = {
        _metric_table(metric).lower()
        for metric in existing_metrics or []
        if isinstance(metric, dict) and _metric_table(metric)
    }
    inferred: List[Dict[str, Any]] = []
    for key, table_columns in by_table.items():
        if key in covered_tables:
            continue
        table = display_names[key]
        temporal = _temporal_columns(table_columns)
        time_field = temporal[0] if len(temporal) == 1 else "unspecified"
        # A metric contract requires an explicit dimension list.  ``record``
        # means only the table grain is known; it does not pretend an unknown
        # date column is safe for time filtering.
        dimensions = ["time"] if time_field != "unspecified" else ["record"]
        inferred.append(_normalize_inferred(_InferredMetricItem(
            metric_name=f"{table}_record_count",
            description=f"Count of rows in {table}.",
            table=table,
            column="",
            aggregation="COUNT",
            formula="COUNT(*)",
            null_handling="IGNORE",
            business_context=(
                f"A schema-derived count of records in {table}; it has no "
                "business inclusion or exclusion policy."
            ),
            synonyms=[f"{table} count", "record count"],
            base_entity=table,
            entity_grain=f"one {table} row",
            valid_dimensions=dimensions,
            time_field=time_field,
            time_basis="event time" if time_field != "unspecified" else "unspecified",
            currency="unspecified",
            unit="records",
            duplicate_handling="count each physical row once",
            definition_owner="schema_inference",
            inference_source="schema_baseline_count",
            confidence=0.8 if time_field != "unspecified" else 0.65,
        ), len(inferred)))
    return inferred


def _normalize_inferred(item: _InferredMetricItem, record_index: int) -> Dict[str, Any]:
    from knowledge_base.models.universal_record import create_universal_record

    table = (item.table or "").strip()
    column = (item.column or "").strip()
    aggregation = (item.aggregation or "SUM").strip().upper() or "SUM"
    if aggregation not in {"SUM", "COUNT", "AVG", "MIN", "MAX", "RATIO", "CUSTOM"}:
        aggregation = "SUM"
    null_handling = (item.null_handling or "COALESCE").strip().upper() or "COALESCE"
    if null_handling not in {"COALESCE", "IGNORE", "STRICT"}:
        null_handling = "COALESCE"
    metric_name = (item.metric_name or f"{column}_total").strip()
    description = (item.description or f"{aggregation} of {table}.{column}").strip()
    formula = (item.formula or f"{aggregation}({table}.{column})").strip()
    synonyms = list(item.synonyms or []) or [metric_name.replace("_", " ")]
    valid_dimensions = list(item.valid_dimensions or []) or ["time"]

    structureddata = {
        "metric_name": metric_name,
        "description": description,
        "table": table,
        "column": column,
        "column_id": f"{table}.{column}" if table and column else None,
        "aggregation": aggregation,
        "formula": formula,
        "formula_sql": formula,
        "null_handling": null_handling,
        "bound": bool(table and column),
        "conflict_flag": False,
        "business_context": item.business_context or description,
        "source_claim_ids": ["schema_inference"],
        "evidence_ids": ["schema_inference"],
        "synonyms": synonyms,
        "base_entity": item.base_entity or table or "record",
        "entity_grain": item.entity_grain or f"one {table} row" if table else "one row",
        "valid_dimensions": valid_dimensions,
        "default_filters": {
            "mode": "none",
            "reason": "schema_inference_no_default_filters",
        },
        "exclusions": {
            "mode": "none",
            "reason": "schema_inference_no_exclusions",
        },
        "time_field": item.time_field or "unspecified",
        "time_basis": item.time_basis or "event time",
        "currency": item.currency or "unspecified",
        "unit": item.unit or "currency_or_quantity",
        "duplicate_handling": item.duplicate_handling or "count each row once",
        "definition_owner": "schema_inference",
        "validation_cases": [
            {"case": "schema_inferred_binding", "expected": f"{aggregation} over {table}.{column}"},
        ],
        "inference_source": item.inference_source or "schema_only_llm",
    }
    embedding_text = f"{metric_name}: {aggregation}({table}.{column}) — {description}"
    metadata = {
        "type": "metric",
        "source_agent": "schema_metric_inference",
        "tables": [table] if table else [],
        "columns": [column] if column else [],
        "table": table,
        "column": column,
        "metric_name": metric_name,
        "aggregation": aggregation,
        "tags": ["metric", "schema_inference"],
        "confidence": round(min(max(float(item.confidence or 0.55), 0.0), 1.0), 3),
        "status": "extracted",
    }
    rec = create_universal_record(
        agent_name="schema_metric_inference",
        record_index=record_index,
        record_type="metric",
        structureddata=structureddata,
        embeddingtext=embedding_text,
        metadata=metadata,
        confidence=metadata["confidence"],
        reviewrequired=False,
    )
    rec["source_claim_ids"] = ["schema_inference"]
    # Flatten fields segments.py / metric_contract expect on the metric dict.
    rec.update({
        "metric_name": metric_name,
        "table": table,
        "column": column,
        "aggregation": aggregation,
        "formula": formula,
        "formula_sql": formula,
        "null_handling": null_handling,
        "business_context": structureddata["business_context"],
        "synonyms": synonyms,
        "base_entity": structureddata["base_entity"],
        "entity_grain": structureddata["entity_grain"],
        "valid_dimensions": valid_dimensions,
        "default_filters": structureddata["default_filters"],
        "exclusions": structureddata["exclusions"],
        "time_field": structureddata["time_field"],
        "time_basis": structureddata["time_basis"],
        "currency": structureddata["currency"],
        "unit": structureddata["unit"],
        "duplicate_handling": structureddata["duplicate_handling"],
        "definition_owner": "schema_inference",
        "validation_cases": structureddata["validation_cases"],
        "evidence_ids": ["schema_inference"],
        "bound": True,
        "column_id": structureddata["column_id"],
        "inference_source": structureddata["inference_source"],
    })
    return rec


async def infer_schema_metrics(
    columns: Sequence[Dict[str, Any]],
    *,
    classified: Optional[Dict[Any, Dict[str, str]]] = None,
) -> List[Dict[str, Any]]:
    """Propose metrics from schema using the full LLM.

    ``classified`` may be the lite-classifier map {(table,col): {kind,reason}}
    to focus the prompt; it is optional.
    """
    col_lines: List[str] = []
    focus_lines: List[str] = []
    for c in columns or []:
        if not isinstance(c, dict):
            continue
        table = str(c.get("table") or c.get("table_name") or "").strip()
        column = str(c.get("column") or c.get("column_name") or c.get("name") or "").strip()
        if not table or not column:
            continue
        dtype = str(c.get("datatype") or c.get("data_type") or "unknown")
        line = f"- {table}.{column} ({dtype})"
        col_lines.append(line)
        if classified:
            meta = classified.get((table.lower(), column.lower())) or classified.get((table, column))
            if isinstance(meta, dict) and str(meta.get("kind") or "").lower() in {"money", "measure", "status"}:
                focus_lines.append(f"{line} [lite_kind={meta.get('kind')}]")

    if not col_lines:
        return []

    try:
        from knowledge_base.utils.llm_provider import get_llm
        llm = get_llm().with_structured_output(_InferredMetricOutput, method="function_calling")
    except Exception:
        logger.warning("[schema_metric_inference] full LLM unavailable", exc_info=True)
        return []

    focus_block = ""
    if focus_lines:
        focus_block = (
            "Lite classifier highlighted these measure/status candidates first:\n"
            + "\n".join(focus_lines[:80])
            + "\n\n"
        )
    user = (
        f"{focus_block}"
        f"Full column catalog:\n" + "\n".join(col_lines[:400]) + "\n\n"
        "Propose schema-inferred metrics bound only to columns above."
    )
    try:
        out = await llm.ainvoke([
            {"role": "system", "content": _INFER_SYSTEM},
            {"role": "user", "content": user},
        ])
    except Exception:
        logger.warning("[schema_metric_inference] LLM call failed", exc_info=True)
        return []

    items = getattr(out, "items", None) or []
    # Bind only to known columns.
    known = {
        (str(c.get("table") or c.get("table_name") or "").strip().lower(),
         str(c.get("column") or c.get("column_name") or c.get("name") or "").strip().lower())
        for c in columns or []
        if isinstance(c, dict)
    }
    metrics: List[Dict[str, Any]] = []
    for idx, item in enumerate(items):
        if not isinstance(item, _InferredMetricItem):
            continue
        key = (item.table.strip().lower(), item.column.strip().lower())
        if key not in known:
            continue
        metrics.append(_normalize_inferred(item, idx))
    logger.info("[schema_metric_inference] inferred_metrics=%d", len(metrics))
    return metrics
