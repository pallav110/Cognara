"""
Agent 9 — Flow Extractor

Extracts ordered process flows — stages, transitions, terminal states,
and schema column hints for each stage.

Execution: LLM-assisted — two modes depending on SOP availability:
  - SOP mode (has_sop=True):  LLM extracts flows from SOP chunks + column catalog
  - DDL-only mode (has_sop=False): LLM infers flows from status/state column patterns alone
  Deterministic post-processing: validates stage ordering, binds column hints to schema.
  Stages with no schema binding are kept but flagged for review.

Input:
  state["sop"]     — raw SOP text (may be empty)
  state["columns"] — Agent 2 column catalog (from DDL)

Output:
  state["flows"]   — list of universal KB records (one per flow)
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

_FLOW_PROMPT = """\
You are a process analyst extracting business workflows and process flows from operational documentation.

SOP Text:
{sop_text}

Pre-Extracted Document Claims:
{claims_summary}

Available schema columns for reference (table.column):
{column_list}

Your task: Identify ALL distinct business processes, workflows, and state machines described in the documentation.
Think about how entities move through different states, stages, and conditions over time.

Flow categories to explore:
- Order-to-cash flows (sales, fulfillment, payment)
- Procurement flows (requisition, approval, receipt, payment)
- Approval workflows (multi-level approvals, escalations)
- Status transitions (entity lifecycle, state machines)
- Temporal flows (time-based progressions, aging)
- Conditional flows (branching based on conditions)
- Parallel flows (concurrent processes)
- Exception handling flows (error recovery, escalation)

For each flow discovered, provide:
- A clear business description of what the flow represents
- The ordered stages or steps in the flow
- The terminal states (final outcomes)
- The data elements that track progress through the flow
- Your confidence in the flow's completeness
- If this flow derives from a Pre-Extracted Document Claim above, list its claim ID in "source_claim_ids": ["clm_..."]

Return ONLY a valid JSON array. Each item represents one complete flow:
{{
  "flow_name": "descriptive name reflecting the business process",
  "description": "detailed explanation of what this flow represents and its business significance",
  "stages": [
    {{
      "order": 1,
      "name": "stage name",
      "description": "what happens at this stage and why it matters",
      "is_terminal": false,
      "column_hint": "table.column that tracks this stage, or null"
    }}
  ],
  "terminal_states": ["APPROVED", "REJECTED"],
  "primary_table": "main table this flow operates on, or null",
  "status_column": "table.column that holds the current stage value, or null",
  "business_context": "why this flow exists and what business process it represents",
  "confidence": 0.0,
  "source_claim_ids": ["clm_..."]
}}

Be comprehensive and inclusive. Extract flows at multiple levels of granularity.
Return [] ONLY if absolutely no flows can be identified.
No explanation, no markdown, just the JSON array."""

_FLOW_PROMPT_DDL_ONLY = """\
You are a process analyst extracting business workflows from database schema structure.

No SOP or business documentation is available.
Infer process flows ONLY from the database schema column names and patterns below.

Available schema columns (table.column — datatype):
{column_list}

Focus on:
- Status/state columns: status, state, stage, phase, step, workflow_status,
  approval_status, order_status, payment_status, request_status, ticket_status
- Temporal progressions that imply lifecycle stages:
  created_at, submitted_at, approved_at, completed_at, closed_at, cancelled_at
- Tables with clear lifecycle semantics: orders, invoices, requests, approvals,
  tickets, claims, leaves, payments, shipments, tasks, incidents

For each flow inferred, provide ordered stages derived from column naming patterns.
Use temporal column names (submitted_at → Submitted, approved_at → Approved) to
order stages when no explicit status column exists.

Return ONLY a valid JSON array. Each item represents one complete inferred flow:
{{
  "flow_name": "descriptive process name reflecting the table and status column",
  "description": "flow inferred from schema column naming patterns",
  "stages": [
    {{
      "order": 1,
      "name": "stage name inferred from column value or temporal column",
      "description": "what this stage represents",
      "is_terminal": false,
      "column_hint": "table.column that tracks this stage, or null"
    }}
  ],
  "terminal_states": [],
  "primary_table": "main table this flow operates on, or null",
  "status_column": "table.column holding the current stage value, or null",
  "business_context": "why this flow exists based on table and column naming",
  "confidence": 0.0,
  "source_claim_ids": []
}}

