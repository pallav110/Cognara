"""
Table Recommendation Service V2 - Production Table Recommendation Engine
Rebuilt from V3 with clean architecture.

Main entry points:
- refresh_connection_table_preferences(db, user, connection) -> Tuple[List[Dict], List[str]]
- get_connection_table_preferences(db, user_id, connection_id) -> List[Dict]
- apply_connection_table_selection(db, user, connection, selected_tables) -> List[Dict]
- refresh_connection_table_preferences_for_user(connection_id, user_id) -> None
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from typing import Any, Dict, List, Optional, Sequence, Tuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from config.database import db_manager
from core.connection_pool import connection_pool
from models import (
    Company,
    CompanyConfig,
    CompanyConfigDocument,
    Connection,
    ConnectionTablePreference,
    OrganizationOnboardingProfile,
    User,
)
from services.connection_metadata_service import ensure_connection_table_metadata
from services.document_context import get_company_context_block
from services.llm_provider import get_llm
from services.persona_service import get_user_department_context_map
from services.tres_proxy import is_remote_query_proxy_connection
from utils.db_helpers import (
    get_mongodb_collections,
    get_mysql_tables,
    get_postgres_tables,
)

logger = logging.getLogger(__name__)

# ============================================================================
# HELPER FUNCTIONS
# ============================================================================

def _table_name_key(value: Optional[str]) -> str:
    """Normalize table name for comparison."""
    return str(value or "").strip().lower()


def _normalize_table_entries(
    connection: Connection,
    raw_tables: Sequence[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Normalize table entries from database query."""
    entries: List[Dict[str, Any]] = []
    for raw in raw_tables:
        table_name = raw.get("name")
        if not table_name:
            continue
        entries.append({
            "table_name": str(table_name),
            "database_name": raw.get("schema") or getattr(connection, "database", None),
            "schema_name": raw.get("schema"),
            "table_comment": raw.get("tableComment") or raw.get("comment"),
        })
    return entries


async def _ensure_connection_pool(connection: Connection) -> None:
    """Ensure connection pool is initialized."""
    if is_remote_query_proxy_connection(connection):
        return
    connection_details = {
        "type": connection.type,
        "host": connection.host,
        "port": connection.port,
        "database": connection.database,
        "username": connection.username,
        "encrypted_password": connection.encrypted_password,
    }
    await connection_pool.establish_connection(connection.id, connection_details)


async def _fetch_live_tables(connection: Connection) -> List[Dict[str, Any]]:
    """Fetch tables from live database connection."""
    if is_remote_query_proxy_connection(connection):
        return []
    await _ensure_connection_pool(connection)
    if connection.id not in connection_pool.pools:
        return []
    pool_info = connection_pool.pools[connection.id]
    db_type = (connection.type or "").lower()

    def fetch_sync() -> List[Dict[str, Any]]:
        if db_type == "mongodb":
            return get_mongodb_collections(pool_info["pool"], connection.database)
        with pool_info["pool"].connect() as pool_conn:
            if db_type == "postgresql":
                return get_postgres_tables(pool_conn, getattr(connection, "schema_name", None))
            if db_type == "mysql":
                return get_mysql_tables(pool_conn, connection.database)
        return []

    raw_tables = await asyncio.to_thread(fetch_sync)
    return _normalize_table_entries(connection, raw_tables)


