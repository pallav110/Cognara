"""
Agent 7 — Business Rule Codifier

Extracts higher-level business rules from SOP text and groups them by type.
Unlike Agent 4 (constraints on specific columns), Agent 7 captures broader
policy rules that may span multiple tables or have no direct column binding.

Execution: LLM-assisted (gpt-5.4-mini)
  - Only runs if SOP exists (gated by Agent 0)
  - No strict column binding required (rules may be schema-agnostic)
  - SQL hints are optional, not required

Input:
  state["sop"]              — raw SOP text
  state["columns"]          — Agent 2 column catalog (for optional SQL hint binding)
  state["capabilitymap"]["trigger_decisions"]["run_agent7_business_rules"]

Output:
  state["businessrules"]    — list of universal KB records (one per rule)
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any, Dict, List, Set

from knowledge_base.models.universal_record import create_universal_record
from knowledge_base.utils.sop_chunker import prepare_sop_chunks, dedup_records

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Rule type taxonomy — single source of truth for validator + prompt
# ---------------------------------------------------------------------------

_RULE_TAXONOMY: dict[str, str] = {
    "access_control":   "who can perform what actions; role-based permissions",
    "audit":            "logging and traceability of who did what and when",
    "data_quality":     "completeness, format, and validity requirements for data",
    "data_retention":   "how long records must be kept or purged",
    "process_policy":   "workflow, approval chains, and sequencing rules",
    "calculation":      "how values are derived, computed, or aggregated",
    "classification":   "how entities are categorized or labeled",
    "restriction":      "what is explicitly forbidden or excluded",
    "default_behavior": "what happens when no explicit condition is met",
    "compliance":       "internal adherence to external standards (GDPR, HIPAA, SOC2)",
    "regulatory":       "mandates from external regulatory bodies (FDA, FINRA, OSHA)",
    "privacy_masking":  "PII redaction, anonymization, and data masking policies",
    "sla":              "measurable service-level thresholds and response time requirements",
    "escalation":       "threshold-based routing to different teams or processes",
    "etl_transformation": "data pipeline rules: transformations, mappings, and load-time derivations",
    "other":            "catch-all; original type is logged for taxonomy review",
}

# Derived — never maintain manually
_VALID_RULE_TYPES: set[str] = set(_RULE_TAXONOMY.keys())


def _build_type_list() -> str:
    """Generate rule type enumeration for the LLM prompt."""
    return "\n".join(
        f'    "{k}" — {v}'
        for k, v in _RULE_TAXONOMY.items()
        if k != "other"
    )

# ---------------------------------------------------------------------------
# Prompt
# ---------------------------------------------------------------------------

_BUSINESS_RULE_PROMPT = """\
You are a business analyst extracting strategic business rules and policies from operational documentation.

SOP Text:
{sop_text}

Pre-Extracted Document Claims:
{claims_summary}

Available schema columns for reference (table.column):
{column_list}

=== PRIORITY EXTRACTION — AI/ANALYST RULES & SEMANTIC DEFINITIONS ===
Before extracting general business rules, scan the document for two special categories:

1. ANALYST BEHAVIOR RULES — sections that tell an AI or analyst HOW to query or interpret data.
   These may be called ai_rules, query_rules, analyst_instructions, reporting_rules, or similar.
   For EACH rule found:
     - "rule_id": the rule name or identifier from the document
     - "rule_type": "process_policy"
     - "description": copy the description VERBATIM — exact wording is critical because it
       contains FK names, table names, and SQL patterns that must not be paraphrased
       (e.g. "sales person → sales_rep_fk" must stay exactly as written)
     - "sql_hint": infer a SQL fragment or comment that implements the rule
       (e.g. for FK disambiguation: "-- sales_rep: JOIN contacts AS sr ON sr.contact_id = proposals.sales_rep_fk")
     - "affected_tables": all tables mentioned in the rule
     - "confidence": 0.9

2. BUSINESS / SEMANTIC DEFINITIONS — sections that define what business terms mean in data terms.
   These may be called business_definitions, terminology, glossary, domain_definitions, or similar.
   For EACH definition found:
     - "rule_id": the definition name or identifier
     - "rule_type": "classification" (use "calculation" if it involves SQL/time logic)
     - "description": copy the description VERBATIM
     - "sql_hint": infer a concrete SQL pattern if the definition implies one
       (e.g. "when status changed" → "SELECT MIN(created_at) FROM module_status_logs WHERE status=X AND active=1")
     - "confidence": 0.9

Emit all priority rules FIRST in the output array.

=== GENERAL BUSINESS RULES ===
Your task: Identify ALL business rules, policies, governance requirements, and operational procedures that guide how the organization operates.
These rules represent strategic decisions and constraints that should be enforced across systems.

