"""
Agent 5 — Metric Extractor

Extracts metric definitions from SOP text and binds them to schema columns.

Execution: Hybrid
  - LLM extracts metric candidates from SOP (gpt-5.4-mini)
  - Deterministic binding validates each metric against Agent 2 column catalog
  - Conflict detection flags metrics with overlapping definitions

Input:
  state["sop"]          — raw SOP text
  state["columns"]      — Agent 2 column catalog
  state["capabilitymap"]["trigger_decisions"]["run_agent5_metrics"]

Output:
  state["metrics"]      — list of universal KB records (one per metric)
"""
from __future__ import annotations
import asyncio

import logging
from typing import Any, Dict, List, Optional, Set

from knowledge_base.models.universal_record import create_universal_record
from knowledge_base.utils.sop_chunker import prepare_sop_chunks, dedup_records

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Prompt
# ---------------------------------------------------------------------------

_METRIC_PROMPT = """\
You are a business intelligence analyst extracting and defining key performance metrics from operational documentation.

SOP Text:
{sop_text}

Pre-Extracted Document Claims:
{claims_summary}

Available schema columns (table.column — datatype):
{column_list}

=== PRIORITY EXTRACTION — EXPLICIT METRIC DEFINITIONS ===
Before inferring any metrics, scan the document for sections that EXPLICITLY define KPIs, metrics,
or aggregations — regardless of what they are called (metrics, kpis, measures, calculations,
aggregations, reporting_fields, or similar).

For EACH explicitly defined metric found:
  - "metric_name": the name or identifier given in the document
  - "table": the primary source table
  - "column": the primary column being aggregated, if specified
  - "aggregation": map the type to COUNT / SUM / AVG / MIN / MAX / RATIO / CUSTOM
  - "formula": if the document provides explicit SQL — copy it VERBATIM. Do NOT rewrite or
    simplify. Exact SQL from the document is always preferred over anything you infer.
  - "business_context": combine any filter conditions AND per-metric rules into one string
    (e.g. "Filter: is_quoted = 'yes'. Rules: Must join oim_jobs. Never use proposals.budget.
    Only when proposal.status is not dead.")
  - "confidence": 0.95

For metrics that require joining additional tables (e.g. "requires_join: oim_jobs"), always
mention those required tables in "business_context".

Emit all explicitly-defined metrics FIRST in the output array.

=== GENERAL METRIC EXTRACTION ===
Your task: Identify ALL measurable business metrics, KPIs, and calculated values that drive business decisions.
Think broadly about what the organization measures, tracks, and optimizes.

Metric categories to explore:
- Volume metrics (counts, totals, quantities)
- Financial metrics (revenue, costs, margins, rates)
- Efficiency metrics (ratios, averages, rates of change)
- Quality metrics (error rates, completion rates, success rates)
- Temporal metrics (duration, frequency, velocity)
- Comparative metrics (growth rates, variance, trends)
- Composite metrics (combinations of multiple measures)
- Business-specific KPIs unique to this domain

For each metric, provide:
- A clear business definition explaining what it measures and why it matters
- The calculation method or aggregation logic
- The source data elements involved
- How null/missing values should be handled
- Your confidence in the metric's importance
- If this metric derives from a Pre-Extracted Document Claim above, list its claim ID in "source_claim_ids": ["clm_..."]
- Populate the governed definition fields below only when the document supports them. Use null
  for an unproven business choice; never infer revenue inclusions, exclusions, grain, currency,
  time basis, or ownership from physical table/column names alone.

Return ONLY a valid JSON array. Each item:
{{
  "metric_name": "descriptive name reflecting business meaning",
  "description": "detailed explanation of what this metric measures and its business significance",
  "table": "source table name or null",
  "column": "source column name or null",
  "aggregation": "one of: SUM, COUNT, AVG, MIN, MAX, RATIO, CUSTOM",
  "formula": "SQL expression or business formula explaining the calculation",
  "null_handling": "one of: COALESCE, IGNORE, STRICT",
  "synonyms": ["approved-equivalent business term"] or null,
  "base_entity": "business entity measured" or null,
  "entity_grain": "what one counted/aggregated record represents" or null,
  "valid_dimensions": ["business dimensions allowed for breakdown"] or null,
  "default_filters": [{{"field": "business field", "operator": "=", "value": "included value"}}] or null,
  "exclusions": [{{"rule": "business exclusion"}}] or null,
  "time_field": "business event date" or null,
  "time_basis": "event time / posting time / payment time / other" or null,
  "currency": "currency code or policy" or null,
  "unit": "reporting unit" or null,
  "duplicate_handling": "deduplication policy" or null,
  "definition_owner": "business owner" or null,
  "validation_cases": [{{"case": "example", "expected": "expected result"}}] or null,
  "business_context": "why this metric matters to the organization",
  "conflict_flag": false,
  "confidence": 0.0,
  "source_claim_ids": ["clm_..."]
}}

Be generous and inclusive. Extract metrics at multiple levels of granularity.
Return [] ONLY if absolutely no metrics can be identified.
No explanation, no markdown, just the JSON array."""

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_VALID_AGGREGATIONS = {"SUM", "COUNT", "AVG", "MIN", "MAX", "RATIO", "CUSTOM"}
_VALID_NULL_HANDLING = {"COALESCE", "IGNORE", "STRICT"}