def _normalize_metadata_table_entries(
    connection: Connection,
    metadata_tables: Sequence[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Normalize table entries from metadata."""
    entries: List[Dict[str, Any]] = []
    for raw in metadata_tables:
        table_name = raw.get("table_name")
        if not table_name:
            continue
        entries.append({
            "table_name": str(table_name),
            "database_name": raw.get("database_name") or getattr(connection, "database", None),
            "schema_name": raw.get("schema_name"),
            "table_comment": raw.get("table_comment"),
        })
    return entries


def _dedupe_table_entries(
    table_entries: Sequence[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Deduplicate table entries."""
    deduped: Dict[str, Dict[str, Any]] = {}
    for raw_entry in table_entries:
        table_name = str(raw_entry.get("table_name") or "").strip()
        table_key = _table_name_key(table_name)
        if not table_key:
            continue
        entry = {
            "table_name": table_name,
            "database_name": raw_entry.get("database_name"),
            "schema_name": raw_entry.get("schema_name"),
            "table_comment": raw_entry.get("table_comment"),
        }
        existing = deduped.get(table_key)
        if existing is None:
            deduped[table_key] = entry
            continue
        if not existing.get("table_comment") and entry.get("table_comment"):
            existing["table_comment"] = entry["table_comment"]
        if not existing.get("schema_name") and entry.get("schema_name"):
            existing["schema_name"] = entry["schema_name"]
        if not existing.get("database_name") and entry.get("database_name"):
            existing["database_name"] = entry["database_name"]
    return sorted(deduped.values(), key=lambda item: _table_name_key(item.get("table_name")))


# ============================================================================
# PROMPT BUILDER
# ============================================================================

def _build_recommendation_prompt(
    persona: str,
    general_prompt: str,
    technical_prompt: str,
    sop_docs: List[str],
    config_documents: List[Dict[str, Any]],
    tables: List[Dict[str, Any]],
    *,
    connection_type: str = "",
) -> str:
    """Build recommendation prompt. Gracefully handles missing context — falls back to
    pure table-name analysis when persona / prompts / SOPs are not available."""

    # ── Context availability flags ───────────────────────────────────────────
    has_persona        = bool(persona and persona.strip())
    has_general        = bool(general_prompt and general_prompt.strip())
    has_technical      = bool(technical_prompt and technical_prompt.strip())
    has_sop            = any(s and s.strip() for s in sop_docs)
    has_config_docs    = bool(config_documents)
    has_any_context    = has_persona or has_general or has_technical or has_sop or has_config_docs

    # ── SOP section ──────────────────────────────────────────────────────────
    sop_parts = []
    for i, sop in enumerate(sop_docs, 1):
        if sop and sop.strip():
            sop_parts.append(f"--- SOP Document {i} ---\n{sop.strip()}")
    sop_section = "\n\n".join(sop_parts) if sop_parts else "Not provided."

    # ── Config docs section ──────────────────────────────────────────────────
    config_docs_section = ""
    if config_documents:
        config_docs_section = "\n\nCONFIG DOCUMENTS (Extracted Content):\n"
        for i, doc in enumerate(config_documents, 1):
            file_name = doc.get("file_name", "Unknown")
            content = doc.get("content", "")
            content_length = doc.get("content_length", 0)
            config_docs_section += f"\n--- Config Document {i}: {file_name} ({content_length} chars) ---\n"
            config_docs_section += f"{content[:2000]}\n" if content else "[No content available]\n"

    # ── Tables section ───────────────────────────────────────────────────────
    entity_label = "COLLECTIONS" if str(connection_type or "").lower() == "mongodb" else "TABLES"
    tables_section = f"AVAILABLE {entity_label}:\n"
    for table in tables:
        table_name = table.get("table_name", "")
        schema     = table.get("schema_name", "")
        comment    = table.get("table_comment", "")
        if schema:
            tables_section += f"\n- {schema}.{table_name}: {comment or 'No description'}"
        else:
            tables_section += f"\n- {table_name}: {comment or 'No description'}"

    # ── Context block (shown only when at least one piece is available) ──────
    if has_any_context:
        context_block = f"""USER PERSONA:
{persona if has_persona else "Not provided — treat as a general business user."}

BUSINESS GOAL (General Prompt):
{general_prompt if has_general else "Not provided — infer likely goals from the table names and schema structure."}

TECHNICAL CONTEXT:
{technical_prompt if has_technical else "Not provided."}

STANDARD OPERATING PROCEDURES & COMPANY DOCUMENTATION:
{sop_section}{config_docs_section}"""
        analysis_instruction = (
            "1. Analyze all available context (persona, business goal, technical context, SOPs, config docs).\n"
            "2. Extract KEY TERMS and KEYWORDS from every piece of context provided.\n"
            "3. For each table, match its name and description against those keywords."
        )
        matched_terms_note = (
            "- matched_terms MUST be populated for every table (extract from all available context)"
        )
    else:
        context_block = "BUSINESS CONTEXT: Not provided — perform general-purpose schema analysis."
        analysis_instruction = (
            "1. No business context was provided. Analyse the table names and descriptions alone.\n"
            "2. Infer each table's purpose from its name (e.g. 'orders' → transactional, 'users' → master data).\n"
            "3. Use common database naming conventions and domain knowledge to judge relevance."
        )
        matched_terms_note = (
            "- matched_terms should list keywords inferred from the table name itself (e.g. 'order', 'status', 'date')"
        )

    expert = (
        "You are a MongoDB expert selecting the most relevant collections from a catalog."
        if str(connection_type or "").lower() == "mongodb"
        else "You are a database expert selecting the most relevant tables from a schema."
    )
    prompt = f"""{expert}

{context_block}

{tables_section}

TASK:
{analysis_instruction}
4. Be GENEROUS and COMPREHENSIVE — include tables that could plausibly support any analytical or operational use.
5. Mark tables as:
   - is_recommended: true if the table could possibly be useful (be inclusive, not restrictive)
   - is_selected: true if the table is a core/essential table (target 20-40% of total tables)
6. Provide a relevance_score (0-100):
   - SELECTED tables MUST score 70-100
   - RECOMMENDED but NOT selected tables MUST score 40-69
   - NOT recommended tables MUST score 0-39
7. Provide a ONE-LINE table_comment describing the table's purpose.
8. Explain why each table is recommended (or not).
9. List matched_terms for every table.

IMPORTANT GUIDELINES:
- ALL tables must appear in the response (even if not recommended)
- is_selected should cover 20-40% of total tables
- is_recommended should cover 40-60% of total tables
- table_comment MUST be a concise one-liner describing what the table stores/represents
- relevance_score MUST respect the ranges above — selected always scores higher than non-selected
- Think about indirect relationships: tables that feed into other tables are valuable
- Include reference/lookup tables that provide context
- Only exclude tables that are clearly temporary, test, or deprecated
- When no description exists, infer purpose from the table name
- Return ONLY valid JSON, no other text

SCORING RULES (CRITICAL):
- is_selected=true → relevance_score MUST be 70-100
- is_recommended=true AND is_selected=false → relevance_score MUST be 40-69
- is_recommended=false → relevance_score MUST be 0-39

{matched_terms_note}

TABLE COMMENT EXAMPLES:
- "Stores all customer contact information and account details"
- "Contains individual sales transactions with amounts and dates"
- "Lookup table for product categories and classifications"
- "Tracks inventory levels across warehouse locations"

Return JSON in this exact format:
{{
  "recommendations": [
    {{
      "table_name": "string",
      "database_name": "string",
      "schema_name": "string",
      "table_comment": "one-line description of table purpose",
      "is_recommended": boolean,
      "is_selected": boolean,
      "relevance_score": number (0-100, with scoring rules above),
      "recommendation_reason": "string",
      "matched_terms": ["keyword1", "keyword2", "keyword3"]
    }}
  ]
}}
"""
    return prompt


# ============================================================================
# LLM CALL
# ============================================================================

async def _call_llm_for_recommendations(prompt: str) -> str:
    """Call LLM with recommendation prompt and return response."""
    try:
        llm = get_llm()
        response = await llm.ainvoke(prompt)
        content = response.content if hasattr(response, "content") else str(response)
        return content
    except Exception as e:
        logger.error(f"LLM call failed: {e}")
        return ""


# ============================================================================
# PARSE LLM RESPONSE
# ============================================================================

def _parse_llm_recommendations(
    response: str, tables: List[Dict[str, Any]]
) -> Dict[str, Dict[str, Any]]:
    """Parse LLM JSON response into recommendations dict."""
    try:
        if not response or not response.strip():
            logger.warning("Empty LLM response")
            return {}

        # Strip markdown code fences (```json ... ``` or ``` ... ```) before parsing
        stripped = response.strip()
        if stripped.startswith("```"):
            stripped = stripped.split("\n", 1)[-1]
            stripped = stripped.rsplit("```", 1)[0].strip()
        data = json.loads(stripped)
        recommendations = data.get("recommendations", [])
        result = {}
        for rec in recommendations:
            table_name = rec.get("table_name", "")
            if table_name:
                result[table_name] = {
                    "is_recommended": rec.get("is_recommended", False),
                    "is_selected": rec.get("is_selected", False),
                    "relevance_score": rec.get("relevance_score", 0),
                    "recommendation_reason": rec.get("recommendation_reason", ""),
                    "matched_terms": rec.get("matched_terms", []),
                }
        return result
    except json.JSONDecodeError as e:
        logger.error(f"Failed to parse LLM response: {e}")
        return {}
    except Exception as e:
        logger.error(f"Error parsing recommendations: {e}")
        return {}


# ============================================================================
# ENRICHMENT FUNCTION
# ============================================================================

def _enrich_recommendations_with_annotations(
    recommendations: List[Dict[str, Any]],
    table_annotations: List[Dict[str, Any]],
    column_annotations: List[Dict[str, Any]],
    relationship_annotations: List[Dict[str, Any]],
    *,
    skip_sql_joins: bool = False,
) -> List[Dict[str, Any]]:
    """
    Enrich recommendations with agent annotations.
    
    Annotations are KB records from agents with structure:
    - table_annotations: Agent 1 KB records with structureddata.tablename and annotations.businesspurpose
    - column_annotations: Agent 2 KB records with structureddata.table/column
    - relationship_annotations: Agent 3 KB records with structureddata.left_table/right_table/joinsql
    
    Args:
        recommendations: Base recommendations from LLM
        table_annotations: Table KB records from Agent 1
        column_annotations: Column KB records from Agent 2
        relationship_annotations: Join KB records from Agent 3
        skip_sql_joins: When True (MongoDB), skip SQL JOIN enrichment — catalog/rules first.
    
    Returns:
        Enriched recommendations with metadata
    """
    print(f"\n[ENRICHMENT DEBUG] Starting enrichment process")
    print(f"[ENRICHMENT DEBUG] Input recommendations count: {len(recommendations)}")
    print(f"[ENRICHMENT DEBUG] Table annotations count: {len(table_annotations)}")
    print(f"[ENRICHMENT DEBUG] Column annotations count: {len(column_annotations)}")
    print(f"[ENRICHMENT DEBUG] Relationship annotations count: {len(relationship_annotations)}")
    if skip_sql_joins:
        print("[ENRICHMENT DEBUG] skip_sql_joins=True — not attaching SQL joinsql enrichment")
        relationship_annotations = []
    
    # Debug: Print sample annotation structures
    if table_annotations:
        print(f"[ENRICHMENT DEBUG] Sample table annotation keys: {list(table_annotations[0].keys())}")
        print(f"[ENRICHMENT DEBUG] Sample table annotation: {str(table_annotations[0])[:200]}...")
    if column_annotations:
        print(f"[ENRICHMENT DEBUG] Sample column annotation keys: {list(column_annotations[0].keys())}")
        print(f"[ENRICHMENT DEBUG] Sample column annotation: {str(column_annotations[0])[:200]}...")
    if relationship_annotations:
        print(f"[ENRICHMENT DEBUG] Sample relationship annotation keys: {list(relationship_annotations[0].keys())}")
        print(f"[ENRICHMENT DEBUG] Sample relationship annotation: {str(relationship_annotations[0])[:200]}...")
    
    # ========== BUILD TABLE DESCRIPTION MAP ==========
    # Extract from Agent 1 KB records: structureddata.tablename -> annotations.businesspurpose
    table_desc_map = {}
    for t in table_annotations:
        try:
            structured = t.get("structureddata", {})
            table_name = structured.get("tablename", "")
            annotations = structured.get("annotations", {})
            description = annotations.get("businesspurpose", "")
            
            if table_name and description:
                table_desc_map[table_name.lower()] = description
                print(f"[ENRICHMENT DEBUG] Table '{table_name}': {description[:60]}...")
            else:
                print(f"[ENRICHMENT DEBUG] Skipped table annotation - tablename='{table_name}', has_desc={bool(description)}")
        except Exception as e:
            print(f"[ENRICHMENT DEBUG] Error parsing table annotation: {e}")
    
    print(f"[ENRICHMENT DEBUG] Built table_desc_map with {len(table_desc_map)} entries")
    
    # ========== BUILD COLUMN MAP ==========
    # Extract from Agent 2 KB records: structureddata.table/column + embeddingtext
    column_map = {}  # {table_name: {column_name: {datatype, description}}}
    for col in column_annotations:
        try:
            structured = col.get("structureddata", {})
            table = structured.get("table", "")
            column_name = structured.get("column", "")
            datatype = structured.get("datatype", "")
            # Get LLM-generated embedding text as description
            embedding_text = col.get("embeddingtext", "")
            
            if table and column_name:
                table_lower = table.lower()
                if table_lower not in column_map:
                    column_map[table_lower] = {}
                # Store column with datatype AND LLM-generated description
                column_map[table_lower][column_name] = {
                    "datatype": datatype,
                    "description": embedding_text or f"{datatype}",  # Fallback to datatype if no embedding text
                }
                print(f"[ENRICHMENT DEBUG] Column '{table}.{column_name}': {datatype} - {embedding_text[:60] if embedding_text else 'no description'}...")
            else:
                print(f"[ENRICHMENT DEBUG] Skipped column annotation - table='{table}', column='{column_name}'")
        except Exception as e:
            print(f"[ENRICHMENT DEBUG] Error parsing column annotation: {e}")
    
    print(f"[ENRICHMENT DEBUG] Built column_map with {len(column_map)} tables")
    for table_name, cols in column_map.items():
        print(f"[ENRICHMENT DEBUG]   Table '{table_name}': {len(cols)} columns")
        for col_name, col_info in cols.items():
            print(f"[ENRICHMENT DEBUG]     Column '{col_name}' ({col_info.get('datatype', '')}): {col_info.get('description', '')}")
    
    # ========== BUILD JOIN MAP ==========
    # Extract from Agent 3 KB records: structureddata fields → full join entry
    join_map = {}  # {source_table_lower: [join_entry, ...]}
    for rel in relationship_annotations:
        try:
            structured = rel.get("structureddata", {})
            left_table = structured.get("left_table", "")
            right_table = structured.get("right_table", "")
            left_column = structured.get("left_column", "")
            right_column = structured.get("right_column", "")
            join_sql = structured.get("joinsql", "")
            join_type = structured.get("jointype", "INNER")
            edge_type = structured.get("edgetype", "")
            annotations = structured.get("annotations", {})
            confidence_reason = annotations.get("confidence_reason", "")

            if left_table and right_table:
                left_lower = left_table.lower()
                if left_lower not in join_map:
                    join_map[left_lower] = []

                # Use inputhash (content hash) as join_id — same formula as _normalize_join
                # in connections.py so the ID matches what the edit/delete endpoints expect.
                join_id = rel.get("inputhash") or hashlib.md5(
                    f"{left_table}:{left_column}:{right_table}:{right_column}".encode()
                ).hexdigest()

                join_info = {
                    "join_id":      join_id,
                    "left_table":   left_table,
                    "right_table":  right_table,
                    "left_column":  left_column,
                    "right_column": right_column,
                    "join_sql":     join_sql or f"LEFT JOIN {right_table} ON {left_table}.{left_column} = {right_table}.{right_column}",
                    "join_type":    join_type,
                    "edge_type":    edge_type,
                    "join_desc":    confidence_reason or f"Join to {right_table}",
                    "target_table": right_table,
                    "source":       rel.get("sourceagent", "agent3"),
                }
                join_map[left_lower].append(join_info)

                # Also add to right table so it sees the join as incoming
                right_lower = right_table.lower()
                if right_lower not in join_map:
                    join_map[right_lower] = []
                join_map[right_lower].append(join_info)

                print(f"[ENRICHMENT DEBUG] Join: {left_table}.{left_column} -> {right_table}.{right_column}")
            else:
                print(f"[ENRICHMENT DEBUG] Skipped relationship annotation - left_table='{left_table}', right_table='{right_table}'")
        except Exception as e:
            print(f"[ENRICHMENT DEBUG] Error parsing relationship annotation: {e}")
    
    print(f"[ENRICHMENT DEBUG] Built join_map with {len(join_map)} tables having joins")
    for table_name, joins in list(join_map.items())[:3]:
        print(f"[ENRICHMENT DEBUG]   Table '{table_name}': {len(joins)} joins")
    
    # ========== ENRICH RECOMMENDATIONS ==========
    enriched = []
    for rec in recommendations:
        table_name = rec.get("table_name", "").lower()
        
        enriched_rec = dict(rec)
        enriched_rec["table_desc"] = table_desc_map.get(table_name)
        assigned_columns = column_map.get(table_name, {})
        enriched_rec["columns"] = assigned_columns
        enriched_rec["joins"] = join_map.get(table_name, [])

        print(f"[ENRICHMENT DEBUG] Assigning to '{table_name}': {len(assigned_columns)} columns")
        for col_name, col_info in assigned_columns.items():
            print(f"[ENRICHMENT DEBUG]   -> '{col_name}' ({col_info.get('datatype', '')}): {col_info.get('description', '')}")

        enriched.append(enriched_rec)
    
    print(f"\n[ENRICHMENT DEBUG] Enrichment complete: {len(enriched)} recommendations enriched")
    print(f"[ENRICHMENT DEBUG] Sample enriched recommendations:")
    for idx, sample in enumerate(enriched[:3], 1):
        print(f"  [{idx}] {sample.get('table_name')}")
        print(f"      - table_desc: {sample.get('table_desc')[:50] if sample.get('table_desc') else 'None'}...")
        print(f"      - columns: {len(sample.get('columns', {}))} columns")
        print(f"      - joins: {len(sample.get('joins', []))} joins")
    
    return enriched


def _build_column_annotations_from_schema_info(
    raw_metadata_tables: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Convert schema_info.columns (from connection_table_metadata) into the column_annotations
    format expected by _enrich_recommendations_with_annotations. Used as a fallback for
    excel/gsheet connections when KB pipeline artifacts have no column records yet."""
    annotations: List[Dict[str, Any]] = []
    for table in raw_metadata_tables:
        table_name = table.get("table_name", "")
        if not table_name:
            continue
        schema_info = table.get("schema_info") or {}
        for col in schema_info.get("columns") or []:
            col_name = col.get("name", "")
            if not col_name:
                continue
            annotations.append({
                "structureddata": {
                    "table": table_name,
                    "column": col_name,
                    "datatype": col.get("type", ""),
                },
                "embeddingtext": col.get("comment") or col.get("type") or "",
            })
    return annotations


# ============================================================================
# MAIN PUBLIC FUNCTIONS
# ============================================================================

async def recommend_tables(
    db: AsyncSession,
    *,
    user: User,
    connection: Connection,
    company_code: Optional[str] = None,
    enrich_with_annotations: bool = False,
    table_annotations: Optional[List[Dict[str, Any]]] = None,
    column_annotations: Optional[List[Dict[str, Any]]] = None,
    relationship_annotations: Optional[List[Dict[str, Any]]] = None,
    table_filter: Optional[List[str]] = None,
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """
    Get LLM-based table recommendations.

    Returns:
        Tuple of (recommendations list, debug logs list)
    """
    logger.info(f"[V2] Starting recommend_tables for user {user.id}, connection {connection.id}")
    print(f"[V2] Starting recommend_tables for user {user.id}, connection {connection.id}")
    
    debug_logs = []

    # Resolve company code
    if not company_code:
        company_code = getattr(user, "company_id", None) or ""
    company_code = company_code.strip()

    print(f"[DEBUG] Company code: {company_code}")
    debug_logs.append(f"Company code: {company_code}")

    _raw_metadata_tables: List[Dict[str, Any]] = []  # preserved for file-connection column fallback

    # Fetch tables — prefer pipeline-provided annotations over a live info_schema scan.
    # Agent 1 already parsed every table; refetching costs ~7s on remote DBs with 200+ tables.
    is_proxy_connection = is_remote_query_proxy_connection(connection)
    if table_annotations:
        tables = []
        for t in table_annotations:
            structured = t.get("structureddata", {}) if isinstance(t, dict) else {}
            annotations = structured.get("annotations", {}) if isinstance(structured, dict) else {}
            table_name = structured.get("tablename") or t.get("table_name")
            if not table_name:
                continue
            tables.append({
                "table_name": str(table_name),
                "database_name": getattr(connection, "database", None),
                "schema_name": None,
                "table_comment": annotations.get("businesspurpose") if isinstance(annotations, dict) else None,
            })
    elif is_proxy_connection:
        metadata_bundle = await ensure_connection_table_metadata(db, user=user, connection=connection)
        _raw_metadata_tables = metadata_bundle.get("tables", [])
        tables = _normalize_metadata_table_entries(connection, _raw_metadata_tables)
    else:
        tables = await _fetch_live_tables(connection)

    tables = _dedupe_table_entries(tables)
    if table_filter:
        _filter_set = {t.lower() for t in table_filter}
        tables = [t for t in tables if t.get("table_name", "").lower() in _filter_set]
        debug_logs.append(f"table_filter applied: {len(tables)} of {len(table_filter)} requested tables matched")
    print(f"[DEBUG] DDL LOADED: {len(tables)} tables fetched")
    debug_logs.append(f"Fetched {len(tables)} tables")

    # Load company config
    config_result = await db.execute(
        select(CompanyConfig)
        .options(
            load_only(
                CompanyConfig.id,
                CompanyConfig.company_code,
                CompanyConfig.general_prompt,
                CompanyConfig.technical_prompt,
                CompanyConfig.prompt,
            )
        )
        .where(CompanyConfig.company_code == company_code)
    )
    config = config_result.scalar_one_or_none()

    general_prompt = ""
    technical_prompt = ""
    if config:
        general_prompt = getattr(config, "general_prompt", None) or getattr(config, "prompt", None) or ""
        technical_prompt = getattr(config, "technical_prompt", None) or ""
        print(f"[DEBUG] GENERAL PROMPT LOADED: {len(general_prompt)} chars")
        print(f"[DEBUG] TECHNICAL PROMPT LOADED: {len(technical_prompt)} chars")
        debug_logs.append(f"Config found: general_prompt={len(general_prompt)} chars, technical_prompt={len(technical_prompt)} chars")
    else:
        print(f"[DEBUG] CONFIG NOT FOUND for company_code='{company_code}'")
        debug_logs.append(f"Config NOT found for company_code='{company_code}'")

    # Load config documents
    docs_result = await db.execute(
        select(CompanyConfigDocument)
        .options(
            load_only(
                CompanyConfigDocument.id,
                CompanyConfigDocument.file_name,
                CompanyConfigDocument.context_status,
            )
        )
        .where(CompanyConfigDocument.company_code == company_code)
        .order_by(CompanyConfigDocument.created_at.asc())
    )
    config_documents_rows = docs_result.scalars().all()

    config_documents = []
    for doc in config_documents_rows:
        doc_info = {
            "id": getattr(doc, "id", None),
            "file_name": getattr(doc, "file_name", None),
            "context_status": getattr(doc, "context_status", None),
        }

        # Extract content from Qdrant
        try:
            doc_content = await get_company_context_block(db, company_code, query_text=doc_info['file_name'])
            if doc_content:
                doc_info["content"] = doc_content
                doc_info["content_length"] = len(doc_content)
            else:
                doc_info["content"] = ""
                doc_info["content_length"] = 0
        except Exception as e:
            logger.warning(f"Failed to extract content for {doc_info['file_name']}: {e}")
            doc_info["content"] = ""
            doc_info["content_length"] = 0

        config_documents.append(doc_info)

    print(f"[DEBUG] CONFIG DOCS LOADED: {len(config_documents)} documents")
    for doc in config_documents:
        print(f"  - {doc.get('file_name')}: {doc.get('content_length')} chars")
    debug_logs.append(f"Loaded {len(config_documents)} config documents")

    # Load SOP docs
    sop_docs_content = await get_company_context_block(db, company_code)
    sop_docs = [sop_docs_content] if sop_docs_content else []
    print(f"[DEBUG] SOP DOCS LOADED: {len(sop_docs_content or '')} chars")
    debug_logs.append(f"SOP docs: {len(sop_docs_content or '')} chars")

    # Build user persona
    department_map = await get_user_department_context_map(db, user_ids=[user.id], company_code=company_code)
    department_context = department_map.get(user.id, {})
    user_roles = user.get_roles() if hasattr(user, "get_roles") else []
    persona = f"Department: {department_context.get('department_name', 'Unknown')}, Role: {', '.join(user_roles or ['User'])}"
    print(f"[DEBUG] USER PERSONA: {persona}")
    debug_logs.append(f"Persona: {persona}")

    # Build prompt
    print(f"[DEBUG] Building LLM prompt...")
    debug_logs.append("Building LLM prompt...")
    prompt = _build_recommendation_prompt(
        persona,
        general_prompt,
        technical_prompt,
        sop_docs,
        config_documents,
        tables,
        connection_type=str(getattr(connection, "type", "") or ""),
    )
    print(f"[DEBUG] PROMPT BUILT: {len(prompt)} chars")
    debug_logs.append(f"Prompt built: {len(prompt)} chars")

    # Call LLM
    print(f"[DEBUG] Calling LLM...")
    debug_logs.append("Calling LLM...")
    llm_response = await _call_llm_for_recommendations(prompt)
    print(f"[DEBUG] LLM RESPONSE RECEIVED: {len(llm_response)} chars")
    debug_logs.append(f"LLM response: {len(llm_response)} chars")

    # Parse recommendations
    recommendations_dict = _parse_llm_recommendations(llm_response, tables)
    print(f"[DEBUG] RECOMMENDATIONS PARSED: {len(recommendations_dict)} tables recommended")
    debug_logs.append(f"Parsed {len(recommendations_dict)} recommendations")

    # Build final recommendations list
    recommendations = []
    for table in tables:
        table_name = table.get("table_name", "")
        rec = recommendations_dict.get(table_name, {})

        recommendations.append({
            "table_name": table_name,
            "database_name": table.get("database_name"),
            "schema_name": table.get("schema_name"),
            "table_comment": table.get("table_comment"),
            "is_recommended": rec.get("is_recommended", False),
            "is_selected": rec.get("is_selected", False),
            "relevance_score": rec.get("relevance_score", 0),
            "recommendation_reason": rec.get("recommendation_reason", ""),
            "matched_terms": rec.get("matched_terms", []),
        })

    # Load annotations from MySQL governance tables (KBKnowledgeEntity & KBKnowledgeRelationship)
    # falling back to kb_pipeline_artifacts when not provided by caller
    if not table_annotations and not column_annotations and not relationship_annotations:
        try:
            from models import KBKnowledgeEntity, KBKnowledgeRelationship

            # Query current/active entities for this connection & company
            stmt_ent = select(KBKnowledgeEntity).where(
                KBKnowledgeEntity.company_code == str(company_code),
                KBKnowledgeEntity.connection_id.in_([connection.id, 0]),
                KBKnowledgeEntity.governance_state != "rejected",
            ).order_by(
                KBKnowledgeEntity.connection_id.desc(),
                KBKnowledgeEntity.is_current.desc(),
                KBKnowledgeEntity.updated_at.desc(),
            )
            ent_rows = (await db.execute(stmt_ent)).scalars().all()

            if ent_rows:
                table_map = {}
                col_map = {}
                for e in ent_rows:
                    if e.entity_type == "table" and e.table_name:
                        tbl_key = e.table_name.lower()
                        if tbl_key not in table_map:
                            table_map[tbl_key] = {
                                "type": "table",
                                "table_name": e.table_name,
                                "structureddata": {
                                    "tablename": e.table_name,
                                    "annotations": {
                                        "businesspurpose": e.approved_description or e.ai_description or e.source_description or ""
                                    }
                                }
                            }
                    elif e.entity_type == "column" and e.table_name and e.column_name:
                        col_key = f"{e.table_name.lower()}||{e.column_name.lower()}"
                        if col_key not in col_map:
                            col_map[col_key] = {
                                "type": "column",
                                "structureddata": {
                                    "table": e.table_name,
                                    "column": e.column_name,
                                    "datatype": e.data_type or "",
                                },
                                "embeddingtext": e.approved_description or e.ai_description or e.source_description or (e.data_type or "")
                            }
                table_annotations = list(table_map.values())
                column_annotations = list(col_map.values())

            stmt_rel = select(KBKnowledgeRelationship).where(
                KBKnowledgeRelationship.company_code == str(company_code),
                KBKnowledgeRelationship.connection_id.in_([connection.id, 0]),
                KBKnowledgeRelationship.governance_state != "rejected",
            ).order_by(
                KBKnowledgeRelationship.connection_id.desc(),
                KBKnowledgeRelationship.is_current.desc(),
                KBKnowledgeRelationship.updated_at.desc(),
            )
            rel_rows = (await db.execute(stmt_rel)).scalars().all()

            if rel_rows:
                rel_map = {}
                for r in rel_rows:
                    if r.left_table and r.right_table and r.left_column and r.right_column:
                        rel_key = f"{r.left_table.lower()}:{r.left_column.lower()}:{r.right_table.lower()}:{r.right_column.lower()}"
                        if rel_key not in rel_map:
                            rel_map[rel_key] = {
                                "type": "join",
                                "inputhash": r.record_key or rel_key,
                                "sourceagent": "governed_pipeline",
                                "structureddata": {
                                    "left_table": r.left_table,
                                    "left_column": r.left_column,
                                    "right_table": r.right_table,
                                    "right_column": r.right_column,
                                    "joinsql": r.join_sql or f"{r.left_table}.{r.left_column} = {r.right_table}.{r.right_column}",
                                    "jointype": r.join_type or "INNER",
                                    "edgetype": r.relationship_type or "INFERRED",
                                    "annotations": {"confidence_reason": r.reason or ""}
                                }
                            }
                relationship_annotations = list(rel_map.values())

            print(f"[DEBUG] Loaded MySQL governed records: "
                  f"tables={len(table_annotations or [])} columns={len(column_annotations or [])} joins={len(relationship_annotations or [])}")
            debug_logs.append(f"Loaded MySQL governed records: tables={len(table_annotations or [])} "
                              f"columns={len(column_annotations or [])} joins={len(relationship_annotations or [])}")

            # Fall back to legacy kb_pipeline_artifacts if no records were found in KBKnowledgeEntity/KBKnowledgeRelationship
            if not table_annotations and not column_annotations and not relationship_annotations:
                from knowledge_base.storage.artifact_store import load_kb_records_db
                all_kb_records = await load_kb_records_db(db, str(company_code), 0)
                if not all_kb_records:
                    # Try with connection_id
                    all_kb_records = await load_kb_records_db(db, str(company_code), connection.id)
                table_annotations        = [r for r in all_kb_records if r.get("type") == "table"]
                column_annotations       = [r for r in all_kb_records if r.get("type") == "column"]
                relationship_annotations = [r for r in all_kb_records if r.get("type") == "join"]
                print(f"[DEBUG] Fallback: Loaded KB records from artifact store: "
                      f"tables={len(table_annotations)} columns={len(column_annotations)} joins={len(relationship_annotations)}")
                debug_logs.append(f"Fallback KB records: tables={len(table_annotations)} "
                                  f"columns={len(column_annotations)} joins={len(relationship_annotations)}")

            # For file connections (excel/gsheet), if KB artifacts have no column records yet,
            # fall back to schema_info.columns from the metadata bundle (sourced from file_detected_columns).
            conn_type = str(getattr(connection, "type", "") or "").lower()
            if not column_annotations and conn_type in {"excel", "gsheet"} and _raw_metadata_tables:
                column_annotations = _build_column_annotations_from_schema_info(_raw_metadata_tables)
                print(f"[DEBUG] File connection KB columns empty — built {len(column_annotations)} "
                      f"column annotations from schema_info")
        except Exception as e:
            logger.warning(f"[DEBUG] Failed to load KB records/entities: {e}")
            table_annotations        = table_annotations or []
            column_annotations       = column_annotations or []
            relationship_annotations = relationship_annotations or []
    else:
        # Called from pipeline with agent3 annotations already provided — merge in any
        # user-defined joins from kb_records so they survive into joins_json.
        # kb_records still holds user-defined joins at this point because upsert_kb_artifact
        # hasn't run yet (it runs after the pipeline returns).
        try:
            from knowledge_base.storage.artifact_store import load_kb_records_db
            existing = await load_kb_records_db(db, str(company_code), connection.id)
            if not existing:
                existing = await load_kb_records_db(db, str(company_code), 0)
            user_defined_joins = [
                r for r in existing
                if r.get("type") == "join" and r.get("sourceagent") == "user_defined"
            ]
            if user_defined_joins:
                rel_map = {r["inputhash"]: r for r in (relationship_annotations or []) if r.get("inputhash")}
                for ur in user_defined_joins:
                    ih = ur.get("inputhash")
                    if ih:
                        rel_map[ih] = ur
                relationship_annotations = list(rel_map.values())
                logger.info(
                    "recommend_tables: merged %d user-defined joins into pipeline relationship_annotations",
                    len(user_defined_joins),
                )
        except Exception as e:
            logger.warning("recommend_tables: user-defined join merge failed (non-fatal): %s", e)

    # Excel/gsheet fallback: pipeline may have provided table_annotations but no column_annotations.
    # In that case _raw_metadata_tables was never fetched — fetch it now on demand.
    conn_type = str(getattr(connection, "type", "") or "").lower()
    if not column_annotations and conn_type in {"excel", "gsheet"}:
        if not _raw_metadata_tables:
            try:
                metadata_bundle = await ensure_connection_table_metadata(db, user=user, connection=connection)
                _raw_metadata_tables = metadata_bundle.get("tables", [])
                kb_log.info("[TableRec] Fetched metadata for excel/gsheet column fallback: %d tables", len(_raw_metadata_tables))
            except Exception as e:
                kb_log.warning("[TableRec] Failed to fetch metadata for excel/gsheet column fallback: %s", e)
        if _raw_metadata_tables:
            column_annotations = _build_column_annotations_from_schema_info(_raw_metadata_tables)
            kb_log.info("[TableRec] excel/gsheet column fallback — built %d column annotations from schema_info", len(column_annotations))

    # ALWAYS enrich with annotations (not conditional)
    print(f"[DEBUG] Enriching recommendations with agent annotations...")
    debug_logs.append("Enriching recommendations with agent annotations...")
    _is_mongo = str(getattr(connection, "type", "") or "").lower() == "mongodb"
    if _is_mongo:
        debug_logs.append("MongoDB connection — skipping SQL joinsql enrichment (catalog-first)")
    recommendations = _enrich_recommendations_with_annotations(
        recommendations,
        table_annotations or [],
        column_annotations or [],
        relationship_annotations or [],
        skip_sql_joins=_is_mongo,
    )
    print(f"[DEBUG] Enrichment complete")
    debug_logs.append("Enrichment complete")

    print(f"\n[DEBUG] ========== FINAL RECOMMENDATIONS SUMMARY ==========")
    print(f"[DEBUG] Total recommendations: {len(recommendations)}")
    print(f"[DEBUG] Recommended tables: {len([r for r in recommendations if r.get('is_recommended')])}")
    print(f"[DEBUG] Selected tables: {len([r for r in recommendations if r.get('is_selected')])}")

    print(f"\n[DEBUG] ========== ALL RECOMMENDATIONS DETAILS ==========")
    for idx, rec in enumerate(recommendations, 1):
        print(f"\n[DEBUG] [{idx}] Table: {rec.get('table_name')}")
        print(f"     Database: {rec.get('database_name')}, Schema: {rec.get('schema_name')}")
        print(f"     Is Recommended: {rec.get('is_recommended')}")
        print(f"     Relevance Score: {rec.get('relevance_score')}")
        print(f"     Reason: {rec.get('recommendation_reason')}")
        print(f"     Table Description: {rec.get('table_desc')}")
        print(f"     Columns: {len(rec.get('columns', {}))} - {list(rec.get('columns', {}).keys())[:5]}")
        print(f"     Joins: {len(rec.get('joins', []))} relationships")
        if rec.get('joins'):
            for join in rec.get('joins', [])[:2]:
                print(f"       - {join.get('join_sql')}")

    print(f"\n[DEBUG] FINAL RECOMMENDATIONS: {len(recommendations)} tables total")
    logger.info(f"[V2] Recommendations complete: {len(recommendations)} tables")
    return recommendations, debug_logs


async def refresh_connection_table_preferences(
    db: AsyncSession,
    *,
    user: User,
    connection: Connection,
    company_code: Optional[str] = None,
    recommendations: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """
    Refresh table preferences for a connection.
    
    Args:
        db: Database session
        user: User object
        connection: Connection object
        company_code: Optional company code
        recommendations: Optional pre-generated recommendations (if None, will call recommend_tables)

    Returns:
        Tuple of (preferences list, debug logs list)
    """
    logger.info(f"[V2] Refreshing preferences for user {user.id}, connection {connection.id}")

    # Get recommendations (either use provided or generate new ones)
    if recommendations is None:
        recommendations, debug_logs = await recommend_tables(db, user=user, connection=connection, company_code=company_code)
    else:
        debug_logs = []

    # Bulk-load existing preferences in one round trip (avoids N+1)
    table_names = [
        str(rec.get("table_name", "")).strip()
        for rec in recommendations
        if rec.get("table_name")
    ]
    existing_map: Dict[str, ConnectionTablePreference] = {}
    if table_names:
        existing_result = await db.execute(
            select(ConnectionTablePreference).where(
                ConnectionTablePreference.user_id == user.id,
                ConnectionTablePreference.connection_id == connection.id,
                ConnectionTablePreference.table_name.in_(table_names),
            )
        )
        existing_map = {p.table_name: p for p in existing_result.scalars().all()}

    try:
        saved_count = 0
        updated_count = 0

        for rec in recommendations:
            table_name = rec.get("table_name", "")
            table_desc = rec.get("table_desc")
            columns_json = json.dumps(rec.get("columns", {}))
            joins_json = json.dumps(rec.get("joins", []))

            pref = existing_map.get(table_name)
            if pref:
                pref.is_recommended = rec.get("is_recommended", False)
                pref.is_selected = rec.get("is_selected", False)
                pref.relevance_score = rec.get("relevance_score", 0)
                pref.recommendation_reason = rec.get("recommendation_reason", "")
                pref.table_desc = table_desc
                pref.columns_json = columns_json
                pref.joins_json = joins_json
                updated_count += 1
            else:
                pref = ConnectionTablePreference(
                    user_id=user.id,
                    connection_id=connection.id,
                    company_code=company_code,
                    table_name=table_name,
                    database_name=rec.get("database_name"),
                    schema_name=rec.get("schema_name"),
                    table_comment=rec.get("table_comment"),
                    table_desc=table_desc,
                    columns_json=columns_json,
                    joins_json=joins_json,
                    is_recommended=rec.get("is_recommended", False),
                    is_selected=rec.get("is_selected", False),
                    relevance_score=rec.get("relevance_score", 0),
                    recommendation_reason=rec.get("recommendation_reason", ""),
                )
                db.add(pref)
                saved_count += 1

        await db.commit()
        logger.info(
            "[V2] Saved %d preferences (new: %d, updated: %d) for user %d connection %d",
            len(recommendations), saved_count, updated_count, user.id, connection.id,
        )
        debug_logs.append(f"Saved {len(recommendations)} preferences to database (new: {saved_count}, updated: {updated_count})")
    except Exception as e:
        await db.rollback()
        logger.error(f"Failed to save preferences: {e}")
        debug_logs.append(f"ERROR saving preferences: {e}")

    return recommendations, debug_logs


async def refresh_connection_table_preferences_for_user(
    connection_id: int,
    user_id: int,
) -> None:
    """Refresh preferences for a specific user-connection pair."""
    if db_manager.SessionLocal is None:
        await db_manager.initialize_connection()
    async with db_manager.SessionLocal() as db:
        user = await db.execute(select(User).where(User.id == user_id))
        user = user.scalar_one_or_none()

        connection = await db.execute(select(Connection).where(Connection.id == connection_id))
        connection = connection.scalar_one_or_none()

        if user and connection:
            await refresh_connection_table_preferences(db, user=user, connection=connection)


async def get_connection_table_preferences(
    db: AsyncSession,
    *,
    user_id: int,
    connection_id: int,
) -> List[Dict[str, Any]]:
    """Get saved table preferences for a user-connection pair."""
    result = await db.execute(
        select(ConnectionTablePreference).where(
            ConnectionTablePreference.user_id == user_id,
            ConnectionTablePreference.connection_id == connection_id,
        )
    )
    prefs = result.scalars().all()

    if not prefs:
        return []

    recommendations = []
    pref_by_table = {}
    for p in prefs:
        # Deserialize JSON fields — handle old format {col: "datatype"} and new {col: {datatype, description}}
        try:
            raw_columns = json.loads(p.columns_json) if p.columns_json else {}
            columns = {
                col_name: col_val if isinstance(col_val, dict) else {"datatype": col_val, "description": ""}
                for col_name, col_val in raw_columns.items()
            }
        except (json.JSONDecodeError, TypeError):
            columns = {}
        
        try:
            joins = json.loads(p.joins_json) if p.joins_json else []
        except (json.JSONDecodeError, TypeError):
            joins = []
        
        rec = {
            "table_name": p.table_name,
            "database_name": p.database_name,
            "schema_name": p.schema_name,
            "table_comment": p.table_comment,
            "table_desc": p.table_desc,
            "columns": columns,
            "joins": joins,
            "is_recommended": p.is_recommended,
            "is_selected": p.is_selected,
            "relevance_score": p.relevance_score,
            "recommendation_reason": p.recommendation_reason,
        }
        recommendations.append(rec)
        pref_by_table[p.table_name] = p

    # Auto-enrich cached preferences if table_desc, columns, or joins are missing
    needs_enrichment = any(
        not r.get("table_desc") or not r.get("columns") or not r.get("joins")
        for r in recommendations
    )

    if needs_enrichment:
        try:
            from models import Connection, KBKnowledgeEntity, KBKnowledgeRelationship

            conn_obj = (await db.execute(select(Connection).where(Connection.id == connection_id))).scalar_one_or_none()
            company_code = getattr(conn_obj, "company_code", "") if conn_obj else ""

            stmt_ent = select(KBKnowledgeEntity).where(
                KBKnowledgeEntity.connection_id.in_([connection_id, 0]),
                KBKnowledgeEntity.governance_state != "rejected",
            ).order_by(
                KBKnowledgeEntity.connection_id.desc(),
                KBKnowledgeEntity.is_current.desc(),
                KBKnowledgeEntity.updated_at.desc(),
            )
            if company_code:
                stmt_ent = stmt_ent.where(KBKnowledgeEntity.company_code == str(company_code))
            ent_rows = (await db.execute(stmt_ent)).scalars().all()

            table_annotations = []
            column_annotations = []
            if ent_rows:
                table_map = {}
                col_map = {}
                for e in ent_rows:
                    if e.entity_type == "table" and e.table_name:
                        tbl_key = e.table_name.lower()
                        if tbl_key not in table_map:
                            table_map[tbl_key] = {
                                "type": "table",
                                "table_name": e.table_name,
                                "structureddata": {
                                    "tablename": e.table_name,
                                    "annotations": {
                                        "businesspurpose": e.approved_description or e.ai_description or e.source_description or ""
                                    }
                                }
                            }
                    elif e.entity_type == "column" and e.table_name and e.column_name:
                        col_key = f"{e.table_name.lower()}||{e.column_name.lower()}"
                        if col_key not in col_map:
                            col_map[col_key] = {
                                "type": "column",
                                "structureddata": {
                                    "table": e.table_name,
                                    "column": e.column_name,
                                    "datatype": e.data_type or "",
                                },
                                "embeddingtext": e.approved_description or e.ai_description or e.source_description or (e.data_type or "")
                            }
                table_annotations = list(table_map.values())
                column_annotations = list(col_map.values())

            stmt_rel = select(KBKnowledgeRelationship).where(
                KBKnowledgeRelationship.connection_id.in_([connection_id, 0]),
                KBKnowledgeRelationship.governance_state != "rejected",
            ).order_by(
                KBKnowledgeRelationship.connection_id.desc(),
                KBKnowledgeRelationship.is_current.desc(),
                KBKnowledgeRelationship.updated_at.desc(),
            )
            if company_code:
                stmt_rel = stmt_rel.where(KBKnowledgeRelationship.company_code == str(company_code))
            rel_rows = (await db.execute(stmt_rel)).scalars().all()

            relationship_annotations = []
            if rel_rows:
                rel_map = {}
                for r in rel_rows:
                    if r.left_table and r.right_table and r.left_column and r.right_column:
                        rel_key = f"{r.left_table.lower()}:{r.left_column.lower()}:{r.right_table.lower()}:{r.right_column.lower()}"
                        if rel_key not in rel_map:
                            rel_map[rel_key] = {
                                "type": "join",
                                "inputhash": r.record_key or rel_key,
                                "sourceagent": "governed_pipeline",
                                "structureddata": {
                                    "left_table": r.left_table,
                                    "left_column": r.left_column,
                                    "right_table": r.right_table,
                                    "right_column": r.right_column,
                                    "joinsql": r.join_sql or f"{r.left_table}.{r.left_column} = {r.right_table}.{r.right_column}",
                                    "jointype": r.join_type or "INNER",
                                    "edgetype": r.relationship_type or "INFERRED",
                                    "annotations": {"confidence_reason": r.reason or ""}
                                }
                            }
                relationship_annotations = list(rel_map.values())

            # Fallback to legacy artifact store
            if not table_annotations and not column_annotations and not relationship_annotations and company_code:
                from knowledge_base.storage.artifact_store import load_kb_records_db
                all_kb_records = await load_kb_records_db(db, str(company_code), connection_id)
                if not all_kb_records:
                    all_kb_records = await load_kb_records_db(db, str(company_code), 0)
                table_annotations        = [r for r in all_kb_records if r.get("type") == "table"]
                column_annotations       = [r for r in all_kb_records if r.get("type") == "column"]
                relationship_annotations = [r for r in all_kb_records if r.get("type") == "join"]

            if table_annotations or column_annotations or relationship_annotations:
                _skip_joins = str(getattr(conn_obj, "type", "") or "").lower() == "mongodb"
                recommendations = _enrich_recommendations_with_annotations(
                    recommendations,
                    table_annotations,
                    column_annotations,
                    relationship_annotations,
                    skip_sql_joins=_skip_joins,
                )

                # Persist enriched metadata back to MySQL connection_table_preferences
                updated = False
                for rec in recommendations:
                    t_name = rec.get("table_name")
                    pref_obj = pref_by_table.get(t_name)
                    if pref_obj:
                        if rec.get("table_desc") and not pref_obj.table_desc:
                            pref_obj.table_desc = rec.get("table_desc")
                            updated = True
                        if rec.get("columns") and (not pref_obj.columns_json or pref_obj.columns_json == "{}"):
                            pref_obj.columns_json = json.dumps(rec.get("columns", {}))
                            updated = True
                        if rec.get("joins") and (not pref_obj.joins_json or pref_obj.joins_json == "[]"):
                            pref_obj.joins_json = json.dumps(rec.get("joins", []))
                            updated = True
                if updated:
                    await db.commit()
        except Exception as e:
            logger.warning(f"Failed to auto-enrich saved table preferences: {e}")

    return recommendations


async def apply_connection_table_selection(
    db: AsyncSession,
    *,
    user: User,
    connection: Connection,
    selected_tables: List[str],
) -> List[Dict[str, Any]]:
    """Apply user's table selection."""
    logger.info(f"[V2] Applying selection for user {user.id}, connection {connection.id}: {len(selected_tables)} tables")

    # Update all preferences for this user-connection
    result = await db.execute(
        select(ConnectionTablePreference).where(
            ConnectionTablePreference.user_id == user.id,
            ConnectionTablePreference.connection_id == connection.id,
        )
    )
    prefs = result.scalars().all()

    for pref in prefs:
        pref.is_selected = pref.table_name in selected_tables

    await db.commit()
    logger.info(f"[V2] Selection applied")

    # Return updated preferences
    return await get_connection_table_preferences(db, user_id=user.id, connection_id=connection.id)


async def save_table_selection(
    db: AsyncSession,
    *,
    user_id: int,
    connection_id: int,
    selected_tables: List[str],
) -> List[str]:
    """
    Persist the user's table selection using two bulk UPDATEs.
    All rows for (user_id, connection_id) are set to is_selected=0 first,
    then rows whose table_name is in selected_tables are set to is_selected=1.
    Returns the final list of selected table names.
    """
    from sqlalchemy import update as sa_update

    selected_set = {t.strip() for t in selected_tables if t.strip()}

    await db.execute(
        sa_update(ConnectionTablePreference)
        .where(
            ConnectionTablePreference.user_id == user_id,
            ConnectionTablePreference.connection_id == connection_id,
        )
        .values(is_selected=0)
    )

    if selected_set:
        await db.execute(
            sa_update(ConnectionTablePreference)
            .where(
                ConnectionTablePreference.user_id == user_id,
                ConnectionTablePreference.connection_id == connection_id,
                ConnectionTablePreference.table_name.in_(selected_set),
            )
            .values(is_selected=1)
        )

    await db.commit()

    result = await db.execute(
        select(ConnectionTablePreference.table_name)
        .where(
            ConnectionTablePreference.user_id == user_id,
            ConnectionTablePreference.connection_id == connection_id,
            ConnectionTablePreference.is_selected == 1,
        )
    )
    return [row[0] for row in result.all()]


async def get_effective_table_names(
    db: AsyncSession,
    *,
    user_id: int,
    connection_id: int,
    available_table_names: Sequence[str],
) -> List[str]:
    """Get effective table names (selected or recommended)."""
    result = await db.execute(
        select(ConnectionTablePreference.table_name).where(
            ConnectionTablePreference.user_id == user_id,
            ConnectionTablePreference.connection_id == connection_id,
            ConnectionTablePreference.is_available == 1,
            ConnectionTablePreference.is_selected == 1,
        )
    )
    selected = {row[0].lower() for row in result.all()}

    if not selected:
        return list(available_table_names)

    return [table_name for table_name in available_table_names if table_name.lower() in selected]


async def ensure_effective_table_names(
    db: AsyncSession,
    *,
    user: User,
    connection: Connection,
    available_table_names: Sequence[str],
) -> List[str]:
    """Ensure effective table names exist, generate if needed."""
    normalized_available = _dedupe_table_entries([
        {"table_name": name, "database_name": None, "schema_name": None, "table_comment": None}
        for name in available_table_names
    ])
    normalized_available = [t["table_name"] for t in normalized_available]

    if not normalized_available:
        return []

    preferences = await get_connection_table_preferences(db, user_id=user.id, connection_id=connection.id)

    if not preferences:
        try:
            preferences, _ = await refresh_connection_table_preferences(db, user=user, connection=connection)
        except Exception:
            return normalized_available

    selected = {_table_name_key(row.get("table_name")) for row in preferences if row.get("is_selected")}

    if not selected:
        return normalized_available

    filtered = [table_name for table_name in normalized_available if _table_name_key(table_name) in selected]
    return filtered or normalized_available