Return [] ONLY if absolutely no status/state/lifecycle columns exist in the schema.
Physical names and timestamp columns do not prove terminal states. In DDL-only
mode, always return an empty terminal_states list; terminal meaning requires
documented source evidence or a later business decision.
No explanation, no markdown, just the JSON array."""

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _build_column_list(columns: List[Dict[str, Any]]) -> str:
    # Prioritise status/temporal columns — most relevant for flow tracking
    status_cols = [c for c in columns if c.get("is_temporal") or "status" in c["column"].lower()]
    other_cols = [c for c in columns if c not in status_cols]
    ordered = status_cols + other_cols
    return "\n".join(f"  {c['table']}.{c['column']} ({c['datatype']})" for c in ordered)


def _build_claims_summary(claims: List[Dict[str, Any]]) -> str:
    matching = [c for c in (claims or []) if isinstance(c, dict) and c.get("claim_type") == "flow_state"]
    if not matching:
        return "  (no document flow claims extracted)"
    lines = []
    for c in matching:
        cid = c.get("claim_id", "")
        ctext = c.get("claim_text") or c.get("process_name") or str(c)
        excerpt = f" — Excerpt: '{c['source_excerpt']}'" if c.get("source_excerpt") else ""
        lines.append(f"  - [{cid}] (flow_state): {ctext}{excerpt}")
    return "\n".join(lines)


def _build_column_id_set(columns: List[Dict[str, Any]]) -> Set[str]:
    return {c["column_id"] for c in columns}


def _build_known_tables(columns: List[Dict[str, Any]]) -> Set[str]:
    return {c["table"].lower() for c in columns}


def _validate_column_hint(hint: Optional[str], column_id_set: Set[str]) -> Optional[str]:
    """Return hint if it exists in schema, else None."""
    if not hint:
        return None
    return hint if hint in column_id_set else None


def _normalize_stages(
    stages: Any,
    column_id_set: Set[str],
) -> List[Dict[str, Any]]:
    """Normalize and validate stage list. Ensures ordering is sequential."""
    if not isinstance(stages, list):
        return []

    normalized = []
    for i, stage in enumerate(stages):
        if not isinstance(stage, dict):
            continue
        col_hint = _validate_column_hint(stage.get("column_hint"), column_id_set)
        normalized.append({
            "order": stage.get("order", i + 1),
            "name": (stage.get("name") or f"stage_{i+1}").strip(),
            "description": stage.get("description") or "",
            "is_terminal": bool(stage.get("is_terminal", False)),
            "column_hint": col_hint,
            "column_hint_bound": col_hint is not None,
        })

    # Sort by order field to enforce deterministic ordering
    normalized.sort(key=lambda s: s["order"])
    return normalized


def _normalize_flow(
    item: Dict[str, Any],
    column_id_set: Set[str],
    known_tables: Set[str],
    record_index: int,
) -> Dict[str, Any]:
    """Normalize a single flow to universal KB record format."""
    flow_name = (item.get("flow_name") or "unnamed_flow").strip()
    description = item.get("description") or ""
    business_context = (item.get("business_context") or "").strip() or None
    source_claim_ids = item.get("source_claim_ids") or []
    if not isinstance(source_claim_ids, list):
        source_claim_ids = [source_claim_ids] if source_claim_ids else []

    stages = _normalize_stages(item.get("stages") or [], column_id_set)

    terminal_states = item.get("terminal_states") or []
    if not isinstance(terminal_states, list):
        terminal_states = []
    terminal_states = [str(t).strip().upper() for t in terminal_states if t]

    primary_table = (item.get("primary_table") or "").strip().lower()
    primary_table_bound = primary_table in known_tables if primary_table else False

    status_column = _validate_column_hint(item.get("status_column"), column_id_set)

    bound_stages = sum(1 for s in stages if s["column_hint_bound"])
    has_schema_binding = primary_table_bound or status_column is not None or bound_stages > 0

    # Flag for review if no schema binding at all, or stages are empty
    flagged = not has_schema_binding or len(stages) == 0

    # Generate embedding text
    embedding_text = f"process flow: {flow_name} — {description}"
    if stages:
        stage_names = " -> ".join(s["name"] for s in stages)
        embedding_text += f" | stages: {stage_names}"
    if terminal_states:
        embedding_text += f" | terminals: {', '.join(terminal_states)}"

    # Structured data (agent-specific business logic)
    structureddata = {
        "flow_name": flow_name,
        "description": description,
        "business_context": business_context,
        "stages": stages,
        "stage_count": len(stages),
        "terminal_states": terminal_states,
        "primary_table": primary_table if primary_table_bound else None,
        "primary_table_bound": primary_table_bound,
        "status_column": status_column,
        "has_schema_binding": has_schema_binding,
        "bound_stage_count": bound_stages,
        "source_claim_ids": source_claim_ids,
    }

    # Metadata (flat, filterable for Qdrant)
    metadata = {
        "type": "flow",
        "source_agent": "agent9",
        "flow_name": flow_name,
        "tables": [primary_table] if primary_table_bound and primary_table else [],
        "columns": [status_column] if status_column else [],
        "primary_table": primary_table if primary_table_bound else None,
        "status_column": status_column,
        "stage_count": len(stages),
        "tags": ["flow"],
        "confidence": round(min(max(float(item.get("confidence", 0.5)), 0.0), 1.0), 3),
        "status": "extracted",
    }

    confidence = round(min(max(float(item.get("confidence", 0.5)), 0.0), 1.0), 3)

    # Create universal KB record
    rec = create_universal_record(
        agent_name="agent9",
        record_index=record_index,
        record_type="flow",
        structureddata=structureddata,
        embeddingtext=embedding_text,
        metadata=metadata,
        confidence=confidence,
        reviewrequired=flagged,  # Flag for review if no schema binding or empty stages
    )
    if source_claim_ids:
        rec["source_claim_ids"] = source_claim_ids
    return rec


# ---------------------------------------------------------------------------
# Agent 9
# ---------------------------------------------------------------------------

async def agent9_flows(state: dict) -> dict:
    """Extract process flows. LLM-assisted with deterministic stage ordering and schema binding.

    Runs in two modes:
    - SOP mode (has_sop=True):  LLM extracts flows from SOP chunks + column catalog.
    - DDL-only mode (has_sop=False): LLM infers flows from status/state column patterns.
    """
    sop = state.get("sop", "") or ""
    columns = state.get("columns", [])
    claims = state.get("claims", [])
    has_sop = bool(sop.strip()) and len(sop.strip()) >= 50
    doc_claims = [c for c in claims if isinstance(c, dict) and c.get("claim_type") == "flow_state"]

    column_id_set = _build_column_id_set(columns)
    known_tables = _build_known_tables(columns)
    col_list = _build_column_list(columns)
    claims_summary = _build_claims_summary(claims)

    from knowledge_base.utils.llm_provider import get_llm_lite
    from knowledge_base.models.agent_outputs import FlowsOutput

    progress_cb = state.get("_progress_callback")

    async def _emit_progress(done: int, total: int) -> None:
        if not progress_cb:
            return
        try:
            await progress_cb({
                "event": "agent_progress",
                "agent": "agent9",
                "batch_done": done,
                "batch_total": total,
            })
        except Exception:
            logger.debug("Agent 9: progress callback failed", exc_info=True)

    all_raw_items: List[Dict[str, Any]] = []

    if has_sop or doc_claims:
        chunks = prepare_sop_chunks(sop) if has_sop else ["(Flow extraction based on document claims)"]
        total_chunks = len(chunks)

        async def _call_sop_chunk(chunk_idx: int, chunk: str) -> List[Dict[str, Any]]:
            try:
                structured_llm = get_llm_lite().with_structured_output(
                    FlowsOutput,
                    method="function_calling",
                )
                prompt = _FLOW_PROMPT.format(
                    sop_text=chunk,
                    claims_summary=claims_summary,
                    column_list=col_list or "  (no columns available)",
                )
                result = await structured_llm.ainvoke(prompt)
                items = [item.model_dump() for item in result.items]
                logger.debug("Agent 9: chunk %d/%d → %d items", chunk_idx + 1, total_chunks, len(items))
                return items
            except Exception as e:
                logger.warning("Agent 9: chunk %d failed: %s", chunk_idx, e)
                return []
            finally:
                await _emit_progress(chunk_idx + 1, total_chunks)

        chunk_results = await asyncio.gather(
            *(_call_sop_chunk(i, c) for i, c in enumerate(chunks))
        )
        all_raw_items = [item for cr in chunk_results for item in cr]
    else:
        logger.info("Agent 9: no SOP — DDL-only flow inference from schema column names")
        try:
            structured_llm = get_llm_lite().with_structured_output(
                FlowsOutput,
                method="function_calling",
            )
            prompt = _FLOW_PROMPT_DDL_ONLY.format(
                column_list=col_list or "  (no columns available)",
            )
            result = await structured_llm.ainvoke(prompt)
            all_raw_items = [item.model_dump() for item in result.items]
            logger.debug("Agent 9: DDL-only → %d items", len(all_raw_items))
        except Exception as e:
            logger.warning("Agent 9: DDL-only call failed: %s", e)
            all_raw_items = []
        finally:
            await _emit_progress(1, 1)

    flows: List[Dict[str, Any]] = []
    for idx, item in enumerate(all_raw_items):
        if not isinstance(item, dict):
            continue
        try:
            record_counts = state.get("record_counts", {})
            start_idx = record_counts.get("agent9", 0)
            flows.append(_normalize_flow(item, column_id_set, known_tables, record_index=start_idx + idx + 1))
        except Exception as e:
            logger.warning("Agent 9: failed to process flow: %s — %s", item, e)

    flows = dedup_records(flows)

    from knowledge_base.utils.embedding_text import enrich_records_with_llm_embedding_text
    await enrich_records_with_llm_embedding_text(flows, "flow")

    state["flows"] = flows
    logger.info(
        "Agent 9: %d flows (%s mode) — schema_bound=%d flagged=%d",
        len(flows),
        "SOP/Claims" if (has_sop or doc_claims) else "DDL-only",
        sum(1 for f in flows if f["structureddata"]["has_schema_binding"]),
        sum(1 for f in flows if f.get("reviewrequired", False)),
    )
    return state