def _build_column_list(columns: List[Dict[str, Any]]) -> str:
    return "\n".join(
        f"  {c['table']}.{c['column']} ({c['datatype']})"
        for c in columns
    )


def _build_claims_summary(claims: List[Dict[str, Any]]) -> str:
    matching = [c for c in (claims or []) if isinstance(c, dict) and c.get("claim_type") == "metric_definition"]
    if not matching:
        return "  (no document metric claims extracted)"
    lines = []
    for c in matching:
        cid = c.get("claim_id", "")
        ctext = c.get("claim_text") or c.get("name") or str(c)
        excerpt = f" — Excerpt: '{c['source_excerpt']}'" if c.get("source_excerpt") else ""
        lines.append(f"  - [{cid}] (metric_definition): {ctext}{excerpt}")
    return "\n".join(lines)


def _build_table_col_lookup(columns: List[Dict[str, Any]]) -> Dict[str, Set[str]]:
    lookup: Dict[str, Set[str]] = {}
    for c in columns:
        lookup.setdefault(c["table"].lower(), set()).add(c["column"].lower())
    return lookup


def _bind_metric(
    item: Dict[str, Any],
    table_col_lookup: Dict[str, Set[str]],
) -> Dict[str, Any]:
    """Bind metric to a known table.column. Sets bound + column_id."""
    table = (item.get("table") or "").strip().lower()
    column = (item.get("column") or "").strip().lower()

    bound = False
    column_id: Optional[str] = None

    if table and column:
        if table in table_col_lookup and column in table_col_lookup[table]:
            bound = True
            column_id = f"{item['table']}.{item['column']}"

    return {**item, "bound": bound, "column_id": column_id, "unbound": not bound}


