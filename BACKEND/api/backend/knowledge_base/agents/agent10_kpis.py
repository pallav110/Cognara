"""
Agent 10 — KPI Builder

Composes higher-order KPI formulas by combining metric and derived logic records
from Agents 5 and 6. Only runs when valid outputs from both upstream agents exist.

Execution: Hybrid
  - LLM synthesizes KPI formulas from metric + derived logic context (gpt-5.4-mini)
  - Deterministic post-processing: validates column references, NULLIF protection for
    division, dependency resolution against known metric names and logic IDs

Input:
  state["metrics"]        — Agent 5 metric records
  state["derivedlogic"]   — Agent 6 derived logic records
  state["columns"]        — Agent 2 column catalog (for column reference validation)
  state["capabilitymap"]["trigger_decisions"]["run_agent10_kpis"]

Output:
  state["kpis"]           — list of universal KB records (one per KPI)
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any, Dict, List, Optional, Set

from knowledge_base.models.universal_record import create_universal_record
from knowledge_base.utils.sop_chunker import prepare_sop_chunks, dedup_records

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Prompt
# ---------------------------------------------------------------------------

_KPI_PROMPT = """\
You are a strategic business analyst composing comprehensive KPI formulas from extracted metrics and business logic.

SOP Text:
{sop_text}

Pre-Extracted Document Claims:
{claims_summary}

Available Metrics:
{metrics_summary}

Available Derived Logic:
{logic_summary}

Available Schema Columns (table.column):
{column_list}

Your task: Synthesize meaningful KPIs that provide strategic business insights by combining metrics and logic.
Think about what executives and business leaders need to measure, track, and optimize.

KPI composition strategies:

1. METRIC-ONLY KPIs: Create insights from individual metrics or combine metrics from the SAME table
   - Efficiency ratios (output / input)
   - Comparative metrics (metric A vs metric B)
   - Normalized metrics (metric per unit)
   - Examples: avg_ppc_quantity = purchase_order_price_charge_quantity_sum / purchase_order_price_charge_count

2. LOGIC-ONLY KPIs: Apply or reference derived logic independently
   - Status-based KPIs (using classification logic)
   - Conditional KPIs (using business rules)
   - Examples: profit_margin_pct from profit_gpm_margin_percent logic

3. SAME-TABLE COMBINATIONS: Only combine metrics/logic from the SAME table
   - Multi-dimensional analysis within a single entity
   - Examples: aa_ppc metrics with aa_ppc logic

4. CROSS-TABLE REFERENCE KPIs: Reference metrics/logic from different tables as separate components
   - Comparative analysis across entities
   - Portfolio-level metrics
   - Examples: po_vs_scheduled_job_ratio = purchase_order_price_charge_count / scheduled_job_count

5. COMPOSITE KPIs: Combine multiple metrics and logic for holistic insights
   - Balanced scorecards
   - Multi-factor performance indicators
   - Examples: total_quantity_efficiency = (scheduled_job_total_qty + purchase_order_price_charge_quantity_sum) / (scheduled_job_count + purchase_order_price_charge_count)

Return ONLY a valid JSON array. Each item:
{{
  "kpi_name": "descriptive name reflecting business meaning",
  "description": "detailed explanation of what this KPI measures and its strategic importance",
  "formula": "SQL expression or formula (use metric names or logic_ids)",
  "dependencies": ["metric_name or logic_id this KPI depends on"],
  "table_context": "which table(s) this KPI operates on",
  "entity_grain": "what one row represents for this KPI before aggregation",
  "default_filters": [{{"field": "table.column", "rule": "included condition"}}],
  "exclusions": [{{"field": "table.column", "rule": "excluded condition"}}],
  "filters_defined": true,
  "exclusions_defined": true,
  "time_basis": "event field and meaning, or not_time_based",
  "duplicate_handling": "how duplicate rows are prevented, or not_applicable",
  "business_impact": "why this KPI matters to the organization",
  "unresolved_columns": ["any column references not found in schema"],
  "confidence": 0.0,
  "source_claim_ids": ["clm_..."]
}}

