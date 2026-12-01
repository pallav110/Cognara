"""
Document Context Extractor
Scans sop_content for documents containing schema/relationship data.
Uses LLM for both eligibility check and structured extraction.
Format-agnostic — works with CSV, PDF, Word, JSON, any format.

Extends to semantic document claim extraction for Gate 2 (Segment B3):
  6 typed claim types (metric_definition, kpi_target, business_rule,
  glossary_definition, role_semantics, flow_state) extracted as
  DOCUMENT-source claims and persisted via claim_service.upsert_claims.
"""
from __future__ import annotations
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Any
import asyncio
import re
import logging

from pydantic import BaseModel, ConfigDict, Field, field_validator
from knowledge_base.utils.sop_chunker import prepare_sop_chunks

# Characters per chunk when splitting a large document segment for extraction.
# Smaller than the SOP-agent chunk size (140k) because this prompt already
# carries the full table list — keeping it at 60k gives ~17k tokens of content
# which leaves ample room for the table list and the JSON instruction block.
_DOC_CHUNK_SIZE = 60_000
_DOC_CHUNK_OVERLAP = 6_000

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Pydantic schemas for structured output
# ---------------------------------------------------------------------------

class EligibilityResult(BaseModel):
    eligible: bool
    doc_type: str = Field(description="One of: relationship_map, data_dictionary, sop, irrelevant")
    covers_tables: List[str] = Field(default_factory=list)
    reason: str


class ColumnHint(BaseModel):
    description: str = ""
    datatype: str = ""


class ForeignKeyRelationship(BaseModel):
    left_table: str
    left_column: str
    right_table: str
    right_column: str
    reason: Optional[str] = Field(default="", description="Business purpose or textual description of the relationship if mentioned")
    page: Optional[int] = Field(default=None, description="Page number if stated or visible in document")
    heading: Optional[str] = Field(default=None, description="Section or heading title if visible in document")


class ExtractionResult(BaseModel):
    table_descriptions: Dict[str, str] = Field(default_factory=dict)
    relationships: List[ForeignKeyRelationship] = Field(default_factory=list)
    column_hints: Dict[str, Dict[str, ColumnHint]] = Field(default_factory=dict)

    @field_validator("column_hints", mode="before")
    @classmethod
    def coerce_column_hints(cls, v):
        if not isinstance(v, dict):
            return {}
        result = {}
        for table, cols in v.items():
            if isinstance(cols, list):
                result[table] = {col: {} for col in cols if isinstance(col, str)}
            elif isinstance(cols, dict):
                result[table] = cols
        return result


# ---------------------------------------------------------------------------
# Gate 2 Semantic Document Claim Models (Segment B3)
# Extracted as DOCUMENT-source claims and persisted before agents run.
# ---------------------------------------------------------------------------