def _detect_conflicts(metrics: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Flag metrics that share the same metric_name (case-insensitive).
    Both entries get conflict_flag=True.
    """
    name_counts: Dict[str, int] = {}
    for m in metrics:
        key = (m.get("metric_name") or "").strip().lower()
        name_counts[key] = name_counts.get(key, 0) + 1

    result = []
    for m in metrics:
        key = (m.get("metric_name") or "").strip().lower()
        m["conflict_flag"] = name_counts.get(key, 0) > 1
        result.append(m)
    return result


def _normalize_metric(item: Dict[str, Any], record_index: int) -> Dict[str, Any]:
    """Normalize to universal KB record format."""
    aggregation = item.get("aggregation", "CUSTOM")
    if aggregation not in _VALID_AGGREGATIONS:
        aggregation = "CUSTOM"

    null_handling = item.get("null_handling", "COALESCE")
    if null_handling not in _VALID_NULL_HANDLING:
        null_handling = "COALESCE"

    table = item.get("table") or ""
    column = item.get("column") or ""
    metric_name = item.get("metric_name") or ""
    description = item.get("description") or ""
    bound = item.get("bound", False)
    column_id = item.get("column_id")
    conflict_flag = item.get("conflict_flag", False)
    source_claim_ids = item.get("source_claim_ids") or []
    if not isinstance(source_claim_ids, list):
        source_claim_ids = [source_claim_ids] if source_claim_ids else []

    # Generate embedding text
    embedding_text = f"metric: {metric_name} — {description}"
    if table and column:
        embedding_text = f"{metric_name}: {aggregation}({table}.{column}) — {description}"

    # Structured data (agent-specific business logic)
    structureddata = {
        "metric_name": metric_name,
        "description": description,
        "table": table,
        "column": column,
        "column_id": column_id,
        "aggregation": aggregation,
        "formula": item.get("formula"),
        "null_handling": null_handling,
        "bound": bound,
        "conflict_flag": conflict_flag,
        "business_context": item.get("business_context") or "",
        "source_claim_ids": source_claim_ids,
        "synonyms": item.get("synonyms"),
        "base_entity": item.get("base_entity"),
        "entity_grain": item.get("entity_grain"),
        "valid_dimensions": item.get("valid_dimensions"),
        "default_filters": item.get("default_filters"),
        "exclusions": item.get("exclusions"),
        "time_field": item.get("time_field"),
        "time_basis": item.get("time_basis"),
        "currency": item.get("currency"),
        "unit": item.get("unit"),
        "duplicate_handling": item.get("duplicate_handling"),
        "definition_owner": item.get("definition_owner"),
        "validation_cases": item.get("validation_cases"),
    }

    # Metadata (flat, filterable for Qdrant)
    metadata = {
        "type": "metric",
        "source_agent": "agent5",
        "tables": [table] if table else [],
        "columns": [column] if column else [],
        "table": table,
        "column": column,
        "metric_name": metric_name,
        "aggregation": aggregation,
        "tags": ["metric"],
        "confidence": round(min(max(float(item.get("confidence", 0.5)), 0.0), 1.0), 3),
        "status": "extracted",
    }

    confidence = round(min(max(float(item.get("confidence", 0.5)), 0.0), 1.0), 3)

    # Create universal KB record
    rec = create_universal_record(
        agent_name="agent5",
        record_index=record_index,
        record_type="metric",
        structureddata=structureddata,
        embeddingtext=embedding_text,
        metadata=metadata,
        confidence=confidence,
        reviewrequired=not bound or conflict_flag,  # Flag for review if unbound or conflict
    )
    if source_claim_ids:
        rec["source_claim_ids"] = source_claim_ids
    return rec


# ---------------------------------------------------------------------------
# Agent 5
# ---------------------------------------------------------------------------

async def agent5_metrics(state: dict) -> dict:
    """Extract and bind metric definitions from SOP. Hybrid: LLM + deterministic binding.

    Splits the SOP into fixed-size chunks (140k chars, 5% overlap) and fires
    one parallel LLM call per chunk, each receiving the full column list.
    Results are merged and MD5-deduplicated before binding.
    """
    import asyncio

    capabilitymap = state.get("capabilitymap", {})
    trigger = capabilitymap.get("trigger_decisions", {}).get("run_agent5_metrics", True)
    if not trigger:
        logger.debug("Agent 5: skipped (not triggered by Agent 0)")
        state.setdefault("metrics", [])
        return state

    sop = state.get("sop", "") or ""
    columns = state.get("columns", [])
    claims = state.get("claims", [])
    has_sop = bool(sop.strip()) and len(sop.strip()) >= 50
    doc_claims = [c for c in claims if isinstance(c, dict) and c.get("claim_type") == "metric_definition"]

    if not columns:
        logger.debug("Agent 5: no columns available, skipping")
        state.setdefault("metrics", [])
        return state

    if not has_sop and not doc_claims:
        logger.info(
            "Agent 5: no SOP/claims — running schema-only metric inference columns=%d",
            len(columns),
        )

    table_col_lookup = _build_table_col_lookup(columns)
    col_list = _build_column_list(columns)
    claims_summary = _build_claims_summary(claims)
    from knowledge_base.utils.schema_only import SCHEMA_ONLY_CHUNK
    chunks = prepare_sop_chunks(sop) if has_sop else (
        ["(Extraction based on document claims)"] if doc_claims else [SCHEMA_ONLY_CHUNK]
    )

    # Schema-only metric invention is heavier reasoning → full LLM; SOP path stays lite.
    if has_sop or doc_claims:
        from knowledge_base.utils.llm_provider import get_llm_lite as _get_metric_llm
    else:
        from knowledge_base.utils.llm_provider import get_llm as _get_metric_llm
    from knowledge_base.models.agent_outputs import MetricOutput

    total_chunks = len(chunks)
    done_counter = [0]
    progress_cb = state.get("_progress_callback")

    async def _emit_progress() -> None:
        if not progress_cb:
            return
        done_counter[0] += 1
        try:
            await progress_cb({
                "event": "agent_progress",
                "agent": "agent5",
                "batch_done": done_counter[0],
                "batch_total": total_chunks,
            })
        except Exception:
            logger.debug("Agent 5: progress callback failed", exc_info=True)

    async def _call_chunk(chunk_idx: int, chunk: str) -> List[Dict[str, Any]]:
        try:
            structured_llm = _get_metric_llm().with_structured_output(
                MetricOutput,
                method="function_calling",
            )
            prompt = _METRIC_PROMPT.format(
                sop_text=chunk,
                claims_summary=claims_summary,
                column_list=col_list or "  (no columns available)",
            )
            result = await structured_llm.ainvoke(prompt)
            items = [item.model_dump() for item in result.items]
            logger.debug("Agent 5: chunk %d/%d → %d items", chunk_idx + 1, total_chunks, len(items))
            return items
        except Exception as e:
            logger.warning("Agent 5: chunk %d failed: %s", chunk_idx, e)
            return []
        finally:
            await _emit_progress()

    chunk_results = await asyncio.gather(
        *(_call_chunk(i, c) for i, c in enumerate(chunks))
    )
    all_raw_items: List[Dict[str, Any]] = [
        item for chunk_items in chunk_results for item in chunk_items
    ]

    bound_items: List[Dict[str, Any]] = []
    for item in all_raw_items:
        if not isinstance(item, dict):
            continue
        try:
            bound_items.append(_bind_metric(item, table_col_lookup))
        except Exception as e:
            logger.warning("Agent 5: failed to bind metric: %s — %s", item, e)

    bound_items = _detect_conflicts(bound_items)

    metrics: List[Dict[str, Any]] = []
    for idx, item in enumerate(bound_items):
        try:
            record_counts = state.get("record_counts", {})
            start_idx = record_counts.get("agent5", 0)
            metrics.append(_normalize_metric(item, record_index=start_idx + idx + 1))
        except Exception as e:
            logger.warning("Agent 5: failed to normalize metric: %s — %s", item, e)

    metrics = dedup_records(metrics)

    from knowledge_base.utils.embedding_text import enrich_records_with_llm_embedding_text
    await enrich_records_with_llm_embedding_text(metrics, "metric")

    state["metrics"] = metrics
    logger.debug(
        "Agent 5: extracted %d metrics (%d bound, %d conflicts) across %d SOP chunks",
        len(metrics),
        sum(1 for m in metrics if m["structureddata"]["bound"]),
        sum(1 for m in metrics if m["structureddata"]["conflict_flag"]),
        total_chunks,
    )
    return state
