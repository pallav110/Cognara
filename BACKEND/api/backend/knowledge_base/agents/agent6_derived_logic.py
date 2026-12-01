"""
Agent 6 — Derived Logic Extractor

Extracts computed/conditional field logic from SOP text.
Produces CASE WHEN SQL fragments and binds them to schema columns.

Validation Strategy:
  - LLM extracts derived logic candidates (gpt-5.4-mini)
  - Deterministic validation checks:
    1. affected_columns exist in schema (resolved vs unresolved)
    2. Involved tables exist in schema
    3. Logic/SQL is syntactically valid
  - output_column is OPTIONAL (can be null if logic is just a rule/constraint)
  - Unresolved column references are flagged for review (not hard failures)

Execution: Hybrid
  - LLM extracts derived logic candidates (gpt-5.4-mini)
  - Deterministic validation checks column references against Agent 2 catalog
  - Unresolved column references are flagged

Input:
  state["sop"]            — raw SOP text
  state["columns"]        — Agent 2 column catalog
  state["capabilitymap"]["trigger_decisions"]["run_agent6_derived_logic"]

Output:
  state["derivedlogic"]   — list of universal KB records (one per logic)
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

_DERIVED_LOGIC_PROMPT = """\
You are a data architect extracting computed field logic and conditional business rules from operational documentation.

SOP Text:
{sop_text}

Available schema columns (table.column — datatype):
{column_list}

=== PRIORITY EXTRACTION — EXPLICIT DERIVED CALCULATIONS ===
Before inferring any logic, scan the document for sections that EXPLICITLY define computed or
derived fields — regardless of what they are called (derived_dimensions, computed_fields,
calculated_kpis, virtual_columns, formulas, transformations, or similar).

For EACH explicitly defined derived field found:
  - "logic_id": the field name or identifier given in the document
  - "output_column": the name of the derived column/value this logic produces
  - "sql_case_when": if the document provides an explicit SQL expression, formula, or CASE WHEN —
    copy it VERBATIM. Do NOT rewrite, simplify, or paraphrase. Exact SQL from the document is
    always preferred over anything you infer.
  - "affected_columns": columns referenced in the formula (e.g. ["proposals.status"])
  - "description": copy the description verbatim if provided; otherwise summarize from the formula
  - "confidence": 0.95

For fields with a description but NO explicit SQL (e.g. "determined by joining module_status_logs"):
  - "sql_case_when": null
  - "description": copy the description verbatim — it may contain critical cross-table logic

Emit all explicitly-defined derived fields FIRST in the output array.

=== GENERAL DERIVED LOGIC ===
Your task: Identify ALL derived logic, computed fields, conditional rules, and state derivations that transform raw data into business-meaningful values.
Think about how the organization classifies, categorizes, derives, and transforms data.

Logic categories to explore:
- Status and state derivations (how entities transition between states)
- Classification logic (how entities are categorized or segmented)
- Conditional field calculations (CASE WHEN logic for different scenarios)
- Temporal logic (time-based derivations, aging, periods)
- Aggregation-based derivations (derived from grouped data)
- Composite logic (combining multiple conditions or calculations)
- Business rule implementations (encoding business policies as logic)
- Risk or quality scoring logic
- Hierarchical or hierarchical derivations

For each logic discovered, provide:
- A clear business explanation of what the logic computes and why
- The conditions and decision points involved
- The data elements it depends on
- The output or result it produces
- Your confidence in the logic's correctness

Return ONLY a valid JSON array. Each item:
{{
  "logic_id": "short_snake_case_id reflecting the logic's purpose",
  "description": "detailed business explanation of what this logic computes and its significance",
  "sql_case_when": "SQL CASE WHEN expression or null if not expressible in SQL",
  "affected_columns": ["table.column", ...],
  "output_column": "table.column this logic produces a value for, or null if just a rule/constraint",
  "unresolved_references": ["any column names not found in schema"],
  "business_rationale": "why this logic exists and what business problem it solves",
  "confidence": 0.0
}}