class MetricDefinitionClaim(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str = Field(..., description="Metric name as stated in document")
    formula_wording: str = Field(..., description="Formula wording from document text")
    grain: Optional[str] = Field(default=None, description="Aggregation grain if stated")
    candidate_dimensions: List[str] = Field(default_factory=list, description="Suggested dimension columns")
    references: List[str] = Field(default_factory=list, description="Referenced table.columns found in document")
    unresolved_refs: List[str] = Field(default_factory=list, description="Referenced identifiers not resolvable to known tables")
    source_excerpt: str = Field(..., description="Document excerpt supporting this metric definition")


class KpiTargetClaim(BaseModel):
    model_config = ConfigDict(extra="ignore")

    kpi_name: str = Field(..., description="KPI name as stated in document")
    target_value: Optional[str] = Field(default=None, description="Target or threshold value if stated")
    unit: Optional[str] = Field(default=None, description="Unit of measurement")
    period: Optional[str] = Field(default=None, description="Time period (monthly, quarterly, yearly)")
    linked_metric_reference: Optional[str] = Field(default=None, description="Name of linked metric this KPI targets")
    source_excerpt: str = Field(..., description="Document excerpt supporting this KPI target")


class BusinessRuleClaim(BaseModel):
    model_config = ConfigDict(extra="ignore")

    condition: str = Field(..., description="Rule condition expression from document")
    outcome: str = Field(..., description="Rule outcome or action")
    scope: Optional[str] = Field(default=None, description="Business area or table scope")
    exceptions: List[str] = Field(default_factory=list, description="Known exception conditions")
    source_excerpt: str = Field(..., description="Document excerpt supporting this business rule")


class GlossaryDefinitionClaim(BaseModel):
    model_config = ConfigDict(extra="ignore")

    term: str = Field(..., description="Glossary term name")
    definition: str = Field(..., description="Term definition from document")
    synonyms: List[str] = Field(default_factory=list, description="Alternative terms or synonyms")
    scope: Optional[str] = Field(default=None, description="Domain or functional scope")
    source_excerpt: str = Field(..., description="Document excerpt supporting this glossary definition")


class RoleSemanticsClaim(BaseModel):
    model_config = ConfigDict(extra="ignore")

    role: str = Field(..., description="Role name or identifier")
    permissions: List[str] = Field(default_factory=list, description="Permissions or access rights")
    affected_tables: List[str] = Field(default_factory=list, description="Tables this role governs")
    affected_rules: List[str] = Field(default_factory=list, description="Rule names this role governs")
    source_excerpt: str = Field(..., description="Document excerpt supporting this role mapping")


class FlowStateClaim(BaseModel):
    model_config = ConfigDict(extra="ignore")

    process_name: str = Field(..., description="Business process name")
    state: str = Field(..., description="State or step within the process")
    transition: Optional[str] = Field(default=None, description="Transition to next state")
    triggering_condition: Optional[str] = Field(default=None, description="Condition that triggers this transition")
    source_excerpt: str = Field(..., description="Document excerpt supporting this flow state")


class SemanticClaimsResult(BaseModel):
    model_config = ConfigDict(extra="ignore")

    metric_definitions: List[MetricDefinitionClaim] = Field(default_factory=list)
    kpi_targets: List[KpiTargetClaim] = Field(default_factory=list)
    business_rules: List[BusinessRuleClaim] = Field(default_factory=list)
    glossary_definitions: List[GlossaryDefinitionClaim] = Field(default_factory=list)
    role_semantics: List[RoleSemanticsClaim] = Field(default_factory=list)
    flow_states: List[FlowStateClaim] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Claim-type → subject_key template helpers
# ---------------------------------------------------------------------------

_CLAIM_SUBJECT_KEY_TEMPLATES: Dict[str, str] = {
    "metric_definition": "metric:{name}",
    "kpi_target": "kpi:{kpi_name}",
    "business_rule": "rule:{condition}",
    "glossary_definition": "glossary:{term}",
    "role_semantics": "role:{role}",
    "flow_state": "flow:{process_name}:{state}",
}


# ---------------------------------------------------------------------------
# DocContext dataclass (public interface unchanged)
# ---------------------------------------------------------------------------

@dataclass
class DocContext:
    table_descriptions: Dict[str, str] = field(default_factory=dict)
    # {"purchase_orders": "Vendor POs issued for production..."}

    relationships: List[Dict] = field(default_factory=list)
    # [{"left_table": "purchase_orders", "left_column": "terms_fk",
    #   "right_table": "terms", "right_column": "term_id"}]

    column_hints: Dict[str, Dict[str, Dict]] = field(default_factory=dict)
    # {"purchase_orders": {"terms_fk": {"description": "...", "datatype": "int"}}}

    source_docs: List[str] = field(default_factory=list)
    # ["db-relationship-audit-v2.csv"]


async def check_eligibility(
    segment_text: str,
    segment_name: str,
    table_names: set,
    llm,
) -> dict:
    """LLM eligibility check using sampled excerpts spread across document."""
    n = len(segment_text)
    excerpts = [
        segment_text[:1000],
        segment_text[max(0, n // 2 - 500): n // 2 + 500],
        segment_text[max(0, n - 1000):],
    ]
    excerpt = "\n...\n".join(e for e in excerpts if e.strip())
    table_sample = ", ".join(list(table_names)[:100])
    print(f"[DOC_CONTEXT] check_eligibility: '{segment_name}' — sampled {len(excerpt)} chars from {n} total, {len(table_names)} known tables")

    prompt = f"""You are a database schema analyst.

Document name: {segment_name}
Document excerpts (start / middle / end samples):
{excerpt}

Known database tables (sample): {table_sample}

Does this document contain useful information for understanding database schema,
table relationships, column definitions, or foreign key relationships?"""

    try:
        structured_llm = llm.with_structured_output(EligibilityResult, method="function_calling")
        result: EligibilityResult = await structured_llm.ainvoke(prompt)
        logger.info("[DOC_CONTEXT] Eligibility LLM response for '%s': eligible=%s type=%s covers=%s",
                    segment_name, result.eligible, result.doc_type, result.covers_tables[:5])
        return result.model_dump()
    except Exception as e:
        logger.warning("[DOC_CONTEXT] Eligibility check failed for %s: %s", segment_name, e)
        print(f"[DOC_CONTEXT] ✗ Eligibility LLM call failed for '{segment_name}': {e}")
        return {"eligible": False, "doc_type": "unknown", "covers_tables": [], "reason": str(e)}


async def extract_structured_context(
    segment_text: str,
    segment_name: str,
    table_names: set,
    llm,
) -> DocContext:
    """Full LLM extraction of structured schema context from eligible document.

    Large segments are split into 60k-char chunks (6k overlap) so the full
    document is processed without truncation. Each chunk fires in parallel;
    results are merged and returned in DocContext.
    """
    table_list = ", ".join(sorted(table_names))
    chunks = prepare_sop_chunks(segment_text, chunk_size=_DOC_CHUNK_SIZE, overlap=_DOC_CHUNK_OVERLAP)
    if not chunks:
        chunks = [segment_text]
    total_chunks = len(chunks)
    print(
        f"[DOC_CONTEXT] extract_structured_context: '{segment_name}' — "
        f"{len(segment_text)} chars → {total_chunks} chunk(s), {len(table_names)} known tables"
    )

    structured_llm = llm.with_structured_output(ExtractionResult, method="function_calling")

    async def _extract_chunk(chunk_idx: int, chunk_text: str) -> tuple:
        chunk_label = f"chunk {chunk_idx + 1}/{total_chunks}" if total_chunks > 1 else "full document"
        prompt = f"""You are a database schema analyst.

Document: {segment_name} ({chunk_label})
Known database tables: {table_list}

Document content:
{chunk_text}

Extract ALL of the following that appear EXPLICITLY in this document:
1. Table descriptions/purposes
2. Foreign key relationships (left_table.left_column → right_table.right_column)
3. Column descriptions or data types

Rules:
- Only extract what is explicitly stated — do NOT infer or hallucinate
- Extract all relationship statements even if table or column names are partial or missing from the known tables list above
- Partial coverage is fine — only return what you find
- For relationships, identify: left_table, left_column, right_table, right_column, and optional reason/page/heading
- For column_hints, ALWAYS use this nested dict structure — never a list:
  {{"TableName": {{"column_name": {{"description": "...", "datatype": "..."}}}}}}
  If only the column name is known, use empty strings: {{"description": "", "datatype": ""}}"""
        try:
            result: ExtractionResult = await structured_llm.ainvoke(prompt)
            chunk_locator = {
                "document": segment_name,
                "chunk": chunk_idx + 1,
                "total_chunks": total_chunks,
            }
            extracted_rels = []
            for r in result.relationships:
                r_dict = r.model_dump()
                rel_loc = dict(chunk_locator)
                if r.page is not None:
                    rel_loc["page"] = r.page
                if r.heading:
                    rel_loc["heading"] = r.heading
                r_dict["_source_filename"] = segment_name
                r_dict["_source_locator"] = rel_loc
                extracted_rels.append(r_dict)

            return (
                result.table_descriptions,
                extracted_rels,
                {t: {c: h.model_dump() for c, h in cols.items()} for t, cols in result.column_hints.items()},
            )
        except Exception as e:
            logger.warning(
                "[DOC_CONTEXT] Chunk %d/%d extraction failed for '%s': %s",
                chunk_idx + 1, total_chunks, segment_name, e,
            )
            return {}, [], {}

    chunk_results = await asyncio.gather(
        *(_extract_chunk(i, c) for i, c in enumerate(chunks))
    )

    # Merge all chunk results — later chunks overwrite earlier for descriptions/hints
    # (overlap zone produces identical content so order doesn't matter)
    all_table_descs: Dict[str, str] = {}
    all_rels: List[Dict] = []
    all_col_hints: Dict[str, Dict] = {}

    for table_descs, rels, col_hints in chunk_results:
        all_table_descs.update(table_descs)
        all_rels.extend(rels)
        for table, cols in col_hints.items():
            if table not in all_col_hints:
                all_col_hints[table] = {}
            all_col_hints[table].update(cols)

    raw_rel_count = len(all_rels)
    print(
        f"[DOC_CONTEXT] LLM raw extraction for '{segment_name}' ({total_chunks} chunk(s)): "
        f"{raw_rel_count} relationships, {len(all_table_descs)} table_descriptions, "
        f"{len(all_col_hints)} column_hint tables"
    )

    processed_rels = []
    valid_count = 0
    unresolved_count = 0
    for r in all_rels:
        is_valid = (
            r.get("left_table") in table_names
            and r.get("right_table") in table_names
            and bool(r.get("left_column"))
            and bool(r.get("right_column"))
        )
        r["_valid_endpoint"] = is_valid
        if is_valid:
            valid_count += 1
        else:
            unresolved_count += 1
        processed_rels.append(r)

    if unresolved_count:
        print(f"[DOC_CONTEXT]   → {unresolved_count} relationship(s) have unresolved endpoints (preserved for Gate 1 review)")

    ctx = DocContext(
        table_descriptions={k: v for k, v in all_table_descs.items() if k in table_names},
        relationships=processed_rels,
        column_hints={k: v for k, v in all_col_hints.items() if k in table_names},
        source_docs=[segment_name],
    )
    print(
        f"[DOC_CONTEXT] ✓ Extracted from '{segment_name}': {len(ctx.relationships)} relationships ({valid_count} valid, {unresolved_count} unresolved), "
        f"{len(ctx.table_descriptions)} table descriptions, {len(ctx.column_hints)} tables with column hints"
    )
    if ctx.relationships:
        for r in ctx.relationships[:3]:
            print(f"[DOC_CONTEXT]   rel: {r.get('left_table')}.{r.get('left_column')} → {r.get('right_table')}.{r.get('right_column')} (valid={r.get('_valid_endpoint')})")
        if len(ctx.relationships) > 3:
            print(f"[DOC_CONTEXT]   ... and {len(ctx.relationships) - 3} more")
    logger.info(
        "[DOC_CONTEXT] Extraction complete for '%s': %d rels (%d valid, %d unresolved), %d table descs, %d col hint tables",
        segment_name, len(ctx.relationships), valid_count, unresolved_count, len(ctx.table_descriptions), len(ctx.column_hints),
    )
    return ctx


async def prepare_doc_context(
    sop_content: str,
    table_names: set,
    llm,
) -> Optional[DocContext]:
    """
    Main entry point. Splits sop_content into segments, runs eligibility
    checks in parallel, extracts from eligible docs, merges results.
    Returns None if no eligible documents found.
    """
    print(f"[DOC_CONTEXT] prepare_doc_context: sop_content={len(sop_content)} chars, {len(table_names)} known tables")
    if not sop_content or not table_names:
        print("[DOC_CONTEXT] No sop_content or table_names — skipping doc context extraction")
        return None

    # Split on "--- filename ---" separators injected by kb_creator Phase 2
    segments = []
    parts = re.split(r'\n*---\s+(.+?)\s+---\n', sop_content)
    # parts alternates: [pre_text, name1, content1, name2, content2, ...]
    i = 1
    while i < len(parts) - 1:
        name = parts[i].strip()
        content = parts[i + 1].strip()
        if content:
            segments.append((name, content))
        else:
            print(f"[DOC_CONTEXT] Skipping empty segment: '{name}'")
        i += 2

    if not segments:
        print("[DOC_CONTEXT] Could not split sop_content into segments — treating as single document")
        segments = [("sop_content", sop_content)]

    print(f"[DOC_CONTEXT] Found {len(segments)} document segment(s) in sop_content: {[s[0] for s in segments]}")
    for seg_name, seg_content in segments:
        print(f"[DOC_CONTEXT]   '{seg_name}': {len(seg_content)} chars")

    # Run eligibility checks in parallel
    print(f"[DOC_CONTEXT] Running {len(segments)} eligibility check(s) in parallel …")
    eligibility_results = await asyncio.gather(*[
        check_eligibility(content, name, table_names, llm)
        for name, content in segments
    ])

    eligible_segments = []
    for (name, content), result in zip(segments, eligibility_results):
        eligible = result.get("eligible", False)
        doc_type = result.get("doc_type", "unknown")
        reason = result.get("reason", "")
        print(f"[DOC_CONTEXT] Eligibility: {name} → eligible={eligible} type={doc_type} | {reason}")
        if eligible:
            eligible_segments.append((name, content))

    print(f"[DOC_CONTEXT] {len(eligible_segments)}/{len(segments)} segments eligible for extraction")

    if not eligible_segments:
        print("[DOC_CONTEXT] No eligible documents — doc_context=None")
        return None

    # Extract from eligible segments sequentially to avoid LLM rate limits
    contexts = []
    for name, content in eligible_segments:
        print(f"[DOC_CONTEXT] Extracting structured context from: {name}")
        ctx = await extract_structured_context(content, name, table_names, llm)
        contexts.append(ctx)

    # Merge all DocContexts
    print(f"[DOC_CONTEXT] Merging {len(contexts)} extracted context(s) …")
    merged = DocContext()
    for ctx in contexts:
        pre_rel = len(merged.relationships)
        pre_td = len(merged.table_descriptions)
        merged.table_descriptions.update(ctx.table_descriptions)
        merged.relationships.extend(ctx.relationships)
        for table, cols in ctx.column_hints.items():
            if table not in merged.column_hints:
                merged.column_hints[table] = {}
            merged.column_hints[table].update(cols)
        merged.source_docs.extend(ctx.source_docs)
        print(f"[DOC_CONTEXT]   merged '{ctx.source_docs[-1] if ctx.source_docs else '?'}': "
              f"+{len(merged.relationships) - pre_rel} rels, +{len(merged.table_descriptions) - pre_td} table descs")

    # Deduplicate relationships by (left_table, left_column, right_table, right_column)
    before_dedup = len(merged.relationships)
    seen: set = set()
    deduped = []
    for r in merged.relationships:
        key = (r["left_table"], r["left_column"], r["right_table"], r["right_column"])
        if key not in seen:
            seen.add(key)
            deduped.append(r)
    merged.relationships = deduped
    if before_dedup != len(deduped):
        print(f"[DOC_CONTEXT] Deduplication removed {before_dedup - len(deduped)} duplicate relationship(s)")

    print(f"[DOC_CONTEXT] ✓ Final merged doc_context: {len(merged.relationships)} relationships, {len(merged.table_descriptions)} table descriptions, {len(merged.column_hints)} tables with column hints")
    print(f"[DOC_CONTEXT] Source documents: {merged.source_docs}")
    logger.info("[DOC_CONTEXT] prepare_doc_context complete: %d rels, %d table descs, %d col-hint tables, sources=%s",
                len(merged.relationships), len(merged.table_descriptions), len(merged.column_hints), merged.source_docs)
    return merged


# ---------------------------------------------------------------------------
# Semantic Document Claim Extraction (Segment B3)
# ---------------------------------------------------------------------------


async def extract_semantic_claims_from_chunk(
    chunk_text: str,
    segment_name: str,
    chunk_idx: int,
    total_chunks: int,
    table_names: set,
    llm,
) -> SemanticClaimsResult:
    """Extract all 6 semantic claim types from a single document chunk."""
    table_list = ", ".join(sorted(table_names))
    chunk_label = f"chunk {chunk_idx + 1}/{total_chunks}" if total_chunks > 1 else "full document"

    prompt = f"""You are a business document analyst extracting structured metadata from an ERP system's documentation.

Document: {segment_name} ({chunk_label})
Known database tables: {table_list}

Document content:
{chunk_text}

Extract ALL of the following semantic items that appear EXPLICITLY in this document.
For each item, provide a `source_excerpt` — the verbatim sentence or phrase from the document that supports it.

1. **Metric definitions** (name, formula wording, grain, candidate dimension columns)
2. **KPI targets** (KPI name, target value, unit, period, linked metric reference)
3. **Business rules** (condition, outcome, scope, exceptions)
4. **Glossary definitions** (term, definition, synonyms, scope)
5. **Role mappings** (role, permissions, affected tables, affected rules)
6. **Flow states** (process name, state, transition, triggering condition)

Rules:
- Only extract what is EXPLICITLY stated — do NOT infer or hallucinate
- If a referenced table/column name is not in the known tables list, put it in `unresolved_refs` (for metrics) — do NOT drop the claim
- Partial coverage is fine — return only what you find
- Never include raw PII, sample data arrays, or full profile values in excerpts"""

    try:
        structured_llm = llm.with_structured_output(SemanticClaimsResult, method="function_calling")
        result: SemanticClaimsResult = await structured_llm.ainvoke(prompt)
        logger.info(
            "[DOC_CONTEXT] Semantic claims from '%s' %s: %d metrics, %d kpis, %d rules, %d glossary, %d roles, %d flows",
            segment_name, chunk_label,
            len(result.metric_definitions), len(result.kpi_targets),
            len(result.business_rules), len(result.glossary_definitions),
            len(result.role_semantics), len(result.flow_states),
        )
        return result
    except Exception as e:
        logger.warning("[DOC_CONTEXT] Semantic extraction failed for '%s' %s: %s", segment_name, chunk_label, e)
        return SemanticClaimsResult()


def _merge_semantic_results(results: List[SemanticClaimsResult]) -> SemanticClaimsResult:
    """Merge multiple SemanticClaimsResult by concatenating lists."""
    merged = SemanticClaimsResult()
    for r in results:
        merged.metric_definitions.extend(r.metric_definitions)
        merged.kpi_targets.extend(r.kpi_targets)
        merged.business_rules.extend(r.business_rules)
        merged.glossary_definitions.extend(r.glossary_definitions)
        merged.role_semantics.extend(r.role_semantics)
        merged.flow_states.extend(r.flow_states)
    return merged


async def extract_semantic_claims(
    segment_text: str,
    segment_name: str,
    table_names: set,
    llm,
) -> SemanticClaimsResult:
    """
    Extract typed semantic document claims from a document segment.
    Reuses the same chunking strategy as extract_structured_context.
    Returns a SemanticClaimsResult with per-item source_excerpts.
    """
    chunks = prepare_sop_chunks(segment_text, chunk_size=_DOC_CHUNK_SIZE, overlap=_DOC_CHUNK_OVERLAP)
    if not chunks:
        chunks = [segment_text]
    total_chunks = len(chunks)
    print(
        f"[DOC_CONTEXT] extract_semantic_claims: '{segment_name}' — "
        f"{len(segment_text)} chars → {total_chunks} chunk(s)"
    )

    chunk_results = await asyncio.gather(*[
        extract_semantic_claims_from_chunk(c, segment_name, i, total_chunks, table_names, llm)
        for i, c in enumerate(chunks)
    ])

    merged = _merge_semantic_results(list(chunk_results))

    total = (
        len(merged.metric_definitions) + len(merged.kpi_targets) +
        len(merged.business_rules) + len(merged.glossary_definitions) +
        len(merged.role_semantics) + len(merged.flow_states)
    )
    print(
        f"[DOC_CONTEXT] Semantic claims for '{segment_name}': {total} total "
        f"({len(merged.metric_definitions)} metrics, {len(merged.kpi_targets)} kpis, "
        f"{len(merged.business_rules)} rules, {len(merged.glossary_definitions)} glossary, "
        f"{len(merged.role_semantics)} roles, {len(merged.flow_states)} flows)"
    )
    return merged


async def extract_semantic_claims_from_documents(
    sop_content: str,
    table_names: set,
    llm,
) -> SemanticClaimsResult:
    """
    High-level entry: split sop_content, run eligibility, extract semantic claims
    from all eligible segments, and return merged SemanticClaimsResult.

    Mirrors prepare_doc_context's segment-split + eligibility + extraction flow,
    but for semantic claims instead of relationship/description extraction.
    """
    if not sop_content or not table_names:
        print("[DOC_CONTEXT] No sop_content or table_names — skipping semantic claim extraction")
        return SemanticClaimsResult()

    segments = []
    parts = re.split(r'\n*---\s+(.+?)\s+---\n', sop_content)
    i = 1
    while i < len(parts) - 1:
        name = parts[i].strip()
        content = parts[i + 1].strip()
        if content:
            segments.append((name, content))
        i += 2

    if not segments:
        segments = [("sop_content", sop_content)]

    eligibility_results = await asyncio.gather(*[
        check_eligibility(content, name, table_names, llm)
        for name, content in segments
    ])

    eligible_segments = []
    for (name, content), result in zip(segments, eligibility_results):
        if result.get("eligible", False):
            eligible_segments.append((name, content))

    if not eligible_segments:
        print("[DOC_CONTEXT] No eligible segments for semantic claim extraction")
        return SemanticClaimsResult()

    results = []
    for name, content in eligible_segments:
        print(f"[DOC_CONTEXT] Extracting semantic claims from: {name}")
        result = await extract_semantic_claims(content, name, table_names, llm)
        results.append(result)

    merged = _merge_semantic_results(results)

    total = (
        len(merged.metric_definitions) + len(merged.kpi_targets) +
        len(merged.business_rules) + len(merged.glossary_definitions) +
        len(merged.role_semantics) + len(merged.flow_states)
    )
    print(f"[DOC_CONTEXT] ✓ Final semantic claims: {total} total")
    return merged


# ---------------------------------------------------------------------------
# Persistence Helpers (convert extracted claims → upsert_claims dicts)
# ---------------------------------------------------------------------------


def _subject_key_for_claim(claim_type: str, claim: Any) -> str:
    """Generate a deterministic subject_key from a claim's fields."""
    tpl = _CLAIM_SUBJECT_KEY_TEMPLATES.get(claim_type, "")
    try:
        return tpl.format(**{k: str(v) for k, v in claim.model_dump().items() if isinstance(v, (str, int))})
    except (KeyError, AttributeError):
        return f"{claim_type}:{hash(str(claim.model_dump()))}"


def _claim_text_for_claim(claim_type: str, claim: Any) -> str:
    """Generate a human-readable claim_text from a claim."""
    d = claim.model_dump()
    if claim_type == "metric_definition":
        return f"Metric '{d.get('name')}': {d.get('formula_wording', '')}"
    if claim_type == "kpi_target":
        target = d.get('target_value') or '(unspecified)'
        return f"KPI '{d.get('kpi_name')}': target {target} {d.get('unit') or ''}"
    if claim_type == "business_rule":
        return f"Rule: IF {d.get('condition')} THEN {d.get('outcome')}"
    if claim_type == "glossary_definition":
        return f"Glossary '{d.get('term')}': {d.get('definition', '')}"
    if claim_type == "role_semantics":
        return f"Role '{d.get('role')}': {len(d.get('permissions', []))} permissions, {len(d.get('affected_tables', []))} tables"
    if claim_type == "flow_state":
        return f"Flow '{d.get('process_name')}' -> state '{d.get('state')}'"
    return str(d)


def prepare_semantic_claims_for_persistence(
    claims_result: SemanticClaimsResult,
    *,
    company_code: str,
    connection_id: int,
    run_id: str,
    doc_hash: str,
    source_locator: dict,
) -> List[Dict[str, Any]]:
    """
    Convert a SemanticClaimsResult into a list of claim dicts ready for
    claim_service.upsert_claims.

    Each dict matches the upsert_claim(…) keyword args.
    source_kind is always ClaimSourceKind.DOCUMENT.value.
    """
    from knowledge_base.governance.utils import generate_claim_id
    from knowledge_base.governance.constants import ClaimSourceKind

    source_kind = ClaimSourceKind.DOCUMENT.value
    claims: List[Dict[str, Any]] = []

    type_field_map = {
        "metric_definition": ("metric_definitions", MetricDefinitionClaim),
        "kpi_target": ("kpi_targets", KpiTargetClaim),
        "business_rule": ("business_rules", BusinessRuleClaim),
        "glossary_definition": ("glossary_definitions", GlossaryDefinitionClaim),
        "role_semantics": ("role_semantics", RoleSemanticsClaim),
        "flow_state": ("flow_states", FlowStateClaim),
    }

    for claim_type, (field_name, model_cls) in type_field_map.items():
        items = getattr(claims_result, field_name, [])
        for item in items:
            raw = item.model_dump() if isinstance(item, BaseModel) else item
            source_excerpt = raw.pop("source_excerpt", "")
            subject_key = _subject_key_for_claim(claim_type, item)
            claim_text = _claim_text_for_claim(claim_type, item)
            normalized_json = {k: v for k, v in raw.items() if k != "source_excerpt"}
            claim_id = generate_claim_id(doc_hash, source_locator, claim_type, subject_key)

            claims.append({
                "company_code": company_code,
                "connection_id": connection_id,
                "run_id": run_id,
                "claim_id": claim_id,
                "claim_type": claim_type,
                "subject_key": subject_key,
                "source_kind": source_kind,
                "claim_text": claim_text,
                "source_excerpt": source_excerpt,
                "source_doc_hash": doc_hash,
                "source_locator_json": source_locator,
                "normalized_json": normalized_json,
            })

    return claims
