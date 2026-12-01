"""LLM-assisted measure / status column classification (no hardcoded name lists).

Lite model classifies columns; heavier metric definition lives in
``schema_metric_inference`` (full LLM).
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Sequence, Tuple

from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

MEASURE_KIND_MONEY = "money"
MEASURE_KIND_STATUS = "status"
MEASURE_KIND_MEASURE = "measure"
MEASURE_KIND_TEMPORAL = "temporal"
MEASURE_KIND_NONE = "none"

_MEASURE_KINDS = {
    MEASURE_KIND_MONEY,
    MEASURE_KIND_STATUS,
    MEASURE_KIND_MEASURE,
    MEASURE_KIND_TEMPORAL,
}


class _ColumnKindItem(BaseModel):
    table: str = ""
    column: str = ""
    kind: str = MEASURE_KIND_NONE  # money | status | measure | temporal | none
    reason: str = ""


class _ColumnKindBatch(BaseModel):
    items: List[_ColumnKindItem] = Field(default_factory=list)


_CLASSIFY_SYSTEM = """You classify database columns for analytics readiness.
For each column return kind:
- money: monetary / payment / price / freight / fee / revenue / cost amounts
- status: lifecycle / order / workflow status or state fields
- measure: other numeric quantities useful as SUM/AVG/COUNT metrics (qty, score, rate)
- temporal: date/time/timestamp columns useful for time filtering or grouping
- none: ids, foreign keys, names, and flags that are not analytical dimensions

Use table name, column name, and datatype only. Do not invent columns.
Return one item per input column."""


def measure_kind_from_evidence(evidence: Any) -> Optional[str]:
    """Read classification stamped onto entity evidence_json."""
    if not isinstance(evidence, dict):
        return None
    kind = str(evidence.get("schema_measure_kind") or "").strip().lower()
    if kind in _MEASURE_KINDS:
        return kind
    nested = evidence.get("schema_measure_classification")
    if isinstance(nested, dict):
        kind = str(nested.get("kind") or "").strip().lower()
        if kind in _MEASURE_KINDS:
            return kind
    return None


def entity_is_measure_like(entity: Any) -> bool:
    """True when entity evidence was classified as an analytical column."""
    entity_type = getattr(entity, "entity_type", None)
    if entity_type is None and isinstance(entity, dict):
        entity_type = entity.get("entity_type")
    if str(entity_type or "").lower() != "column":
        return False

    evidence = getattr(entity, "evidence_json", None)
    if evidence is None and isinstance(entity, dict):
        evidence = entity.get("evidence_json")
    if isinstance(evidence, str):
        from knowledge_base.governance.utils import safe_json_loads
        evidence = safe_json_loads(evidence, default={}) or {}
    kind = measure_kind_from_evidence(evidence)
    return kind is not None


def stamp_measure_kind(evidence: Dict[str, Any], *, kind: str, reason: str = "") -> Dict[str, Any]:
    out = dict(evidence or {})
    normalized = str(kind or MEASURE_KIND_NONE).strip().lower()
    if normalized not in _MEASURE_KINDS and normalized != MEASURE_KIND_NONE:
        normalized = MEASURE_KIND_NONE
    out["schema_measure_kind"] = normalized if normalized in _MEASURE_KINDS else MEASURE_KIND_NONE
    out["schema_measure_classification"] = {
        "kind": out["schema_measure_kind"],
        "reason": (reason or "").strip(),
        "source": "llm_lite",
    }
    return out


async def classify_measure_columns_lite(
    columns: Sequence[Dict[str, Any]],
    *,
    batch_size: int = 40,
) -> Dict[Tuple[str, str], Dict[str, str]]:
    """Classify columns with get_llm_lite(). Returns {(table, column): {kind, reason}}."""
    rows: List[Dict[str, Any]] = []
    for c in columns or []:
        if not isinstance(c, dict):
            continue
        table = str(c.get("table") or c.get("table_name") or "").strip()
        column = str(c.get("column") or c.get("column_name") or c.get("name") or "").strip()
        if not table or not column:
            continue
        rows.append({
            "table": table,
            "column": column,
            "datatype": str(c.get("datatype") or c.get("data_type") or "unknown"),
        })
    if not rows:
        return {}

    llm = None
    try:
        from knowledge_base.utils.llm_provider import get_llm_lite
        llm = get_llm_lite().with_structured_output(_ColumnKindBatch, method="function_calling")
    except Exception:
        logger.warning(
            "[measure_columns] lite LLM unavailable; using physical-type classification only",
            exc_info=True,
        )

    result: Dict[Tuple[str, str], Dict[str, str]] = {}
    if llm is not None:
        for i in range(0, len(rows), max(1, batch_size)):
            chunk = rows[i : i + batch_size]
            lines = "\n".join(
                f"- {r['table']}.{r['column']} ({r['datatype']})" for r in chunk
            )
            user = f"Classify these columns:\n{lines}"
            try:
                out = await llm.ainvoke([
                    {"role": "system", "content": _CLASSIFY_SYSTEM},
                    {"role": "user", "content": user},
                ])
                items = getattr(out, "items", None) or []
                for item in items:
                    table = str(getattr(item, "table", "") or "").strip()
                    column = str(getattr(item, "column", "") or "").strip()
                    kind = str(getattr(item, "kind", "") or MEASURE_KIND_NONE).strip().lower()
                    reason = str(getattr(item, "reason", "") or "").strip()
                    if not table or not column:
                        continue
                    if kind not in _MEASURE_KINDS:
                        kind = MEASURE_KIND_NONE
                    result[(table.lower(), column.lower())] = {"kind": kind, "reason": reason}
            except Exception:
                logger.warning(
                    "[measure_columns] lite classification batch failed offset=%s",
                    i,
                    exc_info=True,
                )
    # Physical temporal types are schema facts, not inferred business meaning.
    # Keep them even when the Lite LLM is unavailable or omits a batch so a
    # baseline row-count metric can safely expose an unambiguous time field.
    for row in rows:
        dtype = str(row.get("datatype") or "").lower()
        if any(token in dtype for token in ("date", "time", "timestamp")):
            result.setdefault(
                (row["table"].lower(), row["column"].lower()),
                {
                    "kind": MEASURE_KIND_TEMPORAL,
                    "reason": "physical temporal data type",
                },
            )
    return result
