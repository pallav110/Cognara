"""
Agent 8 — Role Mapping

Maps business roles (manager, owner, approver, etc.) to schema columns.
Focuses on identifier and FK columns that represent people/entities.

Execution: Hybrid — two modes depending on SOP availability:
  - SOP mode (has_sop=True):  LLM extracts roles from SOP chunks + column catalog
  - DDL-only mode (has_sop=False): LLM infers roles from column naming patterns alone
  Deterministic scoring applied in both modes: exact > partial > semantic.
  Exact matches accepted; partial/semantic flagged for review.

Input:
  state["sop"]          — raw SOP text (may be empty)
  state["columns"]      — Agent 2 column catalog (from DDL)

Output:
  state["rolemappings"] — list of universal KB records (one per role mapping)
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
# Match quality levels
# ---------------------------------------------------------------------------

_MATCH_EXACT = "exact"       # column name directly contains the role keyword
_MATCH_PARTIAL = "partial"   # column name partially matches
_MATCH_SEMANTIC = "semantic" # LLM-only, no name match found

# ---------------------------------------------------------------------------
# Prompt
# ---------------------------------------------------------------------------

_ROLE_MAPPING_PROMPT = """\
You are an organizational analyst mapping business roles and responsibilities to data entities.

SOP Text:
{sop_text}

Pre-Extracted Document Claims:
{claims_summary}

Available schema columns (table.column — datatype):
{column_list}

Your task: Identify ALL business roles, actors, and stakeholders mentioned in the documentation and map each to the data elements that represent them.
Think about organizational structure, responsibilities, and who performs what actions.

Role categories to explore:
- Organizational roles (manager, supervisor, director, executive)
- Functional roles (approver, reviewer, creator, owner, assignee)
- Operational roles (operator, handler, agent, representative)
- Specialized roles (auditor, compliance officer, analyst)
- System roles (administrator, user, guest)
- Domain-specific roles (customer, vendor, partner, employee)

For each role discovered, provide:
- A clear description of the role's responsibilities and authority
- The business context in which this role operates
- The data elements (typically ID columns) that identify or track this role
- Your confidence in the mapping
- If this role mapping derives from a Pre-Extracted Document Claim above, list its claim ID in "source_claim_ids": ["clm_..."]

Return ONLY a valid JSON array. Each item:
{{
  "role_name": "business role name (e.g. manager, owner, approver)",
  "description": "detailed explanation of the role's responsibilities and authority",
  "table": "table name or null",
  "column": "column name or null",
  "match_type": "one of: exact, partial, semantic",
  "organizational_context": "where this role fits in the organizational structure",
  "responsibilities": "key responsibilities and authorities of this role",
  "confidence": 0.0,
  "source_claim_ids": ["clm_..."]
}}

Be comprehensive and inclusive. Extract all roles at multiple levels of organizational hierarchy.
Return [] ONLY if absolutely no roles can be identified.
No explanation, no markdown, just the JSON array."""

_ROLE_MAPPING_PROMPT_DDL_ONLY = """\
You are an organizational analyst mapping business roles and responsibilities to data entities.

No SOP or business documentation is available.
Infer organizational roles ONLY from the database schema column names and patterns below.

Available schema columns (table.column — datatype):
{column_list}

Focus on:
- Columns with role keywords: user_id, manager_id, created_by, updated_by,
  approved_by, assigned_to, owner_id, employee_id, handled_by, reviewed_by,
  submitted_by, processed_by, authorized_by, verified_by
- FK columns that reference person/user/employee/staff entities
- Audit columns implying role-based access (created_by, modified_by, deleted_by)
- Columns whose table context implies a specific actor (e.g. sales_rep_id in orders table)

For each role discovered, provide:
- A clear description of the role's likely responsibilities inferred from column/table context
- The specific column that identifies or tracks this role
- Your confidence in the inference (lower when purely name-based)

Return ONLY a valid JSON array. Each item:
{{
  "role_name": "business role name (e.g. manager, approver, creator)",
  "description": "role responsibilities inferred from column name and table context",
  "table": "table name or null",
  "column": "column name or null",
  "match_type": "exact",
  "organizational_context": "inferred from schema column naming patterns",
  "responsibilities": "inferred from column name, table, and surrounding column context",
  "confidence": 0.0,
  "source_claim_ids": []
}}