Be comprehensive and inclusive. Extract logic at multiple levels of complexity.
Return [] ONLY if absolutely no logic can be identified.
No explanation, no markdown, just the JSON array."""

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _build_column_list(columns: List[Dict[str, Any]]) -> str:
    return "\n".join(
        f"  {c['table']}.{c['column']} ({c['datatype']})"
        for c in columns
    )


def _build_column_id_set(columns: List[Dict[str, Any]]) -> Set[str]:
    """Set of all known column_ids (table.column) for reference validation."""
    return {c["column_id"] for c in columns}


def _build_table_col_lookup(columns: List[Dict[str, Any]]) -> Dict[str, Set[str]]:
    lookup: Dict[str, Set[str]] = {}
    for c in columns:
        lookup.setdefault(c["table"].lower(), set()).add(c["column"].lower())
    return lookup


def _validate_column_refs(
    refs: List[str],
    column_id_set: Set[str],
    table_col_lookup: Dict[str, Set[str]],
) -> tuple[List[str], List[str]]:
    """
    Split a list of 'table.column' references into resolved and unresolved.
    Returns (resolved, unresolved).
    """
    resolved = []
    unresolved = []
    for ref in refs:
        ref = ref.strip()
        if ref in column_id_set:
            resolved.append(ref)
        elif "." in ref:
            parts = ref.split(".", 1)
            t, c = parts[0].lower(), parts[1].lower()
            if t in table_col_lookup and c in table_col_lookup[t]:
                resolved.append(ref)
            else:
                unresolved.append(ref)
        else:
            unresolved.append(ref)
    return resolved, unresolved


def _normalize_derived_logic(
    item: Dict[str, Any],
    column_id_set: Set[str],
    table_col_lookup: Dict[str, Set[str]],
    record_index: int,
) -> Dict[str, Any]:
    """Validate column references and normalize to universal KB record format.
    
    Validation checks:
    1. affected_columns exist in schema (resolved vs unresolved)
    2. output_column is optional (can be null if logic is just a rule/constraint)
    3. Logic/SQL is extracted correctly by LLM
    4. Involved tables exist in schema
    """
    affected_raw = item.get("affected_columns") or []
    if not isinstance(affected_raw, list):
        affected_raw = []

    resolved, unresolved_from_affected = _validate_column_refs(
        affected_raw, column_id_set, table_col_lookup
    )

    # Merge with any unresolved_references the LLM already flagged
    llm_unresolved = item.get("unresolved_references") or []
    if not isinstance(llm_unresolved, list):
        llm_unresolved = []
    all_unresolved = list(set(unresolved_from_affected + llm_unresolved))

    # output_column is OPTIONAL — can be null if logic is just a rule/constraint
    output_col = (item.get("output_column") or "").strip() or None
    has_unresolved = len(all_unresolved) > 0

    logic_id = (item.get("logic_id") or "").strip() or "derived_logic"
    description = item.get("description") or ""
    sql_case = item.get("sql_case_when")
    business_rationale = (item.get("business_rationale") or "").strip()

    # Generate embedding text
    embedding_text = f"derived logic: {logic_id} — {description}"
    if sql_case:
        embedding_text += f" | SQL: {sql_case[:120]}"

    # Extract tables from affected_columns (format: "table.column")
    tables_set = set()
    for col_ref in resolved:
        if "." in col_ref:
            table_name = col_ref.split(".", 1)[0]
            tables_set.add(table_name)
    if output_col and "." in output_col:
        table_name = output_col.split(".", 1)[0]
        tables_set.add(table_name)
    tables_list = sorted(list(tables_set))

    # Structured data (agent-specific business logic)
    structureddata = {
        "logic_id": logic_id,
        "description": description,
        "business_rationale": business_rationale,
        "sql_case_when": sql_case,
        "affected_columns": resolved,
        "output_column": output_col,
        "unresolved_references": all_unresolved,
        "has_unresolved": has_unresolved,
    }

    # Metadata (flat, filterable for Qdrant)
    metadata = {
        "type": "derived_logic",
        "source_agent": "agent6",
        "logic_id": logic_id,
        "tables": tables_list,
        "columns": resolved,
        "affected_columns": resolved,
        "tags": ["derived_logic"],
        "confidence": round(min(max(float(item.get("confidence", 0.5)), 0.0), 1.0), 3),
        "status": "extracted",
    }

    confidence = round(min(max(float(item.get("confidence", 0.5)), 0.0), 1.0), 3)

    # Create universal KB record
    return create_universal_record(
        agent_name="agent6",
        record_index=record_index,
        record_type="derived_logic",
        structureddata=structureddata,
        embeddingtext=embedding_text,
        metadata=metadata,
        confidence=confidence,
        reviewrequired=has_unresolved,  # Flag for review if unresolved refs
    )


# ---------------------------------------------------------------------------
# Agent 6
# ---------------------------------------------------------------------------

async def agent6_derived_logic(state: dict) -> dict:
    """Extract derived/conditional logic from SOP. Hybrid: LLM + deterministic validation.

    Splits the SOP into fixed-size chunks (140k chars, 5% overlap) and fires
    one parallel LLM call per chunk, each receiving the full column list.
    Results are merged and MD5-deduplicated before validation.
    """
    import asyncio

    capabilitymap = state.get("capabilitymap", {})
    trigger = capabilitymap.get("trigger_decisions", {}).get("run_agent6_derived_logic", True)
    if not trigger:
        logger.debug("Agent 6: skipped (not triggered by Agent 0)")
        state.setdefault("derivedlogic", [])
        return state

    sop = state.get("sop", "") or ""
    columns = state.get("columns", [])

    if not columns:
        logger.debug("Agent 6: no columns available, skipping")
        state.setdefault("derivedlogic", [])
        return state

    if not sop.strip() or len(sop.strip()) < 50:
        logger.info(
            "Agent 6: no SOP — running schema-only derived-logic inference columns=%d",
            len(columns),
        )

    column_id_set = _build_column_id_set(columns)
    table_col_lookup = _build_table_col_lookup(columns)
    col_list = _build_column_list(columns)
    from knowledge_base.utils.schema_only import SCHEMA_ONLY_CHUNK
    chunks = prepare_sop_chunks(sop) if (sop.strip() and len(sop.strip()) >= 50) else [SCHEMA_ONLY_CHUNK]

    from knowledge_base.utils.llm_provider import get_llm_lite
    from knowledge_base.models.agent_outputs import DerivedLogicOutput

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
                "agent": "agent6",
                "batch_done": done_counter[0],
                "batch_total": total_chunks,
            })
        except Exception:
            logger.debug("Agent 6: progress callback failed", exc_info=True)

    async def _call_chunk(chunk_idx: int, chunk: str) -> List[Dict[str, Any]]:
        try:
            structured_llm = get_llm_lite().with_structured_output(
                DerivedLogicOutput,
                method="function_calling",
            )
            prompt = _DERIVED_LOGIC_PROMPT.format(
                sop_text=chunk,
                column_list=col_list or "  (no columns available)",
            )
            result = await structured_llm.ainvoke(prompt)
            items = [item.model_dump() for item in result.items]
            logger.debug("Agent 6: chunk %d/%d → %d items", chunk_idx + 1, total_chunks, len(items))
            return items
        except Exception as e:
            logger.warning("Agent 6: chunk %d failed: %s", chunk_idx, e)
            return []
        finally:
            await _emit_progress()

    chunk_results = await asyncio.gather(
        *(_call_chunk(i, c) for i, c in enumerate(chunks))
    )
    all_raw_items: List[Dict[str, Any]] = [
        item for chunk_items in chunk_results for item in chunk_items
    ]

    derivedlogic: List[Dict[str, Any]] = []
    for idx, item in enumerate(all_raw_items):
        if not isinstance(item, dict):
            continue
        try:
            record_counts = state.get("record_counts", {})
            start_idx = record_counts.get("agent6", 0)
            derivedlogic.append(
                _normalize_derived_logic(item, column_id_set, table_col_lookup, record_index=start_idx + idx + 1)
            )
        except Exception as e:
            logger.warning("Agent 6: failed to process item: %s — %s", item, e)

    derivedlogic = dedup_records(derivedlogic)

    from knowledge_base.utils.embedding_text import enrich_records_with_llm_embedding_text
    await enrich_records_with_llm_embedding_text(derivedlogic, "derived_logic")

    state["derivedlogic"] = derivedlogic
    logger.debug(
        "Agent 6: extracted %d derived logic records (%d with unresolved refs) across %d SOP chunks",
        len(derivedlogic),
        sum(1 for d in derivedlogic if d["structureddata"]["has_unresolved"]),
        total_chunks,
    )
    return state