Rule categories to explore:
- Access control and authorization rules (who can do what, role-based permissions)
- Audit and traceability rules (logging, who did what and when)
- Data quality and completeness requirements (what data must be present, valid, or accurate)
- Data retention and purge policies (how long records must be kept or deleted)
- Process policies and workflow rules (approval chains, sequencing, dependencies)
- Calculation and derivation rules (how values are computed or transformed)
- Classification and categorization rules (how entities are grouped or labeled)
- Restriction and prohibition rules (what is not allowed, forbidden combinations)
- Default behaviors and fallback rules (what happens when conditions aren't met)
- Compliance and regulatory rules (GDPR, HIPAA, FDA mandates, external requirements)
- Privacy and data masking policies (PII redaction, anonymization, masking)
- SLA and service-level thresholds (response times, uptime, turnaround requirements)
- Escalation rules (threshold-based routing to different teams or processes)
- ETL transformation rules (pipeline mappings, load-time derivations, data conversions)
- Business logic and decision rules (how business decisions are made)

For each rule discovered, provide:
- A clear, strategic explanation of the rule and its business purpose
- The scope and applicability of the rule
- The entities or data elements it affects
- The enforcement mechanism or validation logic
- Your confidence in the rule's importance
- If this rule derives from a Pre-Extracted Document Claim above, list its claim ID in "source_claim_ids": ["clm_..."]

Return ONLY a valid JSON array. Each item:
{{
  "rule_id": "short_snake_case_id reflecting the rule's purpose",
  "rule_type": "choose exactly one from:\n{type_list}",
  "description": "detailed business explanation of the rule and its strategic importance",
  "sql_hint": "optional SQL WHERE/CASE fragment that implements this rule, or null",
  "affected_tables": ["table_name", ...],
  "affected_columns": ["table.column", ...],
  "enforcement_mechanism": "how this rule is or should be enforced",
  "business_impact": "consequences of violating this rule",
  "confidence": 0.0,
  "source_claim_ids": ["clm_..."]
}}

Be comprehensive and inclusive. Extract rules at multiple levels of scope and specificity.
Return [] ONLY if absolutely no rules can be identified.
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
    matching = [c for c in (claims or []) if isinstance(c, dict) and c.get("claim_type") in ("business_rule", "glossary_definition")]
    if not matching:
        return "  (no document business rule claims extracted)"
    lines = []
    for c in matching:
        cid = c.get("claim_id", "")
        ctype = c.get("claim_type", "")
        ctext = c.get("claim_text") or c.get("name") or c.get("condition") or str(c)
        excerpt = f" — Excerpt: '{c['source_excerpt']}'" if c.get("source_excerpt") else ""
        lines.append(f"  - [{cid}] ({ctype}): {ctext}{excerpt}")
    return "\n".join(lines)


def _build_known_tables(columns: List[Dict[str, Any]]) -> Set[str]:
    return {c["table"].lower() for c in columns}


def _build_column_id_set(columns: List[Dict[str, Any]]) -> Set[str]:
    return {c["column_id"] for c in columns}


def _normalize_rule(
    item: Dict[str, Any],
    known_tables: Set[str],
    column_id_set: Set[str],
    record_index: int,
) -> Dict[str, Any]:
    """Normalize rule to universal KB record format."""
    rule_type = item.get("rule_type", "other")
    if rule_type not in _VALID_RULE_TYPES:
        logger.warning(
            "Agent 7: unknown rule_type=%r for rule_id=%r — bucketed as 'other'. "
            "Add to _RULE_TAXONOMY if this is a real category.",
            rule_type,
            item.get("rule_id", "?"),
        )
        rule_type = "other"

    rule_id = (item.get("rule_id") or "").strip() or "business_rule"
    description = item.get("description") or ""
    sql_hint = item.get("sql_hint") or None
    source_claim_ids = item.get("source_claim_ids") or []
    if not isinstance(source_claim_ids, list):
        source_claim_ids = [source_claim_ids] if source_claim_ids else []

    # Validate affected_tables
    raw_tables = item.get("affected_tables") or []
    if not isinstance(raw_tables, list):
        raw_tables = []
    valid_tables = [t for t in raw_tables if t.lower() in known_tables]
    unknown_tables = [t for t in raw_tables if t.lower() not in known_tables]

    # Validate affected_columns
    raw_cols = item.get("affected_columns") or []
    if not isinstance(raw_cols, list):
        raw_cols = []
    valid_cols = [c for c in raw_cols if c in column_id_set]
    unknown_cols = [c for c in raw_cols if c not in column_id_set]

    has_schema_binding = bool(valid_tables or valid_cols)
    has_unknowns = bool(unknown_tables or unknown_cols)

    confidence = round(min(max(float(item.get("confidence", 0.5)), 0.0), 1.0), 3)

    # Generate embedding text
    embedding_text = f"business rule [{rule_type}]: {description}"
    if sql_hint:
        embedding_text += f" | hint: {sql_hint[:100]}"

    # Structured data (agent-specific business logic)
    structureddata = {
        "rule_id": rule_id,
        "rule_type": rule_type,
        "description": description,
        "sql_hint": sql_hint,
        "enforcement_mechanism": item.get("enforcement_mechanism") or "",
        "business_impact": item.get("business_impact") or "",
        "affected_tables": valid_tables,
        "affected_columns": valid_cols,
        "unknown_tables": unknown_tables,
        "unknown_columns": unknown_cols,
        "has_schema_binding": has_schema_binding,
        "source_claim_ids": source_claim_ids,
    }

    # Metadata (flat, filterable for Qdrant)
    metadata = {
        "type": "business_rule",
        "source_agent": "agent7",
        "rule_id": rule_id,
        "rule_type": rule_type,
        "tables": valid_tables,
        "columns": valid_cols,
        "affected_tables": valid_tables,
        "affected_columns": valid_cols,
        "tags": ["business_rule"],
        "confidence": confidence,
        "status": "extracted",
    }

    # Create universal KB record
    rec = create_universal_record(
        agent_name="agent7",
        record_index=record_index,
        record_type="business_rule",
        structureddata=structureddata,
        embeddingtext=embedding_text,
        metadata=metadata,
        confidence=confidence,
        reviewrequired=has_unknowns,  # Flag for review if unknown tables/columns
    )
    if source_claim_ids:
        rec["source_claim_ids"] = source_claim_ids
    return rec


# ---------------------------------------------------------------------------
# Agent 7
# ---------------------------------------------------------------------------

async def agent7_business_rules(state: dict) -> dict:
    """Extract business rules from SOP. LLM-assisted with optional schema binding."""
    capabilitymap = state.get("capabilitymap", {})
    trigger = capabilitymap.get("trigger_decisions", {}).get("run_agent7_business_rules", True)
    if not trigger:
        logger.debug("Agent 7: skipped (not triggered by Agent 0)")
        state.setdefault("businessrules", [])
        return state

    sop = state.get("sop", "") or ""
    columns = state.get("columns", [])
    claims = state.get("claims", [])
    has_sop = bool(sop.strip()) and len(sop.strip()) >= 50
    doc_claims = [c for c in claims if isinstance(c, dict) and c.get("claim_type") in ("business_rule", "glossary_definition")]

    if not columns:
        logger.debug("Agent 7: no columns available, skipping")
        state.setdefault("businessrules", [])
        return state

    if not has_sop and not doc_claims:
        logger.info(
            "Agent 7: no SOP/claims — running schema-only business-rule inference columns=%d",
            len(columns),
        )

    known_tables = _build_known_tables(columns)
    column_id_set = _build_column_id_set(columns)
    col_list = _build_column_list(columns)
    claims_summary = _build_claims_summary(claims)
    from knowledge_base.utils.schema_only import SCHEMA_ONLY_CHUNK
    chunks = prepare_sop_chunks(sop) if has_sop else (
        ["(Extraction based on document claims)"] if doc_claims else [SCHEMA_ONLY_CHUNK]
    )

    from knowledge_base.utils.llm_provider import get_llm_lite
    from knowledge_base.models.agent_outputs import BusinessRulesOutput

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
                "agent": "agent7",
                "batch_done": done_counter[0],
                "batch_total": total_chunks,
            })
        except Exception:
            logger.debug("Agent 7: progress callback failed", exc_info=True)

    async def _call_chunk(chunk_idx: int, chunk: str) -> List[Dict[str, Any]]:
        try:
            structured_llm = get_llm_lite().with_structured_output(
                BusinessRulesOutput,
                method="function_calling",
            )
            prompt = _BUSINESS_RULE_PROMPT.format(
                sop_text=chunk,
                claims_summary=claims_summary,
                column_list=col_list or "  (no columns available)",
                type_list=_build_type_list(),
            )
            result = await structured_llm.ainvoke(prompt)
            items = [item.model_dump() for item in result.items]
            logger.debug("Agent 7: chunk %d/%d → %d items", chunk_idx + 1, total_chunks, len(items))
            return items
        except Exception as e:
            logger.warning("Agent 7: chunk %d failed: %s", chunk_idx, e)
            return []
        finally:
            await _emit_progress()

    chunk_results = await asyncio.gather(
        *(_call_chunk(i, c) for i, c in enumerate(chunks))
    )
    all_raw_items: List[Dict[str, Any]] = [
        item for chunk_items in chunk_results for item in chunk_items
    ]

    businessrules: List[Dict[str, Any]] = []
    for idx, item in enumerate(all_raw_items):
        if not isinstance(item, dict):
            continue
        try:
            record_counts = state.get("record_counts", {})
            start_idx = record_counts.get("agent7", 0)
            businessrules.append(_normalize_rule(item, known_tables, column_id_set, record_index=start_idx + idx + 1))
        except Exception as e:
            logger.warning("Agent 7: failed to process rule: %s — %s", item, e)

    businessrules = dedup_records(businessrules)

    from knowledge_base.utils.embedding_text import enrich_records_with_llm_embedding_text
    await enrich_records_with_llm_embedding_text(businessrules, "business_rule")

    state["businessrules"] = businessrules
    logger.debug(
        "Agent 7: extracted %d business rules (%d with schema binding) across %d SOP chunks",
        len(businessrules),
        sum(1 for r in businessrules if r["structureddata"]["has_schema_binding"]),
        total_chunks,
    )
    return state