Be very generous and comprehensive. Extract KPIs at multiple levels of sophistication.
Include metric-only KPIs, logic-only KPIs, same-table combinations, and cross-table references.
Return [] ONLY if absolutely no KPIs can be formed.
No explanation, no markdown, just the JSON array."""

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _build_claims_summary(claims: List[Dict[str, Any]]) -> str:
    matching = [c for c in (claims or []) if isinstance(c, dict) and c.get("claim_type") in ("kpi_target", "metric_definition")]
    if not matching:
        return "  (no document KPI claims extracted)"
    lines = []
    for c in matching:
        cid = c.get("claim_id", "")
        ctype = c.get("claim_type", "")
        ctext = c.get("claim_text") or c.get("kpi_name") or c.get("name") or str(c)
        excerpt = f" — Excerpt: '{c['source_excerpt']}'" if c.get("source_excerpt") else ""
        lines.append(f"  - [{cid}] ({ctype}): {ctext}{excerpt}")
    return "\n".join(lines)


def _build_metrics_summary(metrics: List[Dict[str, Any]], max_items: int = None) -> str:
    """Build metrics summary with ALL metrics (no limit)."""
    if max_items is None:
        max_items = len(metrics)
    if not metrics:
        return "  (none)"
    lines = []
    for m in metrics[:max_items]:
        # Extract from structureddata if present, else from top level
        if "structureddata" in m:
            sd = m["structureddata"]
            name = sd.get("metric_name") or "?"
            agg = sd.get("aggregation") or ""
            col = sd.get("column_id") or sd.get("column") or ""
            table = sd.get("table") or ""
            desc = sd.get("description") or ""
        else:
            name = m.get("metric_name") or "?"
            agg = m.get("aggregation") or ""
            col = m.get("column_id") or m.get("column") or ""
            table = m.get("table") or ""
            desc = m.get("description") or ""
        lines.append(f"  {name}: {agg}({col}) [{table}] — {desc}")
    return "\n".join(lines)


def _build_logic_summary(derivedlogic: List[Dict[str, Any]], max_items: int = None) -> str:
    """Build logic summary with ALL logic (no limit)."""
    if max_items is None:
        max_items = len(derivedlogic)
    if not derivedlogic:
        return "  (none)"
    lines = []
    for d in derivedlogic[:max_items]:
        # Extract from structureddata if present, else from top level
        if "structureddata" in d:
            sd = d["structureddata"]
            lid = sd.get("logic_id") or "?"
            desc = sd.get("description") or ""
            sql = sd.get("sql_case_when") or ""
        else:
            lid = d.get("logic_id") or "?"
            desc = d.get("description") or ""
            sql = d.get("sql_case_when") or ""
        snippet = sql[:60] if sql else ""
        lines.append(f"  {lid}: {desc}" + (f" | {snippet}..." if snippet else ""))
    return "\n".join(lines)


def _build_column_list(columns: List[Dict[str, Any]], max_cols: int = None) -> str:
    """Build column list with ALL columns (no limit)."""
    if max_cols is None:
        max_cols = len(columns)
    return "\n".join(f"  {c['table']}.{c['column']} ({c['datatype']})" for c in columns[:max_cols])


def _build_known_metric_names(metrics: List[Dict[str, Any]]) -> Set[str]:
    """Extract metric names from KB records or raw dicts."""
    names = set()
    for m in metrics:
        if "structureddata" in m:
            name = m["structureddata"].get("metric_name", "").strip().lower()
        else:
            name = m.get("metric_name", "").strip().lower()
        if name:
            names.add(name)
    return names


def _build_known_logic_ids(derivedlogic: List[Dict[str, Any]]) -> Set[str]:
    """Extract logic IDs from KB records or raw dicts."""
    ids = set()
    for d in derivedlogic:
        if "structureddata" in d:
            lid = d["structureddata"].get("logic_id", "").strip().lower()
        else:
            lid = d.get("logic_id", "").strip().lower()
        if lid:
            ids.add(lid)
    return ids


def _build_column_id_set(columns: List[Dict[str, Any]]) -> Set[str]:
    res = set()
    for c in (columns or []):
        if not isinstance(c, dict):
            continue
        cid = c.get("column_id") or (f"{c.get('table')}.{c.get('column')}" if c.get("table") and c.get("column") else None)
        if cid:
            res.add(cid)
    return res


def _validate_dependencies(
    deps: List[str],
    known_metrics: Set[str],
    known_logic: Set[str],
) -> tuple[List[str], List[str]]:
    """Split dependencies into resolved and unresolved."""
    resolved, unresolved = [], []
    for dep in deps:
        key = dep.strip().lower()
        if key in known_metrics or key in known_logic:
            resolved.append(dep)
        else:
            unresolved.append(dep)
    return resolved, unresolved


def _apply_nullif_protection(formula: Optional[str]) -> Optional[str]:
    """
    Wrap division denominator with NULLIF to prevent divide-by-zero.
    Only applied to simple two-operand division (numerator / denominator) where both
    sides are bare identifiers. Complex expressions are returned unchanged to avoid
    operator-precedence ambiguity.
    """
    if not formula:
        return formula

    simple_div = re.fullmatch(
        r"\s*([A-Za-z_][A-Za-z0-9_.]*)\s*/\s*([A-Za-z_][A-Za-z0-9_.]*)\s*",
        formula,
    )
    if simple_div:
        num = simple_div.group(1).strip()
        denom = simple_div.group(2).strip()
        if not denom.upper().startswith("NULLIF"):
            return f"{num} / NULLIF({denom}, 0)"
    elif "/" in formula:
        logger.debug("Agent 10: complex formula skipped for NULLIF injection: %s", formula)
    return formula


def _normalize_kpi(
    item: Dict[str, Any],
    known_metrics: Set[str],
    known_logic: Set[str],
    column_id_set: Set[str],
    record_index: int,
) -> Dict[str, Any]:
    """Validate dependencies, protect formula, normalize to universal KB record format."""
    kpi_name = (item.get("kpi_name") or "unnamed_kpi").strip()
    description = item.get("description") or ""
    formula = item.get("formula") or None
    table_context = item.get("table_context") or "unknown"
    source_claim_ids = item.get("source_claim_ids") or []
    if not isinstance(source_claim_ids, list):
        source_claim_ids = [source_claim_ids] if source_claim_ids else []

    # Apply NULLIF protection to division operations
    formula = _apply_nullif_protection(formula)

    deps = item.get("dependencies") or []
    if not isinstance(deps, list):
        deps = []

    resolved_deps, unresolved_deps = _validate_dependencies(deps, known_metrics, known_logic)

    # Validate unresolved_columns from LLM
    llm_unresolved = item.get("unresolved_columns") or []
    if not isinstance(llm_unresolved, list):
        llm_unresolved = []
    # Also check any table.column refs in formula against schema
    formula_col_refs = re.findall(r"\b([a-z_]+\.[a-z_]+)\b", (formula or "").lower())
    extra_unresolved = [r for r in formula_col_refs if r not in {c.lower() for c in column_id_set}]
    all_unresolved = list(set(llm_unresolved + extra_unresolved))

    has_unresolved = bool(all_unresolved) or bool(unresolved_deps)
    flagged = has_unresolved or not formula

    # Generate embedding text
    embedding_text = f"KPI: {kpi_name} — {description}"
    if formula:
        embedding_text += f" | formula: {formula[:120]}"
    if table_context != "unknown":
        embedding_text += f" | table: {table_context}"

    # Structured data (agent-specific business logic)
    structureddata = {
        "kpi_name": kpi_name,
        "description": description,
        "formula": formula,
        "table_context": table_context,
        "dependencies": resolved_deps,
        "unresolved_dependencies": unresolved_deps,
        "unresolved_columns": all_unresolved,
        "has_unresolved": has_unresolved,
        "entity_grain": item.get("entity_grain") or "",
        "default_filters": item.get("default_filters") or [],
        "exclusions": item.get("exclusions") or [],
        "filters_defined": bool(item.get("filters_defined")),
        "exclusions_defined": bool(item.get("exclusions_defined")),
        "time_basis": item.get("time_basis") or "",
        "duplicate_handling": item.get("duplicate_handling") or "",
        "source_claim_ids": source_claim_ids,
    }

    # Metadata (flat, filterable for Qdrant)
    metadata = {
        "type": "kpi",
        "source_agent": "agent10",
        "kpi_name": kpi_name,
        "tables": [table_context] if table_context else [],
        "columns": resolved_deps,
        "table_context": table_context,
        "dependencies": resolved_deps,
        "entity_grain": item.get("entity_grain") or "",
        "default_filters": item.get("default_filters") or [],
        "exclusions": item.get("exclusions") or [],
        "time_basis": item.get("time_basis") or "",
        "duplicate_handling": item.get("duplicate_handling") or "",
        "tags": ["kpi"],
        "confidence": round(min(max(float(item.get("confidence", 0.5)), 0.0), 1.0), 3),
        "status": "extracted",
    }

    confidence = round(min(max(float(item.get("confidence", 0.5)), 0.0), 1.0), 3)

    # Create universal KB record
    rec = create_universal_record(
        agent_name="agent10",
        record_index=record_index,
        record_type="kpi",
        structureddata=structureddata,
        embeddingtext=embedding_text,
        metadata=metadata,
        confidence=confidence,
        reviewrequired=flagged,  # Flag for review if unresolved deps/columns or no formula
    )
    if source_claim_ids:
        rec["source_claim_ids"] = source_claim_ids
    return rec


# ---------------------------------------------------------------------------
# Agent 10
# ---------------------------------------------------------------------------

async def agent10_kpis(state: dict) -> dict:
    """Compose KPI formulas from Agent 5 metrics and Agent 6 derived logic. Hybrid."""
    capabilitymap = state.get("capabilitymap", {})
    trigger = capabilitymap.get("trigger_decisions", {}).get("run_agent10_kpis", True)
    if not trigger:
        logger.debug("Agent 10: skipped (not triggered by Agent 0)")
        state.setdefault("kpis", [])
        return state

    sop = state.get("sop", "") or ""
    metrics = state.get("metrics", [])
    derivedlogic = state.get("derivedlogic", [])
    columns = state.get("columns", [])
    claims = state.get("claims", [])
    doc_claims = [c for c in claims if isinstance(c, dict) and c.get("claim_type") in ("kpi_target", "metric_definition")]

    logger.info(f"Agent 10: Starting with {len(metrics)} metrics, {len(derivedlogic)} derived logic, {len(doc_claims)} doc claims, {len(columns)} columns")

    if not metrics and not derivedlogic and not doc_claims:
        logger.debug("Agent 10: no metrics, derived logic, or document claims available, skipping")
        state.setdefault("kpis", [])
        return state

    known_metrics = _build_known_metric_names(metrics)
    known_logic = _build_known_logic_ids(derivedlogic)
    column_id_set = _build_column_id_set(columns)

    metrics_summary = _build_metrics_summary(metrics)
    logic_summary = _build_logic_summary(derivedlogic)
    claims_summary = _build_claims_summary(claims)
    col_list = _build_column_list(columns)
    chunks = prepare_sop_chunks(sop) if sop.strip() else [
        "(No SOP provided. Compose KPIs from the available metrics, derived logic, "
        "and schema columns only. Bind formulas to real metric/logic/column names.)"
    ]

    from knowledge_base.utils.llm_provider import get_llm_lite
    from knowledge_base.models.agent_outputs import KPIsOutput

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
                "agent": "agent10",
                "batch_done": done_counter[0],
                "batch_total": total_chunks,
            })
        except Exception:
            logger.debug("Agent 10: progress callback failed", exc_info=True)

    async def _call_chunk(chunk_idx: int, chunk: str) -> List[Dict[str, Any]]:
        try:
            structured_llm = get_llm_lite().with_structured_output(
                KPIsOutput,
                method="function_calling",
            )
            prompt = _KPI_PROMPT.format(
                sop_text=chunk,
                claims_summary=claims_summary,
                metrics_summary=metrics_summary,
                logic_summary=logic_summary,
                column_list=col_list or "  (no columns available)",
            )
            result = await structured_llm.ainvoke(prompt)
            items = [item.model_dump() for item in result.items]
            logger.debug("Agent 10: chunk %d/%d → %d KPI items", chunk_idx + 1, total_chunks, len(items))
            return items
        except Exception as e:
            logger.warning("Agent 10: chunk %d failed: %s", chunk_idx, e)
            return []
        finally:
            await _emit_progress()

    chunk_results = await asyncio.gather(
        *(_call_chunk(i, c) for i, c in enumerate(chunks))
    )
    all_raw_items: List[Dict[str, Any]] = [
        item for chunk_items in chunk_results for item in chunk_items
    ]

    kpis: List[Dict[str, Any]] = []
    for idx, item in enumerate(all_raw_items):
        if not isinstance(item, dict):
            continue
        try:
            record_counts = state.get("record_counts", {})
            start_idx = record_counts.get("agent10", 0)
            kpis.append(_normalize_kpi(item, known_metrics, known_logic, column_id_set, record_index=start_idx + idx + 1))
        except Exception as e:
            logger.warning("Agent 10: failed to process KPI: %s — %s", item, e)

    kpis = dedup_records(kpis)

    from knowledge_base.utils.embedding_text import enrich_records_with_llm_embedding_text
    await enrich_records_with_llm_embedding_text(kpis, "kpi")

    state["kpis"] = kpis
    logger.debug(
        "Agent 10: composed %d KPIs (%d flagged for review) across %d SOP chunks",
        len(kpis),
        sum(1 for k in kpis if k.get("reviewrequired", False)),
        total_chunks,
    )
    return state