Return [] ONLY if absolutely no role-indicating columns exist in the schema.
No explanation, no markdown, just the JSON array."""

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_ROLE_KEYWORDS = {
    "owner", "manager", "approver", "creator", "assignee", "reviewer",
    "supervisor", "agent", "rep", "handler", "operator", "admin",
    "user", "employee", "staff", "lead", "head",
}


def _build_column_list(columns: List[Dict[str, Any]]) -> str:
    # Prioritise identifier/FK columns for role mapping context
    id_cols = [c for c in columns if c.get("is_identifier") or c.get("is_foreign")]
    other_cols = [c for c in columns if not c.get("is_identifier") and not c.get("is_foreign")]
    ordered = id_cols + other_cols
    return "\n".join(
        f"  {c['table']}.{c['column']} ({c['datatype']})"
        for c in ordered
    )


def _build_claims_summary(claims: List[Dict[str, Any]]) -> str:
    matching = [c for c in (claims or []) if isinstance(c, dict) and c.get("claim_type") == "role_semantics"]
    if not matching:
        return "  (no document role claims extracted)"
    lines = []
    for c in matching:
        cid = c.get("claim_id", "")
        ctext = c.get("claim_text") or c.get("role") or str(c)
        excerpt = f" — Excerpt: '{c['source_excerpt']}'" if c.get("source_excerpt") else ""
        lines.append(f"  - [{cid}] (role_semantics): {ctext}{excerpt}")
    return "\n".join(lines)


def _build_table_col_lookup(columns: List[Dict[str, Any]]) -> Dict[str, Set[str]]:
    lookup: Dict[str, Set[str]] = {}
    for c in columns:
        lookup.setdefault(c["table"].lower(), set()).add(c["column"].lower())
    return lookup


def _score_match(role_name: str, column_name: str) -> Optional[str]:
    """
    Deterministically score how well a column name matches a role name.
    Returns match type or None if no match.
    """
    role_lower = role_name.lower().replace(" ", "_")
    col_lower = column_name.lower()

    # Exact: column name IS the role or contains it as a whole word
    if col_lower == role_lower or col_lower == f"{role_lower}_id":
        return _MATCH_EXACT
    if re.search(rf"\b{re.escape(role_lower)}\b", col_lower):
        return _MATCH_EXACT

    # Partial: column contains role keyword as substring
    for keyword in _ROLE_KEYWORDS:
        if keyword in col_lower and keyword in role_lower:
            return _MATCH_PARTIAL

    return None


def _validate_and_score(
    item: Dict[str, Any],
    table_col_lookup: Dict[str, Set[str]],
) -> Dict[str, Any]:
    """Validate table/column existence and determine final match quality."""
    table = (item.get("table") or "").strip().lower()
    column = (item.get("column") or "").strip().lower()
    role_name = item.get("role_name") or ""
    llm_match_type = item.get("match_type", _MATCH_SEMANTIC)

    bound = False
    column_id: Optional[str] = None
    final_match_type = _MATCH_SEMANTIC

    if table and column:
        if table in table_col_lookup and column in table_col_lookup[table]:
            bound = True
            column_id = f"{item['table']}.{item['column']}"
            # Deterministic match scoring overrides LLM match_type
            det_match = _score_match(role_name, column)
            if det_match:
                final_match_type = det_match
            elif llm_match_type in (_MATCH_EXACT, _MATCH_PARTIAL, _MATCH_SEMANTIC):
                final_match_type = llm_match_type
            else:
                final_match_type = _MATCH_SEMANTIC
        # Column not found in schema — treat as semantic only
    elif not table and not column:
        final_match_type = _MATCH_SEMANTIC

    return {
        **item,
        "bound": bound,
        "column_id": column_id,
        "match_type": final_match_type,
    }


def _normalize_role_mapping(item: Dict[str, Any], record_index: int) -> Dict[str, Any]:
    """Normalize to universal KB record format."""
    role_name = item.get("role_name") or ""
    description = item.get("description") or ""
    table = item.get("table") or ""
    column = item.get("column") or ""
    match_type = item.get("match_type", _MATCH_SEMANTIC)
    bound = item.get("bound", False)
    column_id = item.get("column_id")
    source_claim_ids = item.get("source_claim_ids") or []
    if not isinstance(source_claim_ids, list):
        source_claim_ids = [source_claim_ids] if source_claim_ids else []

    # Generate embedding text
    embedding_text = f"role: {role_name} — {description}"
    if table and column:
        embedding_text += f" | maps to {table}.{column}"

    # Exact matches are accepted; partial/semantic flagged for review
    flagged = match_type in (_MATCH_PARTIAL, _MATCH_SEMANTIC) or not bound

    org_ctx = (item.get("organizational_context") or "").strip()
    responsibilities = (item.get("responsibilities") or "").strip()
    business_context = " — ".join(part for part in (org_ctx, responsibilities) if part)

    # Structured data (agent-specific business logic)
    structureddata = {
        "role_name": role_name,
        "description": description,
        "table": table,
        "column": column,
        "column_id": column_id,
        "match_type": match_type,
        "bound": bound,
        "source_claim_ids": source_claim_ids,
        "organizational_context": org_ctx or None,
        "responsibilities": responsibilities or None,
        "business_context": business_context or None,
    }

    # Metadata (flat, filterable for Qdrant)
    metadata = {
        "type": "role_mapping",
        "source_agent": "agent8",
        "role_name": role_name,
        "tables": [table] if table else [],
        "columns": [column] if column else [],
        "table": table,
        "column": column,
        "match_type": match_type,
        "tags": ["role_mapping"],
        "confidence": round(min(max(float(item.get("confidence", 0.5)), 0.0), 1.0), 3),
        "status": "extracted",
    }

    confidence = round(min(max(float(item.get("confidence", 0.5)), 0.0), 1.0), 3)

    # Create universal KB record
    rec = create_universal_record(
        agent_name="agent8",
        record_index=record_index,
        record_type="role_mapping",
        structureddata=structureddata,
        embeddingtext=embedding_text,
        metadata=metadata,
        confidence=confidence,
        reviewrequired=flagged,  # Flag for review if partial/semantic or unbound
    )
    if source_claim_ids:
        rec["source_claim_ids"] = source_claim_ids
    return rec


# ---------------------------------------------------------------------------
# Agent 8
# ---------------------------------------------------------------------------

async def agent8_role_mapping(state: dict) -> dict:
    """Map business roles to schema columns. Hybrid: LLM + deterministic match scoring.

    Runs in two modes:
    - SOP mode (has_sop=True):  LLM extracts roles from SOP chunks + column catalog.
    - DDL-only mode (has_sop=False): LLM infers roles from column naming patterns alone.
    """
    sop = state.get("sop", "") or ""
    columns = state.get("columns", [])
    claims = state.get("claims", [])
    has_sop = bool(sop.strip()) and len(sop.strip()) >= 50
    doc_claims = [c for c in claims if isinstance(c, dict) and c.get("claim_type") == "role_semantics"]

    table_col_lookup = _build_table_col_lookup(columns)
    col_list = _build_column_list(columns)
    claims_summary = _build_claims_summary(claims)

    from knowledge_base.utils.llm_provider import get_llm_lite
    from knowledge_base.models.agent_outputs import RoleMappingsOutput

    progress_cb = state.get("_progress_callback")

    async def _emit_progress(done: int, total: int) -> None:
        if not progress_cb:
            return
        try:
            await progress_cb({
                "event": "agent_progress",
                "agent": "agent8",
                "batch_done": done,
                "batch_total": total,
            })
        except Exception:
            logger.debug("Agent 8: progress callback failed", exc_info=True)

    all_raw_items: List[Dict[str, Any]] = []

    if has_sop or doc_claims:
        chunks = prepare_sop_chunks(sop) if has_sop else ["(Role extraction based on document claims)"]
        total_chunks = len(chunks)

        async def _call_sop_chunk(chunk_idx: int, chunk: str) -> List[Dict[str, Any]]:
            try:
                structured_llm = get_llm_lite().with_structured_output(
                    RoleMappingsOutput,
                    method="function_calling",
                )
                prompt = _ROLE_MAPPING_PROMPT.format(
                    sop_text=chunk,
                    claims_summary=claims_summary,
                    column_list=col_list or "  (no columns available)",
                )
                result = await structured_llm.ainvoke(prompt)
                items = [item.model_dump() for item in result.items]
                logger.debug("Agent 8: chunk %d/%d → %d items", chunk_idx + 1, total_chunks, len(items))
                return items
            except Exception as e:
                logger.warning("Agent 8: chunk %d failed: %s", chunk_idx, e)
                return []
            finally:
                await _emit_progress(chunk_idx + 1, total_chunks)

        chunk_results = await asyncio.gather(
            *(_call_sop_chunk(i, c) for i, c in enumerate(chunks))
        )
        all_raw_items = [item for cr in chunk_results for item in cr]
    else:
        logger.info("Agent 8: no SOP — DDL-only role inference from schema column names")
        try:
            structured_llm = get_llm_lite().with_structured_output(
                RoleMappingsOutput,
                method="function_calling",
            )
            prompt = _ROLE_MAPPING_PROMPT_DDL_ONLY.format(
                column_list=col_list or "  (no columns available)",
            )
            result = await structured_llm.ainvoke(prompt)
            all_raw_items = [item.model_dump() for item in result.items]
            logger.debug("Agent 8: DDL-only → %d items", len(all_raw_items))
        except Exception as e:
            logger.warning("Agent 8: DDL-only call failed: %s", e)
            all_raw_items = []
        finally:
            await _emit_progress(1, 1)

    rolemappings: List[Dict[str, Any]] = []
    for idx, item in enumerate(all_raw_items):
        if not isinstance(item, dict):
            continue
        try:
            record_counts = state.get("record_counts", {})
            start_idx = record_counts.get("agent8", 0)
            scored = _validate_and_score(item, table_col_lookup)
            rolemappings.append(_normalize_role_mapping(scored, record_index=start_idx + idx + 1))
        except Exception as e:
            logger.warning("Agent 8: failed to process item: %s — %s", item, e)

    rolemappings = dedup_records(rolemappings)

    from knowledge_base.utils.embedding_text import enrich_records_with_llm_embedding_text
    await enrich_records_with_llm_embedding_text(rolemappings, "role_mapping")

    state["rolemappings"] = rolemappings
    logger.info(
        "Agent 8: %d role mappings (%s mode) — exact=%d partial=%d semantic=%d",
        len(rolemappings),
        "SOP/Claims" if (has_sop or doc_claims) else "DDL-only",
        sum(1 for r in rolemappings if r["structureddata"]["match_type"] == _MATCH_EXACT),
        sum(1 for r in rolemappings if r["structureddata"]["match_type"] == _MATCH_PARTIAL),
        sum(1 for r in rolemappings if r["structureddata"]["match_type"] == _MATCH_SEMANTIC),
    )
    return state
