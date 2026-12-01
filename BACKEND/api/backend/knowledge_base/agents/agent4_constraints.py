"""
Agent 4 — Constraint Extractor

Extracts business constraints from SOP text and binds them to schema columns.

Execution: Hybrid
  - LLM extracts constraint candidates from SOP (gpt-5.4-mini)
  - Deterministic binding validates each constraint against Agent 2 column catalog
  - Unbound constraints are flagged, not dropped

Input:
  state["sop"]          — raw SOP text
  state["columns"]      — Agent 2 column catalog
  state["capabilitymap"]["trigger_decisions"]["run_agent4_constraints"]

Output:
  state["constraints"]  — list of universal KB records (one per constraint)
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

_CONSTRAINT_PROMPT = """\
You are a domain expert analyzing business constraints and data governance rules from operational documentation.

SOP Text:
{sop_text}

Pre-Extracted Document Claims:
{claims_summary}

Available schema columns (table.column):
{column_list}

=== PRIORITY EXTRACTION — EXPLICIT CONSTRAINTS FROM STRUCTURED SECTIONS ===
Before extracting general constraints, scan the document for three types of explicitly stated
constraint information — regardless of what the sections are called:

1. MANDATORY QUERY FILTERS — sections defining always-apply WHERE conditions, required scoping
   filters, mandatory guardrails, or data exclusion rules (e.g. default_filters, required_filters,
   global_filters, always_apply, mandatory_conditions, or similar).
   For EACH filter found:
     - "operator": EXACTLY as written in the condition — NEVER invert (IS NULL stays IS NULL)
     - "sql_fragment": the EXACT condition string verbatim (e.g. "proposals.parent_id IS NULL")
     - "values": []
     - "description": "Mandatory filter [<name>]: <condition>" — append "REQUIRES JOIN <table>" if a join is required
     - "confidence": 0.95
     - "primary_entity": the business entity/table this filter GUARDS — even if the SQL condition
       references a different table (e.g. the filter "groups.is_testing_account = 0" guards the
       "proposals" entity because it appears in the proposals entity's default_filters section).
       Infer from the surrounding document section (e.g. "entities: - name: proposals") or context.
       Use the entity/table name that a query writer would use as the FROM table.
     - "requires_join_table": if the filter's SQL references a different table than primary_entity,
       provide the table name that must be JOINed (e.g. "groups"). Otherwise null.
     - "requires_join_condition": the full ON clause for that JOIN
       (e.g. "proposals.group_fk = groups.group_id"). Infer from foreign key relationships visible
       in the schema columns list. Otherwise null.

2. ALLOWED / VALID VALUES — sections listing the permitted values for a column (e.g. allowed_values,
   valid_states, enum_values, accepted_values, or dimensions with value lists).
   For EACH column with explicit allowed values:
     - "operator": "IN"
     - "sql_fragment": "<table>.<column> IN (<comma-separated quoted values>)"
     - "values": the list of allowed values
     - "description": "Allowed values for <table>.<column>: [<values>]"
     - "confidence": 0.9

3. PER-METRIC ENFORCEMENT RULES — sections inside metric definitions that state join requirements,
   forbidden columns, or applicability conditions (e.g. rules, constraints, enforce sections).
   For EACH rule inside a metric:
     - "table": the metric's primary entity/table
     - "column": null
     - "operator": "="
     - "sql_fragment": the rule text as a SQL comment (e.g. "-- Must JOIN oim_jobs")
     - "description": "Metric constraint [<metric_name>]: <rule_text>"
     - "confidence": 0.85

Emit all priority constraints FIRST in the output array.

=== GENERAL CONSTRAINTS ===
Your task: Identify and articulate ALL business constraints that govern data integrity, validity, and business logic.
These constraints represent critical business rules that must be enforced at the data layer.

Constraint categories to explore:
- Mandatory fields and required data completeness rules
- Value range and boundary constraints (minimum, maximum, valid ranges)
- Categorical constraints (allowed values, enumerated states, valid categories)
- Temporal constraints (date ordering, validity periods, temporal relationships)
- Referential constraints (entity relationships, dependencies, hierarchies)
- Uniqueness and deduplication rules
- Cross-field dependencies and conditional requirements
- Business-specific validation rules and domain constraints

For each constraint discovered, provide:
- A clear, business-focused description explaining WHY this constraint exists
- The specific data element(s) it applies to
- The validation logic or condition that must be satisfied
- Confidence in your assessment
- If this constraint derives from a Pre-Extracted Document Claim above, list its claim ID in "source_claim_ids": ["clm_..."]

Return ONLY a valid JSON array (mandatory filters first, then general constraints). Each item:
{{
  "description": "detailed business context and rationale for this constraint",
  "table": "table_name or null if unknown",
  "column": "column_name or null if unknown",
  "operator": "one of: =, !=, >, <, >=, <=, IN, NOT IN, IS NULL, IS NOT NULL, BETWEEN, LIKE",
  "values": ["list", "of", "values"] or [],
  "sql_fragment": "SQL WHERE clause fragment or null",
  "business_impact": "brief explanation of business impact if violated",
  "confidence": 0.0,
  "primary_entity": "entity/table this constraint guards — for mandatory filters only, null otherwise",
  "requires_join_table": "table to JOIN when applying this filter, or null",
  "requires_join_condition": "ON clause for that JOIN, or null",
  "is_mandatory": true/false,
  "source_claim_ids": ["clm_..."]
}}

Be comprehensive and inclusive. Extract constraints at multiple levels of specificity.
Return [] ONLY if absolutely no constraints can be identified.
No explanation, no markdown, just the JSON array."""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _build_column_list(columns: List[Dict[str, Any]]) -> str:
    return "\n".join(
        f"  {c['table']}.{c['column']} ({c['datatype']})"
        for c in columns
    )


def _build_claims_summary(claims: List[Dict[str, Any]]) -> str:
    matching = [c for c in (claims or []) if isinstance(c, dict) and c.get("claim_type") in ("business_rule", "constraint")]
    if not matching:
        return "  (no document claims extracted)"
    lines = []
    for c in matching:
        cid = c.get("claim_id", "")
        ctype = c.get("claim_type", "")
        ctext = c.get("claim_text") or c.get("name") or c.get("condition") or str(c)
        excerpt = f" — Excerpt: '{c['source_excerpt']}'" if c.get("source_excerpt") else ""
        lines.append(f"  - [{cid}] ({ctype}): {ctext}{excerpt}")
    return "\n".join(lines)


def _build_column_lookup(columns: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Build lookup: column_id → column record."""
    return {c["column_id"]: c for c in columns}


def _build_table_col_lookup(columns: List[Dict[str, Any]]) -> Dict[str, Set[str]]:
    """Build lookup: table_name → set of column names (lowercase)."""
    lookup: Dict[str, Set[str]] = {}
    for c in columns:
        lookup.setdefault(c["table"].lower(), set()).add(c["column"].lower())
    return lookup


def _bind_constraint(
    item: Dict[str, Any],
    table_col_lookup: Dict[str, Set[str]],
) -> Dict[str, Any]:
    """
    Attempt to bind a constraint to a known table.column.
    Sets bound=True/False and column_id if bound.
    """
    table = (item.get("table") or "").strip().lower()
    column = (item.get("column") or "").strip().lower()

    bound = False
    column_id: Optional[str] = None

    if table and column:
        if table in table_col_lookup and column in table_col_lookup[table]:
            bound = True
            # Recover original casing from lookup key
            column_id = f"{item['table']}.{item['column']}"

    return {
        **item,
        "bound": bound,
        "column_id": column_id,
        "unbound": not bound,
    }


_VALID_OPERATORS = {"=", "!=", ">", "<", ">=", "<=", "IN", "NOT IN", "IS NULL", "IS NOT NULL", "BETWEEN", "LIKE"}


def _normalize_constraint(item: Dict[str, Any], record_index: int) -> Dict[str, Any]:
    """Normalize to universal KB record format."""
    operator = item.get("operator", "")
    if operator not in _VALID_OPERATORS:
        operator = "="

    table = item.get("table") or ""
    column = item.get("column") or ""
    description = item.get("description", "")
    bound = item.get("bound", False)
    column_id = item.get("column_id")

    # --- Mandatory filter detection ---
    is_mandatory = bool(item.get("is_mandatory", False))

    primary_entity = (item.get("primary_entity") or "").strip()
    requires_join_table = (item.get("requires_join_table") or "").strip()
    requires_join_condition = (item.get("requires_join_condition") or "").strip()
    source_claim_ids = item.get("source_claim_ids") or []
    if not isinstance(source_claim_ids, list):
        source_claim_ids = [source_claim_ids] if source_claim_ids else []

    # For mandatory filters: include BOTH the filter's own table AND the primary entity in
    # metadata.tables so that MatchAny(any=["proposals"]) finds cross-table filters like
    # groups.is_testing_account = 0 whose SQL table is "groups" but entity is "proposals".
    tables_for_metadata: list[str] = []
    if table:
        tables_for_metadata.append(table)
    if is_mandatory and primary_entity and primary_entity.lower() != table.lower():
        tables_for_metadata.append(primary_entity)

    # Generate embedding text — include primary_entity context for mandatory cross-table filters
    embedding_text = f"constraint: {description}"
    if table and column:
        embedding_text = f"{table}.{column} {operator} {item.get('values', [])} — {description}"
    if is_mandatory and primary_entity:
        embedding_text += f" | mandatory filter for {primary_entity} entity"

    # Build tags
    tags = ["constraint"]
    if is_mandatory:
        tags.append("mandatory_filter")

    # Structured data (agent-specific business logic)
    structureddata = {
        "table": table,
        "column": column,
        "column_id": column_id,
        "operator": operator,
        "values": item.get("values") or [],
        "sql_fragment": item.get("sql_fragment"),
        "description": description,
        "bound": bound,
        "is_mandatory_filter": is_mandatory,
        "primary_entity": primary_entity or table,
        "requires_join_table": requires_join_table,
        "requires_join_condition": requires_join_condition,
        "source_claim_ids": source_claim_ids,
    }

    # Metadata (flat, filterable for Qdrant)
    metadata = {
        "type": "constraint",
        "source_agent": "agent4",
        "tables": tables_for_metadata or ([table] if table else []),
        "columns": [column] if column else [],
        "table": table,
        "column": column,
        "tags": tags,
        "confidence": round(min(max(float(item.get("confidence", 0.5)), 0.0), 1.0), 3),
        "status": "extracted",
    }

    confidence = round(min(max(float(item.get("confidence", 0.5)), 0.0), 1.0), 3)

    # Create universal KB record
    rec = create_universal_record(
        agent_name="agent4",
        record_index=record_index,
        record_type="constraint",
        structureddata=structureddata,
        embeddingtext=embedding_text,
        metadata=metadata,
        confidence=confidence,
        reviewrequired=not bound,  # Flag for review if unbound
    )
    if source_claim_ids:
        rec["source_claim_ids"] = source_claim_ids
    return rec


# ---------------------------------------------------------------------------
# Agent 4
# ---------------------------------------------------------------------------

async def agent4_constraints(state: dict) -> dict:
    """Extract and bind business constraints from SOP. Hybrid: LLM + deterministic binding.

    Splits the SOP into fixed-size chunks (140k chars, 5% overlap) and fires
    one parallel LLM call per chunk, each receiving the full column list.
    Results are merged and MD5-deduplicated before binding.
    """
    import asyncio

    capabilitymap = state.get("capabilitymap", {})
    trigger = capabilitymap.get("trigger_decisions", {}).get("run_agent4_constraints", True)
    if not trigger:
        logger.debug("Agent 4: skipped (not triggered by Agent 0)")
        state.setdefault("constraints", [])
        return state

    sop = state.get("sop", "") or ""
    columns = state.get("columns", [])
    claims = state.get("claims", [])
    has_sop = bool(sop.strip()) and len(sop.strip()) >= 50
    doc_claims = [c for c in claims if isinstance(c, dict) and c.get("claim_type") in ("business_rule", "constraint")]

    if not columns:
        logger.debug("Agent 4: no columns available, skipping")
        state.setdefault("constraints", [])
        return state

    if not has_sop and not doc_claims:
        logger.info(
            "Agent 4: no SOP/claims — running schema-only constraint inference columns=%d",
            len(columns),
        )

    table_col_lookup = _build_table_col_lookup(columns)
    col_list = _build_column_list(columns)
    claims_summary = _build_claims_summary(claims)
    from knowledge_base.utils.schema_only import SCHEMA_ONLY_CHUNK
    chunks = prepare_sop_chunks(sop) if has_sop else (
        ["(Extraction based on document claims)"] if doc_claims else [SCHEMA_ONLY_CHUNK]
    )

    from knowledge_base.utils.llm_provider import get_llm_lite
    from knowledge_base.models.agent_outputs import ConstraintOutput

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
                "agent": "agent4",
                "batch_done": done_counter[0],
                "batch_total": total_chunks,
            })
        except Exception:
            logger.debug("Agent 4: progress callback failed", exc_info=True)

    async def _call_chunk(chunk_idx: int, chunk: str) -> List[Dict[str, Any]]:
        try:
            structured_llm = get_llm_lite().with_structured_output(
                ConstraintOutput,
                method="function_calling",
            )
            prompt = _CONSTRAINT_PROMPT.format(
                sop_text=chunk,
                claims_summary=claims_summary,
                column_list=col_list or "  (no columns available)",
            )
            result = await structured_llm.ainvoke(prompt)
            items = [item.model_dump() for item in result.items]
            logger.debug("Agent 4: chunk %d/%d → %d items", chunk_idx + 1, total_chunks, len(items))
            return items
        except Exception as e:
            logger.warning("Agent 4: chunk %d failed: %s", chunk_idx, e)
            return []
        finally:
            await _emit_progress()

    chunk_results = await asyncio.gather(
        *(_call_chunk(i, c) for i, c in enumerate(chunks))
    )
    all_raw_items: List[Dict[str, Any]] = [
        item for chunk_items in chunk_results for item in chunk_items
    ]

    constraints: List[Dict[str, Any]] = []
    record_counts = state.get("record_counts", {})
    start_idx = record_counts.get("agent4", 0)
    for idx, item in enumerate(all_raw_items):
        if not isinstance(item, dict):
            continue
        try:
            bound = _bind_constraint(item, table_col_lookup)
            normalized = _normalize_constraint(bound, record_index=start_idx + idx + 1)
            constraints.append(normalized)
        except Exception as e:
            logger.warning("Agent 4: failed to process constraint item: %s — %s", item, e)

    constraints = dedup_records(constraints)

    from knowledge_base.utils.embedding_text import enrich_records_with_llm_embedding_text
    await enrich_records_with_llm_embedding_text(constraints, "constraint")

    state["constraints"] = constraints
    logger.debug(
        "Agent 4: extracted %d constraints (%d bound, %d unbound) across %d SOP chunks",
        len(constraints),
        sum(1 for c in constraints if c["structureddata"]["bound"]),
        sum(1 for c in constraints if not c["structureddata"]["bound"]),
        total_chunks,
    )
    return state
